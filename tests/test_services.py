"""Service layer: admin gate on everything that spends, writes or exports; responses.

Runs against a fake service registry, so no running hass is needed.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError

from custom_components.finance_dashboard import _async_register_services
from custom_components.finance_dashboard.const import DOMAIN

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

    def async_register(self, domain, name, handler, schema=None, supports_response=None):
        assert domain == DOMAIN
        self.handlers[name] = (handler, supports_response or SupportsResponse.NONE)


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
    async def async_refresh(self):
        return None


async def _registered():
    services = _Services()
    hass = SimpleNamespace(services=services, auth=_Auth())
    manager = _Manager()
    await _async_register_services(hass, manager, _Coordinator())
    return services.handlers, manager


def _call(user_id, **data):
    return SimpleNamespace(context=SimpleNamespace(user_id=user_id), data=data)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ADMIN_ONLY)
async def test_non_admin_is_refused_before_anything_runs(name) -> None:
    handlers, manager = await _registered()
    handler, _mode = handlers[name]
    with pytest.raises(HomeAssistantError, match="admin_required"):
        await handler(_call("kid", category="food", limit=10, path="/config/x.xlsx"))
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
async def test_summary_response_is_aggregate_only_for_non_admins() -> None:
    handlers, _manager = await _registered()
    handler, _mode = handlers["get_monthly_summary"]
    public = await handler(_call("kid"))
    assert "recurring" not in public and "household" not in public
    assert public["last_refresh_stats"] == {"outcome": "ok", "error_count": 1}
    assert "Anna" not in repr(public)
    full = await handler(_call("adm"))
    assert full["recurring"] and full["household"]
