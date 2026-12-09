"""The year view of the home payload (``GET /home?horizon=year``).

Pure assembly from cached data -- no I/O, no clock, never a bank call.

One counting rule: ``txs`` are the counted, refund-netted bookings
(:mod:`counted`); every figure is :func:`household_summary.figures_many` inside a
window from :func:`household_summary.windows_of_year` (the household's
consecutive cycles, each going by exactly one month, so no day is counted
twice and no cycle is lost). Owners come from the one chain (``Classifier``); this module
filters nothing by itself except by owner.

Scope and privacy:

* ``view == "person"``: the person's own owner-bucket; ``split`` and
  ``categories`` carry the person's figures, the other persons only as totals.
* ``view == "household"``: the household total in ``balance``; ``split`` is
  the shared bucket first and every person only as a total; ``categories`` and
  ``outliers`` are the shared bucket only (a person's categories and
  bookings are private).
* Individual bookings (``outliers.items``) only for an admin caller.

Prior year (A9): ``vs_last_year`` is present only when every counted account
has bookings since before the prior-year window opens; otherwise the key is
absent and so is every ``delta_prev``.
"""

from __future__ import annotations

import calendar
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from .budget_plan import BudgetPlan
from .const import DEFAULT_SPLIT_MODEL, OWNER_SHARED
from .counted import amount_of, is_income_line
from .household import HouseholdModel, model_from_plan
from .household_summary import (
    OWNER_OPEN,
    Classifier,
    figures_many,
    owner_fields,
    scale_plan_to_span,
    windows_of_year,
)
from .labels import booking_key
from .pots import status_for
from .tx_dates import effective_day

TOP_CATEGORIES = 8
TOP_OUTLIERS = 5
TOP_FIXED = 5
CONTRACT_SHARED = "shared"  # the household as contracts and their filter spell it
HINT_MIN_EUR = 100.0
HINT_MIN_SHARE = 0.02

Window = tuple[date, date]


def _same_day_last_year(day: date) -> date:
    try:
        return day.replace(year=day.year - 1)
    except ValueError:  # 29 Feb
        return day - timedelta(days=365)


def month_windows(
    txs: list[dict[str, Any]],
    year: int,
    persons: list[dict[str, Any]] | None,
    today: date | None = None,
) -> list[tuple[int, Window | None]]:
    """``[(month, window | None)]`` for the 12 months of ``year`` (A1).

    The windows are the household's consecutive cycles
    (:func:`household_summary.windows_of_year`): each lands on exactly one
    month, no day is in two windows and none is lost. ``None`` when no cycle
    goes by that month (the future, a skipped salary).
    """
    windows = windows_of_year(txs, year, persons, today)
    return [(month, windows.get(month)) for month in range(1, 13)]


def account_earliest(
    txs: list[dict[str, Any]], extra: dict[str, str | None] | None = None
) -> dict[str, date | None]:
    """Earliest dated booking per account key (from the bookings themselves),
    merged with the ledger's own ``earliest_booked`` (``plan_wizard`` helper)."""
    out: dict[str, date | None] = {}
    for tx in txs:
        key = str(tx.get("_account_key") or tx.get("_account_id") or "")
        day = effective_day(tx)
        if key and day is not None and (out.get(key) is None or day < out[key]):  # type: ignore[operator]
            out[key] = day
    for key, value in (extra or {}).items():
        if key not in out:
            continue  # only accounts that count
        try:
            first = date.fromisoformat(str(value)[:10]) if value else None
        except ValueError:
            first = None
        if first is not None and (out[key] is None or first < out[key]):  # type: ignore[operator]
            out[key] = first
    return out


def covers(earliest: dict[str, date | None], start: date) -> bool:
    """Every counted account has bookings from ``start`` or earlier (A9)."""
    return bool(earliest) and all(d is not None and d <= start for d in earliest.values())


def _bucket(fig: dict[str, Any], view: str, person: str | None) -> dict[str, float]:
    owners = fig["owners"]
    keys = [person] if view == "person" else list(owners)
    out = {"income": 0.0, "expenses": 0.0, "fixed": 0.0, "variable": 0.0}
    for key in keys:
        row = owners.get(key)
        if row:
            for k in out:
                out[k] += row[k]
    return out


def _add(into: dict[str, float], row: dict[str, float]) -> None:
    for k, v in row.items():
        into[k] = into.get(k, 0.0) + v


def _r(v: float) -> float:
    return round(v, 2)


def _rate(income: float, expenses: float) -> float | None:
    return round((income - expenses) / income, 4) if income > 0 else None


def _split_model(
    plan: BudgetPlan, month: int, year: int, split_options: tuple | None
) -> tuple[HouseholdModel, float]:
    """The configured split model of that month and its planned shared costs."""
    opts = tuple(split_options or (DEFAULT_SPLIT_MODEL, "none", {}))
    mode, remainder, ratios = opts[:3]
    overrides = opts[3] if len(opts) > 3 else {}  # the 4th value is optional
    return model_from_plan(
        plan, month, year, split_mode=mode, remainder_mode=remainder, custom_ratios=ratios,
        category_overrides=overrides,
    )


def _split(
    plan: BudgetPlan, month: int, year: int, split_options: tuple | None
) -> dict[str, Any]:
    """The plan's split of that month, keyed by person (the configured model)."""
    model, shared = _split_model(plan, month, year, split_options)
    return {r.person: r for r in model.calculate_split(shared)}


def _month_budget(
    plan: BudgetPlan | None,
    month: int,
    year: int,
    view: str,
    person: str | None,
    split_options: tuple | None = None,
) -> float | None:
    """That month's planned spending of the scope; ``None`` without a plan (A4).

    The bar it is compared with counts every expense of the scope, pocket money
    included, so the budget must too: a person's own costs plus the free money
    the split leaves them; the household's planned costs plus every person's
    free money. Comparing against planned costs alone made every month "over".
    """
    if plan is None or plan.is_empty():
        return None
    try:
        results = _split(plan, month, year, split_options)
    except Exception:  # noqa: BLE001 - a broken split must not break the year view
        results = {}
    free = {name: max(0.0, r.spielgeld) for name, r in results.items()}
    if view == "person":
        r = results.get(person or "")
        value = (r.individual_costs + free[person]) if r is not None else plan.cost_total(
            person or "", month, year
        )
    else:
        value = plan.cost_grand_total(month, year) + sum(free.values())
    return round(value, 2) if value > 0 else None


def shared_share(
    plan: BudgetPlan | None,
    person: str | None,
    persons_seen: list[str],
    split_options: tuple | None,
    month: int,
    year: int,
) -> float:
    """The person's part of that month's shared spending.

    The configured split model decides, as on the split card; without a plan
    everyone carries the same part.
    """
    equal = 1 / len(persons_seen) if person in persons_seen else 0.0
    if plan is None or plan.is_empty() or not plan.persons:
        return equal
    try:
        model, shared = _split_model(plan, month, year, split_options)
        return model.shared_cost_ratios(shared).get(person or "", 0.0)
    except Exception:  # noqa: BLE001 - a broken split must not break the year view
        return equal


def _scope_categories(fig: dict[str, Any], view: str, person: str | None) -> dict[str, float]:
    out: dict[str, float] = defaultdict(float)
    owner = person if view == "person" else OWNER_SHARED
    for (o, cat), value in fig["categories"].items():
        if o == owner:
            out[cat] += value
    return out


def fixed_year(contracts: list[dict[str, Any]] | None, view: str, person: str | None) -> dict[str, Any]:
    """Annualised fixed costs of the scope from the contract list (A6).

    Person view: the person's own contracts; household view: shared ones only
    (a person's contract is private). Candidates and ended series never count.
    Contracts spell the household ``"shared"`` (``contracts._owner_of``), not
    ``OWNER_SHARED``; both are read, ``owner`` is the contracts filter token.
    """
    owner = person if view == "person" else CONTRACT_SHARED
    wanted = {owner} if view == "person" else {CONTRACT_SHARED, OWNER_SHARED}
    rows = [
        c
        for c in contracts or []
        if c.get("owner") in wanted
        and not c.get("candidate")
        and c.get("status") != "ended"
        and c.get("kind", "contract") in ("contract", "subscription")
    ]
    rows.sort(key=lambda c: -float(c.get("annual_total", c.get("annual_cost")) or 0))
    yearly = sum(float(c.get("annual_total", c.get("annual_cost")) or 0) for c in rows)
    return {
        "yearly": _r(yearly),
        "monthly": _r(yearly / 12),
        "count": len(rows),
        "link": "contracts",
        # The contracts filter the link opens: same owner, so the page's
        # Fixkosten total matches this card.
        "owner": owner,
        "items": [
            {
                "id": c.get("id"),
                "name": c.get("display_name") or c.get("creditor"),
                "yearly": _r(float(c.get("annual_total", c.get("annual_cost")) or 0)),
                "interval": c.get("interval"),
            }
            for c in rows[:TOP_FIXED]
        ],
    }


def _outliers(
    txs: list[dict[str, Any]],
    clf: Classifier,
    start: date,
    end: date,
    view: str,
    person: str | None,
    is_admin: bool,
) -> dict[str, Any]:
    owner = person if view == "person" else OWNER_SHARED
    rows = []
    for tx in txs:
        day = effective_day(tx)
        if day is None or not start <= day <= end or is_income_line(tx):
            continue
        spent = -amount_of(tx)
        if spent <= 0:
            continue
        o, fixed, _source, _conf = clf.classify_detail(tx, day)
        if o != owner or fixed:
            continue
        rows.append((spent, day, tx, o))
    rows.sort(key=lambda r: (-r[0], r[1]))
    top = rows[:TOP_OUTLIERS]
    out: dict[str, Any] = {
        "count": len(top),
        "total": _r(sum(r[0] for r in top)),
        "items": [],
    }
    if is_admin:
        out["items"] = [
            {
                "ledger_id": booking_key(tx) or "",
                "date": day.isoformat(),
                "label": str(tx.get("creditorName") or tx.get("debtorName") or "")
                or str(tx.get("remittanceInformationUnstructured") or "")[:40],
                "category": str(tx.get("category") or "other"),
                "amount": _r(spent),
                **owner_fields(clf, tx),
            }
            for spent, day, tx, o in top
        ]
    return out


def first_booking_of(earliest: dict[str, date | None]) -> date | None:
    """The household's first booking day (``earliest`` from :func:`account_earliest`)."""
    return min((d for d in earliest.values() if d), default=None)


def cycle_counts(window: Window, today: date, first_booking: date | None) -> bool:
    """Whether the year counts this cycle: begun, and not from before the history.

    A cycle the ledger starts in the middle of is incomplete, so it is left out.
    """
    return first_booking is not None and first_booking <= window[0] <= today


def year_span(
    txs: list[dict[str, Any]],
    persons: list[dict[str, Any]] | None,
    today: date,
    ledger_earliest: dict[str, str | None] | None = None,
) -> Window:
    """First to last day of ``today``'s year the year view counts.

    From the first cycle :func:`cycle_counts` keeps (a salary at the end of
    December opens January's) to ``today``, or to the end of the year's last
    cycle when the next year's has already begun. While no cycle counts yet (a
    ledger younger than the running cycle) all begun ones stand in, and before
    the first of them the calendar year so far.
    """
    booked = [t for t in txs if t.get("_status", "booked") == "booked"]
    first = first_booking_of(account_earliest(booked, ledger_earliest))
    begun = [
        w for w in windows_of_year(booked, today.year, persons, today).values() if w[0] <= today
    ]
    span = [w for w in begun if cycle_counts(w, today, first)] or begun
    if not span:
        return date(today.year, 1, 1), today
    return min(s for s, _ in span), min(today, max(e for _, e in span))


@dataclass(frozen=True)
class YearBasis:
    """What every view of one year shares: its windows and their figures.

    ``used`` are the cycles that count; ``prior`` the same months a year
    earlier, cut at the same day, or ``None`` when the year before is not
    covered (A9). ``figs`` holds the figures of both.
    """

    booked: list[dict[str, Any]]
    first_booking: date | None
    windows: list[tuple[int, Window | None]]
    used: list[tuple[int, Window]]
    prior: list[tuple[int, Window]] | None
    cutoff: date
    figs: dict[Window, dict[str, Any]]


def year_basis(
    txs: list[dict[str, Any]],
    clf: Classifier,
    persons: list[dict[str, Any]] | None,
    today: date,
    ledger_earliest: dict[str, str | None] | None = None,
) -> YearBasis:
    """The :class:`YearBasis` of ``today``'s year, in one pass over the ledger."""
    year = today.year
    booked = [t for t in txs if t.get("_status", "booked") == "booked"]
    earliest = account_earliest(booked, ledger_earliest)
    first_booking = first_booking_of(earliest)
    windows = month_windows(booked, year, persons, today)
    used = [
        (month, w)
        for month, w in windows
        if w is not None and cycle_counts(w, today, first_booking)
    ]
    cutoff = _same_day_last_year(today)
    prior: list[tuple[int, Window]] | None = None
    if used:
        cur_month = used[-1][0]
        before = [
            (m, w)
            for m, w in month_windows(booked, year - 1, persons, today)
            if m <= cur_month and w is not None
        ]
        if len(before) == cur_month and covers(earliest, before[0][1][0]):
            prior = [(m, (a, min(b, cutoff))) for m, (a, b) in before]
    figs = figures_many(booked, [w for _m, w in (*used, *(prior or []))], clf)
    return YearBasis(booked, first_booking, windows, used, prior, cutoff, figs)


def build_year(  # noqa: PLR0912, PLR0914, PLR0915
    *,
    txs: list[dict[str, Any]],
    plan: BudgetPlan | None,
    clf: Classifier,
    persons: list[dict[str, Any]] | None,
    today: date,
    view: str,
    person: str | None,
    contracts: list[dict[str, Any]] | None = None,
    is_admin: bool = False,
    ledger_earliest: dict[str, str | None] | None = None,
    benchmark_teaser: list[dict[str, Any]] | None = None,
    review: dict[str, Any] | None = None,
    split_options: tuple | None = None,
    basis: YearBasis | None = None,
) -> dict[str, Any]:
    """The year payload (see module doc and ``docs/dev/entities-and-services.md``).

    ``basis`` (from :func:`year_basis` with the same inputs) lets several views
    of one year share the household's windows and figures.
    """
    year = today.year
    if basis is None:
        basis = year_basis(txs, clf, persons, today, ledger_earliest)
    booked, first_booking, used = basis.booked, basis.first_booking, basis.used
    counts = {month for month, _w in used}

    cycles: list[dict[str, Any]] = []
    ytd: dict[str, float] = {}
    cats: dict[str, float] = defaultdict(float)
    per_owner: dict[str, float] = defaultdict(float)
    shared_by_month: list[tuple[int, float]] = []
    for month, window in basis.windows:
        month_end = date(year, month, calendar.monthrange(year, month)[1])
        row: dict[str, Any] = {
            "month": month,
            "year": year,
            "start": window[0].isoformat() if window else None,
            "end": window[1].isoformat() if window else None,
            "current": bool(window and window[0] <= today <= window[1]),
            "future": (window[0] > today) if window else month_end >= today,
            # A month already over without a cycle of its own (a skipped or
            # late salary): its money is in the neighbouring cycle's figures.
            "merged": window is None and month_end < today,
            "before_history": bool(
                window and window[0] <= today and (first_booking is None or window[0] < first_booking)
            ),
            "spent": None,
            "income": None,
            "budget": _month_budget(plan, month, year, view, person, split_options),
            "status": None,
        }
        if window and row["budget"]:
            # one month's plan must not be compared with two months' spending
            row["budget"] = scale_plan_to_span(row["budget"], window)
        if window and month in counts:
            fig = basis.figs[window]
            b = _bucket(fig, view, person)
            row["spent"], row["income"] = _r(b["expenses"]), _r(b["income"])
            spent_shared = fig["owners"].get(OWNER_SHARED, {}).get("expenses", 0.0)
            row["spent_shared"] = _r(spent_shared)
            shared_by_month.append((month, spent_shared))
            if row["budget"]:
                days = (window[1] - window[0]).days + 1
                done = min(days, (today - window[0]).days + 1) if row["current"] else days
                row["status"] = status_for(b["expenses"], row["budget"] * done / days)
            _add(ytd, b)
            for cat, v in _scope_categories(fig, view, person).items():
                cats[cat] += v
            for owner, vals in fig["owners"].items():
                per_owner[owner] += vals["expenses"]
        cycles.append(row)

    income, expenses = ytd.get("income", 0.0), ytd.get("expenses", 0.0)
    persons_seen = [o for o in per_owner if o not in (OWNER_SHARED, OWNER_OPEN)]

    def person_part(rows: list[tuple[int, float]], of_year: int) -> float:
        """The viewed person's part of each month's shared spending, by the split model."""
        if view != "person":
            return 0.0
        return sum(
            spent * shared_share(plan, person, persons_seen, split_options, month, of_year)
            for month, spent in rows
        )

    # A person's income also pays their part of the shared spending; without it
    # "saved" was income minus own purchases only (a 97 % savings rate).
    shared_part = person_part(shared_by_month, year)
    balance = {
        "income": _r(income),
        "expenses": _r(expenses),
        "saved": _r(income - expenses - shared_part),
        "savings_rate": _rate(income, expenses + shared_part),
        "fixed": _r(ytd.get("fixed", 0.0)),
        "variable": _r(ytd.get("variable", 0.0)),
        "through": today.isoformat(),
        "cycles_counted": len(used),
    }
    if view == "person":
        balance["shared_share"] = _r(shared_part)

    # --- prior year (A9): same cycles, up to the same day ---------------------
    vs_last_year: dict[str, Any] | None = None
    prior_cats: dict[str, float] = defaultdict(float)
    if basis.prior is not None:
        pytd: dict[str, float] = {}
        pshared: list[tuple[int, float]] = []
        for month, window in basis.prior:
            fig = basis.figs[window]
            _add(pytd, _bucket(fig, view, person))
            pshared.append((month, fig["owners"].get(OWNER_SHARED, {}).get("expenses", 0.0)))
            for cat, v in _scope_categories(fig, view, person).items():
                prior_cats[cat] += v
        pe, pi = pytd.get("expenses", 0.0), pytd.get("income", 0.0)
        vs_last_year = {
            "through": basis.cutoff.isoformat(),
            "spent": _r(expenses),
            "spent_last_year": _r(pe),
            "delta": _r(expenses - pe),
            "delta_pct": round((expenses - pe) / pe, 4) if pe > 0 else None,
            "income": _r(income),
            "income_last_year": _r(pi),
            "saved": _r(income - expenses - shared_part),
            "saved_last_year": _r(pi - pe - person_part(pshared, year - 1)),
        }

    top = sorted(((c, v) for c, v in cats.items() if v > 0), key=lambda kv: -kv[1])[:TOP_CATEGORIES]
    total_cats = sum(v for v in cats.values() if v > 0) or 1.0
    categories = []
    for cat, value in top:
        item: dict[str, Any] = {"category": cat, "amount": _r(value), "share": round(value / total_cats, 4)}
        if vs_last_year is not None:
            item["delta_prev"] = _r(value - prior_cats.get(cat, 0.0))
        categories.append(item)

    # --- split (A7/A10): shared first, persons as totals -----------------------
    shared_total = per_owner.get(OWNER_SHARED, 0.0)
    split: dict[str, Any] = {
        "shared": _r(shared_total),
        "persons": {
            o: _r(v) for o, v in sorted(per_owner.items()) if o not in (OWNER_SHARED, OWNER_OPEN)
        },
    }
    if per_owner.get(OWNER_OPEN):
        split["open"] = _r(per_owner[OWNER_OPEN])
    if view == "person" and person:
        split["own"] = {
            "person": person,
            "total": _r(per_owner.get(person, 0.0)),
            "shared_share": _r(shared_part),
        }

    out: dict[str, Any] = {
        "year": year,
        "scope": "person" if view == "person" else "household",
        "cycles": cycles,
        "balance": balance,
        "categories": categories,
        "categories_scope": "own" if view == "person" else "shared",
        "fixed_year": fixed_year(contracts, view, person),
        "split": split,
        "outliers": _outliers(
            booked, clf, used[0][1][0] if used else today, today, view, person, is_admin
        ),
        "benchmark_teaser": list(benchmark_teaser or []),
        "reviewed_at": (review or {}).get("reviewed_at"),
    }
    if vs_last_year is not None:
        out["vs_last_year"] = vs_last_year
    if is_admin and review and review.get("hint"):
        out["review_hint"] = review["hint"]
    return out


def actual_year(
    txs: list[dict[str, Any]],
    clf: Classifier,
    persons: list[dict[str, Any]] | None,
    today: date,
    ledger_earliest: dict[str, str | None] | None = None,
    year: int | None = None,
) -> dict[str, Any]:
    """The household's real monthly averages of ``year`` for the benchmark (B1).

    Counts the finished cycles of the year that every counted account's
    booking history covers (``months_covered``), whole household, every
    owner. A year not yet over is therefore extrapolated by averaging, and the
    caller says so.
    """
    year = year or today.year
    booked = [t for t in txs if t.get("_status", "booked") == "booked"]
    earliest = account_earliest(booked, ledger_earliest)
    income = 0.0
    cats: dict[str, float] = defaultdict(float)
    # Only cycles every counted account already reaches: a bank linked later must
    # not pull the averages down with months it has no data for.
    windows = [
        w
        for _month, w in month_windows(booked, year, persons, today)
        if w is not None and w[1] < today and covers(earliest, w[0])
    ]
    for fig in figures_many(booked, windows, clf).values():
        income += fig["income"]
        for (_owner, cat), value in fig["categories"].items():
            cats[cat] += value
    n = len(windows)
    return {
        "year": year,
        "months_covered": n,
        "income_monthly": round(income / n, 2) if n else 0.0,
        "by_category_monthly": {c: round(v / n, 2) for c, v in cats.items()} if n else {},
    }
