"""Recurring transaction detection.

Auto-detects monthly recurring payments by analyzing:
- Same creditor/debtor appearing multiple months
- Similar amounts (±10% tolerance)
- Regular timing pattern

Detected recurring transactions become "Fixkosten" and are
assigned to their logical month (with bank day correction).
"""

from __future__ import annotations

import hashlib
import logging
import re
import statistics
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any

from .contract_kind import series_trait, suggest_kind
from .series_confidence import is_candidate, score_series
from .settlement import (
    TRAIT_USAGE_BASED,
    advance_basis,
    attach,
    booking_key,
    is_settlement,
    is_usage_payee,
    split_settlements,
)
from .text_norm import canonical_name, counterparty_name, remittance_text
from .tx_dates import effective_day

_LOGGER = logging.getLogger(__name__)

# Amount tolerance for "same" recurring payment
AMOUNT_TOLERANCE = 0.10  # ±10%

# Minimum occurrences to consider a pattern recurring
MIN_OCCURRENCES = 2


def detect_recurring(
    transactions: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Detect recurring payment patterns in transaction history.

    Groups transactions by creditor name, then checks for monthly
    recurrence with similar amounts.

    Returns:
        List of detected recurring patterns:
        [
            {
                "creditor": "Vermieter GmbH",
                "average_amount": -1590.02,
                "frequency": "monthly",
                "expected_day": 1,
                "occurrences": 3,
                "category": "housing_cold",
                "last_seen": "2026-03-01",
                "confirmed": False,
            }
        ]
    """
    # Group by creditor name (normalized)
    by_creditor: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for txn in transactions:
        if txn.get("_status") != "booked":
            continue

        creditor = _normalize_name(counterparty_name(txn))
        if not creditor:
            continue

        by_creditor[creditor].append(txn)

    # Analyze each creditor group for recurring pattern
    patterns = []
    for creditor, txns in by_creditor.items():
        if len(txns) < MIN_OCCURRENCES:
            continue

        pattern = _analyze_pattern(creditor, txns)
        if pattern:
            patterns.append(pattern)

    # Sort by absolute amount (largest first)
    patterns.sort(key=lambda p: abs(p["average_amount"]), reverse=True)

    _LOGGER.info("Detected %d recurring patterns", len(patterns))
    return patterns


def _analyze_pattern(creditor: str, transactions: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Analyze a creditor's transactions for recurring pattern."""
    amounts = []
    dates = []

    for txn in transactions:
        amount = float(txn.get("transactionAmount", {}).get("amount", 0))
        day = effective_day(txn)
        if day is None:
            continue
        amounts.append(amount)
        dates.append(datetime(day.year, day.month, day.day))

    if len(amounts) < MIN_OCCURRENCES:
        return None

    # Check amount consistency (±10%)
    avg_amount = sum(amounts) / len(amounts)
    if avg_amount == 0:
        return None

    amount_consistent = all(
        abs(a - avg_amount) / abs(avg_amount) <= AMOUNT_TOLERANCE for a in amounts
    )
    if not amount_consistent:
        return None

    # Check monthly frequency — transactions should be ~30 days apart
    dates.sort()
    if len(dates) >= 2:
        intervals = [(dates[i + 1] - dates[i]).days for i in range(len(dates) - 1)]
        avg_interval = sum(intervals) / len(intervals)

        # Monthly: 25-35 days between occurrences
        if not (25 <= avg_interval <= 35):
            return None

    # Detect expected day of month
    days = [d.day for d in dates]
    expected_day = _most_common(days)

    return {
        "creditor": creditor,
        "average_amount": round(avg_amount, 2),
        "frequency": "monthly",
        "expected_day": expected_day,
        "occurrences": len(amounts),
        "category": transactions[0].get("category", "other"),
        "last_seen": max(dates).strftime("%Y-%m-%d"),
        "confirmed": False,
    }


def _normalize_name(name: str) -> str:
    """Normalize creditor/debtor name for grouping."""
    if not name:
        return ""
    # Lowercase, strip extra spaces
    return " ".join(name.lower().strip().split())


def _most_common(values: list[int]) -> int:
    """Return the most common value in a list."""
    if not values:
        return 1
    counts: dict[int, int] = {}
    for v in values:
        counts[v] = counts.get(v, 0) + 1
    return max(counts, key=counts.get)


# ---------------------------------------------------------------------------
# Series of any interval (Phase 4d)
# ---------------------------------------------------------------------------
#
# ``detect_recurring`` above stays the monthly-only detector that feeds the
# home screen. ``detect_series`` is the wider model behind contracts and
# reserves: weekly .. yearly, tolerances configurable, expected next date and
# amount, a ``missing`` state, price-change detection and the annual cost.

SERIES_AMOUNT_TOLERANCE = 0.20  # ±20 %
SERIES_DATE_TOLERANCE_DAYS = 5  # ±5 days

# interval -> (nominal days, payments per year, minimum occurrences)
INTERVALS: dict[str, tuple[int, int, int]] = {
    "weekly": (7, 52, 4),
    "monthly": (30, 12, 2),
    "quarterly": (91, 4, 2),
    "half_yearly": (182, 2, 2),
    "yearly": (365, 1, 2),
}
IRREGULAR_INTERVALS = ("quarterly", "half_yearly", "yearly")
# Intervals whose gaps may be whole multiples (skipped weeks or months, #114).
PAUSABLE_INTERVALS = ("weekly", "monthly")
MAX_PAUSE_PERIODS = 4
PAUSE_PATTERN_MIN = 3  # skipped periods within the last 12 that make a pattern
STEADY_PRICE_SPREAD = 1.01  # payments within 1 % count as one price
CATCH_UP_RATIO = 1.8  # a single payment this much higher is a catch-up, not a new price
# Pauses and a tolerated outlier only for a fixed price: random purchases vary (QA #114).
FIXED_PRICE_TOLERANCE = 0.05

PLAN_MODE_AUTO = "auto"  # new price after a confirmed step, else the median (#114)
PLAN_MODE_HIGHEST = "highest"
PLAN_MODE_AVERAGE = "average"
PLAN_MODE_LAST = "last"
PLAN_MODE_MEDIAN = "median"
PLAN_MODE_FIXED = "fixed"
PLAN_MODES = (
    PLAN_MODE_AUTO,
    PLAN_MODE_HIGHEST,
    PLAN_MODE_AVERAGE,
    PLAN_MODE_LAST,
    PLAN_MODE_MEDIAN,
    PLAN_MODE_FIXED,
)

PATTERN_ALIVE_DAYS = 45  # see pattern_alive

STATUS_ACTIVE = "active"
STATUS_MISSING = "missing"  # overdue by more than the date tolerance
STATUS_ENDED = "ended"  # overdue for longer than ended_after_days


def ended_after_days(nominal: int) -> int:
    """Days overdue after which a rhythm of ``nominal`` days has ended: two
    missed periods, but never more than half a year (a yearly contract that
    nobody charged since is over, not two years late)."""
    return min(2 * nominal, 182)


def overdue_status(overdue: int, nominal: int, tolerance: int) -> str:
    """Status of a series whose next payment is ``overdue`` days late."""
    if overdue > ended_after_days(nominal):
        return STATUS_ENDED
    return STATUS_MISSING if overdue > tolerance else STATUS_ACTIVE


def series_id(creditor: str, negative: bool) -> str:
    """Stable id from the normalized counterparty and the direction."""
    raw = f"{_normalize_name(creditor)}|{'out' if negative else 'in'}"
    return "s_" + hashlib.sha1(raw.encode()).hexdigest()[:12]  # noqa: S324 - not security


def alias_key(canonical: str, negative: bool) -> str:
    """Key under which a series remembers its id across name variants."""
    return f"{canonical}|{'out' if negative else 'in'}"


def resolve_series_id(
    canonical: str,
    names: list[str],
    negative: bool,
    aliases: dict[str, str],
    known: set[str],
) -> str:
    """Id of a payee group: remembered alias, else a known id of one of its
    spellings, else the id of the first-seen spelling.

    For a payee whose spelling never changed this is ``series_id(name)`` as
    before, so ids stored before name grouping existed stay valid.
    """
    remembered = aliases.get(alias_key(canonical, negative))
    if remembered:
        return remembered
    candidates = [series_id(n, negative) for n in names]
    return next((c for c in candidates if c in known), candidates[0])


def _keep_known_apart(
    groups: dict[tuple[str, bool], list[tuple[date, float, dict[str, Any]]]],
    known: set[str],
):
    """Yield ``(canonical key, key, negative, date-sorted rows)`` per payee group.

    A group whose spellings already own two or more stored ids ("Acme GmbH"
    and "Acme AG" with user data each) were separate payees before name
    grouping; they stay split by spelling so no stored contract is orphaned.
    """
    for (key, negative), rows in groups.items():
        rows.sort(key=lambda r: r[0])
        names = _names_first_seen(rows)
        if len({series_id(n, negative) for n in names} & known) < 2:
            yield key, key, negative, rows
            continue
        for name in names:
            part = [r for r in rows if _row_name(r) == name]
            yield key, name, negative, part


def _row_name(row: tuple[date, float, dict[str, Any]]) -> str:
    txn = row[2]
    return _normalize_name(counterparty_name(txn))


def _names_first_seen(rows: list[tuple[date, float, dict[str, Any]]]) -> list[str]:
    """Distinct normalized counterparty names of ``rows`` (date-sorted), oldest first."""
    names: list[str] = []
    for row in rows:
        name = _row_name(row)
        if name not in names:
            names.append(name)
    return names


PLAN_WINDOW = 12  # payments the automatic plan amount looks at (what the sheet shows)

ANSWER_NEW_PRICE = "new_price"
ANSWER_ONE_OFF = "one_off"


def price_level(amounts: list[float]) -> list[float]:
    """The latest payments that still show one price (absolute, oldest first)."""
    level: list[float] = []
    for amount in reversed(amounts):
        mag = abs(amount)
        if level and max(*level, mag) > min(*level, mag) * STEADY_PRICE_SPREAD:
            break
        level.append(mag)
    return level[::-1]


def is_catch_up(amounts: list[float]) -> bool:
    """The last payment is a doubled or catch-up instalment, no new price: it
    is at least ``CATCH_UP_RATIO`` times the steady price before it. A second
    payment at the new amount clears it."""
    before = amounts[:-1]
    if not before or not before[-1]:
        return False
    level = price_level(before)
    if len(level) < 2 and len(level) < len(before):
        return False  # amounts that always vary have no price
    return abs(amounts[-1]) / abs(before[-1]) >= CATCH_UP_RATIO


def _answered_amounts(
    dates: list[date], amounts: list[float], override: dict[str, Any]
) -> list[float]:
    """The payments the automatic plan amount reads after the user answered a
    price question: a one-off payment is left out; a new price starts at its
    payment, counted twice so it is the steady price a later doubled
    instalment is measured against."""
    day, answer = override.get("price_reviewed"), override.get("price_answer")
    paid = [(d.isoformat(), a) for d, a in zip(dates, amounts, strict=True)]
    if not day or answer not in (ANSWER_NEW_PRICE, ANSWER_ONE_OFF):
        return amounts
    if answer == ANSWER_ONE_OFF:
        return [a for d, a in paid if d != day] or amounts
    since = [a for d, a in paid if d >= day]
    return [since[0], *since] if since else amounts


def _auto_amount(mags: list[float]) -> float:
    """New price after a price step, else the median, over the last year of payments.

    A step is two or more payments at the new amount, or one latest payment
    after a steady price that is no catch-up or double charge (below 1.8x).
    Any other odd payment never moves the plan: the median since the latest
    price (two equal payments in a row) ignores it.
    """
    mags = mags[-PLAN_WINDOW:]
    paid = [round(m, 2) for m in mags]
    if len(paid) >= 2 and paid[-1] == paid[-2]:
        return paid[-1]
    start = next((i for i in range(len(paid) - 1, 0, -1) if paid[i] == paid[i - 1]), None)
    if start is None:
        return round(statistics.median(mags), 2)
    while start > 0 and paid[start - 1] == paid[start]:
        start -= 1
    base = mags[start:-1]
    usual = statistics.median(base)
    steady = max(base) <= min(base) * STEADY_PRICE_SPREAD
    if steady and usual and 0.5 < mags[-1] / usual < CATCH_UP_RATIO:
        return paid[-1]
    return round(statistics.median(mags[start:]), 2)


def plan_amount(
    amounts: list[float], mode: str = PLAN_MODE_AUTO, fixed: float | None = None
) -> float:
    """Amount (absolute) a series contributes to the plan, per ``mode``."""
    mags = [abs(a) for a in amounts] or [0.0]
    if mode == PLAN_MODE_AUTO:
        return _auto_amount(mags)
    if mode == PLAN_MODE_FIXED and fixed is not None:
        return round(abs(fixed), 2)
    if mode == PLAN_MODE_AVERAGE:
        return round(sum(mags) / len(mags), 2)
    if mode == PLAN_MODE_LAST:
        return round(mags[-1], 2)
    if mode == PLAN_MODE_MEDIAN:
        return round(statistics.median(mags), 2)
    return round(max(mags), 2)


def _gap_periods(gap: int, nominal: int, tol: int, pausable: bool) -> int:
    """How many periods ``gap`` spans (1 = on time), 0 when it fits none."""
    if abs(gap - nominal) <= tol + 2:
        return 1
    if not pausable:
        return 0
    periods = round(gap / nominal)
    if 2 <= periods <= MAX_PAUSE_PERIODS and abs(gap - periods * nominal) <= tol + 2:
        return periods
    return 0


def _classify_interval(dates: list[date], date_tol: int, allow_pauses: bool = False) -> str | None:
    """Return the interval name when every gap fits it, else None.

    Weekly and monthly series may skip whole periods (a paused meal kit), as
    long as at most a third of the gaps are pauses.
    """
    gaps = [(dates[i + 1] - dates[i]).days for i in range(len(dates) - 1)]
    med = statistics.median(gaps)
    for name, (nominal, _per_year, min_occ) in INTERVALS.items():
        # weekly must not swallow neighbours; month-based periods drift by calendar
        tol = min(date_tol, 2) if name == "weekly" else date_tol + 2
        if abs(med - nominal) > tol:
            continue
        if len(dates) < min_occ:
            return None
        pausable = allow_pauses and name in PAUSABLE_INTERVALS
        spans = [_gap_periods(g, nominal, tol, pausable) for g in gaps]
        if all(spans) and sum(1 for p in spans if p > 1) * 3 <= len(gaps):
            return name
        return None
    return None


def _pauses(dates: list[date], interval: str, date_tol: int) -> tuple[int, int, int]:
    """``(skipped periods overall, skipped within the last 12 periods,
    longest gap in periods)``."""
    if interval not in PAUSABLE_INTERVALS or len(dates) < 2:
        return 0, 0, 1
    nominal = INTERVALS[interval][0]
    tol = min(date_tol, 2) if interval == "weekly" else date_tol + 2
    spans = [
        max(1, _gap_periods((dates[i + 1] - dates[i]).days, nominal, tol, True))
        for i in range(len(dates) - 1)
    ]
    total = sum(p - 1 for p in spans)
    recent = covered = 0
    for p in reversed(spans):
        if covered >= 12:
            break
        recent += p - 1
        covered += p
    return total, recent, max(spans)


def _amounts_consistent(amounts: list[float], tolerance: float) -> bool:
    """Stable within ``tolerance`` between payments, allowing price steps
    (every price but the latest paid at least ``MIN_BAND_OCCURRENCES`` times
    when there are several) and, in a longer history, one single outlier (a
    doubled instalment)."""
    if _steady(amounts, tolerance):
        return True
    if len(amounts) < 4:
        return False
    tol = min(tolerance, FIXED_PRICE_TOLERANCE)
    return any(_steady(amounts[:i] + amounts[i + 1 :], tol) for i in range(len(amounts) - 1))


def _steady(amounts: list[float], tolerance: float) -> bool:
    mags = [abs(a) for a in amounts]
    if not mags or min(mags) == 0:
        return False
    jumps = [i for i in range(1, len(mags)) if abs(mags[i] - mags[i - 1]) / mags[i - 1] > tolerance]
    if not jumps:
        return True
    bounds = [0, *jumps, len(mags)]
    levels = [mags[bounds[i] : bounds[i + 1]] for i in range(len(bounds) - 1)]
    # a staircase is a price history only when each price was kept for a while
    if len(jumps) > 1 and any(len(lv) < MIN_BAND_OCCURRENCES for lv in levels[:-1]):
        return False
    return all(abs(a - lv[-1]) / lv[-1] <= tolerance for lv in levels[1:] for a in lv)


def detect_series(
    transactions: list[dict[str, Any]],
    *,
    today: date | None = None,
    amount_tolerance: float = SERIES_AMOUNT_TOLERANCE,
    date_tolerance_days: int = SERIES_DATE_TOLERANCE_DAYS,
    overrides: dict[str, dict[str, Any]] | None = None,
    aliases: dict[str, str] | None = None,
    known_ids: set[str] | frozenset[str] = frozenset(),
    merges: dict[str, list[str]] | None = None,
    splits: dict[str, str] | None = None,
    assignments: dict[str, str] | None = None,
    external_ids: set[str] | frozenset[str] = frozenset(),
    confirmed_ids: frozenset[str] | set[str] = frozenset(),
    _retry: bool = False,
) -> list[dict[str, Any]]:
    """Detect recurring series of any interval in booked transactions.

    The user's structure (#117 E, F): ``merges`` maps a target series id to
    the ids merged into it, ``splits`` a ``payee_key`` to a split mode
    (``reference`` / ``amount``), ``assignments`` a booking key to the series
    id the booking belongs to. ``external_ids`` are ids the caller resolves
    itself (manual contracts): bookings assigned to them never form a series.
    A booking assigned to an id that is neither detected nor external goes
    back to its own payee.

    Pending debits in ``transactions`` never form or price a series; one that
    lands about a period after the last booked payment proves the series is
    alive (``pending_since``), so a debit still pending at month end does not
    read as a missing payment (#115).

    ``overrides`` maps a series id to ``{"plan_mode", "plan_fixed_amount",
    "price_reviewed", "price_answer", "interval", "settlements"}``.
    Amounts in the result are in the bank sign (expense negative).

    Payees are grouped by their spelling-independent name, so a bank that
    changes punctuation, legal form or encoding does not split a series.
    ``aliases`` maps an ``alias_key`` to the id the series had before
    (see :func:`resolve_series_id`); each result carries its ``alias_key``.
    ``known_ids`` are ids that hold user data (stored contracts): a payee
    group that contains one of their spellings keeps that id.
    ``confirmed_ids`` are the contracts the user confirmed or edited: one of
    them is still listed when its payments no longer pass the strict test
    (:func:`_relaxed_part`).
    """
    today = today or date.today()
    overrides = overrides or {}
    assignments = assignments or {}
    assigned: dict[str, list[tuple[date, float, dict[str, Any]]]] = defaultdict(list)
    groups: dict[tuple[str, bool], list[tuple[date, float, dict[str, Any]]]] = defaultdict(list)
    pending: dict[tuple[str, bool], list[tuple[date, float, dict[str, Any]]]] = defaultdict(list)
    for txn in transactions:
        status = txn.get("_status")
        if status not in ("booked", "pending"):
            continue
        raw = counterparty_name(txn)
        day = effective_day(txn)
        if not _normalize_name(raw) or day is None:
            continue
        try:
            amount = float(txn.get("transactionAmount", {}).get("amount", 0))
        except (TypeError, ValueError):
            continue
        if amount == 0:
            continue
        target = assignments.get(booking_key(txn) or "") if status == "booked" else None
        if target:  # assigned by hand: leaves its payee group (#117 F)
            assigned[target].append((day, amount, txn))
            continue
        bucket = groups if status == "booked" else pending
        bucket[(canonical_name(raw), amount < 0)].append((day, amount, txn))

    # Usage-based payees: a settlement never prices or breaks the advance (#116).
    pool: dict[str, list[tuple[date, float, dict[str, Any]]]] = defaultdict(list)
    usage: set[str] = set()
    for (key, negative), rows in list(groups.items()):
        if not negative or not is_usage_payee(rows):
            continue
        usage.add(key)
        rows.sort(key=lambda r: r[0])
        rest, settle = split_settlements(rows)
        if settle and _series_parts(rest, date_tolerance_days, amount_tolerance):
            groups[(key, negative)] = rest
            pool[key] += settle
    for key in usage:
        incoming = groups.get((key, False))
        if not incoming:
            continue
        pool[key] += [r for r in incoming if is_settlement(r[2])]
        rest = [r for r in incoming if not is_settlement(r[2])]
        if rest:
            groups[(key, False)] = rest
        else:
            del groups[(key, False)]
    for rows in pool.values():
        rows.sort(key=lambda r: r[0])

    known = set(known_ids) | set(overrides) | set((aliases or {}).values())
    aliases = aliases or {}
    splits = splits or {}
    out: list[dict[str, Any]] = []
    staged: list[dict[str, Any]] = []
    claimed_by: dict[str, set[int]] = defaultdict(set)
    for canon, key, negative, rows in _keep_known_apart(groups, known):
        names = _names_first_seen(rows)
        name = names[-1]
        payee = alias_key(key, negative)
        parts = _series_parts(rows, date_tolerance_days, amount_tolerance, splits.get(payee))
        if not parts and negative:
            sid = resolve_series_id(key, names, negative, aliases, known)
            if sid in confirmed_ids:
                body, settle = split_settlements(rows) if canon in usage else (rows, [])
                parts = _relaxed_part(body, (overrides.get(sid) or {}).get("interval"))
                if parts and settle:
                    pool[canon] = sorted([*pool[canon], *settle], key=lambda r: r[0])
        if not parts:
            continue
        in_parts = {id(r) for p in parts for r in p.rows}
        loose = [r for r in rows if id(r) not in in_parts]
        # a payee split by spelling: each spelling keeps its own settlements (QA #116)
        mine = (lambda r: True) if key == canon else (lambda r, key=key: _row_name(r) == key)
        if negative:
            loose += [r for r in groups.get((canon, False), []) if mine(r)]
        own_pool = [r for r in pool.get(canon, []) if mine(r)] if negative else []
        base = _base_index(parts, key, negative, aliases)
        settle_rows = _settlements_per_part(parts, own_pool, base)
        claimed = claimed_by[canon]
        used: set[str] = set()
        part_pending = _assign_pending(parts, pending.get((key, negative), []))
        for i, part in enumerate(parts):
            sid = _part_id(
                part,
                is_base=i == base,
                canonical=key,
                names=names,
                negative=negative,
                aliases=aliases,
                known=known,
                used=used,
            )
            if confirmed_ids and sid not in confirmed_ids:
                theirs = {
                    aliases.get(alias_key(key + t, negative))
                    for other in parts
                    if other is not part
                    for t in (other.tag, *other.aka)
                }
                sid = (
                    _stored_level_id(part, key, negative, aliases, confirmed_ids - used - theirs)
                    or sid
                )
            used.add(sid)
            keys = [alias_key(key, negative)] if i == base else []
            keys += [alias_key(key + t, negative) for t in (part.tag, *part.aka) if t]
            if part.ref:
                keys.append(_ref_alias_key(part.ref, negative))
            staged.append(
                {
                    "sid": sid,
                    "name": name,
                    "negative": negative,
                    "part": part,
                    "pending": list(part_pending[i]),
                    "keys": keys,
                    "payee": payee,
                    "settle": settle_rows[i],
                    "loose": list(loose) if negative else [],
                    "claimed": claimed,
                    "usage": canon in usage,
                    "merged_from": [],
                    "assigned": [],
                    "extra_manual": [],
                }
            )
    live = {st["sid"] for st in staged} | set(external_ids)
    missing = {t for t in assigned if t not in live}
    if missing and not _retry:
        # a booking assigned to a series that is gone goes back to its payee
        return detect_series(
            transactions,
            today=today,
            amount_tolerance=amount_tolerance,
            date_tolerance_days=date_tolerance_days,
            overrides=overrides,
            aliases=aliases,
            known_ids=known_ids,
            merges=merges,
            splits=splits,
            assignments={k: v for k, v in assignments.items() if v not in missing},
            external_ids=external_ids,
            confirmed_ids=confirmed_ids,
            _retry=True,
        )
    staged = _apply_merges(
        _apply_assignments(staged, assigned),
        merges or {},
        date_tolerance_days,
        amount_tolerance,
        overrides,
    )
    for st in staged:
        sid, part, negative = st["sid"], st["part"], st["negative"]
        series = _build_series(
            sid,
            st["name"],
            negative,
            part.rows,
            part.interval,
            today,
            date_tolerance_days,
            overrides,
            st["pending"],
            amount_tolerance,
            st.get("streams"),
        )
        keys = st["keys"]
        series["alias_key"] = keys[0]
        series["alias_keys"] = keys
        series["payee_key"] = st["payee"]
        series["split_by"] = splits.get(st["payee"])
        series["merged_from"] = st["merged_from"]
        series["assigned"] = sorted(
            (_assigned_entry(r) for r in st["assigned"]), key=lambda e: e["date"]
        )
        # an assigned refund is no payment, but the booking still belongs here
        series["ledger_ids"] += [
            a["key"] for a in series["assigned"] if a["key"] and a["key"] not in series["ledger_ids"]
        ]
        series["confidence"] = score_series(
            part.rows, part.interval, series["category"], part.ref, series["pauses"]
        )
        series["candidate"] = is_candidate(series["confidence"])
        series["kind_suggested"] = suggest_kind(
            part.rows, part.interval, series["category"], series["confidence"]["reasons"]
        )
        series["kind_trait"] = series_trait(part.rows)
        settlements, candidates = attach(
            st["settle"],
            st["loose"],
            [*(overrides.get(sid, {}).get("settlements") or ()), *st["extra_manual"]],
            today,
            st["claimed"],
        )
        series["settlements"] = settlements
        series["settlement_candidates"] = candidates
        series["advance_at_settlement"] = advance_basis(part.rows, settlements)
        if negative and not series["kind_trait"] and (settlements or st["usage"]):
            series["kind_trait"] = TRAIT_USAGE_BASED
        out.append(series)
    out.sort(key=lambda s: s["annual_cost"], reverse=True)
    return out


# ---------------------------------------------------------------------------
# The user's structure: merges, splits, booking assignments (#117 E, F)
# ---------------------------------------------------------------------------
#
# Applied on every detection, never stored in the ledger: a split forces
# ``_series_parts`` (above), an assigned booking leaves its own payee group
# and joins the chosen series, a merge moves the payments of its sources into
# the target. Ids stay those the detector derives, so undoing any of it
# brings the original series back under their old ids.


def _assigned_entry(row) -> dict[str, Any]:
    txn = row[2]
    return {
        "key": booking_key(txn),
        "date": row[0].isoformat(),
        "amount": round(row[1], 2),
        "name": " ".join(counterparty_name(txn).split()),
    }


def _apply_assignments(staged, assigned):
    """Bookings the user assigned to a series join it: a payment in the
    series' direction as a payment, the opposite sign (refund, credit) as a
    hand-assigned settlement."""
    if not assigned:
        return staged
    for st in staged:
        rows = assigned.get(st["sid"])
        if not rows:
            continue
        pay = [r for r in rows if (r[1] < 0) == st["negative"]]
        back = [r for r in rows if (r[1] < 0) != st["negative"]]
        part = st["part"]
        if pay:
            st["part"] = _Part(
                sorted([*part.rows, *pay], key=lambda r: r[0]), part.interval, part.tag, part.ref
            )
        st["loose"] = [*st["loose"], *back]
        st["extra_manual"] = [booking_key(r[2]) for r in back]
        st["assigned"] = list(rows)
    return staged


def _merged_side_by_side(a, b, interval: str, date_tol: int, amount_tol: float) -> bool:
    """Two merged streams run in parallel, also when both are too young for
    :func:`_parallel`: the earlier one is still paid after the later one began,
    at least twice or with both paid up to the same period. One shared period
    at the same price after a longer history stays a switch."""
    tol = min(date_tol, 2) if interval == "weekly" else date_tol
    if _parallel(a, b, tol):
        return True
    old, new = sorted((a, b), key=lambda s: s[0][0])
    later = [r[0] for r in old if (r[0] - new[0][0]).days > tol]
    if not later or (later[0] - new[-1][0]).days > tol:
        return False  # it stopped, or came back only after the other one ended
    if len(later) >= 2:
        return True
    if (new[-1][0] - later[0]).days > INTERVALS[interval][0] + tol + 2:
        return False
    low, high = sorted(statistics.median(abs(r[1]) for r in s) for s in (old, new))
    return len(old) < MIN_BAND_OCCURRENCES or high > low * (1 + amount_tol)


def _add_stream(streams, rows, interval: str, date_tol: int, amount_tol: float) -> None:
    """Add a merged series' payments: to the stream they continue (the closest
    in amount), else as a stream of their own."""
    typical = statistics.median(abs(r[1]) for r in rows)
    free = [
        i
        for i, s in enumerate(streams)
        if not _merged_side_by_side(s, rows, interval, date_tol, amount_tol)
    ]
    if not free:
        streams.append(list(rows))
        return
    best = min(free, key=lambda i: abs(statistics.median(abs(r[1]) for r in streams[i]) - typical))
    streams[best] = sorted([*streams[best], *rows], key=lambda r: r[0])


def _apply_merges(
    staged, merges: dict[str, list[str]], date_tol: int, amount_tol: float, overrides=None
):
    """Move the payments of every merge source into its target, with its
    settlements: keyword ones, its loose bookings and the keys assigned by
    hand (stored on the source or via an assignment). A merge whose target is
    not detected right now changes nothing.

    A source that continues the target (a switch of bank or payment way)
    becomes one stream with it; one that runs beside it stays a stream of its
    own (``streams``), so the merged contract costs the sum of both."""
    overrides = overrides or {}
    if not merges:
        return staged
    by_id = {st["sid"]: st for st in staged}
    gone: set[str] = set()
    for target, sources in merges.items():
        tgt = by_id.get(target)
        if tgt is None or target in gone:
            continue
        for sid in sources:
            src = by_id.get(sid)
            if src is None or sid in gone or sid == target:
                continue
            if src["negative"] != tgt["negative"]:  # the API refuses this (merge_sign_mismatch)
                _LOGGER.warning("Skipping a stored merge of an expense and an income series")
                continue
            streams = tgt.setdefault("streams", [tgt["part"].rows])
            _add_stream(streams, src["part"].rows, src["part"].interval, date_tol, amount_tol)
            rows = sorted([*tgt["part"].rows, *src["part"].rows], key=lambda r: r[0])
            # parallel streams mix their dates: the target's rhythm stays
            found = _as_series(rows, date_tol, amount_tol) if len(streams) == 1 else None
            interval = found[1] if found else tgt["part"].interval
            tgt["part"] = _Part(rows, interval, tgt["part"].tag, tgt["part"].ref)
            tgt["pending"] += src["pending"]
            tgt["assigned"] += src["assigned"]
            tgt["settle"] = sorted([*tgt["settle"], *src["settle"]], key=lambda r: r[0])
            seen = {id(r) for r in tgt["loose"]}
            tgt["loose"] = [*tgt["loose"], *(r for r in src["loose"] if id(r) not in seen)]
            tgt["extra_manual"] = [
                *tgt["extra_manual"],
                *src["extra_manual"],
                *(overrides.get(sid, {}).get("settlements") or ()),
            ]
            tgt["usage"] = tgt["usage"] or src["usage"]
            tgt["merged_from"].append({"id": sid, "name": src["name"]})
            gone.add(sid)
    return [st for st in staged if st["sid"] not in gone]


# ---------------------------------------------------------------------------
# One payee, several series (#108)
# ---------------------------------------------------------------------------
#
# A lender with two loans, an app store with a subscription and one-off
# purchases, a BNPL provider with a membership and instalments: one payee
# name, several payment streams. A payee group is split
#  - by contract reference (loan / contract / customer / mandate number in the
#    remittance text) when two or more references each recur and run at the
#    same time - a reference that merely changes once (new mandate) is a
#    successor, not a second contract;
#  - else, only when the whole group is no series, into amount bands; finite
#    instalments ("Teil 1/3", "Rate 2 von 6") never form a band.
# A real price step is therefore never split: the whole group is a series.

_REF_KEYWORDS = (
    r"darlehen(?:skonto|s?-?nr)?|kredit(?:konto|-?nr)?|vertrag(?:s?nummer|s?-?nr)?"
    r"|vertragskonto|kunden-?(?:nr|nummer)|kd-?nr|mandat(?:s?referenz)?|mref"
    r"|police(?:n-?nr)?|versicherungs(?:schein|nummer)(?:-?nr)?"
    r"|mitglieds-?(?:nr|nummer)|loan|contract"
)
_REF = re.compile(
    rf"\b(?:{_REF_KEYWORDS})\b\.?[\s:#.-]*(?:(?:nr|no)\b\.?[\s:#.-]*)?"
    r"([a-z]{0,4}-?\d[\d/-]{3,}\w*)",
    re.IGNORECASE,
)
MIN_BAND_OCCURRENCES = 3
BAND_TOLERANCE = 0.05  # a stream inside a mixed payee keeps its amount; steps are joined
_FINITE_INSTALMENT = re.compile(r"\b(?:teil|rate)\s*\d+\s*(?:/|von|of)\s*\d+\b", re.IGNORECASE)


def contract_reference(remittance: str) -> str:
    """Contract / loan / customer / mandate number named in ``remittance``.

    Only a number that follows a contract keyword counts, so a varying order
    or invoice number never splits a payee ("" when none).
    """
    match = _REF.search(remittance or "")
    return match.group(1).lower().rstrip("/-") if match else ""


REMITTANCE_SAMPLES = 3
REMITTANCE_SAMPLE_LEN = 140


def _remittance_samples(txns: list[dict[str, Any]]) -> list[str]:
    """Distinct purpose texts of the latest bookings, for the contract search (#118)."""
    out: list[str] = []
    for txn in reversed(txns):
        text = " ".join(remittance_text(txn).split())[:REMITTANCE_SAMPLE_LEN]
        if text and text not in out:
            out.append(text)
        if len(out) >= REMITTANCE_SAMPLES:
            break
    return out


def _digest(value: str) -> str:
    return hashlib.sha1(value.encode()).hexdigest()[:10]  # noqa: S324 - not security


def _ref_alias_key(ref: str, negative: bool) -> str:
    """Name-independent alias key of a contract reference (hashed, never the number)."""
    return alias_key("#ref:" + _digest(ref), negative)


class _Part:
    """One series inside a payee group."""

    __slots__ = ("account", "aka", "interval", "newborn", "ref", "rows", "tag")

    def __init__(self, rows, interval: str, tag: str = "", ref: str = "") -> None:
        self.rows = rows
        self.interval = interval
        # "" for the whole group, else "#<ref hash>" / "~<band hash>" / "@<account hash>" / "=<n>"
        self.tag = tag
        self.ref = ref
        self.account = ""  # account key when the payee was split by account
        # split off a series that stood alone before (see _adopt)
        self.newborn = False  # the new stream: never takes the old series' id
        self.aka: tuple[str, ...] = ()  # the old series: the tag the split would have given it


def _one_per_day(rows):
    """One row of each day, the closest in amount to the day before (the first
    row on the first day): same-day duplicates carry no interval information,
    and which of them comes first in the ledger is chance."""
    dedup: list[tuple[date, float, dict[str, Any]]] = []
    for row in rows:
        if dedup and dedup[-1][0] == row[0]:
            if len(dedup) > 1:
                before = abs(dedup[-2][1])
                if abs(abs(row[1]) - before) < abs(abs(dedup[-1][1]) - before):
                    dedup[-1] = row
            continue
        dedup.append(row)
    return dedup


def _as_series(rows, date_tol: int, amount_tol: float):
    """``(deduplicated rows, interval)`` when ``rows`` form a series, else None."""
    dedup = _one_per_day(rows)
    if len(dedup) < 2:
        return None
    amounts = [r[1] for r in dedup]
    fixed_price = _steady(amounts, min(amount_tol, FIXED_PRICE_TOLERANCE))
    interval = _classify_interval([r[0] for r in dedup], date_tol, allow_pauses=fixed_price)
    if interval is None or not _amounts_consistent(amounts, amount_tol):
        return None
    return dedup, interval


BROKEN_MIN_PAYMENTS = 5  # regular payments a broken history must still show


def _broken_series(rows, date_tol: int, amount_tol: float):
    """Like :func:`_as_series` for a history with gaps of any length: a moved
    debit day, a long break, an import that ends before the live data starts.

    The last resort after the whole group and its amount bands. The rows are
    cut wherever a gap is not one period; runs that keep the rhythm strictly
    must hold two thirds of all payments and ``BROKEN_MIN_PAYMENTS``, which
    randomly spaced purchases at one price do not. All rows belong to the series then, so the payment after
    the gap keeps it alive at once.
    """
    dedup = _one_per_day(rows)
    if len(dedup) < BROKEN_MIN_PAYMENTS or not _amounts_consistent(
        [r[1] for r in dedup], amount_tol
    ):
        return None
    gaps = [(dedup[i][0] - dedup[i - 1][0]).days for i in range(1, len(dedup))]
    med = statistics.median(gaps)
    for interval, (nominal, _per_year, _min_occ) in INTERVALS.items():
        weekly = interval == "weekly"
        tol = min(date_tol, 2) if weekly else date_tol + 2
        if abs(med - nominal) > tol:
            continue
        runs = [[dedup[0]]]
        for gap, row in zip(gaps, dedup[1:], strict=True):
            if _gap_periods(gap, nominal, tol, False) == 1:
                runs[-1].append(row)
            else:
                runs.append([row])
        kept = 0
        for run in runs:
            found = _as_series(run, date_tol, amount_tol)
            regular = _band_is_regular(run, interval, min(date_tol, 2) if weekly else date_tol)
            if found and found[1] == interval and regular:
                kept += len(run)
        enough = kept >= BROKEN_MIN_PAYMENTS and kept * 3 >= len(dedup) * 2
        return (dedup, interval) if enough else None
    return None


RELAXED_DATE_TOLERANCE_DAYS = 20
RELAXED_AMOUNT_TOLERANCE = 1.0


def _relaxed_part(rows, interval: str | None) -> list[_Part]:
    """The series of a contract the user confirmed, though its payments no
    longer pass the strict test: one late debit or an unusual amount must not
    take a confirmed contract with its terms off the page.

    Only when the rows still read as one stream: every amount near the median
    and no more payments than the rhythm allows. ``interval`` is the rhythm
    the user set, if any. Never the amount bands - a confirmed subscription
    must not absorb the other purchases at the same shop.

    Known limit: only a payee's own series is rescued, not one that is a
    reference or amount part of a split payee.
    """
    dedup = _one_per_day(
        [r for r in rows if not _FINITE_INSTALMENT.search(remittance_text(r[2]))]
    )
    if len(dedup) < 2:
        return []
    mid = statistics.median(abs(r[1]) for r in dedup)
    if any(not mid / 2 <= abs(r[1]) <= mid * 2 for r in dedup):
        return []
    found = _as_series(dedup, RELAXED_DATE_TOLERANCE_DAYS, RELAXED_AMOUNT_TOLERANCE)
    rhythm = found[1] if found else interval
    if rhythm not in INTERVALS:
        return []
    span = (dedup[-1][0] - dedup[0][0]).days
    if len(dedup) > span / INTERVALS[rhythm][0] + 2:
        return []
    return [_Part(dedup, rhythm)]


def _amount_bands(rows, tolerance: float):
    """Rows clustered around their most frequent amounts, each band within
    ``tolerance`` of its anchor; a price step becomes two bands that
    :func:`_join_successors` puts back together."""
    left = list(rows)
    bands: list[list[tuple[date, float, dict[str, Any]]]] = []
    while left:
        counts: dict[float, int] = defaultdict(int)
        for row in left:
            counts[round(abs(row[1]), 2)] += 1
        anchor = max(counts, key=lambda a: (counts[a], a))
        band = [r for r in left if abs(abs(r[1]) - anchor) <= anchor * tolerance]
        left = [r for r in left if r not in band]
        bands.append(sorted(band, key=lambda r: r[0]))
    return bands


def _whole_or_bands(rows, date_tol: int, amount_tol: float, tag: str = "", ref: str = ""):
    """The series in ``rows``: all of them, else streams by account, amount
    bands, or (last) one series with a broken rhythm."""
    whole = _as_series(rows, date_tol, amount_tol)
    if whole:
        one = [_Part(whole[0], whole[1], tag, ref)]
        if not _repeats_by_day(rows):
            return one
        return _adopt(one, _side_by_side(rows, whole[0], date_tol, amount_tol, tag)) or one
    plain = [r for r in rows if not _FINITE_INSTALMENT.search(remittance_text(r[2]))]
    parts = _band_parts(plain, date_tol, amount_tol, tag)
    by_account = _account_parts(rows, date_tol, amount_tol, tag)
    if _covered(by_account) > _covered(parts):
        return _adopt(parts, by_account)
    if not parts:
        broken = _broken_series(plain, date_tol, amount_tol)
        if broken:
            return [_Part(broken[0], broken[1], tag, ref)]
    return parts


def _band_parts(plain, date_tol: int, amount_tol: float, tag: str) -> list[_Part]:
    found = [
        _as_series(band, date_tol, amount_tol) for band in _amount_bands(plain, BAND_TOLERANCE)
    ]
    streams = sorted(
        (f for f in found if f and _band_is_regular(f[0], f[1], date_tol)),
        key=lambda f: f[0][0][0],
    )
    parts = []
    for rows_, interval in _join_successors(streams, date_tol, amount_tol):
        # a band never claims the reference: two bands would fight over it
        parts.append(_Part(rows_, interval, _band_tag(rows_, tag)))
    return parts


def _band_tag(rows, tag: str) -> str:
    mid = statistics.median(abs(r[1]) for r in rows[:MIN_BAND_OCCURRENCES])
    return f"{tag}~{_digest(f'{mid:.2f}')}"


# Two contracts with one payee: :func:`_as_series` keeps one booking a day and
# knows no accounts, so a second contract on the same day or a second person's
# debit from another account would be lost or break the rhythm.


def _repeats_by_day(rows) -> bool:
    """From the first to the last day with two or more bookings most days carry
    them - more than a stray double charge. The days before and after do not
    count: the second contract may have started later or ended earlier."""
    counts: dict[date, int] = defaultdict(int)
    for row in rows:
        counts[row[0]] += 1
    days = sorted(counts)
    repeated = [i for i, day in enumerate(days) if counts[day] > 1]
    if len(repeated) < MIN_BAND_OCCURRENCES:
        return False
    return len(repeated) * 2 >= repeated[-1] - repeated[0] + 1


def _side_by_side(rows, kept, date_tol: int, amount_tol: float, tag: str) -> list[_Part]:
    """The parallel contracts behind same-day bookings: one per amount or per
    account, whichever explains more payments, else (equal amounts on one
    account) the first and the second booking of each day. ``kept`` are the
    rows :func:`_as_series` read. Fewer than two -> []."""
    plain = [r for r in rows if not _FINITE_INSTALMENT.search(remittance_text(r[2]))]
    bands = _band_parts(plain, date_tol, amount_tol, tag)
    if not _any_parallel([p.rows for p in bands]):
        bands = []
    by_account = _account_parts(rows, date_tol, amount_tol, tag)
    if bands or by_account:
        return by_account if _covered(by_account) > _covered(bands) else bands
    amount_of = {r[0]: abs(r[1]) for r in kept}
    by_day: dict[date, list[tuple[date, float, dict[str, Any]]]] = defaultdict(list)
    for row in rows:
        if abs(abs(row[1]) - amount_of[row[0]]) <= amount_of[row[0]] * BAND_TOLERANCE:
            by_day[row[0]].append(row)
    streams: dict[int, list[tuple[date, float, dict[str, Any]]]] = defaultdict(list)
    for day in sorted(by_day):  # never by input order: the ids must not depend on it
        same = sorted(by_day[day], key=lambda r: (abs(r[1]), str(r[2].get("_ledger_id") or "")))
        for n, row in enumerate(same, 1):
            streams[n].append(row)
    parts = []
    for n, rs in streams.items():
        found = _as_series(rs, date_tol, amount_tol)
        if found and _band_is_regular(found[0], found[1], date_tol):
            parts.append(_Part(found[0], found[1], f"{tag}={n}"))
    return parts if _any_parallel([p.rows for p in parts]) else []


def _covered(parts: list[_Part]) -> int:
    return sum(len(p.rows) for p in parts)


def _account_parts(rows, date_tol: int, amount_tol: float, tag: str) -> list[_Part]:
    """One payee paid from several accounts at the same time (two persons'
    gym). A contract that moved to another account does not run in parallel
    and stays one series -> []."""
    by_account: dict[str, list[tuple[date, float, dict[str, Any]]]] = defaultdict(list)
    for row in rows:
        by_account[str(row[2].get("_account_key") or "")].append(row)
    if len(by_account) < 2:
        return []
    parts: list[_Part] = []
    for account in sorted(by_account):
        own = _whole_or_bands(
            by_account[account], date_tol, amount_tol, f"{tag}@{_digest(account)}"
        )
        for part in own:
            if _band_is_regular(part.rows, part.interval, date_tol):
                part.account = account
                parts.append(part)
    crosses = any(
        a.account != b.account and _parallel(a.rows, b.rows) for a in parts for b in parts
    )
    if not crosses:
        return []
    # the same streams may come out as amount bands next time: remember those tags too
    bands = [_band_tag(p.rows, tag) for p in parts]
    own_bands = [_band_tag(p.rows, f"{tag}@{_digest(p.account)}") for p in parts]
    for i, part in enumerate(parts):
        more = [t[i] for t in (own_bands, bands) if t.count(t[i]) == 1]
        part.aka = tuple(dict.fromkeys(t for t in (*part.aka, *more) if t != part.tag))
    return parts


def _adopt(old: list[_Part], new: list[_Part]) -> list[_Part]:
    """Split ``old`` into ``new`` without moving the user's data: the new part
    that holds an old part's first payment (else the earliest that shares any)
    keeps its tag (so its id and the stored contract), every other one is a
    newborn with an id of its own. Shared payments are not counted: on a day
    with two bookings the old part held either one, by input order."""
    if not old or not new:
        return new
    for part in new:
        part.newborn = True
    for was in old:
        mine = {id(r) for r in was.rows}
        first = id(was.rows[0])
        heirs = [p for p in new if p.newborn and any(id(r) in mine for r in p.rows)]
        if not heirs:
            continue
        order = [(all(id(r) != first for r in p.rows), p.rows[0][0], p.tag) for p in heirs]
        heir = heirs[order.index(min(order))]
        heir.newborn = False
        if heir.tag != was.tag:
            heir.aka = (*heir.aka, heir.tag)
        heir.tag, heir.ref = was.tag, was.ref
    return new


def _base_index(parts: list[_Part], canonical: str, negative: bool, aliases: dict[str, str]) -> int:
    """Which part keeps the payee's own id: the earliest one, never a newborn;
    same day -> the tag decides, not input order. A payee split by account or
    by same-day bookings keeps the part that was remembered for it."""
    mine = aliases.get(alias_key(canonical, negative))
    if mine and any(p.newborn or p.aka or p.account for p in parts):
        for i, p in enumerate(parts):
            tags = [t for t in (p.tag, *p.aka) if t]
            if any(aliases.get(alias_key(canonical + t, negative)) == mine for t in tags):
                return i
    order = [(p.newborn, p.rows[0][0], p.tag) for p in parts]
    return order.index(min(order))


def _band_is_regular(rows, interval: str, date_tol: int) -> bool:
    """A band cut out of a mixed payee needs more evidence than a whole payee:
    at least three payments, each within ``date_tol`` days of the date the one
    before it predicts. Two similar purchases a month apart are chance."""
    if len(rows) < MIN_BAND_OCCURRENCES:
        return False
    return all(
        abs((rows[i][0] - _add_period(rows[i - 1][0], interval)).days) <= date_tol
        for i in range(1, len(rows))
    )


def _join_successors(streams, date_tol: int, amount_tol: float):
    """Join a band that continues where an earlier one stopped (a price step
    beside a one-off purchase splits a series into two bands). With several
    contracts side by side the smallest price step goes first."""
    joined = list(streams)
    while True:
        fits = []
        for i, (earlier, rhythm) in enumerate(joined):
            for j, (later, interval) in enumerate(joined):
                gap = (later[0][0] - earlier[-1][0]).days
                if rhythm != interval or not 0 < gap <= INTERVALS[interval][0] + date_tol + 2:
                    continue
                merged = _as_series(earlier + later, date_tol, amount_tol)
                if merged:
                    old, new = abs(earlier[-1][1]), abs(later[0][1])
                    fits.append((max(old, new) / min(old, new), i, j, merged))
        if not fits:
            return joined
        _step, i, j, merged = min(fits, key=lambda x: x[:3])
        joined[i] = merged
        del joined[j]


SPLIT_REFERENCE = "reference"
SPLIT_AMOUNT = "amount"
SPLIT_MODES = (SPLIT_REFERENCE, SPLIT_AMOUNT)


def _forced_parts(rows, by_ref, date_tol: int, amount_tol: float, force: str) -> list[_Part]:
    """A split the user asked for (#117 E): by contract reference or by amount
    band, even where the detector saw one series. Fewer than two parts -> []."""
    if force == SPLIT_REFERENCE:
        parts: list[_Part] = []
        rest: list[tuple[date, float, dict[str, Any]]] = []
        for ref, rs in by_ref.items():
            found = _as_series(rs, date_tol, amount_tol) if ref else None
            if found:
                parts.append(_Part(found[0], found[1], "#" + _digest(ref), ref))
            else:
                rest += rs
        if rest:
            parts += _whole_or_bands(sorted(rest, key=lambda r: r[0]), date_tol, amount_tol, "#-")
        return parts if len(parts) >= 2 else []
    plain = [r for r in rows if not _FINITE_INSTALMENT.search(remittance_text(r[2]))]
    parts = []
    for band in _amount_bands(plain, BAND_TOLERANCE):
        found = _as_series(band, date_tol, amount_tol)
        if found:
            parts.append(_Part(found[0], found[1], _band_tag(found[0], "")))
    return parts if len(parts) >= 2 else []


def _series_parts(rows, date_tol: int, amount_tol: float, force: str | None = None) -> list[_Part]:
    """The series inside one payee group (date-sorted ``rows``); ``force`` is
    a split mode the user chose for this payee."""
    by_ref: dict[str, list[tuple[date, float, dict[str, Any]]]] = defaultdict(list)
    for row in rows:
        by_ref[contract_reference(remittance_text(row[2]))].append(row)
    if force in SPLIT_MODES:
        forced = _forced_parts(rows, by_ref, date_tol, amount_tol, force)
        if forced:
            return forced
    # only a reference whose payments are a series of their own is a contract
    recurring = {
        ref: rs
        for ref, rs in by_ref.items()
        if ref
        and (_as_series(rs, date_tol, amount_tol) or _broken_series(rs, date_tol, amount_tol))
    }
    if len(recurring) >= 2 and _run_in_parallel(list(recurring.values())):
        parts: list[_Part] = []
        for ref, part_rows in recurring.items():
            parts += _whole_or_bands(part_rows, date_tol, amount_tol, "#" + _digest(ref), ref)
        rest = sorted(
            (r for ref, rs in by_ref.items() if ref not in recurring for r in rs),
            key=lambda r: r[0],
        )
        return parts + _whole_or_bands(rest, date_tol, amount_tol, "#-")
    single_ref = next(iter(by_ref)) if len(by_ref) == 1 else ""
    return _whole_or_bands(rows, date_tol, amount_tol, ref=single_ref)


def _settlements_per_part(parts, pool, base: int):
    """Keyword settlements per part: by contract reference, the rest to the
    part ``base`` (the payee's own series)."""
    out: list[list[tuple[date, float, dict[str, Any]]]] = [[] for _ in parts]
    refs = {p.ref: i for i, p in enumerate(parts) if p.ref}
    for row in pool:
        out[refs.get(contract_reference(remittance_text(row[2])), base)].append(row)
    return out


def _run_in_parallel(streams) -> bool:
    """Two of the date-sorted ``streams`` overlap in time."""
    spans = sorted((s[0][0], s[-1][0]) for s in streams)
    return any(spans[i][0] <= spans[i - 1][1] for i in range(1, len(spans)))


def _parallel(a, b, tol: int = 0) -> bool:
    """Two date-sorted streams run side by side: at least two payments of each
    fall into the time both cover (``tol`` days wider). One shared period is a
    switch (a new bank account, PayPal to direct debit), not a second contract."""
    slack = timedelta(days=tol)
    lo, hi = max(a[0][0], b[0][0]) - slack, min(a[-1][0], b[-1][0]) + slack
    return all(sum(1 for r in rows if lo <= r[0] <= hi) >= 2 for rows in (a, b))


def _any_parallel(streams) -> bool:
    return any(
        _parallel(streams[i], streams[j]) for i in range(len(streams)) for j in range(i)
    )


def _part_id(
    part: _Part,
    *,
    is_base: bool,
    canonical: str,
    names: list[str],
    negative: bool,
    aliases: dict[str, str],
    known: set[str],
    used: set[str],
) -> str:
    """Id of one part: its own remembered alias first; the earliest part keeps
    the payee's id, every other part gets an id derived from its tag."""
    candidates = []
    if part.ref:
        candidates.append(aliases.get(_ref_alias_key(part.ref, negative)))
    if part.tag:
        candidates.append(aliases.get(alias_key(canonical + part.tag, negative)))
    candidates += [aliases.get(alias_key(canonical + t, negative)) for t in part.aka]
    if is_base:
        candidates.append(resolve_series_id(canonical, names, negative, aliases, known))
    for sid in candidates:
        if sid and sid not in used:
            return sid
    sid = series_id(f"{names[0]} {part.tag or part.ref}", negative)
    n = 1
    while sid in used:  # two tags may still collide; ids within a payee must not
        n += 1
        sid = series_id(f"{names[0]} {part.tag or part.ref} {n}", negative)
    return sid


def _stored_level_id(
    part: _Part,
    canonical: str,
    negative: bool,
    aliases: dict[str, str],
    stored: set[str] | frozenset[str],
) -> str | None:
    """The id a later price of this series had while it still counted as a
    contract of its own, when the user stored something under it: a series
    that is joined up now must not drop what the user knows about it."""
    level: list[Any] = []
    levels = [level]
    for row in part.rows:
        if level and abs(abs(row[1]) - abs(level[0][1])) > abs(level[0][1]) * BAND_TOLERANCE:
            level = []
            levels.append(level)
        level.append(row)
    for rows in reversed(levels[1:]):  # the latest price is the contract the user sees
        for prefix in dict.fromkeys((part.tag.split("~")[0], "")):
            sid = aliases.get(alias_key(canonical + _band_tag(rows, prefix), negative))
            if sid in stored:
                return sid
    return None


def _most_common_value(values: list[Any], default: Any) -> Any:
    counts: dict[Any, int] = {}
    for v in values:
        if v not in (None, ""):
            counts[v] = counts.get(v, 0) + 1
    return max(counts, key=counts.get) if counts else default


def _build_series(
    sid: str,
    name: str,
    negative: bool,
    rows: list[tuple[date, float, dict[str, Any]]],
    interval: str,
    today: date,
    date_tol: int,
    overrides: dict[str, dict[str, Any]],
    pending: Any = (),
    amount_tol: float = SERIES_AMOUNT_TOLERANCE,
    streams: Any = None,
) -> dict[str, Any]:
    """One series. ``streams`` (two or more) are the payment streams of a
    merged contract that run in parallel: it costs the sum of those that have
    not ended."""
    nominal, per_year, _ = INTERVALS[interval]
    dates = [r[0] for r in rows]
    amounts = [r[1] for r in rows]
    ov = overrides.get(sid, {})
    mode = ov.get("plan_mode") if ov.get("plan_mode") in PLAN_MODES else PLAN_MODE_AUTO
    fixed = ov.get("plan_fixed_amount")
    if streams and len(streams) >= 2:
        runs = [([r[0] for r in s], [r[1] for r in s]) for s in streams]
        live = [
            run
            for run in runs
            if _overdue_days(run[0][-1], _pauses(run[0], interval, date_tol), interval, today)
            <= ended_after_days(nominal)
        ] or runs
    else:
        runs = live = [(dates, amounts)]

    def planned(run) -> float:
        paid = _answered_amounts(*run, ov) if mode == PLAN_MODE_AUTO else run[1]
        return plan_amount(paid, mode, fixed if len(runs) == 1 else None)

    plans = [planned(run) for run in live]
    plan = round(sum(plans), 2)
    if mode == PLAN_MODE_FIXED and fixed is not None:
        plan = plan_amount(amounts, mode, fixed)  # the user's total for all streams

    hits = [
        _pending_alive(
            run[0][-1],
            _add_period(run[0][-1], interval),
            pending,
            amount,
            nominal,
            amount_tol,
            today,
            date_tol,
        )
        for run, amount in zip(live, plans, strict=True)
    ]
    alive = max((h for h in hits if h), default=None)
    last_day = max(alive, dates[-1]) if alive else dates[-1]
    next_expected = _add_period(last_day, interval)
    by_run = [_pauses(run[0], interval, date_tol) for run in live]
    pauses = sum(p[0] for p in by_run)
    pauses_recent = max(p[1] for p in by_run)
    longest = max(p[2] for p in by_run)
    overdue = _overdue_days(last_day, (pauses, pauses_recent, longest), interval, today)
    status = overdue_status(overdue, nominal, date_tol)

    sign = -1.0 if negative else 1.0
    price_change = None
    steps = []
    for n, run in enumerate(live):
        step = _price_step(*run, today)
        if step is not None:  # one stream's step moves the price of the whole contract
            rest = sum(round(abs(o[1][-1]), 2) for i, o in enumerate(live) if i != n)
            steps.append((step[0] + rest, step[1] + rest, step[2]))
    if steps:
        prev, last, day = max(steps, key=lambda x: x[2])
        price_change = {
            "previous": round(sign * prev, 2),
            "last": round(sign * last, 2),
            "change_pct": round((last - prev) / prev * 100, 1) if prev else None,
            "increase": last > prev,
            "date": day.isoformat(),
        }

    txns = [r[2] for r in rows]
    latest = txns[-1] if txns else {}
    raw_name = counterparty_name(latest) if latest else ""
    return {
        "id": sid,
        "creditor": name,
        "display_name": " ".join(str(raw_name).split()) or name,
        "direction": "out" if negative else "in",
        "interval": interval,
        "period_days": nominal,
        "occurrences": len(rows),
        "first_seen": dates[0].isoformat(),
        "last_seen": last_day.isoformat(),
        "pending_since": alive.isoformat() if alive else None,
        "expected_day": _most_common([d.day for d in dates]),
        "last_amount": round(amounts[-1], 2),
        "previous_amount": round(amounts[-2], 2) if len(amounts) >= 2 else None,
        "amounts": [round(a, 2) for a in amounts[-12:]],
        "dates": [d.isoformat() for d in dates[-12:]],
        # parallel streams of a merged contract, each priced on its own ([] = one stream)
        "streams": [
            {
                "amounts": [round(a, 2) for a in run[1][-12:]],
                "dates": [d.isoformat() for d in run[0][-12:]],
            }
            for run in live
        ]
        if len(runs) > 1
        else [],
        "next_expected": next_expected.isoformat(),
        "expected_amount": round(sign * plan, 2),
        "plan_mode": mode,
        "plan_fixed_amount": fixed if mode == PLAN_MODE_FIXED else None,
        "plan_amount": round(sign * plan, 2),
        "annual_cost": round(plan * per_year, 2),  # full rhythm, pauses ignored
        "pauses": pauses,
        "pauses_recent": pauses_recent,
        "pause_pattern": pauses_recent >= PAUSE_PATTERN_MIN,
        "status": status,
        "price_change": price_change,
        # the bookings' own category: a contract's choice must not feed back into itself (#177)
        "category": _most_common_value(
            [t.get("_own_category") or t.get("category") for t in txns], "other"
        ),
        # bookings of the series, for inherited category and labels (#113); hashes only
        "ledger_ids": [
            f"{t.get('_account_key') or ''}|{t['_ledger_id']}" for t in txns if t.get("_ledger_id")
        ],
        "account_key": _most_common_value([t.get("_account_key") for t in txns], ""),
        "account_type": _most_common_value([t.get("_account_type") for t in txns], "personal"),
        "account_person": _most_common_value([t.get("_account_person") for t in txns], ""),
        "remittance": _remittance_samples(txns),
    }


def _overdue_days(
    last: date, pauses: tuple[int, int, int], interval: str, today: date
) -> int:
    """Days the next payment after ``last`` is late (negative: not due yet).
    A series that paused before may pause again as long as it did then."""
    _total, recent, longest = pauses
    slack = (longest - 1) * INTERVALS[interval][0] if recent else 0
    return (today - _add_period(last, interval)).days - slack


PRICE_STEP_MAX_AGE_DAYS = 365


def _price_step(
    dates: list[date], amounts: list[float], today: date
) -> tuple[float, float, date] | None:
    """``(previous, new, date)`` of the latest price change, else None.

    The last two payments differ -> that change. Otherwise a step the last
    payments kept (85, 85, 95, 95, 95) still counts within a year, but only
    after a steady previous price: a single outlier in between (a doubled
    instalment) is no step (#116).
    """
    mags = [round(abs(a), 2) for a in amounts]
    if len(mags) < 2:
        return None
    if mags[-1] != mags[-2]:
        if len(mags) >= 3 and mags[-3] == mags[-1] and mags[-2] >= mags[-1] * CATCH_UP_RATIO:
            return None  # back to the usual price after one doubled instalment
        return mags[-2], mags[-1], dates[-1]
    i = len(mags) - 1
    while i > 0 and mags[i - 1] == mags[-1]:
        i -= 1
    if i == 0 or (i >= 2 and mags[i - 2] != mags[i - 1]):
        return None
    # a doubled price only counts once it is paid again: for a yearly contract a year later
    doubled = i == len(mags) - 2 and mags[-1] >= mags[i - 1] * CATCH_UP_RATIO
    if (today - dates[-1 if doubled else i]).days > PRICE_STEP_MAX_AGE_DAYS:
        return None
    return mags[i - 1], mags[-1], dates[i]


PENDING_MAX_AGE_DAYS = 14  # a debit pending longer was most likely dropped by the bank


def _assign_pending(parts, pending):
    """Pending debits per part of one payee (#115, QA): a debit carrying a
    contract reference goes to the part with that reference, one of a payee
    split by account to a part of its account; otherwise to the part whose
    amounts it is closest to. A tie means the debit cannot tell the
    parts apart and proves nothing."""
    out: list[list[tuple[date, float, dict[str, Any]]]] = [[] for _ in parts]
    if len(parts) == 1:
        out[0] = list(pending)
        return out
    for row in pending:
        ref = contract_reference(remittance_text(row[2]))
        pool = [i for i, p in enumerate(parts) if ref and p.ref == ref] or list(range(len(parts)))
        account = str(row[2].get("_account_key") or "")
        pool = [i for i in pool if account and parts[i].account == account] or pool
        typical = {i: statistics.median(abs(r[1]) for r in parts[i].rows) for i in pool}
        dist = {i: abs(abs(row[1]) - typical[i]) for i in pool}
        best = min(dist.values())
        winners = [i for i, d in dist.items() if d == best]
        if len(winners) == 1:
            out[winners[0]].append(row)
    return out


def _pending_alive(
    last_booked: date,
    expected: date,
    pending: Any,
    plan: float,
    nominal: int,
    amount_tol: float,
    today: date,
    date_tol: int,
) -> date | None:
    """Date of a pending debit that stands for the next payment, else None.

    It must fall on the expected next date (within a quarter period, at least
    the date tolerance), be after the last booked payment, be recent (a debit
    pending for weeks was dropped) and match the plan amount within the series
    tolerance (not a one-off purchase at the same payee).
    """
    window = max(date_tol, nominal / 4)
    hits = [
        day
        for day, amount, _txn in pending
        if day > last_booked
        and abs((day - expected).days) <= window
        and (today - day).days <= PENDING_MAX_AGE_DAYS
        and plan
        and abs(abs(amount) - plan) / plan <= amount_tol
    ]
    return max(hits) if hits else None


def add_months(day: date, months: int) -> date:
    """``day`` plus ``months`` calendar months, clamped to the month length."""
    year, month0 = divmod(day.year * 12 + (day.month - 1) + months, 12)
    month = month0 + 1
    first_next = date(year + (month == 12), month % 12 + 1, 1)
    return date(year, month, min(day.day, (first_next - timedelta(days=1)).day))


def pattern_alive(pattern: dict[str, Any], today: date) -> bool:
    """Whether a monthly pattern of :func:`detect_recurring` still runs.

    It keeps every payee that ever came monthly; one not seen for a month and
    a half has stopped. A pattern without a date counts as running.
    """
    try:
        last = date.fromisoformat(str(pattern.get("last_seen") or "")[:10])
    except ValueError:
        return True
    return (today - last).days <= PATTERN_ALIVE_DAYS


def add_period(start: date, interval: str) -> date:
    """Next occurrence after ``start`` (public, see :func:`_add_period`)."""
    return _add_period(start, interval)


def _add_period(start: date, interval: str) -> date:
    """Next occurrence: calendar months for month-based intervals, 7 days weekly."""
    months = {"monthly": 1, "quarterly": 3, "half_yearly": 6, "yearly": 12}.get(interval)
    return start + timedelta(days=7) if months is None else add_months(start, months)
