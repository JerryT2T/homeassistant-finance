"""Owner answers: no silent loss, scoped per account, no removed person (invented data)."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from custom_components.finance_dashboard.categorizer import TransactionCategorizer
from custom_components.finance_dashboard.data_store import Ledger
from custom_components.finance_dashboard.manager import FinanceDashboardManager
from custom_components.finance_dashboard.manager._ownership import OwnershipMixin
from custom_components.finance_dashboard.manager._questions import QuestionsMixin
from custom_components.finance_dashboard.merchants import MerchantMemory
from custom_components.finance_dashboard.plan_match import resolve_owner
from tests.fakes import FakeStore
from tests.test_numbers_overhaul import _ledger_manager, tx

NOW = datetime(2026, 10, 28, 12, 0).astimezone()
FRONTEND = Path(__file__).parent.parent / "custom_components" / "finance_dashboard" / "frontend"


async def _noop(*_a, **_k):
    return None


def _booking(lid, akey, creditor="Unknown Kiosk", category="other"):
    return {
        "_ledger_id": lid,
        "_account_key": akey,
        "creditorName": creditor,
        "remittanceInformationUnstructured": "",
        "transactionAmount": {"amount": "-5", "currency": "EUR"},
        "bookingDate": "2026-10-20",
        "category": category,
        "_account_type": "shared",
        "_account_person": "",
        "_status": "booked",
    }


# --- #11: a category answer keeps an earlier owner correction ---------------


class _QMgr(QuestionsMixin):
    def __init__(self, txs):
        self._memory = MerchantMemory(store=FakeStore())
        self._categorizer = TransactionCategorizer(memory=self._memory)
        self._transactions = txs
        self._transfer_overrides = {}
        self._accounts = [{"id": "s", "type": "shared", "person": ""}]
        self.persons = [{"name": "Anna"}, {"name": "Ben"}]
        self._demo_mode = False
        self._hass = MagicMock()

    def _derive_from_ledger(self, _o=None):
        for t in self._transactions:
            t["category"], t["_owner_override"] = self._categorizer.resolve(t)


def _answer(m, reach="booking", **kw):
    with patch("custom_components.finance_dashboard.manager._questions.dt_util") as du:
        du.now.return_value = NOW
        if reach == "booking":
            kw.setdefault("bookings", [m._memory.booking_ref(t) for t in m._transactions])
        return asyncio.run(m.async_answer_question(
            question_id="unknown kiosk", category="food", reach=reach, user_id="u1", **kw))


def test_booking_answer_without_owner_keeps_the_owner_correction() -> None:
    booking = _booking("L1", "k")
    m = _QMgr([booking])
    m._memory.set_booking_owner(m._memory.booking_ref(booking), "Anna")
    m._derive_from_ledger()
    assert booking["category"] == "other" and booking["_owner_override"] == "Anna"

    _answer(m)  # the owner row was not touched: no owner in the request

    assert m._memory.booking_rule(booking) == {"category": "food", "owner": "Anna"}
    assert booking["category"] == "food" and booking["_owner_override"] == "Anna"


def test_booking_answer_with_like_the_account_clears_the_owner() -> None:
    booking = _booking("L1", "k")
    m = _QMgr([booking])
    m._memory.set_booking_owner(m._memory.booking_ref(booking), "Anna")
    m._derive_from_ledger()

    _answer(m, owner="")  # an explicit click on "like the account"

    assert m._memory.booking_rule(booking) == {"category": "food"}
    assert booking["_owner_override"] is None


def test_merchant_answer_without_owner_keeps_the_merchant_owner() -> None:
    # "für alle von Kiosk merken: Anna", then the category on the default reach
    booking = _booking("L1", "k")
    m = _QMgr([booking])
    m._memory.set_merchant_owner("unknown kiosk", "Anna")
    m._derive_from_ledger()
    assert booking["category"] == "other" and booking["_owner_override"] == "Anna"

    _answer(m, reach="merchant")  # the owner row was not touched

    assert m._memory.known_merchants()["unknown kiosk"] == {"category": "food", "owner": "Anna"}
    assert booking["category"] == "food" and booking["_owner_override"] == "Anna"


def test_merchant_answer_with_like_the_account_clears_the_merchant_owner() -> None:
    booking = _booking("L1", "k")
    m = _QMgr([booking])
    m._memory.set_merchant_owner("unknown kiosk", "Anna")
    m._derive_from_ledger()

    _answer(m, reach="merchant", owner="")

    assert m._memory.known_merchants()["unknown kiosk"] == {"category": "food"}
    assert booking["_owner_override"] is None


def test_merchant_answer_with_a_picked_owner_replaces_the_merchant_owner() -> None:
    booking = _booking("L1", "k")
    m = _QMgr([booking])
    m._memory.set_merchant_owner("unknown kiosk", "Anna")

    _answer(m, reach="merchant", owner="Ben")

    assert m._memory.known_merchants()["unknown kiosk"] == {"category": "food", "owner": "Ben"}


def test_question_card_sends_an_owner_only_when_one_was_picked() -> None:
    src = (FRONTEND / "fd-questions.js").read_text(encoding="utf-8")
    assert "if (this._ownerTouched) body.owner = this._owner;" in src
    assert 'this._reach === "booking") body.owner' not in src
    # a click on an owner chip marks it, every new card starts untouched
    assert "this._owner = t.dataset.owner; this._ownerTouched = true;" in src
    assert src.count("this._ownerTouched = false") >= 2


def test_removing_a_person_drops_their_card_rows_in_settings() -> None:
    src = (FRONTEND / "fd-settings.js").read_text(encoding="utf-8")
    body = src[src.index("  _removePerson(p) {"):src.index("  _color(name) {")]
    assert "this._draft.cards" in body and "c.person !== p.name" in body


# --- #29: one-off answers are keyed by account and ledger id ----------------


class _OMgr(OwnershipMixin):
    def __init__(self, txs):
        self._memory = MerchantMemory(store=FakeStore())
        self._memory.async_save = _noop
        self._demo_mode = False
        self._transactions = txs
        self.persons = [{"name": "Anna"}, {"name": "Ben"}]
        self._accounts = []
        self.derived = 0

    def _valid_owners(self):
        return FinanceDashboardManager._valid_owners(self)

    async def async_apply_owner_change(self):
        self.derived += 1


def test_owner_correction_on_one_account_leaves_the_same_id_on_another() -> None:
    # two partners' legs with the same fingerprint id, on two accounts
    anna_leg, ben_leg = _booking("fp:same", "k1"), _booking("fp:same", "k2")
    m = _OMgr([anna_leg, ben_leg])
    asyncio.run(m.async_correct_owner(ledger_id="k1|fp:same", owner="Anna", reach="booking"))
    assert m._memory.booking_rule(anna_leg) == {"category": None, "owner": "Anna"}
    assert m._memory.booking_rule(ben_leg) is None


def test_category_answer_is_scoped_per_account() -> None:
    mem = MerchantMemory(store=FakeStore())
    mem.learn_booking("k1|fp:same", "food")
    assert mem.booking_rule(_booking("fp:same", "k1")) == {"category": "food"}
    assert mem.booking_rule(_booking("fp:same", "k2")) is None


def test_rename_follows_one_account_only() -> None:
    mem = MerchantMemory(store=FakeStore())
    mem.learn_booking("k1|old", "food")
    mem.learn_booking("k2|old", "health")
    assert mem.rename_bookings({"k1|old": "k1|new"})
    assert mem.booking_rule(_booking("new", "k1")) == {"category": "food"}
    assert mem.booking_rule(_booking("old", "k2")) == {"category": "health"}
    assert mem.rename_bookings({"k3|x": "k3|y"}) is False


def _legacy_memory():
    store = FakeStore()
    store._data = {"bookings": {
        "fp:same": {"category": "food", "owner": "Anna"},  # held by two accounts
        "id:one": {"category": None, "owner": "Ben"},     # held by one
        "id:gone": {"category": "health"},                 # held by none any more
    }}
    mem = MerchantMemory(store=store)
    asyncio.run(mem.async_load())
    return mem, store


def test_old_bare_id_answers_still_apply_until_rekeyed() -> None:
    mem, _store = _legacy_memory()
    assert mem.bookings_scoped is False
    assert mem.booking_rule(_booking("id:one", "k1")) == {"category": None, "owner": "Ben"}
    # a new answer keeps the old owner and is stored scoped
    mem.learn_booking("k1|id:one", "food")
    assert mem.booking_rule(_booking("id:one", "k1")) == {"category": "food", "owner": "Ben"}
    # a rename before the re-keying still moves the bare answer
    assert mem.rename_bookings({"k2|id:gone": "k2|id:back"})
    assert mem.booking_rule(_booking("id:back", "k9")) == {"category": "health"}


def test_an_owner_change_before_rekeying_keeps_the_old_category_answer() -> None:
    mem, _store = _legacy_memory()
    mem.set_booking_owner("k1|id:gone", "Anna")
    assert mem.booking_rule(_booking("id:gone", "k1")) == {"category": "health", "owner": "Anna"}
    assert "id:gone" in mem._data["bookings"]  # another holder keeps the bare answer
    # removing the owner reaches the old bare owner too
    mem.set_booking_owner("k1|id:one", None)
    assert mem.booking_rule(_booking("id:one", "k1")) is None
    assert mem.scope_bookings({"id:one": ["k1"], "id:gone": ["k1"]})
    assert mem._data["bookings"]["k1|id:gone"] == {"category": "health", "owner": "Anna"}


def test_rekeying_copies_to_every_holder_drops_orphans_and_runs_once() -> None:
    mem, store = _legacy_memory()
    mem.learn_booking("k1|id:one", "food")  # newer than the bare answer
    assert mem.scope_bookings({"fp:same": ["k1", "k2"], "id:one": ["k1"]})
    assert mem._data["bookings"] == {
        "k1|fp:same": {"category": "food", "owner": "Anna"},
        "k2|fp:same": {"category": "food", "owner": "Anna"},
        "k1|id:one": {"category": "food", "owner": "Ben"},
    }
    assert mem.bookings_scoped is True
    assert mem.scope_bookings({"fp:same": ["k3"]}) is False
    # from now on an answer reaches one account only
    mem.set_booking_owner("k2|fp:same", "Ben")
    assert mem.booking_rule(_booking("fp:same", "k1"))["owner"] == "Anna"
    asyncio.run(mem.async_save())
    again = MerchantMemory(store=store)
    asyncio.run(again.async_load())
    assert again.bookings_scoped is True and "fp:same" not in again._data["bookings"]


def test_a_fresh_memory_is_scoped_from_the_start() -> None:
    mem = MerchantMemory(store=FakeStore())
    asyncio.run(mem.async_load())
    assert mem.bookings_scoped is True


def test_manager_rekeys_against_the_loaded_ledger_once() -> None:
    mgr = FinanceDashboardManager.__new__(FinanceDashboardManager)
    mgr._ledger = Ledger(None)
    mgr._ledger.data["accounts"] = {
        "k1": {
            "transactions": [{"_ledger_id": "fp:same"}, {"_ledger_id": "id:one"}],
            "balances": [],
        },
        "k2": {"transactions": [{"_ledger_id": "fp:same"}], "balances": []},
    }
    mgr._ledger_writable = True
    mgr._memory, store = _legacy_memory()
    asyncio.run(mgr._async_scope_booking_answers())
    assert set(store._data["bookings"]) == {"k1|fp:same", "k2|fp:same", "k1|id:one"}
    assert store._data["bookings_scoped"] is True


def test_manager_keeps_old_keys_without_a_readable_ledger() -> None:
    mgr = FinanceDashboardManager.__new__(FinanceDashboardManager)
    mgr._ledger = Ledger(None)
    mgr._ledger_writable = False
    mgr._memory, store = _legacy_memory()
    asyncio.run(mgr._async_scope_booking_answers())
    assert mgr._memory.bookings_scoped is False and "fp:same" in store._data["bookings"]


# --- #28: a removed person never owns a booking -----------------------------


def test_owner_rules_naming_a_removed_person_fall_back_to_the_chain(monkeypatch) -> None:
    import custom_components.finance_dashboard.account_identity as identity

    monkeypatch.setattr(identity, "account_key", lambda a: f"key-{a.get('id')}")
    by_merchant = tx("a1", -10, 3, "Kiosk Ben")
    by_booking = tx("a1", -11, 4, "Bakery")
    by_series = tx("a1", -12, 5, "Gym")
    kept = tx("a1", -13, 6, "Cinema")
    mgr = _ledger_manager({"a1": [by_merchant, by_booking, by_series, kept]})
    # Ben was removed in the settings; Anna and Max own accounts and stay
    mgr._entry.data["persons"] = [{"name": "Anna"}, {"name": "Max"}]
    mem = MerchantMemory(store=FakeStore())
    mem.set_merchant_owner("kiosk ben", "Ben")
    mem.set_booking_owner(f"key-a1|{by_booking['_ledger_id']}", "Ben")
    mem.learn_series_owner("series:gym", "Ben", [f"key-a1|{by_series['_ledger_id']}"])
    mem.set_merchant_owner("cinema", "Max")
    mgr._memory = mem

    rows = {r["_ledger_id"]: r for r in mgr._derive_from_ledger({})}

    for row in (by_merchant, by_booking, by_series):
        derived = rows[row["_ledger_id"]]
        assert derived["_owner_override"] is None and derived["_series_owner"] is None
        assert resolve_owner(derived, None) == "Anna"  # the account's owner
    assert rows[kept["_ledger_id"]]["_owner_override"] == "Max"
    assert "Ben" not in {resolve_owner(r, None) for r in rows.values()}


def test_removing_a_person_without_an_account_re_derives(monkeypatch) -> None:
    import custom_components.finance_dashboard.account_identity as identity

    monkeypatch.setattr(identity, "account_key", lambda a: f"key-{a.get('id')}")
    row = tx("a1", -10, 3, "Kiosk Ben")
    mgr = _ledger_manager({"a1": [row]})
    accounts = [dict(a) for a in mgr._accounts]
    mgr._entry.data = {
        "persons": [{"name": "Anna", "ha_users": []}, {"name": "Ben", "ha_users": []}],
        "accounts": accounts,
    }

    def update_entry(entry, data):
        entry.data = data

    mgr._hass.config_entries.async_update_entry = update_entry
    mem = MerchantMemory(store=FakeStore())
    mem.set_merchant_owner("kiosk ben", "Ben")  # Ben owns no account, only this rule
    mgr._memory = mem
    assert resolve_owner(mgr._derive_from_ledger({})[0], None) == "Ben"

    # a nickname alone changes no owner: no re-derive
    body = {"persons": [{"name": "Anna", "display_name": "Annie"}, {"name": "Ben"}],
            "accounts": []}
    assert FinanceDashboardManager.async_set_assignments(mgr, body, []) is False

    body = {"persons": [{"name": "Anna", "display_name": "Annie"}], "accounts": []}
    assert FinanceDashboardManager.async_set_assignments(mgr, body, []) is True
    rows = mgr._derive_from_ledger({})  # what async_apply_owner_change runs
    assert "Ben" not in {resolve_owner(r, None) for r in rows}


@pytest.mark.parametrize("owner", ["shared", "__shared__"])
def test_shared_owner_rules_stay_valid(monkeypatch, owner) -> None:
    import custom_components.finance_dashboard.account_identity as identity

    monkeypatch.setattr(identity, "account_key", lambda a: f"key-{a.get('id')}")
    row = tx("a1", -10, 3, "Streaming")
    mgr = _ledger_manager({"a1": [row]})
    mem = MerchantMemory(store=FakeStore())
    mem.set_merchant_owner("streaming", owner)
    mgr._memory = mem
    assert mgr._derive_from_ledger({})[0]["_owner_override"] == owner
