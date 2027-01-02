"""Open questions: booked expenses the categoriser could not place.

A question is a *merchant*, not a booking: all open "other" expenses of the
cycle from one merchant collapse into one question with a count and total.
A booking that names no merchant (a PayPal line with nothing but a number) is a
question of its own: one answer for all of them would be wrong for most.
Bookings inside a transfer chain never become questions.  At most
``WEEKLY_QUESTIONS`` are offered per calendar week (answered ones count
against the quota), ordered by euro impact.  Each question carries its
bookings (date, amount, own account, counterparty, IBAN last four digits,
remittance text) and how often the merchant shows up over the whole history,
so the user can recognise what they are being asked about.  Pure functions;
no I/O.
"""

from __future__ import annotations

from datetime import date
from itertools import pairwise
from typing import Any

from .recurring import (
    ANSWER_NEW_PRICE,
    ANSWER_ONE_OFF,
    CATCH_UP_RATIO,
    STEADY_PRICE_SPREAD,
    is_catch_up,
    price_level,
)

WEEKLY_QUESTIONS = 10
SAMPLE_DATES = 3
MAX_BOOKINGS = 8
BOOKING_PREFIX = "booking:"  # id of a question about one booking without a merchant
KIND_BOOKING = "booking"
MAX_TITLE_TEXT = 60


def merchant_history(bookings: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per merchant over all given bookings: ``{count, first, last, months}``.

    ``months`` is the number of distinct calendar months the merchant appeared
    in -- "12 of 12 months" reads as a standing order, "1" as a one-off.
    """
    out: dict[str, dict[str, Any]] = {}
    for b in bookings:
        key = b.get("merchant")
        if not key:
            continue
        h = out.setdefault(key, {"count": 0, "first": b["date"], "last": b["date"], "months": set()})
        h["count"] += 1
        h["first"] = min(h["first"], b["date"])
        h["last"] = max(h["last"], b["date"])
        h["months"].add((b["date"].year, b["date"].month))
    return {
        k: {"count": h["count"], "first": h["first"].isoformat(), "last": h["last"].isoformat(),
            "months": len(h["months"])}
        for k, h in out.items()
    }


def _booking_title(c: dict[str, Any]) -> str:
    """What stands in for the merchant's name on the card of a booking without one."""
    text = str(c.get("text") or "")[:MAX_TITLE_TEXT].strip()
    parts = [p for p in (str(c.get("counterparty") or ""), text) if p]
    return " · ".join(parts) or str(c.get("account") or "")


def select_questions(
    candidates: list[dict[str, Any]],
    *,
    week_answered: int = 0,
    suggest: Any = None,
    history: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Group candidates per merchant; return ``(visible, total_backlog)``.

    A candidate without a merchant is a card of its own (``kind`` ``"booking"``,
    id ``booking:<ref>``): only that booking can be answered.

    ``candidates``: dicts with ``merchant`` (key), ``display``, ``amount``
    (bank amount, expense negative), ``date`` and optional ``lid``, ``ref``
    (booking key; the card's ``booking_refs`` are what a one-off answer may change),
    ``account``, ``account_key``, ``counterparty``, ``counter_iban`` (last four digits only)
    and ``text``; ``owner_rule`` is the merchant's saved owner rule ("" without
    one, also when the booking has a one-off owner).  The question's ``owner`` is
    that rule, so the card shows it as the active choice.
    ``history`` comes from :func:`merchant_history`.
    ``total_backlog`` is the number of cards waiting overall.
    """
    groups: dict[str, dict[str, Any]] = {}
    for c in candidates:
        key, name, single = c.get("merchant"), c.get("display"), False
        if not key:
            if not c.get("ref"):
                continue  # nothing an answer could be stored under
            key, name, single = f"{BOOKING_PREFIX}{c['ref']}", _booking_title(c), True
        g = groups.setdefault(
            key,
            {"id": key, "merchant": name or key, "count": 0, "total": 0.0,
             "owner": "", "dates": [], "booking_ids": [], "booking_refs": [], "bookings": [],
             **({"kind": KIND_BOOKING} if single else {})},
        )
        g["owner"] = g["owner"] or c.get("owner_rule") or ""
        g["count"] += 1
        g["total"] += abs(float(c["amount"]))
        g["dates"].append(c["date"])
        if c.get("lid"):
            g["booking_ids"].append(c["lid"])
        if c.get("ref"):
            g["booking_refs"].append(c["ref"])
        g["bookings"].append(c)
    ordered = sorted(groups.values(), key=lambda g: (-g["total"], g["id"]))
    quota = max(0, WEEKLY_QUESTIONS - max(0, week_answered))
    visible = []
    for g in ordered[:quota]:
        dates = sorted(g.pop("dates"), reverse=True)[:SAMPLE_DATES]
        g["total"] = round(g["total"], 2)
        g["dates"] = [d.isoformat() for d in dates]
        rows = sorted(g.pop("bookings"), key=lambda c: c["date"], reverse=True)[:MAX_BOOKINGS]
        g["bookings"] = [
            {"date": c["date"].isoformat(), "amount": round(float(c["amount"]), 2),
             "account": c.get("account") or "", "account_key": c.get("account_key") or "",
             "counterparty": c.get("counterparty") or "",
             "iban_last4": c.get("counter_iban") or "", "text": c.get("text") or ""}
            for c in rows
        ]
        g["history"] = (history or {}).get(g["id"])
        g["suggested"] = suggest(g["id"]) if suggest else []
        visible.append(g)
    return visible, len(ordered)


# ---------------------------------------------------------------------------
# Contract questions (#117 B, G)
# ---------------------------------------------------------------------------

QUESTION_CONTRACT = "contract"
QUESTION_PRICE = "price"
MAX_CONTRACT_QUESTIONS = 5  # per week, before the merchant questions
PRICE_QUESTION_DAYS = 60  # a price jump older than this is no longer news
# interval -> earlier payments a rise of a price set anew each time is measured by
_RISING_PAYMENTS = {"quarterly": 2, "half_yearly": 2, "yearly": 1}
STEADY_PAYMENTS = 3  # a price among others needs this many payments to be one


def _paid_before(
    dates: list[str], amounts: list[float], stored: dict[str, Any]
) -> list[tuple[str, float]]:
    """The payments before the last one, without one the user called one-off."""
    paid = list(zip(dates, amounts, strict=False))[:-1]
    day = stored.get("price_reviewed")
    if day and stored.get("price_answer") == ANSWER_ONE_OFF:
        paid = [(d, a) for d, a in paid if d != day]
    return paid


def _rose_again(c: dict[str, Any], before: list[float], last: float) -> bool:
    """A contract paid by the quarter or year got dearer once more.

    An insurance premium is new every year, so it never stays the same long
    enough to be "steady"; a price that has only gone up so far is one too.
    """
    needed = _RISING_PAYMENTS.get(str(c.get("interval") or ""))
    level = before[-3:]
    if needed is None or len(level) < needed or not level[-1] < last < level[-1] * CATCH_UP_RATIO:
        return False
    return all(b * STEADY_PRICE_SPREAD >= a for a, b in pairwise(level))


def _steady_price(
    dates: list[str], amounts: list[float], stored: dict[str, Any]
) -> float | None:
    """The price the payments before the last one kept, else None: amounts
    that always vary have no "price". Only the latest price level counts, so
    a second step is asked about too. A price the user confirmed is one from
    its first payment on; a payment he called one-off is left out."""
    paid = _paid_before(dates, amounts, stored)
    day, answer = stored.get("price_reviewed"), stored.get("price_answer")
    before = [a for _d, a in paid]
    level = price_level(before)
    if day and answer == ANSWER_NEW_PRICE:
        since = [a for d, a in paid if d >= day]
        if since and len(level) >= len(since):
            return level[-1]
    if len(level) < (2 if len(level) == len(before) else STEADY_PAYMENTS):
        return None
    return level[-1]


def _price_open(c: dict[str, Any], today: date, paid: int = 1) -> bool:
    """The price stepped ``paid`` payments ago, after a steady price (or one
    paid by the quarter or year that only rises), and nobody answered it yet."""
    pc = c.get("price_change")
    dates = (c.get("dates") or [])[: 1 - paid or None]  # up to the step's payment
    amounts = [abs(a) for a in (c.get("amounts") or [])[: 1 - paid or None]]
    if not pc or not dates or pc.get("date") != dates[-1] or c.get("status") == "ended":
        return False
    stored = (c.get("contract") or {}).get("stored") or {}
    if stored.get("price_reviewed") == pc["date"] or stored.get("plan_mode") == "fixed":
        return False  # answered, or the user fixed the amount himself
    steady = _steady_price(dates, amounts, stored)
    if steady is None:
        before = [a for _d, a in _paid_before(dates, amounts, stored)]
        if not _rose_again(c, before, amounts[-1]):
            return False
    elif round(steady, 2) == round(amounts[-1], 2):
        return False
    return (today - date.fromisoformat(c["dates"][-1])).days <= PRICE_QUESTION_DAYS


def price_rise_open(c: dict[str, Any], today: date) -> bool:
    """A price rise the user is told about: on its first payment, or on the
    second when the first alone could have been a doubled instalment."""
    amounts = c.get("amounts") or []
    if not (c.get("price_change") or {}).get("increase") or is_catch_up(amounts):
        return False
    if _price_open(c, today):
        return True
    paid_twice = len(amounts) >= 2 and round(amounts[-1], 2) == round(amounts[-2], 2)
    return paid_twice and is_catch_up(amounts[:-1]) and _price_open(c, today, paid=2)


def open_contract_questions(contracts: list[dict[str, Any]], today: date) -> list[dict[str, Any]]:
    """Every contract and price question open right now, unlimited - what an
    answer is checked against, so replaying an answered card earns nothing."""
    return contract_questions(contracts, today=today, limit=len(contracts) * 2)[0]


def contract_questions(
    contracts: list[dict[str, Any]], *, today: date, limit: int = MAX_CONTRACT_QUESTIONS
) -> tuple[list[dict[str, Any]], int]:
    """Candidates ("Vertrag, Abo, regelmäßige Ausgabe oder Zufall?") and
    price jumps ("neuer Preis oder einmaliger Betrag?") as question cards;
    returns ``(visible, total)``. ``contracts`` are admin views of
    :func:`contracts.build_contracts`; the question id is ``<type>:<series id>``.
    """
    cands = sorted(
        (c for c in contracts if c.get("candidate") and c.get("status") != "ended"),
        key=lambda c: (-float(c.get("annual_cost") or 0), c["id"]),
    )
    prices = sorted(
        (c for c in contracts if not c.get("candidate") and _price_open(c, today)),
        key=lambda c: (-abs(float(c["price_change"].get("change_pct") or 0)), c["id"]),
    )
    out: list[dict[str, Any]] = [
        {
            "type": QUESTION_CONTRACT,
            "id": f"{QUESTION_CONTRACT}:{c['id']}",
            "series_id": c["id"],
            "merchant": c.get("display_name") or c.get("creditor"),
            "interval": c.get("interval"),
            "count": c.get("occurrences", 0),
            "monthly": c.get("monthly_equivalent"),
            "last_amount": c.get("last_amount"),
            "dates": list(reversed(c.get("dates") or []))[:SAMPLE_DATES],
            "reasons": list((c.get("confidence") or {}).get("reasons") or []),
            "suggested_kind": c.get("kind_suggested"),
        }
        for c in cands
    ]
    out += [
        {
            "type": QUESTION_PRICE,
            "id": f"{QUESTION_PRICE}:{c['id']}",
            "series_id": c["id"],
            "merchant": c.get("display_name") or c.get("creditor"),
            "interval": c.get("interval"),
            "previous": c["price_change"]["previous"],
            "last": c["price_change"]["last"],
            "change_pct": c["price_change"].get("change_pct"),
            "date": c["price_change"]["date"],
        }
        for c in prices
    ]
    return out[: max(0, limit)], len(out)
