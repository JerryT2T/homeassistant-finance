"""A booking's new ledger id takes transfer decisions and settlements along.

All figures are invented.
"""

from __future__ import annotations

import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.finance_dashboard.transfer_detector import (
    _chain_id_of,
    renamed_decisions,
    transfer_questions,
)

A, B = "key-a", "key-b"


def _row(lid, amount, day="2026-03-03", **extra):
    side = "creditorName" if amount < 0 else "debtorName"
    return {
        "_ledger_id": lid,
        "_status": "booked",
        "bookingDate": day,
        "transactionAmount": {"amount": str(amount), "currency": "EUR"},
        side: "Elektromarkt" if amount < 0 else "Oma Erna",
        **extra,
    }


# ---------------------------------------------------------------------------
# renamed_decisions (pure)
# ---------------------------------------------------------------------------


def test_a_decided_pair_gets_its_new_id():
    rows = {A: [_row("new", -49.99), _row("far", -49.99, "2026-01-03")], B: [_row("in", 49.99)]}
    old = _chain_id_of([f"{A}|old", f"{B}|in"])
    renames = {f"{A}|old": f"{A}|new"}
    before = copy.deepcopy(rows)
    assert renamed_decisions(rows, {old, "chain:other"}, renames) == {
        old: _chain_id_of([f"{A}|new", f"{B}|in"])
    }
    assert rows == before  # the ledger's rows are only read
    assert renamed_decisions(rows, {"chain:other"}, renames) == {}
    assert renamed_decisions(rows, {old}, {}) == {}


def test_both_legs_renamed_with_a_cent_difference_and_several_old_ids():
    rows = {A: [_row("a2", -50.0)], B: [_row("b2", 49.6, "2026-03-05")]}
    # two pending renames ended at the same booking: the decision may be under either
    renames = {f"{A}|a0": f"{A}|a2", f"{A}|a1": f"{A}|a2", f"{B}|b1": f"{B}|b2"}
    old = _chain_id_of([f"{A}|a1", f"{B}|b1"])
    assert renamed_decisions(rows, {old}, renames) == {
        old: _chain_id_of([f"{A}|a2", f"{B}|b2"])
    }


def test_a_cascade_over_three_accounts_gets_its_new_id():
    rows = {
        A: [_row("a", -39.9, "2026-03-01")],
        B: [_row("b-in", 39.9, "2026-03-02"), _row("b-out", -39.9, "2026-03-04")],
        "key-c": [_row("c", 39.9, "2026-03-06")],
    }
    others = [f"{B}|b-in", f"{B}|b-out", "key-c|c"]
    old = _chain_id_of([f"{A}|old", *others])
    assert renamed_decisions(rows, {old}, {f"{A}|old": f"{A}|a"}) == {
        old: _chain_id_of([f"{A}|a", *others])
    }


def test_many_equal_bookings_stay_cheap_and_still_find_the_pair():
    rows = {
        A: [_row(f"a{n}", -2.5) for n in range(40)],
        B: [_row(f"b{n}", 2.5) for n in range(40)],
    }
    renames = {f"{A}|old{n}": f"{A}|a{n}" for n in range(40)}
    old = _chain_id_of([f"{A}|old7", f"{B}|b9"])
    assert renamed_decisions(rows, {old}, renames) == {
        old: _chain_id_of([f"{A}|a7", f"{B}|b9"])
    }


def test_pending_undated_and_unreadable_rows_are_ignored():
    rows = {
        A: [_row("new", -10)],
        B: [
            _row("p", 10, _status="pending"),
            _row("d", 10, ""),
            _row("x", 10, transactionAmount=None),
        ],
    }
    old = {_chain_id_of([f"{A}|old", f"{B}|{lid}"]) for lid in ("p", "d", "x")}
    assert renamed_decisions(rows, old, {f"{A}|old": f"{A}|new"}) == {}


# ---------------------------------------------------------------------------
# The manager: every store follows
# ---------------------------------------------------------------------------


@pytest.fixture
def stores(monkeypatch):
    """The label, refund and contract stores the rename step reads; contracts are writable."""
    from custom_components.finance_dashboard import contracts, labels, refund_store

    out = SimpleNamespace(
        labels=SimpleNamespace(bookings={}, async_save=AsyncMock()),
        refunds=SimpleNamespace(manual={}, async_save=AsyncMock()),
        contracts=SimpleNamespace(
            contracts={},
            writable=True,
            async_save=AsyncMock(),
            structure=SimpleNamespace(assignments={}, async_save=AsyncMock()),
        ),
    )
    monkeypatch.setattr(labels, "async_get_label_store", AsyncMock(return_value=out.labels))
    monkeypatch.setattr(
        refund_store, "async_get_refund_store", AsyncMock(return_value=out.refunds)
    )
    monkeypatch.setattr(contracts, "async_get_store", AsyncMock(return_value=out.contracts))
    return out


def _two_account_manager():
    from tests.test_lifelong_history import _client, _manager

    mgr = _manager(_client([]))
    mgr._accounts = [
        {"id": "u1", "key": A, "name": "Anna Muster", "iban": "DE00111"},
        {"id": "u2", "key": B, "name": "Max Beispiel", "iban": "DE00222"},
    ]
    mgr._ledger.data["accounts"] = {
        A: {"transactions": [_row("id:a-old", -49.99)], "balances": []},
        B: {"transactions": [_row("id:b-old", 49.99)], "balances": []},
    }
    return mgr


def _question(mgr):
    mgr._derive_from_ledger({})
    (card,) = transfer_questions(mgr._transactions, mgr._accounts)
    return card["id"]


def _rename(mgr, *keys):
    """The rebuild: new ids in the ledger, the pending renames in its meta."""
    pending = {}
    for key in keys:
        row = mgr._ledger.data["accounts"][key]["transactions"][0]
        old, new = row["_ledger_id"], row["_ledger_id"].replace("old", "new")
        row["_ledger_id"] = new
        pending[key] = {old: new}
    mgr._ledger.meta["lid_renames"] = pending
    return pending


@pytest.mark.asyncio
@pytest.mark.parametrize("keys", [(A,), (B,), (A, B)])
@pytest.mark.parametrize("answer", [True, False])
async def test_a_transfer_decision_survives_a_renamed_booking(stores, keys, answer):
    mgr = _two_account_manager()
    decided = mgr._transfer_override_store
    decided._data = {_question(mgr): answer, "chain:other": False}
    pending = _rename(mgr, *keys)
    assert mgr._transfer_overrides == {}  # as at startup: nothing loaded yet

    await mgr._async_migrate_ledger_ids()

    assert "lid_renames" not in mgr._ledger.meta
    assert len(decided._data) == 2 and decided._data["chain:other"] is False
    overrides = await mgr._async_load_transfer_overrides()
    rows = mgr._derive_from_ledger(overrides)
    assert transfer_questions(rows, mgr._accounts, overrides) == []  # not asked again
    assert [bool(t["_transfer_chain_id"]) for t in rows] == [answer, answer]

    # moving it twice changes nothing
    saved = dict(decided._data)
    await mgr._async_rename_booking_refs(pending)
    assert decided._data == saved


@pytest.mark.asyncio
async def test_a_newer_answer_under_the_new_id_wins(stores):
    mgr = _two_account_manager()
    old = _question(mgr)
    pending = _rename(mgr, A)
    new = _question(mgr)
    assert new != old
    mgr._transfer_override_store._data = {old: True, new: False}
    await mgr._async_follow_renames(pending)
    assert mgr._transfer_override_store._data == {new: False}


@pytest.mark.asyncio
async def test_unreadable_transfer_decisions_keep_the_renames(stores):
    mgr = _two_account_manager()
    pending = _rename(mgr, A)
    mgr._transfer_override_store.async_load = AsyncMock(side_effect=OSError("disk"))
    await mgr._async_follow_renames(pending)
    assert mgr._ledger.meta["lid_renames"] == pending


@pytest.mark.asyncio
async def test_a_hand_assigned_settlement_follows(stores):
    from custom_components.finance_dashboard.contracts import Contract

    mgr = _two_account_manager()
    hand = Contract(series_id="s1", settlements=[f"{A}|id:a-old", f"{B}|id:b-old"])
    stores.contracts.contracts = {"s1": hand, "s2": Contract(series_id="s2")}
    pending = _rename(mgr, A)
    await mgr._async_follow_renames(pending)
    assert hand.settlements == [f"{A}|id:a-new", f"{B}|id:b-old"]
    assert stores.contracts.contracts["s2"].settlements is None
    stores.contracts.async_save.assert_awaited_once()

    await mgr._async_rename_booking_refs(pending)
    stores.contracts.async_save.assert_awaited_once()


@pytest.mark.asyncio
async def test_an_unreadable_contract_store_keeps_the_renames(stores):
    from custom_components.finance_dashboard.storage_guard import StorageReadOnlyError

    mgr = _two_account_manager()
    old = _question(mgr)
    mgr._transfer_override_store._data = {old: True}
    stores.labels.bookings = {f"{A}|id:a-old": ["urlaub"]}
    stores.contracts.writable = False
    stores.contracts.check_writable = MagicMock(side_effect=StorageReadOnlyError("contracts"))
    pending = _rename(mgr, A)
    with pytest.raises(StorageReadOnlyError):
        await mgr._async_rename_booking_refs(pending)
    stores.contracts.async_save.assert_not_awaited()
    assert stores.labels.bookings == {f"{A}|id:a-new": ["urlaub"]}  # the others followed
    assert old not in mgr._transfer_override_store._data

    await mgr._async_follow_renames(pending)
    assert mgr._ledger.meta["lid_renames"] == pending


# ---------------------------------------------------------------------------
# POST /transfer_chains derives again
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [True, False])
async def test_a_chain_answer_is_derived_at_once(confirmed):
    from custom_components.finance_dashboard.api import data

    manager = MagicMock()
    manager.async_confirm_transfer_chain = AsyncMock()
    manager.async_categorize_transactions = AsyncMock()
    request = MagicMock()
    user = SimpleNamespace(is_admin=True)
    request.get.side_effect = lambda k, d=None: user if k == "hass_user" else d
    request.json = AsyncMock(return_value={"chain_id": "chain:x", "confirmed": confirmed})
    view = data.FinanceDashboardTransferChainsView()
    view.json = lambda body, status_code=200: body
    with patch.object(data, "_get_manager", return_value=manager):
        assert (await view.post(request))["success"] is True
    assert [call[0] for call in manager.method_calls] == [
        "async_confirm_transfer_chain",
        "async_categorize_transactions",  # re-derives and refreshes the contract categories
    ]
    manager.async_confirm_transfer_chain.assert_awaited_once_with("chain:x", confirmed)


# ---------------------------------------------------------------------------
# A rebuild: an import batch's ``covers`` follow before imports are reconciled
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_rebuild_keeps_the_imported_row_its_covered_bank_row_must_not_take(
    stores, monkeypatch
):
    from custom_components.finance_dashboard import reprocess
    from custom_components.finance_dashboard.data_store import RawArchive

    mgr = _two_account_manager()

    def kiosk(lid, day, **extra):
        return {**_row(lid, -4.5, day, **extra), "creditorName": "Kiosk"}

    imported = kiosk("imp:1", "2026-03-01", _source="import:k1")
    batch = {"id": "k1", "account_key": A, "count": 1, "covers": ["id:old"]}
    mgr._ledger.meta["import_batches"] = [batch]
    mgr._ledger.data["accounts"] = {
        A: {"transactions": [kiosk("id:old", "2026-03-03"), imported], "balances": []}
    }
    rebuilt = {A: {"transactions": [kiosk("id:new", "2026-03-03")], "balances": []}}
    span = {A: [{"from": "2026-01-01", "to": "2026-03-31", "truncated": False}]}
    stats = {"snapshots": 1, "windows": 1, "balances": 0, "skipped": 0}
    monkeypatch.setattr(reprocess, "replay", lambda *_a: (rebuilt, span, stats))
    snapshot = RawArchive.make_snapshot(
        bank="b", account="u1", kind="balances", attended=True, http_status=200, response={}
    )
    mgr._raw = SimpleNamespace(async_read_all=AsyncMock(return_value=([snapshot], [], [])))

    out = await mgr.async_reprocess(force=True)
    assert out["outcome"] == "rebuilt" and out["imports_covered"] == 0
    ids = {t["_ledger_id"] for t in mgr._ledger.transactions(A)}
    assert ids == {"id:new", "imp:1"}
    assert batch["covers"] == ["id:new"] and batch["count"] == 1
