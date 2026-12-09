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
  canonical name (``text_norm.canonical_name``: umlauts transliterated,
  punctuation and legal forms dropped) contains the other ("REWE" /
  "REWE Markt GmbH", "Bäckerei Müller" / "BAECKEREI MUELLER");
* a counterparty missing on either side: the same day, since then only date
  and amount tell the bookings apart.

Matching is one-to-one and maximum: a ledger row covers one imported row, so
two genuine identical payments a day apart are not both swallowed, and the
pairing does not depend on the order the rows are listed in.  That holds across the
two places too: a bank row the preview matched to a ``duplicate`` file row
(never stored) is kept in the batch's ``covers`` and the ledger does not match
it to another imported row.  Pure module.
"""

from __future__ import annotations

import unicodedata
from datetime import date, timedelta
from typing import Any

from .text_norm import canonical_name, counterparty_name

IMPORT_MATCH_DAYS = 2


def norm_party(value: Any) -> str:
    """Counterparty key, spelling-independent (``text_norm.canonical_name``).

    Case, whitespace, punctuation, umlaut transliteration ("Müller" /
    "MUELLER"), decomposed accents and legal forms do not tell two bookings
    apart; the containment check in :func:`same_booking` runs on these keys.
    NFC first, so a decomposed "u" + diaeresis (PDF text) folds like "ü".
    """
    return canonical_name(unicodedata.normalize("NFC", str(value or "")))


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

    Both lists hold ``(day, party)`` of bookings with the same amount.  The
    result is a maximum one-to-one matching: as many items as possible are
    covered, whatever order the lists come in (a newest-first statement must
    not leave one of two equal card payments unmatched).  Nearer days win:
    pairs are found on the exact day first, then one day off, then two, each
    stage only adding pairs, so a file row on the exact day gets the ledger
    row even when a row a day off is listed before it.
    """
    item_keys = [(day, norm_party(p)) for day, p in items]
    cand_keys = [(day, norm_party(p)) for day, p in candidates]
    by_day: dict[date, list[int]] = {}
    for c, (day, _party) in enumerate(cand_keys):
        by_day.setdefault(day, []).append(c)
    # every possible pair, each item's candidates nearest day first
    edges: list[list[tuple[int, date, str, int]]] = []
    for day, party in item_keys:
        found = []
        for gap in range(-IMPORT_MATCH_DAYS, IMPORT_MATCH_DAYS + 1):
            c_day = day + timedelta(days=gap)
            for c in by_day.get(c_day, ()):
                if same_booking(c_day, cand_keys[c][1], day, party):
                    found.append((abs(gap), c_day, cand_keys[c][1], c))
        edges.append(sorted(found))
    order = sorted(range(len(items)), key=lambda i: (item_keys[i][0], item_keys[i][1], i))
    item_of: dict[int, int] = {}
    cand_of: dict[int, int] = {}
    for stage in range(IMPORT_MATCH_DAYS + 1):
        adj = [[e[3] for e in found if e[0] <= stage] for found in edges]
        for root in order:
            if root not in cand_of and adj[root]:
                _augment(root, adj, item_of, cand_of)
    return {i: cand_of[i] for i in sorted(cand_of)}


def _augment(
    root: int, adj: list[list[int]], item_of: dict[int, int], cand_of: dict[int, int]
) -> bool:
    """Grow the matching by one along an augmenting path from *root* (iterative)."""
    parent: dict[int, int] = {}
    seen: set[int] = set()
    stack = [root]
    pos = {root: 0}
    while stack:
        item = stack[-1]
        if pos[item] >= len(adj[item]):
            stack.pop()
            continue
        cand = adj[item][pos[item]]
        pos[item] += 1
        if cand in seen:
            continue
        seen.add(cand)
        parent[cand] = item
        holder = item_of.get(cand)
        if holder is not None:
            stack.append(holder)
            pos[holder] = 0
            continue
        # free candidate: flip the path back to the root
        while True:
            item = parent[cand]
            previous = cand_of.get(item)
            item_of[cand] = item
            cand_of[item] = cand
            if item == root:
                return True
            cand = previous  # type: ignore[assignment]
    return False
