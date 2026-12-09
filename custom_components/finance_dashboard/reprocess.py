"""Rebuild the processed ledger from the raw archive.

The raw archive keeps every bank response unaltered.  When the processing
(normalisation, ingest, transaction identity) changes, ``PROCESSING_VERSION``
is bumped and the ledger is replayed from it — no bank call, so this works
while the bank's rate limit is exhausted.

Replay runs archived pages through the same code a live fetch uses
(:meth:`EnableBankingClient.parse_transaction_page`, :meth:`Ledger.ingest`).
History the archive does not cover (a legacy import, months archived before
lifelong retention, a window whose snapshots were lost) is carried over from
the previous ledger, so a rebuild never shortens the history.
"""

from __future__ import annotations

from collections import Counter
from datetime import date
from typing import Any

from .data_store import Ledger, reported_from
from .enablebanking_client import EnableBankingClient
from .import_match import amount_cents
from .tx_dates import effective_date_str

WINDOW_KIND = "transactions_window"
_OPEN_END = "9999-12-31"

# Coverage per account key: one span per replayed window,
# ``{"from": "YYYY-MM-DD", "to": "YYYY-MM-DD", "truncated": bool}``.
Coverage = dict[str, list[dict[str, Any]]]


def _key_for(snap: dict[str, Any], uid_to_key: dict[str, str]) -> str | None:
    meta = snap.get("meta") or {}
    return meta.get("account_key") or uid_to_key.get(str(snap.get("account") or ""))


def replay(  # noqa: PLR0912, PLR0915
    snapshots: list[dict[str, Any]], uid_to_key: dict[str, str]
) -> tuple[dict[str, Any], Coverage, dict[str, int]]:
    """Replay archived snapshots (oldest first) into fresh ledger accounts.

    Returns ``(accounts, coverage, stats)``: ``coverage`` maps an account key
    to the span of every replayed window — from the date it is evidence for
    (:func:`reported_from`) to the day it was fetched — and whether it was
    truncated.  Only an untruncated window is evidence that a booking dated
    inside its span is gone.

    * Snapshots with a ``fetch_id`` are grouped into one fetch window; the
      closing ``transactions_window`` snapshot supplies ``truncated``.  A
      window that never closed (crash mid-fetch) counts as truncated.
    * Legacy snapshots (no meta) map their uid through ``uid_to_key`` and are
      merged page by page as truncated — absence proves nothing.
    * Snapshots whose account cannot be resolved are skipped and counted.
    """
    ledger = Ledger(None)
    coverage: Coverage = {}
    stats = {"snapshots": len(snapshots), "windows": 0, "balances": 0, "skipped": 0}

    windows: dict[str, dict[str, Any]] = {}
    events: list[tuple[str, int, str, Any]] = []  # (at, seq, kind, payload)

    for seq, snap in enumerate(snapshots):
        kind = snap.get("kind")
        if snap.get("http_status", 200) != 200 and kind != WINDOW_KIND:
            continue
        key = _key_for(snap, uid_to_key)
        if not key:
            stats["skipped"] += 1
            continue
        at = str(snap.get("fetched_at") or "")
        meta = snap.get("meta") or {}
        fetch_id = meta.get("fetch_id")

        if kind == "transactions":
            if fetch_id:
                win = windows.get(fetch_id)
                if win is None:
                    win = windows[fetch_id] = {
                        "key": key,
                        "date_from": meta.get("date_from"),
                        "date_to": max(str(meta.get("date_to") or ""), at[:10]),
                        "pages": [],
                        "truncated": True,
                    }
                    events.append((at, seq, "window", fetch_id))
                win["pages"].append(snap.get("response"))
            else:
                events.append(
                    (
                        at,
                        seq,
                        "window_inline",
                        {"key": key, "date_to": at[:10], "pages": [snap.get("response")]},
                    )
                )
        elif kind == WINDOW_KIND and fetch_id:
            win = windows.get(fetch_id)
            if win is not None:
                resp = snap.get("response") or {}
                win["truncated"] = bool(resp.get("truncated"))
                win["date_from"] = resp.get("date_from") or win["date_from"]
        elif kind == "balances":
            events.append((at, seq, "balances", {"key": key, "response": snap.get("response")}))

    events.sort(key=lambda e: (e[0], e[1]))
    for at, _seq, kind, payload in events:
        if kind == "balances":
            ledger.add_balances(
                payload["key"], EnableBankingClient.parse_balances(payload["response"]), at
            )
            stats["balances"] += 1
            continue
        if kind == "window":
            win = windows[payload]
            key, date_from, truncated = win["key"], win["date_from"], win["truncated"]
        else:
            key, date_from, truncated = payload["key"], None, True
            win = payload
        booked: list[dict[str, Any]] = []
        pending: list[dict[str, Any]] = []
        for page in win["pages"]:
            b, p, _ = EnableBankingClient.parse_transaction_page(page)
            booked.extend(b)
            pending.extend(p)
        ledger.ingest(key, booked, pending, date_from=date_from, truncated=truncated)
        stats["windows"] += 1
        start = reported_from(date_from, booked)
        if start:
            coverage.setdefault(key, []).append(
                {"from": start, "to": win.get("date_to") or _OPEN_END, "truncated": truncated}
            )

    return ledger.data["accounts"], coverage, stats


def _authoritative_spans(value: Any) -> list[tuple[str, str]]:
    """The untruncated ``(from, to)`` spans of one account's coverage.

    A plain date string is the older form "covered from this date on".
    """
    if isinstance(value, str):
        return [(value, _OPEN_END)] if value else []
    return [
        (str(s["from"]), str(s.get("to") or _OPEN_END))
        for s in value or []
        if isinstance(s, dict) and s.get("from") and not s.get("truncated")
    ]


# How far a processing change may move a booking's effective date (booking
# vs. value date, a weekend in between) and still be the same booking.
REIDENTIFY_DAYS = 7


def _same_booking_key(tx: dict[str, Any]) -> tuple[str, int | None, str]:
    """Date, amount and currency: what a re-identified booking still shares."""
    currency = str((tx.get("transactionAmount") or {}).get("currency") or "").upper()
    return effective_date_str(tx), amount_cents(tx), currency


def _days_apart(a: str, b: str) -> int | None:
    """Days between two ISO dates; 0 when either is unknown, None if unparseable."""
    if not a or not b:
        return 0
    try:
        return abs((date.fromisoformat(a[:10]) - date.fromisoformat(b[:10])).days)
    except ValueError:
        return None


def _claim_nearby(pool: dict[tuple[int, str], list[str]], key: tuple[str, int | None, str]) -> bool:
    """Claim the closest unclaimed rebuilt booking of the same amount and currency.

    A processing change can move a booking's effective date as well as its
    identity; without this, the old row and its re-identified successor would
    both be counted.
    """
    bdate, cents, currency = key
    dates = pool.get((cents, currency)) if cents is not None else None
    if not dates:
        return False
    best: tuple[int, int] | None = None
    for i, d in enumerate(dates):
        apart = _days_apart(bdate, d)
        if apart is not None and apart <= REIDENTIFY_DAYS and (best is None or apart < best[0]):
            best = (apart, i)
    if best is None:
        return False
    dates.pop(best[1])
    return True


def merge_uncovered(
    old_accounts: dict[str, Any],
    new_accounts: dict[str, Any],
    coverage: dict[str, Any],
) -> int:
    """Carry history the archive does not cover from the old ledger.

    The old ledger already applied every reversal the bank reported live, so
    an old booked row the rebuild lacks is dropped only when the archive
    speaks for its date: an untruncated window whose span contains it left
    it out (a reversal, or the same booking under a new identity).  Every
    other one is carried — the archive merely lacks its snapshot (a
    lost write, history from before the archive) — unless the rebuild holds
    a booking with the same amount and currency that no old row claims,
    dated the same or within ``REIDENTIFY_DAYS`` (an unknown date on either
    side matches), which is that row under a changed identity and date;
    exact-date matches are claimed first, then the closest date.  Imported history
    is always carried; an account the archive does not know at all is kept
    whole; balance points older than the first archived one are kept.
    Returns the number of transactions carried over.
    """
    carried = 0
    for key, old in old_accounts.items():
        old_txs = list(old.get("transactions") or [])
        old_bal = list(old.get("balances") or [])
        if key not in new_accounts:
            new_accounts[key] = {"transactions": old_txs, "balances": old_bal}
            carried += len(old_txs)
            continue
        new = new_accounts[key]
        spans = _authoritative_spans(coverage.get(key))
        ids = {t.get("_ledger_id") for t in new["transactions"]}
        old_ids = {t.get("_ledger_id") for t in old_txs}
        unclaimed = Counter(
            _same_booking_key(t)
            for t in new["transactions"]
            if t.get("_status") == "booked" and t.get("_ledger_id") not in old_ids
        )
        candidates: list[dict[str, Any]] = []
        for tx in old_txs:
            if tx.get("_status") != "booked" or tx.get("_ledger_id") in ids:
                continue
            # imported history (#121) is never rebuilt from the archive: always carried
            if not tx.get("_source"):
                bdate = effective_date_str(tx)
                if bdate and any(start <= bdate <= end for start, end in spans):
                    continue
                same = _same_booking_key(tx)
                if unclaimed[same] > 0:
                    unclaimed[same] -= 1
                    continue
            candidates.append(tx)
        # exact matches first, then a moved date: the same amount and currency
        # within REIDENTIFY_DAYS (an unknown date on either side matches)
        pool: dict[tuple[int, str], list[str]] = {}
        for bdate, cents, currency in unclaimed.elements():
            if cents is not None:
                pool.setdefault((cents, currency), []).append(bdate)
        for tx in candidates:
            if not tx.get("_source") and _claim_nearby(pool, _same_booking_key(tx)):
                continue
            new["transactions"].append(tx)
            carried += 1
        new["transactions"].sort(key=effective_date_str, reverse=True)

        first_at = min((p.get("at", "") for p in new["balances"]), default=None)
        older = [p for p in old_bal if first_at is None or p.get("at", "") < first_at]
        if older:
            new["balances"] = sorted(older + new["balances"], key=lambda p: p.get("at", ""))
    return carried
