"""Editing single plan positions from the Haushaltsplan card.

The card sends partial bodies: an edit of the amount must keep everything it
did not send (suspended, debit account, validity, note), a new position must
not silently replace one the owner already has, and moving a position to a
person the plan does not know yet registers that person.
"""

from __future__ import annotations

import json
from typing import ClassVar

import pytest

from custom_components.finance_dashboard.budget_plan import (
    BudgetPlan,
    CostPosition,
    PositionExistsError,
)
from custom_components.finance_dashboard.const import OWNER_SHARED


def _plan() -> BudgetPlan:
    plan = BudgetPlan(persons=["A"])
    plan.upsert_position(
        CostPosition(
            id="mobile__a",
            name="Mobile",
            owner="A",
            amount=30.0,
            category="media",
            valid_from="2026-01",
            valid_until="2027-04",
            note="contract until April",
            debit_account="acc-joint",
            suspended=True,
        )
    )
    plan.upsert_position(
        CostPosition(id="rent__shared", name="Rent", owner=OWNER_SHARED, amount=900.0)
    )
    return plan


class TestEditPosition:
    def test_partial_edit_keeps_every_field_it_did_not_send(self):
        plan = _plan()
        plan.edit_position({"id": "mobile__a", "amount": 35.0})
        pos = next(p for p in plan.positions if p.id == "mobile__a")
        assert pos.amount == 35.0
        assert pos.suspended is True
        assert pos.debit_account == "acc-joint"
        assert (pos.valid_from, pos.valid_until) == ("2026-01", "2027-04")
        assert pos.note == "contract until April"
        assert pos.category == "media"

    def test_edit_can_clear_a_field_explicitly(self):
        plan = _plan()
        plan.edit_position({"id": "mobile__a", "valid_until": "", "note": "", "suspended": False})
        pos = next(p for p in plan.positions if p.id == "mobile__a")
        assert pos.valid_until is None
        assert pos.note == ""
        assert pos.suspended is False

    def test_rename_keeps_the_id_and_the_list_order(self):
        plan = _plan()
        plan.edit_position({"id": "mobile__a", "name": "Phone"})
        assert [p.id for p in plan.positions] == ["mobile__a", "rent__shared"]
        assert plan.positions[0].name == "Phone"

    def test_moving_to_a_new_person_registers_that_person(self):
        plan = _plan()
        plan.edit_position({"id": "mobile__a", "owner": "B"})
        assert plan.positions[0].owner == "B"
        assert "B" in plan.persons

    def test_new_position_with_the_same_name_and_owner_is_refused(self):
        plan = _plan()
        with pytest.raises(PositionExistsError):
            plan.edit_position({"name": "mobile", "owner": "A", "amount": 10.0})
        assert len(plan.positions) == 2
        assert plan.positions[0].amount == 30.0

    def test_same_name_for_another_owner_is_a_new_position(self):
        plan = _plan()
        pos = plan.edit_position({"name": "Mobile", "owner": OWNER_SHARED, "amount": 10.0})
        assert pos.id == "mobile__shared"
        assert len(plan.positions) == 3

    def test_slug_held_by_a_renamed_position_gets_a_suffix(self):
        plan = _plan()
        plan.edit_position({"id": "mobile__a", "name": "Phone"})
        pos = plan.edit_position({"name": "Mobile", "owner": "A", "amount": 12.0})
        assert pos.id == "mobile__a_2"
        assert {p.id for p in plan.positions} == {"mobile__a", "mobile__a_2", "rent__shared"}

    def test_unknown_id_is_created_under_that_id(self):
        plan = _plan()
        pos = plan.edit_position({"id": "series_42", "name": "Gym", "owner": "A", "amount": 20.0})
        assert pos.id == "series_42"
        assert len(plan.positions) == 3

    @pytest.mark.parametrize(
        "body",
        [
            {"name": "", "owner": "A"},
            {"id": "mobile__a", "name": "  "},
            {"name": "Gym", "owner": "A", "valid_from": "spring"},
            {"name": "Gym", "owner": "A", "valid_from": "2027-05", "valid_until": "2027-04"},
        ],
    )
    def test_invalid_bodies_are_refused_without_a_change(self, body):
        plan = _plan()
        before = [p.to_dict() for p in plan.positions]
        with pytest.raises(ValueError):
            plan.edit_position(body)
        assert [p.to_dict() for p in plan.positions] == before

    def test_upsert_replace_registers_the_owner(self):
        plan = BudgetPlan(persons=["A"])
        plan.upsert_position(CostPosition(id="x", name="X", owner="A", amount=1.0))
        plan.upsert_position(CostPosition(id="x", name="X", owner="C", amount=1.0))
        assert plan.persons == ["A", "C"]


# ---------------------------------------------------------------------------
# Manager + HTTP view
# ---------------------------------------------------------------------------


class _Store:
    def __init__(self, plan: BudgetPlan):
        self.plan = plan
        self.saved = 0

    async def async_load(self) -> BudgetPlan:
        return self.plan

    async def async_save(self, plan: BudgetPlan) -> None:
        self.plan = plan
        self.saved += 1


def _manager(plan: BudgetPlan):
    from custom_components.finance_dashboard.manager import FinanceDashboardManager

    mgr = FinanceDashboardManager.__new__(FinanceDashboardManager)
    mgr._plan_store = _Store(plan)
    return mgr


@pytest.mark.asyncio
async def test_manager_partial_edit_is_saved_with_the_stored_fields():
    mgr = _manager(_plan())
    out = await mgr.async_set_cost_position({"id": "mobile__a", "amount": 40.0})
    assert out["amount"] == 40.0
    assert out["debit_account"] == "acc-joint"
    assert out["suspended"] is True
    assert mgr._plan_store.saved == 1


@pytest.mark.asyncio
async def test_manager_duplicate_is_not_saved():
    mgr = _manager(_plan())
    with pytest.raises(PositionExistsError):
        await mgr.async_set_cost_position({"name": "Rent", "owner": OWNER_SHARED, "amount": 1.0})
    assert mgr._plan_store.saved == 0


class _User:
    def __init__(self, admin: bool):
        self.is_admin = admin


class _Request:
    def __init__(self, body, admin=True):
        class _Hass:
            data: ClassVar[dict] = {}

        self.app = {"hass": _Hass()}
        self._body = body
        self._data = {"hass_user": _User(admin)}

    def get(self, key, default=None):
        return self._data.get(key, default)

    async def json(self):
        return self._body


@pytest.fixture
def position_view(monkeypatch):
    from custom_components.finance_dashboard.api import plan as plan_mod

    mgr = _manager(_plan())
    monkeypatch.setattr(plan_mod, "_get_manager", lambda hass: mgr)
    return plan_mod.FinanceDashboardPlanPositionView(), mgr


@pytest.mark.asyncio
async def test_view_answers_409_for_a_duplicate(position_view):
    view, mgr = position_view
    resp = await view.post(_Request({"name": "Rent", "owner": OWNER_SHARED, "amount": 1.0}))
    assert resp.status == 409
    assert json.loads(resp.body)["error"] == "position_exists"
    assert mgr._plan_store.saved == 0


@pytest.mark.asyncio
async def test_view_partial_edit_round_trip(position_view):
    view, _mgr = position_view
    resp = await view.post(_Request({"id": "mobile__a", "note": "new note"}))
    assert resp.status == 200
    body = json.loads(resp.body)
    assert body["position"]["note"] == "new note"
    assert body["position"]["valid_until"] == "2027-04"


@pytest.mark.asyncio
async def test_view_refuses_a_non_admin(position_view):
    view, mgr = position_view
    resp = await view.post(_Request({"id": "mobile__a", "amount": 1.0}, admin=False))
    assert resp.status == 403
    assert mgr._plan_store.saved == 0


@pytest.mark.asyncio
async def test_view_refuses_a_non_object_body(position_view):
    view, _mgr = position_view
    resp = await view.post(_Request(["not", "an", "object"]))
    assert resp.status == 400


def test_no_unregistered_plan_services_are_declared():
    """set/delete_cost_position were documented but never registered (HTTP only)."""
    from custom_components.finance_dashboard import const

    assert not hasattr(const, "SERVICE_SET_COST_POSITION")
    assert not hasattr(const, "SERVICE_DELETE_COST_POSITION")


class _ReadOnlyStore(_Store):
    """The stored plan file could not be read: every edit is refused."""

    writable = False

    def check_writable(self) -> None:
        from custom_components.finance_dashboard.const import STORAGE_KEY_BUDGET_PLAN
        from custom_components.finance_dashboard.storage_guard import StorageReadOnlyError

        raise StorageReadOnlyError(STORAGE_KEY_BUDGET_PLAN)


@pytest.mark.asyncio
async def test_view_answers_409_and_keeps_the_plan_when_the_store_is_read_only(monkeypatch):
    from custom_components.finance_dashboard.api import plan as plan_mod

    plan = _plan()
    before = [p.to_dict() for p in plan.positions]
    mgr = _manager(plan)
    mgr._plan_store = _ReadOnlyStore(plan)
    monkeypatch.setattr(plan_mod, "_get_manager", lambda hass: mgr)
    view = plan_mod.FinanceDashboardPlanPositionView()

    resp = await view.post(_Request({"name": "Gym", "owner": OWNER_SHARED, "amount": 30.0}))
    edit = await view.post(_Request({"id": "mobile__a", "amount": 99.0}))

    for r in (resp, edit):
        assert r.status == 409
        body = json.loads(r.body)
        assert body["error"] == "storage_read_only"
        assert body["detail"]  # the message or, outside HA, the storage key
    # refused before the cached plan was touched: no new position, no edit
    assert [p.to_dict() for p in mgr._plan_store.plan.positions] == before
    assert mgr._plan_store.saved == 0
