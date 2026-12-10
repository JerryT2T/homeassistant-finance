"""transaction_new and balance_changed: only news, the right counterparty, a stable account key.

All figures are invented.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import aiohttp
import pytest

from custom_components.finance_dashboard.balances import amount_of, pick_balance
from custom_components.finance_dashboard.events import (
    EVENT_BALANCE_CHANGED,
    EVENT_TRANSACTION_NEW,
)
from tests.test_lifelong_history import _client, _manager, eb_tx, tx

KEY = "iban:DE00"
PSU = "10.0.0.9"


def _day(days_ago):
    return (datetime.now(UTC) - timedelta(days=days_ago)).strftime("%Y-%m-%d")


def _bank(*rows):
    return _client(
        [
            (lambda p: "/transactions" in p, {"transactions": list(rows)}),
            (lambda p: "/balances" in p, {"balances": []}),
        ]
    )


def _known(mgr, days_ago):
    mgr._ledger.ingest(KEY, [tx("seed", _day(days_ago))], [], date_from=None, truncated=True)


def _fired(mgr, event):
    calls = mgr._hass.bus.async_fire.call_args_list
    return [c.args[1] for c in calls if c.args[0] == event]


# ---------------------------------------------------------------------------
# transaction_new: no history
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_backfill_announces_only_the_recent_booking():
    old = [eb_tx(f"old{n}", _day(200 + n)) for n in range(200)]
    mgr = _manager(_bank(eb_tx("today", _day(0)), *old))
    _known(mgr, 3)
    await mgr.async_refresh_transactions(psu_ip=PSU)
    (event,) = _fired(mgr, EVENT_TRANSACTION_NEW)
    assert event["date"] == _day(0)
    assert mgr.last_refresh_stats["new"] == 201


@pytest.mark.asyncio
async def test_the_first_fetch_of_an_account_is_silent():
    mgr = _manager(_bank(eb_tx("a", _day(0)), eb_tx("b", _day(5))))
    await mgr.async_refresh_transactions(psu_ip=PSU)
    assert _fired(mgr, EVENT_TRANSACTION_NEW) == []
    assert mgr.last_refresh_stats["new"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "balances",
    [
        [{"balance_type": "CLBD", "balance_amount": {"amount": "0", "currency": "EUR"}}],
        [],  # a bank that states none: the full-history stamp tells
    ],
)
async def test_the_first_booking_of_an_account_fetched_empty_is_news(balances):
    """A new savings account: the import brought nothing, the first deposit comes later."""
    rows = []
    mgr = _manager(
        _client(
            [
                (lambda p: "/transactions" in p, {"transactions": rows}),
                (lambda p: "/balances" in p, {"balances": balances}),
            ]
        )
    )
    await mgr.async_refresh_transactions(psu_ip=PSU)
    rows += [eb_tx("deposit", _day(0)), eb_tx("old", _day(60))]
    await mgr.async_refresh_transactions(scheduled=True)
    assert mgr.last_refresh_stats["new"] == 2
    assert [e["date"] for e in _fired(mgr, EVENT_TRANSACTION_NEW)] == [_day(0)]


@pytest.mark.asyncio
async def test_a_quiet_account_counts_from_its_last_fetch():
    mgr = _manager(_bank(eb_tx("a", _day(4)), eb_tx("b", _day(40))))
    for days_ago in (90, 5):
        mgr._ledger.add_balances(KEY, [_balance("CLBD", "0")], f"{_day(days_ago)}T06:30:00+00:00")
    await mgr.async_refresh_transactions(scheduled=True)
    assert [e["date"] for e in _fired(mgr, EVENT_TRANSACTION_NEW)] == [_day(4)]


@pytest.mark.asyncio
async def test_a_failed_first_fetch_is_no_fetch():
    """Nothing came through yet, so the history the next one opens stays silent."""
    down = _client([(lambda p: True, aiohttp.ClientConnectionError())])
    mgr = _manager(down)
    await mgr.async_refresh_transactions(psu_ip=PSU)
    mgr._banking_client = _bank(eb_tx("a", _day(0)))
    await mgr.async_refresh_transactions(scheduled=True)
    assert mgr.last_refresh_stats["new"] == 1
    assert _fired(mgr, EVENT_TRANSACTION_NEW) == []


@pytest.mark.asyncio
async def test_a_late_import_announces_everything_since_the_last_one():
    mgr = _manager(_bank(eb_tx("a", _day(20)), eb_tx("b", _day(60))))
    _known(mgr, 40)
    await mgr.async_refresh_transactions(psu_ip=PSU)
    assert [e["date"] for e in _fired(mgr, EVENT_TRANSACTION_NEW)] == [_day(20)]


@pytest.mark.asyncio
async def test_bookings_of_a_broken_off_first_window_are_silent():
    """``on_partial`` ingests before the window that comes through: still a first fetch."""
    mgr = _manager(None)

    class Client:
        calls = 0

        async def async_get_transactions(self, uid, date_from, date_to, **_kwargs):
            self.calls += 1
            out = {"booked": [tx(f"t{self.calls}", _day(1))], "pending": [], "truncated": True}
            if self.calls == 1:
                out |= {"error": TimeoutError(), "truncated_reason": "error"}
            return out

        async def async_get_balances(self, uid, **_kwargs):
            return []

    mgr._banking_client = Client()
    await mgr.async_refresh_transactions(psu_ip=PSU)
    assert mgr._banking_client.calls == 2 and mgr.last_refresh_stats["new"] == 2
    assert _fired(mgr, EVENT_TRANSACTION_NEW) == []


# ---------------------------------------------------------------------------
# transaction_new: counterparty and account
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("amount", "names", "expected"),
    [
        ("10.00", {"debtorName": "Arbeit AG"}, "Arbeit AG"),
        ("10.00", {"creditorName": "Anna Muster", "debtorName": "Arbeit AG"}, "Arbeit AG"),
        ("-10.00", {"creditorName": "Laden", "debtorName": "Anna Muster"}, "Laden"),
        # never the account holder as the payee
        ("-10.00", {"creditorName": "", "debtorName": "Anna Muster"}, ""),
    ],
)
async def test_the_event_names_the_counterparty(amount, names, expected):
    row = {
        "transactionId": "t1",
        "bookingDate": _day(0),
        "transactionAmount": {"amount": amount, "currency": "EUR"},
        **names,
    }

    async def transactions(*_args, **_kwargs):
        return {"booked": [row], "pending": [], "truncated": False}

    async def balances(*_args, **_kwargs):
        return []

    mgr = _manager(
        SimpleNamespace(async_get_transactions=transactions, async_get_balances=balances)
    )
    mgr._accounts[0]["custom_name"] = "Haushalt"
    _known(mgr, 3)
    await mgr.async_refresh_transactions(psu_ip=PSU)
    (event,) = _fired(mgr, EVENT_TRANSACTION_NEW)
    assert event["creditor"] == expected and event["amount"] == float(amount)
    assert event["account_key"] == KEY and event["account_name"] == "Haushalt"


# ---------------------------------------------------------------------------
# balance_changed: the balance the sensor shows
# ---------------------------------------------------------------------------


def _balance(kind, amount):
    return {"balanceType": kind, "balanceAmount": {"amount": amount, "currency": "EUR"}}


def _entry(*balances):
    return {"account_name": "Giro", "balances": list(balances)}


def test_a_reordered_answer_is_no_change():
    mgr = _manager(None)
    itav, clbd = _balance("ITAV", "1500"), _balance("CLBD", "1000")
    mgr._fire_balance_events({"u1": _entry(itav, clbd)})
    mgr._fire_balance_events({"u1": _entry(clbd, itav)})
    assert _fired(mgr, EVENT_BALANCE_CHANGED) == []


def test_the_change_is_the_one_the_sensor_shows():
    mgr = _manager(None)
    mgr._accounts[0]["custom_name"] = "Haushalt"
    before = [_balance("ITAV", "1500"), _balance("CLBD", "1000")]
    after = [_balance("ITAV", "1400"), _balance("CLBD", "900")]
    mgr._fire_balance_events({"u1": _entry(*before)})
    mgr._fire_balance_events({"u1": _entry(*after)})
    (event,) = _fired(mgr, EVENT_BALANCE_CHANGED)
    assert event["old_balance"] == amount_of(pick_balance(before)) == 1000
    assert event["new_balance"] == amount_of(pick_balance(after)) == 900
    # named like transaction_new, identified by the key, never by the session uid
    assert event["account_name"] == "Haushalt" and event["account_key"] == KEY
    assert "u1" not in event.values()


def test_an_unknown_account_keeps_the_name_of_the_fetch():
    mgr = _manager(None)
    mgr._fire_balance_events({"x": _entry(_balance("CLBD", "5"))})
    mgr._fire_balance_events({"x": _entry(_balance("CLBD", "50"))})
    (event,) = _fired(mgr, EVENT_BALANCE_CHANGED)
    assert event["account_name"] == "Giro" and event["account_key"] == ""


def test_the_restart_baseline_reads_the_same_balance():
    mgr = _manager(None)
    stored = _entry(_balance("ITAV", "1500"), _balance("CLBD", "1000"))
    mgr._ledger.meta["balances"] = {"u1": stored}
    mgr._load_state_from_ledger()
    assert mgr._previous_balances == {"u1": 1000.0}
    mgr._fire_balance_events({"u1": stored})
    assert _fired(mgr, EVENT_BALANCE_CHANGED) == []


def test_a_balance_without_an_amount_changes_nothing_and_blocks_no_other():
    mgr = _manager(None)
    mgr._previous_balances = {"u1": 1000.0, "u2": 10.0}
    with patch("custom_components.finance_dashboard.manager._refresh._LOGGER.exception") as log:
        mgr._fire_balance_events(
            {"u1": _entry(_balance("CLBD", None)), "u2": _entry(_balance("CLBD", "50"))}
        )
    log.assert_not_called()
    assert [e["new_balance"] for e in _fired(mgr, EVENT_BALANCE_CHANGED)] == [50.0]
    assert mgr._previous_balances == {"u1": 1000.0, "u2": 50.0}
