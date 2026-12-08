"""Year windows: one cycle per month, no day twice or lost; benchmark coverage. Invented figures."""

from __future__ import annotations

from datetime import date, timedelta
from itertools import pairwise

import pytest

from custom_components.finance_dashboard.household_summary import (
    Classifier,
    window_of_month,
    windows_of_year,
)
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
