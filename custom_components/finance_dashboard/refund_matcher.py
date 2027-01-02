"""Match insurance / health refunds to the expenses they pay back (#119).

A private insurer pays a doctor's or pharmacy bill back days to weeks later,
often in another budget cycle. Left alone the refund counts as income and the
bill as a full expense. This module finds which refund belongs to which
expense(s): pure functions over the booking list, no I/O, no clock, no AI.

Signals, strongest first:

- **Service dates in the remittance** ("KV-LSTG. 12.08.2026"): every cited
  date points at an expense of that day. Some insurers write the day of their
  own settlement there, so a date only counts when the amounts fit too.
- **Amount**: the refund equals one open expense (full) or the sum of a few
  (subset sum); a refund below an expense refunds it in part. A full match to
  the cent is never asked about: of several such bills the cited date picks one.
- **Payee**: the refund comes from an insurer / health fund; the expense goes
  to a medical payee, is in the health category or carries the label
  ``refundable``.
- **Window**: the expense lies at most ``WINDOW_DAYS`` before the refund.

One refund may cover several expenses and one expense may be refunded in
parts, so the result is an allocation ``{refund: {expense: amount}}``. Each
match carries a confidence; only matches at or above ``CONFIDENT`` are applied
automatically, the rest are proposals the user decides on. A manual choice
(``manual``: refund -> expense ids) replaces the automatic one for that refund
and teaches the pair: once an insurer was confirmed for a payee, a plausible
match between the two (``LEARNABLE_MIN``) is applied without asking again.

Booking ids are ``labels.booking_key`` (``<account>|<ledger id>``); bookings
without a ledger id fall back to ``transactionId``.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from itertools import combinations
from typing import Any

from .labels import booking_key
from .life_areas import INSURER
from .merchants import merchant_key
from .text_norm import counterparty_name, remittance_text
from .tx_dates import cited_days, effective_day

WINDOW_DAYS = 56  # up to 8 weeks between the bill and the refund
CONFIDENT = 0.7  # at or above: applied without asking
NAME_ONLY_CAP = 0.6  # payer looks like an insurer but the text does not say "bills"
LEARNABLE_MIN = 0.55  # at or above: a payer/payee pair the user confirmed before settles it
CITED_LAG_DAYS = 3  # a card payment is booked up to this long after the day a refund cites
PROPOSAL_MIN = 0.35  # below: not even worth a question
COVER_MIN = 0.8  # a cited bill explains a refund only if it accounts for this much of it
SHARE_MIN = 0.2  # with Beihilfe a tariff pays 20 %; a smaller part of a bill is no match
MAX_POOL = 12  # subset-sum search is bounded: C(12, k) stays small
MAX_SUBSET = 4
MAX_OTHERS = 200  # pick list of a refund card: searchable client-side, bounded payload
LABEL_REFUNDABLE = "refundable"

_DATE = re.compile(r"(?<!\d)(\d{1,2})\.(\d{1,2})\.(\d{4}|\d{2})?(?!\d)")
_HEALTH_TEXT = re.compile(
    r"kv-?\s?lstg|leistungsabrechnung|krankenversicher|krankenkasse|beihilfe|arztrechnung"
    r"|heilbehandl|behandlungskosten|erstattung\w*\s+(?:ihrer\s+)?(?:rechnung|arzt|kosten)",
    re.IGNORECASE,
)
# Money from an insurer that is no refund of a bill: benefits and pay.
_NOT_A_REFUND = re.compile(
    r"krankengeld|kinderkrankengeld|mutterschaft\w*|gehalt|lohn\b|rente\b|pension|elterngeld"
    r"|kindergeld|tagegeld|beitragsr(?:ü|ue)ckerstattung|dividende|provision",
    re.IGNORECASE,
)
# Wording that makes a payment a settlement of bills rather than just an insurer's name.
_EVIDENCE = re.compile(r"leistung|erstattung|kostenerstattung|abrechnung", re.IGNORECASE)
_INSURER_NAME = re.compile(r"kranken|versicher|assekuranz|beihilfe", re.IGNORECASE)
# A payer whose only business is health: its name is evidence enough for a 1:1 amount.
_HEALTH_FUND = re.compile(
    r"krankenkas|krankenvers|beihilfe"
    r"|(?<![a-z0-9äöüß])(?:aok|tk|barmer|dak|ikk|hkk|bkk\w*)(?![a-z0-9äöüß])",
    re.IGNORECASE,
)
_MEDICAL = re.compile(
    r"(?<![a-zäöüß])((?:dr|prof)(?![a-zäöüß])|professor|arzt|ärzt\w*|praxis|apotheke|klinik\w*|krankenhaus|physio\w*"
    r"|zahn\w*|therap\w*|labor|augen\w*|optik\w*|ortho\w*|radiolog\w*|hausarzt|facharzt"
    r"|sanitätshaus|hörakustik\w*|med\.|mvz|heilprakt\w*|psycho\w*)",
    re.IGNORECASE,
)
# An expense to an insurer is a premium; bank names get cut ("Techniker Krankenkas").
_PREMIUM = re.compile(r"krankenkas|krankenvers|techniker\s+kr|assekuranz", re.IGNORECASE)
# Drugstores count as health spending, but no insurer pays them back.
_DRUGSTORE = re.compile(
    r"(?<![a-zäöüß0-9])(dm|rossmann|budni\w*|drogerie\w*)(?![a-zäöüß0-9])", re.IGNORECASE
)


def ref_id(txn: dict[str, Any]) -> str:
    """Booking id used in allocations."""
    return booking_key(txn) or str(txn.get("transactionId") or "")


def amount_of(txn: dict[str, Any]) -> float:
    """``transactionAmount.amount`` as a float in the bank sign; 0.0 when unusable."""
    try:
        return float((txn.get("transactionAmount") or {}).get("amount", 0) or 0)
    except (TypeError, ValueError):
        return 0.0


def _payee(txn: dict[str, Any]) -> str:
    # sign-aware: many banks fill the creditor of a credit with the account holder
    return counterparty_name(txn)


def _text(txn: dict[str, Any]) -> str:
    return remittance_text(txn)




def _currency(txn: dict[str, Any]) -> str:
    return str((txn.get("transactionAmount") or {}).get("currency") or "EUR").upper()


def view_row(txn: dict[str, Any]) -> dict[str, Any]:
    """The few fields a refund question or dialog shows about a booking."""
    day = effective_day(txn)
    return {
        "id": ref_id(txn),
        "date": day.isoformat() if day else "",
        "amount": amount_of(txn),
        "party": counterparty_name(txn),
        "description": remittance_text(txn),
        "account_key": str(txn.get("_account_key") or ""),
    }


def candidates_for(refund: dict[str, Any], txns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Expenses a refund may pay back: booked, same currency, not after it, within the window."""
    rday = effective_day(refund)
    out = []
    for t in txns:
        day = effective_day(t)
        if (
            amount_of(t) >= 0
            or t.get("_status", "booked") != "booked"
            or day is None
            or rday is None
            or not ref_id(t)
            or _currency(t) != _currency(refund)
            or not 0 <= (rday - day).days <= WINDOW_DAYS
        ):
            continue
        out.append(t)
    return sorted(out, key=lambda t: effective_day(t) or date.min, reverse=True)


def has_evidence(txn: dict[str, Any]) -> bool:
    """The text itself says this settles bills: health wording, a service date or Leistung/Erstattung."""
    text = _text(txn)
    day = effective_day(txn)
    return bool(
        _HEALTH_TEXT.search(text)
        or _EVIDENCE.search(text)
        or (day is not None and cited_dates(text, day))
    )


def _cents(value: float) -> int:
    return round(value * 100)


def _days(txn: dict[str, Any]) -> set[date]:
    """Every date the bill might be cited by: booking, value and transaction date."""
    return cited_days(txn)


def is_refund_source(txn: dict[str, Any]) -> bool:
    """An incoming booking from an insurer / health fund."""
    if amount_of(txn) <= 0:
        return False
    name, text = _payee(txn), _text(txn)
    if _NOT_A_REFUND.search(f"{name} {text}"):
        return False
    return bool(
        INSURER.search(name) or _INSURER_NAME.search(name) or _HEALTH_TEXT.search(text)
    )


def is_medical_expense(txn: dict[str, Any], labels: dict[str, list[str]] | None = None) -> bool:
    """An outgoing booking that insurance may pay back.

    The label ``refundable`` always decides. Without it a premium to an
    insurer and a drugstore purchase are no bills, whatever their category.
    """
    if amount_of(txn) >= 0:
        return False
    if LABEL_REFUNDABLE in ((labels or {}).get(ref_id(txn)) or ()):
        return True
    name = _payee(txn)
    if INSURER.search(name) or _PREMIUM.search(name):
        return False  # also "Zahnzusatzversicherung"
    if _MEDICAL.search(name):
        return True
    if _DRUGSTORE.search(name):
        return False
    return txn.get("category") == "health"


def cited_dates(text: str, around: date) -> list[date]:
    """Dates named in a remittance text; a missing year takes ``around``'s."""
    out: list[date] = []
    for d, m, y in _DATE.findall(text):
        year = int(y) if y else around.year
        year += 2000 if year < 100 else 0  # noqa: PLR2004
        try:
            day = date(year, int(m), int(d))
        except ValueError:
            continue
        if not y and day > around:
            day = day.replace(year=day.year - 1)
        if day not in out:
            out.append(day)
    return out


def _fill(amount_c: int, expenses: list[tuple[str, int]]) -> dict[str, int]:
    """Spread ``amount_c`` over ``expenses`` (id, open cents) in the given order."""
    out: dict[str, int] = {}
    left = amount_c
    for eid, cap in expenses:
        if left <= 0:
            break
        take = min(left, cap)
        if take > 0:
            out[eid] = take
            left -= take
    return out


def split_manual(
    refund: dict[str, Any], expenses: list[dict[str, Any]], used: dict[str, int] | None = None
) -> dict[str, float]:
    """Amounts for a hand-picked set of expenses: oldest first, capped at what is open."""
    used = used or {}
    ordered = sorted(expenses, key=lambda t: (effective_day(t) or date.min, ref_id(t)))
    caps = [(ref_id(t), max(0, -_cents(amount_of(t)) - used.get(ref_id(t), 0))) for t in ordered]
    return {k: v / 100 for k, v in _fill(_cents(amount_of(refund)), caps).items()}


def _score_cited(allocated: int, amount_c: int, n_cited: int, n_hit: int) -> float:
    if n_hit == 0:
        return 0.0
    if allocated == amount_c and n_hit == n_cited:
        return 0.95
    if allocated == amount_c:
        return 0.85  # amount fully explained, a cited date found nothing
    if n_hit == n_cited:
        return 0.6  # insurer paid more than the cited bills: the rest is unexplained
    return 0.45


def _pick_equal(
    bills: list[dict[str, Any]], wanted: list[date], twins: int
) -> dict[str, Any]:
    """Which of several bills of the refund's very amount it repays (``bills`` newest first).

    The newest one already booked around the cited day, else the nearest after
    it (the day is no proof, the amount is); without a date the newest, or the
    oldest when every bill has a refund of its own.
    """
    if wanted:
        latest = max(wanted) + timedelta(days=CITED_LAG_DAYS)
        return next((t for t in bills if (effective_day(t) or date.max) <= latest), bills[-1])
    return bills[-1] if twins >= len(bills) else bills[0]


def _match_one(
    refund: dict[str, Any],
    pool: list[dict[str, Any]],
    open_c: dict[str, int],
    twins: int = 1,
) -> tuple[dict[str, int], float, str]:
    """Best allocation of one refund over ``pool``: ``(cents per expense, confidence, why)``.

    ``twins``: how many refunds of this very amount are still to be matched.
    """
    amount_c = _cents(amount_of(refund))
    rday = effective_day(refund)
    if rday is None:
        return {}, 0.0, ""
    lo = rday - timedelta(days=WINDOW_DAYS)
    near = [
        t for t in pool
        if open_c.get(ref_id(t), 0) > 0
        and _currency(t) == _currency(refund)
        and (d := effective_day(t)) is not None
        and lo <= d <= rday  # a bill dated after the refund cannot be what it repaid
    ]
    if not near:
        return {}, 0.0, ""

    # 1. service dates cited in the text
    wanted = cited_dates(_text(refund), rday)
    if wanted:
        picked: list[dict[str, Any]] = []
        for day in wanted:
            hits = [t for t in near if day in _days(t) and t not in picked]
            if len(hits) > 1:  # same day twice: prefer the amount the refund can cover
                hits.sort(key=lambda t: abs(open_c[ref_id(t)] - amount_c))
            if hits:
                picked.append(hits[0])
        if picked:
            alloc = _fill(amount_c, [(ref_id(t), open_c[ref_id(t)]) for t in picked])
            covered, bills = sum(alloc.values()), sum(open_c[ref_id(t)] for t in picked)
            # 240 EUR are no refund of the 8 EUR spent on the cited day: then
            # the date says nothing. A very small part of a bill (a deductible,
            # or pure chance) is only asked about.
            if covered >= COVER_MIN * amount_c:
                score = _score_cited(covered, amount_c, len(wanted), len(picked))
                if amount_c < SHARE_MIN * bills:
                    score = min(score, 0.45)
                return alloc, score, "service_date"

    # 2. amount: one expense in full, else a small subset adding up exactly
    by_age = sorted(near, key=lambda t: effective_day(t) or date.min, reverse=True)
    single = [t for t in by_age if open_c[ref_id(t)] == amount_c]
    if single:
        bill = single[0] if len(single) == 1 else _pick_equal(single, wanted, twins)
        return {ref_id(bill): amount_c}, 0.85 if len(single) == 1 else 0.75, "amount"
    pool_small = by_age[:MAX_POOL]
    found: list[tuple[str, ...]] = []
    for size in range(2, MAX_SUBSET + 1):
        for combo in combinations(pool_small, size):
            if sum(open_c[ref_id(t)] for t in combo) == amount_c:
                found.append(tuple(ref_id(t) for t in combo))
        if found:
            break
    if found:
        return {k: open_c[k] for k in found[0]}, 0.75 if len(found) == 1 else 0.5, "subset"

    # 3. partial: a smaller refund against the one open bigger bill
    # (several could all be meant: picking one would be a guess, so nothing is asked)
    bigger = [
        t for t in by_age
        if open_c[ref_id(t)] > amount_c and amount_c >= SHARE_MIN * open_c[ref_id(t)]
    ]
    if len(bigger) == 1:
        return {ref_id(bigger[0]): amount_c}, 0.55, "partial"
    return {}, 0.0, ""


def analyse(
    txns: list[dict[str, Any]],
    *,
    manual: dict[str, list[str]] | None = None,
    labels: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """Allocations and proposals over ``txns``.

    Returns ``{"allocations": {refund: {expense: amount}}, "proposals": [...],
    "confidence": {refund: score}}``. ``allocations`` holds the manual choices
    and the confident automatic matches; ``proposals`` the unsure ones
    (``refund``, ``allocation``, ``confidence``, ``reason``). Booked lines only.
    """
    manual = manual or {}
    booked = [
        t for t in txns
        if t.get("_status", "booked") == "booked" and effective_day(t) is not None and ref_id(t)
    ]
    by_id = {ref_id(t): t for t in booked}
    open_c = {ref_id(t): -_cents(amount_of(t)) for t in booked if amount_of(t) < 0}
    allocations: dict[str, dict[str, float]] = {}
    confidence: dict[str, float] = {}

    # manual choices first: they use up expenses before the automatic pass
    for rid, eids in manual.items():
        refund = by_id.get(rid)
        if refund is None or amount_of(refund) <= 0:
            continue
        picked = [by_id[e] for e in eids if e in by_id and amount_of(by_id[e]) < 0]
        alloc = split_manual(refund, picked, {k: -_cents(amount_of(by_id[k])) - v
                                              for k, v in open_c.items()})
        allocations[rid] = alloc
        confidence[rid] = 1.0
        for eid, amount in alloc.items():
            open_c[eid] -= _cents(amount)

    # who the user confirmed to pay back whom
    learned = {
        (merchant_key(by_id[rid]), merchant_key(by_id[eid]))
        for rid, eids in manual.items() if rid in by_id
        for eid in eids if eid in by_id
    }

    pool = [t for t in booked if is_medical_expense(t, labels)]
    refunds = sorted(
        (t for t in booked if is_refund_source(t) and ref_id(t) not in manual),
        key=lambda t: (effective_day(t), ref_id(t)),
    )
    proposals: list[dict[str, Any]] = []

    def _twins(refund: dict[str, Any]) -> int:
        return sum(
            1 for r in refunds
            if _cents(amount_of(r)) == _cents(amount_of(refund)) and ref_id(r) not in allocations
        )

    def apply(refund: dict[str, Any], *, propose: bool) -> bool:
        """Match one refund; whether it is settled (an unsure one only with ``propose``)."""
        alloc_c, score, why = _match_one(refund, pool, open_c, _twins(refund))
        sure_payer = why == "amount" and _HEALTH_FUND.search(_payee(refund))
        if not has_evidence(refund) and not sure_payer:
            score = min(score, NAME_ONLY_CAP)  # an insurer's name alone only proposes
        if LEARNABLE_MIN <= score < CONFIDENT:
            payer = merchant_key(refund)
            if payer and all((payer, merchant_key(by_id[e])) in learned for e in alloc_c):
                score = CONFIDENT
        if not alloc_c or score < PROPOSAL_MIN or (score < CONFIDENT and not propose):
            return False
        rid, alloc = ref_id(refund), {k: v / 100 for k, v in alloc_c.items()}
        if score >= CONFIDENT:
            allocations[rid] = alloc
            confidence[rid] = score
        else:
            proposals.append(
                {"refund": rid, "allocation": alloc, "confidence": score, "reason": why}
            )
        for eid, cents in alloc_c.items():
            open_c[eid] -= cents
        return True

    # The certain ones first; a proposal then reserves its bill too, so two
    # questions never ask about the same money.
    unsure = [r for r in refunds if not apply(r, propose=False)]
    for refund in unsure:
        apply(refund, propose=True)
    return {"allocations": allocations, "proposals": proposals, "confidence": confidence}


def match_refunds(
    txns: list[dict[str, Any]],
    *,
    manual: dict[str, list[str]] | None = None,
    labels: dict[str, list[str]] | None = None,
) -> dict[str, dict[str, float]]:
    """``{refund id: {expense id: refunded amount}}`` for the confident matches."""
    return analyse(txns, manual=manual, labels=labels)["allocations"]


def open_claims(
    txns: list[dict[str, Any]],
    allocations: dict[str, dict[str, float]],
    labels: dict[str, list[str]],
    *,
    today: date,
) -> list[dict[str, Any]]:
    """Expenses labelled ``refundable`` that no refund has covered in full yet."""
    paid: dict[str, int] = {}
    for alloc in allocations.values():
        for eid, amount in alloc.items():
            paid[eid] = paid.get(eid, 0) + _cents(amount)
    out = []
    for t in txns:
        rid = ref_id(t)
        if amount_of(t) >= 0 or t.get("_status", "booked") != "booked" or not rid:
            continue
        if LABEL_REFUNDABLE not in (labels.get(rid) or ()):
            continue
        left = -_cents(amount_of(t)) - paid.get(rid, 0)
        day = effective_day(t)
        if left > 0 and day is not None:
            out.append(
                {"id": rid, "date": day.isoformat(), "open": left / 100,
                 "age_days": (today - day).days}
            )
    return sorted(out, key=lambda r: r["date"])


QUESTION_PREFIX = "refund:"


def refund_questions(
    txns: list[dict[str, Any]],
    proposals: list[dict[str, Any]],
    allocations: dict[str, dict[str, float]] | None = None,
    labels: dict[str, list[str]] | None = None,
) -> list[dict[str, Any]]:
    """Cards for the question flow: "does this refund belong to that expense?" (admin only).

    One card per unsure match, shaped like a merchant question (``count``,
    ``total``, ``dates``) plus ``kind = "refund"``, the refund, the proposed
    expenses and the other candidates to pick from instead. ``others`` skips
    expenses that ``allocations`` already refunded in full and lists the
    medical ones first, then the newest; the dialog shows a few and searches
    the rest.
    """
    by_id = {ref_id(t): t for t in txns}
    paid: dict[str, int] = {}
    for alloc in (allocations or {}).values():
        for eid, amount in alloc.items():
            paid[eid] = paid.get(eid, 0) + _cents(amount)
    out = []
    for prop in sorted(proposals, key=lambda p: -p["confidence"]):
        refund = by_id.get(prop["refund"])
        if refund is None:
            continue
        proposed = [view_row(by_id[e]) | {"refunded": prop["allocation"][e]}
                    for e in prop["allocation"] if e in by_id]
        pool = [t for t in candidates_for(refund, txns)
                if ref_id(t) not in prop["allocation"]
                and -_cents(amount_of(t)) > paid.get(ref_id(t), 0)]
        pool.sort(key=lambda t: not is_medical_expense(t, labels))  # stable: newest within each
        others = [_short(view_row(t)) for t in pool[:MAX_OTHERS]]
        row = view_row(refund)
        out.append({
            "kind": "refund",
            "id": QUESTION_PREFIX + prop["refund"],
            "merchant": row["party"],
            "count": 1,
            "total": abs(row["amount"]),
            "dates": [row["date"]],
            "booking_ids": [prop["refund"]],
            "bookings": [],
            "suggested": [],
            "history": None,
            "refund": row,
            "proposed": proposed,
            "others": others,
            "confidence": round(prop["confidence"], 2),
        })
    return out


def _short(row: dict[str, Any]) -> dict[str, Any]:
    """A pick-list row: the remittance text cut to what a search line needs."""
    return row | {"description": row["description"][:120]}


def net_refunds(
    counted: list[dict[str, Any]], allocations: dict[str, dict[str, float]]
) -> list[dict[str, Any]]:
    """Counted bookings with matched refunds netted into their expenses.

    The expense keeps its date, category and owner and shrinks by the refunded
    amount (so it lands in the expense's cycle); the refund leaves income. A
    refund part whose expense is not counted (a transfer, say) stays as it was.
    """
    present = {ref_id(t) for t in counted}
    reduce_c: dict[str, int] = {}
    keep_c: dict[str, int] = {}
    for rid, alloc in allocations.items():
        for eid, amount in alloc.items():
            if eid in present:
                reduce_c[eid] = reduce_c.get(eid, 0) + _cents(amount)
                keep_c[rid] = keep_c.get(rid, 0) - _cents(amount)
    by_id = {ref_id(t): t for t in counted}
    for rid in list(keep_c):
        if rid in by_id:
            keep_c[rid] += _cents(amount_of(by_id[rid]))
        else:
            del keep_c[rid]
    out: list[dict[str, Any]] = []
    for t in counted:
        rid = ref_id(t)
        if rid in reduce_c and amount_of(t) < 0:
            left = max(0, -_cents(amount_of(t)) - reduce_c[rid])
            if left <= 0:
                continue
            t = _with_amount(t, -left / 100)
        elif rid in keep_c and amount_of(t) > 0:
            left = keep_c[rid]
            if left <= 0:
                continue
            t = _with_amount(t, left / 100)
            t["_refund_role"] = None  # the rest is income, not the detector's refund
        out.append(t)
    return out


def _with_amount(txn: dict[str, Any], amount: float) -> dict[str, Any]:
    copy = dict(txn)
    copy["transactionAmount"] = {**(txn.get("transactionAmount") or {}), "amount": f"{amount:.2f}"}
    return copy
