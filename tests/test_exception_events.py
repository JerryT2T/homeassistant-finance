"""Exception events: pot shortfall, newly confirmed recurring series, user imports.

All figures are invented.
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock

from custom_components.finance_dashboard import notify
from custom_components.finance_dashboard.account_identity import account_key
from custom_components.finance_dashboard.contracts import Contract, ContractStore
from custom_components.finance_dashboard.pots import Pot, pot_coverage
from custom_components.finance_dashboard.recurring import add_months, series_id
from custom_components.finance_dashboard.setup_wizard import DEFAULT_NOTIFICATIONS

TODAY = date(2026, 6, 20)
CYCLE = date(2026, 6, 1)

ACC_SHARED = {"id": "u1", "name": "Rücklagen", "type": "shared"}
ACC_ANNA = {"id": "u2", "name": "Anna Spar", "type": "personal", "person": "Anna"}


def _bal(amount: str) -> dict:
    return {"balances": [{"balanceType": "closingBooked", "balanceAmount": {"amount": amount}}]}


def _coverage(shared: str, anna: str) -> dict:
    pots = [
        Pot(id="a", name="Urlaub", cycle_budget=300, kind="reserve",
            account_key=account_key(ACC_SHARED)),
        Pot(id="b", name="Auto", cycle_budget=200, kind="reserve",
            account_key=account_key(ACC_ANNA), owner="Anna"),
    ]
    return pot_coverage(pots, [ACC_SHARED, ACC_ANNA], {"u1": _bal(shared), "u2": _bal(anna)})


def test_pot_shortfall_names_owner_and_top_up_only() -> None:
    found = notify.detect_pot_shortfall(
        _coverage("250.00", "500.00"), [ACC_SHARED, ACC_ANNA], CYCLE, TODAY
    )
    assert len(found) == 1
    exc = found[0]
    assert exc["kind"] == "pot_shortfall" and exc["person"] == "shared"
    assert exc["amount"] == 50.0
    assert exc["merchant"] == ""  # no account name: the notification reaches every user

    anna = notify.detect_pot_shortfall(
        _coverage("900.00", "120.00"), [ACC_SHARED, ACC_ANNA], CYCLE, TODAY
    )
    assert [e["person"] for e in anna] == ["Anna"]


def test_pot_shortfall_id_is_stable_per_cycle_and_step() -> None:
    accounts = [ACC_SHARED, ACC_ANNA]
    first = notify.detect_pot_shortfall(_coverage("250.00", "500.00"), accounts, CYCLE, TODAY)
    # a few euros more or less is the same gap ...
    same = notify.detect_pot_shortfall(_coverage("252.00", "500.00"), accounts, CYCLE, TODAY)
    assert first[0]["id"] == same[0]["id"]
    # ... a clearly larger one and the next cycle are news
    larger = notify.detect_pot_shortfall(_coverage("150.00", "500.00"), accounts, CYCLE, TODAY)
    later = notify.detect_pot_shortfall(
        _coverage("250.00", "500.00"), accounts, date(2026, 7, 1), TODAY
    )
    assert larger[0]["id"] != first[0]["id"] and later[0]["id"] != first[0]["id"]
    assert notify.detect_pot_shortfall(_coverage("900.00", "900.00"), accounts, CYCLE, TODAY) == []


def test_pot_shortfall_is_a_default_notification() -> None:
    assert DEFAULT_NOTIFICATIONS["pot_shortfall"] is True
    assert notify._KIND_DE["pot_shortfall"]  # generic German text exists


def _txn(day: date, amount: float, name: str) -> dict:
    return {
        "_status": "booked",
        "bookingDate": day.isoformat(),
        "creditorName": name,
        "transactionAmount": {"amount": str(amount), "currency": "EUR"},
        "category": "media",
    }


def _monthly(name: str, amount: float, n: int = 5) -> list[dict]:
    start = date(2026, 1, 10)
    return [_txn(add_months(start, i), amount, name) for i in range(n)]


def _store() -> ContractStore:
    store = ContractStore.__new__(ContractStore)
    store.contracts, store.notified, store.aliases, store.manual = {}, set(), {}, {}
    store._aliases_changed = False
    saves = []

    async def _save():
        saves.append(1)

    store.async_save = _save
    store.saves = saves
    return store


async def test_recurring_detected_seeds_silently_then_fires_once_per_new_series(
    monkeypatch,
) -> None:
    from custom_components.finance_dashboard import contracts as mod

    store = _store()

    async def _get(_hass):
        return store

    monkeypatch.setattr(mod, "async_get_store", _get)
    fired = []
    hass = SimpleNamespace(bus=SimpleNamespace(async_fire=lambda e, d: fired.append((e, d))))
    for name in ("Streamingdienst", "Mobilfunk"):
        sid = series_id(name.lower(), True)
        store.contracts[sid] = Contract(sid, start="2025-10-01")

    old = _monthly("Streamingdienst", -12.99)
    first = await mod.async_fire_contract_events(hass, old, today=TODAY)
    # the first pass only remembers what exists: no flood after an update
    assert first["recurring_detected"] == 0
    assert not [e for e, _ in fired if e.endswith("_recurring_detected")]
    assert store.saves  # the seeded markers are persisted

    both = old + _monthly("Mobilfunk", -20.0)
    second = await mod.async_fire_contract_events(hass, both, today=TODAY)
    assert second["recurring_detected"] == 1
    event, data = next((e, d) for e, d in fired if e.endswith("_recurring_detected"))
    assert event == "finance_dashboard_recurring_detected"
    assert data["amount"] == 20.0 and data["frequency"] == "monthly"
    assert "iban" not in str(data).lower()

    third = await mod.async_fire_contract_events(hass, both, today=TODAY)
    assert third["recurring_detected"] == 0


async def test_candidates_are_not_announced(monkeypatch) -> None:
    from custom_components.finance_dashboard import contracts as mod

    store = _store()
    store.notified.add(mod.RECURRING_SEEDED)

    async def _get(_hass):
        return store

    monkeypatch.setattr(mod, "async_get_store", _get)
    monkeypatch.setattr(
        mod, "build_contracts",
        lambda *a, **k: [{"id": "s1", "candidate": True, "status": "active",
                          "notice_due_soon": False, "source": "detected"}],
    )
    hass = SimpleNamespace(bus=MagicMock())
    out = await mod.async_fire_contract_events(hass, [], today=TODAY)
    assert out["recurring_detected"] == 0
    hass.bus.async_fire.assert_not_called()


async def test_refresh_trigger_runs_the_notification_pass(monkeypatch) -> None:
    """A user import delivers exceptions too, not only the scheduled refresh."""
    from custom_components.finance_dashboard.api import refresh

    calls = []

    async def _after(hass, manager, now=None):
        calls.append(manager)

    monkeypatch.setattr(notify, "async_after_refresh", _after)

    class _Mgr:
        rate_limited_until = None
        demo_mode = False

        async def async_refresh_transactions(self, **kw):
            return []

        def get_refresh_status(self):
            return {"is_refreshing": False}

    mgr = _Mgr()
    monkeypatch.setattr(refresh, "_get_manager", lambda hass: mgr)
    user = SimpleNamespace(id="u1", is_admin=True)
    request = MagicMock()
    request.get.side_effect = lambda k, d=None: user if k == "hass_user" else d
    request.remote = "192.0.2.10"
    request.headers = {"User-Agent": "test"}

    async def _json():
        return {"trigger": "user_import"}

    request.json = _json
    request.app = {"hass": SimpleNamespace(data={})}
    view = refresh.FinanceDashboardRefreshTriggerView()
    view.json = lambda data, status_code=200: SimpleNamespace(_data=data, _status=status_code)
    resp = await view.post(request)
    assert resp._status == 200 and resp._data["ok"] is True
    assert calls == [mgr]
