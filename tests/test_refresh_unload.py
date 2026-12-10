"""Unload during an import: no bank call and no ledger write afterwards, nothing lost.

All figures are invented.
"""

from __future__ import annotations

import asyncio
import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.finance_dashboard.account_identity import account_key
from custom_components.finance_dashboard.data_store import Ledger
from custom_components.finance_dashboard.events import (
    EVENT_BALANCE_CHANGED,
    EVENT_TRANSACTION_NEW,
)
from custom_components.finance_dashboard.fetch_budget import FetchBudget
from tests.fakes import FakeEncryptedStore
from tests.test_data_layer import FakeClient, _account, _manager, _sub
from tests.test_lifelong_history import _archive
from tests.test_refresh_events import _day, _fired

ACCOUNTS = [("u1", "DE111"), ("u2", "DE222")]
KEY_1, KEY_2 = (account_key(_account(uid, iban)) for uid, iban in ACCOUNTS)
PSU = "10.0.0.9"


class _BlockingClient(FakeClient):
    """Answers every account but ``block``, whose fetch never ends."""

    def __init__(self, block="u2"):
        super().__init__()
        self.block = block
        self.blocked = asyncio.Event()

    async def async_get_transactions(self, uid, *args, **kwargs):
        out = await super().async_get_transactions(uid, *args, **kwargs)
        if uid == self.block:
            self.blocked.set()
            await asyncio.Event().wait()
        return out


def _two_accounts(client):
    accounts = [_account(uid, iban) for uid, iban in ACCOUNTS]
    return _manager([_sub("b1", ["u1", "u2"])], accounts, client)


async def _interrupt(mgr, client):
    """Unload while the fetch is running; returns the run and its inner task."""
    run = asyncio.ensure_future(mgr.async_refresh_transactions(psu_ip=PSU))
    await client.blocked.wait()
    inner = mgr._refresh_task
    await mgr.async_shutdown()
    return run, inner


@pytest.mark.asyncio
async def test_unload_stops_the_fetch_and_keeps_what_it_brought():
    client = _BlockingClient()
    mgr = _two_accounts(client)
    mgr._raw = raw = _archive()
    run, inner = await _interrupt(mgr, client)

    assert inner.done() and mgr.is_refreshing is False
    await run  # the caller ends normally: no CancelledError for the service or the schedule
    stats = mgr.last_refresh_stats
    assert stats["outcome"] == "interrupted" and stats["errors"] == []

    # the first account is on disk, with the outcome; its raw answer as well
    saved = mgr._ledger._store._data
    assert [t["transactionId"] for t in saved["accounts"][KEY_1]["transactions"]] == ["u1-1"]
    assert KEY_2 not in saved["accounts"]
    assert saved["meta"]["last_refresh_stats"]["outcome"] == "interrupted"
    assert not saved["meta"].get("import_log")
    assert raw._pending == [] and (await raw.async_read_all()).snapshots


@pytest.mark.asyncio
async def test_after_the_unload_nothing_calls_the_bank_or_writes():
    client = _BlockingClient()
    mgr = _two_accounts(client)
    run, _inner = await _interrupt(mgr, client)
    await run
    calls = list(client.tx_calls)

    mgr._ledger._store._data = None  # the next manager's file
    mgr._memory = MagicMock()
    await mgr._persist_transactions()
    assert await mgr.async_reprocess(force=True) == {"outcome": "unavailable"}
    await mgr.async_refresh_transactions(psu_ip=PSU)
    mgr.async_set_accounts([])
    mgr.schedule_ai_categorization()

    assert mgr._ledger._store._data is None and client.tx_calls == calls
    assert len(mgr._accounts) == 2
    mgr._hass.config_entries.async_update_entry.assert_not_called()
    assert getattr(mgr, "_ai_task", None) is None


@pytest.mark.asyncio
async def test_a_refresh_waiting_for_the_lock_gives_up_on_unload():
    client = _BlockingClient(block="u1")
    mgr = _two_accounts(client)
    first = asyncio.ensure_future(mgr.async_refresh_transactions(psu_ip=PSU))
    await client.blocked.wait()
    second = asyncio.ensure_future(mgr.async_refresh_transactions())
    await asyncio.sleep(0)
    await mgr.async_shutdown()
    await asyncio.gather(first, second)
    assert [call[0] for call in client.tx_calls] == ["u1"]
    assert mgr.last_refresh_stats["outcome"] == "interrupted"


@pytest.mark.asyncio
async def test_a_cancelled_caller_cancels_the_fetch_and_sees_it():
    client = _BlockingClient()
    mgr = _two_accounts(client)
    run = asyncio.ensure_future(mgr.async_refresh_transactions(psu_ip=PSU))
    await client.blocked.wait()
    inner = mgr._refresh_task
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    assert inner.cancelled() and mgr.is_refreshing is False


class _SlowStore(FakeEncryptedStore):
    """A save takes a few loop rounds and must never be cut off."""

    def __init__(self):
        super().__init__()
        self.begun = asyncio.Event()
        self.started = self.finished = 0

    async def async_save(self, data):
        snapshot = copy.deepcopy(data)
        self.started += 1
        self.begun.set()
        for _ in range(5):
            await asyncio.sleep(0)
        self._data = snapshot
        self.finished += 1


@pytest.mark.asyncio
async def test_a_ledger_write_under_way_finishes_before_the_final_one():
    mgr = _two_accounts(FakeClient())
    mgr._ledger._store = store = _SlowStore()
    run = asyncio.ensure_future(mgr.async_refresh_transactions(psu_ip=PSU))
    await store.begun.wait()
    await mgr.async_shutdown()
    await run
    assert store.started == store.finished == 2
    assert store._data["meta"]["last_refresh_stats"]["outcome"] == "interrupted"


@pytest.mark.asyncio
async def test_account_refresh_makes_no_further_call_after_the_unload():
    mgr = _two_accounts(None)
    calls = []

    async def details(uid):
        calls.append(uid)
        mgr._shut_down = True
        return {"account": {}}

    mgr._banking_client = SimpleNamespace(async_get_account_details=details)
    await mgr.async_refresh_accounts()
    assert calls == ["u1"]


@pytest.mark.asyncio
async def test_the_user_import_ends_as_interrupted():
    from custom_components.finance_dashboard.api import refresh

    manager = SimpleNamespace(_shut_down=False, get_refresh_status=dict)

    async def unload_meanwhile(**_kwargs):
        manager._shut_down = True

    manager.async_refresh_transactions = unload_meanwhile
    state = {"id": "x", "running": True, "outcome": None}
    with patch.object(refresh, "_after_import", AsyncMock()) as after:
        await refresh._run_import(SimpleNamespace(data={}), manager, PSU, None, state)
    after.assert_not_awaited()
    assert state == {"id": "x", "running": False, "outcome": "interrupted", "fresh": False}


# ---------------------------------------------------------------------------
# What the interrupted run brought reaches the next manager
# ---------------------------------------------------------------------------


class _NewsClient(_BlockingClient):
    """The first account holds one booking of today."""

    async def async_get_transactions(self, uid, *args, **kwargs):
        out = await super().async_get_transactions(uid, *args, **kwargs)
        booked = [{**t, "bookingDate": _day(0), "valueDate": _day(0)} for t in out["booked"]]
        return {**out, "booked": booked}


def _seed(mgr):
    """Both accounts were fetched before: their next booking is news."""
    for key in (KEY_1, KEY_2):
        old = {
            "transactionId": "seed",
            "bookingDate": _day(3),
            "transactionAmount": {"amount": "-1.00", "currency": "EUR"},
        }
        mgr._ledger.ingest(key, [old], [], date_from=None, truncated=True)


async def _next_manager(old, client):
    """A new manager over what the old one saved, as HA sets the entry up again."""
    mgr = _two_accounts(client)
    mgr._ledger = Ledger(old._ledger._store)
    assert await mgr._ledger.async_load()
    mgr._load_state_from_ledger()
    return mgr


@pytest.mark.asyncio
async def test_the_next_run_announces_the_bookings_of_an_interrupted_one_once():
    client = _NewsClient()
    mgr = _two_accounts(client)
    _seed(mgr)
    run, _inner = await _interrupt(mgr, client)
    await run
    assert _fired(mgr, EVENT_TRANSACTION_NEW) == []

    after = await _next_manager(mgr, _NewsClient(block=None))
    await after.async_refresh_transactions(psu_ip=PSU)
    fired = _fired(after, EVENT_TRANSACTION_NEW)
    assert sorted(e["account_key"] for e in fired) == sorted([KEY_1, KEY_2])
    assert "unannounced" not in after._ledger._store._data["meta"]

    later = await _next_manager(after, _NewsClient(block=None))
    await later.async_refresh_transactions()
    assert _fired(later, EVENT_TRANSACTION_NEW) == []


@pytest.mark.asyncio
async def test_an_interrupted_first_fetch_stays_silent():
    client = _NewsClient()
    mgr = _two_accounts(client)
    run, _inner = await _interrupt(mgr, client)
    await run
    after = await _next_manager(mgr, _NewsClient(block=None))
    await after.async_refresh_transactions(psu_ip=PSU)
    assert _fired(after, EVENT_TRANSACTION_NEW) == []


@pytest.mark.asyncio
async def test_an_interrupted_run_keeps_the_balance_it_fetched():
    client = _BlockingClient()
    mgr = _two_accounts(client)
    mgr._previous_balances = {"u1": 1.0}
    run, _inner = await _interrupt(mgr, client)
    await run
    (event,) = _fired(mgr, EVENT_BALANCE_CHANGED)
    assert event["account_key"] == KEY_1 and event["new_balance"] == 5.0
    after = await _next_manager(mgr, FakeClient())
    assert list(after._balances) == ["u1"]


@pytest.mark.asyncio
async def test_the_import_can_be_repeated_at_once_after_an_interrupted_one():
    client = _BlockingClient()
    mgr = _two_accounts(client)
    run, _inner = await _interrupt(mgr, client)
    await run
    again = FakeClient()
    after = await _next_manager(mgr, again)
    await after.async_refresh_transactions(psu_ip=PSU)
    assert {call[0] for call in again.tx_calls} == {"u1", "u2"}
    # a bank the run did finish is still debounced
    await after.async_refresh_transactions(psu_ip=PSU)
    assert len(again.tx_calls) == 2


@pytest.mark.asyncio
async def test_only_the_unfinished_bank_may_be_fetched_again():
    client = _BlockingClient()
    accounts = [_account(uid, iban) for uid, iban in ACCOUNTS]
    mgr = _manager([_sub("b1", ["u1"]), _sub("b2", ["u2"])], accounts, client)
    run, _inner = await _interrupt(mgr, client)
    await run
    budget = FetchBudget()
    budget.load(mgr._ledger._store._data["meta"]["bank_budget"])
    assert budget.decide("b1", attended=True).reason == "debounced"
    assert budget.decide("b2", attended=True).allowed
