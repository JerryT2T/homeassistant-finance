"""Fetch triggers: only explicit import, setup and the daily schedule hit the bank.

The allowlists are exact, per function: a new call site fails, and so does an
entry whose call is gone. Adding one is a decision - is it user-triggered or
the one scheduled fetch, and is the call attended or booked in the budget?
"""

from __future__ import annotations

import ast
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.ast_guard import PKG, modules, name_sites, scoped, used_name

LIVE_CALLS = {"async_refresh_transactions", "async_refresh_accounts", "_async_get_client"}
CLIENT_MODULE = "enablebanking_client.py"
_OUTSIDE = frozenset({CLIENT_MODULE})
CLIENT_CLASS = "EnableBankingClient"

# manager fetch -> every function that starts it
LIVE_CALL_SITES = {
    "async_refresh_transactions": {
        ("__init__.py", "_register_daily_refresh._daily_refresh"),  # the one scheduled fetch
        ("__init__.py", "_async_register_services.handle_refresh_transactions"),  # user service
        ("api/refresh.py", "_run_import"),  # "Neu importieren", explicit trigger checked
        ("button.py", "RefreshButton.async_press"),  # user button
    },
    "async_refresh_accounts": {
        ("__init__.py", "_async_register_services.handle_refresh_accounts"),  # user service
    },
    "_async_get_client": {
        ("manager/__init__.py", "FinanceDashboardManager.async_refresh_accounts"),
        ("manager/_refresh.py", "RefreshMixin._do_refresh"),
    },
}

# bank client method -> every function outside the client that may call it
BANK_CALL_SITES = {
    # Enable Banking's own catalogue: no bank, no quota
    "async_get_institutions": {
        ("config_flow.py", "_async_validate_credentials"),
        ("config_flow.py", "BankSubentryFlow.async_step_user"),
        ("manager/_refresh.py", "RefreshMixin._async_probe_application_key"),
    },
    # linking a bank, user in session
    "async_create_auth": {("connect.py", "async_start_authorization")},
    "async_create_session": {("connect.py", "async_complete_session")},
    # account level: this is what a bank caps at 4 a day
    "async_get_account_details": {
        ("connect.py", "async_probe_account_records"),
        ("manager/__init__.py", "FinanceDashboardManager.async_refresh_accounts"),
        ("manager/_refresh.py", "RefreshMixin._async_enrich_account"),
    },
    "async_get_transactions": {("manager/_refresh.py", "RefreshMixin._async_fetch_window")},
    "async_get_balances": {("manager/_refresh.py", "RefreshMixin._do_refresh")},
}
ACCOUNT_LEVEL = {"async_get_account_details", "async_get_transactions", "async_get_balances"}

# every function that may hold a client at all
CLIENT_FACTORIES = {CLIENT_CLASS, "async_build_client", "_async_client", "_get_setup_client"}
CLIENT_BUILDERS = {
    ("__init__.py", "_async_credentials_problem"),  # checks the key locally, calls nothing
    ("api/_helpers.py", "_get_setup_client"),  # no view calls it today
    ("config_flow.py", "_async_validate_credentials"),
    ("config_flow.py", "BankSubentryFlow._async_client"),
    ("config_flow.py", "BankSubentryFlow.async_step_user"),
    ("config_flow.py", "BankSubentryFlow.async_step_authorize"),
    ("config_flow.py", "BankSubentryFlow.async_step_finish"),
    ("connect.py", "async_build_client"),
    ("manager/_refresh.py", "RefreshMixin._async_get_client"),
    ("reprocess.py", "replay"),  # the class's static page parsers only
}

def _client_methods() -> set[str]:
    tree = ast.parse((PKG / CLIENT_MODULE).read_text(encoding="utf-8"))
    (cls,) = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == CLIENT_CLASS]
    methods = {f.name for f in cls.body if isinstance(f, ast.AsyncFunctionDef)}
    return methods - {"async_close"}  # frees the HTTP session, calls no one


def test_live_calls_only_from_known_trigger_functions():
    assert set(LIVE_CALL_SITES) == LIVE_CALLS
    assert name_sites(LIVE_CALLS, skip=_OUTSIDE) == LIVE_CALL_SITES


def test_every_bank_call_site_is_listed():
    """Any use of a client method: a getter or a GET view that calls the bank fails here."""
    sites = name_sites(_client_methods(), skip=_OUTSIDE)
    used = {name: where for name, where in sites.items() if where}
    assert used == BANK_CALL_SITES


def test_only_listed_functions_build_a_bank_client():
    sites = name_sites(CLIENT_FACTORIES, skip=_OUTSIDE)
    assert set().union(*sites.values()) == CLIENT_BUILDERS


def test_every_account_level_call_is_attended_or_booked():
    """It passes the user's PSU values on, or its function books a background call."""
    offenders = []
    for rel, tree in modules():
        if rel == CLIENT_MODULE:
            continue
        nodes = list(scoped(tree))
        booking = {
            scope
            for scope, n in nodes
            if isinstance(n, ast.Call)
            and used_name(n.func) == "record_attempt"
            and any(
                k.arg == "attended" and isinstance(k.value, ast.Constant) and k.value.value is False
                for k in n.keywords
            )
        }
        for scope, n in nodes:
            if not isinstance(n, ast.Call) or used_name(n.func) not in ACCOUNT_LEVEL:
                continue
            if "psu_ip" not in {k.arg for k in n.keywords} and scope not in booking:
                offenders.append(f"{rel}:{n.lineno} {scope}")
    assert offenders == []


def test_coordinator_and_get_views_never_fetch():
    for rel in ("coordinator.py",):
        src = (PKG / rel).read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                assert node.attr not in LIVE_CALLS, f"{rel}:{node.lineno}"
    for path in (PKG / "api").glob("*.py"):
        if path.name == "refresh.py":
            continue
        src = path.read_text(encoding="utf-8")
        for name in LIVE_CALLS:
            assert name not in src, f"{path.name} references {name}"


def test_reprocess_core_has_no_client_access():
    src = (PKG / "manager" / "_persistence.py").read_text(encoding="utf-8")
    for name in LIVE_CALLS:
        assert name not in src


def _request(body, is_admin=True):
    user = MagicMock(is_admin=is_admin)
    request = MagicMock()
    request.get.side_effect = lambda k, d=None: user if k == "hass_user" else d
    hass = MagicMock(data={})
    request.tasks = []
    hass.async_create_background_task = lambda coro, name: request.tasks.append(
        asyncio.ensure_future(coro)
    )
    request.app = {"hass": hass}
    request.remote = "10.0.0.5"
    request.headers = {"User-Agent": "Mozilla/5.0 (Test)"}
    if isinstance(body, Exception):
        request.json = AsyncMock(side_effect=body)
    else:
        request.json = AsyncMock(return_value=body)
    return request


def _view(cls):
    view = cls()
    view.json = lambda data, status_code=200: MagicMock(_data=data, _status=status_code)
    return view


def _manager():
    manager = MagicMock()
    manager.rate_limited_until = None
    manager.async_refresh_transactions = AsyncMock()
    manager.async_refresh_accounts = AsyncMock()
    manager.async_reprocess_and_derive = AsyncMock(return_value={"outcome": "rebuilt"})
    manager.get_refresh_status.return_value = {}
    return manager


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body", [{}, None, [], {"trigger": "panel_open"}, {"trigger": ""}, ValueError("no body")]
)
async def test_post_refresh_without_explicit_trigger_never_calls_bank(body):
    from custom_components.finance_dashboard.api import FinanceDashboardRefreshTriggerView

    manager = _manager()
    with patch("custom_components.finance_dashboard.api.refresh._get_manager", return_value=manager):
        response = await _view(FinanceDashboardRefreshTriggerView).post(_request(body))

    assert response._status == 400
    assert response._data["reason"] == "explicit_trigger_required"
    manager.async_refresh_transactions.assert_not_called()
    manager.async_refresh_accounts.assert_not_called()


@pytest.mark.asyncio
async def test_post_refresh_with_explicit_trigger_calls_bank_attended():
    from custom_components.finance_dashboard.api import FinanceDashboardRefreshTriggerView

    manager = _manager()
    request = _request({"trigger": "user_import"})
    with patch("custom_components.finance_dashboard.api.refresh._get_manager", return_value=manager):
        response = await _view(FinanceDashboardRefreshTriggerView).post(request)
    await asyncio.gather(*request.tasks)

    assert response._data["ok"] is True
    # The PSU's own browser UA travels with its IP; nothing is invented.
    manager.async_refresh_transactions.assert_awaited_once_with(
        psu_ip="10.0.0.5", psu_ua="Mozilla/5.0 (Test)"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({}, None),
        ({"User-Agent": "   "}, None),
        ({"User-Agent": "evil" + chr(13) + chr(10) + "X-Injected: 1"}, None),
        ({"User-Agent": "M" * 400}, "M" * 256),
    ],
)
async def test_post_refresh_never_invents_or_forwards_a_bad_user_agent(headers, expected):
    from custom_components.finance_dashboard.api import FinanceDashboardRefreshTriggerView

    manager = _manager()
    request = _request({"trigger": "user_import"})
    request.headers = headers
    target = "custom_components.finance_dashboard.api.refresh._get_manager"
    with patch(target, return_value=manager):
        await _view(FinanceDashboardRefreshTriggerView).post(request)
    await asyncio.gather(*request.tasks)

    manager.async_refresh_transactions.assert_awaited_once_with(psu_ip="10.0.0.5", psu_ua=expected)


@pytest.mark.asyncio
async def test_reprocess_never_calls_bank():
    from custom_components.finance_dashboard.api.refresh import FinanceDashboardReprocessView

    manager = _manager()
    with patch("custom_components.finance_dashboard.api.refresh._get_manager", return_value=manager):
        response = await _view(FinanceDashboardReprocessView).post(_request({}))

    assert response._data["ok"] is True
    manager.async_reprocess_and_derive.assert_awaited_once()
    manager.async_refresh_transactions.assert_not_called()
    manager.async_refresh_accounts.assert_not_called()
