"""Per-bank fetch budget.

The 4/day cap belongs to the *bank* (ASPSP) and, under PSD2 RTS Art. 36(5)(b),
applies only to requests made while the user is NOT in session.  So:

* **Background** calls (no PSU headers) are counted per account per local
  day (the household's "today"; a UTC day showed yesterday's 06:30 call as
  "today" until 01:00/02:00 local time).
  The scheduled daily refresh may use at most ``scheduled_share`` of the
  ``limit``, counted on its own: an earlier button press or service call
  does not cancel it, only the bank's whole ``limit`` does.  Any other
  background call may use the whole limit.
* **Attended** calls (PSU headers present) are never capped and never gated on
  a block.  They are only debounced: a second attended refresh of the same
  bank within ``debounce_seconds`` is ignored.
* A 429 blocks *that bank's background access* until ``blocked_until``; other
  banks are unaffected.  A later 429 never shortens a running block: the
  bank refusing again is no reason to try sooner.

Pure logic with injectable time, persisted via ``to_dict``/``from_dict``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

from .const import (
    ATTENDED_DEBOUNCE_SECONDS,
    ENABLEBANKING_RATE_LIMIT_DAILY,
    RATE_LIMIT_ATTENDED_BACKOFF_MINUTES,
    RATE_LIMIT_BACKOFF_HOURS,
    SCHEDULED_BACKGROUND_SHARE,
)
from .tx_dates import parse_utc


@dataclass(frozen=True)
class Decision:
    """Outcome of a gate check."""

    allowed: bool
    reason: str = "ok"  # ok | blocked | budget_exhausted | scheduled_done | debounced


def _utc(now: datetime | None) -> datetime:
    now = now or datetime.now(UTC)
    return now if now.tzinfo else now.replace(tzinfo=UTC)


class FetchBudget:
    """Budget + health state for every linked bank."""

    def __init__(
        self,
        limit: int = ENABLEBANKING_RATE_LIMIT_DAILY,
        scheduled_share: int = SCHEDULED_BACKGROUND_SHARE,
        debounce_seconds: int = ATTENDED_DEBOUNCE_SECONDS,
        tz: tzinfo = UTC,
    ) -> None:
        self.limit = limit
        self.tz = tz
        self.scheduled_share = scheduled_share
        self.debounce_seconds = debounce_seconds
        self._banks: dict[str, dict[str, Any]] = {}

    # -- state -------------------------------------------------------------

    def _bank(self, bank_id: str) -> dict[str, Any]:
        return self._banks.setdefault(
            bank_id,
            {
                "used": {},
                "blocked_until": None,
                "last_success": None,
                "last_error": None,
                # {account key: error}; "" holds what concerns the whole bank.
                "errors": {},
                "last_attended_at": None,
            },
        )

    def to_dict(self) -> dict[str, Any]:
        return {k: dict(v) for k, v in self._banks.items()}

    def load(self, data: Any) -> None:
        self._banks = {}
        if not isinstance(data, dict):
            return
        for bank_id, state in data.items():
            if isinstance(state, dict):
                bank = self._banks[bank_id] = {**self._bank(bank_id), **state}
                # State of an older version knew only one error per bank.
                if bank["last_error"] and not bank["errors"]:
                    bank["errors"] = {"": bank["last_error"]}

    # -- queries -----------------------------------------------------------

    def _day(self, now: datetime) -> str:
        return now.astimezone(self.tz).strftime("%Y-%m-%d")

    def used_today(self, bank_id: str, now: datetime | None = None) -> int:
        """Background calls today for the busiest account of the bank."""
        now = _utc(now)
        day = self._day(now)
        counts = [
            int(rec.get("count", 0))
            for rec in self._bank(bank_id)["used"].values()
            if rec.get("day") == day
        ]
        return max(counts, default=0)

    def scheduled_today(self, bank_id: str, now: datetime | None = None) -> int:
        """Scheduled background calls today for the busiest account of the bank."""
        now = _utc(now)
        day = self._day(now)
        counts = [
            int(rec.get("scheduled", 0))
            for rec in self._bank(bank_id)["used"].values()
            if rec.get("day") == day
        ]
        return max(counts, default=0)

    def blocked_until(self, bank_id: str, now: datetime | None = None) -> datetime | None:
        until = parse_utc(self._bank(bank_id)["blocked_until"])
        return until if until and _utc(now) < until else None

    def decide(
        self,
        bank_id: str,
        *,
        attended: bool,
        scheduled: bool = False,
        now: datetime | None = None,
    ) -> Decision:
        """May a fetch of this bank start now?"""
        now = _utc(now)
        if attended:
            last = parse_utc(self._bank(bank_id)["last_attended_at"])
            if last and (now - last).total_seconds() < self.debounce_seconds:
                return Decision(False, "debounced")
            return Decision(True)
        if self.blocked_until(bank_id, now):
            return Decision(False, "blocked")
        if self.used_today(bank_id, now) >= self.limit:
            return Decision(False, "budget_exhausted")
        if scheduled and self.scheduled_today(bank_id, now) >= min(
            self.scheduled_share, self.limit
        ):
            return Decision(False, "scheduled_done")
        return Decision(True)

    # -- recording ---------------------------------------------------------

    def record_attempt(
        self,
        bank_id: str,
        account_key: str,
        *,
        attended: bool,
        scheduled: bool = False,
        now: datetime | None = None,
    ) -> None:
        """Count one fetch round of one account (background only counts).

        A scheduled round is counted twice over: in the bank's daily total and
        in its own share, so the share is spent only by the scheduled fetch.
        """
        now = _utc(now)
        bank = self._bank(bank_id)
        if attended:
            bank["last_attended_at"] = now.isoformat()
            return
        rec = bank["used"].get(account_key)
        day = self._day(now)
        if not rec or rec.get("day") != day:
            rec = {"day": day, "count": 0}
        rec["count"] += 1
        if scheduled:
            rec["scheduled"] = int(rec.get("scheduled", 0)) + 1
        bank["used"][account_key] = rec

    def restore_attended(self, bank_id: str, at: str | None) -> None:
        """Put back the attended stamp of before a fetch that was cut off.

        The debounce catches a double click, not the retry after an abort.
        """
        self._bank(bank_id)["last_attended_at"] = at

    def last_attended_at(self, bank_id: str) -> str | None:
        return self._bank(bank_id)["last_attended_at"]

    def record_success(
        self, bank_id: str, now: datetime | None = None, *, account_key: str = ""
    ) -> None:
        """One account answered: clears its own and the bank-wide error only.

        A sibling account's error stays until that account answers itself.
        """
        bank = self._bank(bank_id)
        bank["last_success"] = _utc(now).isoformat()
        bank["errors"].pop("", None)
        bank["errors"].pop(account_key, None)
        self._sync_error(bank)

    def record_error(self, bank_id: str, error: str, account_key: str = "") -> None:
        """Keep one account's error, or the whole bank's (no ``account_key``).

        An account is asked only once nothing bank-wide stood in the way, so
        its error replaces an older bank-wide one (expired consent, 429).
        """
        # Class-level text only — never bank payloads.
        bank = self._bank(bank_id)
        if account_key:
            bank["errors"].pop("", None)
        bank["errors"][account_key] = error[:160]
        self._sync_error(bank)

    def prune_errors(self, bank_id: str, account_keys: set[str]) -> None:
        """Drop errors of accounts the bank no longer has: nothing would clear them."""
        bank = self._bank(bank_id)
        bank["errors"] = {k: v for k, v in bank["errors"].items() if not k or k in account_keys}
        self._sync_error(bank)

    @staticmethod
    def _sync_error(bank: dict[str, Any]) -> None:
        errors = bank["errors"]
        bank["last_error"] = errors.get("") or next(iter(errors.values()), None)

    def block(
        self,
        bank_id: str,
        *,
        retry_after_seconds: int | None = None,
        attended: bool = False,
        now: datetime | None = None,
    ) -> datetime:
        """Back off one bank after HTTP 429; honours Retry-After.

        Returns the effective deadline: a block still running is only ever
        extended.  An attended 429 (15 min) or a short Retry-After must not
        cut a 6 h background back-off short.
        """
        now = _utc(now)
        if retry_after_seconds is not None:
            until = now + timedelta(seconds=retry_after_seconds)
        elif attended:
            until = now + timedelta(minutes=RATE_LIMIT_ATTENDED_BACKOFF_MINUTES)
        else:
            until = now + timedelta(hours=RATE_LIMIT_BACKOFF_HOURS)
        current = self.blocked_until(bank_id, now)
        if current is not None and current > until:
            until = current
        bank = self._bank(bank_id)
        bank["blocked_until"] = until.isoformat()
        return until

    def status(
        self,
        bank_id: str,
        *,
        consent_valid_until: str | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Entity-facing status of one bank."""
        bank = self._bank(bank_id)
        blocked = self.blocked_until(bank_id, now)
        return {
            "bank_id": bank_id,
            "budget_used_today": self.used_today(bank_id, now),
            "budget_limit": self.limit,
            "blocked_until": blocked.isoformat() if blocked else None,
            "last_success": bank["last_success"],
            "last_error": bank["last_error"],
            # Attended fetches are uncapped and so absent from the budget count;
            # this keeps them visible next to it.
            "last_attended_at": bank["last_attended_at"],
            "consent_valid_until": consent_valid_until,
        }
