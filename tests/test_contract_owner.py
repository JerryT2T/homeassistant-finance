"""A contract belongs to whoever the one ownership chain says its payments belong to.

The contracts tab, what a member may see, the household figures and the year
card must not name different owners for the same money. Invented figures only.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from custom_components.finance_dashboard import contracts as contracts_mod
from custom_components.finance_dashboard.budget_plan import BudgetPlan, CostPosition
from custom_components.finance_dashboard.const import OWNER_SHARED
from custom_components.finance_dashboard.contracts import (
    Contract,
    aggregate_view,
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
from tests.test_contracts import _loans, blank_store, monthly
from tests.test_home_insight import _contract
from tests.test_numbers_overhaul import _ledger_manager, _manager, tx

TODAY = date(2026, 4, 20)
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
