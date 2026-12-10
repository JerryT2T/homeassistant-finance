"""Finance Dashboard — Home Assistant Integration.

Provides a secure finance overview with live banking data via the Enable
Banking PSD2 Open Banking API (JWT-signed RS256). Tracks accounts,
transactions, and household budgets.

SECURITY: No financial data is ever stored in git or logs.
All credentials and tokens are stored in HA's encrypted .storage/ directory.
Live banking calls happen on explicit user-triggered paths (refresh button,
service call, setup bootstrap) plus exactly ONE scheduled refresh per day.
That spends a quarter of Enable Banking's 4/day/ASPSP budget and keeps the
data at most a day old; anything more frequent remains forbidden.
"""

from __future__ import annotations

import logging

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, SupportsResponse, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.event import async_track_time_change
from homeassistant.helpers.start import async_at_started

from .account_identity import account_key
from .balances import amount_of, pick_balance
from .const import (
    DEFAULT_CATEGORIES,
    DOMAIN,
    MAX_FETCH_DAYS,
    SERVICE_CATEGORIZE,
    SERVICE_EXPORT_CSV,
    SERVICE_GET_BALANCE,
    SERVICE_GET_SUMMARY,
    SERVICE_GET_TRANSFER_PLAN,
    SERVICE_IMPORT_SPREADSHEET,
    SERVICE_REFRESH_ACCOUNTS,
    SERVICE_REFRESH_TRANSACTIONS,
    SERVICE_REPROCESS_DATA,
    SERVICE_SET_BUDGET_LIMIT,
    SERVICE_TOGGLE_DEMO,
)
from .runtime import FinanceDashboardData, is_shut_down

PLATFORMS: list[Platform] = [
    Platform.BUTTON,
    Platform.SENSOR,
    Platform.NUMBER,
    Platform.SELECT,
]

_LOGGER = logging.getLogger(__name__)

type FinanceDashboardConfigEntry = ConfigEntry[FinanceDashboardData]


def _structure_signature(entry: ConfigEntry) -> tuple:
    """What forces a reload: the set of banks and accounts, and which entities exist.

    Options the selects write (split model, remainder mode) and options read
    live (raw retention, household view) stay out, so a select never reloads
    the entry. ``enable_total_balance_sensor`` is in: the sensor is created
    only at platform setup. ``demo_mode`` is applied live by the listener.
    """
    import json

    subs = getattr(entry, "subentries", None) or {}
    banks = tuple(
        sorted(
            (sid, json.dumps(dict(sub.data), sort_keys=True, default=str))
            for sid, sub in subs.items()
        )
    )
    accounts = tuple(sorted(account_key(a) for a in entry.data.get("accounts", [])))
    total_balance = bool((entry.options or {}).get("enable_total_balance_sensor", False))
    return (banks, accounts, total_balance)


CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


# Service schemas, matching services.yaml (whose selectors only constrain the UI).
_PERIOD_SCHEMA = vol.Schema(
    {
        vol.Optional("month"): vol.All(vol.Coerce(int), vol.Range(min=1, max=12)),
        vol.Optional("year"): vol.All(vol.Coerce(int), vol.Range(min=2020, max=2100)),
    }
)
SERVICE_SCHEMAS: dict[str, vol.Schema] = {
    SERVICE_REFRESH_ACCOUNTS: vol.Schema({}),
    SERVICE_REFRESH_TRANSACTIONS: vol.Schema(
        {vol.Optional("days"): vol.All(vol.Coerce(int), vol.Range(min=1, max=MAX_FETCH_DAYS))}
    ),
    SERVICE_IMPORT_SPREADSHEET: vol.Schema({vol.Required("path"): cv.string}),
    SERVICE_GET_TRANSFER_PLAN: _PERIOD_SCHEMA,
    SERVICE_GET_BALANCE: vol.Schema({}),
    SERVICE_GET_SUMMARY: _PERIOD_SCHEMA,
    SERVICE_CATEGORIZE: vol.Schema({}),
    SERVICE_SET_BUDGET_LIMIT: vol.Schema(
        {
            vol.Required("category"): vol.In(DEFAULT_CATEGORIES),
            vol.Required("limit"): vol.All(vol.Coerce(float), vol.Range(min=0, max=10000)),
        }
    ),
    SERVICE_TOGGLE_DEMO: vol.Schema({}),
    SERVICE_REPROCESS_DATA: vol.Schema({}),
    SERVICE_EXPORT_CSV: vol.Schema(
        {vol.Optional("date_from"): cv.date, vol.Optional("date_to"): cv.date}
    ),
}


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up the Finance Dashboard integration.

    Services live here, once per process, not per config entry: each handler
    resolves the loaded entry at call time and refuses when there is none, so
    an unloaded or disabled entry can never be driven into a bank call.
    """
    hass.data.setdefault(DOMAIN, {})
    await _async_register_services(hass)
    return True


async def _async_credentials_problem(hass: HomeAssistant) -> str | None:
    """``missing`` / ``invalid_pem`` for the stored Enable Banking key, else None.

    Local only (storage read, PEM parsing), never a request. A storage error
    is not the user's key, so it must not start a reauth; the refresh path
    reports it as before.
    """
    from .connect import async_credentials
    from .enablebanking_client import EnableBankingClient

    try:
        cred = await async_credentials(hass)
        stored = await cred.async_get_api_credentials()
    except Exception:  # storage trouble: see docstring
        _LOGGER.exception("Could not read the stored Enable Banking credentials")
        return None
    if not stored:
        return "missing"
    try:
        # Only parses the key: without a request no session is ever opened.
        EnableBankingClient(stored["application_id"], stored["private_key_pem"])
    except (ValueError, TypeError) as exc:
        _LOGGER.error("Stored Enable Banking private key is invalid (%s)", type(exc).__name__)
        return "invalid_pem"
    return None


async def async_setup_entry(hass: HomeAssistant, entry: FinanceDashboardConfigEntry) -> bool:
    """Set up Finance Dashboard from a config entry."""
    from homeassistant.exceptions import ConfigEntryAuthFailed

    # The reauth flow replaced the credentials repairs of older versions.
    from .repairs import clear_credentials_issues

    clear_credentials_issues(hass)

    # Without a usable application key nothing can ever reach Enable Banking:
    # ask for it through the reauth flow.
    problem = await _async_credentials_problem(hass)
    if problem == "missing":
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN, translation_key="credentials_missing"
        )
    if problem == "invalid_pem":
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN, translation_key="credentials_invalid_pem"
        )

    # Initialize the manager (core business logic)
    from .manager import FinanceDashboardManager
    from .taxonomy_migration import async_migrate_taxonomy

    # Legacy category slugs -> life areas (#112), once, before any store loads.
    try:
        await async_migrate_taxonomy(hass, entry.entry_id)
    except Exception:  # noqa: BLE001 - a failed migration must not block setup
        _LOGGER.exception("Category migration failed; legacy slugs kept")

    manager = FinanceDashboardManager(hass, entry)
    await manager.async_initialize()

    # Installs that predate bank subentries: turn the single stored session
    # into one bank subentry.  Never blocks setup — the virtual legacy bank
    # keeps working if this cannot run.
    try:
        await manager.async_migrate_legacy_session()
        manager.async_adopt_subentry_accounts()
        await manager.async_prune_orphan_sessions()
        await manager.async_update_consent_issues()
    except Exception:
        _LOGGER.exception("Bank migration / consent check failed — continuing setup")

    # Create the coordinator — single source of truth for all entities.
    # Entities read from coordinator.data instead of calling the API directly.
    from .coordinator import FinanceDashboardCoordinator

    coordinator = FinanceDashboardCoordinator(hass, manager, entry)

    # Initialize demo mode from options; keep the real data for a later switch-off.
    if entry.options.get("demo_mode", False):
        _demo_backup(manager)
        manager.set_demo_mode(True)

    entry.runtime_data = FinanceDashboardData(manager=manager, coordinator=coordinator)
    # The HTTP views still resolve the manager through hass.data.
    hass.data[DOMAIN][entry.entry_id] = manager
    hass.data[DOMAIN][f"{entry.entry_id}_coordinator"] = coordinator
    hass.data[DOMAIN]["entry"] = entry

    # A restart drops the export file's deletion timer: remove what outlived it.
    from .export import async_cleanup_exports

    await async_cleanup_exports(hass)

    # Register frontend: static mount, sidebar panel, auto-loaded cards
    from .panel import async_register_panel

    await async_register_panel(hass)

    # Register HTTP endpoints
    from .api import async_register_api

    await async_register_api(hass)

    # Reconcile the entity registry BEFORE platforms register entities:
    # migrate uid-derived unique_ids to the stable account key and drop
    # balance entities left behind by earlier re-links.  Doing this after
    # forwarding would race the platform into recreating them.
    from .account_identity import async_reconcile_account_entities

    try:
        stats = await async_reconcile_account_entities(hass, entry, DOMAIN)
        if stats["migrated"] or stats["removed"]:
            _LOGGER.info(
                "Account entities reconciled — %d migrated, %d stale removed",
                stats["migrated"],
                stats["removed"],
            )
    except Exception:
        # Never block setup over registry housekeeping.
        _LOGGER.exception("Account entity reconciliation failed — continuing setup")

    # The cached snapshot BEFORE the platforms: an entity added without one is
    # "unavailable", and at boot automations then see unavailable -> value, so a
    # numeric_state trigger fired again on every restart. Cache only, no bank
    # call; a failed load publishes an empty snapshot.
    await coordinator.async_load_cached()

    # Forward platform setup — sensors/numbers/selects will register themselves
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Bank and account devices the layout no longer creates (the virtual
    # legacy bank after migration, an account a re-link dropped) go, with
    # their entities.  After forwarding, so the live devices exist.
    from .entity import async_prune_stale_devices

    try:
        pruned = await async_prune_stale_devices(hass, entry, manager)
        if pruned:
            _LOGGER.info("Removed %d stale bank/account device(s)", pruned)
    except Exception:
        _LOGGER.exception("Stale device cleanup failed — continuing setup")

    # The statistics import waits for the recorder, so it never holds up setup:
    # at boot once Home Assistant has started, on a reload right away.
    # ``@callback`` keeps it in the event loop: a plain function would run in a
    # worker thread, where creating a task trips HA's thread-safety guard.
    @callback
    def _import_statistics(_hass: HomeAssistant) -> None:
        entry.async_create_background_task(
            hass, coordinator.async_import_statistics(), "finance_dashboard_statistics"
        )

    entry.async_on_unload(async_at_started(hass, _import_statistics))

    _register_daily_refresh(hass, entry, manager, coordinator)
    _register_midnight_reread(hass, entry, manager, coordinator)

    entry.async_on_unload(
        entry.add_update_listener(
            _entry_update_listener(_structure_signature(entry), manager, coordinator)
        )
    )

    _LOGGER.info("Finance Dashboard v%s loaded", entry.version)
    return True


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: FinanceDashboardConfigEntry, device_entry
) -> bool:
    """Allow deleting a bank or account device the current layout no longer has.

    The main device and every device a linked bank or account still uses
    stay; anything else would only come back on the next reload anyway.
    Without a loaded entry nothing is known, so nothing is deleted.
    """
    from .entity import async_bank_layout, is_layout_managed, layout_device_identifiers

    identifiers = set(device_entry.identifiers)
    if not is_layout_managed(identifiers):
        return False
    runtime = getattr(entry, "runtime_data", None)
    manager = getattr(runtime, "manager", None)
    if manager is None:
        return False
    wanted = layout_device_identifiers(entry, await async_bank_layout(manager, entry))
    return not (identifiers & wanted)


def _entry_update_listener(signature: tuple, manager, coordinator):
    """Update listener: reload on a structure change, apply demo mode live.

    Banks / accounts added, removed or re-linked, and the total-balance
    option, change which devices and entities exist; other options (selects
    write them) must not reload. Demo mode is applied without a reload; when
    the service or the panel already applied it, ``manager.demo_mode``
    matches the options and nothing happens.
    """

    async def _on_entry_update(hass_: HomeAssistant, updated: ConfigEntry) -> None:
        if _structure_signature(updated) != signature:
            _LOGGER.info("Banks, accounts or entity options changed — reloading Finance Dashboard")
            hass_.config_entries.async_schedule_reload(updated.entry_id)
            return
        wanted = bool(updated.options.get("demo_mode", False))
        if wanted != manager.demo_mode:
            await async_apply_demo_mode(hass_, updated, manager, coordinator, wanted)

    return _on_entry_update


def _register_daily_refresh(
    hass: HomeAssistant,
    entry: FinanceDashboardConfigEntry,
    manager,
    coordinator,
) -> None:
    """Schedule exactly one live refresh per day.

    Enable Banking allows 4 calls per day per ASPSP. One scheduled refresh
    spends a quarter of that budget and leaves three for manual refreshes,
    which keeps the data at most a day old without ever polling. Anything more
    frequent is still forbidden.

    The schedule is skipped entirely in demo mode and while the entry is not
    fully configured, and a failure is logged without disturbing the entry.
    """
    from .home import daily_refresh_schedule

    schedule = daily_refresh_schedule(entry.options)
    if schedule is None:
        _LOGGER.debug("Daily refresh disabled by options")
        return
    hour, minute = schedule

    async def _daily_refresh(now) -> None:
        if manager.demo_mode:
            _LOGGER.debug("Daily refresh skipped — demo mode active")
            return
        # No global rate-limit gate: the budget is per bank, and the
        # scheduled fetch (background, no PSU headers) may use at most one of
        # a bank's four daily slots — a blocked or spent bank is skipped
        # inside the refresh, the others still run.
        try:
            await manager.async_refresh_transactions(scheduled=True)
            if is_shut_down(manager):
                return  # the entry was unloaded meanwhile
            stats = manager.last_refresh_stats
            await coordinator.async_refresh()
            await manager.async_update_consent_issues()
            from .notify import async_after_refresh

            await async_after_refresh(hass, manager)  # exceptions + weekly digest
            _LOGGER.info(
                "Daily refresh done: outcome=%s accounts=%s transactions=%s new=%s",
                stats.get("outcome"),
                stats.get("accounts"),
                stats.get("transactions"),
                stats.get("new"),
            )
        except Exception:
            _LOGGER.exception("Daily refresh failed — cache left untouched")

    entry.async_on_unload(
        async_track_time_change(hass, _daily_refresh, hour=hour, minute=minute, second=0)
    )
    _LOGGER.info("Daily live refresh scheduled for %02d:%02d local time", hour, minute)


def _register_midnight_reread(
    hass: HomeAssistant,
    entry: FinanceDashboardConfigEntry,
    manager,
    coordinator,
) -> None:
    """Re-read the cache once after midnight, when the date changes what it means.

    Consent state, the fetches used today and the current income cycle follow
    the local day, but entities only write state on a coordinator update. Cache
    only: no bank call, so this is not polling. Registered with the daily
    refresh on or off.
    """

    async def _reread(now) -> None:
        if is_shut_down(manager):
            return
        await coordinator.async_refresh()
        try:
            await manager.async_update_consent_issues()
        except Exception:
            _LOGGER.exception("Consent check after midnight failed")

    entry.async_on_unload(async_track_time_change(hass, _reread, hour=0, minute=0, second=30))


async def async_unload_entry(hass: HomeAssistant, entry: FinanceDashboardConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        manager = hass.data[DOMAIN].pop(entry.entry_id, None)
        hass.data[DOMAIN].pop(f"{entry.entry_id}_coordinator", None)
        if manager:
            await manager.async_shutdown()
        # Plain-text CSV exports never outlive the integration.
        from .export import async_cleanup_exports

        await async_cleanup_exports(hass, remove_all=True)
        # Last entry gone -> take the frontend down so a reload re-registers
        # cleanly and a removed integration leaves no dead sidebar item.
        if not any(
            e.entry_id != entry.entry_id and e.state is ConfigEntryState.LOADED
            for e in hass.config_entries.async_entries(DOMAIN)
        ):
            from .panel import async_unregister_panel

            await async_unregister_panel(hass)
        # Clean up entry reference if it matches
        if hass.data.get(DOMAIN, {}).get("entry") is entry:
            hass.data[DOMAIN].pop("entry", None)
    return unload_ok


_DEMO_BACKUP_ATTRS = (
    "_transactions",
    "_tx_by_account",
    "_balances",
    "_last_refresh",
    "_accounts",
    "_recurring_patterns",
    "_last_refresh_stats",
)


def _demo_backup(manager) -> None:
    """Keep the real in-memory data before demo data overwrites it."""
    backup = {}
    for attr in _DEMO_BACKUP_ATTRS:
        if hasattr(manager, attr):
            value = getattr(manager, attr)
            backup[attr] = value.copy() if isinstance(value, (list, dict)) else value
    manager._demo_backup = backup


def _demo_restore(manager) -> None:
    """Put the real data back after demo mode was switched off."""
    backup = getattr(manager, "_demo_backup", None)
    if not backup:
        return
    for attr, value in backup.items():
        setattr(manager, attr, value)
    manager._demo_backup = None


async def _rederive_after_demo(manager) -> None:
    """Rebuild the real view from the ledger after demo mode (cache only)."""
    if getattr(manager, "_ledger", None) is None:
        return
    rederive = getattr(manager, "_after_ledger_edit", None)
    if rederive is None:
        return
    try:
        await rederive()
    except Exception:  # the restored snapshot stays in place
        _LOGGER.exception("Re-derive after demo mode failed - keeping the restored data")


async def async_apply_demo_mode(
    hass: HomeAssistant, entry: ConfigEntry, manager, coordinator, enabled: bool
) -> None:
    """Switch demo mode on or off: the one path for service, panel and options.

    Takes the real-data backup when switching on and restores it when
    switching off (after ``set_demo_mode``, which clears the data), persists
    ``demo_mode`` to the options only when it differs and pushes the result
    to the entities. The update listener compares the options with
    ``manager.demo_mode``, which is already set when it runs, so persisting
    here never toggles twice. No bank call.

    The switch runs under ``_refresh_lock``: it waits for an import or a
    reprocess in flight instead of splitting it (real rows ingested into the
    demo state, demo accounts written to the entry). Switching off re-derives
    from the ledger, so the real view is never older than the stored data.
    """
    async with manager._refresh_lock:
        if enabled != manager.demo_mode:
            if enabled:
                _demo_backup(manager)
                manager.set_demo_mode(True)
            else:
                manager.set_demo_mode(False)
                _demo_restore(manager)
                await _rederive_after_demo(manager)
    if bool(entry.options.get("demo_mode", False)) != enabled:
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, "demo_mode": enabled}
        )
    if coordinator is not None:
        await coordinator.async_refresh()


async def _caller_is_admin(hass: HomeAssistant, call) -> bool:
    """Whether a service call may act as an admin.

    A call without a user (an automation or a script, which only admins can
    write) counts as admin, as in Home Assistant's own admin services.
    """
    user_id = getattr(getattr(call, "context", None), "user_id", None)
    if not user_id:
        return True
    user = await hass.auth.async_get_user(user_id)
    return bool(user and user.is_admin)


async def _require_admin(hass: HomeAssistant, call) -> None:
    """Refuse a service call from a non-admin user with ``Unauthorized``."""
    from homeassistant.exceptions import Unauthorized

    if not await _caller_is_admin(hass, call):
        raise Unauthorized(context=getattr(call, "context", None))


def _balance_response(balances: dict, accounts: list | None = None) -> dict:
    """Service view of the cached balances: never the full IBAN (rule 5).

    The cache is keyed by the account uid, which changes with every re-link;
    the response is keyed by the stable account key. A uid no account names,
    or a key already taken, keeps its uid so no row is lost.
    """
    keys = {
        str(a["id"]): account_key(a) for a in accounts or [] if isinstance(a, dict) and a.get("id")
    }
    out: dict[str, dict] = {}
    for uid, data in (balances or {}).items():
        key = keys.get(str(uid), str(uid))
        if key in out:
            key = str(uid)
        rows = data.get("balances") or []
        chosen = pick_balance(rows)  # the one the balance sensor shows
        out[key] = {
            "account_name": data.get("account_name", ""),
            "iban_masked": data.get("iban_masked", "****"),
            "institution": data.get("institution", ""),
            "balance": amount_of(chosen),
            "currency": ((chosen or {}).get("balanceAmount") or {}).get("currency"),
            "balances": rows,
        }
    return out


def _loaded_entry(hass: HomeAssistant) -> ConfigEntry:
    """The loaded config entry, resolved at call time.

    Raises ``ServiceValidationError`` (``not_loaded``) when the entry is
    unloaded, disabled or not set up yet: a service must never run on a
    shut-down manager.
    """
    from homeassistant.exceptions import ServiceValidationError

    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            return entry
    raise ServiceValidationError(translation_domain=DOMAIN, translation_key="not_loaded")


def _runtime(hass: HomeAssistant) -> FinanceDashboardData:
    return _loaded_entry(hass).runtime_data


async def _async_register_services(hass: HomeAssistant) -> None:
    """Register integration services (once, from ``async_setup``).

    Everything that calls the bank, writes data or files, or changes global
    state is admin-only (as ``POST /refresh`` is): a non-admin must not spend
    the bank's daily budget. Cache reads stay open. Every handler looks up the
    loaded entry when it runs and refuses without one.
    """

    async def handle_refresh_accounts(call) -> dict:
        await _require_admin(hass, call)
        rt = _runtime(hass)
        manager, coordinator = rt.manager, rt.coordinator
        await manager.async_refresh_accounts()
        # Keep entity state in lockstep with the account metadata we
        # just refreshed — otherwise the next dashboard render reads
        # stale account data from the coordinator and the user sees
        # no change despite a successful service call.
        try:
            await coordinator.async_refresh()
        except Exception:
            _LOGGER.exception("Coordinator refresh after refresh_accounts failed")
        return manager.get_refresh_status()

    async def handle_refresh_transactions(call) -> dict:
        """User-triggered refresh — returns stats so automations and
        the frontend can surface "5 Konten, 243 Tx, 2 neu" instead
        of a silent OK.

        The documented ``days`` field is honoured. It used to be advertised in
        services.yaml and then ignored, so a caller asking for a year of history
        silently got the default window.
        """
        await _require_admin(hass, call)
        rt = _runtime(hass)
        manager, coordinator = rt.manager, rt.coordinator
        days = call.data.get("days")
        if days:
            await manager.async_refresh_transactions(days=int(days))
        else:
            await manager.async_refresh_transactions()
        if is_shut_down(manager):  # the entry was unloaded meanwhile
            return manager.get_refresh_status()
        # Push fresh data to all entities via coordinator
        await coordinator.async_refresh()
        from .notify import async_after_refresh

        await async_after_refresh(hass, manager)  # cache only, deduped, never raises
        return manager.get_refresh_status()

    async def handle_get_balance(call) -> dict:
        manager = _runtime(hass).manager
        return _balance_response(
            await manager.async_get_balance(), getattr(manager, "_accounts", None)
        )

    async def handle_get_summary(call) -> dict:
        from .api.data import public_summary

        manager = _runtime(hass).manager
        summary = await manager.async_get_monthly_summary(
            call.data.get("month"),
            call.data.get("year"),
        )
        if await _caller_is_admin(hass, call):
            return summary
        return public_summary(summary)

    async def handle_categorize(call) -> None:
        await _require_admin(hass, call)
        await _runtime(hass).manager.async_categorize_transactions()

    async def handle_set_budget_limit(call) -> None:
        await _require_admin(hass, call)
        manager = _runtime(hass).manager
        await manager.async_set_budget_limit(call.data["category"], float(call.data["limit"]))

    async def handle_export_csv(call) -> dict:
        await _require_admin(hass, call)
        manager = _runtime(hass).manager
        date_from = call.data.get("date_from")
        date_to = call.data.get("date_to")
        path = await manager.async_export_csv(
            date_from=date_from.isoformat() if hasattr(date_from, "isoformat") else date_from,
            date_to=date_to.isoformat() if hasattr(date_to, "isoformat") else date_to,
        )
        return {"path": path}

    async def handle_toggle_demo(call) -> None:
        # R14: admin-only gate — toggling demo mode modifies global state
        # and replaces cached transaction data.
        await _require_admin(hass, call)
        entry = _loaded_entry(hass)
        rt = entry.runtime_data
        await async_apply_demo_mode(
            hass, entry, rt.manager, rt.coordinator, not rt.manager.demo_mode
        )

    async def handle_import_spreadsheet(call) -> dict:
        """Import a household workbook into the budget plan.

        Admin-only: an import replaces the entire plan. The path is validated
        against Home Assistant's allowlist so the service cannot be used to
        read arbitrary files off the host.
        """
        from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

        await _require_admin(hass, call)
        rt = _runtime(hass)
        manager, coordinator = rt.manager, rt.coordinator

        path = str(call.data.get("path") or "").strip()
        if not path:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="path_required")
        if not hass.config.is_allowed_path(path):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="path_not_allowed"
            )

        try:
            report = await manager.async_import_spreadsheet(path)
        except FileNotFoundError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="file_not_found",
                translation_placeholders={"path": path},
            ) from err
        except (ImportError, ValueError) as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="import_failed",
                translation_placeholders={"error": str(err)},
            ) from err

        await coordinator.async_refresh()
        return report

    async def handle_reprocess_data(call) -> dict:
        """Rebuild the ledger from the raw archive (admin-only, no bank call)."""
        await _require_admin(hass, call)
        rt = _runtime(hass)
        manager, coordinator = rt.manager, rt.coordinator

        # The one reprocess path ("Aktualisieren" uses it too): it refuses in
        # demo mode, where the real ledger must not reach the demo view.
        result = await manager.async_reprocess_and_derive()
        await coordinator.async_refresh()
        return result

    async def handle_get_transfer_plan(call) -> dict:
        """Return the monthly transfer choreography (admin-only cache read).

        Mirrors ``GET /transfer_plan``: the per-person amounts come from the
        plan's income split, which a non-admin user must not read.
        """
        await _require_admin(hass, call)
        manager = _runtime(hass).manager
        return manager.get_transfer_plan(
            call.data.get("month"),
            call.data.get("year"),
        )

    handlers = {
        SERVICE_IMPORT_SPREADSHEET: (handle_import_spreadsheet, SupportsResponse.OPTIONAL),
        SERVICE_GET_TRANSFER_PLAN: (handle_get_transfer_plan, SupportsResponse.ONLY),
        SERVICE_REFRESH_ACCOUNTS: (handle_refresh_accounts, SupportsResponse.OPTIONAL),
        SERVICE_REFRESH_TRANSACTIONS: (handle_refresh_transactions, SupportsResponse.OPTIONAL),
        SERVICE_GET_BALANCE: (handle_get_balance, SupportsResponse.OPTIONAL),
        SERVICE_GET_SUMMARY: (handle_get_summary, SupportsResponse.OPTIONAL),
        SERVICE_CATEGORIZE: (handle_categorize, SupportsResponse.NONE),
        SERVICE_SET_BUDGET_LIMIT: (handle_set_budget_limit, SupportsResponse.NONE),
        SERVICE_EXPORT_CSV: (handle_export_csv, SupportsResponse.OPTIONAL),
        SERVICE_TOGGLE_DEMO: (handle_toggle_demo, SupportsResponse.NONE),
        SERVICE_REPROCESS_DATA: (handle_reprocess_data, SupportsResponse.OPTIONAL),
    }
    for name, (handler, response) in handlers.items():
        hass.services.async_register(
            DOMAIN,
            name,
            handler,
            schema=SERVICE_SCHEMAS[name],
            supports_response=response,
        )
