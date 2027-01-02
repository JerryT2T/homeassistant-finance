"""Home-screen payload (``GET /api/finance_dashboard/home``).

Pure assembly from cached data - no I/O, no clock, never a bank call. The
manager hands in accounts, transactions, plan, pots and bank status; this
module turns them into the contract the frontend renders.

Ownership and privacy (decided rules):

- An account belongs to a person (``type`` personal) or to the household
  (``type`` shared). Personal pots are fed only from the owner's accounts,
  shared pots only from shared accounts. An account without an owner stays
  ``open``, as in the summary and the year view: it feeds no pot and only the
  household's ``unassigned`` total.
- **Individual bank bookings are admin only** (``include_recent``): without it
  a pending line is in every sum but in no row list; the rows fold all of them
  into one ``{pending, count, amount}`` without payee or category.
- **Person view**: only that person's own pots, bookings and items.
- **Household view**: shared pots in full; every person only as a *total*
  (budget / spent / status) - never a pot name, merchant or booking of a
  person, not even the viewer's own.
- There is no way to ask for another person's person view: the person comes
  from the logged-in HA user (:func:`resolve_person`).

Sign convention: plan sign (expense positive) throughout, converted with
``actual_amount_to_plan_sign``.
"""

from __future__ import annotations

import logging
from calendar import monthrange
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any

from .budget_plan import BudgetPlan, actual_amount_to_plan_sign
from .const import (
    CATEGORY_OTHER,
    DEFAULT_DAILY_REFRESH,
    DEFAULT_DAILY_REFRESH_HOUR,
    DEFAULT_DAILY_REFRESH_MINUTE,
    OPT_DAILY_REFRESH,
    OPT_DAILY_REFRESH_HOUR,
    OPT_DAILY_REFRESH_MINUTE,
    OWNER_SHARED,
    POSITION_KIND_FIXED,
)
from .contract_kind import NO_NOTICE_KINDS
from .contracts import is_own_name, own_account_names, visible_to
from .counted import (
    counted_transactions,
    income_payer,
    is_income_line,
    is_salary_candidate,
    net_counted,
    refund_flows,
)
from .household_summary import (
    OWNER_OPEN,
    month_of_cycle,
    month_of_window,
    owner_of,
    plan_persons,
)
from .iban_mask import iban_last4
from .cycle import (
    calendar_cycle,
    household_cycle,
    household_starts,
    person_cycle,
    salary_starts,
)
from .labels import booking_key
from .merchants import display_name, merchant_key
from .ownership import SCOPE_BOOKING
from .plan_match import ActivePositions, best_position, resolve_owner
from .pots import (
    POT_KIND_RESERVE,
    POT_KIND_SPEND,
    POT_OWNER_SHARED,
    UPCOMING_TOP_N,
    Pot,
    cycle_days,
    in_pot,
    is_catch_all,
    pot_accepts_account,
    pot_cycle_history,
    pot_projection,
    pot_status,
    status_for,
    upcoming_items,
    week_bounds,
    week_status,
)
from .questions import merchant_history, select_questions  # noqa: E402
from .recurring import (
    SERIES_DATE_TOLERANCE_DAYS,
    STATUS_ENDED,
    STATUS_MISSING,
    add_months,
    add_period,
    pattern_alive,
)
from .text_norm import remittance_text
from .tx_dates import effective_day

_LOGGER = logging.getLogger(__name__)

HORIZONS = ("today", "week", "cycle", "year")
VIEWS = ("person", "household")
# Freshness follows the refresh schedule, not a fixed age: exactly one
# scheduled import per day is allowed, so data from the last slot is as fresh
# as it may be. GRACE covers an import that ran a little before the slot and
# the minutes the scheduled run itself takes.
FRESH_GRACE = timedelta(minutes=30)
FRESH_UNSCHEDULED = timedelta(hours=24)
NEXT_TOP_N = 3
NEXT_MAX = 30
DID_YOU_KNOW_MIN_SHARE = 0.30
RECENT_DAYS = 14
RECENT_MAX = 30

def resolve_person(
    user: Any,
    accounts: list[dict[str, Any]],
    persons: list[dict[str, Any]] | None = None,
) -> str | None:
    """Map the logged-in HA user to a person.

    First through the configured persons (``entry.data["persons"]``, which work
    before any account is assigned), then - as fallback - through the accounts'
    ``ha_users``.

    The person drives authorization (visible accounts, pots), so a user is
    matched by id. A display name is not an identity: two HA users may share
    one. Only a legacy ``{"name": ...}`` entry that has no id at all still
    matches by name, until an admin saves the assignments again.
    """
    if user is None:
        return None
    ids = {str(getattr(user, "id", "") or "")} - {""}
    names = {str(getattr(user, "name", "") or "").lower()} - {""}
    for cfg in persons or []:
        name = str(cfg.get("name") or "")
        if name and ids & {str(i) for i in cfg.get("ha_users") or []}:
            return name
    for acc in accounts:
        person = str(acc.get("person") or "")
        if not person or acc.get("type") == "shared":
            continue
        for entry in acc.get("ha_users") or []:
            if not isinstance(entry, dict):
                if str(entry) in ids:
                    return person
                continue
            eid = str(entry.get("id") or entry.get("user_id") or "")
            if eid:
                if eid in ids:
                    return person
                continue
            ename = str(entry.get("name") or "").lower()
            if ename and ename in names:
                _legacy_name_hint()
                return person
    return None


_LEGACY_HINT = {"logged": False}


def _legacy_name_hint() -> None:
    """Say once that an account still maps a HA user by display name only."""
    if not _LEGACY_HINT["logged"]:
        _LEGACY_HINT["logged"] = True
        _LOGGER.info(
            "An account maps a Home Assistant user by display name only; "
            "save the person assignments again to map it by user id"
        )


def setup_block(
    accounts: list[dict[str, Any]],
    persons: list[dict[str, Any]] | None,
    pots: int,
    *,
    user_mapped: bool,
) -> dict[str, Any]:
    """Cheap onboarding status: are persons and accounts set up?"""
    names = {str(p.get("name") or "") for p in persons or []} - {""}
    names |= {
        str(a.get("person") or "")
        for a in accounts
        if a.get("type") != "shared" and a.get("person")
    }
    assigned = sum(1 for a in accounts if a.get("type") == "shared" or str(a.get("person") or ""))
    return {
        "persons": len(names),
        "user_mapped": user_mapped,
        "accounts_total": len(accounts),
        "accounts_assigned": assigned,
        "pots": pots,
    }


def _to_date(value: Any) -> date | None:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _booking(
    tx: dict[str, Any],
    today: date,
    plan: BudgetPlan | None = None,
    plan_people: list[str] | None = None,
    active: ActivePositions | None = None,
) -> dict[str, Any] | None:
    """Transaction -> internal booking (plan sign) or None when not usable.

    ``active`` caches the plan's active positions per month for one request.
    """
    try:
        amount = float((tx.get("transactionAmount") or {}).get("amount", 0) or 0)
    except (TypeError, ValueError):
        return None
    day = effective_day(tx)
    if day is None:
        return None
    pending = tx.get("_status") == "pending"
    income = is_income_line(tx)
    position = None
    if income:  # income belongs to the account it landed on
        owner = owner_of(tx)
    else:  # the one chain: account default -> plan position -> user correction
        if plan is not None:
            positions = (
                active.at(day.month, day.year)
                if active is not None
                else plan.active_positions(day.month, day.year)
            )
            position = best_position(tx, positions, plan_people)
        owner = resolve_owner(tx, position)
    if owner == OWNER_SHARED:
        owner = POT_OWNER_SHARED
    return {
        "lid": str(tx.get("_ledger_id") or ""),
        "key": booking_key(tx) or "",
        "merchant": merchant_key(tx),
        "display": display_name(tx),
        "is_income": income,
        "salary": is_salary_candidate(tx),
        "payer": income_payer(tx),
        "date": max(day, today) if pending else day,
        "amount": actual_amount_to_plan_sign(amount),
        "bank_amount": amount,
        "category": str(tx.get("category") or "other"),
        "pending": pending,
        "label": str(tx.get("creditorName") or tx.get("debtorName") or "")
        or str(tx.get("remittanceInformationUnstructured") or "")[:40],
        "owner": owner,
        "owner_rule": _owner_rule(tx),
        # whose plan position this booking pays, "" when none
        "position_owner": position.owner if position is not None else "",
        "account": str(tx.get("_account_name") or ""),
        "account_key": str(tx.get("_account_key") or ""),
        "counterparty": _counterparty_name(tx, amount),
        "counter_iban": _counter_iban_last4(tx, amount),
        "text": " ".join(remittance_text(tx).split())[:140],
    }


def _owner_rule(tx: dict[str, Any]) -> str:
    """The merchant's saved owner rule ("shared" = household), "" without one.

    A one-off owner of this very booking is not the merchant's rule.
    """
    rule = str(tx.get("_owner_override") or "")
    if not rule or tx.get("_owner_scope") == SCOPE_BOOKING:
        return ""
    return "shared" if rule == OWNER_SHARED else rule


def _counterparty_name(tx: dict[str, Any], amount: float) -> str:
    """The other side of the booking: the creditor of a debit, the debtor of a credit."""
    first, second = ("creditorName", "debtorName") if amount < 0 else ("debtorName", "creditorName")
    return str(tx.get(first) or tx.get(second) or "")


def _counter_iban_last4(tx: dict[str, Any], amount: float) -> str:
    """Last four IBAN digits of the counterparty, never more (IBAN masking rule)."""
    key = "creditorAccount" if amount < 0 else "debtorAccount"
    return iban_last4((tx.get(key) or {}).get("iban"))


def _incomes(bookings: list[dict[str, Any]], owner: str | None) -> list[tuple[date, float]]:
    return [
        (b["date"], b["bank_amount"])
        for b in bookings
        if b["is_income"] and not b["pending"] and (owner is None or b["owner"] == owner)
    ]


def _salaries(bookings: list[dict[str, Any]], owner: str | None) -> list[tuple[date, float, str]]:
    """The credits that may open a cycle, with their payer (``cycle.salary_starts``)."""
    return [
        (b["date"], b["bank_amount"], b["payer"])
        for b in bookings
        if b["salary"] and not b["pending"] and (owner is None or b["owner"] == owner)
    ]


def _expense(b: dict[str, Any]) -> bool:
    """Spending by the one counting rule, as in ``household_summary.figures``.

    Every counted line that is no income (``counted.is_income_line``) is
    spending; a credit that is no income comes out negative and nets. No extra
    category filter: transfers, chain legs and PayPal mirrors are already out
    (``counted.counted_transactions``), and skipping ``income_*`` slugs here
    dropped a debit filed under one and a refund whose original did not count.
    """
    return not b.get("is_income", b["bank_amount"] > 0) and b["bank_amount"] != 0


_PENDING_TWIN_DAYS = 5


def _upcoming_contracts(
    contracts: list[dict[str, Any]], today: date, end: date, viewer: str | None
) -> list[dict[str, Any]]:
    """Contract payments expected between ``today`` and ``end`` (the cached contract view).

    Only what is still running: a candidate, an ended or missing series and a
    contract past its cancellation never come up. A payment due a few days ago
    and not booked yet (weekend) still comes, so it counts as due today. A
    weekly habit (groceries) is in the pots' daily spending already. ``hidden``
    rows count in the sums, but the ``viewer`` may not see them named.
    """
    out: list[dict[str, Any]] = []
    for c in contracts:
        amount = round(abs(float(c.get("plan_amount") or 0)), 2)
        due = _to_date(c.get("next_expected"))
        if c.get("candidate") or c.get("status") in (STATUS_ENDED, STATUS_MISSING):
            continue
        if not amount or due is None or (today - due).days > SERIES_DATE_TOLERANCE_DAYS:
            continue
        interval = str(c.get("interval") or "monthly")
        if interval == "weekly" and c.get("kind") in NO_NOTICE_KINDS:
            continue
        last = _to_date((c.get("cancelled") or {}).get("end")) or end
        # payments assigned to a contract added by hand: its due day never moves
        paid = [d for e in c.get("assigned") or () if (d := _to_date(e.get("date")))]
        creditor = str(c.get("creditor") or "")
        private = c.get("owner_private")
        while due <= min(end, last):
            if not any(abs((due - d).days) <= SERIES_DATE_TOLERANCE_DAYS for d in paid):
                out.append(
                    {
                        "date": max(due, today),
                        "amount": amount,
                        "category": str(c.get("category") or "other"),
                        "pending": False,
                        "upcoming": True,
                        "label": str(c.get("display_name") or creditor),
                        "creditor": creditor,
                        "owner": str(c.get("owner") or OWNER_OPEN),
                        "hidden": bool(private) and private != viewer,
                    }
                )
            due = add_period(due, interval)
    return out


def _upcoming_recurring(
    patterns: list[dict[str, Any]],
    owner_by_creditor: dict[str, str],
    today: date,
    end: date,
) -> list[dict[str, Any]]:
    """Monthly recurring costs expected between ``today`` and ``end`` and not seen yet.

    Only for a caller without the contract view (:func:`_upcoming_contracts`).
    """
    out: list[dict[str, Any]] = []
    for p in patterns or []:
        try:
            amount = actual_amount_to_plan_sign(float(p.get("average_amount", 0)))
            day = int(p.get("expected_day", 0))
        except (TypeError, ValueError):
            continue
        creditor = str(p.get("creditor") or "")
        if amount <= 0 or not 1 <= day <= 31 or not pattern_alive(p, today):
            continue
        last_seen = _to_date(p.get("last_seen"))
        for offset in (-1, 0, 1):
            first = add_months(today.replace(day=1), offset)
            due = first.replace(day=min(day, monthrange(first.year, first.month)[1]))
            late = (today - due).days  # not booked yet, e.g. over a weekend
            if late > (SERIES_DATE_TOLERANCE_DAYS if last_seen else 0) or due > end:
                continue
            if last_seen is None or last_seen < due - timedelta(days=15):
                out.append(
                    {
                        "date": max(due, today),
                        "amount": amount,
                        "category": str(p.get("category") or "other"),
                        "pending": False,
                        "upcoming": True,
                        "label": creditor,
                        "owner": owner_by_creditor.get(creditor.strip().lower(), POT_OWNER_SHARED),
                    }
                )
    return out


def _without_pending_twin(
    expected: list[dict[str, Any]], pending: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Drop an expected cost its pending booking already stands for.

    Same creditor, a close amount and a pending date within
    :data:`_PENDING_TWIN_DAYS` of the due day: one payment, counted once.
    """
    return [e for e in expected if not any(_is_twin(e, b) for b in pending)]


def _is_twin(expected: dict[str, Any], pending: dict[str, Any]) -> bool:
    """Whether the ``pending`` booking is the ``expected`` recurring cost."""
    # a contract the user renamed is still booked under the payee's name
    names = {str(expected.get(k) or "").strip().lower() for k in ("label", "creditor")} - {""}
    return (
        str(pending.get("label") or "").strip().lower() in names
        and abs(pending["date"] - expected["date"]).days <= _PENDING_TWIN_DAYS
        and abs(pending["amount"] - expected["amount"]) <= max(1.0, 0.1 * abs(expected["amount"]))
    )


def _member_future(
    pending: list[dict[str, Any]], expected: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """What a non-admin's rows are made of: the expected costs and the other pending lines.

    The expected cost of a contract the member sees anyway stays, so its
    pending twin is the line that goes.
    """
    return [*(b for b in pending if not any(_is_twin(e, b) for e in expected)), *expected]


def _fold_pending(rows: list[dict[str, Any]], today: date) -> list[dict[str, Any]]:
    """``rows`` with every pending bank line folded into one, without payee or category."""
    pending = [r for r in rows if r["pending"]]
    if not pending:
        return rows
    folded = {
        "date": today.isoformat(),
        "label": "",
        "amount": round(sum(r["amount"] for r in pending), 2),
        "pending": True,
        "count": len(pending),
    }
    return sorted(
        [folded, *(r for r in rows if not r["pending"])], key=lambda r: (r["date"], r["label"])
    )


def mark_remainder(
    bookings: list[dict[str, Any]], pots: list[Pot], active: ActivePositions
) -> None:
    """Mark the spending a person's "Taschengeld" pot takes (``in_remainder``).

    Pocket money is what is left after the person's own pots and plan
    positions, so it takes the owner's spending that neither covers: no other
    pot of theirs (reserves too) takes the booking, it pays none of their own
    plan positions, and its category is not one of theirs. "Other" is no such
    category: one uncategorised position must not hide all uncategorised
    spending.
    """
    others = {
        p.owner: [q for q in pots if q.owner == p.owner and not is_catch_all(q)]
        for p in pots
        if is_catch_all(p)
    }
    planned: dict[tuple[str, int, int], set[str]] = {}
    for b in bookings:
        owner, day = b["owner"], b["date"]
        if owner not in others or not _expense_or_upcoming(b):
            continue
        key = (owner, day.month, day.year)
        if key not in planned:
            planned[key] = {
                p.category
                for p in active.at(day.month, day.year)
                if p.owner == owner and p.category != CATEGORY_OTHER
            }
        b["in_remainder"] = (
            b.get("position_owner") != owner
            and b["category"] not in planned[key]
            and not any(in_pot(p, b) for p in others[owner])
        )


def _pot_bookings(pot: Pot, bookings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        b
        for b in bookings
        if b["owner"] == pot.owner
        and _expense_or_upcoming(b)
        and pot_accepts_account(pot, b.get("account_key"))
    ]


def _recent(bookings: list[dict[str, Any]], today: date) -> list[dict[str, Any]]:
    """Newest bookings of the last RECENT_DAYS for the cycle ledger.

    Sanitised like ``/transactions``: no IBAN, no remittance text, bank sign
    (debit negative). The caller decides who may see them (admin only).
    """
    since = today - timedelta(days=RECENT_DAYS)
    rows = sorted(
        (b for b in bookings if since <= b["date"] <= today),
        key=lambda b: (b["date"], not b["pending"]),
        reverse=True,
    )
    return [
        {
            "date": b["date"].isoformat(),
            "label": b["label"] or b["display"] or b["counterparty"],
            "category": b["category"],
            "amount": round(b["bank_amount"], 2),
            "pending": bool(b["pending"]),
            "owner": b["owner"],
        }
        for b in rows[:RECENT_MAX]
    ]


def _expense_or_upcoming(b: dict[str, Any]) -> bool:
    return b.get("upcoming") or _expense(b)


def daily_refresh_schedule(options: Any) -> tuple[int, int] | None:
    """``(hour, minute)`` of the scheduled daily import, ``None`` when it is off.

    The one reading of the ``daily_refresh_*`` options, shared by the
    scheduler and the freshness rule so both agree on the slot.
    """
    options = options or {}
    if not options.get(OPT_DAILY_REFRESH, DEFAULT_DAILY_REFRESH):
        return None
    try:
        hour = int(options.get(OPT_DAILY_REFRESH_HOUR, DEFAULT_DAILY_REFRESH_HOUR))
        minute = int(options.get(OPT_DAILY_REFRESH_MINUTE, DEFAULT_DAILY_REFRESH_MINUTE))
    except (TypeError, ValueError):
        hour, minute = DEFAULT_DAILY_REFRESH_HOUR, DEFAULT_DAILY_REFRESH_MINUTE
    return min(max(hour, 0), 23), min(max(minute, 0), 59)


def _last_slot(now: datetime, schedule: tuple[int, int]) -> datetime:
    """Most recent scheduled import slot that had time to finish by ``now``."""
    hour, minute = schedule
    ref = now - FRESH_GRACE
    slot = ref.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if slot > ref:
        slot -= timedelta(days=1)
    return slot


def _freshness(
    as_of: datetime | None,
    now: datetime,
    banks: list[dict[str, Any]],
    schedule: tuple[int, int] | None = None,
) -> dict:
    """``fresh`` / ``stale`` / ``error`` for the data-status chip.

    With a daily schedule (``(hour, minute)``) the data is fresh when it was
    imported at or after the most recent slot (minus a grace); stale only when
    that slot passed without an import. Without a schedule (daily refresh off)
    it is fresh for 24h. A bank error or an expired consent wins.
    """
    status = "stale"
    if as_of is not None:
        if schedule is not None:
            if as_of >= _last_slot(now, schedule) - FRESH_GRACE:
                status = "fresh"
        elif now - as_of < FRESH_UNSCHEDULED:
            status = "fresh"
    if any(b.get("last_error") for b in banks) or any(
        b.get("consent_state") == "expired" for b in banks
    ):
        status = "error"
    return {"as_of": as_of.isoformat() if as_of else None, "status": status}


def _alerts(banks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for b in banks:
        bid = str(b.get("bank_id") or "")
        title = str(b.get("title") or "")
        if b.get("consent_state") in ("expiring", "expired"):
            out.append(
                {
                    "id": f"consent:{bid}",
                    "severity": "warn",
                    "kind": f"consent_{b['consent_state']}",
                    "title": title,
                    "actions": [{"id": "renew_consent", "bank_id": bid}],
                }
            )
        elif b.get("last_error"):
            out.append(
                {
                    "id": f"error:{bid}",
                    "severity": "warn",
                    "kind": "bank_error",
                    "title": title,
                    "actions": [{"id": "open_bank_status", "bank_id": bid}],
                }
            )
        elif b.get("blocked_until"):
            out.append(
                {
                    "id": f"blocked:{bid}",
                    "severity": "info",
                    "kind": "bank_limit",
                    "title": title,
                    # The block pauses only the scheduled (background) fetch; an
                    # attended import still runs, so the alert leads to it.
                    "until": b.get("blocked_until"),
                    "actions": [{"id": "open_bank_status", "bank_id": bid}],
                }
            )
    return out


def _agg(statuses: list[dict[str, Any]]) -> dict[str, Any]:
    spent = sum(s["spent"] for s in statuses)
    linear = sum(s["linear_to_date"] for s in statuses)
    return {
        "spent": round(spent, 2),
        "linear_to_date": round(linear, 2),
        "balance": round(sum(s["balance"] for s in statuses), 2),
        "budget": round(sum(s["cycle_budget"] for s in statuses), 2),
        "per_day": round(sum(s["per_day_typical"] for s in statuses), 2),
        "status": status_for(spent, linear),
    }


def _did_you_know(scope_bookings: list[dict[str, Any]], cycle: tuple[date, date], today: date):
    by_cat: dict[str, float] = defaultdict(float)
    for b in scope_bookings:
        # "other" is the absence of a category -- never a headline fact.
        if (
            _expense(b)
            and not b["pending"]
            and b["category"] != "other"
            and cycle[0] <= b["date"] <= today
        ):
            by_cat[b["category"]] += b["amount"]
    total = sum(by_cat.values())
    if total <= 0:
        return None
    cat, amount = max(by_cat.items(), key=lambda kv: kv[1])
    share = amount / total
    if share < DID_YOU_KNOW_MIN_SHARE:
        return None
    return {
        "key": "top_category",
        "params": {"category": cat, "share": round(share, 2)},
        "text": f"{round(share * 100)} % of your spending this cycle went to {cat}.",
    }


def _goal_rows(  # noqa: PLR0913
    goals: list[dict[str, Any]],
    transactions: list[dict[str, Any]],
    *,
    plan: BudgetPlan | None,
    recurring: list[dict[str, Any]] | None,
    plan_people: list[str],
    window: tuple[date, date],
    household_window: tuple[date, date],
    today: date,
    person: str | None,
    reserves: list[dict[str, Any]],
    plan_month: tuple[int, int],
    split_options: tuple | None = None,
) -> list[dict[str, Any]]:
    """Savings-goal progress, each goal over the cycle of its owner (one counting rule).

    A shared goal always reads ``household_window``, the household's cycle, so
    it shows the same progress in the person view as in the household view. A
    person's own goal reads ``window``, the cycle the screen shows (the
    person's own), so a cap and that person's pot on the category count the
    same period. The figures are ``household_summary.figures`` over each
    window; ``transactions`` are already counted and netted, pending ones stay
    out. Rows keep the order of ``goals``.

    A person's savings rate also pays their part of the window's shared
    spending (``household.shared_share`` of ``plan_month``, the month the
    ``window`` goes by), as in the year view.
    """
    from .household import shared_share
    from .household_summary import Classifier, figures
    from .savings_goals import goal_owner, goal_progress

    booked = [t for t in transactions if t.get("_status", "booked") == "booked"]
    clf = Classifier(plan, recurring, None, plan_people)
    figs: dict[tuple[date, date], dict[str, Any]] = {}
    out: list[dict[str, Any]] = []
    for goal in goals:
        win = household_window if goal_owner(goal) == "shared" else window
        if win not in figs:
            figs[win] = figures(booked, win, clf)
        owner, part = goal_owner(goal), 0.0
        if goal.get("kind") == "savings_rate" and owner != "shared":
            shared = figs[win]["owners"].get(OWNER_SHARED, {}).get("expenses", 0.0)
            seen = list(dict.fromkeys([*plan_people, owner]))
            part = shared * shared_share(plan, owner, seen, split_options, *plan_month)
        out += goal_progress(
            [goal], figs[win], win, today, person=person, reserves=reserves, shared_part=part
        )
    return out


# --- "Wusstest du schon?" (household top info, product-concept § Goals) -----
INSIGHT_PLAN_CYCLES = 2  # finished cycles without a booking before a plan gap is news
BENCH_MONTHLY_UNIT = "EUR/month"


def _price_insight(contracts: list[dict[str, Any]], today: date) -> list[dict[str, Any]]:
    """Open price increases of shared contracts, as yearly extra cost (one
    doubled or catch-up instalment is none until it is paid again)."""
    from .questions import price_rise_open
    from .recurring import INTERVALS

    out = []
    for c in contracts:
        pc = c.get("price_change") or {}
        if (
            c.get("owner") != POT_OWNER_SHARED
            or c.get("candidate")
            or not price_rise_open(c, today)
        ):
            continue
        per_year = INTERVALS.get(str(c.get("interval")), (0, 0, 0))[1]
        delta = abs(float(pc.get("last") or 0)) - abs(float(pc.get("previous") or 0))
        if per_year <= 0 or delta <= 0:
            continue
        out.append({
            "id": f"price:{c.get('id')}:{pc.get('date')}",
            "kind": "price",
            "vars": {"name": str(c.get("display_name") or c.get("creditor") or "")},
            "euro_impact": round(delta * per_year, 2),
            "target": "contracts",
        })
    return out


def _benchmark_insight(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Household categories above the benchmark, always with statistic, source and year."""
    out = []
    for r in rows:
        if (
            r.get("manual")
            or r.get("unit") != BENCH_MONTHLY_UNIT
            or r.get("band") != "above"
            or r.get("better")
        ):
            continue
        delta = float(r.get("user_value") or 0) - float(r.get("benchmark_value") or 0)
        if delta <= 0:
            continue
        out.append({
            "id": f"benchmark:{r.get('dimension')}:{r.get('year')}",
            "kind": "benchmark",
            "vars": {
                "label": str(r.get("label") or ""),
                "monthly": round(delta, 2),
                "statistic": "median" if r.get("statistic") == "median" else "mean",
                "source": str(r.get("publisher") or r.get("source_id") or ""),
                "ref_year": r.get("reference_year"),
            },
            "euro_impact": round(delta * 12, 2),
            "target": "benchmark",
        })
    return out


def plan_gaps(
    plan: BudgetPlan | None,
    booked: list[dict[str, Any]],
    windows: list[tuple[date, date] | None],
    persons: list[str] | None,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Shared fixed plan positions without a booking in each of the finished windows.

    ``windows`` are finished cycles (``cycle_windows`` previous ones); all of
    them must be known. Each is checked against the plan of the month it goes
    by (``household_summary.month_of_cycle``), as the summary does. Matching
    is the plan's own (``plan_match``).
    """
    from .const import OWNER_SHARED
    from .plan_match import assign_positions

    if plan is None or plan.is_empty() or not windows or any(w is None for w in windows):
        return []
    missing: dict[str, Any] | None = None
    last_month: tuple[int, int] | None = None
    for start, end in windows:  # type: ignore[misc]
        month = month_of_cycle(booked, (start, end), today)
        last_month = last_month or month
        active = [
            p for p in plan.active_positions(*month)
            if p.owner == OWNER_SHARED and p.kind == "fixed" and not getattr(p, "suspended", False)
            and p.effective_amount(*month) > 0
        ]
        in_window = [t for t in booked if (d := effective_day(t)) and start <= d <= end]
        # against the whole plan: a booking of another position is no booking of these
        got = assign_positions(in_window, plan.active_positions(*month), persons)
        unbooked = {p.id: p for p in active if not got.get(p.id)}
        missing = (
            unbooked if missing is None else {k: v for k, v in missing.items() if k in unbooked}
        )
    return [
        {
            "id": f"plan:{p.id}",
            "kind": "plan_unbooked",
            "vars": {"name": p.name},
            "euro_impact": round(p.effective_amount(*last_month) * 12, 2),  # type: ignore[misc]
            "target": "plan",
        }
        for p in (missing or {}).values()
    ]


def top_insight(
    contracts: list[dict[str, Any]],
    benchmark_rows: list[dict[str, Any]],
    gaps: list[dict[str, Any]],
    today: date,
) -> dict[str, Any] | None:
    """At most one evidence-based, neutral hint: the highest yearly euro impact.

    Sources (product-concept § Goals and reserves): an open price increase of
    a shared contract, a category above the benchmark, a shared plan position
    without a booking for ``INSIGHT_PLAN_CYCLES`` finished cycles. Never
    addressed at a person; the text key is ``home.insight.<kind>``.
    """
    found = [*_price_insight(contracts, today), *_benchmark_insight(benchmark_rows), *gaps]
    if not found:
        return None
    best = max(found, key=lambda h: h["euro_impact"])
    return {**best, "text_key": f"home.insight.{best['kind']}"}


def _insight(  # noqa: PLR0913
    inputs: dict[str, Any],
    transactions: list[dict[str, Any]],
    *,
    plan: BudgetPlan | None,
    plan_people: list[str],
    persons: list[dict[str, Any]] | None,
    today: date,
) -> dict[str, Any] | None:
    from .household_summary import cycle_windows

    booked = [t for t in transactions if t.get("_status", "booked") == "booked"]
    windows = cycle_windows(booked, today, persons)[0]
    gaps = plan_gaps(plan, booked, windows[1 : 1 + INSIGHT_PLAN_CYCLES], plan_people, today)
    return top_insight(
        inputs.get("contracts") or [], inputs.get("benchmark") or [], gaps, today
    )


def _display_name(person: str, persons: list[dict[str, Any]] | None) -> str:
    """Nickname of a person (``display_name``), falling back to the stable ``name``."""
    for cfg in persons or []:
        if str(cfg.get("name") or "") == person:
            return str(cfg.get("display_name") or "").strip() or person
    return person


def _plan_has_costs(plan: BudgetPlan | None, plan_month: tuple[int, int]) -> bool:
    """Whether the plan names a cost for that month: income alone plans no spending."""
    return plan is not None and any(p.effective_amount(*plan_month) for p in plan.positions)


def _fixed_contracts(contracts: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """The running contracts and subscriptions (what ``contract_totals`` calls fixed)."""
    return [
        c for c in contracts or []
        if not c.get("candidate") and c.get("status") != "ended"
        and c.get("kind", "contract") in ("contract", "subscription")
    ]


def _contract_costs(
    contracts: list[dict[str, Any]] | None, person: str | None, shared_part: float = 0.0
) -> float:
    """Monthly cost of the running contracts: the household's, or one person's own
    plus their part of the shared ones."""
    total = 0.0
    for c in _fixed_contracts(contracts):
        monthly = float(c.get("annual_total", c.get("annual_cost")) or 0) / 12
        if person is None or c.get("owner") == person:
            total += monthly
        elif c.get("owner") == POT_OWNER_SHARED:
            total += monthly * shared_part
    return total


def _person_budget(  # noqa: PLR0913
    person: str,
    bookings: list[dict[str, Any]],
    plan: BudgetPlan | None,
    cycle: tuple[date, date],
    plan_month: tuple[int, int],
    split_options: tuple | None = None,
    contracts: list[dict[str, Any]] | None = None,
    plan_people: list[str] | None = None,
) -> dict[str, Any]:
    """The person's own Spielraum for the cycle (own items only, plan sign).

    ``plan``: the pocket money the configured split leaves the person in
    ``plan_month`` (the month the cycle goes by,
    ``household_summary.month_of_cycle``, never the calendar month of today),
    so after their part of the shared costs and their own ones, plus their own
    buffers, whose spending still counts in ``spent``; never below 0. ``spent``
    skips bookings in categories an own fixed position already covers (they
    are inside the fixed costs, counting them again would eat the Spielraum
    twice).
    ``contracts`` (the plan has an income but no costs yet): its free money
    would be the whole income, so the known ``contracts`` stand in for the
    fixed costs. ``budget`` is that income less the person's own contracts and
    their part of the shared ones (``fixed``); ``spent`` is everything else of
    their own plus their part of the household's other spending.
    ``history`` (the person is in no plan, it has no income, or its split does
    not work out): own income received in the cycle (previous cycle when none yet)
    against all own spending; ``income_window`` says which of the two.
    """
    start, end = cycle

    def _own_spent(skip: set[str]) -> float:
        return sum(
            b["amount"]
            for b in bookings
            if b["owner"] == person and _expense(b) and not b["pending"]
            and b["category"] not in skip and start <= b["date"] <= end
        )

    def _result(budget: float, spent: float, source: str, **extra: Any) -> dict[str, Any]:
        return {
            "budget": round(budget, 2),
            "spent": round(spent, 2),
            "remaining": round(budget - spent, 2),
            "source": source,
            **extra,
        }

    split = None
    if (
        plan is not None
        and not plan.is_empty()
        and person in plan.persons
        and plan.income_net_total() > 0
    ):
        from .household import plan_split

        try:
            split = plan_split(plan, *plan_month, split_options).get(person)
        except Exception:  # noqa: BLE001 - a broken split must not break Start
            _LOGGER.debug("Split of the plan failed", exc_info=True)
    if split is not None and contracts is not None and not _plan_has_costs(plan, plan_month):
        from .household import shared_share

        seen = list(dict.fromkeys([*(plan_people or []), person]))
        part = shared_share(plan, person, seen, split_options, *plan_month)
        fixed_costs = _contract_costs(contracts, person, part)
        paid = {k for c in _fixed_contracts(contracts) for k in c.get("ledger_ids") or ()}
        spent = sum(
            b["amount"] * (1.0 if b["owner"] == person else part)
            for b in bookings
            if b["owner"] in (person, POT_OWNER_SHARED) and _expense(b) and not b["pending"]
            and b["key"] not in paid and start <= b["date"] <= end
        )
        return _result(
            max(0.0, split.spielgeld - fixed_costs), spent, "contracts",
            fixed=round(fixed_costs, 2), income=round(split.spielgeld, 2),
        )
    if split is not None:
        fixed = {
            p.category
            for p in plan.positions_for(person)
            if p.kind == POSITION_KIND_FIXED and p.is_active(*plan_month)
        }
        budget = split.spielgeld + plan.buffer_total(*plan_month, owner=person)
        return _result(max(0.0, budget), _own_spent(fixed), "plan")

    span = (end - start).days + 1
    prev = (start - timedelta(days=span), start - timedelta(days=1))
    own_income = _incomes([b for b in bookings if b["owner"] == person], person)
    budget = sum(a for d, a in own_income if start <= d <= end)
    income_window = "current"
    if budget <= 0:
        budget = sum(a for d, a in own_income if prev[0] <= d <= prev[1])
        income_window = "previous"
    return _result(budget, _own_spent(set()), "history", income_window=income_window)


HISTORY_CYCLES = 6


def _past_cycles(
    cycle_at: Any, current: tuple[date, date], booking_dates: list[date]
) -> list[tuple[date, date]]:
    """Up to ``HISTORY_CYCLES`` finished cycles before ``current``, ascending.

    Walks back with the same rule as the current cycle and stops where the rule
    stops being contiguous or where the cached bookings begin.
    """
    if not booking_dates:
        return []
    earliest = min(booking_dates)
    out: list[tuple[date, date]] = []
    nxt_start = current[0]
    for _ in range(HISTORY_CYCLES):
        s, e = cycle_at(nxt_start - timedelta(days=1))
        if e != nxt_start - timedelta(days=1) or s >= nxt_start or e < earliest:
            break
        out.append((s, e))
        nxt_start = s
    out.reverse()
    return out


def build_home(  # noqa: PLR0912, PLR0915
    *,
    accounts: list[dict[str, Any]],
    transactions: list[dict[str, Any]],
    plan: BudgetPlan | None,
    pots: list[Pot],
    recurring: list[dict[str, Any]] | None,
    banks: list[dict[str, Any]] | None,
    as_of: datetime | None,
    now: datetime,
    person: str | None,
    view: str,
    horizon: str,
    persons: list[dict[str, Any]] | None = None,
    week_answered: int = 0,
    suggest: Any = None,
    include_questions: bool = False,
    include_recent: bool = False,
    refund_allocations: dict[str, dict[str, float]] | None = None,
    year_inputs: dict[str, Any] | None = None,
    goals: list[dict[str, Any]] | None = None,
    insight_inputs: dict[str, Any] | None = None,
    contracts: list[dict[str, Any]] | None = None,
    split_options: tuple | None = None,
    refresh_schedule: tuple[int, int] | None = (
        DEFAULT_DAILY_REFRESH_HOUR,
        DEFAULT_DAILY_REFRESH_MINUTE,
    ),
) -> dict[str, Any]:
    """Assemble the home contract. ``view`` degrades to household without a person.

    ``include_recent`` says the caller is an HA admin: only then does any row
    list name individual bank bookings (booked or pending). ``contracts``:
    the contract view (``async_contracts``), where the costs still to come are
    read from; without it the monthly ``recurring`` patterns stand in.
    """
    today = now.date()
    # Refunds are netted over the booked lines alone, as the summary and the
    # sensors do; a pending line must not decide where a booked credit goes.
    counted = counted_transactions(transactions, accounts, include_pending=True)
    pending = [t for t in counted if t.get("_status", "booked") != "booked"]
    booked = [t for t in counted if t.get("_status", "booked") == "booked"]
    transactions = pending + net_counted(booked, refund_allocations)
    plan_people = plan_persons(plan, accounts)
    user_mapped = bool(person)

    def seen_contracts(rows: Any) -> list[dict[str, Any]]:
        # an admin sees every contract, a member the ones of the contracts tab
        return [c for c in rows or [] if include_recent or visible_to(c, viewer_person)]

    persons_cfg = persons
    banks = banks or []
    if horizon not in HORIZONS:
        horizon = "cycle"
    viewer_person = person or None  # the caller's person, kept for every view
    if view != "person" or not person:
        view, person = "household", None

    active = ActivePositions(plan)
    all_bookings = [
        b for tx in transactions if (b := _booking(tx, today, plan, plan_people, active))
    ]
    mark_remainder(all_bookings, pots, active)
    scope_owner = person  # None = whole household
    scope = [b for b in all_bookings if scope_owner is None or b["owner"] == scope_owner]

    # --- cycle ---------------------------------------------------------
    # One rule for the current cycle and for the history: ``cycle_at(day)`` is
    # the cycle containing ``day``.
    anchor: str | None
    # The household's salaries, in both views: shared goals and the plan month
    # always go by the household cycle (``household_summary``).
    by_person: dict[str, list] = defaultdict(list)
    for b in all_bookings:
        if b["owner"] not in (POT_OWNER_SHARED, OWNER_OPEN):
            by_person[b["owner"]].extend(_salaries([b], b["owner"]))
    hh_starts = [s for s, _ in household_starts(dict(by_person))]
    if view == "person":
        incomes = _salaries(all_bookings, person)
        starts = salary_starts(incomes)
        anchor = person if starts else None
        rule = "person_highest_income" if starts else "calendar_fallback"
    else:
        _s, _e, anchor = household_cycle(dict(by_person), today)
        starts = hh_starts
        rule = "household_7_day" if starts else "calendar_fallback"

    from .setup_wizard import payday_cycle, person_payday

    # A payday the user confirmed in the setup wizard is the next best anchor
    # while no salary is seen in the bookings: the person's own, or the
    # earliest confirmed one for the household.
    all_paydays = [d for p in persons or [] if (d := person_payday(p))]
    payday_days: list[date] = []
    if not starts:
        payday_days = [
            d
            for p in persons or []
            if (view != "person" or p.get("name") == person) and (d := person_payday(p))
        ]
        if payday_days:
            rule = "payday_confirmed"

    def household_at(day: date) -> tuple[date, date]:
        if hh_starts:
            s, e, _a = household_cycle(dict(by_person), day)
            return s, e
        if all_paydays:
            return payday_cycle(min(all_paydays), day)
        return calendar_cycle(day)

    def cycle_at(day: date) -> tuple[date, date]:
        if view != "person":
            return household_at(day)
        if starts:
            return person_cycle(incomes, day)
        if payday_days:
            return payday_cycle(min(payday_days), day)
        return calendar_cycle(day)

    start, end = cycle_at(today)
    cycle = (start, end)
    household_window = household_at(today)  # == cycle in the household view
    # The plan month that goes with the cycle: the month the year view files
    # it under, as summary and plan-vs-actual name it (one period rule). That
    # sequence holds household cycles only; a person's own cycle that differs
    # from the household's (another payday, no salary of their own) is no
    # entry of it and goes by its own month, never by the household cycle its
    # start happens to fall in.
    if cycle == household_window:
        plan_month = month_of_cycle(transactions, cycle, today)
    else:
        plan_month = month_of_window(cycle)

    # --- pots ----------------------------------------------------------
    if view == "person":
        visible = [p for p in pots if p.owner == person]
    else:
        visible = [p for p in pots if p.is_shared]
    past_cycles = _past_cycles(cycle_at, cycle, [b["date"] for b in scope])
    status_by_id = {p.id: pot_status(p, _pot_bookings(p, scope), cycle, today) for p in pots}
    pot_rows = [
        {
            "id": p.id,
            "name": p.name,
            "owner": p.owner,
            "balance": status_by_id[p.id]["balance"],
            "per_day": status_by_id[p.id]["per_day_typical"],
            "status": status_by_id[p.id]["status"],
            "kind": p.kind,
            "cycle_budget": status_by_id[p.id]["cycle_budget"],
            "spent": status_by_id[p.id]["spent"],
            "carry_in_week": status_by_id[p.id]["carry_in_week"],
            "carry_decision": status_by_id[p.id]["carry_decision"],
            "week_start": week_bounds(today)[0].isoformat(),
            "history": pot_cycle_history(p, _pot_bookings(p, scope), past_cycles),
            "category_keys": list(p.category_keys),
        }
        for p in visible
        if p.kind == POT_KIND_SPEND
    ]
    reserves = [
        {
            "id": p.id,
            "name": p.name,
            "owner": p.owner,
            "balance": status_by_id[p.id]["balance"],
            "per_day": status_by_id[p.id]["per_day_typical"],
            "cycle_budget": status_by_id[p.id]["cycle_budget"],
            "kind": POT_KIND_RESERVE,
        }
        for p in visible
        if p.kind == POT_KIND_RESERVE
    ]

    # Scope pots feeding the headline numbers (household: everybody's, as totals).
    scope_pots = [p for p in pots if scope_owner is None or p.owner == scope_owner]
    scope_spend = [p for p in scope_pots if p.kind == POT_KIND_SPEND]
    head = _agg([status_by_id[p.id] for p in scope_spend])

    # A payment to an account holder's own name is an own transfer, never a
    # question (same middle-name tolerant rule contracts use since 0.20.2).
    own_names = own_account_names(accounts)
    candidates = [
        {"merchant": b["merchant"], "display": b["display"], "owner_rule": b["owner_rule"],
         "amount": b["bank_amount"],
         "date": b["date"], "lid": b["lid"], "account": b["account"],
         "account_key": b["account_key"],
         "ref": f"{b['account_key']}|{b['lid']}" if b["lid"] else "",
         "counterparty": b["counterparty"], "counter_iban": b["counter_iban"], "text": b["text"]}
        for b in scope
        if _expense(b) and b["bank_amount"] < 0 and not b["pending"] and b["category"] == "other"
        and cycle[0] <= b["date"] <= cycle[1]
        and not is_own_name(str(b["counterparty"]).lower(), own_names)
    ]
    questions, questions_total = select_questions(
        candidates, week_answered=week_answered, suggest=suggest,
        history=merchant_history([b for b in scope if _expense(b) and not b["pending"]]),
    )

    out: dict[str, Any] = {
        "view": view,
        "person": (
            {"id": person, "name": person, "display_name": _display_name(person, persons_cfg)}
            if person
            else None
        ),
        "viewer_person": viewer_person,
        "horizon": horizon,
        "freshness": _freshness(as_of, now, banks, refresh_schedule),
        "alerts": _alerts(banks),
        "questions_open": len(questions),
        "questions_total": questions_total,
        "cycle": {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "days": cycle_days(cycle),
            "day": min(max((today - start).days + 1, 0), cycle_days(cycle)),
            "anchor": anchor,
            "rule": rule,
            # the household's cycle, the one /household_summary counts
            "household_start": household_window[0].isoformat(),
            "household_end": household_window[1].isoformat(),
        },
        "status": head["status"],
        "remaining": head["balance"],
        "pots": pot_rows,
        # The scope's totals of the cycle: counted, netted bookings split by
        # counted.is_income_line, as household_summary.figures does.
        "totals": {
            "income": round(sum(a for d, a in _incomes(scope, None) if start <= d <= end), 2),
            "expenses": round(
                sum(
                    b["amount"]
                    for b in scope
                    if _expense(b) and not b["pending"] and start <= b["date"] <= end
                ),
                2,
            ),
        },
    }

    if include_questions:
        out["questions"] = questions  # internal: admin question list, not in the public home view

    if view == "person" and person:
        out["person_budget"] = _person_budget(
            person, all_bookings, plan, cycle, plan_month, split_options,
            contracts=None if contracts is None else seen_contracts(contracts),
            plan_people=plan_people,
        )

    out["setup"] = setup_block(accounts, persons_cfg, len(pots), user_mapped=user_mapped)

    if view == "household":
        # Money on accounts nobody owns yet: named, instead of passing as shared.
        open_rows = [
            b
            for b in scope
            if b["owner"] == OWNER_OPEN and not b["pending"] and start <= b["date"] <= end
        ]
        out["unassigned"] = {
            "income": round(sum(a for _d, a in _incomes(open_rows, None)), 2),
            "expenses": round(sum(b["amount"] for b in open_rows if _expense(b)), 2),
        }
        persons = sorted({p.owner for p in pots if not p.is_shared})
        out["persons"] = [
            {
                "id": name,
                "name": name,
                **{
                    k: _agg([status_by_id[p.id] for p in pots if p.owner == name and p.kind == POT_KIND_SPEND])[k]
                    for k in ("budget", "spent", "balance", "status")
                },
            }
            for name in persons
        ]

    # Items still to come: pending bookings + expected recurring costs.
    owner_by_creditor: dict[str, str] = {}
    position_by_creditor: dict[str, str] = {}
    for tx in transactions:  # newest first: first hit is the latest
        name = str(tx.get("creditorName") or "").strip().lower()
        if name and name not in owner_by_creditor:
            b = _booking(tx, today, plan, plan_people, active)
            if b:
                owner_by_creditor[name] = b["owner"]
                position_by_creditor[name] = b["position_owner"]
    to_come = [
        b
        for b in all_bookings
        if b["pending"] and _expense(b) and b["bank_amount"] < 0 and (scope_owner is None or b["owner"] == scope_owner)
    ]
    due_rows = (
        _upcoming_recurring(recurring or [], owner_by_creditor, today, end)
        if contracts is None
        else _upcoming_contracts(contracts, today, end, viewer_person)
    )
    expected = [
        {
            **r,
            "position_owner": position_by_creditor.get(
                str(r.get("creditor") or r["label"]).strip().lower(), ""
            ),
        }
        for r in due_rows
        if scope_owner is None or r["owner"] == scope_owner
    ]
    mark_remainder(expected, pots, active)

    def _own_by_day(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # Household: other persons' items stay private, only shared ones carry a label.
        return sorted(
            (b for b in items if view == "person" or b["owner"] == POT_OWNER_SHARED),
            key=lambda b: (b["date"], b["label"]),
        )

    # ``future`` is what the sums read; ``listed`` what the caller's rows may
    # name: an individual bank booking is for admins only.
    future = _own_by_day([*to_come, *_without_pending_twin(expected, to_come)])
    listed = future if include_recent else _own_by_day(
        _member_future(to_come, [e for e in expected if not e.get("hidden")])
    )

    def _item(b: dict[str, Any]) -> dict[str, Any]:
        return {
            "date": b["date"].isoformat(),
            "label": b["label"],
            "amount": round(b["amount"], 2),
            "pending": bool(b["pending"]),
        }

    if include_recent and horizon == "cycle":
        out["recent"] = _recent(scope if view == "person" else
                                [b for b in scope if b["owner"] == POT_OWNER_SHARED], today)

    if horizon == "today":
        spent_today = sum(
            b["amount"]
            for b in scope
            if _expense(b) and not b["pending"] and b["date"] == today
            and any(in_pot(p, b) for p in scope_spend)
        )
        out["today"] = {
            "spent": round(spent_today, 2),
            "daily_budget": head["per_day"],
            "can_spend": max(0.0, head["balance"]),
        }

    if horizon == "week":
        week_bookings: list[dict[str, Any]] = []
        seen: set[int] = set()
        for p in scope_spend:
            for b in _pot_bookings(p, scope):
                if not b["pending"] and id(b) not in seen:
                    seen.add(id(b))
                    week_bookings.append(b)
        week_bookings += [b for b in future if week_bounds(today)[0] <= b["date"] <= week_bounds(today)[1]]
        out["week"] = week_status(scope_spend, week_bookings, cycle, today)
        if not include_recent:
            rows = _fold_pending(
                upcoming_items(listed, scope_spend, today, week_bounds(today)[1]), today
            )
            out["week"]["upcoming"].update(items=rows[:UPCOMING_TOP_N], count=len(rows))

    if horizon in ("cycle", "year"):
        rows = [_item(b) for b in listed if b["date"] <= end]
        if not include_recent:
            rows = _fold_pending(rows, today)
        out["next"] = rows[:NEXT_TOP_N]
        out["next_total"] = len(rows)
        out["next_all"] = rows[:NEXT_MAX]
        out["did_you_know"] = _did_you_know(scope if view == "person" else
                                            [b for b in scope if b["owner"] == POT_OWNER_SHARED],
                                            cycle, today)
        out["reserves"] = reserves
        covered: bool | None = None
        if plan is not None and not plan.is_empty():
            fixed: float | None = plan.fixed_total(*plan_month, owner=person)
            out["plan_costs"] = _plan_has_costs(plan, plan_month)
            if not out["plan_costs"]:
                # An income alone "covered" everything: ask the known contracts instead.
                part = 0.0
                if person:
                    from .household import shared_share

                    people = list(dict.fromkeys([*plan_people, person]))
                    part = shared_share(plan, person, people, split_options, *plan_month)
                # The household's answer is the same for everyone, from every
                # contract: like the plan's total it is one yes or no, no amount.
                known = seen_contracts(contracts) if person else contracts
                fixed = _contract_costs(known, person, part) or None
            income = sum(a for d, a in _incomes(scope, None) if cycle[0] <= d <= cycle[1])
            if income <= 0:
                income = plan.income_net(person) if person else plan.income_net_total()
            covered = None if fixed is None else income >= fixed
        out["fixed_costs_covered"] = covered

    if horizon == "cycle":
        # Cache-only inputs for notify.detect_projected_shortfall: the visible
        # spend pots (household: shared, person: own) and their debits to come.
        spend_visible = [p for p in visible if p.kind == POT_KIND_SPEND]
        out["projection"] = pot_projection(
            spend_visible, [status_by_id[p.id] for p in spend_visible], future, end
        )

    if horizon == "cycle" and goals:
        out["goals"] = _goal_rows(
            goals, transactions, plan=plan, recurring=recurring, plan_people=plan_people,
            window=cycle, household_window=household_window, today=today, person=person,
            reserves=reserves, split_options=split_options, plan_month=plan_month,
        )

    if view == "household" and horizon == "cycle" and insight_inputs is not None:
        out["insight"] = _insight(
            {**insight_inputs, "contracts": seen_contracts(insight_inputs.get("contracts"))}, transactions,
            plan=plan, plan_people=plan_people, persons=persons_cfg, today=today,
        )

    if view == "household" and horizon in ("cycle", "year"):
        # F1: who owes whom between the persons and the household this cycle.
        from .household_settle import settlement_balances
        from .household_summary import Classifier as _Clf

        out["settlement"] = {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "balances": settlement_balances(
                [t for t in transactions if t.get("_status", "booked") == "booked"],
                _Clf(plan, recurring, None, plan_people),
                cycle,
                refund_flows(booked, refund_allocations),
            ),
        }

    if horizon == "year":
        # The year is its own pure module: one counting rule, windows from the
        # household summary, owners from the one chain (``year_view``).
        from .household_summary import Classifier
        from .year_view import build_year

        extra = year_inputs or {}
        out["year"] = build_year(
            txs=transactions,
            plan=plan,
            clf=Classifier(plan, recurring, None, plan_people),
            persons=persons_cfg,
            today=today,
            view=view,
            person=person,
            contracts=seen_contracts(extra.get("contracts")),
            is_admin=include_recent,
            ledger_earliest=extra.get("ledger_earliest"),
            split_options=extra.get("split_options") or split_options,
            benchmark_teaser=extra.get("benchmark_teaser") if include_recent else None,
            review=extra.get("review") if include_recent else {
                "reviewed_at": (extra.get("review") or {}).get("reviewed_at")
            },
        )

    return out
