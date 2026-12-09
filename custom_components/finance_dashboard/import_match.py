"""The one rule that says an imported booking and a ledger booking are the same.

Two places ask it and must answer alike (#121):

* the import preview (``history_import.classify_rows``): a file row the
  ledger already holds is a ``duplicate`` and is not imported;
* the ledger (``data_store._covered_imports``): an imported row a bank row
  covers is dropped, the bank wins.

With two rules a row the preview let through as ``new`` could later be
dropped by the ledger (or the other way round, counted twice until then).

Same booking means: equal amount in cents, and

* both counterparties known: dates at most ``IMPORT_MATCH_DAYS`` apart (a
  card payment's booking day and the statement's day differ) and one
  normalised name contains the other ("REWE" / "REWE Markt GmbH");
* a counterparty missing on either side: the same day, since then only date
  and amount tell the bookings apart.

Matching is one-to-one: a ledger row covers one imported row, so two genuine
identical payments a day apart are not both swallowed.  That holds across the
two places too: a bank row the preview matched to a ``duplicate`` file row
(never stored) is kept in the batch's ``covers`` and the ledger does not match
it to another imported row.  Pure module.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from .text_norm import counterparty_name

IMPORT_MATCH_DAYS = 2


def norm_party(value: Any) -> str:
    """Counterparty compared case- and whitespace-insensitively."""
    return " ".join(str(value or "").lower().split())


def tx_party(tx: dict[str, Any]) -> str:
    """The normalised counterparty of a bank-shaped ledger booking.

    Read by sign (``text_norm.counterparty_name``): the creditor of a debit,
    the debtor of a credit.  Many banks put the account holder into a
    credit's ``creditorName``; reading that would name a salary after the
    holder while the file row names the employer, and the two never match.
    """
    return norm_party(counterparty_name(tx))


def amount_cents(tx: dict[str, Any]) -> int | None:
    """The booking's amount in cents, None when it has none."""
    try:
        return round(float((tx.get("transactionAmount") or {}).get("amount")) * 100)
    except (TypeError, ValueError):
        return None


def same_booking(day_a: date, party_a: str, day_b: date, party_b: str) -> bool:
    """Whether two bookings of equal amount are one (parties already normalised)."""
    gap = abs((day_a - day_b).days)
    if not party_a or not party_b:
        return gap == 0
    if gap > IMPORT_MATCH_DAYS:
        return False
    return party_a == party_b or party_a in party_b or party_b in party_a


def match_one_to_one(items: list[tuple[date, str]], candidates: list[tuple[date, str]]) -> set[int]:
    """Indices of *items* that one of *candidates* covers, each candidate used once."""
    return set(match_pairs(items, candidates))


def match_pairs(
    items: list[tuple[date, str]], candidates: list[tuple[date, str]]
) -> dict[int, int]:
    """``{item index: candidate index}`` of the covered *items*, each candidate used once.

    Both lists hold ``(day, party)`` of bookings with the same amount.  Pairs
    are taken nearest day first over the whole group, so a file row on the
    exact day gets the ledger row even when a row a day off is listed before it.
    """
    by_day: dict[date, list[int]] = {}
    for idx, (day, _party) in enumerate(candidates):
        by_day.setdefault(day, []).append(idx)
    parties = [norm_party(p) for _d, p in candidates]
    used: set[int] = set()
    matched: dict[int, int] = {}
    item_parties = [norm_party(p) for _d, p in items]
    for gap in range(IMPORT_MATCH_DAYS + 1):
        step = timedelta(days=gap)
        for idx, (day, _party) in enumerate(items):
            if idx in matched:
                continue
            party = item_parties[idx]
            for c_day in (day - step, day + step) if gap else (day,):
                hit = next(
                    (
                        c
                        for c in by_day.get(c_day, ())
                        if c not in used and same_booking(c_day, parties[c], day, party)
                    ),
                    None,
                )
                if hit is not None:
                    used.add(hit)
                    matched[idx] = hit
                    break
    return matched
