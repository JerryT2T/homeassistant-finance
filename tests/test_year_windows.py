"""Year windows: one cycle per month, no day twice or lost; benchmark coverage. Invented figures."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from itertools import pairwise
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.finance_dashboard.budget_plan import BudgetPlan, CostPosition
from custom_components.finance_dashboard.household_summary import (
    scale_plan_to_span,
    Classifier,
    cycle_windows,
    month_of_cycle,
    window_of_month,
    windows_of_year,
)
from custom_components.finance_dashboard.manager import FinanceDashboardManager
from custom_components.finance_dashboard.year_view import (
    account_earliest,
    actual_year,
    build_year,
    month_windows,
)


def row(key, person, amount, day, name, *, cat="other"):
    side = "creditorName" if amount < 0 else "debtorName"
    return {
        "transactionId": f"{key}-{day.isoformat()}-{amount}-{name}",
        "bookingDate": day.isoformat(),
        "transactionAmount": {"amount": str(amount), "currency": "EUR"},
        side: name,
        "category": cat,
        "_account_id": key,
        "_account_key": key,
        "_account_type": "personal",
        "_account_person": person,
        "_status": "booked",
    }


def _contiguous(windows):
    ordered = sorted(w for w in windows if w is not None)
    return all(b[0] == a[1] + timedelta(days=1) for a, b in pairwise(ordered))


def test_first_salary_late_in_the_month_does_not_count_its_days_twice():
    # Bookings since January, the first salary only on 28 May: May is the
    # calendar month up to the day before it, June starts with the salary.
    salaries = [date(2026, 5, 28), date(2026, 6, 27), date(2026, 7, 28), date(2026, 8, 28),
                date(2026, 9, 28), date(2026, 10, 28), date(2026, 11, 27)]
    txs = [row("k1", "Anna", 3000, d, "ACME GmbH") for d in salaries]
    txs += [
        row("k1", "Anna", -50, date(2026, m, 5), "Markt", cat="groceries") for m in range(1, 13)
    ]
    today = date(2026, 12, 9)
    windows = windows_of_year(txs, 2026, None, today)
    assert windows[5] == (date(2026, 5, 1), date(2026, 5, 27))
    assert windows[6][0] == date(2026, 5, 28)
    assert _contiguous(windows.values())
    year = build_year(txs=txs, plan=None, clf=Classifier(None, None), persons=None, today=today,
                      view="household", person=None)
    counted_income = sum(c["income"] or 0 for c in year["cycles"])
    assert counted_income == 3000 * len(salaries)  # the May salary once, not twice


def test_payday_after_the_15th_loses_no_cycle():
    # Salary on the 15th, once on the 16th: the cycle 16 Jan - 14 Feb is
    # January's, not dropped, and January is no "future" month.
    salaries = [date(2025, 10, 15), date(2025, 11, 14), date(2025, 12, 15),
                date(2026, 1, 16), date(2026, 2, 15), date(2026, 3, 16)]
    txs = [row("k1", "Anna", 3000, d, "ACME GmbH") for d in salaries]
    txs += [row("k1", "Anna", -20, date(2026, 1, 20), "Markt", cat="groceries")]
    today = date(2026, 3, 20)
    windows = windows_of_year(txs, 2026, None, today)
    assert windows[1] == (date(2026, 1, 16), date(2026, 2, 14))
    assert windows[2] == (date(2026, 2, 15), date(2026, 3, 15))
    assert windows[3][0] == date(2026, 3, 16)
    prior = windows_of_year(txs, 2025, None, today)
    assert prior[12] == (date(2025, 12, 15), date(2026, 1, 15))
    assert _contiguous([*prior.values(), *windows.values()])  # no day lost, none twice
    year = build_year(txs=txs, plan=None, clf=Classifier(None, None), persons=None, today=today,
                      view="household", person=None)
    jan = year["cycles"][0]
    assert jan["start"] == "2026-01-16" and jan["future"] is False
    assert jan["spent"] == 20.0
    # The monthly summary's month selection names the same cycle.
    assert window_of_month(txs, 1, 2026, None, today)[0][0] == windows[1]


def _plan(amount=2000.0):
    return BudgetPlan(
        persons=["Anna"],
        positions=[CostPosition(id="m", name="Miete", owner="Anna", amount=amount)],
    )


def test_weekend_shifted_payday_leaves_no_month_empty():
    # Salary on the 15th, the next business day when it is a Sunday: in 2026
    # 15 Feb and 15 Mar are Sundays. The cycle from 16 Feb is February's, the
    # one from 16 Mar March's; none is merged, no month is left "future".
    salaries = [date(2025, 12, 15), date(2026, 1, 15), date(2026, 2, 16),
                date(2026, 3, 16), date(2026, 4, 15), date(2026, 5, 15)]
    txs = [row("k1", "Anna", 3000, d, "ACME GmbH") for d in salaries]
    txs += [row("k1", "Anna", -1900, date(2026, m, 20), "Markt", cat="groceries")
            for m in (1, 2, 3, 4)]
    today = date(2026, 5, 20)
    windows = windows_of_year(txs, 2026, None, today)
    assert windows[1] == (date(2026, 1, 15), date(2026, 2, 15))
    assert windows[2] == (date(2026, 2, 16), date(2026, 3, 15))
    assert windows[3] == (date(2026, 3, 16), date(2026, 4, 14))
    assert windows[4] == (date(2026, 4, 15), date(2026, 5, 14))
    assert windows[5][0] == date(2026, 5, 15)
    assert _contiguous(windows.values())
    year = build_year(txs=txs, plan=_plan(), clf=Classifier(None, None), persons=None,
                      today=today, view="household", person=None)
    by_month = {c["month"]: c for c in year["cycles"]}
    for month in (2, 3, 4):
        assert by_month[month]["future"] is False
        assert by_month[month]["spent"] == 1900.0
        assert by_month[month]["status"] != "over"  # one cycle against one month's plan
    assert window_of_month(txs, 3, 2026, None, today)[0][0] == windows[3]

    # Mid-March, before the April salary: the month selection names the
    # panel's current cycle, and February is still February's.
    upto = [t for t in txs if t["bookingDate"] <= "2026-03-20"]
    mid = date(2026, 3, 20)
    current = cycle_windows(upto, mid)[0][0]
    assert current[0] == date(2026, 3, 16)
    assert window_of_month(upto, 3, 2026, None, mid)[0][0] == current
    assert windows_of_year(upto, 2026, None, mid)[2] == (date(2026, 2, 16), date(2026, 3, 15))


def test_merged_span_gets_the_plan_budget_of_its_length():
    # The first salary on 10 May: the calendar stub 1-9 May and the cycle from
    # the 10th both go by May and June is taken, so they merge into one span
    # of 40 days. Its budget covers 40 days, not one month.
    salaries = [date(2026, m, 10) for m in range(5, 10)]
    txs = [row("k1", "Anna", 3000, d, "ACME GmbH") for d in salaries]
    txs += [row("k1", "Anna", -10, date(2026, 1, 5), "Markt", cat="groceries")]
    txs += [row("k1", "Anna", -2400, date(2026, 5, 20), "Markt", cat="groceries")]
    today = date(2026, 9, 20)
    windows = windows_of_year(txs, 2026, None, today)
    assert windows[5] == (date(2026, 5, 1), date(2026, 6, 9))
    year = build_year(txs=txs, plan=_plan(), clf=Classifier(None, None), persons=None,
                      today=today, view="household", person=None)
    by_month = {c["month"]: c for c in year["cycles"]}
    june = by_month[6]["budget"]
    assert june
    assert by_month[5]["budget"] == round(june * 40 / (365.25 / 12), 2)
    assert by_month[5]["spent"] == 2400.0
    assert by_month[5]["status"] != "over"


def test_month_windows_follow_windows_of_year():
    salaries = [date(2026, m, 1) for m in range(1, 7)]
    txs = [row("k1", "Anna", 3000, d, "ACME GmbH") for d in salaries]
    today = date(2026, 6, 10)
    by_month = dict(month_windows(txs, 2026, None, today))
    assert by_month[3] == (date(2026, 3, 1), date(2026, 3, 31))
    assert by_month[6][0] == date(2026, 6, 1)
    assert by_month[7] is None  # the future has no cycle yet


def _two_banks(with_k2=True):
    txs = []
    d = date(2025, 1, 1)
    while d <= date(2026, 12, 1):
        txs.append(row("k1", "Anna", 3000, d, "ACME GmbH"))
        txs.append(row("k1", "Anna", -400, d + timedelta(days=4), "Markt", cat="groceries"))
        if with_k2 and d >= date(2026, 10, 1):
            txs.append(row("k2", "Max", 2000, d, "Beta AG"))
        d = (d + timedelta(days=32)).replace(day=1)
    return txs


def test_benchmark_averages_only_cycles_every_account_covers():
    today = date(2026, 12, 8)
    clf = Classifier(None, None)
    txs = _two_banks()
    out = actual_year(txs, clf, None, today, year=2026)
    covered = [w for _m, w in month_windows(txs, 2026, None, today)
               if w is not None and w[1] < today and w[0] >= date(2026, 10, 1)]
    assert out["months_covered"] == len(covered) == 2
    assert out["income_monthly"] == 5000.0
    assert out["by_category_monthly"]["groceries"] == 400.0

    alone = _two_banks(with_k2=False)
    out = actual_year(alone, clf, None, today, year=2026)
    finished = [w for _m, w in month_windows(alone, 2026, None, today)
                if w is not None and w[1] < today]
    assert out["months_covered"] == len(finished) == 11
    assert out["income_monthly"] == 3000.0


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({"unknown": "2020-01-01"}, date(2026, 3, 1)),  # an account that does not count
        ({"k1": "2025-06-30T10:00:00"}, date(2025, 6, 30)),  # the ledger reaches further back
        ({"k1": "not a date"}, date(2026, 3, 1)),
        ({"k1": "2026-05-01"}, date(2026, 3, 1)),  # a later ledger date changes nothing
    ],
)
def test_account_earliest_merges_the_ledger(extra, expected):
    txs = [
        row("k1", "Anna", -10, date(2026, 3, 1), "Markt"),
        row("k1", "Anna", -10, date(2026, 4, 1), "Markt"),
    ]
    out = account_earliest(txs, extra)
    assert out == {"k1": expected}


# ---------------------------------------------------------------------------
# one cycle-to-month rule for summary, plan against actual and the year view
# ---------------------------------------------------------------------------

AVG_MONTH = 365.25 / 12
ACCOUNTS = [{"id": "k1", "type": "personal", "person": "Anna", "name": "Anna Muster",
             "institution": "Bank A", "iban": "DE00111"}]


def _manager(transactions, plan=None):
    mgr = FinanceDashboardManager.__new__(FinanceDashboardManager)
    hass = MagicMock()
    hass.data = {}
    hass.states.get.return_value = None
    mgr._hass = hass
    mgr._entry = SimpleNamespace(data={"persons": []}, options={})
    mgr._accounts = ACCOUNTS
    mgr._transactions = transactions
    mgr._recurring_patterns = []
    mgr._plan_store = SimpleNamespace(plan=plan or BudgetPlan())
    mgr._pot_store = SimpleNamespace(pots=[])
    mgr._demo_mode = False
    mgr._last_refresh = None
    mgr._last_refresh_stats = {}
    mgr._refresh_in_flight = False
    mgr._contract_categories = {}
    mgr._transfer_overrides = {}
    return mgr


def _freeze(monkeypatch, day):
    from homeassistant.util import dt as dt_util

    monkeypatch.setattr(dt_util, "now", lambda: datetime(day.year, day.month, day.day, 12, 0))


def _drifting_payday():
    # 15 Dec, 13 Jan, 16 Feb: the cycle from 16 Feb holds 15 March only, yet
    # it is February's (January is taken, February would stay empty).
    salaries = [date(2025, 12, 15), date(2026, 1, 13), date(2026, 2, 16)]
    txs = [row("k1", "Anna", 3000, d, "ACME GmbH") for d in salaries]
    txs += [row("k1", "Anna", -100, date(2025, 12, 20), "Markt", cat="groceries"),
            row("k1", "Anna", -100, date(2026, 2, 18), "Markt", cat="groceries")]
    return txs


def test_summary_and_plan_name_a_cycle_by_the_year_views_month(monkeypatch):
    today = date(2026, 2, 20)
    _freeze(monkeypatch, today)
    txs = _drifting_payday()
    feb = (date(2026, 2, 16), date(2026, 3, 19))
    assert windows_of_year(txs, 2026, None, today)[2] == feb
    assert month_of_cycle(txs, feb, today) == (2, 2026)

    mgr = _manager(txs, plan=_plan())
    counted = mgr._counted_view()
    window, month, year, period = mgr._period(counted)
    assert window == feb and (month, year) == (2, 2026)
    assert period["selected"] == "current"
    pva = mgr.get_plan_vs_actual()
    assert (pva["month"], pva["year"]) == (2, 2026)
    # March has no cycle of its own: the answer is February's cycle under
    # February, never the same window a second time under March.
    window3, month3, year3, _p = mgr._period(counted, 3, 2026)
    assert window3 == feb and (month3, year3) == (2, 2026)


def test_a_cycle_at_the_turn_of_the_year_goes_by_one_month_in_both_years():
    today = date(2026, 2, 20)
    txs = _drifting_payday()
    dec = (date(2025, 12, 1), date(2026, 1, 12))  # the stub and 15 Dec merged: January is taken
    assert windows_of_year(txs, 2025, None, today)[12] == dec
    assert dec not in windows_of_year(txs, 2026, None, today).values()
    assert month_of_cycle(txs, (date(2025, 12, 15), date(2026, 1, 12)), today) == (12, 2025)
    assert window_of_month(txs, 12, 2025, None, today)[0][0] == dec


def test_plan_against_actual_scales_the_plan_of_a_merged_span(monkeypatch):
    today = date(2026, 2, 20)
    _freeze(monkeypatch, today)
    mgr = _manager(_drifting_payday(), plan=_plan(2000.0))
    out = mgr.get_plan_vs_actual(12, 2025)
    assert (out["period"]["start"], out["period"]["end"]) == ("2025-12-01", "2026-01-12")
    assert (out["month"], out["year"]) == (12, 2025)
    scaled = round(2000.0 * 43 / AVG_MONTH, 2)
    assert out["plan_scaled"] is True
    assert [c["planned"] for c in out["categories"] if c["planned"]] == [scaled]
    assert out["positions"][0]["planned"] == scaled
    # One cycle of a month's length keeps the plan as it is.
    assert mgr.get_plan_vs_actual(1, 2026)["positions"][0]["planned"] == 2000.0


def test_plan_against_actual_follows_the_selected_cycle(monkeypatch):
    today = date(2026, 2, 20)
    _freeze(monkeypatch, today)
    mgr = _manager(_drifting_payday(), plan=_plan())
    pva = mgr.get_plan_vs_actual(cycle="previous")
    hh = mgr.get_household_summary(cycle="previous", is_admin=True)["cycle"]
    assert (pva["period"]["start"], pva["period"]["end"]) == (hh["start"], hh["end"])
    assert pva["period"]["start"] == "2026-01-13" and pva["period"]["selected"] == "previous"
    assert (pva["month"], pva["year"]) == (1, 2026)
    cur = mgr.get_plan_vs_actual(cycle="current")
    assert cur["period"]["start"] == mgr.get_household_summary(is_admin=True)["cycle"]["start"]


def test_previous_cycle_before_a_second_salary_answers_with_the_current(monkeypatch):
    today = date(2026, 1, 20)
    _freeze(monkeypatch, today)
    txs = [row("k1", "Anna", 3000, date(2026, 1, 15), "ACME GmbH")]
    mgr = _manager(txs, plan=_plan())
    pva = mgr.get_plan_vs_actual(cycle="previous")
    hh = mgr.get_household_summary(cycle="previous", is_admin=True)["cycle"]
    assert pva["period"]["selected"] == hh["selected"] == "current"
    assert pva["period"]["start"] == hh["start"] == "2026-01-15"


def test_past_month_without_its_own_cycle_is_merged_not_future():
    # No salary in March: the February cycle runs to 31 March, March is over
    # and its money is in February's figures, not "still to come".
    salaries = [date(2026, m, 1) for m in (1, 2, 4, 5, 6)]
    txs = [row("k1", "Anna", 3000, d, "ACME GmbH") for d in salaries]
    txs += [row("k1", "Anna", -100, date(2026, 3, 10), "Markt", cat="groceries")]
    today = date(2026, 6, 10)
    windows = windows_of_year(txs, 2026, None, today)
    assert 3 not in windows
    assert windows[2] == (date(2026, 2, 1), date(2026, 3, 31))
    year = build_year(txs=txs, plan=_plan(), clf=Classifier(None, None), persons=None,
                      today=today, view="household", person=None)
    by_month = {c["month"]: c for c in year["cycles"]}
    march = by_month[3]
    assert march["future"] is False and march["merged"] is True and march["spent"] is None
    assert by_month[2]["spent"] == 100.0  # March's booking, counted once in February
    assert by_month[6]["future"] is False and by_month[6]["merged"] is False
    assert by_month[7]["future"] is True and by_month[7]["merged"] is False


def test_overdue_salary_stretches_the_open_cycle():
    # Salaries on the 28th from May to September, none since: the cycle from
    # 28 Sep runs on to today and goes by October (its expected length).
    salaries = [date(2026, m, 28) for m in range(5, 10)]
    txs = [row("k1", "Anna", 3000, d, "ACME GmbH") for d in salaries]
    txs += [row("k1", "Anna", -100, date(2026, m, 5), "Markt", cat="groceries")
            for m in range(1, 13)]
    today = date(2026, 12, 9)
    windows = windows_of_year(txs, 2026, None, today)
    assert windows[10] == (date(2026, 9, 28), today)
    assert 11 not in windows and 12 not in windows
    assert _contiguous(windows.values())
    year = build_year(txs=txs, plan=_plan(2000.0), clf=Classifier(None, None), persons=None,
                      today=today, view="household", person=None)
    by_month = {c["month"]: c for c in year["cycles"]}
    october = by_month[10]
    assert october["current"] is True
    assert october["spent"] == 300.0  # the groceries of October, November and December
    unscaled = by_month[6]["budget"]  # 28 May - 27 Jun: one month's plan as it is
    assert unscaled
    assert october["budget"] == round(unscaled * 73 / AVG_MONTH, 2)
    # November is over and inside October's stretched cycle; December is not over.
    assert by_month[11]["merged"] is True and by_month[11]["future"] is False
    assert by_month[11]["spent"] is None
    assert by_month[12]["future"] is True and by_month[12]["spent"] is None
    # A month selection of November names October's cycle, under October.
    nov = window_of_month(txs, 11, 2026, None, today)[0][0]
    assert nov == windows[10]
    assert month_of_cycle(txs, nov, today) == (10, 2026)


def test_review_plan_scales_planned_for_an_overdue_cycle():
    from custom_components.finance_dashboard import review as rv

    window = (date(2025, 9, 28), date(2025, 11, 5))  # 39 days: salary is late
    rows = rv._plan_vs_actual(_plan(), [], window, ["Anna"], None, today=date(2025, 11, 5))  # noqa: SLF001
    assert rows[0]["planned"] == scale_plan_to_span(2000.0, window) > 2000.0
    short = rv._plan_vs_actual(_plan(), [], (date(2025, 10, 1), date(2025, 10, 31)), ["Anna"], None, today=date(2025, 11, 5))  # noqa: SLF001
    assert short[0]["planned"] == 2000.0


def _four_weekly(offsets=(0,)):
    """Salaries every 28 days from 10 Jan 2025, each moved by ``offsets`` in turn."""
    today = date(2027, 6, 1)
    days = [
        date(2025, 1, 10) + timedelta(days=28 * i + offsets[i % len(offsets)])
        for i in range(40)
    ]
    salaries = [d for d in days if d <= today]
    txs = [row("k1", "Anna", 3000, d, "ACME GmbH") for d in salaries]
    return txs, today


def _assert_every_month_once(txs, today):
    windows = windows_of_year(txs, 2026, None, today)
    assert set(windows) == set(range(1, 13))  # 13 cycles, 12 months: none empty
    both = [*windows_of_year(txs, 2025, None, today).values(), *windows.values()]
    assert _contiguous(both)  # no day twice, none lost
    for month, window in windows.items():
        assert month_of_cycle(txs, window, today) == (month, 2026)
    return windows


def test_four_weekly_salary_fills_every_month_once():
    """A 4-weekly salary makes 13 cycles a year: exactly two of them share one
    month as a merged span of two cycles, never a dropped or doubled cycle."""
    from custom_components.finance_dashboard.household_summary import SPAN_MAX_DAYS

    txs, today = _four_weekly()
    windows = _assert_every_month_once(txs, today)
    long = {m: (w[1] - w[0]).days + 1 for m, w in windows.items()
            if (w[1] - w[0]).days + 1 > SPAN_MAX_DAYS}
    assert len(long) == 1
    ((merged, span),) = long.items()
    assert span == 56  # two 28-day cycles
    assert window_of_month(txs, merged, 2026, None, today)[0][0] == windows[merged]


def test_four_weekly_salary_with_drifting_paydays_fills_every_month_once():
    # Paydays moved up to two days either way (weekends, bank holidays); two
    # paydays stay at least 26 days apart, so each is a salary of its own
    # (``cycle.SALARY_MIN_GAP_DAYS``).
    txs, today = _four_weekly(offsets=(0, 2, 1, -1, 0, -2, -1, 1))
    _assert_every_month_once(txs, today)
