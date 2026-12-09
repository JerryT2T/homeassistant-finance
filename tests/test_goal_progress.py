"""Savings-goal progress on the home cycle. Invented figures only."""

from __future__ import annotations

from datetime import date, datetime

from custom_components.finance_dashboard.budget_plan import BudgetPlan
from custom_components.finance_dashboard.const import OWNER_SHARED
from custom_components.finance_dashboard.home import build_home
from custom_components.finance_dashboard.savings_goals import goal_progress

WINDOW = (date(2026, 6, 1), date(2026, 6, 10))
TODAY = date(2026, 6, 5)  # half of the 10-day window


def _fig(**kw) -> dict:
    return {
        "income": kw.get("income", 0.0),
        "expenses": kw.get("expenses", 0.0),
        "owners": kw.get("owners", {}),
        "categories": kw.get("categories", {}),
    }


def _cap(owner="shared", cap=100.0, gid="g1") -> dict:
    return {"id": gid, "kind": "category_cap", "name": "Lebensmittel", "owner": owner,
            "category": "groceries", "cap_amount": cap}


def test_category_cap_uses_the_pro_rata_cap_and_the_ten_percent_rule() -> None:
    def status(spent: float) -> str:
        fig = _fig(categories={(OWNER_SHARED, "groceries"): spent})
        (row,) = goal_progress([_cap()], fig, WINDOW, TODAY)
        return row["status"]

    assert status(50.0) == "good"  # exactly the linear 50 of 100
    assert status(54.0) == "knapp"  # within +10 %
    assert status(60.0) == "over"
    (row,) = goal_progress([_cap()], _fig(categories={(OWNER_SHARED, "groceries"): 20.0}),
                           WINDOW, TODAY)
    assert row["spent"] == 20.0 and row["cap"] == 100.0 and row["category"] == "groceries"


def test_a_persons_cap_reads_that_persons_bucket() -> None:
    fig = _fig(categories={(OWNER_SHARED, "groceries"): 90.0, ("Anna", "groceries"): 10.0})
    (row,) = goal_progress([_cap(owner="Anna")], fig, WINDOW, TODAY, person="Anna")
    assert row["spent"] == 10.0 and row["status"] == "good"


def test_savings_rate_against_target() -> None:
    goal = {"id": "r", "kind": "savings_rate", "name": "Sparen", "owner": "shared",
            "rate_percent": 20.0}
    (row,) = goal_progress([goal], _fig(income=1000.0, expenses=750.0), WINDOW, TODAY)
    assert row["rate_percent"] == 25.0 and row["status"] == "good"
    (row,) = goal_progress([goal], _fig(income=1000.0, expenses=815.0), WINDOW, TODAY)
    assert row["status"] == "knapp"  # 18.5 % >= 18 %
    (row,) = goal_progress([goal], _fig(income=1000.0, expenses=900.0), WINDOW, TODAY)
    assert row["status"] == "over"
    (row,) = goal_progress([goal], _fig(), WINDOW, TODAY)
    assert row["rate_percent"] is None and row["status"] is None  # no income yet


def test_target_by_date_has_monthly_amount_and_months_left_only() -> None:
    goal = {"id": "t", "kind": "target_by_date", "name": "Urlaub", "owner": "shared",
            "target_amount": 1200.0, "target_date": "2026-12-31"}
    (row,) = goal_progress([goal], _fig(), WINDOW, date(2026, 6, 15))
    assert row["months_left"] == 6 and row["monthly"] == 200.0
    assert "saved" not in row and "status" not in row


def test_reserve_topup_shows_the_named_pot() -> None:
    goal = {"id": "p", "kind": "reserve_topup", "name": "Auto", "owner": "shared",
            "reserve_id": "auto-rücklage", "monthly_amount": 50.0}
    reserves = [{"id": "x1", "name": "Auto-Rücklage", "balance": 320.0}]
    (row,) = goal_progress([goal], _fig(), WINDOW, TODAY, reserves=reserves)
    assert row["monthly"] == 50.0 and row["pot_balance"] == 320.0
    (row,) = goal_progress([goal], _fig(), WINDOW, TODAY, reserves=[])
    assert row["pot_balance"] is None


def test_visibility_household_shared_only_person_own_plus_shared() -> None:
    goals = [_cap(gid="s"), _cap(owner="Anna", gid="a"), _cap(owner="Max", gid="m")]
    assert [r["id"] for r in goal_progress(goals, _fig(), WINDOW, TODAY)] == ["s"]
    rows = goal_progress(goals, _fig(), WINDOW, TODAY, person="Anna")
    assert [r["id"] for r in rows] == ["s", "a"]


ACCOUNTS = [
    {"id": "a1", "type": "personal", "person": "Anna"},
    {"id": "a3", "type": "shared", "person": ""},
]


def _tx(acc: str, amount: float, cat: str, day: int, *, month: int = 4, status="booked") -> dict:
    kind, person = {"a1": ("personal", "Anna"), "a3": ("shared", "")}[acc]
    return {
        "bookingDate": f"2026-{month:02d}-{day:02d}",
        "transactionAmount": {"amount": str(amount), "currency": "EUR"},
        "creditorName" if amount < 0 else "debtorName": "Shop" if amount < 0 else "Arbeitgeber",
        "category": cat,
        "_account_type": kind,
        "_account_person": person,
        "_status": status,
    }


def test_home_cycle_carries_goal_progress_from_the_cycle_figures() -> None:
    txs = [
        _tx("a1", 3000, "income_work", 1, month=2),
        _tx("a1", 3000, "income_work", 1, month=3),
        _tx("a1", 3000, "income_work", 1),
        _tx("a3", -80.0, "groceries", 5),
        _tx("a3", -500.0, "groceries", 14, status="pending"),  # pending stays out
        _tx("a1", -30.0, "groceries", 6),
    ]
    goals = [_cap(cap=300.0, gid="s"), _cap(owner="Anna", cap=40.0, gid="a")]
    now = datetime(2026, 4, 15, 12, 0).astimezone()

    def home(view, person, horizon="cycle"):
        return build_home(
            accounts=ACCOUNTS, transactions=txs, plan=BudgetPlan(), pots=[], recurring=[],
            banks=[], as_of=now, now=now, person=person, view=view, horizon=horizon,
            goals=goals,
        )

    household = home("household", None)
    assert [g["id"] for g in household["goals"]] == ["s"]
    assert household["goals"][0]["spent"] == 80.0
    assert household["goals"][0]["status"] == "good"

    anna = {g["id"]: g for g in home("person", "Anna")["goals"]}
    assert set(anna) == {"s", "a"}
    assert anna["a"]["spent"] == 30.0

    assert "goals" not in home("household", None, "week")
