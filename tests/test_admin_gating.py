"""R9 — /refresh endpoint must require admin.

Tests the is_admin check on FinanceDashboardRefreshTriggerView.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest


def _make_request(is_admin: bool) -> MagicMock:
    user = MagicMock()
    user.is_admin = is_admin
    request = MagicMock()
    request.get.side_effect = lambda key, default=None: user if key == "hass_user" else default
    hass = MagicMock()
    hass.data = {}
    request.app = {"hass": hass}
    return request


class _FakeJsonMixin:
    """Minimal stand-in for HomeAssistantView.json()."""

    def json(self, data, status_code=200):
        resp = MagicMock()
        resp._data = data
        resp._status = status_code
        return resp


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_refresh_non_admin_gets_403() -> None:
    """Non-admin request to /refresh must return 403 admin_required."""
    from custom_components.finance_dashboard.api import FinanceDashboardRefreshTriggerView

    view = FinanceDashboardRefreshTriggerView()
    view.json = _FakeJsonMixin().json  # inject minimal json helper

    request = _make_request(is_admin=False)
    response = await view.post(request)

    assert response._status == 403, (
        f"Expected 403, got {response._status}"
    )
    assert response._data.get("error") == "admin_required", (
        f"Expected error='admin_required', got {response._data}"
    )


@pytest.mark.asyncio
async def test_refresh_missing_user_gets_403() -> None:
    """Request without hass_user must return 403."""
    from custom_components.finance_dashboard.api import FinanceDashboardRefreshTriggerView

    view = FinanceDashboardRefreshTriggerView()
    view.json = _FakeJsonMixin().json

    request = MagicMock()
    request.get.return_value = None  # no hass_user
    hass = MagicMock()
    hass.data = {}
    request.app = {"hass": hass}

    response = await view.post(request)

    assert response._status == 403


@pytest.mark.asyncio
async def test_refresh_admin_passes_gating() -> None:
    """Admin request must pass the is_admin gate (not get 403)."""
    from custom_components.finance_dashboard.api import (
        FinanceDashboardRefreshTriggerView,
    )

    view = FinanceDashboardRefreshTriggerView()
    view.json = _FakeJsonMixin().json

    request = _make_request(is_admin=True)

    # Patch _get_manager where it is *used* by the refresh view.
    with patch(
        "custom_components.finance_dashboard.api.refresh._get_manager",
        return_value=None,
    ):
        response = await view.post(request)

    # Should be 404 (not configured) — NOT 403 (admin gate)
    assert response._status == 404, (
        f"Expected 404 (no manager), got {response._status}"
    )


_STATUS = {
    "is_refreshing": False,
    "has_cache": True,
    "stats": {
        "outcome": "partial",
        "accounts": 2,
        "transactions": 40,
        "errors": [{"code": "http", "account": "Anna Muster Giro", "status": 403}],
    },
}


async def _refresh_status(is_admin: bool):
    from custom_components.finance_dashboard.api import FinanceDashboardRefreshStatusView

    view = FinanceDashboardRefreshStatusView()
    view.json = _FakeJsonMixin().json
    manager = MagicMock()
    manager.get_refresh_status.return_value = _STATUS
    with patch(
        "custom_components.finance_dashboard.api.refresh._get_manager",
        return_value=manager,
    ):
        return await view.get(_make_request(is_admin=is_admin))


@pytest.mark.asyncio
async def test_refresh_status_hides_errors_from_non_admin() -> None:
    """GET /refresh_status gives a non-admin the error count, never the names."""
    response = await _refresh_status(is_admin=False)

    stats = response._data["stats"]
    assert "errors" not in stats
    assert stats["error_count"] == 1
    assert stats["outcome"] == "partial"
    assert "Anna Muster" not in repr(response._data)
    assert response._data["has_cache"] is True


@pytest.mark.asyncio
async def test_refresh_status_keeps_errors_for_admin() -> None:
    response = await _refresh_status(is_admin=True)

    assert response._data["stats"]["errors"] == _STATUS["stats"]["errors"]


def test_admin_rule_has_one_owner() -> None:
    """Every API view asks ``_helpers.is_admin``; no private copy of the rule."""
    import re
    from pathlib import Path

    api = Path(__file__).resolve().parent.parent / "custom_components" / "finance_dashboard" / "api"
    offenders = []
    for path in sorted(api.glob("*.py")):
        if path.name == "_helpers.py":
            continue
        text = path.read_text(encoding="utf-8")
        if re.search(r"def _is_admin\b|\buser\.is_admin\b", text):
            offenders.append(path.name)
    assert offenders == []
