"""Refresh HTTP endpoints for Finance.

Provides:
- RefreshTriggerView  — starts the user-triggered live bank fetch (POST /refresh)
- RefreshStatusView   — cache-only status polling (GET /refresh_status)

An import may take minutes (a first one asks every bank for ten years), far
longer than a proxy keeps a silent request open.  So the POST only starts it,
and the panel polls the status; a panel opened meanwhile sees it as well.
"""

from __future__ import annotations

import logging
import secrets
from typing import Any

from aiohttp import web
from homeassistant.components.http import HomeAssistantView

from ..const import DOMAIN, EXPLICIT_IMPORT_TRIGGER
from ..freshness import public_refresh_stats
from ._helpers import _get_manager, is_admin

_LOGGER = logging.getLogger(__name__)

# Upper bound for a forwarded Psu-User-Agent; real browser UAs stay far below.
_PSU_UA_MAX_LEN = 256

# hass.data key of the user import: {"id", "running", "outcome", "fresh"}.  Not kept on
# the manager, so a config-entry reload during an import does not lose it.
_IMPORT_KEY = f"{DOMAIN}_import"


def import_state(hass: Any) -> dict[str, Any]:
    """The user import running now, else the last one (``outcome`` is its result)."""
    state = hass.data.get(_IMPORT_KEY)
    state = state if isinstance(state, dict) else {}
    return {
        "id": state.get("id"),
        "running": bool(state.get("running")),
        "outcome": state.get("outcome"),
        # the manager's stats are this import's own, not an earlier run's
        "fresh": bool(state.get("fresh")),
    }


def _status(hass: Any, manager: Any) -> dict[str, Any]:
    return {**manager.get_refresh_status(), "import": import_state(hass)}


def _start_import(hass: Any, manager: Any, psu_ip: str | None, psu_ua: str | None) -> bool:
    """Start the import in the background; False when one is running already."""
    if import_state(hass)["running"]:
        return False
    state = {"id": secrets.token_hex(8), "running": True, "outcome": None}
    hass.data[_IMPORT_KEY] = state
    hass.async_create_background_task(
        _run_import(hass, manager, psu_ip, psu_ua, state), f"{DOMAIN}_user_import"
    )
    return True


async def _run_import(
    hass: Any, manager: Any, psu_ip: str | None, psu_ua: str | None, state: dict[str, Any]
) -> None:
    """One user import and what follows it; never raises, always ends ``state``."""
    outcome, fresh = "error", False
    try:
        before = (manager.get_refresh_status().get("stats") or {}).get("started_at")
        await manager.async_refresh_transactions(psu_ip=psu_ip, psu_ua=psu_ua)
        stats = manager.get_refresh_status().get("stats") or {}
        # A debounced run leaves the previous run's stats in place.
        fresh = stats.get("started_at") != before
        outcome = str(stats.get("outcome") or "ok") if fresh else "debounced"
        await _after_import(hass, manager)
    except Exception:
        _LOGGER.exception("User import failed")
    finally:
        state.update(running=False, outcome=outcome, fresh=fresh)


async def _after_import(hass: Any, manager: Any) -> None:
    # Push fresh data through the coordinator so entity states update in
    # lockstep with the user's click.
    domain_data = hass.data.get(DOMAIN, {})
    entry = domain_data.get("entry")
    if entry:
        coordinator = domain_data.get(f"{entry.entry_id}_coordinator")
        if coordinator:
            try:
                await coordinator.async_refresh()
            except Exception:
                _LOGGER.exception("Coordinator refresh after live fetch failed")

    # Exceptions and contract events on what was just imported: reads the
    # cache only (no further bank call), deduped, never raises.
    from ..notify import async_after_refresh

    await async_after_refresh(hass, manager)


class FinanceDashboardRefreshStatusView(HomeAssistantView):
    """Cache-only refresh status — safe for unbounded polling.

    Returns the snapshot produced by ``manager.get_refresh_status()`` plus
    ``import`` (id, running, outcome) of the user import.
    Used by the frontend to poll while a refresh is in flight and to
    render cache-age + last-stats in the header without ever hitting
    the banking API. Non-admins get the stats without the
    errors (account and bank names), like ``GET /summary``.
    """

    url = f"/api/{DOMAIN}/refresh_status"
    name = f"api:{DOMAIN}:refresh_status"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        """Return the current refresh snapshot (no API calls)."""
        hass = request.app["hass"]
        manager = _get_manager(hass)

        if not manager:
            return self.json(
                {
                    "is_refreshing": False,
                    "has_cache": False,
                    "error": "Not configured",
                    # an import outlives a config-entry reload
                    "import": import_state(hass),
                }
            )

        status = _status(hass, manager)
        if not is_admin(request):
            status = {**status, "stats": public_refresh_stats(status.get("stats"))}
        return self.json(status)


class FinanceDashboardRefreshTriggerView(HomeAssistantView):
    """Explicit user-triggered refresh — the ONLY allowed live-fetch entry.

    Starts the import and returns at once; ``GET /refresh_status`` tells when
    it is done (``import.running``) and how it went. A POST while one is
    running joins it (``started: false``) instead of queueing a second fetch.
    Hard Rule: only invoked on user-initiated actions.
    """

    url = f"/api/{DOMAIN}/refresh"
    name = f"api:{DOMAIN}:refresh"
    requires_auth = True

    async def post(self, request: web.Request) -> web.Response:
        """Start a refresh; the panel follows it on the status endpoint."""
        hass = request.app["hass"]

        # R9: live bank fetches are admin-only — only admins may consume the
        # 4/day rate limit.  Non-admin users can still read cached data via
        # /balances, /summary, /transactions (aggregate view).
        if not is_admin(request):
            return self.json({"ok": False, "error": "admin_required"}, status_code=403)

        manager = _get_manager(hass)

        if not manager:
            return self.json({"error": "Not configured"}, status_code=404)

        # Server-side fetch-trigger gate.  Imports are rate limited and must
        # not be a side effect of page views, so the bank is only called when
        # the request states it is the explicit "Neu importieren" action.  A
        # bare POST (e.g. an automatic call on panel open) is refused before
        # any client is touched.
        if not await _is_explicit_import(request):
            return self.json(
                {
                    "ok": False,
                    "reason": "explicit_trigger_required",
                    "status": _status(hass, manager),
                },
                status_code=400,
            )

        # Forward PSU IP from the originating request so Enable Banking can
        # include it in audit trails as required by PSD2 RTS.  ``request.remote``
        # is the direct-connection IP; when behind a proxy the real IP may be
        # in X-Forwarded-For, but we intentionally use only the direct value
        # to avoid header-injection spoofing.
        psu_ip: str | None = getattr(request, "remote", None)
        # Psu-User-Agent is the PSU's own browser UA from this same request,
        # never a value of ours; without one the header is simply omitted.
        psu_ua = _psu_user_agent(request) if psu_ip else None

        # Short-circuit when already rate-limited so the UI can show a clear
        # message instead of waiting for an HTTP 429 round-trip.  This gate
        # applies to background calls only: with a PSU IP the request carries
        # PSU headers, which makes it attended, and PSD2 RTS Art. 36(5)(b)
        # caps only unattended access.  Gating the button the user just
        # pressed would refuse a call the bank actually permits.
        if manager.rate_limited_until and not psu_ip:
            return self.json(
                {
                    "ok": False,
                    "reason": "rate_limited",
                    "status": _status(hass, manager),
                }
            )

        started = _start_import(hass, manager, psu_ip, psu_ua)
        return self.json({"ok": True, "started": started, "status": _status(hass, manager)})


def _psu_user_agent(request: web.Request) -> str | None:
    """The request's User-Agent, fit for a header — or None, never a default."""
    headers = getattr(request, "headers", None)
    try:
        value = headers.get("User-Agent") if headers is not None else None
    except Exception:
        return None
    if not isinstance(value, str):
        return None
    value = value.strip()
    # Control characters (CR/LF above all) would split the header.
    if not value or not value.isprintable():
        return None
    return value[:_PSU_UA_MAX_LEN]


async def _is_explicit_import(request: web.Request) -> bool:
    """True only when the JSON body carries ``{"trigger": "user_import"}``."""
    try:
        body = await request.json()
    except Exception:
        return False
    return isinstance(body, dict) and body.get("trigger") == EXPLICIT_IMPORT_TRIGGER


class FinanceDashboardReprocessView(HomeAssistantView):
    """"Aktualisieren": rebuild everything from the stored raw data.

    Never calls the bank and never touches the fetch budget.
    """

    url = f"/api/{DOMAIN}/reprocess"
    name = f"api:{DOMAIN}:reprocess"
    requires_auth = True

    async def post(self, request: web.Request) -> web.Response:
        """Replay the raw archive, re-derive, push the coordinator."""
        hass = request.app["hass"]
        if not is_admin(request):
            return self.json({"ok": False, "error": "admin_required"}, status_code=403)
        manager = _get_manager(hass)
        if not manager:
            return self.json({"error": "Not configured"}, status_code=404)

        try:
            stats = await manager.async_reprocess_and_derive()
        except Exception as exc:
            _LOGGER.exception("Reprocess failed")
            return self.json({"ok": False, "reason": "error", "message": str(exc)[:200]})
        if stats.get("outcome") == "demo":
            # demo data has no raw archive; the real ledger stays out of the demo view
            return self.json({"ok": False, "reason": "demo_mode", "stats": stats})

        domain_data = hass.data.get(DOMAIN, {})
        entry = domain_data.get("entry")
        coordinator = domain_data.get(f"{entry.entry_id}_coordinator") if entry else None
        if coordinator:
            try:
                await coordinator.async_refresh()
            except Exception:
                _LOGGER.exception("Coordinator refresh after reprocess failed")

        ok = stats.get("outcome") in ("rebuilt", "empty")
        return self.json({"ok": ok, "stats": stats})


class FinanceDashboardFreshnessView(HomeAssistantView):
    """Cache-only data freshness, import log and monthly validity."""

    url = f"/api/{DOMAIN}/freshness"
    name = f"api:{DOMAIN}:freshness"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        """Admins get the full report, everyone else ``as_of`` / ``last_import``."""
        hass = request.app["hass"]
        manager = _get_manager(hass)
        if not manager:
            return self.json({"error": "Not configured"}, status_code=404)
        admin = is_admin(request)
        return self.json(manager.get_freshness(admin=admin))
