"""Demo mode endpoints for Finance.

Provides:
- DemoToggleView  — switch demo mode to the requested state (admin only)
- DemoDataView    — return a fresh demo dataset (no manager required)
"""

from __future__ import annotations

import logging

from aiohttp import web
from homeassistant.components.http import HomeAssistantView

from ..const import DOMAIN
from ._helpers import _get_manager, is_admin

_LOGGER = logging.getLogger(__name__)


class FinanceDashboardDemoToggleView(HomeAssistantView):
    """Toggle demo mode on/off (admin only)."""

    url = f"/api/{DOMAIN}/demo/toggle"
    name = f"api:{DOMAIN}:demo_toggle"
    requires_auth = True

    async def post(self, request: web.Request) -> web.Response:
        """Set demo mode to ``{"enabled": bool}`` (idempotent) and return the state."""
        hass = request.app["hass"]

        if not is_admin(request):
            return self.json(
                {"error": "Admin access required"},
                status_code=403,
            )

        manager = _get_manager(hass)
        entry = hass.data.get(DOMAIN, {}).get("entry")

        if not manager or entry is None:
            # Without a manager, demo mode has no meaning — there is no
            # coordinator to push into, no entities to update, and no
            # persistence path. Return 503 so the frontend can guide the
            # user to complete the setup wizard first.
            return self.json({"error": "Not configured"}, status_code=503)

        # The same path as the toggle_demo service and the options dialog:
        # real-data backup, options persisted (survives a restart), entities
        # refreshed.
        from .. import async_apply_demo_mode

        # The panel sends the state its button promises ({"enabled": bool}):
        # a blind flip would turn the demo back on when another admin, the
        # options dialog or an automation switched it off meanwhile. Only a
        # body without the key (an older cached panel) still flips.
        try:
            body = await request.json()
        except Exception:
            body = None
        if isinstance(body, dict) and "enabled" in body:
            enabled = body["enabled"]
            if not isinstance(enabled, bool):
                return self.json({"error": "invalid_enabled"}, status_code=400)
        else:
            enabled = not manager.demo_mode
        coordinator = hass.data.get(DOMAIN, {}).get(f"{entry.entry_id}_coordinator")
        await async_apply_demo_mode(hass, entry, manager, coordinator, enabled)
        return self.json({"demo_mode": enabled})


class FinanceDashboardDemoDataView(HomeAssistantView):
    """Return demo data — works with or without a config entry."""

    url = f"/api/{DOMAIN}/demo/data"
    name = f"api:{DOMAIN}:demo_data"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        """Return a fresh demo dataset."""
        from ..demo import generate_demo_data

        data = generate_demo_data()
        # Strip internal keys
        data.pop("_demo_accounts", None)
        data.pop("_demo_transactions", None)
        data.pop("_demo_balances", None)
        return self.json(data)
