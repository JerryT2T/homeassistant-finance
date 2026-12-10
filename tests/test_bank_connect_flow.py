"""Tests for the bank-connect flow: helpers, subentry flow, main reconfigure, repairs.

The dev environment may run an HA release without config subentries
(< 2025.2).  The flow classes are therefore driven at unit level: HA's
``FlowHandler`` result builders are replaced by tiny recorders, so these tests
pin OUR logic (step order, data shape, secrets handling), not HA internals.
End-to-end behaviour needs a real HA >= 2025.2 and a bank (see the PR notes).
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import jwt
import pytest

from custom_components.finance_dashboard import config_flow, connect, repairs
from custom_components.finance_dashboard.account_identity import identity_key
from custom_components.finance_dashboard.enablebanking_client import RateLimitExceeded
from custom_components.finance_dashboard.fetch_budget import FetchBudget

IBAN = "DE89370400440532013000"


def _hass(components=()):
    hass = MagicMock()
    hass.config.components = set(components)
    hass.data = {}
    return hass


def _client():
    c = MagicMock()
    c.async_get_institutions = AsyncMock(return_value=[{"name": "Sparkasse"}, {"name": "ING"}])
    c.async_create_auth = AsyncMock(
        return_value={"url": "https://bank.example/auth", "auth_id": "a"}
    )
    c.async_create_session = AsyncMock(
        return_value={
            "session_id": "SESSION-SECRET",
            "accounts": [{"id": "uid-1", "iban": IBAN, "name": "Giro", "currency": "EUR"}],
        }
    )
    c.async_get_account_details = AsyncMock(return_value={"account": {"iban": IBAN}})
    c.async_close = AsyncMock()
    return c


# --------------------------------------------------------------------------
# connect helpers
# --------------------------------------------------------------------------


def test_redirect_url_prefers_my():
    assert connect.get_redirect_url(_hass({"my"})) == "https://my.home-assistant.io/redirect/oauth"


def test_redirect_url_fallback_uses_configured_url(monkeypatch):
    monkeypatch.setattr(connect, "get_url", lambda hass, prefer_external=True: "https://ha.example")
    assert connect.get_redirect_url(_hass()) == "https://ha.example/auth/external/callback"


def test_redirect_url_empty_without_any_url(monkeypatch):
    def boom(hass, prefer_external=True):
        raise connect.NoURLAvailableError

    monkeypatch.setattr(connect, "get_url", boom)
    assert connect.get_redirect_url(_hass()) == ""


def test_state_is_core_compatible_jwt():
    hass = _hass()
    token = connect.encode_state(hass, "flow-1", "https://r")
    decoded = jwt.decode(token, hass.data["oauth2_jwt_secret"], algorithms=["HS256"])
    assert decoded == {"flow_id": "flow-1", "redirect_uri": "https://r"}


async def test_start_authorization_sends_my_redirect_and_state():
    hass, client = _hass({"my"}), _client()
    url, valid_until = await connect.async_start_authorization(hass, client, "f1", "ING", "DE")
    assert url == "https://bank.example/auth"
    kwargs = client.async_create_auth.call_args.kwargs
    assert kwargs["redirect_url"] == connect.MY_REDIRECT_URL
    assert kwargs["aspsp_name"] == "ING" and kwargs["valid_until"] == valid_until
    secret = hass.data["oauth2_jwt_secret"]
    assert jwt.decode(kwargs["state"], secret, algorithms=["HS256"])["flow_id"] == "f1"


async def test_start_authorization_without_url_fails_cleanly(monkeypatch):
    monkeypatch.setattr(connect, "get_redirect_url", lambda hass: "")
    with pytest.raises(connect.ConnectError) as err:
        await connect.async_start_authorization(_hass(), _client(), "f", "ING", "DE")
    assert err.value.reason == "no_url_available"


async def test_probe_accounts_returns_identity_not_iban():
    out = await connect.async_probe_accounts(
        _client(), "Sparkasse", [{"id": "uid-1", "iban": "", "name": "x"}]
    )
    expected = identity_key({"institution_id": "Sparkasse", "iban": IBAN, "id": "uid-1"})
    assert out == [{"uid": "uid-1", "identity_key": expected}]
    assert IBAN not in repr(out)


async def test_probe_accounts_rate_limit_does_not_block_linking():
    client = _client()
    client.async_get_account_details = AsyncMock(side_effect=RateLimitExceeded("limit"))
    out = await connect.async_probe_accounts(client, "Sparkasse", [{"id": "uid-1", "iban": IBAN}])
    assert out[0]["identity_key"] == identity_key(
        {"institution_id": "Sparkasse", "iban": IBAN, "id": "uid-1"}
    )


async def test_probe_passes_the_users_request_on():
    client = _client()
    accounts = [{"id": "uid-1", "iban": IBAN}]
    await connect.async_probe_accounts(
        client, "Sparkasse", accounts, psu_ip="192.0.2.10", psu_ua="Mozilla/5.0 (Test)"
    )
    client.async_get_account_details.assert_awaited_once_with(
        "uid-1", psu_ip="192.0.2.10", psu_ua="Mozilla/5.0 (Test)"
    )


async def test_probe_without_a_request_is_background_and_booked():
    budget = FetchBudget()
    client = _client()
    accounts = [{"id": "uid-1", "iban": IBAN}]
    await connect.async_probe_account_records(
        client, "Sparkasse", accounts, budget=budget, bank_id="SUB1"
    )
    client.async_get_account_details.assert_awaited_once_with("uid-1", psu_ip=None, psu_ua=None)
    assert budget.used_today("SUB1") == 1 and budget.blocked_until("SUB1") is None

    client.async_get_account_details = AsyncMock(side_effect=RateLimitExceeded("limit"))
    await connect.async_probe_account_records(
        client, "Sparkasse", accounts, budget=budget, bank_id="SUB1"
    )
    assert budget.used_today("SUB1") == 2 and budget.blocked_until("SUB1") is not None


async def test_attended_probe_spends_and_debounces_nothing():
    budget = FetchBudget()
    await connect.async_probe_account_records(
        _client(), "Sparkasse", [{"id": "uid-1", "iban": IBAN}],
        psu_ip="192.0.2.10", budget=budget, bank_id="SUB1",
    )
    assert budget.used_today("SUB1") == 0
    assert budget.decide("SUB1", attended=True).allowed  # the first import is not swallowed


async def test_probe_accounts_failure_aborts():
    client = _client()
    client.async_get_account_details = AsyncMock(side_effect=RuntimeError("boom"))
    with pytest.raises(connect.ConnectError) as err:
        await connect.async_probe_accounts(client, "ING", [{"id": "u", "iban": IBAN}])
    assert err.value.reason == "unknown"


async def test_complete_session_requires_accounts():
    client = _client()
    client.async_create_session = AsyncMock(return_value={"session_id": "s", "accounts": []})
    with pytest.raises(connect.ConnectError) as err:
        await connect.async_complete_session(client, "code")
    assert err.value.reason == "no_accounts"


async def test_bridge_delegates_unknown_flow_to_subentries():
    from homeassistant.data_entry_flow import UnknownFlow

    hass = _hass()
    original = AsyncMock(side_effect=UnknownFlow)
    hass.config_entries.flow.async_configure = original
    hass.config_entries.flow._finance_callback_bridge = False
    sub = MagicMock()
    sub.async_get = MagicMock()
    sub.async_configure = AsyncMock(return_value="resumed")
    hass.config_entries.subentries = sub
    connect.install_callback_bridge(hass)
    connect.install_callback_bridge(hass)  # idempotent
    assert await hass.config_entries.flow.async_configure("fid", {"code": "c"}) == "resumed"
    sub.async_configure.assert_awaited_once_with("fid", {"code": "c"})
    sub.async_get.side_effect = UnknownFlow
    with pytest.raises(UnknownFlow):
        await hass.config_entries.flow.async_configure("other", {})


# --------------------------------------------------------------------------
# Subentry flow (unit level)
# --------------------------------------------------------------------------


@pytest.fixture
def flow_cls(monkeypatch):
    cls = config_flow.BankSubentryFlow
    rec = lambda kind: lambda self, **kw: {"type": kind, **kw}  # noqa: E731
    monkeypatch.setattr(cls, "async_show_form", rec("form"), raising=False)
    monkeypatch.setattr(cls, "async_abort", rec("abort"), raising=False)
    monkeypatch.setattr(cls, "async_external_step", rec("external"), raising=False)
    monkeypatch.setattr(cls, "async_external_step_done", rec("external_done"), raising=False)
    monkeypatch.setattr(
        cls,
        "async_update_and_abort",
        lambda self, e, s, **kw: {"type": "update", **kw},
        raising=False,
    )
    monkeypatch.setattr(config_flow, "install_callback_bridge", lambda hass: None)
    if config_flow.ConfigSubentry is Any:  # HA without subentries: minimal stand-in

        def fake_subentry(**kw):
            return SimpleNamespace(subentry_id=uuid.uuid4().hex, **kw)

        monkeypatch.setattr(config_flow, "ConfigSubentry", fake_subentry)
    return cls


def _flow(flow_cls, client, entry=None, cred=None, reconf=None):
    f = flow_cls()
    f.hass = _hass({"my"})
    f.flow_id = "flow-1"
    f._client = client
    f._get_entry = lambda: entry or SimpleNamespace(subentries={})
    f._get_reconfigure_subentry = lambda: reconf
    return f


@pytest.fixture
def cred(monkeypatch):
    c = MagicMock()
    c.async_store_bank_session = AsyncMock()
    c.async_remove_bank_session = AsyncMock()
    monkeypatch.setattr(config_flow, "async_credentials", AsyncMock(return_value=c))
    return c


async def test_new_bank_full_flow(flow_cls, cred):
    client = _client()
    f = _flow(flow_cls, client)

    r = await f.async_step_user()
    assert r["step_id"] == "user" and "redirect_url" in r["description_placeholders"]
    assert r["description_placeholders"]["redirect_url"] == connect.MY_REDIRECT_URL

    r = await f.async_step_user({"aspsp_country": "de"})
    assert r["step_id"] == "bank"
    client.async_get_institutions.assert_awaited_once_with("DE")

    r = await f.async_step_bank({"aspsp_name": "Sparkasse"})
    assert r["type"] == "external" and r["url"] == "https://bank.example/auth"

    r = await f.async_step_authorize({"state": {}, "code": "CODE"})
    assert r["type"] == "external_done" and r["next_step_id"] == "finish"

    r = await f.async_step_finish()
    assert r == {"type": "abort", "reason": "bank_connected"}

    entry_added = f.hass.config_entries.async_add_subentry.call_args.args[1]
    data = dict(entry_added.data)
    assert set(data) == {"aspsp_name", "aspsp_country", "valid_until", "accounts"}
    assert data["accounts"][0]["uid"] == "uid-1"
    assert IBAN not in repr(data) and "SESSION-SECRET" not in repr(data)
    cred.async_store_bank_session.assert_awaited_once_with(
        entry_added.subentry_id, "SESSION-SECRET", data["valid_until"]
    )
    # session stored BEFORE the subentry (and its reload listeners) exist
    assert entry_added.unique_id == "DE:Sparkasse"
    # the full account records land in the entry, which the manager fetches from
    stored = f.hass.config_entries.async_update_entry.call_args.kwargs["data"]["accounts"]
    assert stored[0]["id"] == "uid-1" and stored[0]["iban"] == IBAN
    assert stored[0]["key"] == data["accounts"][0]["identity_key"]


@pytest.mark.parametrize(
    ("request_", "expected"),
    [
        (
            SimpleNamespace(remote="192.0.2.10", headers={"User-Agent": "Mozilla/5.0 (Test)"}),
            {"psu_ip": "192.0.2.10", "psu_ua": "Mozilla/5.0 (Test)"},
        ),
        (
            SimpleNamespace(remote="192.0.2.10", headers={}),
            {"psu_ip": "192.0.2.10", "psu_ua": None},
        ),
        (
            SimpleNamespace(remote=None, headers={"User-Agent": "x"}),
            {"psu_ip": None, "psu_ua": None},
        ),
        (None, {"psu_ip": None, "psu_ua": None}),  # nothing is invented
    ],
)
async def test_link_test_call_carries_the_resuming_request(flow_cls, cred, request_, expected):
    from homeassistant.helpers.http import current_request

    client = _client()
    f = _flow(flow_cls, client)
    f._code, f._aspsp_name = "CODE", "ING"
    token = current_request.set(request_)
    try:
        await f.async_step_finish()
    finally:
        current_request.reset(token)
    client.async_get_account_details.assert_awaited_once_with("uid-1", **expected)


async def test_relink_without_a_request_is_booked_and_kept(flow_cls, cred):
    """The re-link reloads the entry, so the spent call must reach the store first."""
    manager = SimpleNamespace(
        _budget=FetchBudget(), _persist_transactions=AsyncMock(), get_bank_status=list
    )
    sub = SimpleNamespace(
        subentry_id="SUB1", title="ING", data={"aspsp_name": "ING", "aspsp_country": "DE"}
    )
    f = _flow(flow_cls, _client(), reconf=sub)
    f.hass.data["finance_dashboard"] = {"entry-1": manager}
    await f.async_step_reconfigure()
    await f.async_step_authorize({"state": {}, "code": "C"})
    assert (await f.async_step_finish())["type"] == "update"
    assert manager._budget.used_today("SUB1") == 1
    manager._persist_transactions.assert_awaited_once()


async def test_duplicate_bank_is_rejected(flow_cls):
    entry = SimpleNamespace(subentries={"x": SimpleNamespace(unique_id="DE:ING")})
    f = _flow(flow_cls, _client(), entry=entry)
    f._country = "DE"
    r = await f.async_step_bank({"aspsp_name": "ING"})
    assert r == {"type": "abort", "reason": "already_configured"}


async def test_rejected_authorization_aborts(flow_cls):
    f = _flow(flow_cls, _client())
    await f.async_step_authorize({"state": {}, "error": "access_denied"})
    r = await f.async_step_finish()
    assert r == {"type": "abort", "reason": "authorization_rejected"}


async def test_failed_test_call_creates_nothing(flow_cls, cred):
    client = _client()
    client.async_get_account_details = AsyncMock(side_effect=RuntimeError("x"))
    f = _flow(flow_cls, client)
    f._code, f._aspsp_name = "CODE", "ING"
    r = await f.async_step_finish()
    assert r == {"type": "abort", "reason": "unknown"}
    cred.async_store_bank_session.assert_not_awaited()
    f.hass.config_entries.async_add_subentry.assert_not_called()


async def test_reconfigure_updates_existing_subentry(flow_cls, cred):
    sub = SimpleNamespace(
        subentry_id="SUB1", title="ING", data={"aspsp_name": "ING", "aspsp_country": "DE"}
    )
    f = _flow(flow_cls, _client(), reconf=sub)
    r = await f.async_step_reconfigure()
    assert r["step_id"] == "reconfigure" and r["description_placeholders"]["bank"] == "ING"
    r = await f.async_step_reconfigure({})
    assert r["type"] == "external"
    await f.async_step_authorize({"state": {}, "code": "C"})
    r = await f.async_step_finish()
    assert r["type"] == "update" and r["data"]["accounts"][0]["uid"] == "uid-1"
    cred.async_store_bank_session.assert_awaited_once()
    assert cred.async_store_bank_session.call_args.args[0] == "SUB1"
    f.hass.config_entries.async_add_subentry.assert_not_called()


# --------------------------------------------------------------------------
# Main entry credentials
# --------------------------------------------------------------------------


async def test_validate_credentials_paths(monkeypatch):
    assert await config_flow._async_validate_credentials(_hass(), "", "") == "missing_credentials"

    shared = object()
    monkeypatch.setattr(config_flow, "async_get_clientsession", lambda hass: shared)

    import custom_components.finance_dashboard.enablebanking_client as ebc

    def bad_key(*a, **k):
        raise ValueError("bad pem")

    monkeypatch.setattr(ebc, "EnableBankingClient", bad_key)
    assert (
        await config_flow._async_validate_credentials(_hass(), "id", "pem") == "invalid_key_format"
    )

    client = _client()
    built: list[dict] = []

    def build(*a, **k):
        built.append(k)
        return client

    monkeypatch.setattr(ebc, "EnableBankingClient", build)
    assert await config_flow._async_validate_credentials(_hass(), "id", "pem") is None
    # inject-websession: HA's shared session, never closed by the check
    assert built[-1]["session"] is shared
    client.async_close.assert_not_awaited()
    client.async_get_institutions = AsyncMock(return_value=[])
    assert await config_flow._async_validate_credentials(_hass(), "id", "pem") == "no_institutions"


def test_main_flow_exposes_bank_subentry_and_reconfigure():
    flow_cls = config_flow.FinanceDashboardConfigFlow
    types = flow_cls.async_get_supported_subentry_types(MagicMock())
    assert types == {"bank": config_flow.BankSubentryFlow}
    assert hasattr(flow_cls, "async_step_reconfigure")


def _reauth_flow(monkeypatch, validate_result):
    flow = config_flow.FinanceDashboardConfigFlow()
    flow.hass = _hass()
    entry = SimpleNamespace(entry_id="E1")
    flow._get_reauth_entry = lambda: entry
    flow.async_show_form = lambda **kw: {"type": "form", **kw}
    flow.async_update_reload_and_abort = lambda e, **kw: {"type": "abort", "entry": e, **kw}
    seen: dict[str, Any] = {}

    async def validate(hass, application_id, pem):
        seen["validated"] = (application_id, pem)
        return validate_result

    async def store(application_id, pem):
        seen["stored"] = (application_id, pem)

    monkeypatch.setattr(config_flow, "_async_validate_credentials", validate)
    monkeypatch.setattr(config_flow, "get_redirect_url", lambda hass: "https://r")
    flow._async_store_credentials = store
    return flow, entry, seen


async def test_reauth_asks_for_the_key_then_stores_and_reloads(monkeypatch):
    flow, entry, seen = _reauth_flow(monkeypatch, None)
    r = await flow.async_step_reauth({"configured": True})
    assert (r["type"], r["step_id"]) == ("form", "reauth_confirm")
    assert r["description_placeholders"]["redirect_url"] == "https://r"
    pem = "-----BEGIN PRIVATE KEY-----\nAA\n-----END PRIVATE KEY-----"
    r = await flow.async_step_reauth_confirm({"application_id": " app ", "private_key_pem": pem})
    assert r == {"type": "abort", "entry": entry, "reason": "reauth_successful"}
    assert seen["stored"][0] == "app"


async def test_reauth_keeps_the_old_key_when_the_new_one_is_rejected(monkeypatch):
    flow, _entry, seen = _reauth_flow(monkeypatch, "invalid_credentials")
    r = await flow.async_step_reauth_confirm({"application_id": "app", "private_key_pem": "x"})
    assert r["step_id"] == "reauth_confirm" and r["errors"] == {"base": "invalid_credentials"}
    assert "stored" not in seen


def test_reauth_texts_exist_in_every_language():
    import json
    from pathlib import Path

    pkg = Path(config_flow.__file__).parent
    for rel in ("strings.json", "translations/en.json", "translations/de.json"):
        cfg = json.loads((pkg / rel).read_text(encoding="utf-8"))["config"]
        step = cfg["step"]["reauth_confirm"]
        assert step["title"] and "{redirect_url}" in step["description"], rel
        assert set(step["data"]) == {"application_id", "private_key_pem"}, rel
        assert cfg["abort"]["reauth_successful"], rel


# --------------------------------------------------------------------------
# Repairs
# --------------------------------------------------------------------------


def test_subentry_id_from_issue():
    assert repairs.subentry_id_from_issue("consent_expiring_ABC") == "ABC"
    assert repairs.subentry_id_from_issue("consent_expired_ABC") == "ABC"
    assert repairs.subentry_id_from_issue("credentials_missing") is None


async def test_fix_flow_guides_to_integration_page():
    hass = _hass()
    entry = SimpleNamespace(
        entry_id="E1",
        subentries={"ABC": SimpleNamespace(title="ING", data={"aspsp_name": "ING"})},
    )
    hass.config_entries.async_entries = MagicMock(return_value=[entry])
    flow = await repairs.async_create_fix_flow(hass, "consent_expired_ABC", None)
    flow.hass = hass
    flow.async_show_form = lambda **kw: {"type": "form", **kw}
    flow.async_abort = lambda **kw: {"type": "abort", **kw}
    r = await flow.async_step_init()
    assert r["description_placeholders"]["bank"] == "ING"
    assert "E1" in r["description_placeholders"]["link"]
    assert (await flow.async_step_init({}))["reason"] == "continue_in_integrations"

    hass.config_entries.async_entries = MagicMock(return_value=[])
    assert (await flow.async_step_init())["reason"] == "bank_not_found"


async def test_fix_flow_rejects_unknown_issue():
    with pytest.raises(ValueError):
        await repairs.async_create_fix_flow(_hass(), "something_else", None)


# --------------------------------------------------------------------------
# Old linking views are gone, startup registration still fine
# --------------------------------------------------------------------------


async def test_link_views_removed_and_registration_works():
    from custom_components.finance_dashboard import api
    from custom_components.finance_dashboard.api import _helpers

    assert not hasattr(_helpers, "_validate_oauth_state")
    hass = MagicMock()
    await api.async_register_api(hass)
    urls = {c.args[0].url for c in hass.http.register_view.call_args_list}
    # The wizard-state endpoints (/setup, /setup/payday_suggestions, ...) are
    # config reads, not the removed bank-link views.
    assert not any("oauth/callback" in u or "/setup/bank" in u or "/setup/link" in u for u in urls)
    assert "/api/finance_dashboard/bank_status" in urls
