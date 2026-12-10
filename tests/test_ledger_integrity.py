"""Ledger integrity: rebuild vs. raw archive, cached balances, new bookings, executor I/O."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from custom_components.finance_dashboard.const import (
    PROCESSING_VERSION,
    STORAGE_KEY_LEDGER_BACKUP,
)
from custom_components.finance_dashboard.data_store import (
    EncryptedStore,
    RawArchive,
    StorageDecryptError,
)
from custom_components.finance_dashboard.manager._persistence import _rotate_backup_keys
from custom_components.finance_dashboard.reprocess import merge_uncovered, replay
from tests.fakes import FakeCred, FakeHass, FakeStore
from tests.test_lifelong_history import _archive, _client, _manager, _snap, eb_tx, tx

KEY = "iban:DE00"


def booked(tid, date, amount="-10.00"):
    return {**tx(tid, date, amount), "_status": "booked", "_ledger_id": f"id:{tid}"}


def _window(fetch_id, date_from, at, refs, truncated=False):
    meta = {"account_key": "K", "fetch_id": fetch_id, "date_from": date_from}
    return [
        _snap("transactions", {"transactions": [eb_tx(r, d) for r, d in refs]}, at, meta),
        _snap("transactions_window", {"date_from": date_from, "truncated": truncated}, at, meta),
    ]


# ---------------------------------------------------------------------------
# Rebuild: a booking whose snapshot is missing survives
# ---------------------------------------------------------------------------


def test_rebuild_keeps_a_ledger_row_whose_window_snapshot_was_lost():
    # Archived: an old window (Jan) and a recent one (Mar). The window that
    # delivered "gap" (Feb) was never written to the archive.
    snaps = _window("w1", "2026-01-01", "2026-01-10T06:00:00", [("a", "2026-01-05")])
    snaps += _window("w3", "2026-03-01", "2026-03-10T06:00:00", [("c", "2026-03-05")])
    accounts, coverage, _ = replay(snaps, {})
    old = {
        "K": {
            "transactions": [booked("a", "2026-01-05"), booked("gap", "2026-02-14"),
                             booked("c", "2026-03-05")],
            "balances": [],
        }
    }
    carried = merge_uncovered(old, accounts, coverage)
    ids = [t["transactionId"] for t in accounts["K"]["transactions"]]
    assert "gap" in ids and carried == 1
    assert len(ids) == 3


def test_rebuild_still_drops_a_reversal_an_untruncated_window_proves():
    snaps = _window("w1", "2026-03-01", "2026-03-10T06:00:00", [("c", "2026-03-05")])
    accounts, coverage, _ = replay(snaps, {})
    old = {"K": {"transactions": [booked("c", "2026-03-05"), booked("gone", "2026-03-04")],
                 "balances": []}}
    assert merge_uncovered(old, accounts, coverage) == 0
    assert [t["transactionId"] for t in accounts["K"]["transactions"]] == ["c"]


def test_a_truncated_window_is_no_proof_of_absence():
    snaps = _window("w1", "2026-03-01", "2026-03-10T06:00:00", [("c", "2026-03-05")],
                    truncated=True)
    accounts, coverage, _ = replay(snaps, {})
    old = {"K": {"transactions": [booked("c", "2026-03-05"), booked("kept", "2026-03-04")],
                 "balances": []}}
    assert merge_uncovered(old, accounts, coverage) == 1


def test_a_re_identified_booking_outside_coverage_is_not_doubled():
    # The rebuild holds the same booking under a new id (processing changed);
    # the window was truncated, so only the date/amount match can tell.
    new = {"K": {"transactions": [booked("new-id", "2026-03-04")], "balances": []}}
    coverage = {"K": [{"from": "2026-03-01", "to": "2026-03-10", "truncated": True}]}
    old = {"K": {"transactions": [booked("old-id", "2026-03-04")], "balances": []}}
    assert merge_uncovered(old, new, coverage) == 0
    assert [t["_ledger_id"] for t in new["K"]["transactions"]] == ["id:new-id"]


def test_legacy_archive_does_not_double_a_booking_whose_date_moved():
    # Legacy snapshots (no fetch_id) are replayed as truncated windows.  The
    # new processing dates the booking 2026-03-04; the old ledger held it
    # dateless under another fingerprint.
    snaps = [_snap("transactions", {"transactions": [eb_tx("r", "2026-03-04")]},
                   "2026-03-10T06:00:00")]
    accounts, coverage, _ = replay(snaps, {"u1": "K"})
    assert all(s["truncated"] for s in coverage["K"])
    old = {"K": {"transactions": [{**booked("old", ""), "_ledger_id": "fp:A"}],
                 "balances": []}}
    assert merge_uncovered(old, accounts, coverage) == 0
    assert len(accounts["K"]["transactions"]) == 1


def test_a_re_identified_booking_with_a_shifted_date_is_not_doubled():
    new = {"K": {"transactions": [booked("new-id", "2026-03-06")], "balances": []}}
    coverage = {"K": [{"from": "2026-03-01", "to": "2026-03-10", "truncated": True}]}
    old = {"K": {"transactions": [booked("old-id", "2026-03-04")], "balances": []}}
    assert merge_uncovered(old, new, coverage) == 0
    assert [t["_ledger_id"] for t in new["K"]["transactions"]] == ["id:new-id"]


def test_shifted_date_match_prefers_exact_then_closest_and_keeps_far_rows():
    new = {"K": {"transactions": [booked("n1", "2026-03-04"), booked("n2", "2026-03-20")],
                 "balances": []}}
    coverage = {"K": [{"from": "2026-03-01", "to": "2026-03-31", "truncated": True}]}
    # o1 moved to n1 (2 days), o2 is n2 exactly; o3 has no partner within a week
    old = {"K": {"transactions": [booked("o1", "2026-03-02"), booked("o2", "2026-03-20"),
                                  booked("o3", "2026-03-28", "-11.00")], "balances": []}}
    assert merge_uncovered(old, new, coverage) == 1
    ids = sorted(t["_ledger_id"] for t in new["K"]["transactions"])
    assert ids == ["id:n1", "id:n2", "id:o3"]


def test_a_lost_row_a_month_from_a_same_amount_booking_is_carried():
    new = {"K": {"transactions": [booked("n1", "2026-03-04")], "balances": []}}
    coverage = {"K": [{"from": "2026-02-01", "to": "2026-03-10", "truncated": True}]}
    old = {"K": {"transactions": [booked("lost", "2026-02-02")], "balances": []}}
    assert merge_uncovered(old, new, coverage) == 1


# ---------------------------------------------------------------------------
# Rebuild: a re-identified booking takes its user references along
# ---------------------------------------------------------------------------

TRUNCATED_MARCH = {"K": [{"from": "2026-03-01", "to": "2026-03-31", "truncated": True}]}
AUTHORITATIVE_MARCH = {"K": [{"from": "2026-03-01", "to": "2026-03-31", "truncated": False}]}


def test_merge_reports_the_rename_of_an_exact_date_match():
    new = {"K": {"transactions": [booked("new-id", "2026-03-04")], "balances": []}}
    old = {"K": {"transactions": [booked("old-id", "2026-03-04")], "balances": []}}
    renames: dict = {}
    assert merge_uncovered(old, new, TRUNCATED_MARCH, renames) == 0
    assert renames == {"K": {"id:old-id": "id:new-id"}}


def test_merge_reports_the_rename_of_a_shifted_date_match():
    new = {"K": {"transactions": [booked("new-id", "2026-03-06")], "balances": []}}
    old = {"K": {"transactions": [booked("old-id", "2026-03-04")], "balances": []}}
    renames: dict = {}
    assert merge_uncovered(old, new, TRUNCATED_MARCH, renames) == 0
    assert renames == {"K": {"id:old-id": "id:new-id"}}


def test_merge_reports_a_row_dropped_inside_an_authoritative_window():
    new = {"K": {"transactions": [booked("new-id", "2026-03-05")], "balances": []}}
    old = {"K": {"transactions": [booked("old-id", "2026-03-04")], "balances": []}}
    renames: dict = {}
    assert merge_uncovered(old, new, AUTHORITATIVE_MARCH, renames) == 0
    assert renames == {"K": {"id:old-id": "id:new-id"}}
    assert [t["_ledger_id"] for t in new["K"]["transactions"]] == ["id:new-id"]


def test_a_true_reversal_is_not_renamed():
    new = {"K": {"transactions": [booked("other", "2026-03-05", "-99.00")], "balances": []}}
    old = {"K": {"transactions": [booked("other", "2026-03-05", "-99.00"),
                                  booked("gone", "2026-03-04")], "balances": []}}
    renames: dict = {}
    assert merge_uncovered(old, new, AUTHORITATIVE_MARCH, renames) == 0
    assert renames == {}


def test_a_carried_row_keeps_its_partner_from_an_in_span_rename():
    # one rebuilt booking, two old candidates: the outside row claims it by
    # distance, but the in-span row's exact-date successor stays its own
    new = {"K": {"transactions": [booked("n1", "2026-03-04")], "balances": []}}
    coverage = {"K": [{"from": "2026-03-03", "to": "2026-03-31", "truncated": False}]}
    old = {"K": {"transactions": [booked("in", "2026-03-04"), booked("out", "2026-03-02")],
                 "balances": []}}
    renames: dict = {}
    assert merge_uncovered(old, new, coverage, renames) == 0
    assert renames == {"K": {"id:in": "id:n1"}}


def test_imported_rows_are_never_renamed():
    new = {"K": {"transactions": [booked("new-id", "2026-03-04")], "balances": []}}
    imported = {**booked("old-id", "2026-03-04"), "_source": "import:b1"}
    old = {"K": {"transactions": [imported], "balances": []}}
    renames: dict = {}
    assert merge_uncovered(old, new, TRUNCATED_MARCH, renames) == 1
    assert renames == {}


def test_series_members_follow_a_renamed_booking():
    from custom_components.finance_dashboard.merchants import MerchantMemory

    mem = MerchantMemory(store=FakeStore())
    mem.learn_series_owner("s1", "Anna", ["K|id:a", "K|id:b"])
    assert mem.rename_series_members({"K|id:a": "K|id:z"})
    assert mem.series_decisions()["s1"]["ledger_ids"] == ["K|id:b", "K|id:z"]
    assert mem.rename_series_members({"K|id:q": "K|id:r"}) is False


@pytest.mark.asyncio
async def test_rebuild_moves_answers_labels_refunds_and_assignments_to_the_new_id(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from custom_components.finance_dashboard import contracts, labels, refund_store
    from custom_components.finance_dashboard.merchants import MerchantMemory

    page = {"transactions": [eb_tx("r1", "2026-02-01")]}
    client = _client(
        [
            (lambda p: "/transactions" in p, page),
            (lambda p: "/balances" in p, {"balances": []}),
        ]
    )
    raw = _archive()
    mgr = _manager(client, raw)
    await mgr.async_refresh_transactions(psu_ip="10.0.0.9")
    await raw.async_flush()
    # The old processing knew the booking under another id.
    row = mgr._ledger.data["accounts"][KEY]["transactions"][0]
    assert row["_ledger_id"] == "id:r1"
    row["_ledger_id"] = "id:old-r1"
    old_ref, new_ref = f"{KEY}|id:old-r1", f"{KEY}|id:r1"

    mgr._memory = MerchantMemory(store=FakeStore())
    mgr._memory.learn_booking(old_ref, "food", owner="Anna")
    mgr._memory.learn_series_owner("s1", "Anna", [old_ref])
    label_store = SimpleNamespace(bookings={old_ref: ["urlaub"]}, async_save=AsyncMock())
    refunds = SimpleNamespace(manual={old_ref: [old_ref]}, async_save=AsyncMock())
    structure = SimpleNamespace(assignments={old_ref: "c1"}, async_save=AsyncMock())

    async def _labels(_hass):
        return label_store

    async def _refunds(_hass):
        return refunds

    async def _contracts(_hass):
        return SimpleNamespace(structure=structure)

    monkeypatch.setattr(labels, "async_get_label_store", _labels)
    monkeypatch.setattr(refund_store, "async_get_refund_store", _refunds)
    monkeypatch.setattr(contracts, "async_get_store", _contracts)

    result = await mgr.async_reprocess(force=True)

    assert result["outcome"] == "rebuilt" and result["renamed"] == 1
    assert {t["_ledger_id"] for t in mgr._ledger.transactions(KEY)} == {"id:r1"}
    assert mgr._memory.booking_rule({"_ledger_id": "id:r1", "_account_key": KEY}) == {
        "category": "food",
        "owner": "Anna",
    }
    assert mgr._memory.series_decisions()["s1"]["ledger_ids"] == [new_ref]
    assert label_store.bookings == {new_ref: ["urlaub"]}
    assert refunds.manual == {new_ref: [new_ref]}
    assert structure.assignments == {new_ref: "c1"}
    # every store followed: nothing left to retry at the next start
    assert "lid_renames" not in mgr._ledger.meta


@pytest.mark.asyncio
async def test_rebuild_keeps_the_renames_when_a_store_fails(monkeypatch):
    page = {"transactions": [eb_tx("r1", "2026-02-01")]}
    client = _client(
        [
            (lambda p: "/transactions" in p, page),
            (lambda p: "/balances" in p, {"balances": []}),
        ]
    )
    raw = _archive()
    mgr = _manager(client, raw)
    await mgr.async_refresh_transactions(psu_ip="10.0.0.9")
    await raw.async_flush()
    mgr._ledger.data["accounts"][KEY]["transactions"][0]["_ledger_id"] = "id:old-r1"

    async def boom(_renames):
        raise OSError("disk")

    monkeypatch.setattr(mgr, "_async_rename_booking_refs", boom, raising=False)
    await mgr.async_reprocess(force=True)
    assert mgr._ledger.meta["lid_renames"] == {KEY: {"id:old-r1": "id:r1"}}


@pytest.mark.asyncio
async def test_rebuild_keeps_the_renames_while_the_merchant_memory_is_read_only(monkeypatch):
    """An unreadable memory runs empty: finding nothing to move proves nothing."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from custom_components.finance_dashboard import contracts, labels, refund_store
    from custom_components.finance_dashboard.merchants import MerchantMemory

    page = {"transactions": [eb_tx("r1", "2026-02-01")]}
    client = _client(
        [
            (lambda p: "/transactions" in p, page),
            (lambda p: "/balances" in p, {"balances": []}),
        ]
    )
    raw = _archive()
    mgr = _manager(client, raw)
    await mgr.async_refresh_transactions(psu_ip="10.0.0.9")
    await raw.async_flush()
    mgr._ledger.data["accounts"][KEY]["transactions"][0]["_ledger_id"] = "id:old-r1"
    old_ref, new_ref = f"{KEY}|id:old-r1", f"{KEY}|id:r1"

    # The file on disk holds the answer, but it could not be read.
    disk = FakeStore()
    readable = MerchantMemory(store=disk)
    readable.learn_booking(old_ref, "food", owner="Anna")
    readable.learn_series_owner("s1", "Anna", [old_ref])
    await readable.async_save()
    mgr._memory = MerchantMemory(store=disk)
    mgr._memory.writable = False

    label_store = SimpleNamespace(bookings={old_ref: ["urlaub"]}, async_save=AsyncMock())
    refunds = SimpleNamespace(manual={}, async_save=AsyncMock())
    structure = SimpleNamespace(assignments={}, async_save=AsyncMock())

    async def _labels(_hass):
        return label_store

    async def _refunds(_hass):
        return refunds

    async def _contracts(_hass):
        return SimpleNamespace(structure=structure)

    monkeypatch.setattr(labels, "async_get_label_store", _labels)
    monkeypatch.setattr(refund_store, "async_get_refund_store", _refunds)
    monkeypatch.setattr(contracts, "async_get_store", _contracts)

    await mgr.async_reprocess(force=True)

    # the writable stores followed, the renames wait for the memory
    assert label_store.bookings == {new_ref: ["urlaub"]}
    assert mgr._ledger.meta["lid_renames"] == {KEY: {"id:old-r1": "id:r1"}}

    # a later start reads the memory again: the answers follow, the renames go
    mgr._memory = readable
    await mgr._async_follow_renames(mgr._ledger.meta["lid_renames"])
    assert readable.booking_rule({"_ledger_id": "id:r1", "_account_key": KEY}) == {
        "category": "food",
        "owner": "Anna",
    }
    assert readable.series_decisions()["s1"]["ledger_ids"] == [new_ref]
    assert "lid_renames" not in mgr._ledger.meta


def test_backup_rotation_never_drops_the_newest_pre_upgrade_backup():
    p = STORAGE_KEY_LEDGER_BACKUP
    keys = [f"{p}3_t0", f"{p}4_t1", f"{p}4_t2"]
    kept, stale = _rotate_backup_keys(keys, f"{p}4_t3", 4)
    assert kept == [f"{p}3_t0", f"{p}4_t1", f"{p}4_t2", f"{p}4_t3"] and stale == []
    kept, stale = _rotate_backup_keys(kept, f"{p}4_t4", 4)
    assert kept == [f"{p}3_t0", f"{p}4_t2", f"{p}4_t3", f"{p}4_t4"] and stale == [f"{p}4_t1"]
    # the next upgrade replaces the pinned one: v4 → v5 backup is now the newest
    kept, stale = _rotate_backup_keys(kept, f"{p}4_t5", 5)
    assert kept == [f"{p}4_t3", f"{p}4_t4", f"{p}4_t5"]
    assert stale == [f"{p}3_t0", f"{p}4_t2"]


@pytest.mark.asyncio
async def test_forced_rebuilds_keep_the_gap_and_rotate_timestamped_backups():
    page = {"transactions": [eb_tx("r1", "2026-02-01")]}
    client = _client(
        [
            (lambda p: "/transactions" in p, page),
            (lambda p: "/balances" in p, {"balances": []}),
        ]
    )
    raw = _archive()
    mgr = _manager(client, raw)
    await mgr.async_refresh_transactions(psu_ip="10.0.0.9")
    await raw.async_flush()
    # A booking only the ledger knows, dated after the archived window started.
    mgr._ledger.data["accounts"][KEY]["transactions"].append(booked("gap", "2099-01-01"))
    # the first rebuild crosses a version change: its backup is the pre-upgrade copy
    mgr._ledger.meta["processing_version"] = PROCESSING_VERSION - 1

    backups = []
    for _ in range(5):
        result = await mgr.async_reprocess(force=True)
        assert result["outcome"] == "rebuilt" and result["dropped"] == 0
        ids = {t["_ledger_id"] for t in mgr._ledger.transactions(KEY)}
        assert {"id:r1", "id:gap"} <= ids
        backups.append(mgr._ledger.meta["ledger_backups"][-1])

    assert len(set(backups)) == 5
    assert all(k.startswith(STORAGE_KEY_LEDGER_BACKUP) for k in backups)
    assert backups[0].startswith(f"{STORAGE_KEY_LEDGER_BACKUP}{PROCESSING_VERSION - 1}_")
    kept = mgr._ledger.meta["ledger_backups"]
    # four "Aktualisieren" clicks rotate the same-version backups, never the
    # pre-upgrade one
    assert kept == [backups[0], *backups[2:]]
    stored = mgr._credential_manager.backups
    assert stored[backups[0]].removed is False
    assert stored[backups[1]].removed is True
    assert stored[backups[2]].removed is False


# ---------------------------------------------------------------------------
# Raw archive flush never loses or overwrites snapshots
# ---------------------------------------------------------------------------


def _snapshot(at):
    return RawArchive.make_snapshot(
        bank="b", account="u", kind="balances", attended=False, http_status=200,
        response={"balances": []}, fetched_at=at,
    )


@pytest.mark.asyncio
async def test_flush_never_overwrites_an_unreadable_month():
    raw = _archive()
    month = raw._month_store("2026_03")
    month._store._data = {"enc": "not-a-token"}  # damaged / foreign key
    raw.record(_snapshot("2026-03-02T06:00:00+00:00"))
    with pytest.raises(StorageDecryptError):
        await raw.async_flush()
    assert month._store._data == {"enc": "not-a-token"}
    recovered = await raw.async_read_month("2026_03_recovered")
    assert len(recovered) == 1
    assert "2026_03_recovered" in (await raw._index_store.async_load())["months"]
    assert raw._pending == []


@pytest.mark.asyncio
async def test_a_failed_month_write_keeps_its_snapshots_queued():
    raw = _archive()
    raw.record(_snapshot("2026-02-02T06:00:00+00:00"))
    raw.record(_snapshot("2026-03-02T06:00:00+00:00"))
    march = raw._month_store("2026_03")

    async def boom(_data):
        raise OSError("disk full")

    march._store.async_save = boom
    with pytest.raises(OSError):
        await raw.async_flush()
    # February made it and is indexed; March waits for the next flush.
    assert len(await raw.async_read_month("2026_02")) == 1
    assert (await raw._index_store.async_load())["months"] == ["2026_02"]
    assert [s["fetched_at"][:7] for s in raw._pending] == ["2026-03"]

    del march._store.async_save  # the disk is back
    assert await raw.async_flush() == 1
    assert raw._pending == []
    assert len(await raw.async_read_month("2026_03")) == 1


@pytest.mark.asyncio
async def test_a_failed_index_save_is_retried_on_the_next_flush():
    raw = _archive()
    raw.record(_snapshot("2026-04-30T06:00:00+00:00"))
    real_save = raw._index_store.async_save

    async def boom(_data):
        raise OSError("transient")

    raw._index_store.async_save = boom
    with pytest.raises(OSError):
        await raw.async_flush()
    assert len(await raw.async_read_month("2026_04")) == 1  # the month file is on disk
    assert raw._pending == []  # its snapshots are not queued a second time

    raw._index_store.async_save = real_save  # the disk is back; no new April snapshot
    await raw.async_flush()
    assert (await raw._index_store.async_load())["months"] == ["2026_04"]
    assert len((await raw.async_read_all()).snapshots) == 1


# ---------------------------------------------------------------------------
# Cached balances follow the linked accounts
# ---------------------------------------------------------------------------


def _bal_entry(iban, amount):
    return {
        "iban": iban,
        "account_name": "Giro",
        "balances": [{"balanceType": "CLBD", "balanceAmount": {"amount": amount}}],
    }


@pytest.mark.asyncio
async def test_refresh_drops_balances_of_old_session_uids_and_removed_banks():
    client = _client(
        [
            (lambda p: "/transactions" in p, {"transactions": []}),
            (lambda p: "/balances" in p, {"balances": []}),
        ]
    )
    mgr = _manager(client)
    mgr._balances = {"old-uid": _bal_entry("DE00", "1"), "gone": _bal_entry("DE99", "2")}
    await mgr.async_refresh_transactions(psu_ip="10.0.0.9")
    assert set(mgr.get_cached_balances()) == {"u1"}


def test_loading_a_polluted_cache_keeps_one_entry_per_linked_account():
    mgr = _manager(_client([]))
    mgr._ledger.meta["balances"] = {
        "older-uid": _bal_entry("DE00", "1"),
        "old-uid": _bal_entry("de 00", "7"),  # newest re-link of the same IBAN
        "gone": _bal_entry("DE99", "2"),
    }
    mgr._load_state_from_ledger()
    cached = mgr.get_cached_balances()
    assert list(cached) == ["u1"]
    assert cached["u1"]["balances"][0]["balanceAmount"]["amount"] == "7"
    assert mgr._previous_balances == {"u1": 7.0}


# ---------------------------------------------------------------------------
# New-booking detection does not depend on a concurrent derive
# ---------------------------------------------------------------------------


def _day(days_ago):
    return (datetime.now(UTC) - timedelta(days=days_ago)).strftime("%Y-%m-%d")


def _refresh_manager():
    """A known account (a booking of three days ago) whose bank has one new booking."""
    mgr = _manager(
        _client(
            [
                (lambda p: "/transactions" in p, {"transactions": [eb_tx("r1", _day(1))]}),
                (lambda p: "/balances" in p, {"balances": []}),
            ]
        )
    )
    mgr._ledger.ingest(KEY, [tx("r0", _day(3))], [], date_from=None, truncated=True)
    return mgr


@pytest.mark.asyncio
async def test_new_booking_is_reported_although_a_derive_ran_in_between():
    mgr = _refresh_manager()
    load = mgr._async_load_transfer_overrides

    async def load_with_concurrent_derive():
        overrides = await load()
        mgr._derive_from_ledger(overrides)  # AI pass / answer / owner change
        return overrides

    mgr._async_load_transfer_overrides = load_with_concurrent_derive
    with patch("custom_components.finance_dashboard.events.fire_transaction_new") as fired:
        await mgr.async_refresh_transactions(psu_ip="10.0.0.9")
    assert fired.call_count == 1
    assert mgr.last_refresh_stats["new"] == 1


@pytest.mark.asyncio
async def test_same_booking_id_on_another_account_does_not_hide_a_new_one():
    mgr = _refresh_manager()
    mgr._transactions = [{"_ledger_id": "id:r1", "_account_key": "iban:OTHER",
                          "_status": "booked"}]
    with patch("custom_components.finance_dashboard.events.fire_transaction_new") as fired:
        await mgr.async_refresh_transactions(psu_ip="10.0.0.9")
    assert fired.call_count == 1
    assert mgr.last_refresh_stats["new"] == 1


# ---------------------------------------------------------------------------
# Encryption and parsing run in the executor; on-disk format unchanged
# ---------------------------------------------------------------------------


def _store(cred, hass):
    store = EncryptedStore(hass, cred, "k", 1, 1)
    store._store = FakeStore()
    return store


@pytest.mark.asyncio
async def test_save_and_load_send_the_crypto_through_the_executor():
    cred, hass = FakeCred(), FakeHass()
    store = _store(cred, hass)
    await store.async_save({"a": 1})
    assert hass.executor_calls[-1][0] == cred.encrypt_bytes
    assert isinstance(hass.executor_calls[-1][1][0], bytes)
    assert await store.async_load() == {"a": 1}
    assert hass.executor_calls[-1][0] == store._decrypt


@pytest.mark.asyncio
async def test_ledger_shaped_payload_round_trips_and_old_blobs_still_load():
    cred = FakeCred()
    store = _store(cred, FakeHass())
    payload = {
        "accounts": {
            "iban:x": {
                "transactions": [{"_ledger_id": "id:1", "amount": -12.5, "tags": ["a", "b"]}],
                "balances": [{"at": "2026-03-01T06:00:00+00:00", "amount": 1234.56}],
            }
        },
        "meta": {"by_year": {2025: 1.1, 2026: [1, 2.25, None]}, "big": 2**70},
    }
    await store.async_save(payload)
    assert await store.async_load() == json.loads(json.dumps(payload))

    # A ledger written by the old inline path (encrypt_json) is still readable.
    store._store._data = {"enc": cred.encrypt_json(payload)}
    assert await store.async_load() == json.loads(json.dumps(payload))


def test_a_pending_rename_chain_is_collapsed():
    from custom_components.finance_dashboard.manager._persistence import (
        _merge_pending_renames,
    )

    pending = {"K": {"a": "b"}}
    _merge_pending_renames(pending, {"K": {"b": "c"}, "L": {"x": "y"}})
    assert pending == {"K": {"a": "c", "b": "c"}, "L": {"x": "y"}}
