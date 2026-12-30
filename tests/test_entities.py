"""Entity layer: unique_id stability, device tree, availability, button, setup.

Runs against fakes (no hass, no config subentries) so it works on HA 2025.1.
The real device registry (the bank -> account link, config_subentry_id grouping)
needs a Home Assistant with config subentries and is in
test_device_registry_links.py; the removal cascade is Home Assistant's own.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest

from custom_components.finance_dashboard import sensor as sensor_mod
from custom_components.finance_dashboard.account_identity import account_key
from custom_components.finance_dashboard.const import DOMAIN

ACCOUNT = {
    "id": "uid-session-1",
    "iban": "DE89370400440532013000",
    "name": "Giro",
    "institution": "Testbank",
    "currency": "EUR",
    "type": "personal",
}
BANK_ID = "01SUBENTRY"


class FakeManager:
    demo_mode = False

    def __init__(self, balances=True, status=True, available=False):
        self._accounts = [ACCOUNT]
        self.status = status
        self.refresh_calls: list[tuple] = []
        self.history = [
            {"at": "2026-05-01T08:15:00+00:00", "type": "CLBD", "amount": "10.5", "currency": "EUR"}
        ]

    def get_bank_status(self):
        if not self.status:
            return []
        return [
            {
                "bank_id": BANK_ID,
                "title": "Testbank",
                "budget_used_today": 2,
                "budget_limit": 4,
                "blocked_until": None,
                "last_success": "2026-05-01T08:15:00+00:00",
                "last_error": "http_401",
                "consent_valid_until": "2026-09-01T00:00:00+00:00",
                "consent_state": "ok",
            }
        ]

    def get_balance_history(self, key):
        return list(self.history)

    async def _async_bank_targets(self):
        return [{"bank_id": BANK_ID, "title": "Testbank", "accounts": [ACCOUNT], "valid_until": None}]

    async def async_refresh_transactions(self, *args, **kwargs):
        self.refresh_calls.append((args, kwargs))
        return []


class FakeCoordinator:
    last_update_success = True

    def __init__(self, manager, balances=None):
        self.manager = manager
        self.data = (
            {
                "balances": {
                    ACCOUNT["id"]: {
                        "balances": balances
                        or [{"balanceType": "CLBD", "balanceAmount": {"amount": "10.50"}}]
                    }
                },
                "summary": {},
            }
            if balances != "none"
            else None
        )
        self.listeners: list = []
        self.refreshed = 0

    def async_add_listener(self, cb, context=None):
        self.listeners.append(cb)
        return lambda: self.listeners.remove(cb)

    async def async_refresh(self):
        self.refreshed += 1


class FakeEntry:
    entry_id = "entry1"
    options: dict = {}  # noqa: RUF012
    data = {"accounts": [ACCOUNT]}  # noqa: RUF012
    subentries: dict = {}  # noqa: RUF012

    def __init__(self, manager, coordinator):
        from custom_components.finance_dashboard.runtime import FinanceDashboardData

        self.runtime_data = FinanceDashboardData(manager=manager, coordinator=coordinator)
        self.unloaders: list = []

    def async_on_unload(self, fn):
        self.unloaders.append(fn)


def _coord(**kw):
    return FakeCoordinator(FakeManager(), **kw)


def _field(device_info, name):
    """One ``DeviceInfo`` field: an attribute of the dataclass, a key of the old dict.

    Reading the dataclass by key is deprecated and stops working in 2027.12.
    """
    if dataclasses.is_dataclass(device_info):
        return getattr(device_info, name)
    return device_info.get(name)


# -- unique ids -------------------------------------------------------------


def test_balance_unique_id_is_unchanged():
    """The balance sensor id must stay what earlier versions registered."""
    entry = FakeEntry(FakeManager(), _coord())
    ent = sensor_mod.AccountBalanceSensor(entry.runtime_data.coordinator, entry, ACCOUNT, BANK_ID, "Testbank")
    assert ent.unique_id == f"{DOMAIN}_{account_key(ACCOUNT)}_balance"


def test_unique_id_schemes():
    c = _coord()
    key = account_key(ACCOUNT)
    assert sensor_mod.AccountAvailableBalanceSensor(c, ACCOUNT, BANK_ID, "T").unique_id == (
        f"{DOMAIN}_{key}_available_balance"
    )
    assert sensor_mod.AccountLastUpdateSensor(c, ACCOUNT, BANK_ID, "T").unique_id == (
        f"{DOMAIN}_{key}_last_update"
    )
    assert sensor_mod.BankConsentStateSensor(c, BANK_ID, "T").unique_id == (
        f"{DOMAIN}_bank_{BANK_ID}_consent_state"
    )
    assert sensor_mod.BankBudgetUsedSensor(c, BANK_ID, "T").unique_id == (
        f"{DOMAIN}_bank_{BANK_ID}_budget_used"
    )


def test_unique_id_survives_relink():
    """A new session uid must not change the entity identity."""
    relinked = {**ACCOUNT, "id": "uid-session-2"}
    c = _coord()
    a = sensor_mod.AccountLastUpdateSensor(c, ACCOUNT, BANK_ID, "T")
    b = sensor_mod.AccountLastUpdateSensor(c, relinked, BANK_ID, "T")
    assert a.unique_id == b.unique_id


# -- devices ------------------------------------------------------------------


def test_account_device_hangs_under_bank_device():
    c = _coord()
    acct = sensor_mod.AccountBalanceSensor(
        c, FakeEntry(c.manager, c), ACCOUNT, BANK_ID, "Testbank", "dev-bank"
    )
    bank = sensor_mod.BankConsentStateSensor(c, BANK_ID, "Testbank")
    assert (DOMAIN, f"account_{account_key(ACCOUNT)}") in _field(acct.device_info, "identifiers")
    assert _field(acct.device_info, "via_device_id") == "dev-bank"
    assert _field(bank.device_info, "identifiers") == {(DOMAIN, f"bank_{BANK_ID}")}
    assert _field(bank.device_info, "manufacturer") == "Testbank"
    assert str(_field(bank.device_info, "entry_type")).endswith("service")


@pytest.mark.parametrize(
    ("by_id", "bank_device_id", "expected"),
    [
        (True, "dev-bank", {"via_device_id": "dev-bank"}),
        (True, None, {}),
        (False, None, {"via_device": (DOMAIN, f"bank_{BANK_ID}")}),
    ],
)
def test_the_bank_link_follows_what_home_assistant_supports(
    monkeypatch, by_id, bank_device_id, expected
):
    """``via_device`` only where Home Assistant cannot link by device id.

    Independent of the installed version: 2027.8 removes the field, so a version
    that links by id must never get it, not even without a bank device id.
    """
    from custom_components.finance_dashboard import entity as entity_mod

    monkeypatch.setattr(entity_mod, "DeviceInfo", lambda **fields: fields)
    monkeypatch.setattr(entity_mod, "links_by_device_id", lambda: by_id)
    info = entity_mod.account_device_info(ACCOUNT, BANK_ID, "Testbank", bank_device_id)
    assert {k: v for k, v in info.items() if k.startswith("via_device")} == expected


def test_aggregates_live_on_main_device():
    c = _coord()
    entry = FakeEntry(c.manager, c)
    total = sensor_mod.TotalBalanceSensor(c, entry, [ACCOUNT])
    summary = sensor_mod.MonthlySummarySensor(c, entry)
    assert _field(total.device_info, "identifiers") == {(DOMAIN, "main_entry1")}
    assert summary.device_info == total.device_info


def _total_over(accounts, balances):
    c = _coord()
    c.data["balances"] = {
        uid: {"balances": [{"balanceType": "CLBD", "balanceAmount": {"amount": amount}}]}
        for uid, amount in balances.items()
    }
    return sensor_mod.TotalBalanceSensor(c, FakeEntry(c.manager, c), accounts)


def test_total_balance_keeps_accounts_without_iban():
    """Card and PayPal have no IBAN: keyed by the masked IBAN, only one survived."""
    accounts = [
        {"id": "pp", "iban": "", "name": "PayPal"},
        {"id": "visa", "iban": None, "name": "Visa"},
        {"id": "a", "iban": "XX00TEST00001234", "name": "Giro"},
    ]
    total = _total_over(accounts, {"pp": "100.00", "visa": "-50.00", "a": "10.00"})
    assert total.native_value == 60.0
    attrs = total.extra_state_attributes
    assert len(attrs["accounts"]) == 3 and attrs["account_count"] == 3
    assert attrs["accounts"]["****1234"] == 10.0
    assert "XX00TEST00001234" not in str(attrs)


def test_total_balance_keeps_ibans_with_the_same_last_digits():
    accounts = [
        {"id": "a", "iban": "XX00TEST00001234", "name": "Giro"},
        {"id": "b", "iban": "XX99TEST99991234", "name": "Tagesgeld"},
    ]
    total = _total_over(accounts, {"a": "5.00", "b": "7.00"})
    assert total.native_value == 12.0
    assert total.extra_state_attributes["accounts"] == {"****1234": 5.0, "****1234 (2)": 7.0}


def test_entities_have_translation_keys_and_entity_names():
    c = _coord()
    entry = FakeEntry(c.manager, c)
    ents = [
        sensor_mod.AccountBalanceSensor(c, entry, ACCOUNT, BANK_ID, "T"),
        sensor_mod.BankLastErrorSensor(c, BANK_ID, "T"),
        sensor_mod.MonthlySummarySensor(c, entry),
    ]
    for ent in ents:
        assert ent.has_entity_name is True
        assert ent.translation_key


# -- availability and values --------------------------------------------------


def test_balance_sensor_accepts_user_id_ha_users():
    """0.19+ stores ha_users as plain user ids; a crash here took every sensor down live."""
    c = _coord()
    for users, names in ((["u1", "u2"], ["u1", "u2"]), ([{"id": "u1", "name": "Anna"}], ["Anna"])):
        ent = sensor_mod.AccountBalanceSensor(
            c, FakeEntry(c.manager, c), {**ACCOUNT, "ha_users": users}, BANK_ID, "T"
        )
        assert ent._base_attrs["ha_users"] == names


def test_balance_unavailable_without_data():
    c = _coord(balances="none")
    ent = sensor_mod.AccountBalanceSensor(c, FakeEntry(c.manager, c), ACCOUNT, BANK_ID, "T")
    assert ent.available is False
    c2 = _coord()
    ent2 = sensor_mod.AccountBalanceSensor(c2, FakeEntry(c2.manager, c2), ACCOUNT, BANK_ID, "T")
    assert ent2.available is True
    assert ent2.native_value == 10.5
    assert ent2.native_unit_of_measurement == "EUR"


def test_available_balance_only_from_available_types():
    only_booked = _coord()
    ent = sensor_mod.AccountAvailableBalanceSensor(only_booked, ACCOUNT, BANK_ID, "T")
    assert ent.available is False
    both = _coord(
        balances=[
            {"balanceType": "CLBD", "balanceAmount": {"amount": "10"}},
            {"balanceType": "ITAV", "balanceAmount": {"amount": "250.25"}},
        ]
    )
    ent = sensor_mod.AccountAvailableBalanceSensor(both, ACCOUNT, BANK_ID, "T")
    assert ent.available is True
    assert ent.native_value == 250.25


def test_bank_entities_unavailable_when_bank_unknown():
    c = FakeCoordinator(FakeManager(status=False))
    for cls in (sensor_mod.BankConsentStateSensor, sensor_mod.BankLastErrorSensor):
        assert cls(c, BANK_ID, "T").available is False


def test_bank_sensor_values():
    c = _coord()
    assert sensor_mod.BankBudgetUsedSensor(c, BANK_ID, "T").native_value == 2
    assert sensor_mod.BankBudgetUsedSensor(c, BANK_ID, "T").extra_state_attributes == {"limit": 4}
    assert sensor_mod.BankConsentStateSensor(c, BANK_ID, "T").native_value == "ok"
    assert sensor_mod.BankLastErrorSensor(c, BANK_ID, "T").native_value == "unauthorized"
    assert sensor_mod.BankBlockedUntilSensor(c, BANK_ID, "T").native_value is None
    valid = sensor_mod.BankConsentValidUntilSensor(c, BANK_ID, "T").native_value
    assert valid == datetime(2026, 9, 1, tzinfo=UTC)
    last = sensor_mod.AccountLastUpdateSensor(c, ACCOUNT, BANK_ID, "T")
    assert last.native_value == datetime(2026, 5, 1, 8, 15, tzinfo=UTC)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "none"),
        ("consent_expired", "consent_expired"),
        ("rate_limited", "rate_limited"),
        ("http_403", "unauthorized"),
        ("http_503", "server_error"),
        ("ClientConnectorError", "network"),
        ("http_418", "other"),
    ],
)
def test_classify_error(raw, expected):
    assert sensor_mod.classify_error(raw) == expected
    from custom_components.finance_dashboard.const import BANK_ERROR_OPTIONS

    assert expected in BANK_ERROR_OPTIONS


# -- platform setup -----------------------------------------------------------


@pytest.mark.asyncio
async def test_sensor_setup_groups_under_bank_subentry(monkeypatch):
    registered: list[str] = []

    def register(hass, entry, bank):
        registered.append(bank.bank_id)
        return "dev-bank"

    monkeypatch.setattr(sensor_mod, "register_bank_device", register)
    manager = FakeManager()
    coordinator = FakeCoordinator(manager)
    entry = FakeEntry(manager, coordinator)
    calls: list[tuple[list, str | None]] = []

    def add(entities, update_before_add=False, config_subentry_id=None):
        calls.append((list(entities), config_subentry_id))

    await sensor_mod.async_setup_entry(None, entry, add)

    bank_calls = [c for c in calls if c[1] == BANK_ID]
    assert len(bank_calls) == 1
    names = {type(e).__name__ for e in bank_calls[0][0]}
    assert {"BankConsentStateSensor", "AccountBalanceSensor", "AccountLastUpdateSensor"} <= names
    assert "AccountAvailableBalanceSensor" not in names  # bank reports none yet
    # every account links to the device registered for its bank
    assert BANK_ID in registered
    accounts = [e for e in bank_calls[0][0] if type(e).__name__.startswith("Account")]
    assert accounts
    assert all(_field(e.device_info, "via_device_id") == "dev-bank" for e in accounts)
    # banks first, so their entities are listed above the accounts
    assert type(bank_calls[0][0][0]).__name__.startswith("Bank")
    main_calls = [c for c in calls if c[1] is None]
    assert {type(e).__name__ for e in main_calls[0][0]} == {"MonthlySummarySensor"}

    # the bank starts reporting an available balance -> entity appears later
    coordinator.data["balances"][ACCOUNT["id"]]["balances"].append(
        {"balanceType": "ITAV", "balanceAmount": {"amount": "5"}}
    )
    for cb in list(coordinator.listeners):
        cb()
    assert any(
        type(e).__name__ == "AccountAvailableBalanceSensor" and sub == BANK_ID
        for ents, sub in calls
        for e in ents
    )


# -- button -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_refresh_button_is_background_without_psu_headers():
    from custom_components.finance_dashboard.button import RefreshButton

    manager = FakeManager()
    coordinator = FakeCoordinator(manager)
    button = RefreshButton(coordinator, FakeEntry(manager, coordinator))
    assert button.unique_id == f"{DOMAIN}_refresh"
    await button.async_press()
    assert manager.refresh_calls == [((), {})]  # no psu_ip, not scheduled
    assert coordinator.refreshed == 1


@pytest.mark.asyncio
async def test_refresh_button_refuses_in_demo_mode():
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.finance_dashboard.button import RefreshButton

    manager = FakeManager()
    manager.demo_mode = True
    coordinator = FakeCoordinator(manager)
    button = RefreshButton(coordinator, FakeEntry(manager, coordinator))
    with pytest.raises(HomeAssistantError) as err:
        await button.async_press()
    assert (err.value.translation_domain, err.value.translation_key) == (DOMAIN, "demo_active")
    assert manager.refresh_calls == []



class _FakeAuth:
    def __init__(self, users):
        self.users = users

    async def async_get_user(self, user_id):
        return self.users.get(user_id)


def _pressed_by(button, user_id, users):
    from types import SimpleNamespace

    button.hass = SimpleNamespace(auth=_FakeAuth(users))
    button._context = SimpleNamespace(user_id=user_id)


@pytest.mark.asyncio
async def test_refresh_button_refuses_a_non_admin():
    """A non-admin press would spend the bank's daily budget the 06:30 run needs."""
    from types import SimpleNamespace

    from homeassistant.exceptions import Unauthorized

    from custom_components.finance_dashboard.button import RefreshButton

    manager = FakeManager()
    coordinator = FakeCoordinator(manager)
    button = RefreshButton(coordinator, FakeEntry(manager, coordinator))
    _pressed_by(button, "kid", {"kid": SimpleNamespace(is_admin=False)})
    with pytest.raises(Unauthorized) as err:
        await button.async_press()
    assert err.value.user_id == "kid"
    assert manager.refresh_calls == []


@pytest.mark.asyncio
async def test_refresh_button_runs_for_an_admin_or_an_automation():
    from types import SimpleNamespace

    from custom_components.finance_dashboard.button import RefreshButton

    manager = FakeManager()
    coordinator = FakeCoordinator(manager)
    button = RefreshButton(coordinator, FakeEntry(manager, coordinator))
    _pressed_by(button, "adm", {"adm": SimpleNamespace(is_admin=True)})
    await button.async_press()
    _pressed_by(button, None, {})  # automation: no user in the context
    await button.async_press()
    assert len(manager.refresh_calls) == 2


def test_monthly_summary_attributes_carry_no_names():
    """Attributes reach every HA user and the recorder: aggregates only."""
    c = _coord()
    c.data["summary"] = {
        "balance": 10,
        "total_income": 3000,
        "recurring": [{"creditor": "Arbeitgeber GmbH", "average_amount": 2500}],
        "household": {"members": [{"person": "Anna", "net_income": 2500}]},
    }
    c.data["refresh_status"] = {
        "stats": {"outcome": "partial", "accounts": 2, "errors": ["Anna Muster Giro: HTTP 403"]}
    }
    ent = sensor_mod.MonthlySummarySensor(c, FakeEntry(c.manager, c))
    attrs = ent.extra_state_attributes
    assert "recurring" not in attrs and "household" not in attrs
    assert attrs["last_refresh_stats"] == {"outcome": "partial", "accounts": 2, "error_count": 1}
    assert "Anna" not in repr(attrs) and "Arbeitgeber" not in repr(attrs)
    assert {"categories", "last_refresh_stats"} <= ent._unrecorded_attributes

def test_cache_only_platforms_do_not_parallelise():
    from custom_components.finance_dashboard import button, number, select

    for mod in (sensor_mod, button, number, select):
        assert mod.PARALLEL_UPDATES == 0


def test_select_options_are_stable_slugs():
    from custom_components.finance_dashboard.select import REMAINDER_MODES, SPLIT_MODELS

    assert all(k == v for k, v in {**SPLIT_MODELS, **REMAINDER_MODES}.items())
    assert "pooled_equal" in SPLIT_MODELS


def test_number_has_translation_and_main_device():
    from homeassistant.const import EntityCategory

    from custom_components.finance_dashboard.number import BudgetLimitNumber

    num = BudgetLimitNumber(FakeEntry(FakeManager(), _coord()), "housing_cold")
    assert num.unique_id == f"{DOMAIN}_budget_housing_cold"
    assert num.translation_key == "budget_limit_housing_cold"
    assert num.entity_category is EntityCategory.CONFIG
    assert _field(num.device_info, "identifiers") == {(DOMAIN, "main_entry1")}


def test_config_entities_are_translated_with_icons_from_icons_json():
    """Every budget number and both selects: CONFIG category, a translated
    name in en and de, an icon in icons.json and no hard-coded icon."""
    import json
    from pathlib import Path

    from homeassistant.const import EntityCategory

    from custom_components.finance_dashboard import const
    from custom_components.finance_dashboard.number import BudgetLimitNumber
    from custom_components.finance_dashboard.select import (
        RemainderModeSelect,
        SplitModelSelect,
    )

    pkg = Path(const.__file__).parent
    icons = json.loads((pkg / "icons.json").read_text(encoding="utf-8"))["entity"]
    texts = [
        json.loads((pkg / rel).read_text(encoding="utf-8"))["entity"]
        for rel in ("strings.json", "translations/en.json", "translations/de.json")
    ]
    entry = FakeEntry(FakeManager(), _coord())
    entities = [("number", BudgetLimitNumber(entry, c)) for c in const.DEFAULT_CATEGORIES]
    entities += [("select", SplitModelSelect(entry)), ("select", RemainderModeSelect(entry))]
    for platform, ent in entities:
        key = ent.translation_key
        assert ent.entity_category is EntityCategory.CONFIG, key
        assert ent.icon is None, key  # icons.json, not a hard-coded override
        assert icons[platform][key]["default"].startswith("mdi:"), key
        for text in texts:
            name = text[platform][key]["name"]
            assert name and "{" not in name, key


def test_monthly_summary_is_unknown_without_a_summary():
    """The cache fallback publishes ``summary: {}``; that must read as unknown, not 0 EUR."""
    c = _coord()
    c.data["summary"] = {}
    c.data["refresh_status"] = {"is_refreshing": True, "demo_mode": False}
    ent = sensor_mod.MonthlySummarySensor(c, FakeEntry(c.manager, c))
    assert ent.native_value is None
    attrs = ent.extra_state_attributes
    for key in ("month", "year", "total_income", "total_expenses", "transaction_count"):
        assert key not in attrs
    assert attrs["demo_mode"] is False
    # frozen at the last refresh, so they are gone
    assert not {"is_refreshing", "cache_age_seconds", "cache_is_stale"} & set(attrs)

    c.data["summary"] = None
    assert ent.native_value is None


def test_monthly_summary_reports_a_real_zero_balance():
    c = _coord()
    c.data["summary"] = {"balance": 0, "total_income": 0, "month": 5, "year": 2026}
    ent = sensor_mod.MonthlySummarySensor(c, FakeEntry(c.manager, c))
    assert ent.native_value == 0
    assert ent.extra_state_attributes["month"] == 5


_FILLED = {
    "balance": 120.5,
    "total_income": 3000,
    "total_expenses": 2879.5,
    "categories": {"groceries": -300},
    "transaction_count": 12,
    "fixed_costs": 900,
    "variable_costs": 600,
    "month": 5,
    "year": 2026,
    "period": {"start": "2026-04-28", "end": "2026-05-27"},
}


def _summary_sensor(manager_demo=False, snapshot_demo=False, **summary):
    c = _coord()
    c.manager.demo_mode = manager_demo
    c.data["summary"] = {**_FILLED, **summary}
    c.data["refresh_status"] = {"demo_mode": snapshot_demo}
    return sensor_mod.MonthlySummarySensor(c, FakeEntry(c.manager, c))


@pytest.mark.parametrize(
    ("manager_demo", "snapshot_demo"),
    [(True, True), (True, False), (False, True)],  # last: demo just switched off
)
def test_monthly_summary_publishes_no_demo_figure(manager_demo, snapshot_demo):
    """It is the real entity: a demo state would stay in history and statistics."""
    ent = _summary_sensor(manager_demo, snapshot_demo)
    assert ent.native_value is None
    assert ent.last_reset is None
    attrs = ent.extra_state_attributes
    assert attrs["demo_mode"] is True
    assert not set(attrs) & {
        "total_income", "total_expenses", "categories", "transaction_count",
        "fixed_costs", "variable_costs", "month", "year",
    }


def test_monthly_summary_publishes_the_balance_without_demo():
    ent = _summary_sensor()
    assert ent.native_value == 120.5
    attrs = ent.extra_state_attributes
    assert attrs["total_income"] == 3000 and attrs["demo_mode"] is False


def test_total_balance_publishes_no_demo_figure():
    c = _coord()
    ent = sensor_mod.TotalBalanceSensor(c, FakeEntry(c.manager, c), [ACCOUNT])
    assert ent.native_value == 10.5
    c.manager.demo_mode = True
    assert ent.native_value is None and ent.available is False
    assert ent.extra_state_attributes["accounts"] == {}


def test_monthly_summary_last_reset_is_the_cycle_start():
    from homeassistant.util import dt as dt_util

    reset = _summary_sensor().last_reset
    assert reset == dt_util.start_of_local_day(date(2026, 4, 28))
    assert reset.tzinfo is not None
    assert _summary_sensor(balance=-5).last_reset == reset  # only the balance moved
    later = _summary_sensor(period={"start": "2026-05-28"}).last_reset
    assert later == dt_util.start_of_local_day(date(2026, 5, 28))


@pytest.mark.parametrize("period", [None, {}, {"start": None}, {"start": "soon"}])
def test_monthly_summary_invents_no_last_reset(period):
    assert _summary_sensor(period=period).last_reset is None
    c = _coord()
    c.data["summary"] = {}
    assert sensor_mod.MonthlySummarySensor(c, FakeEntry(c.manager, c)).last_reset is None


def test_names_and_account_lists_stay_out_of_the_recorder():
    assert {"person", "ha_users"} <= sensor_mod.AccountBalanceSensor._unrecorded_attributes
    assert {
        "accounts", "excluded_accounts"
    } <= sensor_mod.TotalBalanceSensor._unrecorded_attributes


# -- admin gate on config entities (select / number) ----------------------------


class _GateEntry:
    """entry.options for a select, without a config entry registry."""

    entry_id = "entry1"

    def __init__(self, options=None):
        self.options = dict(options or {})


def _gated(entity, user_id, users):
    """Wire hass + context the way HA's entity service handler does."""
    from types import SimpleNamespace

    def _update(entry, *, options):
        entry.options = options

    entity.hass = SimpleNamespace(
        auth=_FakeAuth(users),
        config_entries=SimpleNamespace(async_update_entry=_update),
    )
    entity._context = SimpleNamespace(user_id=user_id)
    entity.async_write_ha_state = lambda: None


_USERS = {
    "kid": SimpleNamespace(is_admin=False),
    "adm": SimpleNamespace(is_admin=True),
}


@pytest.mark.asyncio
async def test_split_model_select_refuses_a_non_admin():
    """select.select_option is open to every user; the split model is an admin setting."""
    from homeassistant.exceptions import Unauthorized

    from custom_components.finance_dashboard.select import SplitModelSelect

    entry = _GateEntry({"split_model": "proportional"})
    sel = SplitModelSelect(entry)
    _gated(sel, "kid", _USERS)
    with pytest.raises(Unauthorized):
        await sel.async_select_option("equal")
    assert entry.options == {"split_model": "proportional"}
    assert sel.current_option == "proportional"


@pytest.mark.asyncio
@pytest.mark.parametrize("user_id", ["adm", None])
async def test_split_model_select_applies_for_an_admin_or_an_automation(user_id):
    from custom_components.finance_dashboard.select import RemainderModeSelect, SplitModelSelect

    entry = _GateEntry({"split_model": "proportional"})
    sel = SplitModelSelect(entry)
    _gated(sel, user_id, _USERS)
    await sel.async_select_option("equal")
    assert entry.options["split_model"] == "equal"
    rem = RemainderModeSelect(entry)
    _gated(rem, user_id, _USERS)
    await rem.async_select_option("equal_split")
    assert entry.options["remainder_mode"] == "equal_split"


@pytest.mark.asyncio
async def test_budget_limit_number_refuses_a_non_admin():
    """number.set_value is open to every user; set_budget_limit is admin only."""
    from homeassistant.exceptions import Unauthorized

    from custom_components.finance_dashboard.number import BudgetLimitNumber

    num = BudgetLimitNumber(FakeEntry(FakeManager(), _coord()), "housing_cold")
    _gated(num, "kid", _USERS)
    with pytest.raises(Unauthorized):
        await num.async_set_native_value(500)
    assert num.native_value == 0.0


@pytest.mark.asyncio
@pytest.mark.parametrize("user_id", ["adm", None])
async def test_budget_limit_number_applies_for_an_admin_or_an_automation(user_id):
    from custom_components.finance_dashboard.number import BudgetLimitNumber

    num = BudgetLimitNumber(FakeEntry(FakeManager(), _coord()), "housing_cold")
    _gated(num, user_id, _USERS)
    await num.async_set_native_value(500)
    assert num.native_value == 500


# -- disabled by default ----------------------------------------------------------


def test_diagnostic_detail_sensors_are_disabled_by_default():
    """Budget used, blocked until and last update: diagnostic, off until wanted.

    Consent state and last error back the repairs and stay enabled.
    """
    c = _coord()
    off = [
        sensor_mod.BankBudgetUsedSensor(c, BANK_ID, "T"),
        sensor_mod.BankBlockedUntilSensor(c, BANK_ID, "T"),
        sensor_mod.AccountLastUpdateSensor(c, ACCOUNT, BANK_ID, "T"),
    ]
    on = [
        sensor_mod.BankConsentStateSensor(c, BANK_ID, "T"),
        sensor_mod.BankLastErrorSensor(c, BANK_ID, "T"),
        sensor_mod.BankConsentValidUntilSensor(c, BANK_ID, "T"),
        sensor_mod.AccountBalanceSensor(c, FakeEntry(c.manager, c), ACCOUNT, BANK_ID, "T"),
    ]
    assert [e.entity_registry_enabled_default for e in off] == [False] * len(off)
    assert all(e.entity_registry_enabled_default for e in on)


# -- currencies -------------------------------------------------------------------


def _hass_currency(currency):
    return SimpleNamespace(config=SimpleNamespace(currency=currency))


def test_total_balance_never_adds_two_currencies():
    accounts = [
        {"id": "a", "iban": "XX00TEST00001234", "name": "Giro", "currency": "EUR"},
        {"id": "b", "iban": "", "name": "Revolut USD", "currency": "USD"},
    ]
    total = _total_over(accounts, {"a": "100.00", "b": "40.00"})
    total.hass = _hass_currency("EUR")
    assert total.native_value == 100.0
    assert total.native_unit_of_measurement == "EUR"
    attrs = total.extra_state_attributes
    assert attrs["accounts"] == {"****1234": 100.0}
    assert attrs["excluded_accounts"] == {"Revolut USD": "USD"}


def test_total_balance_uses_the_one_currency_all_accounts_share():
    accounts = [
        {"id": "a", "iban": "", "name": "A", "currency": "GBP"},
        {"id": "b", "iban": "", "name": "B", "currency": "GBP"},
    ]
    total = _total_over(accounts, {"a": "1.00", "b": "2.00"})
    total.hass = _hass_currency("EUR")
    assert total.native_unit_of_measurement == "GBP"
    assert total.native_value == 3.0
    assert "excluded_accounts" not in total.extra_state_attributes


def test_total_balance_is_unknown_without_an_account_in_the_home_currency():
    accounts = [
        {"id": "a", "iban": "", "name": "A", "currency": "USD"},
        {"id": "b", "iban": "", "name": "B", "currency": "GBP"},
    ]
    total = _total_over(accounts, {"a": "1.00", "b": "2.00"})
    total.hass = _hass_currency("EUR")
    assert total.native_value is None
    assert set(total.extra_state_attributes["excluded_accounts"].values()) == {"USD", "GBP"}


def test_aggregates_ignore_the_removed_currency_option():
    c = _coord()
    entry = FakeEntry(c.manager, c)
    entry.options = {"currency": "CHF"}
    summary = sensor_mod.MonthlySummarySensor(c, entry)
    total = sensor_mod.TotalBalanceSensor(c, entry, [ACCOUNT])
    assert summary.native_unit_of_measurement == "EUR"
    summary.hass = _hass_currency("SEK")
    assert summary.native_unit_of_measurement == "SEK"
    total.hass = _hass_currency("SEK")
    assert total.native_unit_of_measurement == "EUR"  # the account's own currency


def test_summary_keeps_the_accounts_currency_when_home_assistant_differs():
    c = _coord()
    entry = FakeEntry(c.manager, c)
    summary = sensor_mod.MonthlySummarySensor(c, entry, [ACCOUNT])
    summary.hass = _hass_currency("CHF")
    assert summary.native_unit_of_measurement == "EUR"
    mixed = [{**ACCOUNT, "currency": "EUR"}, {**ACCOUNT, "currency": "USD"}]
    summary = sensor_mod.MonthlySummarySensor(c, entry, mixed)
    summary.hass = _hass_currency("CHF")
    assert summary.native_unit_of_measurement == "CHF"


def test_budget_number_is_monetary_in_the_home_currency():
    from homeassistant.components.number import NumberDeviceClass

    from custom_components.finance_dashboard.number import BudgetLimitNumber

    num = BudgetLimitNumber(FakeEntry(FakeManager(), _coord()), "housing_cold")
    assert num.device_class == NumberDeviceClass.MONETARY
    assert num.native_unit_of_measurement == "EUR"
    num.hass = _hass_currency("CHF")
    assert num.native_unit_of_measurement == "CHF"


# -- layout and stale devices -------------------------------------------------------

DROPPED = {
    "id": "uid-dropped",
    "iban": "DE02120300000000202051",
    "name": "Tagesgeld",
    "institution": "Testbank",
    "currency": "EUR",
}


class _BankSub:
    subentry_type = "bank"

    def __init__(self, subentry_id, uids):
        self.subentry_id = subentry_id
        self.data = {"accounts": [{"uid": u} for u in uids]}


def _sub_entry(accounts, subs):
    entry = FakeEntry(FakeManager(), _coord())
    entry.data = {"accounts": accounts}
    entry.subentries = {s.subentry_id: s for s in subs}
    return entry


@pytest.mark.asyncio
async def test_unreferenced_accounts_do_not_come_back_on_a_legacy_bank():
    """A removed bank's records stay in entry.data; they must not get entities."""
    from custom_components.finance_dashboard.entity import async_bank_layout

    entry = _sub_entry([ACCOUNT, DROPPED], [_BankSub(BANK_ID, [ACCOUNT["id"]])])
    layout = await async_bank_layout(entry.runtime_data.manager, entry)
    assert [b.bank_id for b in layout] == [BANK_ID]
    assert [a["id"] for a in layout[0].accounts] == [ACCOUNT["id"]]


@pytest.mark.asyncio
async def test_orphans_keep_the_legacy_bank_without_subentries():
    from custom_components.finance_dashboard.const import LEGACY_BANK_ID
    from custom_components.finance_dashboard.entity import async_bank_layout

    entry = _sub_entry([ACCOUNT, DROPPED], [])
    layout = await async_bank_layout(entry.runtime_data.manager, entry)
    legacy = next(b for b in layout if b.bank_id == LEGACY_BANK_ID)
    assert [a["id"] for a in legacy.accounts] == [DROPPED["id"]]


def test_the_bank_device_is_registered_for_its_accounts(monkeypatch):
    """``via_device`` is deprecated: the account devices need the bank device's id."""
    from types import SimpleNamespace

    from custom_components.finance_dashboard import entity as entity_mod
    from homeassistant.helpers import device_registry as dr

    calls: list[dict] = []

    class NewRegistry:
        def async_get_or_create(
            self, *, config_entry_id, config_subentry_id=None, via_device_id=None, **info
        ):
            calls.append({"entry": config_entry_id, "subentry": config_subentry_id, **info})
            return SimpleNamespace(id="dev-bank")

    class OldRegistry:
        def async_get_or_create(self, *, config_entry_id, via_device=None, **info):
            raise AssertionError("older versions link by identifier")

    entry = SimpleNamespace(entry_id="entry1")
    bank = entity_mod.BankLayout(BANK_ID, "Testbank")
    monkeypatch.setattr(dr, "DeviceRegistry", NewRegistry, raising=False)
    monkeypatch.setattr(dr, "async_get", lambda hass: NewRegistry(), raising=False)
    assert entity_mod.register_bank_device(None, entry, bank) == "dev-bank"
    assert calls[0]["subentry"] == BANK_ID
    assert calls[0]["identifiers"] == {(DOMAIN, f"bank_{BANK_ID}")}

    monkeypatch.setattr(dr, "DeviceRegistry", OldRegistry, raising=False)
    assert entity_mod.register_bank_device(None, entry, bank) is None


class _Device:
    def __init__(self, device_id, ident):
        self.id = device_id
        self.identifiers = {(DOMAIN, ident)}


class _DeviceRegistry:
    def __init__(self, devices):
        self.devices = list(devices)
        self.removed: list[str] = []

    def async_remove_device(self, device_id):
        self.removed.append(device_id)


def _patch_device_registry(monkeypatch, devices):
    from homeassistant.helpers import device_registry as dr

    registry = _DeviceRegistry(devices)
    monkeypatch.setattr(dr, "async_get", lambda hass: registry)
    monkeypatch.setattr(
        dr, "async_entries_for_config_entry", lambda reg, entry_id: list(reg.devices)
    )
    return registry


def _devices():
    return [
        _Device("main", "main_entry1"),
        _Device("bank", f"bank_{BANK_ID}"),
        _Device("acct", f"account_{account_key(ACCOUNT)}"),
        _Device("legacy", "bank_legacy"),
        _Device("dropped", f"account_{account_key(DROPPED)}"),
    ]


@pytest.mark.asyncio
async def test_stale_bank_and_account_devices_are_pruned(monkeypatch):
    """The legacy bank after migration and a dropped account lose their device."""
    from custom_components.finance_dashboard.entity import async_prune_stale_devices

    registry = _patch_device_registry(monkeypatch, _devices())
    entry = _sub_entry([ACCOUNT, DROPPED], [_BankSub(BANK_ID, [ACCOUNT["id"]])])

    removed = await async_prune_stale_devices(None, entry, entry.runtime_data.manager)

    assert removed == 2
    assert sorted(registry.removed) == ["dropped", "legacy"]


@pytest.mark.asyncio
async def test_no_devices_are_pruned_while_no_account_is_linked(monkeypatch):
    from custom_components.finance_dashboard.entity import async_prune_stale_devices

    registry = _patch_device_registry(monkeypatch, _devices())
    entry = _sub_entry([], [_BankSub(BANK_ID, [ACCOUNT["id"]])])

    assert await async_prune_stale_devices(None, entry, entry.runtime_data.manager) == 0
    assert registry.removed == []


@pytest.mark.asyncio
async def test_only_stale_devices_can_be_deleted_by_hand():
    from custom_components.finance_dashboard import async_remove_config_entry_device

    entry = _sub_entry([ACCOUNT, DROPPED], [_BankSub(BANK_ID, [ACCOUNT["id"]])])
    allowed = {
        d.id: await async_remove_config_entry_device(None, entry, d) for d in _devices()
    }
    assert allowed == {
        "main": False,
        "bank": False,
        "acct": False,
        "legacy": True,
        "dropped": True,
    }

    unloaded = _sub_entry([ACCOUNT], [])
    del unloaded.runtime_data
    assert await async_remove_config_entry_device(None, unloaded, _devices()[3]) is False
