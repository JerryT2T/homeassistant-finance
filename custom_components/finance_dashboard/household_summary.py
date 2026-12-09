"""Honest household numbers per income cycle (``GET .../household_summary``).

Pure assembly from cached data - no I/O, no clock, never a bank call.

What is counted (and what is not):

- What counts is decided by :mod:`counted` for every view alike: own-account
  transfers, PayPal mirrors and pending lines do not. Refunds are netted into
  the expense they belong to and are no income.
- A credit in a spending category (a shop's or utility's credit) reduces that
  category's expenses.

Ownership of an expense resolves in the fixed chain: the account's owner is the
default, a matched plan position overrides it, a user correction overrides
both (:mod:`plan_match`). Fixed = the booking belongs to a recurring series or a plan position of
kind ``fixed``; everything else is variable.

Sign convention: every figure in this payload is a positive magnitude
(expenses positive, ``surplus = income - expenses``).

Privacy: the payload only carries aggregates, never booking lists. For a
non-admin viewer (or the person view) other persons' personal accounts appear
as totals only (``restricted: true``) and their categories are left out.
"""

from __future__ import annotations

import calendar
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta
from itertools import pairwise
from typing import Any

from .budget_plan import BudgetPlan
from .const import OWNER_SHARED, POSITION_KIND_FIXED
from .counted import (
    amount_of,
    counted_transactions,
    income_payer,
    is_income_line,
    is_salary_candidate,
    net_counted,
    paypal_account_ids,
)
from .cycle import calendar_cycle, household_cycle, household_starts, typical_length
from .ownership import resolve_owner_detail
from .plan_match import ActivePositions, best_position
from .text_norm import counterparty_name
from .tx_dates import effective_day

CYCLES = ("current", "previous")
MONTH_ANCHOR_DAY = 15
# A cycle is about a month; a span longer than this (two cycles merged, an
# overdue salary) gets its plan budget scaled to its length.
SPAN_MAX_DAYS = 35
AVG_MONTH_DAYS = 365.25 / 12
OWNER_OPEN = "open"
__all__ = ["counted_transactions", "paypal_account_ids"]  # the shared rule, re-exported


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


_amount = amount_of


def _day(tx: dict[str, Any]) -> date | None:
    return effective_day(tx)


def _name(tx: dict[str, Any]) -> str:
    return " ".join(counterparty_name(tx).lower().split())


def owner_of(tx: dict[str, Any]) -> str:
    """Account default owner: person, ``shared`` or ``open`` (unassigned)."""
    if tx.get("_account_type") == "shared":
        return OWNER_SHARED
    return str(tx.get("_account_person") or "") or OWNER_OPEN


def pending_debits(transactions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Pending expenses: proof of life for contract series, never amounts (#115)."""
    out = []
    for t in transactions:
        if t.get("_status") != "pending":
            continue
        try:
            if float((t.get("transactionAmount") or {}).get("amount", 0)) < 0:
                out.append(t)
        except (TypeError, ValueError):
            continue
    return out


# ---------------------------------------------------------------------------
# cycle windows
# ---------------------------------------------------------------------------


def _prev_month_window(start: date) -> tuple[date, date]:
    return calendar_cycle(start - timedelta(days=1))


def person_incomes(transactions: list[dict[str, Any]]) -> dict[str, list[tuple]]:
    """Per person the credits that may open a cycle: ``(day, amount, payer)``."""
    by_person: dict[str, list[tuple]] = defaultdict(list)
    for tx in transactions:
        day = _day(tx)
        if (
            day
            and tx.get("_status", "booked") == "booked"
            and is_salary_candidate(tx)
            and owner_of(tx) not in (OWNER_SHARED, OWNER_OPEN)
        ):
            by_person[owner_of(tx)].append((day, _amount(tx), income_payer(tx)))
    return dict(by_person)


def _payday_windows(
    persons: list[dict[str, Any]] | None, today: date
) -> list[tuple[date, date]] | None:
    """Current and earlier cycles from a payday confirmed in the setup wizard."""
    from .setup_wizard import payday_cycle, person_payday

    days = [d for p in persons or [] if (d := person_payday(p))]
    if not days:
        return None
    cur = payday_cycle(min(days), today)
    prev = payday_cycle(min(days), cur[0] - timedelta(days=1))
    return [cur, prev, payday_cycle(min(days), prev[0] - timedelta(days=1))]


def cycle_windows(
    transactions: list[dict[str, Any]],
    today: date,
    persons: list[dict[str, Any]] | None = None,
) -> tuple[list[tuple[date, date] | None], str, str | None]:
    """``([current, previous, before], rule, anchor)`` windows (None = unknown).

    ``today`` selects the cycle: any day inside it. ``transactions`` are the
    counted ones, so every view derives the same windows.
    """
    by_person = person_incomes(transactions)
    starts = [s for s, _ in household_starts(by_person)]
    ordered = sorted(starts)
    if not starts or today < ordered[0]:  # before the first known salary, too
        confirmed = _payday_windows(persons, today) if not starts else None
        if confirmed:
            return list(confirmed), "payday_confirmed", None
        cur = calendar_cycle(today)
        prev = _prev_month_window(cur[0])
        return [cur, prev, _prev_month_window(prev[0])], "calendar_fallback", None
    start, end, anchor = household_cycle(by_person, today)
    idx = ordered.index(start)
    windows: list[tuple[date, date] | None] = [(start, end)]
    for back in (1, 2):
        i = idx - back
        windows.append((ordered[i], ordered[i + 1] - timedelta(days=1)) if i >= 0 else None)
    return windows, "household_7_day", anchor


def closed_windows(
    transactions: list[dict[str, Any]],
    today: date,
    persons: list[dict[str, Any]] | None = None,
    n: int = 3,
) -> list[tuple[date, date]]:
    """The last ``n`` finished cycles (ending before ``today``), oldest first.

    Walked back with :func:`cycle_windows` itself, so the source and the
    fallback order (detected salaries, then a confirmed payday, then calendar
    months) are the ones every other view uses; ``cycle_windows`` alone gives
    only two finished cycles, too few for a history average. Calendar months
    count only while no salary is known at all: once one is, the walk stops at
    the first salary, because the stand-in before it holds spending but not the
    income that opened its real cycle (which lies before the ledger), and an
    average over it would read a pseudo-cycle as a finished one. Whether the
    ledger covers a window is the caller's question (``year_view.covers``).
    """
    salary_known = bool(household_starts(person_incomes(transactions)))
    out: list[tuple[date, date]] = []
    probe = today
    later: date | None = None  # start of the cycle after the one probed
    for _ in range(max(0, n) + 1):
        if len(out) >= n:
            break
        windows, rule, _anchor = cycle_windows(transactions, probe, persons)
        if salary_known and rule == "calendar_fallback":
            break  # before the first salary: no finished cycle, only a stand-in
        window = windows[0]
        if window is None:
            break
        start, end = window
        if later is not None:
            end = min(end, later - timedelta(days=1))
        if start <= end < today:
            out.append((start, end))
        later = start
        probe = start - timedelta(days=1)
    return list(reversed(out))


MonthCycle = tuple[tuple[int, int], tuple[date, date], str | None]


def _month_sequence(
    transactions: list[dict[str, Any]], year: int, today: date | None
) -> list[MonthCycle] | None:
    """``[((month, year), window, anchor)]`` from the real cycle sequence, ascending.

    Covers at least ``year - 1`` to ``year + 1``. The sequence is always built
    from the same origin (the month before the first salary, or earlier) and
    looks one year ahead, so the month a cycle goes by does not depend on which
    year asks: December's year view and January's next year file a cycle at
    the turn of the year under the same month. Before the first known salary the calendar
    months stand in, the month holding that salary ending the day before it, so
    no day is in two cycles. Every cycle goes by exactly one month
    (:func:`month_of_window`), with two corrections for a payday pushed past the
    15th by a weekend: a cycle that would leave the month before it without a
    cycle goes by that month when it starts in it; and of two consecutive cycles
    of the same month the later one goes by the month after when that month is
    free and the cycle ends in it. Only when neither applies are the two merged
    into one span, never dropped. ``None`` without any household start.
    """
    starts = sorted(household_starts(person_incomes(transactions)))
    if not starts:
        return None
    first = starts[0][0]
    lo = min(date(year - 1, 1, 1), _first_of(_month_index((first.month, first.year)) - 1))
    hi = date(year + 1, 12, 31)
    # (start, end, anchor, end the month is judged by)
    seq: list[tuple[date, date, str | None, date]] = []
    cursor = lo
    while cursor < first and cursor <= hi:
        _s, month_end = calendar_cycle(cursor)
        end = min(month_end, first - timedelta(days=1))
        seq.append((cursor, end, None, end))
        cursor = month_end + timedelta(days=1)
    for (a, who), (b, _who) in pairwise(starts):
        seq.append((a, b - timedelta(days=1), who, b - timedelta(days=1)))
    last, who = starts[-1]
    projected = last + timedelta(days=typical_length([s for s, _ in starts]) - 1)
    # An overdue next salary stretches the open cycle (as ``household_cycle``
    # does), but the month it goes by stays the one of its expected length.
    end = max(projected, today) if today is not None else projected
    seq.append((last, end, who, projected))

    # (month index, start, end, anchor); month index = year * 12 + month - 1
    cycles = [
        (_month_index(month_of_window((s, judged))), s, e, anchor)
        for s, e, anchor, judged in seq
        if not (e < lo or s > hi)
    ]
    out: list[list[Any]] = []
    for i, (natural, s, e, anchor) in enumerate(cycles):
        taken = out[-1][0] if out else None
        month = natural
        if (
            anchor is not None
            and taken is not None
            and natural - taken >= 2
            and _first_of(natural - 1) <= s < _first_of(natural)
        ):
            month = natural - 1  # the month before would stay empty: the cycle starts in it
        if taken != month:
            out.append([month, s, e, anchor])
            continue
        prev = out[-1]
        upcoming = cycles[i + 1][0] if i + 1 < len(cycles) else None
        if (
            anchor is not None
            and (upcoming is None or upcoming > month + 1)
            and e >= _first_of(month + 1)
        ):
            out.append([month + 1, s, e, anchor])  # the later one by the free month it ends in
        else:
            prev[1], prev[2], prev[3] = min(prev[1], s), max(prev[2], e), prev[3] or anchor
    return [((idx % 12 + 1, idx // 12), (s, e), anchor) for idx, s, e, anchor in out]


def _month_index(key: tuple[int, int]) -> int:
    """``(month, year)`` as a count of months, so neighbours differ by one."""
    month, year = key
    return year * 12 + month - 1


def _first_of(index: int) -> date:
    """First day of the month :func:`_month_index` counted."""
    return date(index // 12, index % 12 + 1, 1)


def windows_of_year(
    transactions: list[dict[str, Any]],
    year: int,
    persons: list[dict[str, Any]] | None = None,
    today: date | None = None,
) -> dict[int, tuple[date, date]]:
    """``{month: window}`` of ``year``, each cycle in exactly one month.

    Built from the household's consecutive cycles, so no day is counted twice
    and no cycle is lost when payday drifts across the 15th. A month no cycle
    goes by (a skipped salary, the future) is absent. Without a known salary
    the payday confirmed in the wizard, else the calendar month, stands in.
    """
    seq = _month_sequence(transactions, year, today)
    if seq is not None:
        return {m: w for (m, y), w, _a in seq if y == year}
    out: dict[int, tuple[date, date]] = {}
    for month in range(1, 13):
        window = cycle_windows(transactions, date(year, month, MONTH_ANCHOR_DAY), persons)[0][0]
        if window is not None and month_of_window(window) == (month, year):
            out[month] = window
    return out


def window_of_month(
    transactions: list[dict[str, Any]],
    month: int,
    year: int,
    persons: list[dict[str, Any]] | None = None,
    today: date | None = None,
) -> tuple[list[tuple[date, date] | None], str, str | None]:
    """The cycle a month name stands for: the one :func:`windows_of_year` gives it.

    A salary on the 29th opens "next month's" cycle, one on the 1st its own, so
    a month selection means the same period as the panel and the year view.
    A month no cycle goes by (merged into its neighbour, or not begun yet) gets
    the cycle that holds its 15th, else the latest one: a window that already
    goes by another month, which :func:`month_of_cycle` names, never a second
    copy of it under this month's name. Only without any salary the cycle
    holding the 15th stands in.
    """
    probe = date(year, month, MONTH_ANCHOR_DAY)
    seq = _month_sequence(transactions, year, today)
    if seq is None:
        return cycle_windows(transactions, probe, persons)
    keys = [key for key, _w, _a in seq]
    if (month, year) in keys:
        idx = keys.index((month, year))
    else:
        idx = next(
            (i for i, (_k, (s, e), _a) in enumerate(seq) if s <= probe <= e), len(seq) - 1
        )
    windows: list[tuple[date, date] | None] = [
        seq[idx - back][1] if idx - back >= 0 else None for back in (0, 1, 2)
    ]
    anchor = seq[idx][2]
    return windows, "household_7_day" if anchor else "calendar_fallback", anchor


def month_of_cycle(
    transactions: list[dict[str, Any]],
    window: tuple[date, date],
    today: date | None = None,
) -> tuple[int, int]:
    """``(month, year)`` the year view files ``window`` under (:func:`windows_of_year`).

    The entry of the cycle sequence whose span holds the window's start, so the
    summary, plan against actual and the review name a cycle by the same month
    as the year view, also when a payday pushed past the 15th moved it to the
    month before. Without any known salary :func:`month_of_window` decides.
    """
    for key, (s, e), _a in _month_sequence(transactions, window[0].year, today) or []:
        if s <= window[0] <= e:
            return key
    return month_of_window(window)


def year_span(
    transactions: list[dict[str, Any]],
    year: int,
    persons: list[dict[str, Any]] | None,
    today: date,
) -> tuple[date, date]:
    """The span of ``year``'s cycles up to ``today``: what the year view counts.

    From the first cycle :func:`windows_of_year` files under ``year`` (a salary
    at the end of December opens January's) to ``today``, or to the end of the
    year's last cycle when the next year's has already begun. The calendar year
    so far stands in until the first cycle of the year begins.
    """
    begun = [
        w for w in windows_of_year(transactions, year, persons, today).values() if w[0] <= today
    ]
    if not begun:
        return date(year, 1, 1), today
    return min(s for s, _ in begun), min(today, max(e for _, e in begun))


def scale_plan_to_span(amount: float, window: tuple[date, date]) -> float:
    """One month's plan ``amount`` for ``window``: scaled to its length past
    :data:`SPAN_MAX_DAYS` (two cycles merged, an overdue salary), else as is."""
    span = (window[1] - window[0]).days + 1
    if span <= SPAN_MAX_DAYS:
        return amount
    return round(amount * span / AVG_MONTH_DAYS, 2)


def month_of_window(window: tuple[date, date]) -> tuple[int, int]:
    """``(month, year)`` a cycle goes by: the first 15th inside it, else its middle."""
    start, end = window
    anchor = start.replace(day=MONTH_ANCHOR_DAY)
    if anchor < start:
        anchor = (start.replace(day=1) + timedelta(days=32)).replace(day=MONTH_ANCHOR_DAY)
    if anchor > end:
        anchor = start + (end - start) / 2
    return anchor.month, anchor.year


# ---------------------------------------------------------------------------
# classification + figures
# ---------------------------------------------------------------------------


class Classifier:
    """Owner + fixed/variable for expenses."""

    def __init__(
        self,
        plan: BudgetPlan | None,
        recurring: list[dict[str, Any]] | None,
        corrections: dict[str, str] | None = None,
        persons: list[str] | None = None,
    ) -> None:
        self.plan = plan
        self.corrections = corrections or {}
        self.persons = persons
        # The plan is fixed for one request; its active positions per month too (#55).
        self._active = ActivePositions(plan)
        self.recurring_names = {
            " ".join(str(p.get("creditor") or "").lower().split())
            for p in recurring or []
            if float(p.get("average_amount", 0) or 0) < 0
        } - {""}

    def classify_detail(self, tx: dict[str, Any], on: date) -> tuple[str, bool, str, int]:
        """``(owner, is_fixed, source, confidence)`` -- the one chain, see ``ownership``."""
        pos = None
        if self.plan is not None:
            if self._active.plan is not self.plan:
                self._active = ActivePositions(self.plan)
            pos = best_position(tx, self._active.at(on.month, on.year), self.persons)
        fixed = _name(tx) in self.recurring_names or (
            pos is not None and pos.kind == POSITION_KIND_FIXED
        )
        correction = self.corrections.get(str(tx.get("transactionId") or ""))
        owner, source, confidence = resolve_owner_detail(tx, pos, correction)
        return owner, fixed, source, confidence

    def classify(self, tx: dict[str, Any], on: date) -> tuple[str, bool]:
        """``(owner, is_fixed)``: correction -> rule -> plan match -> account default."""
        owner, fixed, _source, _conf = self.classify_detail(tx, on)
        return owner, fixed


def owner_fields(clf: Classifier, tx: dict[str, Any], today: date | None = None) -> dict[str, Any]:
    """Wire fields of one booking's owner, from the one chain (read time).

    ``owner``: ``"shared"`` | person | ``""`` (open); ``owner_source`` one of
    ``ownership.SOURCE_*``; ``owner_confidence`` 0..100. The plan position is
    looked up for the booking's own month.
    """
    day = _day(tx) or today or date.today()
    owner, _fixed, source, confidence = clf.classify_detail(tx, day)
    return {
        "owner": "shared" if owner == OWNER_SHARED else ("" if owner == OWNER_OPEN else owner),
        "owner_source": source,
        "owner_confidence": confidence,
    }


def plan_persons(plan: BudgetPlan | None, accounts: list[dict[str, Any]] | None) -> list[str]:
    """Names a position may be named after without being about that person."""
    names = {str(a.get("person") or "") for a in accounts or []}
    names |= {str(n) for n in (plan.persons if plan is not None else [])}
    return sorted(names - {""})


def _tally(
    rows: Iterable[tuple[dict[str, Any], date]],
    classify: Callable[[dict[str, Any], date], tuple[str, bool]],
) -> dict[str, Any]:
    """The totals of dated bookings (:func:`figures`); ``rows`` are all inside the period."""
    income = expenses = fixed = 0.0
    owners: dict[str, dict[str, float]] = defaultdict(
        lambda: {"income": 0.0, "expenses": 0.0, "fixed": 0.0, "variable": 0.0}
    )
    cats: dict[tuple[str, str], float] = defaultdict(float)
    income_cats: dict[str, float] = defaultdict(float)
    income_names: set[str] = set()
    for tx, day in rows:
        amount = _amount(tx)
        if is_income_line(tx):
            income += amount
            owners[owner_of(tx)]["income"] += amount
            income_names.add(_name(tx))
            income_cats[str(tx.get("category") or "other")] += amount
            continue
        owner, is_fixed = classify(tx, day)
        spent = -amount  # a credit comes out negative -> netted against expenses
        expenses += spent
        owners[owner]["expenses"] += spent
        owners[owner]["fixed" if is_fixed else "variable"] += spent
        if is_fixed:
            fixed += spent
        cats[(owner, str(tx.get("category") or "other"))] += spent
    return {
        "income": income,
        "expenses": expenses,
        "fixed": fixed,
        "variable": expenses - fixed,
        "owners": owners,
        "categories": cats,
        "income_categories": income_cats,
        "income_names": income_names,
    }


def figures(
    txs: list[dict[str, Any]], window: tuple[date, date], clf: Classifier
) -> dict[str, Any]:
    """Income, expenses, fixed costs and per-owner / per-category splits of a period.

    ``txs`` are counted and netted (:mod:`counted`). The one place these totals
    are computed, for the household summary and the monthly summary alike;
    several periods of one ledger go through :func:`figures_many`.
    """
    start, end = window
    return _tally(
        ((tx, day) for tx in txs if (day := _day(tx)) is not None and start <= day <= end),
        clf.classify,
    )


def figures_many(
    txs: list[dict[str, Any]], windows: Iterable[tuple[date, date]], clf: Classifier
) -> dict[tuple[date, date], dict[str, Any]]:
    """``{window: figures(txs, window, clf)}`` in one pass over the ledger.

    Each booking's day is read once and its owner resolved at most once,
    however many windows it lies in (windows may overlap).
    """
    dated = sorted(
        ((day, i, tx) for i, tx in enumerate(txs) if (day := _day(tx)) is not None),
        key=lambda row: row[:2],
    )
    days = [row[0] for row in dated]
    owners: dict[int, tuple[str, bool]] = {}

    def classify(tx: dict[str, Any], day: date) -> tuple[str, bool]:
        if id(tx) not in owners:
            owners[id(tx)] = clf.classify(tx, day)
        return owners[id(tx)]

    out: dict[tuple[date, date], dict[str, Any]] = {}
    for start, end in windows:
        if (start, end) in out:
            continue
        rows = dated[bisect_left(days, start) : bisect_right(days, end)]
        rows.sort(key=lambda row: row[1])  # the ledger's order: same sums as figures()
        out[(start, end)] = _tally(((tx, day) for day, _i, tx in rows), classify)
    return out


def _r(value: float) -> float:
    return round(value, 2)


def _rate(income: float, expenses: float) -> float | None:
    return round((income - expenses) / income, 4) if income > 0 else None


def _line(cur: float | None, prev: float | None, digits: int = 2) -> dict[str, Any]:
    return {
        "current": None if cur is None else round(cur, digits),
        "previous": None if prev is None else round(prev, digits),
        "delta": None if cur is None or prev is None else round(cur - prev, digits),
    }


def _income_pending(
    recurring: list[dict[str, Any]] | None, seen: set[str], start: date, end: date, today: date
) -> str | None:
    """Earliest date a known recurring income is still expected in the cycle."""
    best: date | None = None
    for p in recurring or []:
        try:
            if float(p.get("average_amount", 0) or 0) <= 0:
                continue
            dom = int(p.get("expected_day", 0))
        except (TypeError, ValueError):
            continue
        name = " ".join(str(p.get("creditor") or "").lower().split())
        if name in seen or not 1 <= dom <= 31:
            continue
        cursor = date(start.year, start.month, 1)
        while cursor <= end:
            last = calendar.monthrange(cursor.year, cursor.month)[1]
            due = cursor.replace(day=min(dom, last))
            if start <= due <= end and due >= today and (best is None or due < best):
                best = due
            cursor = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)
    return best.isoformat() if best else None


# ---------------------------------------------------------------------------
# public
# ---------------------------------------------------------------------------


def build_household_summary(  # noqa: PLR0914
    *,
    accounts: list[dict[str, Any]],
    transactions: list[dict[str, Any]],
    plan: BudgetPlan | None,
    recurring: list[dict[str, Any]] | None,
    now: datetime,
    cycle: str = "current",
    viewer_person: str | None = None,
    is_admin: bool = False,
    corrections: dict[str, str] | None = None,
    refund_allocations: dict[str, dict[str, float]] | None = None,
    as_of: datetime | None = None,
    persons: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Assemble the ``household_summary`` contract (docs/dev/contracts/household-summary.md)."""
    today = now.date()
    if cycle not in CYCLES:
        cycle = "current"
    txs = net_counted(counted_transactions(transactions, accounts), refund_allocations)
    windows, rule, anchor = cycle_windows(txs, today, persons)
    clf = Classifier(plan, recurring, corrections, plan_persons(plan, accounts))

    previous_available = len(windows) > 1 and windows[1] is not None
    if cycle == "previous" and not previous_available:
        # No cycle before the first known salary: answer with the current one,
        # labelled as such, never the current figures under "previous".
        cycle = "current"
    sel = 0 if cycle == "current" else 1
    window = windows[sel]
    comp_window = windows[sel + 1] if sel + 1 < len(windows) else None
    start, end = window  # type: ignore[misc]
    cur = figures(txs, window, clf)  # type: ignore[arg-type]
    prev = figures(txs, comp_window, clf) if comp_window else None

    days = (end - start).days + 1
    day = min(days, max(1, (today - start).days + 1)) if cycle == "current" else days

    pending = (
        _income_pending(recurring, cur["income_names"], start, end, today)
        if cycle == "current"
        else None
    )
    cur_rate = _rate(cur["income"], cur["expenses"])
    prev_rate = _rate(prev["income"], prev["expenses"]) if prev else None

    def pv(key: str) -> float | None:
        return prev[key] if prev else None

    lines = {
        "income": _line(cur["income"], pv("income")),
        "expenses": _line(cur["expenses"], pv("expenses")),
        "fixed": _line(cur["fixed"], pv("fixed")),
        "variable": _line(cur["variable"], pv("variable")),
        "surplus": _line(
            cur["income"] - cur["expenses"],
            prev["income"] - prev["expenses"] if prev else None,
        ),
        "savings_rate": _line(cur_rate, prev_rate, 4),
    }

    full_view = is_admin and viewer_person is None
    names = sorted(set(cur["owners"]) | (set(prev["owners"]) if prev else set()))
    owners = []
    for owner in names:
        c = cur["owners"].get(owner, {})
        p = prev["owners"].get(owner, {}) if prev else {}
        is_person = owner not in (OWNER_SHARED, OWNER_OPEN)
        visible = full_view or not is_person or owner == viewer_person
        inc, exp = c.get("income", 0.0), c.get("expenses", 0.0)
        row: dict[str, Any] = {
            "owner": owner,
            "kind": "person" if is_person else ("shared" if owner == OWNER_SHARED else "open"),
            "restricted": not visible,
            "income": _r(inc),
            "expenses": _r(exp),
            "surplus": _r(inc - exp),
            "previous_expenses": _r(p.get("expenses", 0.0)) if prev else None,
        }
        if visible:
            row["fixed"] = _r(c.get("fixed", 0.0))
            row["variable"] = _r(c.get("variable", 0.0))
            row["categories"] = sorted(
                (
                    {"category": cat, "amount": _r(v)}
                    for (o, cat), v in cur["categories"].items()
                    if o == owner and v
                ),
                key=lambda r: -r["amount"],
            )
        owners.append(row)

    return {
        "cycle": {
            "label": "Zyklus",
            "selected": cycle,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "day": day,
            "days": days,
            "rule": rule,
            "anchor": anchor,
            "previous_start": comp_window[0].isoformat() if comp_window else None,
            "previous_end": comp_window[1].isoformat() if comp_window else None,
            "previous_available": previous_available,
        },
        "income": _r(cur["income"]),
        "expenses": _r(cur["expenses"]),
        "surplus": _r(cur["income"] - cur["expenses"]),
        "fixed": _r(cur["fixed"]),
        "variable": _r(cur["variable"]),
        "savings_rate": cur_rate,
        "income_pending": pending is not None,
        "expected_income_date": pending,
        "lines": lines,
        "owners": owners,
        "privacy": "full" if full_view else "restricted",
        "as_of": as_of.isoformat() if as_of else None,
    }
