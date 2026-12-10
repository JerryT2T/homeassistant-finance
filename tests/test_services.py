"""Service layer: admin gate on everything that spends, writes or exports; responses.

Runs against a fake service registry, so no running hass is needed.
"""

from __future__ import annotations

import asyncio
import inspect
from types import SimpleNamespace

import pytest
import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized

from custom_components.finance_dashboard import SERVICE_SCHEMAS, _async_register_services
from custom_components.finance_dashboard.const import DOMAIN
from custom_components.finance_dashboard.runtime import FinanceDashboardData

IBAN = "DE89370400440532013000"

ADMIN_ONLY = (
    "refresh_accounts",
    "refresh_transactions",
    "categorize_transactions",
    "set_budget_limit",
    "export_csv",
    "toggle_demo",
    "import_spreadsheet",
    "reprocess_data",
    "get_transfer_plan",
)


class _Services:
    def __init__(self) -> None:
        self.handlers: dict[str, tuple] = {}
        self.schemas: dict[str, object] = {}

    def async_register(self, domain, name, handler, schema=None, supports_response=None):
        assert domain == DOMAIN
        self.handlers[name] = (handler, supports_response or SupportsResponse.NONE)
        self.schemas[name] = schema


class _Auth:
    users = {  # noqa: RUF012
        "adm": SimpleNamespace(is_admin=True),
        "kid": SimpleNamespace(is_admin=False),
    }

    async def async_get_user(self, user_id):
        return self.users.get(user_id)


class _Manager:
    demo_mode = False

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def async_refresh_accounts(self):
        self.calls.append("refresh_accounts")

    async def async_refresh_transactions(self, **kwargs):
        self.calls.append("refresh_transactions")

    async def async_categorize_transactions(self):
        self.calls.append("categorize")

    async def async_set_budget_limit(self, category, limit):
        self.calls.append("set_budget_limit")

    async def async_export_csv(self, **kwargs):
        self.calls.append("export_csv")
        return "/config/www/finance.csv"

    def get_refresh_status(self):
        return {"is_refreshing": False}

    async def async_get_balance(self):
        return {
            "uid-1": {
                "account_name": "Giro",
                "iban": IBAN,
                "iban_masked": "****3000",
                "institution": "Testbank",
                "balances": [{"balanceType": "CLBD", "balanceAmount": {"amount": "10.00"}}],
            }
        }

    async def async_get_monthly_summary(self, month=None, year=None):
        return {
            "total_income": 3000,
            "total_expenses": 1000,
            "recurring": [{"creditor": "Arbeitgeber GmbH", "average_amount": 2500}],
            "household": {"members": [{"person": "Anna"}]},
            "last_refresh_stats": {"outcome": "ok", "errors": ["Anna Muster Giro: HTTP 403"]},
        }


class _Coordinator:
    def __init__(self) -> None:
        self.refreshed = 0

    async def async_refresh(self):
        self.refreshed += 1


class _ConfigEntries:
    """Just enough of hass.config_entries: lookup by state, options write."""

    def __init__(self, entries) -> None:
        self.entries = entries

    def async_entries(self, domain):
        assert domain == DOMAIN
        return list(self.entries)

    def async_update_entry(self, entry, options):
        entry.options = options


def _entry(manager, coordinator, state=ConfigEntryState.LOADED):
    return SimpleNamespace(
        entry_id="e1",
        state=state,
        options={},
        runtime_data=FinanceDashboardData(manager=manager, coordinator=coordinator),
    )


async def _setup(state=ConfigEntryState.LOADED):
    services = _Services()
    manager = _Manager()
    coordinator = _Coordinator()
    entry = _entry(manager, coordinator, state)
    hass = SimpleNamespace(services=services, auth=_Auth(), config_entries=_ConfigEntries([entry]))
    await _async_register_services(hass)
    return services, manager, coordinator, entry


async def _registered():
    services, manager, *_unused = await _setup()
    return services.handlers, manager


def _call(user_id, **data):
    return SimpleNamespace(context=SimpleNamespace(user_id=user_id), data=data)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ADMIN_ONLY)
async def test_non_admin_is_refused_before_anything_runs(name) -> None:
    handlers, manager = await _registered()
    handler, _mode = handlers[name]
    with pytest.raises(Unauthorized) as err:
        await handler(_call("kid", category="food", limit=10, path="/config/x.xlsx"))
    assert err.value.user_id == "kid"
    assert manager.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("user_id", ["adm", None])
@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("refresh_accounts", "refresh_accounts"),
        ("refresh_transactions", "refresh_transactions"),
        ("categorize_transactions", "categorize"),
        ("set_budget_limit", "set_budget_limit"),
        ("export_csv", "export_csv"),
    ],
)
async def test_admin_and_automation_still_run(name, expected, user_id) -> None:
    handlers, manager = await _registered()
    handler, _mode = handlers[name]
    await handler(_call(user_id, category="food", limit=10))
    assert manager.calls == [expected]


@pytest.mark.asyncio
async def test_every_value_returning_service_has_a_response_mode() -> None:
    handlers, _manager = await _registered()
    for name, (handler, mode) in handlers.items():
        returns = inspect.signature(handler).return_annotation
        if returns not in (None, "None"):
            assert mode != SupportsResponse.NONE, name


@pytest.mark.asyncio
async def test_balance_response_never_carries_the_full_iban() -> None:
    handlers, _manager = await _registered()
    handler, _mode = handlers["get_balance"]
    out = await handler(_call("kid"))
    assert IBAN not in repr(out)
    assert out["uid-1"]["iban_masked"] == "****3000"
    assert "iban" not in out["uid-1"]


@pytest.mark.asyncio
async def test_balance_response_keeps_its_key_across_a_relink() -> None:
    """The bank's account uid is new in every session; a template must not break."""
    from custom_components.finance_dashboard.account_identity import account_key

    handlers, manager = await _registered()
    handler, _mode = handlers["get_balance"]
    row = (await manager.async_get_balance())["uid-1"]
    keys = []
    for uid in ("uid-1", "uid-2"):
        account = {"id": uid, "iban": IBAN, "institution_id": "testbank"}
        manager._accounts = [account]

        async def balances(uid=uid):
            return {uid: row}

        manager.async_get_balance = balances
        out = await handler(_call("kid"))
        ((key, entry),) = out.items()
        assert key == account_key(account) and IBAN not in repr(out)
        assert entry["balance"] == 10.0 and len(entry["balances"]) == 1
        keys.append(key)
    assert keys[0] == keys[1]


def test_balance_response_loses_no_row() -> None:
    """An unmapped uid, or two uids of one account, keep their uid as the key."""
    from custom_components.finance_dashboard import _balance_response

    accounts = [{"id": "old", "key": "k"}, {"id": "new", "key": "k"}, "junk", {}]
    out = _balance_response({"old": {}, "new": {}, "other": {}}, accounts)
    assert set(out) == {"k", "new", "other"}
    assert out["other"]["balance"] is None and out["other"]["currency"] is None
    assert set(_balance_response({"u": {}})) == {"u"}


@pytest.mark.asyncio
async def test_summary_response_is_aggregate_only_for_non_admins() -> None:
    handlers, _manager = await _registered()
    handler, _mode = handlers["get_monthly_summary"]
    public = await handler(_call("kid"))
    assert "recurring" not in public and "household" not in public
    assert public["last_refresh_stats"] == {"outcome": "ok", "error_count": 1}
    assert "Anna" not in repr(public)
    full = await handler(_call("adm"))
    assert full["recurring"] and full["household"]


# -- lifecycle: services outlive no entry ---------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state", [ConfigEntryState.NOT_LOADED, ConfigEntryState.SETUP_IN_PROGRESS]
)
@pytest.mark.parametrize("name", sorted(SERVICE_SCHEMAS))
async def test_every_service_refuses_without_a_loaded_entry(name, state) -> None:
    """Disabled or unloaded entry: refuse, never run the shut-down manager."""
    services, manager, coordinator, _unused = await _setup(state)
    handler, _mode = services.handlers[name]
    with pytest.raises(ServiceValidationError) as err:
        await handler(_call("adm", category="groceries", limit=10, path="/config/x.xlsx"))
    assert err.value.translation_key == "not_loaded"
    assert err.value.translation_domain == DOMAIN
    assert manager.calls == []
    assert coordinator.refreshed == 0


@pytest.mark.asyncio
async def test_services_follow_the_entry_loaded_at_call_time() -> None:
    """Registered once; a reload's new manager is the one that runs."""
    services, first, _coordinator, entry = await _setup()
    handler, _mode = services.handlers["refresh_transactions"]
    await handler(_call("adm"))
    assert first.calls == ["refresh_transactions"]

    second = _Manager()
    entry.runtime_data = FinanceDashboardData(manager=second, coordinator=_Coordinator())
    await handler(_call("adm"))
    assert first.calls == ["refresh_transactions"]
    assert second.calls == ["refresh_transactions"]


def test_not_loaded_message_exists_in_every_language() -> None:
    import json
    from pathlib import Path

    pkg = Path(__file__).resolve().parent.parent / "custom_components" / "finance_dashboard"
    for rel in ("strings.json", "translations/en.json", "translations/de.json"):
        data = json.loads((pkg / rel).read_text(encoding="utf-8"))
        assert data["exceptions"]["not_loaded"]["message"], rel


EXCEPTION_KEYS = (
    "not_loaded",
    "demo_active",
    "refresh_failed",
    "path_required",
    "path_not_allowed",
    "file_not_found",
    "import_failed",
    "unknown_category",
    "credentials_missing",
    "credentials_invalid_pem",
    "storage_read_only",  # storage_guard: a save to an unreadable store
    "update_failed",  # coordinator: a failed cache read, class name only
)


def test_exception_messages_are_translated_with_the_same_placeholders() -> None:
    import json
    import re
    from pathlib import Path

    pkg = Path(__file__).resolve().parent.parent / "custom_components" / "finance_dashboard"
    texts = {
        rel: json.loads((pkg / rel).read_text(encoding="utf-8"))["exceptions"]
        for rel in ("strings.json", "translations/en.json", "translations/de.json")
    }
    base = texts["strings.json"]
    assert set(EXCEPTION_KEYS) <= set(base)
    for rel, exceptions in texts.items():
        assert set(exceptions) == set(base), rel
        for key, value in exceptions.items():
            placeholders = set(re.findall(r"{(\w+)}", value["message"]))
            assert placeholders == set(re.findall(r"{(\w+)}", base[key]["message"])), (rel, key)
    # the keys the code raises are exactly the translated ones
    source = "\n".join(
        f.read_text(encoding="utf-8")
        for f in [
            pkg / "__init__.py", pkg / "button.py", pkg / "manager" / "__init__.py",
            pkg / "storage_guard.py", pkg / "coordinator.py",
        ]
    )
    assert set(re.findall(r'translation_key="(\w+)"', source)) == set(EXCEPTION_KEYS)


def _hass_with_paths(allowed: bool):
    services = _Services()
    manager = _Manager()
    coordinator = _Coordinator()
    entry = _entry(manager, coordinator)
    hass = SimpleNamespace(
        services=services,
        auth=_Auth(),
        config_entries=_ConfigEntries([entry]),
        config=SimpleNamespace(is_allowed_path=lambda path: allowed),
    )
    return hass, services, manager


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "allowed", "key"),
    [("", True, "path_required"), ("/etc/passwd", False, "path_not_allowed")],
)
async def test_import_spreadsheet_input_errors_are_translated_validation_errors(
    path, allowed, key
) -> None:
    hass, services, _manager = _hass_with_paths(allowed)
    await _async_register_services(hass)
    handler, _mode = services.handlers["import_spreadsheet"]
    with pytest.raises(ServiceValidationError) as err:
        await handler(_call("adm", path=path))
    assert (err.value.translation_domain, err.value.translation_key) == (DOMAIN, key)


@pytest.mark.asyncio
async def test_import_spreadsheet_missing_file_and_bad_workbook_are_translated() -> None:
    hass, services, manager = _hass_with_paths(True)

    async def missing(path):
        raise FileNotFoundError(path)

    manager.async_import_spreadsheet = missing
    await _async_register_services(hass)
    handler, _mode = services.handlers["import_spreadsheet"]
    with pytest.raises(ServiceValidationError) as err:
        await handler(_call("adm", path="/config/x.xlsx"))
    assert err.value.translation_key == "file_not_found"
    assert err.value.translation_placeholders == {"path": "/config/x.xlsx"}

    async def broken(path):
        raise ValueError("no sheet")

    manager.async_import_spreadsheet = broken
    with pytest.raises(HomeAssistantError) as err:
        await handler(_call("adm", path="/config/x.xlsx"))
    assert not isinstance(err.value, ServiceValidationError)
    assert err.value.translation_key == "import_failed"
    assert err.value.translation_placeholders == {"error": "no sheet"}


# -- schemas --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_every_service_is_registered_with_its_schema() -> None:
    services, *_rest = await _setup()
    assert set(services.schemas) == set(SERVICE_SCHEMAS)
    for name, schema in services.schemas.items():
        assert schema is SERVICE_SCHEMAS[name], name


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("refresh_transactions", {"days": -5}),
        ("refresh_transactions", {"days": 0}),
        ("refresh_transactions", {"days": 1000000}),
        ("refresh_transactions", {"days": "many"}),
        ("get_monthly_summary", {"month": 13}),
        ("get_monthly_summary", {"month": 0}),
        ("get_monthly_summary", {"year": 1999}),
        ("get_transfer_plan", {"month": 13}),
        ("set_budget_limit", {"category": "groceries"}),
        ("set_budget_limit", {"limit": 10}),
        ("set_budget_limit", {"category": "food", "limit": 10}),
        ("set_budget_limit", {"category": "groceries", "limit": -1}),
        ("set_budget_limit", {"category": "groceries", "limit": 20000}),
        ("export_csv", {"date_from": "yesterday"}),
        ("export_csv", {"categories": ["groceries"]}),
        ("import_spreadsheet", {}),
        ("toggle_demo", {"extra": 1}),
        ("get_balance", {"anything": True}),
    ],
)
def test_schema_rejects_bad_input(name, data) -> None:
    with pytest.raises(vol.Invalid):
        SERVICE_SCHEMAS[name](data)


@pytest.mark.parametrize(
    ("name", "data", "expected"),
    [
        ("refresh_transactions", {"days": "30"}, {"days": 30}),
        ("refresh_transactions", {"days": 365}, {"days": 365}),
        ("refresh_transactions", {}, {}),
        ("get_monthly_summary", {"month": "5", "year": 2026}, {"month": 5, "year": 2026}),
        ("set_budget_limit", {"category": "groceries", "limit": "250"},
         {"category": "groceries", "limit": 250.0}),
        ("import_spreadsheet", {"path": "/config/x.xlsx"}, {"path": "/config/x.xlsx"}),
        ("toggle_demo", {}, {}),
    ],
)
def test_schema_accepts_and_coerces_good_input(name, data, expected) -> None:
    assert SERVICE_SCHEMAS[name](data) == expected


@pytest.mark.asyncio
async def test_export_csv_passes_validated_dates_as_iso_strings() -> None:
    seen: dict = {}
    services, manager, *_rest = await _setup()

    async def export(**kwargs):
        seen.update(kwargs)
        return "/config/finance_dashboard_exports/x.csv"

    manager.async_export_csv = export
    handler, _mode = services.handlers["export_csv"]
    data = SERVICE_SCHEMAS["export_csv"]({"date_from": "2026-01-01", "date_to": "2026-01-31"})
    await handler(_call("adm", **data))
    assert seen == {"date_from": "2026-01-01", "date_to": "2026-01-31"}


# -- demo mode: one path ----------------------------------------------------------


class _DemoManager:
    """Mimics set_demo_mode: switching off clears the in-memory data."""

    def __init__(self) -> None:
        self.demo_mode = False
        self._refresh_lock = asyncio.Lock()
        self._transactions = ["real-tx"]
        self._tx_by_account = {"a": ["real-tx"]}
        self._balances = {"a": 1}
        self._last_refresh = "yesterday"
        self._accounts = ["real-account"]
        self._recurring_patterns = ["rent"]
        self._last_refresh_stats = {"outcome": "ok", "accounts": 1}

    def set_demo_mode(self, enabled):
        self.demo_mode = enabled
        if enabled:
            self._transactions = ["demo-tx"]
            self._tx_by_account = {"d": ["demo-tx"]}
            self._balances = {"d": 9}
            self._accounts = ["demo-account"]
            self._recurring_patterns = []
            self._last_refresh_stats = {"outcome": "demo", "accounts": 3}
        else:
            self._transactions = []
            self._tx_by_account = {}
            self._balances = {}
            self._last_refresh = None
            self._accounts = []
            self._recurring_patterns = []


@pytest.mark.asyncio
async def test_toggle_demo_service_persists_and_restores_the_real_data() -> None:
    services = _Services()
    manager = _DemoManager()
    coordinator = _Coordinator()
    entry = _entry(manager, coordinator)
    hass = SimpleNamespace(services=services, auth=_Auth(), config_entries=_ConfigEntries([entry]))
    await _async_register_services(hass)
    handler, _mode = services.handlers["toggle_demo"]

    await handler(_call("adm"))
    assert manager.demo_mode is True
    assert entry.options == {"demo_mode": True}  # survives a restart
    assert manager._transactions == ["demo-tx"]

    await handler(_call("adm"))
    assert manager.demo_mode is False
    assert entry.options == {"demo_mode": False}
    # restored AFTER set_demo_mode cleared the data
    assert manager._transactions == ["real-tx"]
    assert manager._balances == {"a": 1}
    assert manager._accounts == ["real-account"]
    assert manager._recurring_patterns == ["rent"]
    assert manager._last_refresh == "yesterday"
    # the demo run's stats go too: the refresh card shows the real last import
    assert manager._last_refresh_stats == {"outcome": "ok", "accounts": 1}
    assert coordinator.refreshed == 2


@pytest.mark.asyncio
async def test_demo_toggle_waits_for_an_import_in_flight() -> None:
    """A toggle during a refresh must not split it (real rows into the demo state)."""
    from custom_components.finance_dashboard import async_apply_demo_mode

    manager = _DemoManager()
    entry = _entry(manager, None)
    hass = SimpleNamespace(config_entries=_ConfigEntries([entry]))

    await manager._refresh_lock.acquire()  # an import is running
    task = asyncio.ensure_future(async_apply_demo_mode(hass, entry, manager, None, True))
    for _ in range(5):
        await asyncio.sleep(0)
    assert not task.done() and manager.demo_mode is False
    assert manager._transactions == ["real-tx"]
    manager._refresh_lock.release()
    await task
    assert manager.demo_mode is True and manager._transactions == ["demo-tx"]


@pytest.mark.asyncio
async def test_demo_off_rederives_from_the_ledger() -> None:
    from custom_components.finance_dashboard import async_apply_demo_mode

    manager = _DemoManager()
    entry = _entry(manager, None)
    hass = SimpleNamespace(config_entries=_ConfigEntries([entry]))
    rederived: list[bool] = []

    async def _after_ledger_edit():
        rederived.append(manager.demo_mode)

    manager._ledger = object()
    manager._after_ledger_edit = _after_ledger_edit
    await async_apply_demo_mode(hass, entry, manager, None, True)
    assert rederived == []
    await async_apply_demo_mode(hass, entry, manager, None, False)
    assert rederived == [False]  # after demo was switched off, never inside the demo


class _ReprocessManager(_Manager):
    def __init__(self, demo: bool) -> None:
        super().__init__()
        self.demo_mode = demo

    async def async_reprocess_and_derive(self):
        self.calls.append("reprocess")
        return {"outcome": "demo" if self.demo_mode else "rebuilt", "transaction_count": 2}


@pytest.mark.asyncio
@pytest.mark.parametrize("demo", [False, True])
async def test_reprocess_service_takes_the_one_reprocess_path(demo) -> None:
    """reprocess_data and "Aktualisieren" share the manager method (and its demo guard)."""
    services = _Services()
    manager = _ReprocessManager(demo)
    coordinator = _Coordinator()
    entry = _entry(manager, coordinator)
    hass = SimpleNamespace(services=services, auth=_Auth(), config_entries=_ConfigEntries([entry]))
    await _async_register_services(hass)
    handler, _mode = services.handlers["reprocess_data"]
    out = await handler(_call("adm"))
    assert manager.calls == ["reprocess"]
    assert out["outcome"] == ("demo" if demo else "rebuilt")


def _listener_entry(options=None, accounts=None):
    return SimpleNamespace(
        entry_id="e1",
        options=dict(options or {}),
        data={"accounts": list(accounts or [])},
        subentries={},
    )


def _listener_hass():
    reloads: list[str] = []
    entries = _ConfigEntries([])
    entries.async_schedule_reload = reloads.append
    return SimpleNamespace(config_entries=entries), reloads


@pytest.mark.asyncio
async def test_options_listener_applies_demo_mode_live_without_reload() -> None:
    from custom_components.finance_dashboard import _entry_update_listener, _structure_signature

    entry = _listener_entry()
    manager = _DemoManager()
    coordinator = _Coordinator()
    listener = _entry_update_listener(_structure_signature(entry), manager, coordinator)
    hass, reloads = _listener_hass()

    entry.options = {"demo_mode": True}  # saved in the options dialog
    await listener(hass, entry)
    assert manager.demo_mode is True and reloads == []
    assert coordinator.refreshed == 1

    await listener(hass, entry)  # same options again (e.g. persisted by the helper)
    assert coordinator.refreshed == 1  # no double toggle

    entry.options = {"demo_mode": False}
    await listener(hass, entry)
    assert manager.demo_mode is False and manager._transactions == ["real-tx"]


@pytest.mark.asyncio
async def test_options_listener_reloads_for_the_total_balance_sensor_only() -> None:
    from custom_components.finance_dashboard import _entry_update_listener, _structure_signature

    entry = _listener_entry()
    manager = _DemoManager()
    listener = _entry_update_listener(_structure_signature(entry), manager, _Coordinator())
    hass, reloads = _listener_hass()

    entry.options = {"split_model": "pooled_equal", "remainder_mode": "keep"}
    await listener(hass, entry)
    assert reloads == []  # select-owned options never reload

    entry.options = {**entry.options, "enable_total_balance_sensor": True}
    await listener(hass, entry)
    assert reloads == ["e1"]
