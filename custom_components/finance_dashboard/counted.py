"""The one rule for what counts as income or spending.

Every view (monthly summary, plan vs actual, home, household summary, notify,
contracts, wizards) reads the same list from here, so the same period shows the
same total everywhere. What is left out is *movement*:

- **Transfer chains**: every leg of a chain is money moving between own
  accounts, however many accounts it crosses. The purchase behind a cascade
  (savings -> bank -> PayPal -> shop) is the merchant debit on the last
  account, which is no chain member and counts once. A chain the user rejected
  is ordinary bookings again.
- **Own-account transfers**: bookings categorised ``transfers``, linked or not.
- **PayPal mirror**: with a PayPal account linked, its lines name the real
  merchant and are the counted side. The bank debit that funds such a line, a
  top-up with its funding credit and a pay-later instalment are movement.
  Without a counterpart (PayPal not linked, or no such line) the debit is the
  only trace of the purchase and counts. A pending debit pairs too, so it is
  not announced as still to come; a booked debit pairs only with a booked line,
  or it would leave the totals before its line enters them. A pair the user
  rejected is ordinary bookings again.

Only booked lines with a date count; ``include_pending`` keeps pending ones for
views that show what is still to come.

Refunds are netted by :func:`net_counted`, again the same for every view: the
expense shrinks and keeps its date, category and owner; a credit without a
matched expense falls back to the merchant's own category. Pure functions; no
I/O, no clock.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from datetime import date
from functools import partial
from typing import Any, NamedTuple

from .life_areas import (
    INCOME_REFUND,
    OTHER,
    TRANSFERS,
    is_income,
    is_refund,
    is_spending,
)
from .merchants import merchant_key
from .refund_matcher import amount_of, net_refunds, ref_id
from .text_norm import canonical_name, processor_merchant_text
from .tx_dates import effective_day

MOVEMENT_CHAIN = "transfer_chain"
MOVEMENT_OWN = "own_transfer"
MOVEMENT_PAYPAL = "paypal_mirror"
MOVEMENT_TOPUP = "paypal_topup"
MOVEMENT_PAY_LATER = "paypal_pay_later"

PAYPAL_MIRROR_DAYS = 5
_PAY_LATER = re.compile(
    r"pay\s*later|paylater|pay\s*in\s*(3|30)|später\s*bezahlen|spaeter\s*bezahlen"
    r"|in\s*3\s*raten|ratenzahlung|ratenkauf",
    re.IGNORECASE,
)


def is_spending_area(category: str | None) -> bool:
    return category != OTHER and is_spending(category)


def is_paypal(text: str) -> bool:
    return "paypal" in text.lower()


def paypal_account_ids(accounts: list[dict[str, Any]]) -> set[str]:
    """Uids of linked accounts that are PayPal accounts."""
    return {
        str(a.get("id"))
        for a in accounts or []
        if a.get("id") and is_paypal(f"{a.get('institution', '')} {a.get('name', '')}")
    }


def _same_merchant(merchant: str, line: dict[str, Any]) -> bool:
    """The bank debit names no merchant, or the PayPal line's payee shares a word with it."""
    if not merchant:
        return True
    payee = canonical_name(str(line.get("creditorName") or line.get("debtorName") or ""))
    return not payee or bool(set(merchant.split()) & set(payee.split()))


def is_funding_line(tx: dict[str, Any]) -> bool:
    """A credit on PayPal that can be a top-up: a merchant's refund cannot."""
    category = tx.get("category")
    text = str(tx.get("remittanceInformationUnstructured") or "")
    return category != INCOME_REFUND and not is_spending_area(category) and not is_refund(text)


class _Lines:
    """PayPal lines of one cent amount, sorted by day; each pairs at most once (#63).

    :meth:`take` answers what ``min`` over the old full list did: among the
    unconsumed lines within ``PAYPAL_MIRROR_DAYS`` that ``accept`` takes, the one
    with the smallest gap, on a tie the one that came first in the ledger.
    """

    __slots__ = ("_days", "_entries", "_used")

    def __init__(self) -> None:
        self._entries: list[tuple[int, int, dict[str, Any]]] = []
        self._days: list[int] = []
        self._used: set[int] = set()

    def add(self, day: date, position: int, tx: dict[str, Any]) -> None:
        self._entries.append((day.toordinal(), position, tx))

    def seal(self) -> None:
        self._entries.sort(key=lambda entry: (entry[0], entry[1]))
        self._days = [entry[0] for entry in self._entries]

    def take(self, day: date, accept: Any = None) -> dict[str, Any] | None:
        center = day.toordinal()
        lo = bisect_left(self._days, center - PAYPAL_MIRROR_DAYS)
        hi = bisect_right(self._days, center + PAYPAL_MIRROR_DAYS)
        best: tuple[int, int] | None = None
        best_tx: dict[str, Any] | None = None
        for ordinal, position, tx in self._entries[lo:hi]:
            key = (abs(ordinal - center), position)
            if position in self._used or (best is not None and key >= best):
                continue
            if accept is not None and not accept(tx):
                continue
            best, best_tx = key, tx
        if best is not None:
            self._used.add(best[1])
        return best_tx


def _is_booked(tx: dict[str, Any]) -> bool:
    return tx.get("_status", "booked") == "booked"


class PaypalMatch(NamedTuple):
    """One bank debit to PayPal with the PayPal lines found for it."""

    debit: dict[str, Any]
    purchase: dict[str, Any] | None
    funding: dict[str, Any] | None
    rejected: bool
    # a booked debit whose only PayPal line is still pending: the debit counts,
    # that line is the same spend and must not show up as one to come
    twin: dict[str, Any] | None = None


def _accepts(booked_only: bool, merchant: str, line: dict[str, Any]) -> bool:
    return (not booked_only or _is_booked(line)) and _same_merchant(merchant, line)


def _debit_merchant(tx: dict[str, Any]) -> str:
    """The merchant a debit to PayPal names in its remittance, if any."""
    remittance = str(tx.get("remittanceInformationUnstructured") or "")
    return canonical_name(processor_merchant_text(remittance))


def _paypal_matches(transactions: list[dict[str, Any]], pp_ids: set[str]) -> list[PaypalMatch]:
    """Every bank debit to PayPal with its PayPal lines.

    Each PayPal line pairs with one debit (same amount, within
    ``PAYPAL_MIRROR_DAYS``), so a second equal purchase is not swallowed by the
    first debit. Booked debits choose first and take booked lines only; a
    pending one may take either. A debit the user said is no mirror comes last:
    it is matched to show what it was paired with and takes no line from
    another debit.
    """
    if not pp_ids:
        return []
    purchases: dict[int, _Lines] = defaultdict(_Lines)
    credits_: dict[int, _Lines] = defaultdict(_Lines)
    debits: list[tuple[bool, bool, date, dict[str, Any]]] = []
    for position, tx in enumerate(transactions):
        day = effective_day(tx)
        if day is None:
            continue
        if str(tx.get("_account_id") or "") in pp_ids:
            cents = round(amount_of(tx) * 100)
            if cents < 0:
                purchases[cents].add(day, position, tx)
            elif cents > 0 and is_funding_line(tx):
                credits_[-cents].add(day, position, tx)
        elif amount_of(tx) < 0 and is_paypal(
            f"{tx.get('creditorName', '')} {tx.get('debtorName', '')}"
        ):
            rejected = tx.get("_paypal_link_rejected") is True
            debits.append((rejected, not _is_booked(tx), day, tx))
    for lines in (*purchases.values(), *credits_.values()):
        lines.seal()
    debits.sort(key=lambda entry: entry[:3])  # stable: equal days keep the ledger order

    out: list[PaypalMatch] = []
    for rejected, pending, day, tx in debits:
        cents = round(amount_of(tx) * 100)
        credit = (
            credits_[cents].take(day, None if pending else _is_booked)
            if cents in credits_
            else None
        )
        bought = (
            purchases[cents].take(day, partial(_accepts, not pending, _debit_merchant(tx)))
            if cents in purchases
            else None
        )
        twin = None
        if not pending and not rejected and bought is None and credit is None and cents in purchases:
            twin = purchases[cents].take(day, partial(_accepts, False, _debit_merchant(tx)))
        out.append(PaypalMatch(tx, bought, credit, rejected, twin))
    return out


def _paypal_movement(transactions: list[dict[str, Any]], pp_ids: set[str]) -> dict[int, str]:
    """``id(tx)`` -> reason for the lines that only move money to PayPal.

    A rejected pair counts both its bookings; its funding credit stays the
    user's own money moved to PayPal and is never income.
    """
    out: dict[int, str] = {}
    for tx, bought, credit, rejected, twin in _paypal_matches(transactions, pp_ids):
        if credit is not None:
            out[id(credit)] = MOVEMENT_TOPUP
        if twin is not None:
            out[id(twin)] = MOVEMENT_PAYPAL
        if rejected:
            continue
        if credit is not None or bought is not None:
            out[id(tx)] = MOVEMENT_PAYPAL if bought is not None else MOVEMENT_TOPUP
        elif _PAY_LATER.search(str(tx.get("remittanceInformationUnstructured") or "")):
            # repays purchases already counted on the PayPal account
            out[id(tx)] = MOVEMENT_PAY_LATER
    return out


def movement_reasons(
    transactions: list[dict[str, Any]], accounts: list[dict[str, Any]]
) -> dict[int, str]:
    """``id(tx)`` -> why a booking does not count (absent: it counts)."""
    out = _paypal_movement(transactions, paypal_account_ids(accounts))
    for tx in transactions:
        if tx.get("_transfer_chain_id") and tx.get("_transfer_confirmed") is not False:
            out[id(tx)] = MOVEMENT_CHAIN
        elif str(tx.get("category") or "") == TRANSFERS:
            out[id(tx)] = MOVEMENT_OWN
    return out


def paypal_mirrors(
    transactions: list[dict[str, Any]], accounts: list[dict[str, Any]]
) -> list[PaypalMatch]:
    """The PayPal pairs behind ``MOVEMENT_PAYPAL``, and the debits the user took out of one."""
    reasons = movement_reasons(transactions, accounts)
    return [
        m
        for m in _paypal_matches(transactions, paypal_account_ids(accounts))
        if m.rejected or reasons.get(id(m.debit)) == MOVEMENT_PAYPAL
    ]


def counted_transactions(
    transactions: list[dict[str, Any]],
    accounts: list[dict[str, Any]],
    *,
    include_pending: bool = False,
) -> list[dict[str, Any]]:
    """Dated transactions that are real income or spending (see module doc)."""
    movement = movement_reasons(transactions, accounts)
    return [
        tx
        for tx in transactions
        if id(tx) not in movement
        and effective_day(tx) is not None
        and (include_pending or tx.get("_status", "booked") == "booked")
    ]


def _detector_allocations(counted: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    """Refund pairs of the transfer detector, in the shape of the refund matcher's."""
    originals = {
        t.get("_refund_pair_id"): t for t in counted if t.get("_refund_role") == "original"
    }
    out: dict[str, dict[str, float]] = {}
    for t in counted:
        if t.get("_refund_role") != "refund":
            continue
        original = originals.get(t.get("_refund_pair_id"))
        rid, eid = ref_id(t), ref_id(original) if original else ""
        if rid and eid:
            out[rid] = {eid: amount_of(t)}
    return out


def _merged_allocations(
    counted: list[dict[str, Any]], allocations: dict[str, dict[str, float]] | None
) -> dict[str, dict[str, float]]:
    """``{refund: {expense: amount}}``: the matcher's, over the detector's own pairs."""
    return {**_detector_allocations(counted), **(allocations or {})}


def refund_flows(
    counted: list[dict[str, Any]], allocations: dict[str, dict[str, float]] | None = None
) -> list[tuple[dict[str, Any], dict[str, Any], float]]:
    """``(expense, refund, amount)`` of every refund part :func:`net_counted` nets.

    Netting says what was spent in the end; this says where the money went: a
    refund may land on another account than the bill it repays, which the
    settlement has to know. ``counted`` are the bookings *before* netting. Only
    parts whose both bookings count, and never more than the expense or the
    refund holds.
    """
    by_id = {rid: t for t in counted if (rid := ref_id(t))}
    open_c = {rid: abs(round(amount_of(t) * 100)) for rid, t in by_id.items()}
    out: list[tuple[dict[str, Any], dict[str, Any], float]] = []
    for rid, parts in _merged_allocations(counted, allocations).items():
        refund = by_id.get(rid)
        if refund is None or amount_of(refund) <= 0:
            continue
        for eid, amount in parts.items():
            expense = by_id.get(eid)
            if expense is None or amount_of(expense) >= 0:
                continue
            cents = min(round(float(amount) * 100), open_c[rid], open_c[eid])
            if cents <= 0:
                continue
            open_c[rid] -= cents
            open_c[eid] -= cents
            out.append((expense, refund, cents / 100))
    return out


def _merchant_categories(counted: list[dict[str, Any]]) -> dict[str, str]:
    """The category a merchant's debits mostly carry."""
    seen: dict[str, Counter[str]] = defaultdict(Counter)
    for t in counted:
        key = merchant_key(t)
        if key and amount_of(t) < 0:
            seen[key][str(t.get("category") or OTHER)] += 1
    return {key: c.most_common(1)[0][0] for key, c in seen.items()}


def net_counted(
    counted: list[dict[str, Any]], allocations: dict[str, dict[str, float]] | None = None
) -> list[dict[str, Any]]:
    """Counted bookings with every refund netted into the expense it belongs to.

    ``allocations`` are the refund matcher's (#119) and win over the detector's
    pair for the same refund. A credit note without a matched expense reduces
    the merchant's usual category, so an annual settlement lowers energy, not
    "other", and is no income (#170).
    """
    merged = _merged_allocations(counted, allocations)
    netted = net_refunds(counted, merged) if merged else list(counted)
    by_merchant = _merchant_categories(netted)
    out: list[dict[str, Any]] = []
    for t in netted:
        if amount_of(t) > 0 and (
            t.get("category") == INCOME_REFUND or t.get("_refund_role") == "refund"
        ):
            home = by_merchant.get(merchant_key(t))
            if home is not None:
                t = {**t, "category": home, "_net_expense": True, "_refund_role": None}
        out.append(t)
    return out


def is_income_line(tx: dict[str, Any]) -> bool:
    """Money that came in as income; any other credit reduces an expense.

    A shop's credit carries the shop's category and is no income.
    """
    if amount_of(tx) <= 0 or tx.get("_refund_role") == "refund" or tx.get("_net_expense"):
        return False
    category = tx.get("category")
    return not category or category == OTHER or is_income(category)


def is_salary_candidate(tx: dict[str, Any]) -> bool:
    """A credit that may open an income cycle: income, and never a refund."""
    return is_income_line(tx) and tx.get("category") != INCOME_REFUND


def income_payer(tx: dict[str, Any]) -> str:
    """Who paid a credit; ``""`` when the bank does not say."""
    return canonical_name(str(tx.get("debtorName") or ""))
