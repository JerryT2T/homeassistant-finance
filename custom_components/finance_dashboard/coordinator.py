"""DataUpdateCoordinator for Finance Dashboard.

Centralises all Enable Banking API calls so that:
- No entity ever calls the API directly
- Updates only happen on manual refresh (service call or UI button)
- Rate limits are respected (transactions refreshed only when stale)
- A single coordinator failure does not orphan individual entities
"""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


class FinanceDashboardCoordinator(DataUpdateCoordinator):
    """Fetch balances and monthly summary on manual refresh only.

    Entities read from coordinator.data — they never call the banking
    API themselves.  Structure of coordinator.data:
    {
        "balances": {account_id: {..., "balances": [...]}},
        "summary":  {month, year, total_income, total_expenses, ...},
    }
    """

    def __init__(self, hass: HomeAssistant, manager, entry: ConfigEntry | None = None) -> None:
        """Initialise coordinator with a reference to the manager.

        ``update_interval`` is ``None`` — this coordinator is deliberately
        disabled from automatic background polling.  It is a cache-only
        reader: ``_async_update_data`` reads from the manager's in-memory
        cache and NEVER calls the Enable Banking API directly.

        Live data enters the system exclusively through
        ``manager.async_refresh_transactions``, which is only invoked from
        explicit user-triggered paths (refresh button, service call, or the
        post-setup bootstrap).  Enable Banking enforces a 4/day per-ASPSP
        rate limit, so automatic background fetches are strictly forbidden.
        """
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=None,
        )
        self._manager = manager

    @property
    def manager(self):
        """The manager whose cache feeds this coordinator."""
        return self._manager

    async def _async_import_statistics(self) -> None:
        """Push new balance history into long-term statistics (never raises)."""
        try:
            from .balance_statistics import async_import_balance_statistics

            await async_import_balance_statistics(self.hass, self._manager)
        except Exception:
            _LOGGER.exception("Balance statistics import failed")

    async def async_load_cached(self) -> None:
        """Populate coordinator data from cache only — zero API calls.

        Used on startup to feed entities with cached transactions/balances
        without hitting the banking API. The user must click "Aktualisieren"
        to trigger real API calls.

        If the cache load fails, we still publish an empty snapshot so
        entities render ``unknown`` (cache miss) instead of ``unavailable``
        (no coordinator data at all). A fresh refresh heals both states.
        """
        try:
            summary = await self._manager.async_get_monthly_summary()
            rate_limited = self._manager.rate_limited_until
            self.async_set_updated_data(
                {
                    "balances": self._manager.get_cached_balances(),
                    "summary": summary,
                    "rate_limited_until": rate_limited.isoformat() if rate_limited else None,
                    "refresh_status": self._manager.get_refresh_status(),
                }
            )
            _LOGGER.debug("Loaded cached data into coordinator (no API calls)")
            await self._async_import_statistics()
        except Exception:
            _LOGGER.exception("Failed to load cached data into coordinator")
            # Publish an empty shell so entities have a valid (even if
            # empty) coordinator.data dict to read from. Without this,
            # sensors stay permanently unavailable after a cache-load
            # error, and no user action can revive them short of a
            # full restart.
            try:
                self.async_set_updated_data(
                    {
                        "balances": {},
                        "summary": {},
                        "rate_limited_until": None,
                        "refresh_status": self._manager.get_refresh_status(),
                    }
                )
            except Exception:
                _LOGGER.exception("Fallback empty-snapshot publish also failed")

    async def _async_update_data(self) -> dict:
        """Called on demand via async_refresh() (manual refresh only).

        This method is ONLY reached when the user explicitly triggers
        a refresh (UI button or service call). It never runs automatically.

        Cache-read only: balances and summary are read from the manager's
        in-memory cache — no live API calls. Live fetches happen inside
        ``manager.async_refresh_transactions`` (which also refreshes
        balances) and are gated by an explicit user trigger.
        """
        try:
            balances = await self._manager.async_get_balance()
            summary = await self._manager.async_get_monthly_summary()

            rate_limited = self._manager.rate_limited_until
            await self._async_import_statistics()
            return {
                "balances": balances,
                "summary": summary,
                "rate_limited_until": (rate_limited.isoformat() if rate_limited else None),
                "refresh_status": self._manager.get_refresh_status(),
            }
        except Exception as exc:
            # The class name only: the message of an arbitrary exception can
            # carry cache content into the log and last_exception.
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="update_failed",
                translation_placeholders={"error": type(exc).__name__},
            ) from exc
