"""Cascading transfer detection.

Detects when the same money flow cascades through multiple accounts:
  HelloFresh -39.90 from PayPal → PayPal -39.90 from DKB → top-up DKB from savings

Without detection, this single €39.90 expense counts 3x in summaries.
The detector links the money moves into a chain; none of its legs counts, the
merchant debit is the purchase (``counted.py``).

IMPORTANT: Accounts like PayPal are NOT globally marked as intermediaries.
Only individual transactions are detected as pass-through when amount and
timing match across accounts.

A link needs evidence beyond amount and date (a linked IBAN, an account or
holder name, a transfer keyword): an unrelated purchase and credit of the same
amount must not hide each other (#174). Such a pair is only offered as a
question; the answer is stored like any chain decision and links it for good.

Chain ids are derived from the member bookings, so a decision survives refresh,
reprocess and restart (#173).
"""

from __future__ import annotations

import hashlib
import logging
import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from datetime import date
from itertools import combinations, product
from typing import Any, NamedTuple

from .account_identity import normalize_iban
from .const import (
    TRANSFER_AMOUNT_TOLERANCE,
    TRANSFER_AUTO_CONFIDENCE,
    TRANSFER_REFUND_WINDOW_DAYS,
    TRANSFER_TIME_WINDOW_DAYS,
)
from .import_match import amount_cents
from .life_areas import is_refund
from .own_accounts import OwnAccounts
from .text_norm import remittance_text
from .tx_dates import effective_day

_LOGGER = logging.getLogger(__name__)

CHAIN_ID_PREFIX = "chain:"
REFUND_ID_PREFIX = "refund:"

# A giro debit that settles a credit card. Card accounts carry no IBAN, so the
# IBAN evidence never fires for them, and the issuer's creditor text often
# names neither the card account nor its institution ("LBB" for "Landesbank
# Berlin"). The purpose text then is the only evidence left.
_CARD_SETTLEMENT = re.compile(
    r"(?:kredit)?karten?abrechnung|ausgleich\s+kreditkarte|(?:visa|mastercard|amex)\b.*abrechnung",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


@dataclass
class TransferPair:
    """A matched pair of transactions across two accounts."""

    outgoing_txn_id: str
    incoming_txn_id: str
    outgoing_account_id: str
    incoming_account_id: str
    amount: float
    confidence: float
    date_delta_days: int


@dataclass
class TransferChain:
    """A chain of linked transfer pairs forming a cascade."""

    chain_id: str
    pairs: list[TransferPair] = field(default_factory=list)
    txn_ids: list[str] = field(default_factory=list)
    source_txn_id: str = ""
    destination_txn_id: str = ""
    intermediate_txn_ids: list[str] = field(default_factory=list)
    total_confidence: float = 0.0


@dataclass
class RefundPair:
    """A refund matched to its original transaction."""

    refund_id: str
    original_txn_id: str
    refund_txn_id: str
    amount: float
    creditor: str


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def _txn_id(txn: dict[str, Any]) -> str:
    """Identity of a booking; PayPal rows often have no transaction id.

    A ledger id is unique per account only, the same fingerprint can sit on two.
    """
    lid = txn.get("_ledger_id")
    if lid:
        return f"{txn.get('_account_key') or txn.get('_account_id') or ''}|{lid}"
    return str(txn.get("transactionId") or "")


def stable_chain_id(members: list[dict[str, Any]]) -> str:
    """Deterministic chain id: the same member bookings always give the same id."""
    return _chain_id_of(_txn_id(t) for t in members)


def _chain_id_of(refs: Iterable[str]) -> str:
    joined = "\n".join(sorted(refs))
    return CHAIN_ID_PREFIX + hashlib.sha256(joined.encode("utf-8")).hexdigest()[:24]


def is_stable_chain_id(chain_id: Any) -> bool:
    return isinstance(chain_id, str) and chain_id.startswith(CHAIN_ID_PREFIX)


# Longest cascade looked for (pairs), and how many similar bookings per
# direction may lie around a renamed one before only its pairs are tried.
_RENAME_MAX_PAIRS = 3
_RENAME_MAX_NEAR = 5


class _Leg(NamedTuple):
    cents: int  # absolute amount
    outgoing: bool
    day: int
    ref: str  # "<account_key>|<ledger_id>"


def renamed_decisions(
    accounts: dict[str, list[dict[str, Any]]],
    decided: Collection[str],
    renames: dict[str, str],
) -> dict[str, str]:
    """``{decided chain id: the same chain's id now}`` after bookings were renamed.

    A chain id is a hash and does not tell its members, and a rejected pair is
    not detected as a chain any more. So the bookings that can form a chain
    with a renamed one (amount and date, as the detector pairs them) are put
    together under their old ids: a hash that was decided on is that chain.

    ``accounts`` holds the ledger rows by account key, under the new ids;
    ``renames`` maps ``"<account_key>|<old id>"`` to ``"<account_key>|<new id>"``.
    """
    if not decided or not renames:
        return {}
    before: dict[str, list[str]] = defaultdict(list)
    for old_ref, new_ref in renames.items():
        before[new_ref].append(old_ref)
    legs: list[_Leg] = []
    for account, rows in accounts.items():
        for row in rows:
            cents, day = amount_cents(row), effective_day(row)
            if row.get("_status") == "booked" and row.get("_ledger_id") and cents and day:
                ref = f"{account}|{row['_ledger_id']}"
                legs.append(_Leg(abs(cents), cents < 0, day.toordinal(), ref))
    legs.sort()
    tolerance = round(TRANSFER_AMOUNT_TOLERANCE * 100)
    moved: dict[str, str] = {}
    for leg in legs:
        if leg.ref not in before:
            continue
        for pairs in range(1, _RENAME_MAX_PAIRS + 1):
            # every step of a cascade may drift once more
            reach = 2 * pairs - 1
            lo = bisect_left(legs, (leg.cents - reach * tolerance,))
            hi = bisect_left(legs, (leg.cents + reach * tolerance + 1,))
            near = [
                other
                for other in legs[lo:hi]
                if other.ref != leg.ref
                and abs(other.day - leg.day) <= reach * TRANSFER_TIME_WINDOW_DAYS
            ]
            same = [other.ref for other in near if other.outgoing == leg.outgoing]
            opposite = [other.ref for other in near if other.outgoing != leg.outgoing]
            if pairs > 1 and max(len(same), len(opposite)) > _RENAME_MAX_NEAR:
                break
            for own_side, other_side in product(
                combinations(same, pairs - 1), combinations(opposite, pairs)
            ):
                refs = (leg.ref, *own_side, *other_side)
                for old_refs in product(*((*before.get(ref, ()), ref) for ref in refs)):
                    old_id = _chain_id_of(old_refs)
                    if old_id in decided and old_refs != refs:
                        moved[old_id] = _chain_id_of(refs)
    return moved


def detect_transfer_chains(
    transactions: list[dict[str, Any]],
    accounts: list[dict[str, Any]],
    config: dict[str, Any] | None = None,
    overrides: dict[str, bool] | None = None,
) -> tuple[list[TransferChain], list[RefundPair]]:
    """Detect cascading transfers and refunds in transaction list.

    Args:
        transactions: All transactions (enriched with _account_id etc.)
        accounts: Account metadata list
        config: Optional overrides for tolerances/thresholds
        overrides: Stored chain decisions; ``True`` links a pair that has no
            evidence of its own

    Returns:
        Tuple of (chains, refunds)
    """
    cfg = _merge_config(config)

    # Only process booked transactions
    booked = [t for t in transactions if t.get("_status") == "booked"]

    # Phase A — find transfer pairs
    pairs, _open = _find_transfer_pairs(booked, accounts, cfg, overrides)
    _LOGGER.debug("Phase A: found %d transfer pairs", len(pairs))

    # Phase B — resolve cascades into chains
    chains = _resolve_chains(pairs, booked)
    _LOGGER.debug("Phase B: resolved %d chains", len(chains))

    # Phase C — detect refunds (independent of chains)
    refunds = _detect_refunds(booked, cfg)
    _LOGGER.debug("Phase C: found %d refund pairs", len(refunds))

    _LOGGER.info(
        "Transfer detection: %d chains, %d refund pairs",
        len(chains),
        len(refunds),
    )
    return chains, refunds


def transfer_questions(
    transactions: list[dict[str, Any]],
    accounts: list[dict[str, Any]],
    overrides: dict[str, bool] | None = None,
    config: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Pairs that match on amount (to the cent) and date only and nobody decided on yet.

    Each entry: ``{"id", "out", "in", "confidence"}`` with the two bookings.
    """
    booked = [t for t in transactions if t.get("_status") == "booked"]
    _pairs, unanswered = _find_transfer_pairs(booked, accounts, _merge_config(config), overrides)
    by_id = {_txn_id(t): t for t in booked}
    out: list[dict[str, Any]] = []
    for pair in unanswered:
        out_txn, in_txn = by_id[pair.outgoing_txn_id], by_id[pair.incoming_txn_id]
        out.append(
            {
                "id": stable_chain_id([out_txn, in_txn]),
                "out": out_txn,
                "in": in_txn,
                "confidence": pair.confidence,
            }
        )
    return out


def enrich_transactions(
    transactions: list[dict[str, Any]],
    chains: list[TransferChain],
    refunds: list[RefundPair],
) -> list[dict[str, Any]]:
    """Add transfer chain and refund metadata to transactions.

    Mutates the transaction dicts in place and returns the same list.
    """
    # Build lookup: txn_id → chain info
    chain_lookup: dict[str, tuple[TransferChain, str]] = {}
    for chain in chains:
        for txn_id in chain.txn_ids:
            if txn_id == chain.source_txn_id:
                role = "source"
            elif txn_id == chain.destination_txn_id:
                role = "destination"
            else:
                role = "intermediate"
            chain_lookup[txn_id] = (chain, role)

    # Build lookup: txn_id → refund info
    refund_lookup: dict[str, tuple[str, str]] = {}
    for ref in refunds:
        refund_lookup[ref.original_txn_id] = (ref.refund_id, "original")
        refund_lookup[ref.refund_txn_id] = (ref.refund_id, "refund")

    for txn in transactions:
        txn_id = _txn_id(txn)

        # Chain enrichment
        if txn_id in chain_lookup:
            chain, role = chain_lookup[txn_id]
            txn["_transfer_chain_id"] = chain.chain_id
            txn["_transfer_role"] = role
            txn["_transfer_linked_txns"] = [tid for tid in chain.txn_ids if tid != txn_id]
            txn["_transfer_confidence"] = chain.total_confidence
            txn["_transfer_confirmed"] = None  # awaiting user action
        else:
            txn["_transfer_chain_id"] = None
            txn["_transfer_role"] = None
            txn["_transfer_linked_txns"] = []
            txn["_transfer_confidence"] = None
            txn["_transfer_confirmed"] = None

        # Refund enrichment
        if txn_id in refund_lookup:
            refund_id, refund_role = refund_lookup[txn_id]
            txn["_refund_pair_id"] = refund_id
            txn["_refund_role"] = refund_role
        else:
            txn["_refund_pair_id"] = None
            txn["_refund_role"] = None

    return transactions


def get_effective_transactions(
    transactions: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Filter out every leg of a transfer chain (a chain is pure movement).

    A rejected chain (user said "no") is kept as independent transactions. This
    is the chain part of the one counting rule; views use
    :func:`counted.counted_transactions`, which applies the rest as well.
    """
    return [
        txn
        for txn in transactions
        if not txn.get("_transfer_role") or txn.get("_transfer_confirmed") is False
    ]


def apply_overrides(
    transactions: list[dict[str, Any]],
    overrides: dict[str, bool],
) -> None:
    """Apply user confirmations/rejections to chain-detected transactions.

    Args:
        transactions: Enriched transaction list
        overrides: {chain_id: True/False} from persistent storage
    """
    for txn in transactions:
        chain_id = txn.get("_transfer_chain_id")
        if chain_id and chain_id in overrides:
            txn["_transfer_confirmed"] = overrides[chain_id]


# ---------------------------------------------------------------------------
# Phase A — Pair detection
# ---------------------------------------------------------------------------


def _find_transfer_pairs(
    transactions: list[dict[str, Any]],
    accounts: list[dict[str, Any]],
    config: dict[str, Any],
    overrides: dict[str, bool] | None = None,
) -> tuple[list[TransferPair], list[TransferPair]]:
    """Find matching pairs across accounts: ``(linked, unanswered questions)``."""
    decided = overrides or {}
    tolerance = config["amount_tolerance"]
    window_days = config["time_window_days"]
    auto_confidence = config["auto_confidence"]

    # Build account name lookup for creditor/debtor matching
    account_names = _build_account_name_set(accounts)
    own = OwnAccounts.of(accounts)
    ibans = {str(a.get("id")): normalize_iban(a.get("iban")) for a in accounts if a.get("id")}

    # Separate outgoing (negative) and incoming (positive) transactions
    outgoing = []
    incoming = []
    for txn in transactions:
        amount = float(txn.get("transactionAmount", {}).get("amount", 0))
        if amount < 0:
            outgoing.append(txn)
        elif amount > 0:
            incoming.append(txn)

    # Index incoming by amount bucket, each bucket by day (#62): a recurring
    # 500 EUR transfer must not compare every month with every other month.
    tolerance_cents = round(tolerance * 100)
    incoming_by_amount = {
        key: _DayIndex(rows, effective_day)
        for key, rows in _bucket_by_amount(incoming, tolerance).items()
    }
    in_meta = {id(t): (_txn_id(t), t.get("_account_id", "")) for t in incoming}

    def best_for(
        out_txn: dict[str, Any], used: set[str], *, want_link: bool
    ) -> TransferPair | None:
        """The best partner for a debit among linkable pairs, or among open questions.

        Candidates come in the order of the old full scan (bucket key, then
        input order), only the ones outside the date window are never visited:
        the first candidate with the highest confidence still wins.
        """
        out_amount = abs(float(out_txn["transactionAmount"]["amount"]))
        out_date = effective_day(out_txn)
        out_account = out_txn.get("_account_id", "")
        if not out_date or not out_account:
            return None
        target = round(out_amount * 100)
        best: TransferPair | None = None
        for bucket_key in range(target - tolerance_cents, target + tolerance_cents + 1):
            bucket = incoming_by_amount.get(bucket_key)
            if bucket is None:
                continue
            for in_txn, in_date in bucket.within(out_date, window_days):
                in_id, in_account = in_meta[id(in_txn)]
                if in_id in used or in_account == out_account:
                    continue  # taken, or same account — not a transfer
                date_delta = abs((out_date - in_date).days)
                if date_delta > window_days:
                    continue
                confidence = _score_pair(
                    out_txn,
                    in_txn,
                    out_amount,
                    float(in_txn["transactionAmount"]["amount"]),
                    date_delta,
                    account_names,
                    tolerance,
                )
                if confidence < auto_confidence or (best and confidence <= best.confidence):
                    continue
                if _has_evidence(out_txn, in_txn, account_names, own, ibans):
                    decision = True
                else:
                    decision = decided.get(stable_chain_id([out_txn, in_txn]))
                    if decision is None and amount_cents(in_txn) != target:
                        # Nothing but a similar amount: a 2.50 fee and a 2.00
                        # deposit refund are no transfer worth a question.
                        continue
                if decision is False or (decision is True) != want_link:
                    continue
                best = TransferPair(
                    outgoing_txn_id=_txn_id(out_txn),
                    incoming_txn_id=in_id,
                    outgoing_account_id=out_account,
                    incoming_account_id=in_account,
                    amount=out_amount,
                    confidence=confidence,
                    date_delta_days=date_delta,
                )
        return best

    # Real links first: an unproven pair must not take a credit from a proven one.
    pairs: list[TransferPair] = []
    used_incoming: set[str] = set()
    linked_out: set[str] = set()
    for out_txn in outgoing:
        pair = best_for(out_txn, used_incoming, want_link=True)
        if pair:
            pairs.append(pair)
            used_incoming.add(pair.incoming_txn_id)
            linked_out.add(pair.outgoing_txn_id)
    unanswered: list[TransferPair] = []
    for out_txn in outgoing:
        if _txn_id(out_txn) in linked_out:
            continue
        pair = best_for(out_txn, used_incoming, want_link=False)
        if pair:
            unanswered.append(pair)
            used_incoming.add(pair.incoming_txn_id)
    return pairs, unanswered


def _has_evidence(
    out_txn: dict[str, Any],
    in_txn: dict[str, Any],
    account_names: set[str],
    own: OwnAccounts,
    ibans: dict[str, str],
) -> bool:
    """Something beyond amount and date says the two bookings are one transfer."""
    out_iban = ibans.get(str(out_txn.get("_account_id") or ""))
    in_iban = ibans.get(str(in_txn.get("_account_id") or ""))
    paid_to = normalize_iban((out_txn.get("creditorAccount") or {}).get("iban"))
    paid_by = normalize_iban((in_txn.get("debtorAccount") or {}).get("iban"))
    if (in_iban and paid_to == in_iban) or (out_iban and paid_by == out_iban):
        return True
    # One leg says "own account"; the other must not name somebody else.
    out_own = own.matches(out_txn) or out_txn.get("category") == "transfers"
    in_own = own.matches(in_txn) or in_txn.get("category") == "transfers"
    if (out_own or in_own) and (out_own or not out_txn.get("creditorName")) and (
        in_own or not in_txn.get("debtorName")
    ):
        return True
    out_name = _normalize(out_txn.get("_account_name", ""))
    in_name = _normalize(in_txn.get("_account_name", ""))
    creditor = _normalize(out_txn.get("creditorName", ""))
    debtor = _normalize(in_txn.get("debtorName", ""))
    out_text = _normalize(out_txn.get("remittanceInformationUnstructured", ""))
    in_text = _normalize(in_txn.get("remittanceInformationUnstructured", ""))
    if _names(in_name, creditor) or _names(in_name, out_text):
        return True
    if _names(out_name, debtor) or _names(out_name, in_text):
        return True
    # A known account name on one leg, nobody else on the other.
    out_known = any(_names(name, creditor) for name in account_names)
    in_known = any(_names(name, debtor) for name in account_names)
    if (out_known or in_known) and (out_known or not creditor) and (in_known or not debtor):
        return True
    # A card settlement into a linked card account (known, without an IBAN).
    in_account = str(in_txn.get("_account_id") or "")
    return (
        in_account in ibans
        and not ibans[in_account]
        and (not debtor or in_known or own.matches(in_txn))
        and _CARD_SETTLEMENT.search(remittance_text(out_txn)) is not None
    )


def _score_pair(
    out_txn: dict[str, Any],
    in_txn: dict[str, Any],
    out_amount: float,
    in_amount: float,
    date_delta: int,
    account_names: set[str],
    tolerance: float,
) -> float:
    """Calculate confidence score for a candidate transfer pair."""
    score = 0.0

    # Amount match
    amount_diff = abs(out_amount - in_amount)
    if amount_diff < 0.01:
        score += 0.4
    elif amount_diff <= tolerance:
        score += 0.2

    # Date proximity
    if date_delta <= 1:
        score += 0.3
    elif date_delta <= 2:
        score += 0.2
    elif date_delta <= 3:
        score += 0.1

    # Account name appears in creditor/debtor fields
    out_account_name = _normalize(out_txn.get("_account_name", ""))
    in_account_name = _normalize(in_txn.get("_account_name", ""))

    out_creditor = _normalize(out_txn.get("creditorName", ""))
    in_debtor = _normalize(in_txn.get("debtorName", ""))
    out_remittance = _normalize(out_txn.get("remittanceInformationUnstructured", ""))
    in_remittance = _normalize(in_txn.get("remittanceInformationUnstructured", ""))

    # Does the outgoing creditor reference the incoming account?
    if _names(in_account_name, out_creditor) or _names(in_account_name, out_remittance):
        score += 0.3
    # Does the incoming debtor reference the outgoing account?
    elif _names(out_account_name, in_debtor) or _names(out_account_name, in_remittance):
        score += 0.3
    # Check against known account names in the system
    elif _any_account_name_match(out_creditor, in_debtor, account_names):
        score += 0.2

    # Category is already "transfers"
    if out_txn.get("category") == "transfers":
        score += 0.1
    if in_txn.get("category") == "transfers":
        score += 0.1

    return min(score, 1.0)


# ---------------------------------------------------------------------------
# Phase B — Cascade resolution
# ---------------------------------------------------------------------------


def _resolve_chains(
    pairs: list[TransferPair],
    transactions: list[dict[str, Any]],
) -> list[TransferChain]:
    """Build transfer chains from pairs by linking cascades.

    If account B has both an incoming pair (from A) and an outgoing pair
    (to C), these are merged into a single chain A → B → C.
    """
    if not pairs:
        return []

    # Transaction lookup for account resolution
    txn_lookup = {_txn_id(t): t for t in transactions}
    day_of: dict[str, date | None] = {}

    def day(txn_id: str) -> date | None:
        if txn_id not in day_of:
            day_of[txn_id] = effective_day(txn_lookup.get(txn_id, {}))
        return day_of[txn_id]

    # Per account, the pairs by the day they touch it (#54): a walk step looks
    # at the few pairs inside the date window instead of every pair.
    delivering = _PairIndex(
        pairs, lambda p: p.incoming_account_id, lambda p: day(p.incoming_txn_id)
    )
    taking = _PairIndex(pairs, lambda p: p.outgoing_account_id, lambda p: day(p.outgoing_txn_id))

    # Find chains by following the cascade
    visited_pairs: set[int] = set()
    chains: list[TransferChain] = []

    for pair in pairs:
        pair_id = id(pair)
        if pair_id in visited_pairs:
            continue

        # Walk backward to find the start of the chain
        chain_pairs = [pair]
        visited_pairs.add(pair_id)

        # Walk backward: is there a pair that delivers to our outgoing account?
        # The outgoing txn of current pair — is it also an incoming txn of
        # another pair? That means money flowed IN before flowing OUT.
        current = pair
        while True:
            out_account = txn_lookup.get(current.outgoing_txn_id, {}).get("_account_id", "")
            predecessor = delivering.first(
                out_account, day(current.outgoing_txn_id), current.amount, visited_pairs
            )
            if predecessor:
                chain_pairs.insert(0, predecessor)
                visited_pairs.add(id(predecessor))
                current = predecessor
            else:
                break

        # Walk forward: does the destination have an outgoing pair?
        current = pair
        while True:
            in_account = txn_lookup.get(current.incoming_txn_id, {}).get("_account_id", "")
            successor = taking.first(
                in_account, day(current.incoming_txn_id), current.amount, visited_pairs
            )
            if successor:
                chain_pairs.append(successor)
                visited_pairs.add(id(successor))
                current = successor
            else:
                break

        # Build the chain
        chain = _build_chain(chain_pairs, txn_lookup)
        chains.append(chain)

    return chains


class _PairIndex:
    """Pairs by account, each account's sorted by (day, position in ``pairs``).

    :meth:`first` answers what a scan of ``pairs`` in order would: the first
    unvisited pair on that account with a similar amount whose day lies within
    ``TRANSFER_TIME_WINDOW_DAYS``. A pair without a day never matched.
    """

    def __init__(self, pairs: list[TransferPair], account_of: Any, day_of: Any) -> None:
        entries: dict[Any, list[tuple[int, int]]] = defaultdict(list)
        for index, pair in enumerate(pairs):
            day = day_of(pair)
            if day:
                entries[account_of(pair)].append((day.toordinal(), index))
        self._pairs = pairs
        self._entries = {account: sorted(rows) for account, rows in entries.items()}
        self._days = {account: [o for o, _ in rows] for account, rows in self._entries.items()}

    def first(
        self, account: Any, day: date | None, amount: float, visited: set[int]
    ) -> TransferPair | None:
        rows = self._entries.get(account)
        if not rows or not day:
            return None
        days = self._days[account]
        center = day.toordinal()
        lo = bisect_left(days, center - TRANSFER_TIME_WINDOW_DAYS)
        hi = bisect_right(days, center + TRANSFER_TIME_WINDOW_DAYS)
        best: int | None = None
        for _ordinal, index in rows[lo:hi]:
            if best is not None and index > best:
                continue
            pair = self._pairs[index]
            if id(pair) in visited or abs(pair.amount - amount) > TRANSFER_AMOUNT_TOLERANCE:
                continue
            best = index
        return None if best is None else self._pairs[best]


class _DayIndex:
    """One amount bucket, searchable by day; rows come back in input order."""

    def __init__(self, rows: list[dict[str, Any]], day_of: Any) -> None:
        dated = [(day, index) for index, row in enumerate(rows) if (day := day_of(row))]
        dated.sort(key=lambda entry: (entry[0].toordinal(), entry[1]))
        self._rows = rows
        self._dated = dated
        self._ordinals = [day.toordinal() for day, _ in dated]

    def within(self, day: date, window_days: float) -> list[tuple[dict[str, Any], date]]:
        """``(row, its day)`` of the rows within ``window_days`` of ``day``, input order."""
        center = day.toordinal()
        lo = bisect_left(self._ordinals, center - window_days)
        hi = bisect_right(self._ordinals, center + window_days)
        hits = sorted(self._dated[lo:hi], key=lambda entry: entry[1])
        return [(self._rows[index], hit_day) for hit_day, index in hits]


def _build_chain(
    chain_pairs: list[TransferPair],
    txn_lookup: dict[str, dict[str, Any]],
) -> TransferChain:
    """Build a TransferChain from an ordered list of pairs."""
    # Collect all unique transaction IDs in order
    all_txn_ids: list[str] = []
    seen: set[str] = set()
    for pair in chain_pairs:
        if pair.outgoing_txn_id not in seen:
            all_txn_ids.append(pair.outgoing_txn_id)
            seen.add(pair.outgoing_txn_id)
        if pair.incoming_txn_id not in seen:
            all_txn_ids.append(pair.incoming_txn_id)
            seen.add(pair.incoming_txn_id)

    chain_id = stable_chain_id([txn_lookup.get(tid, {"transactionId": tid}) for tid in all_txn_ids])

    # Source = first outgoing, Destination = last incoming
    source_txn_id = chain_pairs[0].outgoing_txn_id
    destination_txn_id = chain_pairs[-1].incoming_txn_id
    intermediate_txn_ids = [
        tid for tid in all_txn_ids if tid not in {source_txn_id, destination_txn_id}
    ]

    # Average confidence across all pairs
    avg_confidence = sum(p.confidence for p in chain_pairs) / len(chain_pairs)

    return TransferChain(
        chain_id=chain_id,
        pairs=chain_pairs,
        txn_ids=all_txn_ids,
        source_txn_id=source_txn_id,
        destination_txn_id=destination_txn_id,
        intermediate_txn_ids=intermediate_txn_ids,
        total_confidence=round(avg_confidence, 2),
    )


# ---------------------------------------------------------------------------
# Phase C — Refund detection
# ---------------------------------------------------------------------------


def _detect_refunds(
    transactions: list[dict[str, Any]],
    config: dict[str, Any],
) -> list[RefundPair]:
    """Detect refund pairs: same amount, same creditor, same account."""
    window_days = config["refund_window_days"]
    refunds: list[RefundPair] = []
    used: set[str] = set()

    # Group outgoing transactions by (account, creditor)
    outgoing_index: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for txn in transactions:
        amount = float(txn.get("transactionAmount", {}).get("amount", 0))
        if amount >= 0:
            continue
        account = txn.get("_account_id", "")
        creditor = _normalize(txn.get("creditorName", ""))
        if account and creditor:
            outgoing_index[(account, creditor)].append(txn)

    # Search incoming transactions for refund matches
    for txn in transactions:
        amount = float(txn.get("transactionAmount", {}).get("amount", 0))
        if amount <= 0:
            continue

        txn_id = _txn_id(txn)
        if txn_id in used:
            continue

        account = txn.get("_account_id", "")
        # For refunds, the creditor on the incoming side is who sends money back
        creditor = _normalize(txn.get("creditorName", "") or txn.get("debtorName", ""))
        if not account or not creditor:
            continue

        # Check if this looks like a refund (text contains refund keyword)
        text = _normalize(txn.get("remittanceInformationUnstructured", ""))
        creditor_text = _normalize(txn.get("creditorName", ""))
        combined = f"{text} {creditor_text}"
        if not is_refund(combined):
            continue

        in_date = effective_day(txn)
        if not in_date:
            continue

        # Find matching outgoing transaction
        candidates = outgoing_index.get((account, creditor), [])
        for orig in candidates:
            orig_id = _txn_id(orig)
            if orig_id in used:
                continue

            orig_amount = abs(float(orig["transactionAmount"]["amount"]))
            if abs(orig_amount - amount) > 0.01:
                continue

            orig_date = effective_day(orig)
            if not orig_date:
                continue

            # Refund must come AFTER the original
            delta = (in_date - orig_date).days
            if 0 <= delta <= window_days:
                refund_id = REFUND_ID_PREFIX + stable_chain_id([orig, txn])[len(CHAIN_ID_PREFIX) :]
                refunds.append(
                    RefundPair(
                        refund_id=refund_id,
                        original_txn_id=orig_id,
                        refund_txn_id=txn_id,
                        amount=amount,
                        creditor=creditor,
                    )
                )
                used.add(txn_id)
                used.add(orig_id)
                break

    return refunds


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _merge_config(
    config: dict[str, Any] | None,
) -> dict[str, Any]:
    """Merge user config with defaults."""
    defaults = {
        "amount_tolerance": TRANSFER_AMOUNT_TOLERANCE,
        "time_window_days": TRANSFER_TIME_WINDOW_DAYS,
        "refund_window_days": TRANSFER_REFUND_WINDOW_DAYS,
        "auto_confidence": TRANSFER_AUTO_CONFIDENCE,
    }
    if config:
        defaults.update(config)
    return defaults


def _normalize(text: str) -> str:
    """Normalize text for comparison."""
    if not text:
        return ""
    return " ".join(text.lower().strip().split())


def _build_account_name_set(
    accounts: list[dict[str, Any]],
) -> set[str]:
    """Build a set of normalized account names and institution names."""
    names: set[str] = set()
    for acc in accounts:
        for key in ("name", "custom_name", "institution"):
            val = acc.get(key, "")
            if val:
                normalized = _normalize(val)
                if len(normalized) >= 3:  # Skip very short names
                    names.add(normalized)
    return names


def _names(name: str, text: str) -> bool:
    """``text`` contains ``name`` as whole words: "ING" is not in "Leasing"."""
    if not name or not text:
        return False
    return re.search(rf"(?<![a-z0-9äöüß]){re.escape(name)}(?![a-z0-9äöüß])", text) is not None


def _any_account_name_match(
    creditor: str,
    debtor: str,
    account_names: set[str],
) -> bool:
    """Check if creditor or debtor contains any known account name."""
    return any(_names(name, creditor) or _names(name, debtor) for name in account_names)


def _bucket_by_amount(
    transactions: list[dict[str, Any]],
    tolerance: float,
) -> dict[int, list[dict[str, Any]]]:
    """Index transactions by rounded amount for fast lookup."""
    buckets: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for txn in transactions:
        amount = abs(float(txn.get("transactionAmount", {}).get("amount", 0)))
        # Use integer cents as bucket key
        bucket = round(amount * 100)
        buckets[bucket].append(txn)
    return buckets
