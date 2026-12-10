"""A contract linked to a plan position takes its bookings there.

A position "Strom" paid to "Stadtwerke" shares no word with the booking, so the
user links the contract. Every view follows; a user's owner correction still
outranks the position. Invented figures only.
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.finance_dashboard import review as rv
from custom_components.finance_dashboard.budget_plan import BudgetPlan, CostPosition
from custom_components.finance_dashboard.const import OWNER_SHARED
from custom_components.finance_dashboard.contracts import Contract
from custom_components.finance_dashboard.data_store import strip_derived
from custom_components.finance_dashboard.home import plan_gaps
from custom_components.finance_dashboard.household_summary import Classifier, owner_fields
from custom_components.finance_dashboard.labels import (
    apply_contract_positions,
    contract_positions,
)
from custom_components.finance_dashboard.plan_match import best_position
from tests.test_contract_owner import ANNA, _one, _rows
from tests.test_contract_restore_api import _put, _store
from tests.test_contracts import monthly
from tests.test_numbers_overhaul import _ledger_manager, _manager, frozen, tx  # noqa: F401
from tests.test_wizard_backend import _contract

APRIL = (date(2026, 4, 1), date(2026, 4, 30))


def _plan() -> BudgetPlan:
    return BudgetPlan(
        persons=["Anna", "Max"],
        positions=[
            CostPosition(id="power", name="Strom", owner=OWNER_SHARED, amount=80.0),
            CostPosition(id="works", name="Stadtwerke Wasser", owner="Max", amount=30.0),
        ],
    )


def _booking(**extra) -> dict:
    return tx("a1", -80, 3, "Stadtwerke Wasser und Strom", **extra)


def _link(row: dict, position: str | None) -> list[dict]:
    key = f"{row['_account_key']}|{row['_ledger_id']}"
    contract = {"plan_position_id": position, "stored": {}}
    return [{"id": "c1", "ledger_ids": [key], "contract": contract}]


def test_the_link_beats_a_better_word_match() -> None:
    plan, row = _plan(), _booking()
    assert best_position(row, plan.positions).id == "works"
    row["_plan_position_id"] = "power"
    assert best_position(row, plan.positions).id == "power"


def test_a_position_that_is_gone_or_not_active_falls_back_to_the_words() -> None:
    plan, row = _plan(), _booking(_plan_position_id="power")
    plan.remove_position("power")
    assert best_position(row, plan.active_positions(4, 2026)).id == "works"
    plan = _plan()
    plan.positions[0].valid_until = "2026-03"
    assert best_position(row, plan.active_positions(4, 2026)).id == "works"


def test_only_a_link_of_a_listed_contract_stamps() -> None:
    row = _booking()
    (item,) = _link(row, "power")
    (key,) = item["ledger_ids"]
    assert contract_positions([item]) == {key: "power"}
    assert contract_positions([{**item, "candidate": True}]) == {}
    assert contract_positions([{"id": "x", "ledger_ids": ["k"]}]) == {}
    apply_contract_positions([row], {key: "power"})
    assert row["_plan_position_id"] == "power"
    apply_contract_positions([row], {})
    assert "_plan_position_id" not in row


def test_the_stamp_never_reaches_the_ledger() -> None:
    assert strip_derived({"_plan_position_id": "power", "x": 1}) == {"x": 1}


def test_the_manager_stamps_once_and_every_view_follows(frozen) -> None:  # noqa: F811
    plan, row = _plan(), _booking()
    mgr = _manager([row], plan=plan)

    def actual() -> dict:
        return {p["id"]: p["actual"] for p in mgr.get_plan_vs_actual(4, 2026)["positions"]}

    mgr.remember_contract_categories(_link(row, None))
    assert actual() == {"power": None, "works": 80.0}
    rev = mgr._contract_cat_rev
    mgr.remember_contract_categories(_link(row, "power"))
    assert mgr._contract_cat_rev == rev + 1
    assert actual() == {"power": 80.0, "works": None}
    mgr.remember_contract_categories(_link(row, "power"))
    assert mgr._contract_cat_rev == rev + 1
    # the owner, the review's fixed costs and its plan rows
    clf = Classifier(plan, None)
    assert owner_fields(clf, row)["owner"] == "shared"
    series = {**_link(row, "power")[0], "ledger_ids": [rv.ref_of(row)]}
    groups = rv.fixed_groups([series], [row], plan, clf, [], date(2026, 4, 20), {})
    group = next(g for g in groups if g["key"] == "c1")
    assert group["owner"] == OWNER_SHARED and group["reason"] == "plan_match"


def test_a_rederive_keeps_the_link(monkeypatch) -> None:
    import custom_components.finance_dashboard.account_identity as identity

    monkeypatch.setattr(identity, "account_key", lambda a: f"key-{a.get('id')}")
    row = _booking()
    mgr = _ledger_manager({"a1": [row]})
    mgr._contract_positions = {f"key-a1|{row['_ledger_id']}": "power"}
    assert mgr._derive_from_ledger({})[0]["_plan_position_id"] == "power"


def test_a_user_correction_outranks_the_linked_position() -> None:
    clf = Classifier(_plan(), None)
    row = _booking(_plan_position_id="power")
    for stamp in (
        {"_owner_override": "Anna", "_owner_scope": "booking"},
        {"_owner_override": "Anna", "_owner_scope": "merchant"},
        {"_contract_owner": "Anna"},
    ):
        assert owner_fields(clf, {**row, **stamp})["owner"] == "Anna"


def test_the_contract_shows_the_owner_its_link_gives_right_away() -> None:
    """Built before the new link is stamped on the bookings, as in the sheet's own answer."""
    rows = _rows(ANNA)
    plan = BudgetPlan(
        persons=["Anna"], positions=[CostPosition(id="p", name="Musik", owner=OWNER_SHARED)]
    )
    clf = Classifier(plan, None)
    assert _one(rows, clf=clf)["owner"] == "Anna"
    store = _store()
    sid = _one(rows, store, clf)["id"]
    store.contracts[sid] = Contract(sid, plan_position_id="p")
    assert _one(rows, store, clf)["owner"] == "shared"


def test_a_booking_linked_elsewhere_does_not_hide_an_unbooked_position() -> None:
    plan = BudgetPlan(
        persons=["Anna"],
        positions=[
            CostPosition(id="club", name="Sportverein", owner=OWNER_SHARED, amount=25.0),
            CostPosition(id="anna", name="Training", owner="Anna", amount=25.0),
        ],
    )
    rows = [tx("s1", -25, 3, "Sportverein Musterstadt")]
    assert plan_gaps(plan, rows, [APRIL], ["Anna"]) == []
    rows[0]["_plan_position_id"] = "anna"
    assert [g["id"] for g in plan_gaps(plan, rows, [APRIL], ["Anna"])] == ["plan:club"]


@pytest.mark.parametrize("shared_first", [True, False])
@pytest.mark.parametrize("names", [("Google One", "Google One"), ("Handy", "Handy Anna")])
def test_the_same_position_of_two_owners_goes_by_the_booking_owner(names, shared_first) -> None:
    positions = [
        CostPosition(id="joint", name=names[0], owner=OWNER_SHARED, amount=10.0),
        CostPosition(id="anna", name=names[1], owner="Anna", amount=20.0),
    ]
    plan = BudgetPlan(
        persons=["Anna"], positions=positions if shared_first else positions[::-1]
    )
    rows = [tx("a1", -20, 3, names[0]), tx("s1", -10, 4, names[0])]
    assert [best_position(r, plan.positions, ["Anna"]).id for r in rows] == ["anna", "joint"]
    # neither view reports the other owner's position as unbooked
    assert plan_gaps(plan, rows, [APRIL], ["Anna"]) == []
    today = date(2026, 4, 20)
    (row,) = rv._plan_vs_actual(plan, rows, APRIL, ["Anna"], "Anna", today=today)
    assert row["actual"] == 20.0
    # an answer of the user outranks the account; an open account leaves the first
    rows[0]["_owner_override"] = "shared"
    assert best_position(rows[0], plan.positions, ["Anna"]).id == "joint"
    unknown = tx("a1", -10, 5, names[0], _account_person="")
    assert best_position(unknown, plan.positions, ["Anna"]) is plan.positions[0]


# -- the endpoints -------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_sheet_links_only_to_a_position_of_the_plan() -> None:
    from custom_components.finance_dashboard.contracts import build_contracts
    from tests.test_contracts import TODAY

    store, rows = _store(), monthly([-10] * 5)
    (item,) = build_contracts(rows, store, today=TODAY)
    sid, plan = item["id"], _plan()

    bad = await _put(store, rows, sid, {"plan_position_id": "nope"}, plan)
    assert bad.status == 400 and bad.data["error"] == "unknown_position"
    assert sid not in store.contracts

    good = await _put(store, rows, sid, {"plan_position_id": "power"}, plan)
    assert good.status == 200 and good.data["contract"]["plan_position_id"] == "power"
    plan.remove_position("power")  # a stale link does not block another edit
    assert (await _put(store, rows, sid, {"category": "media"}, plan)).status == 200
    back = await _put(store, rows, sid, {"plan_position_id": None}, plan)
    assert back.status == 200 and store.contracts[sid].plan_position_id is None


class _ContractStore:
    def __init__(self, writable: bool = True) -> None:
        self.contracts: dict[str, Contract] = {}
        self.writable = writable
        self.async_save = AsyncMock()

    def get(self, sid: str) -> Contract:
        return self.contracts.get(sid) or Contract(sid)


@pytest.mark.asyncio
@pytest.mark.parametrize("writable", [True, False])
async def test_accepting_a_proposal_links_its_contract(monkeypatch, writable) -> None:
    from custom_components.finance_dashboard.api import setup

    plan = BudgetPlan(persons=["Anna"])
    plan.upsert_position(CostPosition.from_dict({"name": "Gym", "owner": "Anna", "amount": 25}))

    async def set_position(data):
        return plan.edit_position(data).to_dict()

    refresh = AsyncMock()
    mgr = SimpleNamespace(
        persons=[{"name": "Anna"}], budget_plan=plan, demo_mode=False,
        async_set_cost_position=set_position, _async_refresh_contract_categories=refresh,
    )
    proposals = setup.prefill.propose_positions(
        [_contract("s1", "Stadtwerke", "shared", 80.0), _contract("s2", "Gym", "Anna", 29.0)], []
    )
    store = _ContractStore(writable)
    monkeypatch.setattr(setup, "_get_manager", lambda _hass: mgr)
    monkeypatch.setattr(setup, "async_get_contract_store", AsyncMock(return_value=store))
    view = setup.FinanceDashboardPlanPrefillView()
    view._proposals = AsyncMock(return_value=proposals)
    view.json = lambda data, status_code=200: SimpleNamespace(data=data, status=status_code)
    user = SimpleNamespace(is_admin=True)
    request = MagicMock()
    request.get.side_effect = lambda k, d=None: user if k == "hass_user" else d
    request.json = AsyncMock(
        return_value={"accept": [{"series_id": "s1", "name": "Strom"}, {"series_id": "s2"}]}
    )
    resp = await view.post(request)
    assert resp.status == 201 and resp.data["skipped"] == ["gym__anna"]
    assert [p["id"] for p in resp.data["created"]] == ["strom__shared"]
    if writable:
        # a position the user already had is left alone, and so is its contract
        assert list(store.contracts) == ["s1"]
        assert store.contracts["s1"].plan_position_id == "strom__shared"
        refresh.assert_awaited_once()
    else:
        assert not store.contracts
        store.async_save.assert_not_awaited()
