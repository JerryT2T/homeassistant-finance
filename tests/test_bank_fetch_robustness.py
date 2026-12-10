"""Enable Banking fetch robustness: ladder, retry, partial pages, honest outcomes.

All figures are invented.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from custom_components.finance_dashboard.account_identity import account_key
from custom_components.finance_dashboard.const import (
    BACKFILL_RETRY_DAYS,
    DEFAULT_FETCH_DAYS,
    HISTORY_BACKFILL_DAYS,
)
from custom_components.finance_dashboard.enablebanking_client import (
    EnableBankingClient,
    MalformedResponse,
    RateLimitExceeded,
)
from custom_components.finance_dashboard.fetch_budget import FetchBudget
from custom_components.finance_dashboard.freshness import IMPORT_KINDS, last_of
from tests.test_data_layer import FakeClient, _account, _manager, _sub, tx

CLIENT = "custom_components.finance_dashboard.enablebanking_client"
REFRESH = "custom_components.finance_dashboard.api.refresh"
FRONTEND = (
    Path(__file__).resolve().parent.parent / "custom_components" / "finance_dashboard" / "frontend"
)
SESSION = "2099-12-01T00:00:00+00:00"
KEY = account_key(_account("u1", "DE111"))


def _http(status):
    return aiohttp.ClientResponseError(MagicMock(), (), status=status)


def _day(days_ago):
    return (datetime.now(UTC) - timedelta(days=days_ago)).strftime("%Y-%m-%d")


class WindowClient(FakeClient):
    """Fails a window by its length in days."""

    def __init__(self, fail):
        super().__init__()
        self.fail = fail
        self.spans = []

    async def async_get_transactions(
        self, uid, date_from, date_to, psu_ip=None, on_response=None, *, psu_ua=None
    ):
        span = (date.fromisoformat(date_to) - date.fromisoformat(date_from)).days
        self.spans.append(span)
        exc = self.fail(span)
        if exc:
            raise exc
        return await super().async_get_transactions(
            uid, date_from, date_to, psu_ip, on_response, psu_ua=psu_ua
        )


class PageClient(FakeClient):
    """Returns ``extra`` fields with the first answer, a clean one afterwards."""

    def __init__(self, **extra):
        super().__init__()
        self.extra = extra

    async def async_get_transactions(self, uid, *args, **kwargs):
        out = await super().async_get_transactions(uid, *args, **kwargs)
        extra, self.extra = self.extra, {}
        return {**out, **extra}


def _one_bank(client):
    return _manager([_sub("b1", ["u1"])], [_account("u1", "DE111")], client)


def _error(mgr, bank_id="b1"):
    return {s["bank_id"]: s for s in mgr.get_bank_status()}[bank_id]["last_error"]


# ---------------------------------------------------------------------------
# Backfill ladder
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [TimeoutError(), _http(500), _http(504)])
async def test_a_slow_bank_steps_the_history_window_down(exc):
    client = WindowClient(lambda span: exc if span > 730 else None)
    mgr = _one_bank(client)
    await mgr.async_refresh_transactions(psu_ip="10.0.0.9")
    assert client.spans == [3650, 730]
    assert mgr.last_refresh_stats["outcome"] == "ok"
    # Not the whole history, and not the bank's word that there is no more:
    # asked for again later, but not on every click.
    hist = mgr._ledger.meta["history"][KEY]
    assert not hist.get("backfilled")
    assert not mgr._needs_backfill(KEY, SESSION)
    late = datetime.now(UTC) - timedelta(days=BACKFILL_RETRY_DAYS, hours=1)
    hist["backfill_failed_at"] = late.isoformat()
    assert mgr._needs_backfill(KEY, SESSION)


@pytest.mark.asyncio
async def test_a_bank_that_cannot_backfill_still_brings_current_bookings():
    client = WindowClient(lambda span: TimeoutError() if span >= DEFAULT_FETCH_DAYS else None)
    mgr = _one_bank(client)
    mgr._ledger.ingest(KEY, [tx("old", date=_day(5))], [], date_from=_day(9))
    await mgr.async_refresh_transactions(psu_ip="10.0.0.9")
    assert client.spans[:-1] == list(HISTORY_BACKFILL_DAYS)
    assert client.spans[-1] < DEFAULT_FETCH_DAYS
    assert mgr.last_refresh_stats["outcome"] == "ok" and mgr.last_refresh_stats["new"] == 1
    assert not mgr._needs_backfill(KEY, SESSION)
    assert mgr._needs_backfill(KEY, "2100-06-01T00:00:00+00:00")  # a re-link


@pytest.mark.asyncio
async def test_a_failed_first_backfill_does_not_repeat_its_last_step():
    client = WindowClient(lambda span: TimeoutError())
    mgr = _one_bank(client)
    await mgr.async_refresh_transactions(psu_ip="10.0.0.9")
    assert client.spans == list(HISTORY_BACKFILL_DAYS)  # an empty ledger asks for 90 days too
    assert mgr.last_refresh_stats["errors"] == [{"code": "timeout", "account": "acc-u1"}]
    assert not mgr._needs_backfill(KEY, SESSION)


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [RateLimitExceeded("429"), _http(403), _http(401)])
async def test_the_ladder_never_hides_a_rate_limit_or_an_auth_error(exc):
    client = WindowClient(lambda span: exc)
    mgr = _one_bank(client)
    with (
        patch("homeassistant.helpers.issue_registry.async_create_issue"),
        patch("homeassistant.helpers.issue_registry.async_delete_issue"),
    ):
        await mgr.async_refresh_transactions(psu_ip="10.0.0.9")
    assert len(client.spans) == 1


# ---------------------------------------------------------------------------
# User-facing reason
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "error", "code"),
    [
        (TimeoutError(), {"code": "timeout"}, "timeout"),
        (
            aiohttp.ClientConnectionError("Cannot connect to host api.example:443"),
            {"code": "network"},
            "network",
        ),
        (MalformedResponse("no JSON"), {"code": "malformed_response"}, "malformed_response"),
        (KeyError("secret detail"), {"code": "unexpected", "error": "KeyError"}, "KeyError"),
    ],
)
async def test_a_failure_reads_as_a_reason(exc, error, code):
    client = WindowClient(lambda span: exc)
    mgr = _one_bank(client)
    await mgr.async_refresh_transactions()  # background: one window, no ladder
    assert len(client.spans) == 1
    assert mgr.last_refresh_stats["outcome"] == "error"
    assert mgr.last_refresh_stats["errors"] == [{**error, "account": "acc-u1"}]
    assert _error(mgr) == code


@pytest.mark.asyncio
async def test_a_429_is_a_rate_limit_not_a_spent_daily_budget():
    mgr = _one_bank(WindowClient(lambda span: RateLimitExceeded("429")))
    await mgr.async_refresh_transactions()
    assert mgr.last_refresh_stats["errors"] == [{"code": "rate_limited", "bank": "Bank"}]
    # blocked for six hours, not for the day
    await mgr.async_refresh_transactions()
    assert mgr.last_refresh_stats["errors"] == [{"code": "rate_limited", "bank": "Bank"}]
    # only the bank's own daily cap is the daily cap
    mgr = _one_bank(FakeClient())
    for _ in range(mgr._budget.limit):
        mgr._budget.record_attempt("b1", KEY, attended=False)
    await mgr.async_refresh_transactions()
    assert mgr.last_refresh_stats["errors"] == [
        {"code": "budget_exhausted", "bank": "Bank", "limit": mgr._budget.limit}
    ]


@pytest.mark.asyncio
async def test_an_expired_consent_names_its_bank():
    sub = _sub("b1", ["u1"], "2020-01-01T00:00:00+00:00", name="Testbank")
    mgr = _manager([sub], [_account("u1", "DE111")], FakeClient())
    with (
        patch("homeassistant.helpers.issue_registry.async_create_issue"),
        patch("homeassistant.helpers.issue_registry.async_delete_issue"),
    ):
        await mgr.async_refresh_transactions(psu_ip="10.0.0.9")
    assert mgr.last_refresh_stats["errors"] == [{"code": "consent_expired", "bank": "Testbank"}]


@pytest.mark.asyncio
async def test_no_connection_is_tried_once_and_logged_without_a_traceback(caplog):
    client = WindowClient(lambda span: aiohttp.ClientConnectionError("down"))
    mgr = _one_bank(client)
    await mgr.async_refresh_transactions(psu_ip="10.0.0.9")
    assert len(client.spans) == 1  # no shorter window helps against no network
    records = [r for r in caplog.records if "Fetch failed for account" in r.getMessage()]
    assert len(records) == 1
    assert records[0].levelname == "WARNING" and not records[0].exc_info


# ---------------------------------------------------------------------------
# Errors per account
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_siblings_success_does_not_clear_an_accounts_error():
    accounts = [_account("u1", "DE111"), _account("u2", "DE222")]
    client = FakeClient({"u1": _http(500)})
    mgr = _manager([_sub("b1", ["u1", "u2"])], accounts, client)
    await mgr.async_refresh_transactions()
    assert mgr.last_refresh_stats["outcome"] == "partial"
    assert _error(mgr) == "http_500"
    client.behaviour.clear()
    await mgr.async_refresh_transactions()
    assert _error(mgr) is None


def test_budget_keeps_errors_per_account():
    b = FetchBudget()
    b.record_error("bank", "http_500", "a")
    b.record_error("bank", "rate_limited")
    assert b.status("bank")["last_error"] == "rate_limited"  # the whole bank first
    b.record_success("bank", account_key="b")
    assert b.status("bank")["last_error"] == "http_500"
    restored = FetchBudget()
    restored.load(b.to_dict())
    assert restored.status("bank")["last_error"] == "http_500"
    restored.prune_errors("bank", {"b"})  # account "a" is gone
    assert restored.status("bank")["last_error"] is None


@pytest.mark.parametrize("stale", ["consent_expired", "rate_limited"])
def test_an_accounts_error_replaces_an_older_bank_wide_one(stale):
    b = FetchBudget()
    b.record_error("bank", stale)
    b.record_error("bank", "http_500", "a")
    assert b.status("bank")["last_error"] == "http_500"
    b.record_error("bank", stale)  # and the other way round, when it is the newer one
    assert b.status("bank")["last_error"] == stale


def test_budget_state_without_account_errors_still_loads():
    b = FetchBudget()
    b.load({"bank": {"used": {}, "last_error": "http_500"}})
    assert b.status("bank")["last_error"] == "http_500"
    b.prune_errors("bank", {"a"})
    assert b.status("bank")["last_error"] == "http_500"
    b.record_success("bank", account_key="a")
    assert b.status("bank")["last_error"] is None


# ---------------------------------------------------------------------------
# Partial pagination and the one attended retry
# ---------------------------------------------------------------------------


def _page(n, key=None):
    return {
        "transactions": [
            {
                "entry_reference": f"t{n}",
                "booking_date": "2026-03-01",
                "transaction_amount": {"amount": "1", "currency": "EUR"},
                "credit_debit_indicator": "DBIT",
                "status": "BOOK",
            }
        ],
        "continuation_key": key,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("exc", [TimeoutError(), _http(502), RateLimitExceeded("429")])
async def test_a_failure_on_a_later_page_keeps_the_pages_before_it(exc):
    client = EnableBankingClient.__new__(EnableBankingClient)
    client._async_request = AsyncMock(side_effect=[_page(1, "a"), _page(2, "b"), exc])
    out = await client.async_get_transactions("uid")
    assert [t["transactionId"] for t in out["booked"]] == ["t1", "t2"]
    assert out["truncated"] is True
    assert out["truncated_reason"] == "error" and out["error"] is exc


@pytest.mark.asyncio
async def test_a_failure_on_the_first_page_is_raised():
    client = EnableBankingClient.__new__(EnableBankingClient)
    client._async_request = AsyncMock(side_effect=TimeoutError())
    with pytest.raises(TimeoutError):
        await client.async_get_transactions("uid")


@pytest.mark.asyncio
async def test_pages_before_a_rate_limit_are_ingested_and_the_window_stays_open():
    client = PageClient(truncated=True, truncated_reason="error", error=RateLimitExceeded("429"))
    mgr = _one_bank(client)
    await mgr.async_refresh_transactions(days=60)
    assert [t["transactionId"] for t in mgr.get_ledger_transactions(KEY)] == ["u1-1"]
    assert mgr.last_refresh_stats["outcome"] == "partial"
    assert mgr.get_bank_status()[0]["blocked_until"] is not None
    assert _error(mgr) == "rate_limited"

    # The hole below the newest booking is asked for again, until it came.
    mgr._ledger.ingest(KEY, [tx("new", date=_day(1))], [], date_from=_day(1), truncated=True)
    assert mgr._fetch_date_from(KEY, None) == _day(60)
    mgr._note_window(KEY, _day(30), complete=True)
    assert mgr._fetch_date_from(KEY, None) == _day(60)
    mgr._note_window(KEY, _day(60), complete=True)
    assert mgr._fetch_date_from(KEY, None) > _day(60)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["pagination_loop", "page_limit"])
async def test_a_looping_window_does_not_widen_every_later_fetch(reason):
    client = PageClient(truncated=True, truncated_reason=reason)
    mgr = _one_bank(client)
    await mgr.async_refresh_transactions(days=60)
    assert KEY not in mgr._ledger.meta.get("refetch_from", {})


class BrokenOffClient(WindowClient):
    """``broken(span)`` breaks a window off after one old booking."""

    def __init__(self, broken, fail=lambda span: None):
        super().__init__(fail)
        self.broken = broken

    async def async_get_transactions(self, uid, *args, **kwargs):
        out = await super().async_get_transactions(uid, *args, **kwargs)
        exc = self.broken(self.spans[-1])
        if not exc:
            return out
        return {
            "booked": [tx("deep", date="2019-01-05")],
            "pending": [],
            "truncated": True,
            "truncated_reason": "error",
            "error": exc,
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "whole"), [(_http(502), False), (TimeoutError(), False), (_http(422), True)]
)
async def test_a_backfill_broken_off_on_a_later_page_steps_down(exc, whole):
    client = BrokenOffClient(lambda span: exc if span > 730 else None)
    mgr = _one_bank(client)
    await mgr.async_refresh_transactions(psu_ip="10.0.0.9")
    assert client.spans == [3650, 730]
    ids = {t["transactionId"] for t in mgr.get_ledger_transactions(KEY)}
    assert ids == {"deep", "u1-1"}  # the pages already paid for stay
    assert mgr.last_refresh_stats["outcome"] == "ok"
    assert mgr.last_refresh_stats["accounts"] == 1 and mgr.last_refresh_stats["new"] == 2
    assert "u1" in mgr._balances
    assert KEY not in mgr._ledger.meta.get("refetch_from", {})
    assert bool(mgr._ledger.meta["history"][KEY].get("backfilled")) is whole
    assert not mgr._needs_backfill(KEY, SESSION)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "error"),
    [
        (_http(502), {"code": "http", "status": 502}),
        (_http(422), {"code": "http", "status": 422}),
        (TimeoutError(), {"code": "timeout"}),
    ],
)
async def test_a_backfill_broken_off_at_every_step_pauses(exc, error):
    client = BrokenOffClient(lambda span: exc)
    mgr = _one_bank(client)
    await mgr.async_refresh_transactions(psu_ip="10.0.0.9")
    assert client.spans == list(HISTORY_BACKFILL_DAYS)
    assert mgr.last_refresh_stats["accounts"] == 1
    assert mgr.last_refresh_stats["errors"] == [{**error, "account": "acc-u1"}]
    assert not mgr._ledger.meta["history"][KEY].get("backfilled")
    # The next click is the normal window, not the ten years again.
    mgr._budget._bank("b1")["last_attended_at"] = None
    await mgr.async_refresh_transactions(psu_ip="10.0.0.9")
    assert client.spans[len(HISTORY_BACKFILL_DAYS) :] == [DEFAULT_FETCH_DAYS]


@pytest.mark.asyncio
async def test_the_pages_of_a_broken_off_backfill_survive_a_failing_rest():
    client = BrokenOffClient(
        lambda span: _http(502) if span > 730 else None,
        fail=lambda span: TimeoutError() if span <= 730 else None,
    )
    mgr = _one_bank(client)
    await mgr.async_refresh_transactions(psu_ip="10.0.0.9")
    assert client.spans == list(HISTORY_BACKFILL_DAYS)
    assert [t["transactionId"] for t in mgr.get_ledger_transactions(KEY)] == ["deep"]
    assert mgr.last_refresh_stats["outcome"] == "partial"
    assert not mgr._needs_backfill(KEY, SESSION)


@pytest.mark.asyncio
async def test_a_backfill_broken_off_by_the_network_is_asked_for_again():
    exc = aiohttp.ClientConnectionError("down")
    client = BrokenOffClient(lambda span: exc)
    mgr = _one_bank(client)
    await mgr.async_refresh_transactions(psu_ip="10.0.0.9")
    assert client.spans == [3650]
    assert mgr.last_refresh_stats["errors"] == [{"code": "network", "account": "acc-u1"}]
    assert mgr._needs_backfill(KEY, SESSION)


class _Resp:
    def __init__(self, status=200, body=None):
        self.status, self.ok, self.body = status, status < 400, body
        self.headers, self.history, self.request_info = {}, (), MagicMock()

    async def json(self):
        if isinstance(self.body, Exception):
            raise self.body
        return self.body if self.body is not None else {"balances": [], "transactions": []}

    async def text(self):
        return ""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def _session_client(monkeypatch, *answers):
    monkeypatch.setattr(f"{CLIENT}.ATTENDED_RETRY_DELAY_SECONDS", 0)
    calls = []

    class Session:
        def request(self, method, url, **kwargs):
            calls.append(kwargs["timeout"].total)
            answer = answers[len(calls) - 1]
            if isinstance(answer, Exception):
                raise answer
            return answer

    client = EnableBankingClient.__new__(EnableBankingClient)
    client._session = Session()
    client._generate_jwt = lambda: "jwt"
    return client, calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first", [_Resp(503), TimeoutError(), aiohttp.ClientConnectionError("down")]
)
async def test_an_attended_call_is_retried_once(monkeypatch, first):
    client, calls = _session_client(monkeypatch, first, _Resp())
    assert await client.async_get_balances("uid", psu_ip="10.0.0.5") == []
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_the_attended_retry_is_the_only_one(monkeypatch):
    client, calls = _session_client(monkeypatch, _Resp(503), _Resp(503), _Resp())
    with pytest.raises(aiohttp.ClientResponseError):
        await client.async_get_balances("uid", psu_ip="10.0.0.5")
    assert len(calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [_Resp(503), TimeoutError()])
async def test_a_background_call_is_never_retried(monkeypatch, first):
    client, calls = _session_client(monkeypatch, first, _Resp())
    with pytest.raises((aiohttp.ClientResponseError, TimeoutError)):
        await client.async_get_balances("uid")
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 403, 422, 429, 500])
async def test_a_definite_answer_is_never_retried(monkeypatch, status):
    client, calls = _session_client(monkeypatch, _Resp(status), _Resp())
    with pytest.raises((aiohttp.ClientResponseError, RateLimitExceeded)):
        await client.async_get_balances("uid", psu_ip="10.0.0.5")
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_transaction_pages_get_longer_and_a_slow_first_page_no_retry(monkeypatch):
    client, calls = _session_client(monkeypatch, TimeoutError(), _Resp())
    with pytest.raises(TimeoutError):
        await client.async_get_transactions("uid", psu_ip="10.0.0.5")
    assert calls == [90]
    client, calls = _session_client(monkeypatch, _Resp())
    await client.async_get_balances("uid", psu_ip="10.0.0.5")
    assert calls == [30]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [aiohttp.ContentTypeError(MagicMock(), (), status=200), ValueError("Expecting value")],
)
async def test_a_200_without_json_is_a_malformed_response(monkeypatch, body):
    client, calls = _session_client(monkeypatch, _Resp(200, body), _Resp())
    with pytest.raises(MalformedResponse):
        await client.async_get_balances("uid", psu_ip="10.0.0.5")
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# Truncated pagination
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["pagination_loop", "page_limit"])
async def test_a_truncated_pagination_is_partial(reason):
    mgr = _one_bank(PageClient(truncated=True, truncated_reason=reason))
    await mgr.async_refresh_transactions(psu_ip="10.0.0.9")
    assert mgr.last_refresh_stats["outcome"] == "partial"
    assert mgr.last_refresh_stats["errors"] == [{"code": reason, "account": "acc-u1"}]
    assert _error(mgr) == "pagination_truncated"


@pytest.mark.asyncio
async def test_an_empty_history_answer_is_no_truncation_error():
    mgr = _one_bank(PageClient(booked=[]))
    await mgr.async_refresh_transactions(psu_ip="10.0.0.9")
    assert mgr.last_refresh_stats["outcome"] == "ok"
    assert _error(mgr) is None


@pytest.mark.asyncio
async def test_the_client_names_the_truncation():
    client = EnableBankingClient.__new__(EnableBankingClient)
    client._async_request = AsyncMock(side_effect=lambda *a, **k: _page(1, "same"))
    out = await client.async_get_transactions("uid")
    assert out["truncated_reason"] == "pagination_loop" and out["error"] is None


# ---------------------------------------------------------------------------
# Outcome with several banks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_blocked_bank_does_not_hide_the_others_import():
    accounts = [_account("u1", "DE111"), _account("u2", "DE222")]
    mgr = _manager([_sub("b1", ["u1"]), _sub("b2", ["u2"])], accounts, FakeClient())
    mgr._budget.block("b1")
    await mgr.async_refresh_transactions(scheduled=True)
    assert mgr.last_refresh_stats["outcome"] == "partial"
    assert mgr.last_refresh_stats["accounts"] == 1
    entry = last_of(mgr._ledger.meta["import_log"], IMPORT_KINDS)
    assert entry is not None and entry["kind"] == "import_scheduled"

    # Nothing fetched at all: that run is the rate limit's.
    mgr._budget.block("b2")
    await mgr.async_refresh_transactions()
    assert mgr.last_refresh_stats["outcome"] == "rate_limited"


# ---------------------------------------------------------------------------
# POST /refresh starts the import, the status tells the rest
# ---------------------------------------------------------------------------


class _Manager:
    """Import that runs until ``release`` is set."""

    rate_limited_until = None

    def __init__(self, outcome="ok", fail=False):
        self.release = asyncio.Event()
        self.runs = 0
        self.stats = {"started_at": "before", "outcome": "ok", "errors": ["Konto: alt"]}
        self._outcome, self._fail = outcome, fail

    def get_refresh_status(self):
        return {"is_refreshing": False, "stats": dict(self.stats)}

    async def async_refresh_transactions(self, psu_ip=None, psu_ua=None):
        self.runs += 1
        await self.release.wait()
        if self._fail:
            raise RuntimeError("boom")
        if self._outcome != "debounced":
            self.stats = {"started_at": f"run {self.runs}", "outcome": self._outcome}


def _hass():
    hass = SimpleNamespace(data={}, tasks=[])

    def background(coro, name):
        hass.tasks.append(asyncio.ensure_future(coro))
        return hass.tasks[-1]

    hass.async_create_background_task = background
    return hass


def _request(hass, is_admin=True):
    request = MagicMock()
    user = SimpleNamespace(is_admin=is_admin)
    request.get.side_effect = lambda k, d=None: user if k == "hass_user" else d
    request.app = {"hass": hass}
    request.remote = "10.0.0.5"
    request.headers = {}
    request.json = AsyncMock(return_value={"trigger": "user_import"})
    return request


async def _call(name, method, manager, hass, **kwargs):
    from custom_components.finance_dashboard.api import refresh

    view = getattr(refresh, name)()
    view.json = lambda data, status_code=200: data
    with patch(f"{REFRESH}._get_manager", return_value=manager):
        return await getattr(view, method)(_request(hass, **kwargs))


async def _post(manager, hass):
    return await _call("FinanceDashboardRefreshTriggerView", "post", manager, hass)


async def _get(manager, hass, **kwargs):
    return await _call("FinanceDashboardRefreshStatusView", "get", manager, hass, **kwargs)


@pytest.fixture
def no_notify(monkeypatch):
    from custom_components.finance_dashboard import notify

    monkeypatch.setattr(notify, "async_after_refresh", AsyncMock())


@pytest.mark.asyncio
async def test_post_refresh_returns_while_the_import_runs(no_notify):
    manager, hass = _Manager("partial"), _hass()
    started = await _post(manager, hass)
    assert started["ok"] is True and started["started"] is True
    running = started["status"]["import"]
    assert running["running"] is True and running["id"]

    # A reopened panel sees it, a member without any error text.
    seen = await _get(manager, hass, is_admin=False)
    assert seen["import"] == running and "errors" not in seen["stats"]

    # A second click joins instead of queueing a second fetch.
    again = await _post(manager, hass)
    assert again["ok"] is True and again["started"] is False
    assert again["status"]["import"]["id"] == running["id"]

    manager.release.set()
    await asyncio.gather(*hass.tasks)
    assert manager.runs == 1
    assert (await _get(manager, hass))["import"] == {
        "id": running["id"],
        "running": False,
        "outcome": "partial",
        "fresh": True,
    }
    # Done: the next click starts a new one.
    assert (await _post(manager, hass))["started"] is True
    await asyncio.gather(*hass.tasks)
    assert manager.runs == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("manager_args", "outcome"),
    [({"fail": True}, "error"), ({"outcome": "debounced"}, "debounced")],
)
async def test_the_status_tells_a_failed_and_a_debounced_import(no_notify, manager_args, outcome):
    manager, hass = _Manager(**manager_args), _hass()
    manager.release.set()
    await _post(manager, hass)
    await asyncio.gather(*hass.tasks)
    state = (await _get(manager, hass))["import"]
    assert state["outcome"] == outcome and state["fresh"] is False  # no stats of its own


@pytest.mark.asyncio
async def test_status_before_any_import():
    status = await _get(_Manager(), _hass())
    assert status["import"] == {"id": None, "running": False, "outcome": None, "fresh": False}


@pytest.mark.asyncio
async def test_status_without_a_manager_still_reports_the_running_import():
    hass = _hass()
    hass.data["finance_dashboard_import"] = {"id": "x", "running": True, "outcome": None}
    out = await _get(None, hass)
    assert out["import"]["running"] is True and out["import"]["id"] == "x"


def test_the_panel_follows_the_import_with_cache_reads_only():
    src = (FRONTEND / "finance-dashboard-panel.js").read_text(encoding="utf-8")
    start = src.index("\n  async _awaitImport(run) {")
    body = src[start : src.index("\n  }\n", start)]
    assert 'callApi("GET", `${DOMAIN}/refresh_status`)' in body
    assert "POST" not in body  # following an import never starts another one
    assert src.count('callApi("POST", `${DOMAIN}/refresh`') == 1
    start = src.index("\n  disconnectedCallback() {")
    assert "this._importRun++" in src[start : src.index("\n  }\n", start)]
