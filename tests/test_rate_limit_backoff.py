"""Tests for rate-limit backoff and the attended/background split.

PSD2 RTS Art. 36(5)(b) caps AISP access at four times per 24h *only when
the user is not in session*.  With PSU headers present the call is attended
and the cap does not apply — so an attended refresh must neither be blocked
by the gate nor punished with a day-long backoff.

Enable Banking documents a 6h retry for background fetches; the previous
implementation blocked until midnight, turning a 07:00 rate limit into a
lost day.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import ClassVar

import pytest
from homeassistant.util import dt as dt_util

# ---------------------------------------------------------------------------
# The endpoint gate
# ---------------------------------------------------------------------------


class _FakeUser:
    is_admin = True


class _FakeRequest:
    def __init__(self, hass, remote=None):
        self.app = {"hass": hass}
        self.remote = remote
        self._data = {"hass_user": _FakeUser()}

    def get(self, key, default=None):
        return self._data.get(key, default)

    async def json(self):
        # The explicit "Neu importieren" body; without it the view refuses
        # before any gating (covered in test_fetch_triggers.py).
        return {"trigger": "user_import"}


class _FakeManager:
    def __init__(self, rate_limited_until):
        self.rate_limited_until = rate_limited_until
        self.calls: list = []

    def get_refresh_status(self):
        return {"rate_limited_until": self.rate_limited_until}

    async def async_refresh_transactions(self, psu_ip=None, psu_ua=None):
        self.calls.append(psu_ip)
        return []


@pytest.fixture
def refresh_view(monkeypatch):
    """Return (view, install_manager) with the manager lookup patched."""
    from custom_components.finance_dashboard.api import refresh as refresh_mod

    holder: dict = {}

    def _install(manager):
        holder["manager"] = manager
        monkeypatch.setattr(refresh_mod, "_get_manager", lambda hass: manager)
        return manager

    return refresh_mod.FinanceDashboardRefreshTriggerView(), _install


@pytest.mark.asyncio
async def test_attended_refresh_is_not_gated(refresh_view):
    """The refresh button must work even while the background gate is set.

    Regression: a rate limit locked the manual refresh out entirely, so the
    user could not fetch data the bank would have served.
    """
    view, install = refresh_view
    manager = install(_FakeManager(dt_util.now() + timedelta(hours=5)))

    tasks: list = []

    class _Hass:
        data: ClassVar[dict] = {}

        def async_create_background_task(self, coro, name):
            tasks.append(asyncio.ensure_future(coro))

    await view.post(_FakeRequest(_Hass(), remote="192.168.1.50"))
    await asyncio.gather(*tasks)

    assert manager.calls == ["192.168.1.50"]


@pytest.mark.asyncio
async def test_background_refresh_is_gated(refresh_view):
    """Without a PSU IP the call is unattended and the cap does apply."""
    import json

    view, install = refresh_view
    manager = install(_FakeManager(dt_util.now() + timedelta(hours=5)))

    class _Hass:
        data: ClassVar[dict] = {}

    response = await view.post(_FakeRequest(_Hass(), remote=None))

    assert manager.calls == []
    assert json.loads(response.body)["reason"] == "rate_limited"


# ---------------------------------------------------------------------------
# Attended refresh-on-open policy
# ---------------------------------------------------------------------------


class _Entry:
    def __init__(self, options=None):
        self.options = options or {}
        self.data = {}


def _status_manager(options=None):
    """Manager with just enough state for get_refresh_status()."""
    from custom_components.finance_dashboard.manager import FinanceDashboardManager

    mgr = FinanceDashboardManager.__new__(FinanceDashboardManager)
    mgr._entry = _Entry(options)
    mgr._refresh_in_flight = False
    mgr._last_refresh = None
    mgr._last_refresh_stats = {}
    mgr._accounts = []
    mgr._transactions = []
    mgr._balances = {}
    mgr._demo_mode = False
    return mgr


def test_auto_refresh_on_open_is_retired():
    """Opening the panel never fetches: the compat fields say so."""
    status = _status_manager().get_refresh_status()
    assert status["auto_refresh_on_open"] is False
    assert status["auto_refresh_max_age_seconds"] == 0


def test_legacy_auto_refresh_option_cannot_revive_it():
    """A stale stored option must not re-enable fetch-on-open."""
    status = _status_manager(
        {"auto_refresh_on_open": True, "auto_refresh_max_age_minutes": 5}
    ).get_refresh_status()
    assert status["auto_refresh_on_open"] is False
    assert status["auto_refresh_max_age_seconds"] == 0
