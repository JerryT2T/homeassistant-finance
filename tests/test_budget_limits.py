"""Budget limits: registry lookup, set_budget_limit and the budget_exceeded trigger.

The number entities get an id HA generates (``number.finance_dashboard_budget_*``)
or one the user chose, never ``number.fd_budget_*``: every lookup goes through
the registry by unique id. The trigger fires once per category per cycle, after
the daily refresh only. Invented figures.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er

from custom_components.finance_dashboard import budget_limits, notify
from custom_components.finance_dashboard.const import DOMAIN
from custom_components.finance_dashboard.events import EVENT_BUDGET_EXCEEDED
from custom_components.finance_dashboard.manager import FinanceDashboardManager
from tests.test_numbers_overhaul import SALARIES, _manager, frozen, tx  # noqa: F401

GROCERIES_ID = "number.finance_dashboard_budget_groceries"
LEISURE_ID = "number.my_fun_money"  # renamed by the user


class _Registry:
    def __init__(self, ids: dict[str, str]) -> None:
        self.ids = ids  # unique id -> entity id

    def async_get_entity_id(self, domain, platform, unique_id):
        assert domain == "number"
        assert platform == DOMAIN
        return self.ids.get(unique_id)


class _States:
    def __init__(self, values: dict[str, object]) -> None:
        self.values = values

    def get(self, entity_id):
        if entity_id not in self.values:
            return None
        return SimpleNamespace(state=str(self.values[entity_id]))


@pytest.fixture
def registry(monkeypatch):
    reg = _Registry(
        {
            f"{DOMAIN}_budget_groceries": GROCERIES_ID,
            f"{DOMAIN}_budget_leisure": LEISURE_ID,
        }
    )
    monkeypatch.setattr(er, "async_get", lambda _hass: reg)
    return reg


def _hass(limits: dict[str, object]):
    hass = MagicMock()
    hass.data = {}
    hass.states = _States(limits)
    return hass


def _budget_events(hass) -> list[dict]:
    calls = hass.bus.async_fire.call_args_list
    return [c.args[1] for c in calls if c.args[0] == EVENT_BUDGET_EXCEEDED]


# --- lookup -----------------------------------------------------------------


def test_entity_id_comes_from_the_registry_not_a_built_string(registry) -> None:
    assert budget_limits.budget_limit_entity_id(None, "groceries") == GROCERIES_ID
    assert budget_limits.budget_limit_entity_id(None, "leisure") == LEISURE_ID
    assert budget_limits.budget_limit_entity_id(None, "mobility") is None


def test_current_limits_skip_zero_missing_and_unreadable(registry) -> None:
    hass = _hass({GROCERIES_ID: "300.0", LEISURE_ID: "unavailable"})
    assert budget_limits.current_limits(hass) == {"groceries": 300.0}
    hass = _hass({GROCERIES_ID: "0", LEISURE_ID: "50"})
    assert budget_limits.current_limits(hass) == {"leisure": 50.0}


def test_exceeded_only_above_the_limit() -> None:
    spent = {"groceries": 300.01, "leisure": 50.0, "media": 10.0}
    limits = {"groceries": 300.0, "leisure": 50.0, "health": 20.0}
    assert budget_limits.exceeded(spent, limits) == [("groceries", 300.0, 300.01)]


# --- set_budget_limit -------------------------------------------------------


async def test_set_budget_limit_calls_the_registered_entity(registry) -> None:
    hass = _hass({GROCERIES_ID: "0"})
    hass.services.async_call = AsyncMock()
    mgr = SimpleNamespace(_hass=hass)
    await FinanceDashboardManager.async_set_budget_limit(mgr, "groceries", 250.0)
    hass.services.async_call.assert_awaited_once()
    domain, service, data = hass.services.async_call.await_args.args
    assert (domain, service) == ("number", "set_value")
    assert data == {"entity_id": GROCERIES_ID, "value": 250.0}


@pytest.mark.parametrize("category", ["food", "housing", "mobility"])
async def test_set_budget_limit_rejects_unknown_or_unregistered(registry, category) -> None:
    # food/housing are pre-taxonomy slugs; mobility has no entity in this registry.
    hass = _hass({})
    hass.services.async_call = AsyncMock()
    mgr = SimpleNamespace(_hass=hass)
    with pytest.raises(ServiceValidationError) as err:
        await FinanceDashboardManager.async_set_budget_limit(mgr, category, 100.0)
    assert err.value.translation_key == "unknown_category"
    assert err.value.translation_placeholders == {"category": category}
    hass.services.async_call.assert_not_awaited()


# --- trigger ----------------------------------------------------------------


def _spending(cycle_start: str, spent: dict[str, float]):
    async def _fn():
        return cycle_start, dict(spent)

    return _fn


async def test_fires_once_per_category_per_cycle(registry) -> None:
    hass = _hass({GROCERIES_ID: "300", LEISURE_ID: "50"})
    mgr = SimpleNamespace(
        async_cycle_spending=_spending("2026-04-01", {"groceries": 320.0, "leisure": 20.0})
    )
    notified: dict[str, str] = {}
    today = date(2026, 4, 15)

    assert await budget_limits.async_check_budget_limits(hass, mgr, notified, today)
    assert not await budget_limits.async_check_budget_limits(hass, mgr, notified, today)
    events = _budget_events(hass)
    assert len(events) == 1
    assert events[0]["category"] == "groceries"
    assert events[0]["limit"] == 300.0
    assert events[0]["actual"] == 320.0
    assert notified == {"budget:groceries:2026-04-01": "2026-04-15"}

    # next cycle: fires again
    mgr.async_cycle_spending = _spending("2026-05-01", {"groceries": 301.0})
    assert await budget_limits.async_check_budget_limits(hass, mgr, notified, date(2026, 5, 20))
    assert len(_budget_events(hass)) == 2


async def test_no_limits_means_no_spending_computation(registry) -> None:
    hass = _hass({})
    spending = AsyncMock(return_value=("2026-04-01", {"groceries": 999.0}))
    mgr = SimpleNamespace(async_cycle_spending=spending)
    assert not await budget_limits.async_check_budget_limits(hass, mgr, {}, date(2026, 4, 15))
    spending.assert_not_awaited()


# --- wiring: summary never fires, after-refresh fires once -------------------


def test_cycle_spending_matches_the_summary_and_the_summary_fires_nothing(
    registry, frozen  # noqa: F811
) -> None:
    txs = [
        *SALARIES,
        tx("s1", -180, 6, "Markt", cat="groceries"),
        tx("a1", -150, 9, "Markt", cat="groceries"),
        tx("a2", -40, 10, "Kino", cat="leisure"),
    ]
    mgr = _manager(txs)
    mgr._hass.states = _States({GROCERIES_ID: "300", LEISURE_ID: "30"})

    cycle_start, spent = asyncio.run(mgr.async_cycle_spending())
    summary = asyncio.run(mgr.async_get_monthly_summary())
    asyncio.run(mgr.async_get_monthly_summary())

    assert cycle_start == summary["period"]["start"]
    assert spent["groceries"] == pytest.approx(330.0)
    assert spent["groceries"] == pytest.approx(-summary["categories"]["groceries"])
    assert spent["leisure"] == pytest.approx(-summary["categories"]["leisure"])
    assert _budget_events(mgr._hass) == []


def _store_hass(limits, saved=None):
    hass = _hass(limits)
    store = SimpleNamespace(saved=saved)

    async def _load():
        return store.saved

    async def _save(data):
        store.saved = data

    hass.data[DOMAIN] = {
        "_setup_wizard_store": SimpleNamespace(async_load=_load, async_save=_save)
    }
    return hass, store


def _notify_manager(spent):
    return SimpleNamespace(
        demo_mode=False,
        _transactions=[],
        _accounts=[],
        persons=[],
        get_bank_status=lambda: [],
        get_home=lambda **k: {"status": "good"},
        async_cycle_spending=_spending("2026-04-01", spent),
    )


async def test_after_refresh_fires_once_per_cycle(registry, monkeypatch) -> None:
    monkeypatch.setattr(notify, "_persistent", lambda *a: None)
    hass, _store = _store_hass({GROCERIES_ID: "300"})
    mgr = _notify_manager({"groceries": 330.0})

    await notify.async_after_refresh(hass, mgr, datetime(2026, 4, 15, 6, 30))
    await notify.async_after_refresh(hass, mgr, datetime(2026, 4, 16, 6, 30))
    assert [e["category"] for e in _budget_events(hass)] == ["groceries"]


async def test_after_refresh_fires_with_notifications_off(registry) -> None:
    hass, store = _store_hass({GROCERIES_ID: "300"}, {"notifications": {"enabled": False}})
    mgr = _notify_manager({"groceries": 330.0})

    await notify.async_after_refresh(hass, mgr, datetime(2026, 4, 15, 6, 30))
    assert len(_budget_events(hass)) == 1
    assert "budget:groceries:2026-04-01" in store.saved["notified"]

    await notify.async_after_refresh(hass, mgr, datetime(2026, 4, 16, 6, 30))
    assert len(_budget_events(hass)) == 1
    # nothing else is delivered while notifications are off
    assert all(c.args[0] == EVENT_BUDGET_EXCEEDED for c in hass.bus.async_fire.call_args_list)
