"""Sheet ideas: the category average follows the one counting rule.

All figures are invented.
"""

from __future__ import annotations

from datetime import date

from custom_components.finance_dashboard.counted import net_counted
from custom_components.finance_dashboard.plan_ideas import category_monthly

TODAY = date(2026, 12, 9)


def _tx(amount: float, day: str, cat: str = "groceries", name: str = "REWE Markt") -> dict:
    return {
        "_status": "booked",
        "_account_id": "a1",
        "creditorName" if amount < 0 else "debtorName": name,
        "bookingDate": day,
        "category": cat,
        "transactionAmount": {"amount": str(amount), "currency": "EUR"},
    }


def test_average_over_finished_cycles_counts_empty_ones_and_nets_refunds() -> None:
    txs = [
        _tx(-5.0, "2026-08-20", "leisure", "Kino"),  # the history starts here
        _tx(-300.0, "2026-10-12"),  # the only groceries of Sep..Nov
        _tx(60.0, "2026-10-20", "income_refund"),  # REWE refund: nets groceries
        _tx(-400.0, "2026-12-03"),  # running cycle: out
        _tx(-600.0, "2026-08-25", "repair", "Werkstatt"),  # before the 3 cycles
    ]
    out = category_monthly(net_counted(txs), TODAY)
    # Sep, Oct, Nov are the finished cycles (no salary: calendar months)
    assert out["groceries"] == round((300.0 - 60.0) / 3, 2)
    assert "repair" not in out  # an August one-off is no monthly figure
    assert "leisure" not in out


def test_no_covered_cycle_gives_no_amounts() -> None:
    # the ledger starts inside the running month: nothing finished is covered
    assert category_monthly([_tx(-50.0, "2026-12-02")], TODAY) == {}
    # a cycle only part covered is no average either
    assert category_monthly([_tx(-50.0, "2026-11-20")], TODAY) == {}
