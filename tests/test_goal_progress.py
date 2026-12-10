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


def test_target_by_date_past_its_month_is_overdue_and_asks_nothing() -> None:
    goal = {"id": "t", "kind": "target_by_date", "name": "Urlaub", "owner": "shared",
            "target_amount": 6000.0, "target_date": "2026-06-30"}
    (row,) = goal_progress([goal], _fig(), WINDOW, date(2026, 12, 9))
    assert row["overdue"] is True and row["months_left"] == 0 and row["monthly"] == 0.0
    (row,) = goal_progress([goal], _fig(), WINDOW, date(2026, 6, 9))
    assert row["overdue"] is False and row["monthly"] == 6000.0  # due this month: the rest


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


def test_person_goal_counts_the_persons_own_cycle_like_the_pot() -> None:
    """Anna (higher income) is paid on the 1st, Ben on the 15th: Ben's screen
    runs from his 15th, and his grocery cap counts that period, as his pot."""
    from custom_components.finance_dashboard.pots import Pot

    accounts = [
        {"id": "a1", "type": "personal", "person": "Anna"},
        {"id": "b1", "type": "personal", "person": "Ben"},
    ]

    def tx(person, amount, cat, month, day):
        return {
            "bookingDate": f"2026-{month:02d}-{day:02d}",
            "transactionAmount": {"amount": str(amount), "currency": "EUR"},
            "creditorName" if amount < 0 else "debtorName":
                "Markt" if amount < 0 else f"Arbeitgeber {person}",
            "category": cat,
            "_account_type": "personal",
            "_account_person": person,
            "_status": "booked",
        }

    txs = [tx("Anna", 4000, "income_work", m, 1) for m in (2, 3, 4)]
    txs += [tx("Ben", 1500, "income_work", m, 15) for m in (2, 3, 4)]
    txs += [
        tx("Ben", -50.0, "groceries", 4, 10),  # household cycle only (Apr 1..)
        tx("Ben", -30.0, "groceries", 4, 16),  # Ben's cycle (Apr 15..) too
    ]
    goals = [{"id": "b", "kind": "category_cap", "name": "Essen", "owner": "Ben",
              "category": "groceries", "cap_amount": 200.0}]
    pots = [Pot(id="p", name="Essen", owner="Ben", cycle_budget=200.0,
                category_keys=["groceries"])]
    now = datetime(2026, 4, 20, 12, 0).astimezone()
    out = build_home(
        accounts=accounts, transactions=txs, plan=BudgetPlan(), pots=pots, recurring=[],
        banks=[], as_of=now, now=now, person="Ben", view="person", horizon="cycle",
        goals=goals,
    )
    assert out["cycle"]["start"] == "2026-04-15"
    (goal,) = out["goals"]
    (pot,) = [p for p in out["pots"] if p["id"] == "p"]
    assert goal["spent"] == 30.0
    assert goal["spent"] == pot["spent"]


def test_shared_goal_reads_the_household_cycle_in_the_person_view() -> None:
    """Max (higher income) is paid on the 27th, Anna on the 1st: Anna's screen
    runs from her 1st, but a shared goal shows the household cycle (from Max's
    27th) there too, so it reads the same as on the household screen. Anna's
    own goal keeps her own cycle."""
    accounts = [
        {"id": "a1", "type": "personal", "person": "Anna"},
        {"id": "m1", "type": "personal", "person": "Max"},
        {"id": "s1", "type": "shared", "person": ""},
    ]

    def tx(person, amount, cat, month, day):
        return {
            "bookingDate": f"2026-{month:02d}-{day:02d}",
            "transactionAmount": {"amount": str(amount), "currency": "EUR"},
            "creditorName" if amount < 0 else "debtorName":
                "Markt" if amount < 0 else f"Arbeitgeber {person}",
            "category": cat,
            "_account_type": "shared" if person == "" else "personal",
            "_account_person": person,
            "_status": "booked",
        }

    txs = [tx("Max", 4000, "income_work", m, 27) for m in (9, 10, 11)]
    txs += [tx("Anna", 2000, "income_work", m, 1) for m in (10, 11, 12)]
    txs += [
        tx("", -120.0, "groceries", 11, 28),  # household cycle only (Nov 27..)
        tx("", -40.0, "groceries", 12, 3),  # both cycles
        tx("Anna", -50.0, "leisure", 11, 29),  # household cycle only
        tx("Anna", -30.0, "leisure", 12, 3),  # Anna's cycle (Dec 1..) too
    ]
    goals = [
        {"id": "cap", "kind": "category_cap", "name": "Essen", "owner": "shared",
         "category": "groceries", "cap_amount": 400.0},
        {"id": "own", "kind": "category_cap", "name": "Freizeit", "owner": "Anna",
         "category": "leisure", "cap_amount": 100.0},
        {"id": "rate", "kind": "savings_rate", "name": "Sparquote", "owner": "shared",
         "rate_percent": 20},
    ]
    now = datetime(2026, 12, 9, 12, 0).astimezone()

    def home(view, person):
        return build_home(
            accounts=accounts, transactions=txs, plan=BudgetPlan(), pots=[], recurring=[],
            banks=[], as_of=now, now=now, person=person, view=view, horizon="cycle",
            goals=goals,
        )

    household = home("household", None)
    anna = home("person", "Anna")
    assert household["cycle"]["start"] == "2026-11-27"
    assert anna["cycle"]["start"] == "2026-12-01"

    shared = [g for g in anna["goals"] if g["owner"] == "shared"]
    assert shared == household["goals"]
    assert [g["id"] for g in anna["goals"]] == ["cap", "own", "rate"]  # goal order kept
    rows = {g["id"]: g for g in anna["goals"]}
    assert rows["cap"]["spent"] == 160.0  # household cycle, not Anna's 40
    assert rows["rate"]["rate_percent"] is not None
    assert rows["own"]["spent"] == 30.0  # Anna's own cycle


def test_a_persons_savings_rate_pays_their_part_of_the_shared_costs() -> None:
    own = {"id": "r", "kind": "savings_rate", "name": "Sparen", "owner": "Anna",
           "rate_percent": 60.0}
    fig = _fig(income=3000.0, expenses=2500.0, owners={
        "Anna": {"income": 3000.0, "expenses": 500.0}, OWNER_SHARED: {"expenses": 2000.0}})
    (row,) = goal_progress([own], fig, WINDOW, TODAY, person="Anna", shared_part=1000.0)
    assert row["rate_percent"] == 50.0 and row["status"] == "over"
    # the household's rate holds the shared costs already
    shared = {**own, "owner": "shared"}
    (row,) = goal_progress([shared], fig, WINDOW, TODAY, shared_part=1000.0)
    assert row["rate_percent"] == 16.7


def test_home_savings_rate_goal_agrees_with_the_year_view() -> None:
    """One cycle, the person's window is the household's: both views name one rate."""
    from custom_components.finance_dashboard.budget_plan import CostPosition, IncomeEntry

    accounts = [*ACCOUNTS, {"id": "m1", "type": "personal", "person": "Max"}]
    txs = [
        _tx("a1", 3000, "income_work", 1),
        _tx("a1", -500.0, "leisure", 5),
        _tx("a3", -2000.0, "housing_cold", 3),
    ]
    txs = [{**t, "_account_key": t["_account_type"]} for t in txs]
    plan = BudgetPlan(persons=["Anna", "Max"])
    plan.set_income(IncomeEntry(person="Anna", deposit=3000.0))
    plan.set_income(IncomeEntry(person="Max", deposit=1000.0))
    plan.upsert_position(CostPosition(id="rent", name="Miete", owner=OWNER_SHARED, amount=2000.0,
                                      category="housing_cold"))
    goals = [
        {"id": "own", "kind": "savings_rate", "name": "Sparen", "owner": "Anna",
         "rate_percent": 60.0},
        {"id": "hh", "kind": "savings_rate", "name": "Sparen", "owner": "shared",
         "rate_percent": 60.0},
    ]
    now = datetime(2026, 4, 15, 12, 0).astimezone()
    for options, rate in ((None, 50.0), (("proportional", "none", {}, {}), 33.3)):
        def home(horizon, options=options):
            return build_home(
                accounts=accounts, transactions=txs, plan=plan, pots=[], recurring=[], banks=[],
                as_of=now, now=now, person="Anna", view="person", horizon=horizon, goals=goals,
                split_options=options,
            )

        rows = {g["id"]: g for g in home("cycle")["goals"]}
        year = home("year")["year"]["balance"]
        assert rows["own"]["rate_percent"] == rate == round(year["savings_rate"] * 100, 1)
        assert rows["own"]["status"] == "over"
        assert rows["hh"]["rate_percent"] == 16.7  # household: 3000 - 2500, as before
