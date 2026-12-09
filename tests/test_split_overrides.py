"""Category-level split override (household-model.md, optional override).

All amounts are invented.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.finance_dashboard.budget_plan import BudgetPlan, CostPosition, IncomeEntry
from custom_components.finance_dashboard.const import (
    OPT_CATEGORY_OVERRIDES,
    OWNER_SHARED,
    SPLIT_MODEL_EQUAL,
    SPLIT_MODEL_POOLED_EQUAL,
    SPLIT_MODEL_PROPORTIONAL,
)
from custom_components.finance_dashboard.household import (
    model_from_plan,
    override_fractions,
    validate_category_overrides,
)

MONTH, YEAR = 6, 2026


def _plan() -> BudgetPlan:
    plan = BudgetPlan()
    plan.set_income(IncomeEntry(person="A", deposit=3000.0))
    plan.set_income(IncomeEntry(person="B", deposit=1000.0))
    plan.upsert_position(
        CostPosition(id="rent", name="Rent", owner=OWNER_SHARED, amount=1000.0,
                     category="housing_cold")
    )
    plan.upsert_position(
        CostPosition(id="food", name="Food", owner=OWNER_SHARED, amount=600.0,
                     category="groceries")
    )
    plan.upsert_position(
        CostPosition(id="back", name="Billed onward", owner=OWNER_SHARED, amount=-200.0,
                     category="media")
    )
    return plan


def _shares(mode: str, overrides: dict | None = None) -> dict[str, float]:
    model, shared = model_from_plan(
        _plan(), MONTH, YEAR, split_mode=mode,
        category_overrides=override_fractions(overrides or {}),
    )
    return {r.person: r.shared_costs_share for r in model.calculate_split(shared)}


def test_without_override_the_model_decides() -> None:
    assert _shares(SPLIT_MODEL_EQUAL) == {"A": 700.0, "B": 700.0}


def test_override_changes_only_the_named_category() -> None:
    shares = _shares(SPLIT_MODEL_EQUAL, {"housing_cold": {"A": 70, "B": 30}})
    # rent 1000 -> 700/300; food 600 and the -200 credit stay 50/50
    assert shares == {"A": 700.0 + 200.0, "B": 300.0 + 200.0}
    assert sum(shares.values()) == pytest.approx(1400.0)  # still the net shared cost


def test_override_applies_in_proportional_mode() -> None:
    plain = _shares(SPLIT_MODEL_PROPORTIONAL)
    assert plain == {"A": 1050.0, "B": 350.0}  # 75 / 25 by income
    shares = _shares(SPLIT_MODEL_PROPORTIONAL, {"groceries": {"A": 50, "B": 50}})
    # rent 750/250, food 300/300, credit -150/-50
    assert shares == {"A": 900.0, "B": 500.0}


def test_pooled_equal_ignores_the_override() -> None:
    plain = _shares(SPLIT_MODEL_POOLED_EQUAL)
    assert _shares(SPLIT_MODEL_POOLED_EQUAL, {"housing_cold": {"A": 90, "B": 10}}) == plain


def test_validation_accepts_a_clean_mapping_and_drops_empty_rows() -> None:
    out = validate_category_overrides(
        {"housing_cold": {"A": 60, "B": 40}, "media": {}}, ["A", "B"]
    )
    assert out == {"housing_cold": {"A": 60.0, "B": 40.0}}


@pytest.mark.parametrize(
    "raw",
    [
        [],
        {"rent": {"A": 50, "B": 50}},  # not a life area
        {"housing_cold": {"A": 50, "C": 50}},  # unknown person
        {"housing_cold": {"A": 60, "B": 30}},  # sums to 90
        {"housing_cold": {"A": 120, "B": -20}},  # out of range
        {"housing_cold": {"A": True, "B": 50}},  # not a number
        {"housing_cold": "60/40"},
    ],
)
def test_validation_rejects(raw) -> None:
    with pytest.raises(ValueError):
        validate_category_overrides(raw, ["A", "B"])


def test_override_fractions_skips_malformed_values() -> None:
    assert override_fractions({"housing_cold": {"A": 60, "B": "x"}, "bad": 3}) == {
        "housing_cold": {"A": 0.6}
    }
    assert override_fractions(None) == {}


def _no_plan_split(categories: dict, overrides: dict | None = None) -> dict:
    """The no-plan fallback of the manager, fed with cycle figures directly."""
    from custom_components.finance_dashboard.manager import FinanceDashboardManager

    mgr = FinanceDashboardManager.__new__(FinanceDashboardManager)
    mgr._accounts = [{"id": "a1", "person": "A"}, {"id": "b1", "person": "B"}]
    options = {"split_model": SPLIT_MODEL_EQUAL}
    if overrides is not None:
        options[OPT_CATEGORY_OVERRIDES] = overrides
    mgr._entry = SimpleNamespace(data={}, options=options)
    expenses = sum(v for (o, _c), v in categories.items() if o == OWNER_SHARED)
    fig = {
        "owners": {
            "A": {"income": 2000.0, "expenses": 0.0},
            "B": {"income": 2000.0, "expenses": 0.0},
            OWNER_SHARED: {"income": 0.0, "expenses": expenses},
        },
        "categories": categories,
    }
    return mgr._household_from_transactions(fig)


def test_no_plan_split_counts_a_netted_refund_with_an_override() -> None:
    # groceries 400 spent, a 50 refund in media for last cycle's charge
    cats = {(OWNER_SHARED, "groceries"): 400.0, (OWNER_SHARED, "media"): -50.0}
    plain = _no_plan_split(cats)
    # an override on a category without spending must change nothing
    with_override = _no_plan_split(cats, {"housing_cold": {"A": 70, "B": 30}})
    for result in (plain, with_override):
        shares = {m["person"]: m["shared_costs_share"] for m in result["members"]}
        assert shares == {"A": 175.0, "B": 175.0}
        assert sum(shares.values()) == pytest.approx(result["total_shared_costs"])
    assert plain["total_shared_costs"] == 350.0


def test_no_plan_split_override_on_the_refunded_category() -> None:
    cats = {(OWNER_SHARED, "groceries"): 400.0, (OWNER_SHARED, "media"): -50.0}
    result = _no_plan_split(cats, {"media": {"A": 100, "B": 0}})
    shares = {m["person"]: m["shared_costs_share"] for m in result["members"]}
    # groceries 200/200, the media credit lowers only A's share
    assert shares == {"A": 150.0, "B": 200.0}
    assert sum(shares.values()) == pytest.approx(350.0)


def test_no_plan_split_net_shared_credit_splits_nothing() -> None:
    cats = {(OWNER_SHARED, "groceries"): 20.0, (OWNER_SHARED, "media"): -50.0}
    result = _no_plan_split(cats, {"groceries": {"A": 100, "B": 0}})
    assert result["total_shared_costs"] == 0.0
    assert all(m["shared_costs_share"] == 0.0 for m in result["members"])


class _Json:
    def json(self, data, status_code=200):
        return SimpleNamespace(_data=data, _status=status_code)


def _request(is_admin: bool, body=None):
    user = SimpleNamespace(id="u1", name="Max", is_admin=is_admin)
    request = MagicMock()
    request.get.side_effect = lambda k, d=None: user if k == "hass_user" else d
    request.query = {}
    request.json = AsyncMock(return_value=body or {})
    hass = MagicMock()
    request.app = {"hass": hass}
    return request


async def test_split_endpoint_stores_validated_percentages(monkeypatch) -> None:
    from custom_components.finance_dashboard.api import setup

    entry = SimpleNamespace(data={}, options={"split_model": SPLIT_MODEL_EQUAL})
    mgr = SimpleNamespace(persons=[{"name": "A"}, {"name": "B"}], budget_plan=_plan(),
                          _entry=entry)
    monkeypatch.setattr(setup, "_get_manager", lambda hass: mgr)

    def _update(_entry, **kw):
        entry.options = kw["options"]

    view = setup.FinanceDashboardSplitView()
    view.json = _Json().json

    assert (await view.get(_request(False)))._status == 403

    resp = await view.get(_request(True))
    assert resp._data["applies"] is True
    assert resp._data["persons"] == ["A", "B"]
    assert "housing_cold" in resp._data["categories"]

    bad = _request(True, body={"category_overrides": {"housing_cold": {"A": 60, "B": 30}}})
    bad.app["hass"].config_entries = SimpleNamespace(async_update_entry=_update)
    resp = await view.put(bad)
    assert resp._status == 400 and OPT_CATEGORY_OVERRIDES not in entry.options

    good = _request(True, body={"category_overrides": {"housing_cold": {"A": 60, "B": 40}}})
    good.app["hass"].config_entries = SimpleNamespace(async_update_entry=_update)
    resp = await view.put(good)
    assert resp._status == 200
    assert entry.options[OPT_CATEGORY_OVERRIDES] == {"housing_cold": {"A": 60.0, "B": 40.0}}
    assert entry.options["split_model"] == SPLIT_MODEL_EQUAL  # other options kept


async def test_split_endpoint_reports_pooled_as_not_applying(monkeypatch) -> None:
    from custom_components.finance_dashboard.api import setup

    entry = SimpleNamespace(data={}, options={})  # default model: pooled_equal
    mgr = SimpleNamespace(persons=[{"name": "A"}], budget_plan=_plan(), _entry=entry)
    monkeypatch.setattr(setup, "_get_manager", lambda hass: mgr)
    view = setup.FinanceDashboardSplitView()
    view.json = _Json().json
    resp = await view.get(_request(True))
    assert resp._data["applies"] is False


def _plan_named(*names: str) -> BudgetPlan:
    plan = BudgetPlan()
    for name in names:
        plan.set_income(IncomeEntry(person=name, deposit=2000.0))
    plan.upsert_position(
        CostPosition(id="rent", name="Rent", owner=OWNER_SHARED, amount=1000.0,
                     category="housing_cold")
    )
    return plan


def _split_view(monkeypatch, mgr):
    from custom_components.finance_dashboard.api import setup

    monkeypatch.setattr(setup, "_get_manager", lambda hass: mgr)
    view = setup.FinanceDashboardSplitView()
    view.json = _Json().json
    return view


def _put(view, entry, overrides):
    def _update(_entry, **kw):
        entry.options = kw["options"]

    req = _request(True, body={"category_overrides": overrides})
    req.app["hass"].config_entries = SimpleNamespace(async_update_entry=_update)
    return view.put(req)


async def test_split_offers_and_accepts_only_the_persons_the_engine_pays(monkeypatch) -> None:
    """Configured names differ from the sheet's: only the plan's persons are paid."""
    entry = SimpleNamespace(data={}, options={"split_model": SPLIT_MODEL_EQUAL})
    mgr = SimpleNamespace(persons=[{"name": "Alex K"}, {"name": "Partner"}],
                          budget_plan=_plan_named("Alex", "Partner"), _entry=entry,
                          _accounts=[{"id": "a1", "person": "Alex K"}])
    view = _split_view(monkeypatch, mgr)

    resp = await view.get(_request(True))
    assert resp._data["persons"] == ["Alex", "Partner"]

    resp = await _put(view, entry, {"housing_cold": {"Alex K": 50, "Partner": 50}})
    assert resp._status == 400 and OPT_CATEGORY_OVERRIDES not in entry.options
    resp = await _put(view, entry, {"housing_cold": {"Alex": 50, "Partner": 50}})
    assert resp._status == 200


async def test_split_without_plan_takes_configured_and_account_persons(monkeypatch) -> None:
    entry = SimpleNamespace(data={}, options={"split_model": SPLIT_MODEL_EQUAL})
    mgr = SimpleNamespace(persons=[{"name": "Alex"}], budget_plan=BudgetPlan(),
                          _entry=entry, _accounts=[{"id": "b1", "person": "Partner"}])
    view = _split_view(monkeypatch, mgr)
    assert (await view.get(_request(True)))._data["persons"] == ["Alex", "Partner"]
    resp = await _put(view, entry, {"housing_cold": {"Alex": 70, "Partner": 30}})
    assert resp._status == 200


def test_stored_override_naming_a_non_member_does_not_drop_cost() -> None:
    """A row stored before a rename: its members' shares miss the whole, so the
    model splits that category instead of losing half of it."""
    model, shared = model_from_plan(
        _plan_named("Alex", "Partner"), MONTH, YEAR, split_mode=SPLIT_MODEL_EQUAL,
        category_overrides=override_fractions(
            {"housing_cold": {"Alex K": 50, "Partner": 50}}
        ),
    )
    shares = {r.person: r.shared_costs_share for r in model.calculate_split(shared)}
    assert shares == {"Alex": 500.0, "Partner": 500.0}
    assert sum(shares.values()) == pytest.approx(shared)
