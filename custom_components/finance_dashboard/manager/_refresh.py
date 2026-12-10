"""RefreshMixin — live-fetch logic for FinanceDashboardManager.

Covers the ONLY allowed live-fetch path: user-triggered refresh of
transactions and balances.  All methods here may call the Enable Banking
API.

Also includes OAuth state management (register/validate state tokens),
the setup-call proxy, and the reauth / clock-skew helpers.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from ..balances import amount_of, pick_balance
from ..const import (
    BACKFILL_RETRY_DAYS,
    DEFAULT_FETCH_DAYS,
    HISTORY_BACKFILL_DAYS,
    INCREMENTAL_OVERLAP_DAYS,
    MAX_FETCH_DAYS,
)
from ..iban_mask import mask_iban
from ..runtime import is_shut_down
from ..text_norm import counterparty_name
from ..tx_dates import effective_date_str, parse_utc

if TYPE_CHECKING:
    pass

_LOGGER = logging.getLogger(__name__)

# OAuth state token TTL in seconds (10 minutes)
_OAUTH_STATE_TTL = 600

# hass.data key for persistent rate-limit timestamp (shared with api._helpers)
_GLOBAL_RATE_LIMIT_KEY = "_global_rate_limit_until"

# Maximum number of in-memory OAuth state tokens (F5)
_OAUTH_STATES_MAX = 32
_OAUTH_STATES_EVICT = 16

# Ledger meta: bookings of an unfinished run, ``{account key: {ledger id: since}}``.
# The run that gets to its end announces them all and drops the entry.
UNANNOUNCED_META = "unannounced"

# A pagination the client had to stop (``truncated_reason``) is a refresh error.
_TRUNCATED_REASONS = ("pagination_loop", "page_limit")


def _transport_error(exc: Exception) -> str:
    """The error code of a failure without HTTP status.

    The exception's own text is English, names host and port, or is empty
    (``TimeoutError``), so it never reaches the user.
    """
    from ..enablebanking_client import MalformedResponse

    if isinstance(exc, MalformedResponse):
        return "malformed_response"
    if isinstance(exc, TimeoutError):
        return "timeout"
    return "network"


def _window_too_long(exc: Exception) -> bool:
    """Whether the bank may have choked on the window's length (5xx, slow answer).

    A connection that never came up (``ClientConnectionError``, which covers
    the connect timeout) says nothing about the window.
    """
    import aiohttp

    if isinstance(exc, aiohttp.ClientResponseError):
        return exc.status >= 500
    return isinstance(exc, TimeoutError) and not isinstance(exc, aiohttp.ClientConnectionError)


def _window_refused(exc: Exception) -> bool:
    """Whether a shorter window may work: too long, or "period not allowed" (400/422)."""
    return _window_too_long(exc) or getattr(exc, "status", None) in (400, 422)


class RefreshMixin:
    """Mixin that adds all live-fetch and OAuth methods to the manager."""

    # ------------------------------------------------------------------
    # Public refresh entry point
    # ------------------------------------------------------------------

    async def async_refresh_transactions(
        self,
        days: int | None = None,
        psu_ip: str | None = None,
        scheduled: bool = False,
        psu_ua: str | None = None,
    ) -> list[dict[str, Any]]:
        """Refresh transactions AND balances for every linked bank.

        Fetch budget is tracked PER BANK (see ``fetch_budget``):

        * ``psu_ip`` present -> *attended*: never capped, never gated on a
          block, only debounced per bank.  ``psu_ua`` is the User-Agent of
          that same request, forwarded as is; absent means no header.
        * no ``psu_ip`` -> *background*: counted per account per UTC day;
          the ``scheduled`` daily refresh may use 1 of 4, other background
          callers up to 4.  A 429 blocks only the bank that sent it, for 6h.

        Fetches are incremental (last booked date minus an overlap).  The
        first attended fetch of an account per bank session asks for the
        whole history (``HISTORY_BACKFILL_DAYS``, stepping down when the bank
        rejects the period); background fetches never backfill.  An explicit
        ``days`` forces a full window.  Concurrent calls are serialised by
        ``_refresh_lock``; stats are written regardless of outcome.

        An unload cancels the fetch (``async_shutdown``): the run ends with
        outcome ``interrupted`` and what it brought so far is kept.  One that
        waited for the lock meanwhile does nothing.
        """
        async with self._refresh_lock:
            if is_shut_down(self):
                return self._transactions
            self._refresh_in_flight = True
            started = dt_util.now()
            t0 = time.monotonic()
            self._import_banks = []
            self._run_balances = {}
            self._run_open_banks = {}
            # A task of its own, so an unload stops the fetch, not its caller.
            self._refresh_task = asyncio.create_task(
                self._do_refresh(
                    days, started, t0, psu_ip=psu_ip, scheduled=scheduled, psu_ua=psu_ua
                )
            )
            try:
                result = await self._refresh_task
                await self._record_import(scheduled, started, t0)
                return result
            except asyncio.CancelledError:
                self._keep_interrupted_run()
                caller = asyncio.current_task()
                if not is_shut_down(self) or (caller is not None and caller.cancelling()):
                    raise
                _LOGGER.info("Refresh interrupted: the entry was unloaded")
                self._last_refresh_stats = self._build_stats(
                    outcome="interrupted",
                    started=started,
                    duration_ms=int((time.monotonic() - t0) * 1000),
                    accounts=0,
                    transactions=len(self._transactions),
                    new=0,
                    errors=[],
                )
                return self._transactions
            finally:
                self._refresh_task = None
                self._refresh_in_flight = False

    def _keep_interrupted_run(self) -> None:
        """Keep what a cancelled run brought beside its bookings.

        The balances it fetched, and the debounce as it was for every bank it
        did not finish: the panel asks the user to import again. New bookings
        stay in ``UNANNOUNCED_META`` for the next run to announce.
        """
        balances: dict[str, Any] = self._run_balances
        if balances:
            self._fire_balance_events(balances)
            self._balances = {**self._balances, **balances}
        for bank_id, before in self._run_open_banks.items():
            self._budget.restore_attended(bank_id, before)

    async def _record_import(self, scheduled: bool, started: datetime, t0: float) -> None:
        """Log this import (counts + bank titles only) unless it was debounced."""
        from ..const import PROCESSING_VERSION
        from ..freshness import make_entry

        stats = self._last_refresh_stats or {}
        if self._demo_mode or stats.get("started_at") != started.isoformat():
            return  # debounced: stats of an earlier run are still in place
        try:
            self._log_run(
                make_entry(
                    "import_scheduled" if scheduled else "import_attended",
                    at=dt_util.utcnow().isoformat(),
                    banks=list(getattr(self, "_import_banks", [])),
                    new=int(stats.get("new") or 0),
                    total=int(stats.get("transactions") or 0),
                    processing_version=PROCESSING_VERSION,
                    outcome=str(stats.get("outcome") or "error"),
                    duration_ms=int((time.monotonic() - t0) * 1000),
                )
            )
            await self._persist_transactions()
        except Exception:
            _LOGGER.debug("Import log write failed", exc_info=True)

    @staticmethod
    def _bank_now() -> datetime:
        """Clock for fetch-window dates.

        UTC, never local time: between local midnight and UTC midnight a local
        ``date_to`` lies in the future for the bank, and strict ASPSPs (PayPal)
        reject the whole request with HTTP 422.
        """
        return dt_util.utcnow()

    def _fetch_date_from(self, account_key_: str, days: int | None) -> str:
        """Start of the fetch window for one account."""
        now = self._bank_now()
        if days:
            # Clamped like the service schema: a huge window would overflow
            # after record_attempt has already spent a budget slot.
            span = min(max(int(days), 1), MAX_FETCH_DAYS)
            return (now - timedelta(days=span)).strftime("%Y-%m-%d")
        floor = (now - timedelta(days=DEFAULT_FETCH_DAYS)).strftime("%Y-%m-%d")
        last = self._ledger.last_booked_date(account_key_)
        if last:
            try:
                start = datetime.fromisoformat(last[:10]) - timedelta(days=INCREMENTAL_OVERLAP_DAYS)
            except ValueError:
                return floor
            # A window that broke off half-way left a hole below the newest
            # booking: ask for all of it again until it came through.
            open_from = (self._ledger.meta.get("refetch_from") or {}).get(account_key_)
            begin = min(start.strftime("%Y-%m-%d"), open_from or "9999")
            return max(begin, floor)
        return floor

    def _announce_from(self, account_key_: str) -> str | None:
        """Oldest date whose new bookings are news, as the account stands before a fetch.

        A fetch may open years of history. None means nothing is news yet: this
        is the account's first fetch. One that was fetched and had no booking
        yet (a new savings account) counts from its last fetch instead.
        """
        last = self._ledger.last_booked_date(account_key_) or self._last_fetch_date(account_key_)
        if not last:
            return None
        start = datetime.fromisoformat(last) - timedelta(days=INCREMENTAL_OVERLAP_DAYS)
        floor = self._bank_now() - timedelta(days=DEFAULT_FETCH_DAYS)
        return max(start.date(), floor.date()).isoformat()

    def _last_fetch_date(self, account_key_: str) -> str | None:
        """UTC day of the last fetch the bank answered for this account, None before the first.

        Read from what such a fetch leaves behind: a balance point, or the
        stamp of the full-history fetch at a bank that states no balance.
        """
        history = (self._ledger.meta.get("history") or {}).get(account_key_) or {}
        stamps = [p.get("at") for p in self._ledger.balance_series(account_key_)]
        days = [at.date() for s in (*stamps, history.get("at")) if (at := parse_utc(s))]
        return max(days).isoformat() if days else None

    def _note_window(self, account_key_: str, date_from: str, *, complete: bool) -> None:
        """Remember where an incomplete window began; forget it once covered."""
        open_windows = self._ledger.meta.get("refetch_from") or {}
        known = open_windows.get(account_key_)
        if not complete:
            open_windows[account_key_] = min(date_from, known or date_from)
        elif known:
            # The incremental window never reaches below the default span, so
            # covering that much is all that will ever be asked for again.
            floor = (self._bank_now() - timedelta(days=DEFAULT_FETCH_DAYS)).strftime("%Y-%m-%d")
            if date_from > max(known, floor):
                return
            del open_windows[account_key_]
        else:
            return
        self._ledger.meta["refetch_from"] = open_windows

    def _raw_sink(self, bank_id: str, uid: str, attended: bool, meta: dict[str, Any] | None = None):
        """Callback handing unaltered bank JSON to the raw archive.

        ``meta`` is read at call time, so a caller can move ``date_from`` /
        ``fetch_id`` between attempts and every page is stamped correctly.
        """

        def sink(kind: str, http_status: int, body: Any) -> None:
            if self._raw is None:
                return
            self._raw.record(
                self._raw.make_snapshot(
                    bank=bank_id,
                    account=uid,
                    kind=kind,
                    attended=attended,
                    http_status=http_status,
                    response=body,
                    meta=meta,
                )
            )

        return sink

    def _needs_backfill(self, account_key_: str, session_ref: str) -> bool:
        """Whether this account still lacks its full-history fetch.

        Once per account per bank session: a fresh consent (re-link) is the
        moment a bank opens its deepest history again.  A bank that timed out
        or failed on the long window is left alone for ``BACKFILL_RETRY_DAYS``
        (or until the next re-link), so the clicks in between stay quick.
        """
        done = (self._ledger.meta.get("history") or {}).get(account_key_) or {}
        if done.get("backfilled") and done.get("session") == session_ref:
            return False
        failed_at = parse_utc(done.get("backfill_failed_at"))
        return not (
            failed_at
            and done.get("backfill_failed_session") == session_ref
            and dt_util.utcnow() - failed_at < timedelta(days=BACKFILL_RETRY_DAYS)
        )

    def _mark_backfill_failed(self, account_key_: str, session_ref: str) -> None:
        """Note a full-history request the bank did not manage (see above)."""
        history = self._ledger.meta.setdefault("history", {})
        history[account_key_] = {
            **(history.get(account_key_) or {}),
            "backfill_failed_at": dt_util.utcnow().isoformat(),
            "backfill_failed_session": session_ref,
        }

    async def _async_enrich_account(
        self,
        client: Any,
        account: dict[str, Any],
        psu_ip: str | None,
        psu_ua: str | None = None,
    ) -> bool:
        """Fill IBAN and bank name of a record that has neither (attended only).

        Records adopted from a bank subentry carry just uid and key, so the
        UI showed "DKB 1" and no IBAN digits.  One details call per such
        account, sent with PSU headers, so it never touches the background
        cap.  The stored key is kept — entity identity does not move.  A rate
        limit propagates (the caller backs the bank off); any other failure
        leaves the record as it was.
        """
        from ..enablebanking_client import RateLimitExceeded

        try:
            details = (
                await client.async_get_account_details(account["id"], psu_ip=psu_ip, psu_ua=psu_ua)
            ).get("account") or {}
        except RateLimitExceeded:
            raise
        except Exception:
            _LOGGER.debug("Account details unavailable for %s", str(account.get("id"))[:8])
            return False
        iban = details.get("iban") or ""
        if not iban:
            return False
        account["iban"] = iban
        if details.get("name"):
            account["name"] = details["name"]
        # A minimal record built for this round is not in _accounts yet.
        if not any(a is account for a in self._accounts):
            self._accounts.append(account)
        return True

    async def _async_fetch_window(
        self,
        client,
        uid: str,
        ladder: tuple[int, ...] | list[int],
        date_to: str,
        psu_ip: str | None,
        sink,
        meta: dict[str, Any],
        *,
        psu_ua: str | None = None,
        on_partial: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Fetch transactions, stepping down the window when the bank rejects it.

        ``ladder`` holds window lengths in days (longest first) or a single
        precomputed start.  HTTP 400/422 means "period not allowed" for most
        ASPSPs and moves to the next step, as does a timeout or 5xx (the bank
        cannot assemble that much; the result then carries ``stepped_down``).
        Anything else is raised, a 429 and an auth error above all.

        A failure on a later page steps down the same way; what its window
        brought so far goes to ``on_partial(date_from, txns)``.
        """
        import aiohttp

        stepped_down = False
        for step in ladder:
            date_from = (
                step
                if isinstance(step, str)
                else (self._bank_now() - timedelta(days=int(step))).strftime("%Y-%m-%d")
            )
            meta["fetch_id"] = secrets.token_hex(8)
            meta["date_from"] = date_from
            txns: dict[str, Any] = {}
            try:
                txns = await client.async_get_transactions(
                    uid, date_from, date_to, psu_ip=psu_ip, on_response=sink, psu_ua=psu_ua
                )
                failure: Exception | None = txns.get("error")
            except (TimeoutError, aiohttp.ClientError) as exc:
                if step == ladder[-1] or not _window_refused(exc):
                    raise
                failure = exc
            if failure and step != ladder[-1] and _window_refused(failure):
                status = getattr(failure, "status", None)
                _LOGGER.info(
                    "Account %s: bank rejected a %s-day window (%s) — stepping down",
                    uid[:8],
                    step,
                    f"HTTP {status}" if status else type(failure).__name__,
                )
                stepped_down = stepped_down or _window_too_long(failure)
                if txns and on_partial:
                    on_partial(date_from, txns)
                continue
            if stepped_down:
                txns["stepped_down"] = True
            if len(ladder) > 1 and not txns.get("booked"):
                # An empty answer to a full-history request is no proof the
                # account's past vanished: merge, never erase (live + replay).
                txns["truncated"] = True
            sink(
                "transactions_window",
                200,
                {
                    "date_from": date_from,
                    "date_to": date_to,
                    "truncated": bool(txns.get("truncated")),
                },
            )
            return date_from, txns
        raise RuntimeError("empty fetch ladder")

    async def _async_fetch_backfill(
        self,
        client,
        uid: str,
        *,
        account_key_: str,
        session_ref: str,
        date_to: str,
        psu_ip: str | None,
        sink,
        meta: dict[str, Any],
        psu_ua: str | None = None,
        on_partial: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Fetch the whole history; a bank that cannot gets the normal window.

        The click still has to bring today's bookings when every step of the
        ladder times out or fails.
        """
        import aiohttp

        try:
            date_from, txns = await self._async_fetch_window(
                client,
                uid,
                HISTORY_BACKFILL_DAYS,
                date_to,
                psu_ip,
                sink,
                meta,
                psu_ua=psu_ua,
                on_partial=on_partial,
            )
        except (TimeoutError, aiohttp.ClientError) as exc:
            if not _window_too_long(exc):
                raise
            self._mark_backfill_failed(account_key_, session_ref)
            start = self._fetch_date_from(account_key_, None)
            if start == meta.get("date_from"):
                raise  # the ladder's last step was this very window
            date_from, txns = await self._async_fetch_window(
                client, uid, (start,), date_to, psu_ip, sink, meta, psu_ua=psu_ua
            )
            txns["stepped_down"] = True
        else:
            error = txns.get("error")  # the shortest window broke off, too
            if txns.get("stepped_down") or (error and _window_refused(error)):
                self._mark_backfill_failed(account_key_, session_ref)
        return date_from, txns

    async def _do_refresh(
        self,
        days: int | None,
        started: datetime,
        t0: float,
        psu_ip: str | None = None,
        scheduled: bool = False,
        *,
        psu_ua: str | None = None,
    ) -> list[dict[str, Any]]:
        import aiohttp

        from ..account_identity import account_key
        from ..counted import counted_transactions
        from ..enablebanking_client import ClockSkewError, RateLimitExceeded
        from ..recurring import detect_recurring

        def elapsed_ms() -> int:
            return int((time.monotonic() - t0) * 1000)

        # Demo mode — regenerate fresh demo data without API calls
        if self._demo_mode:
            from ..demo import generate_demo_data

            data = generate_demo_data()
            self._transactions = data["_demo_transactions"]
            self._balances = data["_demo_balances"]
            self._last_refresh = dt_util.now()
            self._recurring_patterns = data.get("recurring", [])
            self._last_refresh_stats = self._build_stats(
                outcome="demo",
                started=started,
                duration_ms=elapsed_ms(),
                accounts=len(self._accounts),
                transactions=len(self._transactions),
                new=0,
                errors=[],
            )
            return self._transactions

        client = await self._async_get_client()
        if not client:
            self._last_refresh_stats = self._build_stats(
                outcome="error",
                started=started,
                duration_ms=elapsed_ms(),
                accounts=0,
                transactions=len(self._transactions),
                new=0,
                errors=[{"code": "no_credentials"}],
            )
            return []

        attended = bool(psu_ip)
        # The UA travels only with the IP it came with: no IP, no PSU headers.
        psu_ua = psu_ua if attended else None
        date_to = self._bank_now().strftime("%Y-%m-%d")
        targets = await self._async_bank_targets()

        errors: list[dict[str, Any]] = []
        hit_uids: set[str] = set()
        announce_from: dict[str, str | None] = {}  # per account key, before its fetch
        # Read by _keep_interrupted_run when an unload cancels this run.
        fresh_balances: dict[str, Any] = {}
        open_banks: dict[str, str | None] = {}  # attended, not finished: the stamp before
        self._run_balances, self._run_open_banks = fresh_balances, open_banks
        skipped: dict[str, int] = {}
        rate_limited_round = False
        enriched = False
        # Banks that made a call, those that delivered bookings, and those that
        # answered 401/403 (with the consent valid at the time, and the clock
        # skew seen there): a consent is only at fault when neither the
        # application key nor the local clock explains the rejection.
        banks_called: set[str] = set()
        banks_ok: set[str] = set()
        auth_rejected: dict[str, Any] = {}
        clock_skews: dict[str, int] = {}

        def ingest(
            bank: dict[str, Any], uid: str, akey: str, date_from: str, txns: dict[str, Any]
        ) -> None:
            banks_ok.add(bank["bank_id"])
            new = self._ledger.ingest(
                akey,
                txns.get("booked", []),
                txns.get("pending", []),
                date_from=date_from,
                truncated=bool(txns.get("truncated")),
            )
            if new:  # in the ledger itself, so it outlives this run being cut off
                found = self._ledger.meta.setdefault(UNANNOUNCED_META, {}).setdefault(akey, {})
                for t in new:
                    found.setdefault(t["_ledger_id"], announce_from.get(akey))
            if uid not in hit_uids:
                hit_uids.add(uid)
                self._import_banks.append(bank["title"] or "Bank")
            reason = txns.get("truncated_reason")
            # Only a transient break leaves a hole worth asking for again; a
            # looping or over-long window would loop again, every day.
            if reason in (None, "error"):
                self._note_window(akey, date_from, complete=not reason)

        for bank in targets:
            bank_id = bank["bank_id"]
            title = bank["title"] or "Bank"

            if self._consent_state(bank["valid_until"]) == "expired":
                self._budget.record_error(bank_id, "consent_expired")
                errors.append({"code": "consent_expired", "bank": title})
                continue

            decision = self._budget.decide(bank_id, attended=attended, scheduled=scheduled)
            if not decision.allowed:
                skipped[decision.reason] = skipped.get(decision.reason, 0) + 1
                _LOGGER.info("Bank %s skipped (%s) — serving cache", bank_id[:8], decision.reason)
                if decision.reason in ("blocked", "budget_exhausted"):
                    rate_limited_round = True
                    errors.append(
                        {
                            "code": "budget_exhausted",
                            "bank": title,
                            "limit": self._budget.limit,
                        }
                        if decision.reason == "budget_exhausted"
                        else {"code": "rate_limited", "bank": title}
                    )
                # "scheduled_done": today's scheduled fetch already ran. Not
                # a bank limit and not an error — the bank keeps its slots.
                continue

            if attended:
                # Stamp before the first call so a double click is debounced
                # even while this fetch is still running.
                open_banks[bank_id] = self._budget.last_attended_at(bank_id)
                self._budget.record_attempt(bank_id, "", attended=True)

            self._budget.prune_errors(
                bank_id, {account_key(a) for a in bank["accounts"] if a.get("id")}
            )

            for account in bank["accounts"]:
                uid = account.get("id")
                if not uid:
                    continue
                akey = account_key(account)
                announce_from.setdefault(akey, self._announce_from(akey))
                name = account.get("name", uid)
                banks_called.add(bank_id)
                self._budget.record_attempt(
                    bank_id, akey, attended=attended, scheduled=scheduled and not attended
                )
                session_ref = str(bank.get("valid_until") or "")
                # Full history only on attended calls: every rejected window is
                # one more bank call, which the background cap cannot afford.
                backfill = attended and not days and self._needs_backfill(akey, session_ref)
                truncated_reason: str | None = None
                meta: dict[str, Any] = {"account_key": akey, "date_to": date_to}
                sink = self._raw_sink(bank_id, uid, attended, meta)

                try:
                    if attended and not account.get("iban"):
                        enriched |= await self._async_enrich_account(
                            client, account, psu_ip, psu_ua
                        )
                    if backfill:
                        date_from, txns = await self._async_fetch_backfill(
                            client,
                            uid,
                            account_key_=akey,
                            session_ref=session_ref,
                            date_to=date_to,
                            psu_ip=psu_ip,
                            sink=sink,
                            meta=meta,
                            psu_ua=psu_ua,
                            on_partial=partial(ingest, bank, uid, akey),
                        )
                    else:
                        start = self._fetch_date_from(akey, days)
                        date_from, txns = await self._async_fetch_window(
                            client, uid, (start,), date_to, psu_ip, sink, meta, psu_ua=psu_ua
                        )
                    ingest(bank, uid, akey, date_from, txns)
                    if txns.get("error"):
                        # Pages 1..n are in the ledger; the failure of page
                        # n+1 is handled like one that brought nothing.
                        raise txns["error"]
                    truncated_reason = txns.get("truncated_reason")
                    if truncated_reason in _TRUNCATED_REASONS:
                        self._budget.record_error(bank_id, "pagination_truncated", akey)
                        errors.append({"code": truncated_reason, "account": name})
                    if backfill and not txns.get("stepped_down"):
                        self._ledger.meta.setdefault("history", {})[akey] = {
                            "backfilled": True,
                            "session": session_ref,
                            "requested_from": date_from,
                            "earliest_booked": self._ledger.first_booked_date(akey),
                            "at": dt_util.utcnow().isoformat(),
                        }
                    _LOGGER.debug(
                        "Account %s: %d booked, %d pending",
                        uid[:8],
                        len(txns.get("booked", [])),
                        len(txns.get("pending", [])),
                    )
                    bals = await client.async_get_balances(
                        uid, psu_ip=psu_ip, on_response=sink, psu_ua=psu_ua
                    )
                    iban = account.get("iban", "")
                    fresh_balances[uid] = {
                        "account_name": account.get("name", "Unknown"),
                        "iban": iban,
                        "iban_masked": mask_iban(iban, "****"),
                        "institution": account.get("institution", ""),
                        "logo": account.get("logo", ""),
                        "balances": bals,
                    }
                    self._ledger.add_balances(akey, bals, dt_util.utcnow().isoformat())
                except RateLimitExceeded as rle:
                    until = self._budget.block(
                        bank_id,
                        retry_after_seconds=rle.retry_after_seconds,
                        attended=attended,
                    )
                    self._budget.record_error(bank_id, "rate_limited")
                    rate_limited_round = True
                    _LOGGER.warning(
                        "Rate limit hit for bank %s — blocked until %s", bank_id[:8], until
                    )
                    errors.append({"code": "rate_limited", "bank": title})
                    break  # only THIS bank stops; other banks continue
                except aiohttp.ClientResponseError as exc:
                    if exc.status in (401, 403):
                        auth_rejected[bank_id] = bank["valid_until"]
                        if isinstance(exc, ClockSkewError):
                            clock_skews[bank_id] = exc.skew_seconds
                    self._budget.record_error(bank_id, f"http_{exc.status}", akey)
                    _LOGGER.error("Fetch failed for account %s: HTTP %s", uid[:8], exc.status)
                    errors.append({"code": "http", "account": name, "status": exc.status})
                except (TimeoutError, aiohttp.ClientError) as exc:
                    code = _transport_error(exc)
                    _LOGGER.warning("Fetch failed for account %s: %s", uid[:8], type(exc).__name__)
                    self._budget.record_error(bank_id, code, akey)
                    errors.append({"code": code, "account": name})
                except Exception as exc:
                    _LOGGER.exception("Failed to fetch account %s", uid[:8])
                    self._budget.record_error(bank_id, type(exc).__name__, akey)
                    errors.append(
                        {"code": "unexpected", "account": name, "error": type(exc).__name__}
                    )
                else:
                    if truncated_reason not in _TRUNCATED_REASONS:
                        self._budget.record_success(bank_id, account_key=akey)
            open_banks.pop(bank_id, None)

        accounts_hit = len(hit_uids)
        for bank_id in banks_ok:
            self._consent_errors.pop(bank_id, None)
        if auth_rejected:
            await self._async_settle_auth_rejections(
                client,
                errors,
                auth_rejected=auth_rejected,
                clock_skews=clock_skews,
                banks_called=banks_called,
                banks_ok=banks_ok,
            )
        elif accounts_hit > 0:
            self._update_clock_skew_issue(None)

        if enriched:
            self.async_set_accounts(list(self._accounts))

        # The migration-era __unknown__ bucket is superseded by real fetches.
        if accounts_hit > 0:
            self._ledger.data.get("accounts", {}).pop("__unknown__", None)

        # Secure what the bank sent before any derivation runs: a bug further
        # down must never cost the fetched data (raw first, then the ledger).
        await self._async_flush_raw()
        if accounts_hit > 0:
            await self._persist_transactions()

        # Derivations (categories, tags, transfer chains) are rebuilt from the
        # ledger — never carried over from a previous round.
        overrides = await self._async_load_transfer_overrides()
        all_transactions = self._derive_from_ledger(overrides)
        await self._async_refresh_contract_categories()
        if accounts_hit > 0:
            self.schedule_ai_categorization()
        # The ids come from the ingest itself, per account key (an interrupted
        # run's included): they do not depend on ``self._transactions``, which a derive running outside
        # the refresh lock (AI pass, answer, owner change) may already have
        # replaced, and an identical booking on another account cannot hide it.
        unannounced: dict[str, dict[str, str | None]] = (
            self._ledger.meta.get(UNANNOUNCED_META) or {}
        )
        new_txns = [
            t
            for t in all_transactions
            if t.get("_status") == "booked"
            and t.get("_ledger_id") in unannounced.get(t.get("_account_key", ""), {})
        ]

        if fresh_balances:
            self._fire_balance_events(fresh_balances)
            self._balances = {**self._balances, **fresh_balances}
        # Balances are cached per session uid; a re-link or a removed bank
        # must not leave the old uid's balance in the totals.
        self._prune_cached_balances()

        # Only claim a refresh happened when at least one account answered.
        if accounts_hit > 0:
            self._last_refresh = dt_util.now()
        else:
            _LOGGER.warning(
                "Refresh reached no account (%d error(s)) — keeping previous "
                "refresh timestamp so the UI reports the cache as stale",
                len(errors),
            )

        try:
            # Recurring income and costs, never money moved between own
            # accounts: the counted view drops chain legs, transfers and
            # PayPal mirrors (one counting rule).
            self._recurring_patterns = detect_recurring(
                counted_transactions(all_transactions, self._accounts)
            )
        except Exception:
            _LOGGER.exception("Recurring detection failed — skipping")
            self._recurring_patterns = []

        await self._persist_transactions()
        await self._async_flush_raw()

        try:
            from ..events import fire_transaction_new

            for txn in new_txns:
                akey = txn.get("_account_key", "")
                since, day = unannounced[akey][txn["_ledger_id"]], effective_date_str(txn)
                if not since or day < since:
                    continue  # history the fetch opened (or a row without a date)
                amount = float(txn.get("transactionAmount", {}).get("amount", 0))
                fire_transaction_new(
                    self._hass,
                    amount=amount,
                    # A debit without a payee stays "": its debtor is the holder.
                    creditor=counterparty_name(txn) if amount > 0 else txn.get("creditorName", ""),
                    category=txn.get("category", "other"),
                    account_name=txn.get("_account_name", ""),
                    account_key=akey,
                    date=day,
                )
        except Exception:
            _LOGGER.exception("Transaction event firing failed — skipping")
        # Announced, so no later run may do it again: saved with the stats below.
        self._ledger.meta.pop(UNANNOUNCED_META, None)

        try:
            await self.async_update_consent_issues()
        except Exception:
            _LOGGER.debug("Consent issue update failed", exc_info=True)

        await self._credential_manager._audit_log("transactions_refreshed")
        _LOGGER.info(
            "Refreshed %d transactions across %d accounts (%d new, %d recurring patterns)",
            len(all_transactions),
            accounts_hit,
            len(new_txns),
            len(self._recurring_patterns),
        )

        # "rate_limited" only when nothing was fetched: one bank at its limit
        # must not hide what the others brought (its code is in ``errors``, so
        # such a run is "partial").
        if rate_limited_round and accounts_hit == 0:
            outcome = "rate_limited"
        elif (skipped.get("debounced") or skipped.get("scheduled_done")) and not (
            accounts_hit or errors
        ):
            outcome = "debounced"
        elif errors:
            outcome = "partial" if accounts_hit > 0 else "error"
        else:
            outcome = "ok"

        if outcome == "debounced":
            # A second attended click inside the debounce window, or a second
            # scheduled run on a day whose scheduled fetch already happened:
            # leave the previous result (and its stats) in place.
            if unannounced:
                await self._persist_transactions()
            return self._transactions

        self._last_refresh_stats = self._build_stats(
            outcome=outcome,
            started=started,
            duration_ms=elapsed_ms(),
            accounts=accounts_hit,
            transactions=len(all_transactions),
            new=len(new_txns),
            errors=errors,
        )
        await self._persist_transactions()
        return all_transactions

    async def _async_flush_raw(self) -> None:
        """Write the queued raw snapshots; a failure never stops the refresh.

        The archive keeps what it could not write queued for the next flush,
        and never overwrites a month it cannot read — that one is surfaced as
        a storage repair instead.
        """
        if self._raw is None:
            return
        from ..data_store import StorageDecryptError

        try:
            await self._async_finish_write(self._raw.async_flush())
        except StorageDecryptError as exc:
            _LOGGER.error("Raw archive month unreadable — new snapshots kept apart")
            self._raise_raw_archive_issue(exc.months)
        except Exception:
            _LOGGER.exception("Raw archive write failed — snapshots stay queued")

    def _fire_balance_events(self, balances: dict[str, Any]) -> None:
        """Fire fd_balance_changed for material changes — never crashes refresh.

        Compares the balance the sensor shows (``pick_balance``): a bank lists
        several types, in no fixed order.  An unusable amount leaves the baseline.
        """
        try:
            from ..account_identity import account_key
            from ..events import fire_balance_changed

            accounts = {a.get("id"): a for a in self._accounts}
            for acc_id, data in balances.items():
                new_bal = amount_of(pick_balance(data.get("balances") or []))
                if new_bal is None:
                    continue
                old_bal = self._previous_balances.get(acc_id)
                if old_bal is not None and abs(new_bal - old_bal) >= 1.0:
                    account = accounts.get(acc_id) or {}
                    fire_balance_changed(
                        self._hass,
                        account_name=account.get("custom_name")
                        or account.get("name")
                        or data.get("account_name", ""),
                        old_balance=old_bal,
                        new_balance=new_bal,
                        account_key=account_key(account) if account else "",
                    )
                self._previous_balances[acc_id] = new_bal
        except Exception:
            _LOGGER.exception("Balance change event firing failed — skipping")

    @staticmethod
    def _build_stats(
        outcome: str,
        started: datetime,
        duration_ms: int,
        accounts: int,
        transactions: int,
        new: int,
        errors: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Assemble a refresh-stats dict for the status endpoint.

        ``errors`` entries are ``{"code": ..., <params>}``; the panel words
        them (``shell.err.<code>`` in its locales). Stats stored by an older
        version hold plain sentences.
        """
        finished = dt_util.now()
        return {
            "outcome": outcome,
            "accounts": accounts,
            "transactions": transactions,
            "new": new,
            "duration_ms": duration_ms,
            "started_at": started.isoformat(),
            "finished_at": finished.isoformat(),
            "errors": list(errors)[:5],  # cap payload size
        }

    # ------------------------------------------------------------------
    # OAuth state management
    # ------------------------------------------------------------------

    async def async_register_oauth_state(self, state: str) -> None:
        """Register an OAuth state token for later CSRF validation.

        The state is stored in memory only (not persisted) with a creation
        timestamp so it can be expired after ``_OAUTH_STATE_TTL`` seconds.

        The dict is bounded to ``_OAUTH_STATES_MAX`` entries to prevent an
        unbounded memory growth if authorize is called repeatedly without a
        matching callback (F5).  When the cap is reached the oldest
        ``_OAUTH_STATES_EVICT`` entries (by creation time) are evicted.
        """
        # Evict oldest entries when approaching the cap (F5)
        if len(self._oauth_states) >= _OAUTH_STATES_MAX:
            sorted_states = sorted(self._oauth_states.items(), key=lambda kv: kv[1])
            for old_key, _ in sorted_states[:_OAUTH_STATES_EVICT]:
                self._oauth_states.pop(old_key, None)
            _LOGGER.debug(
                "OAuth state dict capped — evicted %d oldest entries", _OAUTH_STATES_EVICT
            )

        now = datetime.now(UTC).isoformat()
        self._oauth_states[state] = now
        _LOGGER.debug("OAuth state registered (total: %d)", len(self._oauth_states))

    async def async_validate_oauth_state(self, state: str) -> bool:
        """Validate and consume an OAuth state token (CSRF protection).

        Uses ``secrets.compare_digest`` for timing-safe comparison to prevent
        timing-based enumeration of valid state tokens.

        All timestamp comparisons use UTC-aware datetimes.  Naive timestamps
        stored by older code versions are assumed UTC (F3).

        Returns:
            True if the state was registered, not yet consumed, and not expired.
            False otherwise (unknown state, already consumed, or TTL exceeded).
        """
        # Purge all expired states first — use UTC-aware comparison (F3)
        now = datetime.now(UTC)
        expired = []
        for s, created in self._oauth_states.items():
            try:
                created_dt = datetime.fromisoformat(created)
                if created_dt.tzinfo is None:
                    created_dt = created_dt.replace(tzinfo=UTC)
                if (now - created_dt).total_seconds() > _OAUTH_STATE_TTL:
                    expired.append(s)
            except (ValueError, TypeError):
                expired.append(s)  # Corrupt entry — evict
        for s in expired:
            del self._oauth_states[s]

        if not self._oauth_states:
            return False

        # Timing-safe search: compare against every registered state so the
        # response time does not leak whether the prefix matched.
        matched_key: str | None = None
        for registered in list(self._oauth_states.keys()):
            if secrets.compare_digest(registered, state):
                matched_key = registered
                # One-time-use: delete immediately on match
                del self._oauth_states[registered]
                break

        if matched_key is None:
            _LOGGER.warning("OAuth callback received with unknown/invalid state")
            return False

        _LOGGER.debug("OAuth state validated and consumed")
        return True

    # ------------------------------------------------------------------
    # Client factory + credential issue helpers
    # ------------------------------------------------------------------

    async def _async_get_client(self):
        """Get or create Enable Banking client with current credentials.

        ``None`` once the manager is shut down: an unloaded entry never
        rebuilds a client and never reaches the bank.
        """
        if getattr(self, "_shut_down", False):
            _LOGGER.debug("Manager shut down — no Enable Banking client")
            return None
        if self._banking_client:
            return self._banking_client

        creds = await self._credential_manager.async_get_api_credentials()
        if not creds:
            self._start_main_reauth("No Enable Banking credentials available")
            return None

        from homeassistant.helpers.aiohttp_client import async_get_clientsession

        from ..enablebanking_client import EnableBankingClient

        try:
            self._banking_client = EnableBankingClient(
                creds["application_id"],
                creds["private_key_pem"],
                session=async_get_clientsession(self._hass),
            )
        except (ValueError, TypeError) as exc:
            # R10: log class-only at ERROR, full stack trace at DEBUG only.
            _LOGGER.error(
                "Enable Banking client init failed — PEM key invalid (%s)",
                type(exc).__name__,
            )
            _LOGGER.debug(
                "Enable Banking client init exception detail",
                exc_info=True,
            )
            self._start_main_reauth("The stored Enable Banking private key is invalid")
            return None

        return self._banking_client

    async def _async_settle_auth_rejections(
        self,
        client: Any,
        errors: list[dict[str, Any]],
        *,
        auth_rejected: dict[str, Any],
        clock_skews: dict[str, int],
        banks_called: set[str],
        banks_ok: set[str],
    ) -> None:
        """Find out what a round's 401/403 answers mean and raise that notice.

        Blames a bank's consent only when nothing else explains the rejection:
        no account of that bank answered, the key was not rejected, and a wrong
        clock seen with the rejection was cleared by an accepted request.
        ``errors`` collects the coded errors for the user (``_build_stats``).
        """
        accepted: bool | None = True if banks_ok else None
        skew: int | None = None
        if not banks_ok and (clock_skews or set(auth_rejected) == banks_called):
            accepted, skew = await self._async_probe_application_key(client)
        if accepted is None and clock_skews:
            skew = max(clock_skews.values(), key=abs)
        self._update_clock_skew_issue(skew)
        if skew is not None:
            # A wrong clock gets every request rejected: neither the key nor
            # a consent is at fault. First, because the list is capped.
            errors.insert(0, {"code": "clock_skew", "seconds": abs(skew)})
        elif accepted is False:
            # Not N expired consents: one rejected application key. The
            # bank repairs' fix (subentry reconfigure) would fail on it.
            self._start_main_reauth("Enable Banking rejected the application key")
            errors.append({"code": "app_key_rejected"})
        if accepted is False:
            return
        for bank_id, valid_until in auth_rejected.items():
            if bank_id in banks_ok:
                continue  # one account only: the bank's consent just worked
            if accepted is None and bank_id in clock_skews:
                continue
            self._mark_consent_error(bank_id, valid_until)

    async def _async_probe_application_key(self, client: Any) -> tuple[bool | None, int | None]:
        """Whether Enable Banking accepts the application: (accepted, clock skew).

        Probes the ``/aspsps`` catalog once. It is served by Enable Banking,
        not by a bank, so it neither spends nor is bound by any bank's quota.
        Only a 401/403 there is a rejection; the skew is set when the local
        clock explains it. (None, None) means the probe proved nothing.
        """
        import aiohttp

        from ..enablebanking_client import ClockSkewError

        probe = getattr(client, "async_get_institutions", None)
        if probe is None:
            return None, None
        try:
            await probe("DE")
        except aiohttp.ClientResponseError as exc:
            if exc.status not in (401, 403):
                return None, None
            return False, exc.skew_seconds if isinstance(exc, ClockSkewError) else None
        except Exception:  # network trouble proves nothing
            _LOGGER.debug("Application key probe failed", exc_info=True)
            return None, None
        return True, None

    def _update_clock_skew_issue(self, skew: int | None) -> None:
        """Raise the ``clock_skew`` repair, or drop it when ``skew`` is None.

        Not persistent: the clock is often right again after a restart, and
        if not, the next refresh raises it anew.
        """
        from homeassistant.helpers import issue_registry as ir

        from ..const import DOMAIN

        try:
            if skew is None:
                ir.async_delete_issue(self._hass, DOMAIN, "clock_skew")
                return
            _LOGGER.error("Enable Banking rejects every request: local clock off by %d s", skew)
            ir.async_create_issue(
                self._hass,
                DOMAIN,
                "clock_skew",
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key="clock_skew",
                translation_placeholders={"seconds": str(abs(skew))},
            )
        except Exception:  # never break the refresh over a notice
            _LOGGER.debug("Could not update the clock_skew repair", exc_info=True)

    def _start_main_reauth(self, reason: str) -> None:
        """Start the main entry's reauth flow (no-op while one is running)."""
        _LOGGER.error("%s — starting re-authentication", reason)
        try:
            self._entry.async_start_reauth(self._hass)
        except Exception:  # never break the refresh over the flow
            _LOGGER.debug("Could not start the reauth flow", exc_info=True)
