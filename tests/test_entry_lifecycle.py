"""Config entry lifecycle: single entry, no bank after shutdown, views once, daily refresh.

Runs against fakes (no running hass), like the other entity and service tests.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

PKG = Path(__file__).resolve().parent.parent / "custom_components" / "finance_dashboard"


# -- single config entry ------------------------------------------------------------


def test_manifest_allows_a_single_config_entry() -> None:
    manifest = json.loads((PKG / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["single_config_entry"] is True


@pytest.mark.asyncio
async def test_second_user_flow_aborts() -> None:
    from custom_components.finance_dashboard.config_flow import FinanceDashboardConfigFlow

    flow = FinanceDashboardConfigFlow()
    flow._async_current_entries = lambda *a, **kw: [SimpleNamespace(entry_id="first")]
    flow.async_abort = lambda **kw: {"type": "abort", **kw}
    flow.async_show_form = MagicMock()
    with patch(
        "custom_components.finance_dashboard.config_flow._async_validate_credentials"
    ) as validate:
        result = await flow.async_step_user({"application_id": "x", "private_key_pem": "y"})
    assert result == {"type": "abort", "reason": "single_instance_allowed"}
    validate.assert_not_called()  # the first entry's credentials stay untouched
    flow.async_show_form.assert_not_called()


@pytest.mark.asyncio
async def test_first_user_flow_still_shows_the_form() -> None:
    from custom_components.finance_dashboard import config_flow

    flow = config_flow.FinanceDashboardConfigFlow()
    flow.hass = MagicMock()
    flow._async_current_entries = lambda *a, **kw: []
    flow.async_show_form = lambda **kw: {"type": "form", **kw}
    with patch.object(config_flow, "get_redirect_url", return_value=None):
        result = await flow.async_step_user()
    assert result["type"] == "form" and result["step_id"] == "user"


def test_single_instance_abort_is_translated() -> None:
    for rel in ("strings.json", "translations/en.json", "translations/de.json"):
        data = json.loads((PKG / rel).read_text(encoding="utf-8"))
        assert data["config"]["abort"]["single_instance_allowed"], rel


# -- no bank call after shutdown --------------------------------------------------


@pytest.mark.asyncio
async def test_shutdown_blocks_client_rebuild_and_cancels_the_ai_pass() -> None:
    from custom_components.finance_dashboard.manager import FinanceDashboardManager
    from custom_components.finance_dashboard.manager._refresh import RefreshMixin

    ai_task = MagicMock()
    ai_task.done.return_value = False
    creds = MagicMock()
    creds.async_get_api_credentials = AsyncMock(return_value={"application_id": "a"})
    mgr = SimpleNamespace(
        _demo_mode=True,  # skips persistence; nothing else needed
        _balances={"a": 1},
        _banking_client=object(),
        _ai_task=ai_task,
        _credential_manager=creds,
    )
    await FinanceDashboardManager.async_shutdown(mgr)
    assert mgr._shut_down is True
    assert mgr._banking_client is None and mgr._balances == {}
    ai_task.cancel.assert_called_once()

    assert await RefreshMixin._async_get_client(mgr) is None
    creds.async_get_api_credentials.assert_not_awaited()  # no rebuild, no bank


@pytest.mark.asyncio
async def test_a_running_manager_still_returns_its_client() -> None:
    from custom_components.finance_dashboard.manager._refresh import RefreshMixin

    client = object()
    mgr = SimpleNamespace(_shut_down=False, _banking_client=client)
    assert await RefreshMixin._async_get_client(mgr) is client


def test_explicit_fetch_window_is_clamped() -> None:
    """A huge ``days`` must not overflow after a budget slot is already spent."""
    from datetime import UTC, datetime

    from custom_components.finance_dashboard.manager._refresh import RefreshMixin

    now = datetime(2026, 6, 1, tzinfo=UTC)
    mgr = SimpleNamespace(_bank_now=lambda: now)
    assert RefreshMixin._fetch_date_from(mgr, "k", 1_000_000) == "2025-06-01"
    assert RefreshMixin._fetch_date_from(mgr, "k", -5) == "2026-05-31"
    assert RefreshMixin._fetch_date_from(mgr, "k", 30) == "2026-05-02"


# -- HTTP views registered once ------------------------------------------------------


@pytest.mark.asyncio
async def test_api_views_are_registered_once_per_process() -> None:
    from custom_components.finance_dashboard.api import async_register_api

    hass = SimpleNamespace(data={}, http=MagicMock())
    await async_register_api(hass)
    first = hass.http.register_view.call_count
    assert first > 0
    await async_register_api(hass)  # entry reload
    assert hass.http.register_view.call_count == first


# -- scheduled daily refresh (the only background bank call) -------------------------


class _Entry:
    def __init__(self, options=None) -> None:
        self.options = options or {}
        self.unloaders: list = []

    def async_on_unload(self, fn) -> None:
        self.unloaders.append(fn)


def _manager(demo=False):
    manager = MagicMock()
    manager.demo_mode = demo
    manager.async_refresh_transactions = AsyncMock()
    manager.async_update_consent_issues = AsyncMock()
    manager.last_refresh_stats = {"outcome": "ok"}
    return manager


def _schedule(options=None, demo=False):
    """Register the daily refresh; return (callback, kwargs, entry, manager, coordinator, track)."""
    from custom_components import finance_dashboard as integ

    captured: dict = {}
    unsub = MagicMock()

    def _track(hass, callback, **kwargs):
        captured["callback"] = callback
        captured["kwargs"] = kwargs
        return unsub

    entry = _Entry(options)
    manager = _manager(demo)
    coordinator = MagicMock()
    coordinator.async_refresh = AsyncMock()
    with patch.object(integ, "async_track_time_change", side_effect=_track) as track:
        integ._register_daily_refresh(MagicMock(), entry, manager, coordinator)
    return captured, entry, manager, coordinator, track, unsub


def test_daily_refresh_registers_once_at_the_default_slot() -> None:
    captured, entry, _m, _c, track, unsub = _schedule({})
    track.assert_called_once()
    assert captured["kwargs"] == {"hour": 6, "minute": 30, "second": 0}
    assert entry.unloaders == [unsub]


def test_daily_refresh_follows_the_configured_slot() -> None:
    captured, *_rest = _schedule({"daily_refresh_hour": 4, "daily_refresh_minute": 5})
    assert captured["kwargs"] == {"hour": 4, "minute": 5, "second": 0}


@pytest.mark.asyncio
async def test_daily_refresh_is_scheduled_background_without_psu_headers() -> None:
    captured, _entry, manager, coordinator, _track, _unsub = _schedule({})
    with patch(
        "custom_components.finance_dashboard.notify.async_after_refresh", new=AsyncMock()
    ) as after:
        await captured["callback"](None)
    manager.async_refresh_transactions.assert_awaited_once_with(scheduled=True)
    kwargs = manager.async_refresh_transactions.await_args.kwargs
    assert "psu_ip" not in kwargs and "psu_ua" not in kwargs
    coordinator.async_refresh.assert_awaited_once()
    after.assert_awaited_once()


@pytest.mark.asyncio
async def test_daily_refresh_skips_demo_mode() -> None:
    captured, _entry, manager, coordinator, _track, _unsub = _schedule({}, demo=True)
    await captured["callback"](None)
    manager.async_refresh_transactions.assert_not_awaited()
    coordinator.async_refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_daily_refresh_swallows_a_failure() -> None:
    captured, _entry, manager, coordinator, _track, _unsub = _schedule({})
    manager.async_refresh_transactions.side_effect = RuntimeError("bank down")
    await captured["callback"](None)  # must not raise into the scheduler
    coordinator.async_refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_daily_refresh_stops_after_an_unload() -> None:
    captured, _entry, manager, coordinator, _track, _unsub = _schedule({})
    manager._shut_down = True
    with patch(
        "custom_components.finance_dashboard.notify.async_after_refresh", new=AsyncMock()
    ) as after:
        await captured["callback"](None)
    coordinator.async_refresh.assert_not_awaited()
    after.assert_not_awaited()


def test_daily_refresh_disabled_registers_nothing() -> None:
    _captured, entry, _m, _c, track, _unsub = _schedule({"daily_refresh_enabled": False})
    track.assert_not_called()
    assert entry.unloaders == []


# -- midnight re-read (cache only) -----------------------------------------------------


def _midnight(options=None):
    from custom_components import finance_dashboard as integ

    captured: dict = {}
    unsub = MagicMock()

    def _track(hass, callback, **kwargs):
        captured["callback"] = callback
        captured["kwargs"] = kwargs
        return unsub

    entry, manager = _Entry(options), _manager()
    coordinator = MagicMock()
    coordinator.async_refresh = AsyncMock()
    with patch.object(integ, "async_track_time_change", side_effect=_track):
        integ._register_midnight_reread(MagicMock(), entry, manager, coordinator)
    return captured, entry, manager, coordinator, unsub


def test_midnight_reread_is_registered_with_the_daily_refresh_off() -> None:
    captured, entry, _m, _c, unsub = _midnight({"daily_refresh_enabled": False})
    assert captured["kwargs"] == {"hour": 0, "minute": 0, "second": 30}
    assert entry.unloaders == [unsub]


@pytest.mark.asyncio
async def test_midnight_reread_reads_the_cache_and_never_the_bank() -> None:
    captured, _entry, manager, coordinator, _unsub = _midnight()
    with patch(
        "custom_components.finance_dashboard.notify.async_after_refresh", new=AsyncMock()
    ) as after:
        await captured["callback"](None)
    coordinator.async_refresh.assert_awaited_once()
    manager.async_update_consent_issues.assert_awaited_once()
    manager.async_refresh_transactions.assert_not_awaited()
    after.assert_not_awaited()


@pytest.mark.asyncio
async def test_midnight_reread_swallows_a_failed_consent_check() -> None:
    captured, _entry, manager, coordinator, _unsub = _midnight()
    manager.async_update_consent_issues.side_effect = RuntimeError("registry")
    await captured["callback"](None)  # must not raise into the scheduler
    coordinator.async_refresh.assert_awaited_once()


# -- setup: cached snapshot first, statistics later ------------------------------------


class _SetupEntry(_Entry):
    entry_id = "e1"
    version = 1
    data: dict = {}  # noqa: RUF012
    subentries: dict = {}  # noqa: RUF012

    def __init__(self) -> None:
        super().__init__({})
        self.tasks: list = []

    def add_update_listener(self, _fn):
        return lambda: None

    def async_create_background_task(self, _hass, coro, name) -> None:
        self.tasks.append((name, coro))


async def _run_setup(state):
    """``async_setup_entry`` with everything around it faked."""
    from custom_components import finance_dashboard as integ

    pkg = "custom_components.finance_dashboard"
    manager = _manager()
    for name in (
        "async_initialize",
        "async_migrate_legacy_session",
        "async_prune_orphan_sessions",
        "async_refresh_accounts",
    ):
        setattr(manager, name, AsyncMock())
    coordinator = SimpleNamespace(data=None, async_import_statistics=AsyncMock())

    async def _load() -> None:
        coordinator.data = {"summary": {}}

    coordinator.async_load_cached = _load
    seen: dict = {}

    async def _forward(_entry, _platforms) -> None:
        seen["data_at_forward"] = coordinator.data

    entry = _SetupEntry()
    hass = SimpleNamespace(
        data={"finance_dashboard": {}},
        state=state,
        bus=MagicMock(),
        config_entries=SimpleNamespace(async_forward_entry_setups=_forward),
        async_run_hass_job=lambda job, *args: job.target(*args),
    )
    with (
        patch.object(integ, "_async_credentials_problem", AsyncMock(return_value=None)),
        patch.object(integ, "async_track_time_change", MagicMock()),
        patch(f"{pkg}.repairs.clear_credentials_issues"),
        patch(f"{pkg}.taxonomy_migration.async_migrate_taxonomy", AsyncMock()),
        patch(f"{pkg}.manager.FinanceDashboardManager", return_value=manager),
        patch(f"{pkg}.coordinator.FinanceDashboardCoordinator", return_value=coordinator),
        patch(f"{pkg}.export.async_cleanup_exports", AsyncMock()),
        patch(f"{pkg}.panel.async_register_panel", AsyncMock()),
        patch(f"{pkg}.api.async_register_api", AsyncMock()),
        patch(
            f"{pkg}.account_identity.async_reconcile_account_entities",
            AsyncMock(return_value={"migrated": 0, "removed": 0}),
        ),
        patch(f"{pkg}.entity.async_prune_stale_devices", AsyncMock(return_value=0)),
    ):
        assert await integ.async_setup_entry(hass, entry) is True
    return seen, entry, hass, manager, coordinator


@pytest.mark.asyncio
async def test_setup_loads_the_cache_before_the_platforms_at_boot() -> None:
    """A restart must not show automations unavailable -> value."""
    from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
    from homeassistant.core import CoreState

    seen, entry, hass, manager, coordinator = await _run_setup(CoreState.not_running)
    assert seen["data_at_forward"] is not None
    manager.async_refresh_transactions.assert_not_awaited()
    manager.async_refresh_accounts.assert_not_awaited()

    # the statistics wait for STARTED ...
    assert entry.tasks == []
    event, on_started = hass.bus.async_listen_once.call_args.args
    assert event == EVENT_HOMEASSISTANT_STARTED
    on_started(None)
    ((_name, coro),) = entry.tasks
    await coro
    coordinator.async_import_statistics.assert_awaited_once()
    for unload in entry.unloaders:  # ... and an unload afterwards is harmless
        unload()
    hass.bus.async_listen_once.return_value.assert_not_called()


@pytest.mark.asyncio
async def test_setup_on_a_running_system_imports_the_statistics_in_the_background() -> None:
    from homeassistant.core import CoreState

    seen, entry, hass, _m, coordinator = await _run_setup(CoreState.running)
    assert seen["data_at_forward"] is not None
    hass.bus.async_listen_once.assert_not_called()
    coordinator.async_import_statistics.assert_not_awaited()  # setup did not wait for it
    ((_name, coro),) = entry.tasks
    await coro
    coordinator.async_import_statistics.assert_awaited_once()


@pytest.mark.asyncio
async def test_unload_before_started_drops_the_statistics_listener() -> None:
    from homeassistant.core import CoreState

    _seen, entry, hass, *_rest = await _run_setup(CoreState.not_running)
    for unload in entry.unloaders:
        unload()
    hass.bus.async_listen_once.return_value.assert_called_once()


# -- reauth when no application key is stored ----------------------------------------


def _pem() -> str:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    return (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        .decode()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "key"),
    [
        (None, "credentials_missing"),
        ({"application_id": "a", "private_key_pem": "not a key"}, "credentials_invalid_pem"),
    ],
)
async def test_setup_without_a_usable_key_raises_auth_failed(stored, key) -> None:
    """HA starts the reauth flow, old repairs go; the manager is never built."""
    from homeassistant.exceptions import ConfigEntryAuthFailed

    import custom_components.finance_dashboard as integration

    cred = MagicMock()
    cred.async_get_api_credentials = AsyncMock(return_value=stored)
    with patch(
        "custom_components.finance_dashboard.connect.async_credentials",
        AsyncMock(return_value=cred),
    ), patch(
        "custom_components.finance_dashboard.manager.FinanceDashboardManager"
    ) as mgr_cls, patch(
        "homeassistant.helpers.issue_registry.async_delete_issue"
    ) as delete:
        with pytest.raises(ConfigEntryAuthFailed) as err:
            await integration.async_setup_entry(MagicMock(), SimpleNamespace(entry_id="e"))
    assert err.value.translation_key == key
    mgr_cls.assert_not_called()
    assert {c.args[2] for c in delete.call_args_list} == {
        "credentials_missing", "credentials_invalid_pem"
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "raises", "expected"),
    [
        ({"application_id": "a", "private_key_pem": "k"}, None, "invalid_pem"),
        ({"application_id": "a", "private_key_pem": _pem()}, None, None),
        (None, None, "missing"),
        (None, OSError("disk"), None),  # storage trouble is not a rejected key
    ],
)
async def test_credentials_check(stored, raises, expected) -> None:
    import custom_components.finance_dashboard as integration

    cred = MagicMock()
    cred.async_get_api_credentials = AsyncMock(return_value=stored, side_effect=raises)
    with patch(
        "custom_components.finance_dashboard.connect.async_credentials",
        AsyncMock(return_value=cred),
    ):
        assert await integration._async_credentials_problem(MagicMock()) == expected


def test_quality_scale_claims_reauth_and_exception_translations() -> None:
    import yaml

    rules = yaml.safe_load((PKG / "quality_scale.yaml").read_text(encoding="utf-8"))["rules"]
    assert rules["reauthentication-flow"]["status"] == "done"
    assert rules["exception-translations"]["status"] == "done"
    # The diagnostic detail sensors are disabled; the budget numbers must stay on.
    assert rules["entity-disabled-by-default"]["status"] == "done"
    assert "budget_limits" in rules["entity-disabled-by-default"]["comment"]
