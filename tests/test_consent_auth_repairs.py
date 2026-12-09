"""Rejected consents, a wrong clock and unreadable files: the right notice, and it stays right."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from custom_components.finance_dashboard import config_flow
from custom_components.finance_dashboard.connect import map_exception
from custom_components.finance_dashboard.enablebanking_client import (
    ClockSkewError,
    _clock_skew_seconds,
)
from custom_components.finance_dashboard.reprocess import merge_uncovered
from tests.test_bank_fetch_robustness import _Resp, _session_client
from tests.test_data_layer import (
    FakeClient,
    _account,
    _CatalogClient,
    _http,
    _manager,
    _refresh_with_issues,
    _sub,
)
from tests.test_ledger_integrity import _window, booked
from tests.test_lifelong_history import _archive, _client
from tests.test_lifelong_history import _manager as _archive_manager

PKG = Path(config_flow.__file__).parent
LANGUAGES = ("strings.json", "translations/en.json", "translations/de.json")


async def _auth_issues(mgr) -> set[str]:
    """Issues a refresh raises, without those of the stores this test does not fake."""
    return {i for i in await _refresh_with_issues(mgr) if not i.startswith("storage_corrupt_")}


def _date(seconds: int) -> str:
    """A ``Date`` header so far from the local clock."""
    return format_datetime(datetime.now(UTC) + timedelta(seconds=seconds), usegmt=True)


def _skewed(seconds: int = 300, status: int = 401) -> ClockSkewError:
    exc = ClockSkewError(MagicMock(), (), status=status)
    exc.skew_seconds = seconds
    return exc


# ---------------------------------------------------------------------------
# A consent the bank rejected
# ---------------------------------------------------------------------------


def _restarted(mgr, subs, accounts, client):
    """A new manager on the ledger the old one saved."""
    again = _manager(subs, accounts, client)
    again._ledger = mgr._ledger
    again._load_state_from_ledger()
    return again


@pytest.mark.asyncio
async def test_a_rejected_consent_survives_a_restart_and_keeps_its_repair():
    subs, accounts = [_sub("a", ["u1"]), _sub("b", ["u2"])], [
        _account("u1", "DE1"), _account("u2", "DE2")
    ]
    mgr = _manager(subs, accounts, FakeClient({"u1": _http(401)}))
    assert "consent_expired_a" in await _auth_issues(mgr)

    again = _restarted(mgr, subs, accounts, FakeClient())
    with patch("homeassistant.helpers.issue_registry.async_create_issue") as create, patch(
        "homeassistant.helpers.issue_registry.async_delete_issue"
    ) as delete:
        await again.async_update_consent_issues()
    assert {c.args[2] for c in create.call_args_list} == {"consent_expired_a"}
    assert "consent_expired_a" not in {c.args[2] for c in delete.call_args_list}
    states = {s["bank_id"]: s["consent_state"] for s in again.get_bank_status()}
    assert states == {"a": "expired", "b": "ok"}


@pytest.mark.asyncio
async def test_a_rejected_consent_is_forgotten_once_a_fetch_succeeds():
    subs, accounts = [_sub("a", ["u1"])], [_account("u1", "DE1")]
    mgr = _manager(subs, accounts, _CatalogClient({"u1": _http(401)}))
    await _auth_issues(mgr)
    again = _restarted(mgr, subs, accounts, FakeClient())
    assert again._consent_errors == {"a": subs[0].data["valid_until"]}
    # nothing is gated on it: the next fetch asks the bank again
    assert not await _auth_issues(again)
    assert again._consent_errors == {} and again._ledger.meta["consent_errors"] == {}
    assert again.get_bank_status()[0]["consent_state"] == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("rejected", ["u1", "u2"])
@pytest.mark.parametrize("exc", ["plain", "skewed"])
async def test_an_account_that_answered_clears_its_bank(rejected, exc):
    """The bank delivered bookings: a sibling's 403 is not the consent's."""
    subs = [_sub("a", ["u1", "u2"])]
    error = _http(403) if exc == "plain" else _skewed(status=403)
    client = _CatalogClient({rejected: error})
    mgr = _manager(subs, [_account("u1", "DE1"), _account("u2", "DE2")], client)
    mgr._consent_errors = {"a": subs[0].data["valid_until"]}
    assert not await _auth_issues(mgr)
    assert client.catalog_calls == 0
    assert mgr._consent_errors == {}
    status = mgr.get_bank_status()[0]
    assert status["consent_state"] == "ok"
    errors = mgr.last_refresh_stats["errors"]
    assert any(e["code"] == "http" and e["status"] == 403 for e in errors)


@pytest.mark.asyncio
async def test_a_renewed_consent_is_not_rejected():
    mgr = _manager([_sub("a", ["u1"], "2099-12-01T00:00:00+00:00")], [], FakeClient())
    mgr._consent_errors = {"a": "2099-06-01T00:00:00+00:00"}
    assert mgr.get_bank_status()[0]["consent_state"] == "ok"


# ---------------------------------------------------------------------------
# A wrong clock
# ---------------------------------------------------------------------------


def test_clock_skew_needs_a_usable_date_header():
    assert _clock_skew_seconds(None) is None
    assert _clock_skew_seconds("no date") is None
    assert abs(_clock_skew_seconds(_date(-300)) - 300) <= 2  # local clock ahead
    assert abs(_clock_skew_seconds(_date(300)) + 300) <= 2  # local clock behind


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "offset", "skewed"),
    [(401, 300, True), (403, -300, True), (401, 0, False), (401, None, False), (500, 300, False)],
)
async def test_the_client_tells_a_wrong_clock_from_a_rejection(
    monkeypatch, status, offset, skewed
):
    resp = _Resp(status)
    if offset is not None:
        resp.headers = {"Date": _date(offset)}
    client, _calls = _session_client(monkeypatch, resp)
    with pytest.raises(aiohttp.ClientResponseError) as err:
        await client.async_get_balances("uid")
    assert isinstance(err.value, ClockSkewError) is skewed
    assert err.value.status == status
    if skewed:
        assert abs(err.value.skew_seconds + offset) <= 2


@pytest.mark.asyncio
async def test_a_wrong_clock_is_reported_instead_of_a_rejected_key():
    subs = [_sub("a", ["u1"])]
    client = _CatalogClient({"u1": _skewed()}, catalog=_skewed(-300))
    mgr = _manager(subs, [_account("u1", "DE1")], client)
    assert await _auth_issues(mgr) == {"clock_skew"}
    mgr._entry.async_start_reauth.assert_not_called()
    assert mgr._consent_errors == {}
    errors = mgr.last_refresh_stats["errors"]
    assert errors[0] == {"code": "clock_skew", "seconds": 300}
    assert not any(e["code"] == "app_key_rejected" for e in errors)


@pytest.mark.asyncio
async def test_an_accepted_key_means_the_clock_is_not_the_cause():
    subs = [_sub("a", ["u1"])]
    mgr = _manager(subs, [_account("u1", "DE1")], _CatalogClient({"u1": _skewed(45)}))
    assert await _auth_issues(mgr) == {"consent_expired_a"}


@pytest.mark.asyncio
@pytest.mark.parametrize("other", [TimeoutError(), _http(500)])
@pytest.mark.parametrize("catalog", [_skewed(-300), TimeoutError(), _http(503)])
async def test_a_wrong_clock_is_named_although_another_bank_failed_otherwise(other, catalog):
    subs = [_sub("a", ["u1"]), _sub("b", ["u2"])]
    client = _CatalogClient({"u1": _skewed(), "u2": other}, catalog=catalog)
    mgr = _manager(subs, [_account("u1", "DE1"), _account("u2", "DE2")], client)
    assert await _auth_issues(mgr) == {"clock_skew"}
    assert client.catalog_calls == 1
    assert mgr._consent_errors == {}
    mgr._entry.async_start_reauth.assert_not_called()
    assert mgr.last_refresh_stats["errors"][0]["code"] == "clock_skew"


@pytest.mark.asyncio
async def test_a_failed_probe_leaves_the_clock_of_the_bank_in_charge():
    subs = [_sub("a", ["u1"])]
    client = _CatalogClient({"u1": _skewed()}, catalog=TimeoutError())
    mgr = _manager(subs, [_account("u1", "DE1")], client)
    assert await _auth_issues(mgr) == {"clock_skew"}
    assert mgr._consent_errors == {}


@pytest.mark.asyncio
async def test_a_failed_probe_still_blames_a_consent_rejected_on_time():
    subs = [_sub("a", ["u1"])]
    client = _CatalogClient({"u1": _http(401)}, catalog=TimeoutError())
    mgr = _manager(subs, [_account("u1", "DE1")], client)
    assert await _auth_issues(mgr) == {"consent_expired_a"}


@pytest.mark.asyncio
async def test_a_successful_fetch_drops_the_clock_repair():
    mgr = _manager([_sub("a", ["u1"])], [_account("u1", "DE1")], FakeClient())
    with patch("homeassistant.helpers.issue_registry.async_create_issue"), patch(
        "homeassistant.helpers.issue_registry.async_delete_issue"
    ) as delete:
        await mgr.async_refresh_transactions()
    assert "clock_skew" in {c.args[2] for c in delete.call_args_list}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "key"), [(_skewed(), "clock_skew"), (_http(401), "invalid_credentials")]
)
async def test_the_flows_name_the_clock(monkeypatch, exc, key):
    import custom_components.finance_dashboard.enablebanking_client as ebc

    client = MagicMock()
    client.async_get_institutions = AsyncMock(side_effect=exc)
    monkeypatch.setattr(ebc, "EnableBankingClient", lambda *a, **k: client)
    monkeypatch.setattr(config_flow, "async_get_clientsession", lambda hass: None)
    assert await config_flow._async_validate_credentials(MagicMock(), "id", "pem") == key
    assert map_exception(exc).reason == key


# ---------------------------------------------------------------------------
# An unusable stored key
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [None, {"application_id": "a", "private_key_pem": "no key"}])
async def test_a_refresh_without_a_usable_key_starts_the_reauth(stored):
    mgr = _manager([_sub("a", ["u1"])], [_account("u1", "DE1")], None)
    mgr._credential_manager.async_get_api_credentials.return_value = stored
    with patch("homeassistant.helpers.aiohttp_client.async_get_clientsession"):
        assert await _auth_issues(mgr) == set()
    mgr._entry.async_start_reauth.assert_called_once_with(mgr._hass)
    assert mgr.last_refresh_stats["errors"] == [{"code": "no_credentials"}]


# ---------------------------------------------------------------------------
# An unreadable month of the raw archive
# ---------------------------------------------------------------------------


def test_a_lost_month_drops_no_booking_and_keeps_its_balances():
    # "late" is dated inside the March window but was delivered in April,
    # whose snapshots are lost: that window must not prove it gone.
    old = {
        "K": {
            "transactions": [
                booked("late", "2026-03-30"),
                {**booked("p2", "2026-05-02"), "_status": "pending"},
            ],
            "balances": [{"at": "2026-03-31T06:00:02", "type": "CLBD", "amount": "1"},
                         {"at": "2026-04-30T06:00:00", "type": "CLBD", "amount": "2"}],
        }
    }

    def rebuilt():
        return {
            "K": {
                "transactions": [{**booked("p1", "2026-03-31"), "_status": "pending"}],
                "balances": [{"at": "2026-03-31T06:00:01", "type": "CLBD", "amount": "1"},
                             {"at": "2026-05-31T06:00:01", "type": "CLBD", "amount": "3"}],
            }
        }

    coverage = {"K": [{"from": "2026-03-01", "to": "2026-03-31", "truncated": False}]}
    new = rebuilt()
    assert merge_uncovered(old, new, coverage) == 0  # a complete archive does prove it

    new = rebuilt()
    assert merge_uncovered(old, new, coverage, None, {"2026-04"}) == 1
    assert {t["_ledger_id"] for t in new["K"]["transactions"]} == {"id:late", "id:p2"}
    assert [p["at"] for p in new["K"]["balances"]] == [
        "2026-03-31T06:00:01", "2026-04-30T06:00:00", "2026-05-31T06:00:01"
    ]


def test_a_window_fetched_after_the_lost_month_still_drops_a_reversed_booking():
    # a deleted month stays lost for good; later complete windows keep working
    old = {"K": {"transactions": [booked("gone", "2026-06-10")], "balances": []}}
    coverage = {"K": [
        {"from": "2026-06-01", "to": "2026-06-30", "truncated": False},
        {"from": "2026-03-01", "to": "2026-03-31", "truncated": False},
    ]}
    new = {"K": {"transactions": [], "balances": []}}
    assert merge_uncovered(old, new, coverage, None, {"2024-03"}) == 0
    new = {"K": {"transactions": [], "balances": []}}
    old = {"K": {"transactions": [booked("late", "2026-03-30")], "balances": []}}
    assert merge_uncovered(old, new, coverage, None, {"2026-04"}) == 1


async def _damaged_archive():
    raw = _archive()
    for snap in [
        *_window("w1", "2026-03-01", "2026-03-10T06:00:00", [("a", "2026-03-05")]),
        *_window("w2", "2026-04-01", "2026-04-10T06:00:00", [("b", "2026-04-05")]),
    ]:
        snap["meta"]["account_key"] = "iban:DE00"
        raw.record(snap)
    await raw.async_flush()
    raw._month_store("2026_04")._store._data = {"enc": "damaged"}
    return raw


@pytest.mark.asyncio
async def test_a_rebuild_skips_an_unreadable_month_and_names_it():
    raw = await _damaged_archive()
    mgr = _archive_manager(_client([]), raw)
    mgr._ledger.data["accounts"]["iban:DE00"] = {
        "transactions": [booked("a", "2026-03-05"), booked("b", "2026-04-05")], "balances": []
    }
    with patch("homeassistant.helpers.issue_registry.async_create_issue") as create:
        result = await mgr.async_reprocess(force=True)
    assert result["outcome"] == "rebuilt" and result["unreadable_months"] == 1
    assert {t["_ledger_id"] for t in mgr._ledger.transactions("iban:DE00")} == {"id:a", "id:b"}
    (call,) = create.call_args_list
    assert call.args[2] == "storage_corrupt_raw_archive"
    assert call.kwargs["translation_key"] == "raw_archive_unreadable"
    assert call.kwargs["translation_placeholders"] == {"files": "`finance_dashboard_raw_2026_04`"}

    # The damaged file is deleted: the notice goes, the bookings stay.
    raw._month_store("2026_04")._store._data = None
    with patch("homeassistant.helpers.issue_registry.async_create_issue") as create, patch(
        "homeassistant.helpers.issue_registry.async_delete_issue"
    ) as delete:
        result = await mgr.async_reprocess(force=True)
    assert result["outcome"] == "rebuilt" and result["unreadable_months"] == 0
    create.assert_not_called()
    assert "storage_corrupt_raw_archive" in {c.args[2] for c in delete.call_args_list}
    assert {t["_ledger_id"] for t in mgr._ledger.transactions("iban:DE00")} == {"id:a", "id:b"}


@pytest.mark.asyncio
async def test_a_flush_names_the_unreadable_month():
    raw = await _damaged_archive()
    mgr = _archive_manager(_client([]), raw)
    raw.record(_window("w3", "2026-04-11", "2026-04-20T06:00:00", [])[1])
    with patch("homeassistant.helpers.issue_registry.async_create_issue") as create:
        await mgr._async_flush_raw()
    (call,) = create.call_args_list
    assert call.kwargs["translation_key"] == "raw_archive_unreadable"
    assert call.kwargs["translation_placeholders"]["files"].endswith("raw_2026_04`")


# ---------------------------------------------------------------------------
# Texts
# ---------------------------------------------------------------------------


def test_the_repairs_are_worded_in_every_language():
    import re

    expected = {
        "storage_corrupt": {"storage_key", "error_class"},
        "storage_corrupt_unwritable": {"storage_key", "error_class"},
        "storage_read_only": {"storage_key", "error_class"},
        "raw_archive_unreadable": {"files"},
        "clock_skew": {"seconds"},
    }
    for rel in LANGUAGES:
        data = json.loads((PKG / rel).read_text(encoding="utf-8"))
        issues = data["issues"]
        assert set(issues) == {*expected, "consent_expiring", "consent_expired"}, rel
        for key, names in expected.items():
            assert issues[key]["title"], (rel, key)
            assert set(re.findall(r"{(\w+)}", issues[key]["description"])) == names, (rel, key)
        assert data["config"]["error"]["clock_skew"], rel
        assert data["config_subentries"]["bank"]["abort"]["clock_skew"], rel


def test_the_import_button_is_not_called_like_the_reprocess():
    for rel, locale in (("translations/en.json", "en"), ("translations/de.json", "de")):
        name = json.loads((PKG / rel).read_text(encoding="utf-8"))["entity"]["button"]["refresh"]
        panel = json.loads(
            (PKG / "frontend" / "locales" / f"{locale}.json").read_text(encoding="utf-8")
        )
        assert name["name"] == panel["fr.import"] != panel["fr.reprocess"]
