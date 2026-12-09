"""Household "Wusstest du schon?" hint: one evidence-based, neutral fact. Invented figures."""

from __future__ import annotations

from datetime import date, datetime

from custom_components.finance_dashboard.budget_plan import BudgetPlan, CostPosition
from custom_components.finance_dashboard.const import OWNER_SHARED
from custom_components.finance_dashboard.home import build_home, plan_gaps, top_insight

TODAY = date(2026, 6, 20)


def _contract(owner="shared", **kw) -> dict:
    c = {
        "id": "s1",
        "owner": owner,
        "interval": "monthly",
        "display_name": "Internet",
        "status": "active",
        "dates": ["2026-03-05", "2026-04-05", "2026-05-05", "2026-06-05"],
        "amounts": [-30.0, -30.0, -30.0, -35.0],
        "price_change": {"previous": -30.0, "last": -35.0, "increase": True,
                         "date": "2026-06-05"},
        "contract": {"stored": {}},
    }
    c.update(kw)
    return c


def _bench(**kw) -> dict:
    row = {
        "dimension": "food", "label": "Nahrungsmittel", "unit": "EUR/month", "band": "above",
        "better": False, "user_value": 700.0, "benchmark_value": 600.0, "statistic": "median",
        "publisher": "Statistisches Bundesamt", "reference_year": 2023, "year": 2026,
    }
    row.update(kw)
    return row


def test_open_price_increase_of_a_shared_contract_is_a_yearly_amount() -> None:
    hint = top_insight([_contract()], [], [], TODAY)
    assert hint["kind"] == "price" and hint["target"] == "contracts"
    assert hint["euro_impact"] == 60.0  # 5 EUR more, 12 times a year
    assert hint["text_key"] == "home.insight.price"
    assert hint["vars"] == {"name": "Internet"}  # no per-payment amounts


def test_price_hint_skips_personal_candidates_and_answered_ones() -> None:
    assert top_insight([_contract(owner="Anna")], [], [], TODAY) is None
    assert top_insight([_contract(candidate=True)], [], [], TODAY) is None
    answered = _contract(contract={"stored": {"price_reviewed": "2026-06-05"}})
    assert top_insight([answered], [], [], TODAY) is None
    assert top_insight([_contract()], [], [], date(2026, 9, 30)) is None  # old news


def test_benchmark_hint_carries_statistic_source_and_year() -> None:
    hint = top_insight([], [_bench()], [], TODAY)
    assert hint["kind"] == "benchmark" and hint["euro_impact"] == 1200.0
    assert hint["vars"]["statistic"] == "median"
    assert hint["vars"]["source"] == "Statistisches Bundesamt"
    assert hint["vars"]["ref_year"] == 2023
    assert top_insight([], [_bench(unit="%")], [], TODAY) is None
    assert top_insight([], [_bench(band="typical")], [], TODAY) is None
    assert top_insight([], [_bench(manual=True)], [], TODAY) is None


def test_highest_yearly_impact_wins() -> None:
    gaps = [{"id": "plan:x", "kind": "plan_unbooked", "vars": {"name": "Verein"},
             "euro_impact": 300.0, "target": "plan"}]
    assert top_insight([_contract()], [_bench()], gaps, TODAY)["kind"] == "benchmark"
    assert top_insight([_contract()], [], gaps, TODAY)["kind"] == "plan_unbooked"


def _plan() -> BudgetPlan:
    plan = BudgetPlan()
    plan.upsert_position(CostPosition(id="verein", name="Sportverein", owner=OWNER_SHARED,
                                      amount=25.0, category="leisure"))
    plan.upsert_position(CostPosition(id="handy", name="Handyvertrag", owner="Anna",
                                      amount=20.0, category="media"))
    return plan


WINDOWS = [(date(2026, 5, 1), date(2026, 5, 31)), (date(2026, 4, 1), date(2026, 4, 30))]


def _booking(day: str, name: str, amount: float = -25.0) -> dict:
    return {"bookingDate": day, "creditorName": name, "_status": "booked",
            "transactionAmount": {"amount": str(amount), "currency": "EUR"}}


def test_plan_gap_needs_two_finished_cycles_without_a_booking() -> None:
    gaps = plan_gaps(_plan(), [], WINDOWS, ["Anna"])
    assert [g["id"] for g in gaps] == ["plan:verein"]  # shared positions only
    assert gaps[0]["euro_impact"] == 300.0
    booked_once = [_booking("2026-04-03", "Sportverein Musterstadt")]
    assert plan_gaps(_plan(), booked_once, WINDOWS, ["Anna"]) == []
    assert plan_gaps(_plan(), [], [WINDOWS[0], None], ["Anna"]) == []  # unknown cycle


ACCOUNTS = [{"id": "a3", "type": "shared", "person": ""}]


def test_home_household_cycle_carries_the_hint_and_the_person_view_does_not() -> None:
    now = datetime(2026, 6, 20, 12, 0).astimezone()
    inputs = {"contracts": [_contract()], "benchmark": []}

    def home(view, person):
        return build_home(
            accounts=ACCOUNTS, transactions=[], plan=None, pots=[], recurring=[], banks=[],
            as_of=now, now=now, person=person, view=view, horizon="cycle",
            insight_inputs=inputs,
        )

    assert home("household", None)["insight"]["kind"] == "price"
    assert "insight" not in home("person", "Anna")
