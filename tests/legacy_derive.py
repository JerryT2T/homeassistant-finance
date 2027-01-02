"""Frozen copies of the derive hot paths before their performance rework.

Reference only: the equivalence tests in ``test_derive_perf_equivalence.py``
run synthetic ledgers through these and through the live modules and demand the
same result. Do not import from production code, do not "fix" anything here.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from custom_components.finance_dashboard import categorizer as cat_mod
from custom_components.finance_dashboard import counted as counted_mod
from custom_components.finance_dashboard import transfer_detector as td
from custom_components.finance_dashboard.account_identity import normalize_iban
from custom_components.finance_dashboard.const import (
    CATEGORY_OTHER,
    TRANSFER_AMOUNT_TOLERANCE,
    TRANSFER_TIME_WINDOW_DAYS,
)
from custom_components.finance_dashboard.life_areas import (
    INCOME_REFUND,
    TRANSFERS,
    earned_income_area,
    income_area_for,
    is_income,
    is_refund,
)
from custom_components.finance_dashboard.own_accounts import OwnAccounts
from custom_components.finance_dashboard.refund_matcher import amount_of
from custom_components.finance_dashboard.text_norm import (
    canonical_name,
    fold,
    processor_merchant_text,
)
from custom_components.finance_dashboard.tx_dates import effective_day

# ---------------------------------------------------------------------------
# transfer_detector
# ---------------------------------------------------------------------------


def _get_amount_candidates(buckets, amount, tolerance):
    target = round(amount * 100)
    tolerance_cents = round(tolerance * 100)
    candidates = []
    for bucket_key in range(target - tolerance_cents, target + tolerance_cents + 1):
        candidates.extend(buckets.get(bucket_key, []))
    return candidates


def find_transfer_pairs(transactions, accounts, config, overrides=None):  # noqa: PLR0915
    decided = overrides or {}
    tolerance = config["amount_tolerance"]
    window_days = config["time_window_days"]
    auto_confidence = config["auto_confidence"]
    account_names = td._build_account_name_set(accounts)
    own = OwnAccounts.of(accounts)
    ibans = {str(a.get("id")): normalize_iban(a.get("iban")) for a in accounts if a.get("id")}
    outgoing = []
    incoming = []
    for txn in transactions:
        amount = float(txn.get("transactionAmount", {}).get("amount", 0))
        if amount < 0:
            outgoing.append(txn)
        elif amount > 0:
            incoming.append(txn)
    incoming_by_amount = td._bucket_by_amount(incoming, tolerance)

    def best_for(out_txn, used, *, want_link):
        out_amount = abs(float(out_txn["transactionAmount"]["amount"]))
        out_date = effective_day(out_txn)
        out_account = out_txn.get("_account_id", "")
        if not out_date or not out_account:
            return None
        best = None
        for in_txn in _get_amount_candidates(incoming_by_amount, out_amount, tolerance):
            in_id = td._txn_id(in_txn)
            in_account = in_txn.get("_account_id", "")
            if in_id in used or in_account == out_account:
                continue
            in_date = effective_day(in_txn)
            if not in_date:
                continue
            date_delta = abs((out_date - in_date).days)
            if date_delta > window_days:
                continue
            confidence = td._score_pair(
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
            if td._has_evidence(out_txn, in_txn, account_names, own, ibans):
                decision = True
            else:
                decision = decided.get(td.stable_chain_id([out_txn, in_txn]))
                # rule added later: without evidence only equal cents are a question
                if decision is None and td.amount_cents(in_txn) != round(out_amount * 100):
                    continue
            if decision is False or (decision is True) != want_link:
                continue
            best = td.TransferPair(
                outgoing_txn_id=td._txn_id(out_txn),
                incoming_txn_id=in_id,
                outgoing_account_id=out_account,
                incoming_account_id=in_account,
                amount=out_amount,
                confidence=confidence,
                date_delta_days=date_delta,
            )
        return best

    pairs = []
    used_incoming: set[str] = set()
    linked_out: set[str] = set()
    for out_txn in outgoing:
        pair = best_for(out_txn, used_incoming, want_link=True)
        if pair:
            pairs.append(pair)
            used_incoming.add(pair.incoming_txn_id)
            linked_out.add(pair.outgoing_txn_id)
    unanswered = []
    for out_txn in outgoing:
        if td._txn_id(out_txn) in linked_out:
            continue
        pair = best_for(out_txn, used_incoming, want_link=False)
        if pair:
            unanswered.append(pair)
            used_incoming.add(pair.incoming_txn_id)
    return pairs, unanswered


def _find_matching_predecessor(current, out_account, pairs, visited, txn_lookup):
    for pair in pairs:
        if id(pair) in visited:
            continue
        if pair.incoming_account_id != out_account:
            continue
        if abs(pair.amount - current.amount) > TRANSFER_AMOUNT_TOLERANCE:
            continue
        in_txn = txn_lookup.get(pair.incoming_txn_id, {})
        out_txn = txn_lookup.get(current.outgoing_txn_id, {})
        in_date = effective_day(in_txn)
        out_date = effective_day(out_txn)
        if in_date and out_date:
            if abs((in_date - out_date).days) <= TRANSFER_TIME_WINDOW_DAYS:
                return pair
    return None


def _find_matching_successor(current, in_account, pairs, visited, txn_lookup):
    for pair in pairs:
        if id(pair) in visited:
            continue
        if pair.outgoing_account_id != in_account:
            continue
        if abs(pair.amount - current.amount) > TRANSFER_AMOUNT_TOLERANCE:
            continue
        in_txn = txn_lookup.get(current.incoming_txn_id, {})
        out_txn = txn_lookup.get(pair.outgoing_txn_id, {})
        in_date = effective_day(in_txn)
        out_date = effective_day(out_txn)
        if in_date and out_date:
            if abs((in_date - out_date).days) <= TRANSFER_TIME_WINDOW_DAYS:
                return pair
    return None


def resolve_chains(pairs, transactions):
    if not pairs:
        return []
    txn_lookup = {td._txn_id(t): t for t in transactions}
    visited_pairs: set[int] = set()
    chains = []
    for pair in pairs:
        if id(pair) in visited_pairs:
            continue
        chain_pairs = [pair]
        visited_pairs.add(id(pair))
        current = pair
        while True:
            out_account = txn_lookup.get(current.outgoing_txn_id, {}).get("_account_id", "")
            predecessor = _find_matching_predecessor(
                current, out_account, pairs, visited_pairs, txn_lookup
            )
            if predecessor:
                chain_pairs.insert(0, predecessor)
                visited_pairs.add(id(predecessor))
                current = predecessor
            else:
                break
        current = pair
        while True:
            in_account = txn_lookup.get(current.incoming_txn_id, {}).get("_account_id", "")
            successor = _find_matching_successor(
                current, in_account, pairs, visited_pairs, txn_lookup
            )
            if successor:
                chain_pairs.append(successor)
                visited_pairs.add(id(successor))
                current = successor
            else:
                break
        chains.append(td._build_chain(chain_pairs, txn_lookup))
    return chains


# ---------------------------------------------------------------------------
# categorizer
# ---------------------------------------------------------------------------


def kw_match(keyword: str, haystack: str) -> bool:
    """The rule itself is the live one: the comparison is about the matcher's shape."""
    return cat_mod._kw_match(keyword, haystack)


def by_keywords(categorizer, transaction: dict[str, Any]) -> str:  # noqa: PLR0911, PLR0912
    """The old ``TransactionCategorizer._by_keywords`` over ``categorizer.get_rules()``."""
    rules = categorizer.get_rules()
    text = categorizer._search_text(transaction)
    if not text:
        return CATEGORY_OTHER
    search_lower = fold(text)
    amount = float(transaction.get("transactionAmount", {}).get("amount", 0))
    if amount < 0:
        for category, keywords in cat_mod.PRIORITY_RULES:
            if any(kw_match(k, search_lower) for k in keywords):
                return category
    if amount > 0:
        for category, keywords in rules.items():
            if is_income(category) and any(kw_match(k, search_lower) for k in keywords):
                return category
        if is_refund(text):
            return INCOME_REFUND
        earned = earned_income_area(text)
        if earned and not categorizer._says_transfer(search_lower, transaction):
            return earned
    for category, keywords in rules.items():
        if is_income(category):
            continue
        for keyword in keywords:
            if kw_match(keyword, search_lower):
                return category
    if categorizer._says_transfer(search_lower, transaction):
        return TRANSFERS
    if amount < 0:
        for category, keywords in cat_mod.FALLBACK_RULES:
            if any(kw_match(k, search_lower) for k in keywords):
                return category
    if amount > 0:
        return income_area_for(text)
    return CATEGORY_OTHER


# ---------------------------------------------------------------------------
# plan_match
# ---------------------------------------------------------------------------

_TOKEN_RE = re.compile(r"[a-zäöüß]{4,}")


def position_tokens(name, persons=None):
    from custom_components.finance_dashboard.plan_match import _GENERIC

    people = {w for p in persons or [] for w in _TOKEN_RE.findall(str(p).lower())}
    words = [w for w in _TOKEN_RE.findall(name.lower()) if w not in people]
    return [w for w in words if w not in _GENERIC] or words


def best_position(tx, positions, persons=None):
    from custom_components.finance_dashboard.ownership import resolve_owner_detail
    from custom_components.finance_dashboard.plan_match import _haystack

    hay = _haystack(tx)
    scored = []
    for pos in positions:
        hits = [t for t in position_tokens(pos.name, persons) if t in hay]
        scored.append(((len(hits), sum(len(t) for t in hits)), pos))
    top = max((score for score, _pos in scored), default=(0, 0))
    ties = [pos for score, pos in scored if score == top > (0, 0)]
    # A tie goes to the owner the booking has without the plan, else to the first.
    own = resolve_owner_detail(tx)[0]
    same = [p for p in ties if resolve_owner_detail({}, p)[0] == own]
    return next(iter(same or ties), None)


# ---------------------------------------------------------------------------
# counted (PayPal mirror)
# ---------------------------------------------------------------------------


def paypal_movement(booked, pp_ids):
    from collections import defaultdict

    if not pp_ids:
        return {}
    purchases = defaultdict(list)
    credits_ = defaultdict(list)
    for tx in booked:
        if effective_day(tx) is None or str(tx.get("_account_id") or "") not in pp_ids:
            continue
        cents = round(amount_of(tx) * 100)
        if cents < 0:
            purchases[cents].append(tx)
        elif cents > 0 and counted_mod.is_funding_line(tx):
            credits_[-cents].append(tx)
    debits = sorted(
        (
            tx
            for tx in booked
            if amount_of(tx) < 0
            and effective_day(tx) is not None
            and str(tx.get("_account_id") or "") not in pp_ids
            and counted_mod.is_paypal(f"{tx.get('creditorName', '')} {tx.get('debtorName', '')}")
        ),
        key=effective_day,
    )

    def gap(day: date, line):
        days = abs((effective_day(line) - day).days)
        return days if days <= counted_mod.PAYPAL_MIRROR_DAYS else None

    out = {}
    for tx in debits:
        day, cents = effective_day(tx), round(amount_of(tx) * 100)
        funding = [c for c in credits_.get(cents, []) if gap(day, c) is not None]
        remittance = str(tx.get("remittanceInformationUnstructured") or "")
        merchant = canonical_name(processor_merchant_text(remittance))
        bought = [
            p
            for p in purchases.get(cents, [])
            if gap(day, p) is not None and counted_mod._same_merchant(merchant, p)
        ]
        if funding:
            credit = min(funding, key=lambda c: gap(day, c))
            credits_[cents].remove(credit)
            out[id(credit)] = counted_mod.MOVEMENT_TOPUP
        if bought:
            purchases[cents].remove(min(bought, key=lambda p: gap(day, p)))
        if funding or bought:
            out[id(tx)] = counted_mod.MOVEMENT_PAYPAL if bought else counted_mod.MOVEMENT_TOPUP
        elif counted_mod._PAY_LATER.search(remittance):
            out[id(tx)] = counted_mod.MOVEMENT_PAY_LATER
    return out
