"""A contract belongs to whoever the one ownership chain says its payments belong to.

The contracts tab, what a member may see, the household figures and the year
card must not name different owners for the same money. Invented figures only.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.finance_dashboard import contracts as contracts_mod
from custom_components.finance_dashboard.budget_plan import BudgetPlan, CostPosition
from custom_components.finance_dashboard.const import OWNER_SHARED
from custom_components.finance_dashboard.contracts import (
    Contract,
    aggregate_view,
    answer_contract_owner,
    build_contracts,
    visible_to,
)
from custom_components.finance_dashboard.home import build_home
from custom_components.finance_dashboard.household_summary import (
    Classifier,
    figures,
    owner_fields,
    owner_lookup,
)
from custom_components.finance_dashboard.labels import apply_contract_owners, contract_owners
from custom_components.finance_dashboard.manager import _review
from custom_components.finance_dashboard.merchants import MerchantMemory
from tests.fakes import FakeStore
from tests.test_contracts import _loans, blank_store, monthly
from tests.test_home_insight import _contract
from tests.test_numbers_overhaul import _ledger_manager, _manager, tx

TODAY = date(2026, 4, 20)
FRONTEND = Path(contracts_mod.__file__).parent / "frontend"
LAST_CYCLE = (date(2026, 4, 1), date(2026, 4, 30))

ANNA = {"_account_type": "personal", "_account_person": "Anna"}
ANNA_AND_HOUSEHOLD = {**ANNA, "_account_household_use": True}
HOUSEHOLD = {"_account_type": "shared", "_account_person": ""}


def _rows(stamp: dict, *, category: str = "media", **extra) -> list[dict]:
    rows = monthly([-12.99] * 4, name="Streamly", category=category, **stamp, **extra)
    for i, row in enumerate(rows):
        row.update(_ledger_id=f"s{i}", _account_key="acc0")
    return rows


def _build(rows, store=None, clf=None) -> list[dict]:
    clf = clf or Classifier(None, None)
    return build_contracts(
        rows, store or blank_store(), today=TODAY, owner_of=lambda t: owner_fields(clf, t)
    )


def _one(rows, store=None, clf=None) -> dict:
    (item,) = _build(rows, store, clf)
    return item


def _plan(owner: str) -> Classifier:
    position = CostPosition(id="p", name="Streamly Abo", owner=owner, amount=12.99)
    return Classifier(BudgetPlan(persons=["Anna", "Max"], positions=[position]), None)


def _series_of(rows, **stamp) -> list[dict]:
    return [{**row, **stamp} for row in rows]


@pytest.mark.parametrize(
    ("rows", "clf", "owner"),
    [
        (_rows(ANNA), None, "Anna"),
        (_rows(HOUSEHOLD), None, "shared"),
        (_rows({"_account_type": "personal", "_account_person": ""}), None, ""),
        # a merchant rule, whichever account paid
        (_rows(ANNA, _owner_override="shared", _owner_scope="merchant"), None, "shared"),
        (_rows(HOUSEHOLD, _owner_override="Anna", _owner_scope="merchant"), None, "Anna"),
        # a matched plan position
        (_rows(ANNA), _plan(OWNER_SHARED), "shared"),
        (_rows(HOUSEHOLD), _plan("Max"), "Max"),
        # an account used for the household too: decided series, category, nothing
        (_rows(ANNA_AND_HOUSEHOLD, _series_owner="Max"), None, "Max"),
        (_rows(ANNA_AND_HOUSEHOLD, category="housing_warm"), None, "shared"),
        (_rows(ANNA_AND_HOUSEHOLD), None, "Anna"),
    ],
)
def test_the_contract_has_the_owner_its_payments_count_for(rows, clf, owner) -> None:
    item = _one(rows, clf=clf)
    assert item["owner"] == owner
    counted = figures(rows, LAST_CYCLE, clf or Classifier(None, None))["owners"]
    spelled = {OWNER_SHARED: "shared", "open": ""}
    assert [spelled.get(o, o) for o in counted] == [owner]


def test_a_correction_of_the_newest_payment_moves_the_contract() -> None:
    rows = _rows(HOUSEHOLD)
    rows[-1].update(_owner_override="Anna", _owner_scope="booking")
    assert _one(rows)["owner"] == "Anna"
    assert _one(list(reversed(rows)))["owner"] == "Anna"  # the ledger lists newest first
    rows[-1].update(_owner_override=None)
    rows[0].update(_owner_override="Anna", _owner_scope="booking")  # an old one-off
    assert _one(rows)["owner"] == "shared"


def test_without_a_classifier_the_chain_still_decides() -> None:
    rows = _rows(ANNA, _owner_override="shared", _owner_scope="merchant")
    (item,) = build_contracts(rows, blank_store(), today=TODAY)
    assert item["owner"] == "shared"
    assert owner_lookup(None)(rows[0])["owner"] == "shared"


# --- what a member sees --------------------------------------------------------


def test_member_visibility_follows_the_chain() -> None:
    ruled_shared = _one(_rows(ANNA, _owner_override="shared", _owner_scope="merchant"))
    assert visible_to(ruled_shared, "Max")
    annas = _one(_rows(HOUSEHOLD, _owner_override="Anna", _owner_scope="merchant"))
    assert not visible_to(annas, "Max") and visible_to(annas, "Anna")
    assert visible_to(_one(_rows(ANNA), clf=_plan(OWNER_SHARED)), "Max")


def test_a_contract_only_the_ai_calls_shared_stays_private() -> None:
    item = _one(_rows(ANNA_AND_HOUSEHOLD, _ai_tendency="shared"))
    assert item["owner"] == "shared"  # it counts for the household, as in the summary
    assert visible_to(item, "Anna")
    assert not visible_to(item, "Max") and not visible_to(item, None)
    assert "owner_private" not in aggregate_view(item)
    # a person's answer makes it everybody's
    confirmed = _one(_rows(ANNA_AND_HOUSEHOLD, _ai_tendency="shared", _series_owner="shared"))
    assert visible_to(confirmed, "Max")


def test_the_notice_event_keeps_a_contract_only_the_ai_calls_shared_private() -> None:
    fired = []
    hass = SimpleNamespace(bus=SimpleNamespace(async_fire=lambda _e, data: fired.append(data)))
    due = {
        "id": "c", "creditor": "Streamly", "owner": "shared", "status": "active",
        "notice_due_soon": True, "next_deadline": "2026-05-01", "effective_end": "2026-06-01",
        "days_until_deadline": 11,
    }
    for item in ({**due, "owner_private": "Anna"}, {**due, "id": "d", "owner_private": ""}):
        contracts_mod._fire_notice_due(hass, SimpleNamespace(notified=set()), [item])
    assert [event["owner"] for event in fired] == ["Anna", "shared"]


def test_home_does_not_name_an_ai_only_shared_contract_to_another_member() -> None:
    now = datetime(2026, 6, 20, 12, 0).astimezone()
    inputs = {"contracts": [_contract(owner_private="Anna")], "benchmark": []}

    def insight(person: str, admin: bool):
        return build_home(
            accounts=[], transactions=[], plan=None, pots=[], recurring=[], banks=[],
            as_of=now, now=now, person=person, view="household", horizon="cycle",
            insight_inputs=inputs, include_recent=admin,
        )["insight"]

    assert insight("Max", False) is None
    assert insight("Anna", False)["kind"] == "price"
    assert insight("Max", True)["kind"] == "price"


# --- the owner set in the contract sheet reaches the bookings --------------------


def test_the_sheets_owner_counts_for_the_bookings_too() -> None:
    rows = _rows(HOUSEHOLD, _owner_override="shared", _owner_scope="merchant")
    store = blank_store()
    sid = _one(rows, store)["id"]
    store.contracts[sid] = Contract(sid, owner="Anna")
    contracts = _build(rows, store)
    apply_contract_owners(rows, contract_owners(contracts))
    clf = Classifier(None, None)
    assert set(figures(rows, LAST_CYCLE, clf)["owners"]) == {"Anna"} == {contracts[0]["owner"]}
    assert owner_fields(clf, rows[-1])["owner_source"] == "contract"

    # a correction of one booking still wins
    rows[-1].update(_owner_override="Max", _owner_scope="booking")
    assert owner_fields(clf, rows[-1])["owner"] == "Max"
    rows[-1].update(_owner_override="shared", _owner_scope="merchant")

    # taken back: the stamp of the last read must not keep it alive
    store.contracts[sid].apply({"owner": None})
    contracts = _build(rows, store)
    assert contracts[0]["owner"] == "shared"
    apply_contract_owners(rows, contract_owners(contracts))
    assert all("_contract_owner" not in row for row in rows)


def test_candidates_and_manual_contracts_stamp_nothing() -> None:
    base = {"ledger_ids": ["k"], "contract": {"stored": {"owner": "shared"}}}
    assert contract_owners([{**base, "id": "a"}]) == {"k": "shared"}
    assert contract_owners([{**base, "id": "a", "candidate": True}]) == {}
    assert contract_owners([{**base, "id": "a", "source": "manual"}]) == {}
    assert contract_owners([{"id": "a", "ledger_ids": ["k"], "owner": "Anna"}]) == {}


def test_two_contracts_of_one_payee_keep_their_owners() -> None:
    rows = [
        {**row, **HOUSEHOLD, "_ledger_id": f"l{i}", "_account_key": "acc0"}
        for i, row in enumerate(_loans())
    ]
    store = blank_store()
    big, small = _build(rows, store)
    store.contracts[small["id"]] = Contract(small["id"], owner="Max")
    contracts = _build(rows, store)
    apply_contract_owners(rows, contract_owners(contracts))
    assert {c["id"]: c["owner"] for c in _build(rows, store)} == {
        big["id"]: "shared", small["id"]: "Max",
    }
    stamped = {row["transactionAmount"]["amount"] for row in rows if row.get("_contract_owner")}
    assert stamped == {"-180"}


def test_the_manager_stamps_once_and_ignores_a_removed_person() -> None:
    row = tx("a1", -12, 3, "Abo")
    key = f"{row['_account_key']}|{row['_ledger_id']}"
    mgr = _manager([row])

    def contracts(owner):
        return [{"id": "c", "ledger_ids": [key], "contract": {"stored": {"owner": owner}}}]

    mgr.remember_contract_categories(contracts("Max"))
    assert row["_contract_owner"] == "Max"
    rev = mgr._contract_cat_rev
    mgr.remember_contract_categories(contracts("Max"))
    assert mgr._contract_cat_rev == rev
    mgr.remember_contract_categories(contracts("Niemand"))
    assert "_contract_owner" not in row and mgr._contract_cat_rev == rev + 1


def test_the_owner_of_a_removed_person_falls_back_to_the_payments() -> None:
    rows, store = _rows(HOUSEHOLD), blank_store()
    sid = _one(rows, store)["id"]
    store.contracts[sid] = Contract(sid, owner="Max")

    def owner(valid) -> str:
        (item,) = build_contracts(
            rows, store, today=TODAY, owner_of=owner_lookup(None), valid_owners=valid
        )
        return item["owner"]

    assert owner(None) == owner({"shared", "Max"}) == "Max"
    assert owner({"shared", "Anna"}) == "shared"


async def test_removing_a_person_changes_the_cached_owner() -> None:
    rows = [
        tx("s1", -12.99, 1, "Streamly", bookingDate=day.isoformat())
        for day in (date.today() - timedelta(days=30 * n) for n in (4, 3, 2, 1))
    ]
    mgr = _manager(rows, persons=[{"name": "Gast"}])
    store = blank_store()
    store.structure = None
    store.async_save_if_changed = AsyncMock()
    with patch.object(contracts_mod, "async_get_store", AsyncMock(return_value=store)):
        (found,) = await mgr.async_contracts()
        store.contracts[found["id"]] = Contract(found["id"], owner="Gast")
        (before,) = await mgr.async_contracts()
        mgr._entry.data["persons"] = []
        (after,) = await mgr.async_contracts()
    assert (before["owner"], after["owner"]) == ("Gast", "shared")


def test_a_rederive_keeps_the_contract_owner(monkeypatch) -> None:
    import custom_components.finance_dashboard.account_identity as identity

    monkeypatch.setattr(identity, "account_key", lambda a: f"key-{a.get('id')}")
    row = tx("a1", -12, 3, "Abo")
    mgr = _ledger_manager({"a1": [row]})
    key = f"key-a1|{row['_ledger_id']}"
    mgr._contract_owners = {key: "Max"}
    assert mgr._derive_from_ledger({})[0]["_contract_owner"] == "Max"
    mgr._contract_owners = {key: "Niemand"}  # a person removed since
    assert "_contract_owner" not in mgr._derive_from_ledger({})[0]


async def test_a_plan_edit_changes_the_cached_owner() -> None:
    rows = [
        tx("s1", -12.99, 1, "Streamly", bookingDate=day.isoformat())
        for day in (date.today() - timedelta(days=30 * n) for n in (4, 3, 2, 1))
    ]
    mgr = _manager(rows)
    store = blank_store()
    store.structure = None
    store.async_save_if_changed = AsyncMock()
    with patch.object(contracts_mod, "async_get_store", AsyncMock(return_value=store)):
        (before,) = await mgr.async_contracts()
        mgr.budget_plan.upsert_position(
            CostPosition(id="p", name="Streamly Abo", owner="Anna", amount=12.99)
        )
        (after,) = await mgr.async_contracts()
    assert (before["owner"], after["owner"]) == ("shared", "Anna")


# --- a later answer beats the owner set in the sheet -----------------------------


def test_a_later_answer_replaces_the_sheets_owner_only_where_it_reaches() -> None:
    rows = [
        {**row, **HOUSEHOLD, "_ledger_id": f"l{i}", "_account_key": "acc0"}
        for i, row in enumerate(_loans())
    ]
    store = blank_store()
    contracts = _build(rows, store)
    big, small = contracts
    store.contracts[small["id"]] = Contract(small["id"], owner="Max")
    assert not answer_contract_owner(store, contracts, set(big["ledger_ids"]), "Anna")
    assert not answer_contract_owner(store, contracts, set(), None, series_id=big["id"])
    assert store.contracts[small["id"]].owner == "Max"

    assert answer_contract_owner(store, contracts, {small["ledger_ids"][0]}, "Anna")
    assert store.contracts[small["id"]].owner == "Anna"
    assert not answer_contract_owner(store, contracts, {small["ledger_ids"][0]}, "Anna")
    assert big["id"] not in store.contracts  # one nobody decided stays automatic

    assert answer_contract_owner(store, contracts, set(), None, series_id=small["id"])
    assert small["id"] not in store.contracts
    store.contracts[small["id"]] = Contract(small["id"], owner="Max", kind="contract")
    assert answer_contract_owner(store, contracts, set(), None, series_id=small["id"])
    assert store.contracts[small["id"]].to_dict()["kind"] == "contract"


def test_a_later_answer_leaves_manual_contracts_and_moved_bookings_alone() -> None:
    store = blank_store()
    store.contracts = {"m": Contract("m", owner="shared"), "c": Contract("c", owner="Max")}
    contracts = [
        {"id": "m", "source": "manual", "ledger_ids": ["k"]},
        {"id": "c", "source": "detected", "ledger_ids": ["k"]},
    ]
    store.structure = type("S", (), {"assignments": {"k": "c"}})()
    assert not answer_contract_owner(store, contracts, {"k"}, "Anna")
    store.structure.assignments = {}
    assert answer_contract_owner(store, contracts, {"k"}, "Anna")
    assert {sid: c.owner for sid, c in store.contracts.items()} == {"m": "shared", "c": "Anna"}


@pytest.fixture
async def sheet(monkeypatch):
    """A manager over Anna's contract, whose sheet says Max: ``(manager, store, contract id)``."""
    import custom_components.finance_dashboard.account_identity as identity

    monkeypatch.setattr(identity, "account_key", lambda a: f"key-{a.get('id')}")
    days = [date.today() - timedelta(days=30 * n) for n in (4, 3, 2, 1)]
    mgr = _ledger_manager(
        {"a1": [tx("a1", -12.99, 1, "Streamly", bookingDate=d.isoformat()) for d in days]}
    )
    mgr._memory = MerchantMemory(store=FakeStore())
    mgr._push_coordinator = AsyncMock()
    store = blank_store()
    store.structure = None
    store.async_save = AsyncMock()
    store.async_save_if_changed = AsyncMock()
    monkeypatch.setattr(contracts_mod, "async_get_store", AsyncMock(return_value=store))
    mgr._derive_from_ledger({})
    (item,) = await mgr.async_contracts()
    store.contracts[item["id"]] = Contract(item["id"], owner="Max")
    await mgr.async_apply_owner_change()
    assert await _owners_everywhere(mgr) == {"Max"}
    return mgr, store, item["id"]


async def _owners_everywhere(mgr) -> set[str]:
    """The owner of every booking and of the contract they make up."""
    clf = Classifier(None, None)
    (item,) = await mgr.async_contracts()
    return {owner_fields(clf, row)["owner"] for row in mgr._transactions} | {item["owner"]}


async def test_the_owner_chip_beats_the_sheets_owner(sheet) -> None:
    mgr, store, _sid = sheet
    booking = mgr._transactions[0]["_ledger_id"]
    await mgr.async_correct_owner(ledger_id=booking, owner="shared", reach="merchant")
    assert await _owners_everywhere(mgr) == {"shared"}
    store.async_save.assert_awaited_once()

    # the sheet again, later: now it is the sheet that wins
    store.contracts[_sid] = Contract(_sid, owner="Max")
    await mgr.async_apply_owner_change()
    assert await _owners_everywhere(mgr) == {"Max"}

    # "Automatisch" for the whole merchant: the account decides again
    await mgr.async_correct_owner(ledger_id=booking, owner=None, reach="merchant")
    assert await _owners_everywhere(mgr) == {"Anna"}


async def test_one_corrected_booking_leaves_the_contract_alone(sheet) -> None:
    mgr, store, sid = sheet
    await mgr.async_correct_owner(
        ledger_id=mgr._transactions[-1]["_ledger_id"], owner="shared", reach="booking"
    )
    assert store.contracts[sid].owner == "Max"
    store.async_save.assert_not_awaited()


async def test_a_series_decision_beats_the_sheets_owner(sheet) -> None:
    mgr, _store, sid = sheet
    await mgr.async_set_series_owner(series_id=sid, owner="shared")
    assert await _owners_everywhere(mgr) == {"shared"}
    await mgr.async_set_series_owner(series_id=sid, owner=None)
    assert await _owners_everywhere(mgr) == {"Anna"}


async def test_the_review_beats_the_sheets_owner(sheet, monkeypatch) -> None:
    mgr, _store, sid = sheet
    monkeypatch.setattr(_review, "_refund_allocations_of", lambda _m: {})
    monkeypatch.setattr(mgr, "_classifier", lambda: Classifier(None, None))
    refs = [f"{t['_account_key']}|{t['_ledger_id']}" for t in mgr._transactions]
    monkeypatch.setattr(mgr, "_review_window", lambda *_a: None)
    for kind, key, owner in (("series", sid, "shared"), ("merchant", "streamly", "Anna")):
        group = {"group_id": f"{kind}:{key}", "ledger_refs": refs}
        monkeypatch.setattr(_review.rv, "expense_groups", lambda *_a, g=group: [g])
        await mgr.async_review_confirm(group_id=group["group_id"], kind=kind, owner=owner)
        assert await _owners_everywhere(mgr) == {owner}


@pytest.fixture
async def review(sheet, monkeypatch):
    """``sheet`` with nothing set on the contract, and the real review groups."""
    mgr, store, sid = sheet
    store.contracts.pop(sid)
    await mgr.async_apply_owner_change()
    assert await _owners_everywhere(mgr) == {"Anna"}
    monkeypatch.setattr(_review, "_refund_allocations_of", lambda _m: {})
    window = (date.today() - timedelta(days=365), date.today())
    monkeypatch.setattr(mgr, "_review_window", lambda *_a: window)
    return mgr, store, sid


async def test_a_series_owner_picked_in_the_review_counts_and_reaches_new_payments(review) -> None:
    mgr, _store, sid = review
    await mgr.async_review_confirm(group_id=f"series:{sid}", kind="series", owner="Max")
    assert mgr._memory.series_decisions()[sid]["owner"] == "Max"
    assert await _owners_everywhere(mgr) == {"Max"}

    new = tx("a1", -12.99, 1, "Streamly", bookingDate=date.today().isoformat())
    once = tx("a1", -80, 1, "Streamly", bookingDate=(date.today() - timedelta(days=13)).isoformat())
    (rows,) = [a["transactions"] for a in mgr._ledger.data["accounts"].values()]
    rows += [new, once]
    await mgr.async_apply_owner_change()
    by_id = {t["_ledger_id"]: t for t in mgr._transactions}
    assert by_id[new["_ledger_id"]]["_series_owner"] == "Max"
    (item,) = [c for c in await mgr.async_contracts() if c["id"] == sid]
    for t in mgr._transactions:  # a booking outside the series is not decided with it
        inside = f"{t['_account_key']}|{t['_ledger_id']}" in item["ledger_ids"]
        assert bool(t["_series_owner"]) is inside


async def test_confirming_the_owner_the_account_gives_stores_no_series_rule(review) -> None:
    mgr, _store, sid = review
    out = await mgr.async_review_confirm(group_id=f"series:{sid}", kind="series", owner="Anna")
    assert out["confidence"] == 95
    assert mgr._memory.series_decisions() == {}
    assert "owner" in mgr._memory.review_state()["confirmed"][f"series:{sid}"]


async def test_a_merchant_rule_still_beats_a_series_decision_of_the_old_review(review) -> None:
    mgr, _store, sid = review
    refs = [f"{t['_account_key']}|{t['_ledger_id']}" for t in mgr._transactions]
    mgr._memory._data["series"][sid] = {"owner": "Max", "ledger_ids": refs}
    await mgr.async_apply_owner_change()
    assert await _owners_everywhere(mgr) == {"Anna"}  # it never counted on her own account
    mgr._memory.set_merchant_owner("streamly", "shared")
    await mgr.async_apply_owner_change()
    assert await _owners_everywhere(mgr) == {"shared"}
    await mgr.async_review_confirm(group_id=f"series:{sid}", kind="series", owner="Max")
    assert await _owners_everywhere(mgr) == {"Max"}  # picked now: it counts


async def _with_a_one_off(mgr, sid: str) -> str:
    """Add a one-off purchase at the series' payee; its ledger id."""
    once = tx("a1", -80, 1, "Streamly", bookingDate=(date.today() - timedelta(days=13)).isoformat())
    (rows,) = [a["transactions"] for a in mgr._ledger.data["accounts"].values()]
    rows.append(once)
    await mgr.async_apply_owner_change()
    (item,) = [c for c in await mgr.async_contracts() if c["id"] == sid]
    assert not any(ref.endswith(once["_ledger_id"]) for ref in item["ledger_ids"])
    return once["_ledger_id"]


async def test_a_series_confirmed_as_it_was_keeps_that_owner_from_its_merchant(review) -> None:
    mgr, _store, sid = review
    once = await _with_a_one_off(mgr, sid)
    await mgr.async_review_confirm(group_id=f"series:{sid}", kind="series", owner="Anna")
    await mgr.async_review_confirm(group_id="merchant:streamly", kind="merchant", owner="Anna")
    assert mgr._memory.series_decisions() == {}  # the same owner: nothing to keep apart
    await mgr.async_review_confirm(group_id="merchant:streamly", kind="merchant", owner="shared")
    assert mgr._memory.series_decisions()[sid]["owner"] == "Anna"
    clf = Classifier(None, None)
    owners = {t["_ledger_id"]: owner_fields(clf, t)["owner"] for t in mgr._transactions}
    assert owners.pop(once) == "shared" and set(owners.values()) == {"Anna"}


async def test_a_series_nobody_confirmed_follows_its_merchant(review) -> None:
    mgr, _store, sid = review
    await _with_a_one_off(mgr, sid)
    await mgr.async_review_confirm(group_id="merchant:streamly", kind="merchant", owner="shared")
    assert mgr._memory.series_decisions() == {}
    clf = Classifier(None, None)
    assert {owner_fields(clf, t)["owner"] for t in mgr._transactions} == {"shared"}


async def test_the_merchant_group_leaves_the_series_contract_its_owner(review) -> None:
    mgr, store, sid = review
    once = await _with_a_one_off(mgr, sid)
    store.contracts[sid] = Contract(sid, owner="Max")
    await mgr.async_apply_owner_change()
    await mgr.async_review_confirm(group_id="merchant:streamly", kind="merchant", owner="shared")
    assert store.contracts[sid].owner == "Max"
    clf = Classifier(None, None)
    owners = {t["_ledger_id"]: owner_fields(clf, t)["owner"] for t in mgr._transactions}
    assert owners.pop(once) == "shared" and set(owners.values()) == {"Max"}


async def test_a_merchant_answer_given_later_ends_the_series_decision(review) -> None:
    mgr, _store, sid = review
    await mgr.async_review_confirm(group_id=f"series:{sid}", kind="series", owner="Max")
    booking = mgr._transactions[0]["_ledger_id"]
    await mgr.async_correct_owner(ledger_id=booking, owner="shared", reach="merchant")
    assert mgr._memory.series_decisions() == {}
    assert await _owners_everywhere(mgr) == {"shared"}
    # and one corrected booking beats the series
    await mgr.async_review_confirm(group_id=f"series:{sid}", kind="series", owner="Max")
    await mgr.async_correct_owner(ledger_id=booking, owner="Anna", reach="booking")
    owners = {t["_ledger_id"]: owner_fields(Classifier(None, None), t)["owner"]
              for t in mgr._transactions}
    assert owners.pop(booking) == "Anna" and set(owners.values()) == {"Max"}


async def test_the_category_picked_for_a_series_is_the_contracts(review) -> None:
    mgr, store, sid = review
    assert {t["category"] for t in mgr._transactions} == {"other"}
    await mgr.async_review_confirm(group_id=f"series:{sid}", kind="series", category="media")
    assert store.contracts[sid].category == "media"
    store.async_save.assert_awaited()
    assert {t["category"] for t in mgr._transactions} == {"media"}
    assert mgr._memory.series_decisions() == {}  # the owner was not answered
    assert set(mgr._memory.review_state()["confirmed"][f"series:{sid}"]) == {"category"}


async def test_a_read_only_contract_file_refuses_the_category_before_any_change(review) -> None:
    from custom_components.finance_dashboard.manager._questions import QuestionError

    mgr, store, sid = review
    store.writable = False
    with pytest.raises(QuestionError) as err:
        await mgr.async_review_confirm(
            group_id=f"series:{sid}", kind="series", category="media", owner="Max"
        )
    assert err.value.code == "storage_read_only"
    assert store.contracts == {} and mgr._memory.series_decisions() == {}
    assert not mgr._memory.review_state().get("confirmed")


async def test_only_an_owner_the_question_answers_beats_the_sheets_owner(sheet) -> None:
    mgr, _store, _sid = sheet

    async def answer(**owner):
        await mgr.async_answer_question(
            question_id="streamly", category="media", reach="merchant", **owner
        )
        return await _owners_everywhere(mgr)

    assert await answer() == {"Max"}  # a category, no word about the owner
    assert await answer(owner="shared") == {"shared"}
    assert await answer(owner="") == {"Anna"}  # "Wie das Konto"


def test_the_sheet_can_hand_the_owner_back_to_automatic() -> None:
    src = (FRONTEND / "fd-contracts.js").read_text(encoding="utf-8")
    # what is compared and sent is the stored choice, never the owner the payments gave
    assert "owner: this._setOwner(c)," in src
    assert "if (d.owner !== this._setOwner(s.c)) body.owner = d.owner || null;" in src
    assert 'manual ? "" : opt("owner", "", this._autoOwnerLabel(s.c), d.owner)' in src
