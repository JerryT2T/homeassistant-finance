"""One counting rule: home, summary, year view and review report the same totals.

Pure functions only, invented figures.
"""

from __future__ import annotations

import random
from datetime import date, datetime, timedelta

import pytest

from custom_components.finance_dashboard import review as rv
from custom_components.finance_dashboard.budget_plan import BudgetPlan
from custom_components.finance_dashboard.const import OWNER_SHARED
from custom_components.finance_dashboard.contract_filter import totals as filter_totals
from custom_components.finance_dashboard.contracts import (
    aggregate_view,
    build_contracts,
    contract_totals,
)
from custom_components.finance_dashboard.counted import counted_transactions, net_counted
from custom_components.finance_dashboard.home import build_home
from custom_components.finance_dashboard.household import model_from_plan
from custom_components.finance_dashboard.household_summary import (
    OWNER_OPEN,
    Classifier,
    build_household_summary,
    figures,
    figures_many,
)
from custom_components.finance_dashboard.pots import Pot
from custom_components.finance_dashboard.year_view import build_year, fixed_year, year_basis, year_span
from tests.test_contracts import blank_store
from tests.test_settlement import TODAY as CONTRACTS_TODAY
from tests.test_settlement import _energy

NOW = datetime(2026, 4, 20, 12, 0).astimezone()
TODAY = NOW.date()
PERSONS = [{"name": "Anna"}, {"name": "Max"}]
ACCOUNTS = [
    {"id": "a", "type": "personal", "person": "Anna"},
    {"id": "m", "type": "personal", "person": "Max"},
    {"id": "j", "type": "shared", "person": ""},
    {"id": "n", "type": "personal", "person": ""},  # newly linked, nobody's yet
]
STAMP = {
    "a": ("personal", "Anna"), "m": ("personal", "Max"), "j": ("shared", ""), "n": ("personal", ""),
}
CLF = Classifier(None, None)


def tx(acc: str, amount: float, cat: str, day: date, name: str = "Laden", **extra) -> dict:
    kind, person = STAMP[acc]
    return {
        "transactionId": f"{acc}-{day.isoformat()}-{amount}-{name}",
        "_ledger_id": f"{acc}-{day.isoformat()}-{amount}-{name}",
        "bookingDate": day.isoformat(),
        "transactionAmount": {"amount": str(amount), "currency": "EUR"},
        ("creditorName" if amount < 0 else "debtorName"): name,
        "category": cat,
        "_account_id": acc,
        "_account_key": acc,
        "_account_type": kind,
        "_account_person": person,
        "_status": "booked",
        **extra,
    }


def household(months: int = 8) -> list[dict]:
    """Anna is paid on the 28th, Max on the 25th: the cycle opens with Max's salary."""
    out: list[dict] = []
    for back in range(months):
        idx = TODAY.year * 12 + TODAY.month - 1 - back
        y, m = idx // 12, idx % 12 + 1
        prev = date(y, m, 1) - timedelta(days=1)
        out += [
            tx("a", 4000, "income", prev.replace(day=28), "Arbeitgeber A"),
            tx("m", 2000, "income", prev.replace(day=25), "Arbeitgeber M"),
            tx("j", -1200, "housing_cold", date(y, m, 3), "Vermieter"),
            tx("j", -300, "groceries", date(y, m, 10), "Markt"),
            tx("a", -90, "leisure", date(y, m, 12), "Kino"),
            tx("a", -35, "leisure", prev.replace(day=26), "Buchladen"),
            tx("m", -70, "mobility", date(y, m, 14), "Tankstelle"),
            tx("n", -40, "groceries", date(y, m, 15), "Kiosk"),
        ]
    return [t for t in out if t["bookingDate"] <= TODAY.isoformat()]


def plan() -> BudgetPlan:
    return BudgetPlan.from_dict(
        {
            "persons": ["Anna", "Max"],
            "income": [{"person": "Anna", "deposit": 4000.0}, {"person": "Max", "deposit": 2000.0}],
            "positions": [
                {"id": "r", "name": "Miete X", "owner": OWNER_SHARED, "amount": 1200.0,
                 "category": "housing_cold"},
                {"id": "g", "name": "Essen X", "owner": OWNER_SHARED, "amount": 400.0,
                 "category": "groceries"},
            ],
        }
    )


def home(txs, view="household", person=None, horizon="cycle", pots=(), bplan=None, **extra):
    return build_home(
        accounts=ACCOUNTS, transactions=txs, plan=bplan, pots=list(pots), recurring=[], banks=[],
        as_of=NOW, now=NOW, person=person, view=view, horizon=horizon, persons=PERSONS,
        include_recent=True, **extra,
    )


def summary(txs, **extra):
    return build_household_summary(
        accounts=ACCOUNTS, transactions=txs, plan=None, recurring=[], now=NOW, is_admin=True,
        persons=PERSONS, **extra,
    )


def owner_row(payload, owner):
    return next(o for o in payload["owners"] if o["owner"] == owner)


# --- one ledger pass ---------------------------------------------------------


@pytest.mark.parametrize("seed", range(6))
def test_figures_many_equals_figures_per_window(seed):
    rnd = random.Random(seed)
    start = date(2024, 1, 1)
    txs = [
        tx(rnd.choice("amjn"), rnd.choice([-12.34, -0.1, 0.2, 99.99, -500.05]),
           rnd.choice(["groceries", "income", "other", "income_refund"]),
           start + timedelta(days=rnd.randrange(700)), rnd.choice(["A", "B", "C"]))
        for _ in range(300)
    ]
    txs.append({**txs[0], "bookingDate": ""})  # undated: in no window
    windows = []
    for _ in range(15):
        a = start + timedelta(days=rnd.randrange(700))
        windows.append((a, a + timedelta(days=rnd.randrange(-3, 60))))  # overlapping, some empty
    many = figures_many(txs, [*windows, windows[0]], CLF)
    assert set(many) == set(windows)
    for window in windows:
        assert many[window] == figures(txs, window, CLF)


def test_shared_basis_changes_no_year_figure():
    txs = net_counted(counted_transactions(household(20), ACCOUNTS))
    basis = year_basis(txs, CLF, PERSONS, TODAY)
    assert basis.prior is not None  # twenty months: the year before is covered
    for view, person in (("household", None), ("person", "Anna"), ("person", "Max")):
        args = dict(txs=txs, plan=plan(), clf=CLF, persons=PERSONS, today=TODAY, view=view,
                    person=person)
        assert build_year(**args, basis=basis) == build_year(**args)


# --- every view, the same window ---------------------------------------------


def test_home_summary_year_and_report_agree_on_the_cycle():
    txs = household()
    hh, s = home(txs), summary(txs)
    assert hh["cycle"]["start"] == hh["cycle"]["household_start"] == s["cycle"]["start"]
    assert hh["cycle"]["end"] == hh["cycle"]["household_end"] == s["cycle"]["end"]
    assert hh["totals"] == {"income": s["income"], "expenses": s["expenses"]}

    current = next(c for c in home(txs, horizon="year")["year"]["cycles"] if c["current"])
    assert current["start"] == s["cycle"]["start"]
    assert (current["income"], current["spent"]) == (s["income"], s["expenses"])

    report = _report(txs)
    assert report["hh_cycle"]["expenses"] == s["expenses"]
    assert report["hh_cycle"]["shared"] == owner_row(s, OWNER_SHARED)["expenses"]
    assert report["p_cycle"]["Anna"]["expenses"] == owner_row(s, "Anna")["expenses"]


def test_year_report_and_home_agree_on_the_year():
    txs = household()
    hh = home(txs, horizon="year")["year"]
    report = _report(txs)
    assert report["hh_year"]["balance"] == hh["balance"]
    assert report["hh_year"]["split"] == hh["split"]
    for name in ("Anna", "Max"):
        year = home(txs, view="person", person=name, horizon="year")["year"]
        for key in ("income", "expenses", "saved", "savings_rate"):
            assert report["p_year"][name][key] == year["balance"][key]


def _report(txs, bplan=None, split_options=None, today=TODAY, state=None):
    booked = net_counted(counted_transactions(txs, ACCOUNTS))
    review = rv.build_review(
        raw=txs, txs=booked, accounts=ACCOUNTS, plan=bplan, clf=CLF, persons=["Anna", "Max"],
        series_list=[], state={}, today=today, persons_cfg=PERSONS,
    )
    return rv.build_report(
        txs=booked, plan=bplan, clf=CLF, persons_cfg=PERSONS, person_names=["Anna", "Max"],
        today=today, viewer_person="Anna", contracts=[], review=review, state=state or {},
        split_options=split_options,
    )


# --- shared spending follows the split model ----------------------------------


SPLITS = [
    None,
    ("pooled_equal", "none", {}),
    ("equal", "none", {}),
    ("proportional", "none", {}),
    ("custom", "none", {"Anna": 70, "Max": 30}),
    ("custom", "none", {"Anna": 70, "Max": 30}, {"groceries": {"Anna": 0.0, "Max": 1.0}}),
]


@pytest.mark.parametrize("options", SPLITS, ids=[str(i) for i in range(len(SPLITS))])
def test_year_and_report_charge_the_split_cards_share(options):
    txs, bplan = household(), plan()
    mode, remainder, ratios, *rest = options or ("pooled_equal", "none", {})
    model, planned = model_from_plan(
        bplan, TODAY.month, TODAY.year, split_mode=mode, remainder_mode=remainder,
        custom_ratios=ratios, category_overrides=rest[0] if rest else {},
    )
    card = {r.person: r.shared_costs_share / planned for r in model.calculate_split(planned)}
    if mode == "pooled_equal":
        assert card["Anna"] == 0.5  # not Anna's two thirds of the income
    report = _report(txs, bplan, options)
    for name in ("Anna", "Max"):
        year = home(txs, view="person", person=name, horizon="year", bplan=bplan,
                    year_inputs={"split_options": options})["year"]
        shared = year["split"]["shared"]
        assert shared > 0
        assert year["balance"]["shared_share"] == pytest.approx(shared * card[name], abs=0.05)
        assert report["p_year"][name]["saved"] == year["balance"]["saved"]
        cycle = report["p_cycle"][name]
        assert cycle["shared_share"] == pytest.approx(
            report["hh_cycle"]["shared"] * card[name], abs=0.05
        )


def test_shared_share_without_plan_or_planned_shared_costs():
    txs = household()
    year = home(txs, view="person", person="Anna", horizon="year")["year"]
    assert year["balance"]["shared_share"] == pytest.approx(year["split"]["shared"] / 2, abs=0.01)
    bare = plan()
    bare.positions = [p for p in bare.positions if p.owner != OWNER_SHARED]
    year = home(txs, view="person", person="Anna", horizon="year", bplan=bare,
                year_inputs={"split_options": ("custom", "none", {"Anna": 70, "Max": 30})})["year"]
    assert year["balance"]["shared_share"] == pytest.approx(year["split"]["shared"] * 0.7, abs=0.01)


# --- unassigned accounts ------------------------------------------------------


def test_home_keeps_an_unassigned_account_open():
    txs = household()
    start = date.fromisoformat(summary(txs)["cycle"]["start"])
    txs += [
        tx("n", -300, "groceries", start + timedelta(days=2), "Neuer Markt"),
        tx("n", 9000, "income", start + timedelta(days=1), "Arbeitgeber N"),  # opens no cycle
    ]
    out, s = home(txs, pots=[Pot("food", "Essen", "shared", 500.0, ["groceries"])]), summary(txs)
    open_row = owner_row(s, OWNER_OPEN)
    assert out["unassigned"] == {"income": open_row["income"], "expenses": open_row["expenses"]}
    assert out["unassigned"]["expenses"] == 340.0 and out["unassigned"]["income"] == 9000.0
    assert out["cycle"]["start"] == s["cycle"]["start"] == start.isoformat()
    assert out["pots"][0]["spent"] == 300.0  # the joint account's groceries alone
    assert all(r["owner"] == "shared" for r in out["recent"])
    assert "Neuer Markt" not in str(out["recent"]) + str(out["next_all"])
    assert out["totals"]["expenses"] == s["expenses"]  # the household total stays complete
    assert "unassigned" not in home(txs, view="person", person="Anna")


# --- refunds net over booked lines only ---------------------------------------


def test_a_pending_order_does_not_decide_where_a_booked_credit_goes():
    txs = [
        *household(),
        tx("j", 30, "income_refund", TODAY - timedelta(days=1), "Versandhaus"),
        tx("j", -50, "shopping", TODAY, "Versandhaus", _status="pending"),
    ]
    s = summary(txs)
    assert home(txs)["totals"] == {"income": s["income"], "expenses": s["expenses"]}
    current = next(c for c in home(txs, horizon="year")["year"]["cycles"] if c["current"])
    assert (current["income"], current["spent"]) == (s["income"], s["expenses"])
    assert s["income"] == 4000 + 2000 + 30


# --- the review covers the year view's cycles ---------------------------------


def _turn_of_year() -> list[dict]:
    txs = [tx("a", 4000, "income", date(y, m, 28), "Arbeitgeber A")
           for y, m in ((2025, 10), (2025, 11), (2025, 12), (2026, 1), (2026, 2))]
    txs += [
        # the household's bill, paid from Anna's account just before New Year
        tx("a", -600, "insurance", date(2025, 12, 30), "Versicherung", _owner_override="shared"),
        tx("a", -50, "leisure", date(2025, 12, 20), "Kino"),  # still December's cycle
    ]
    return txs


def test_review_counts_the_december_days_of_januarys_cycle():
    today = date(2026, 3, 10)
    txs = _turn_of_year()
    span = year_span(txs, PERSONS, today)
    assert span == (date(2025, 12, 28), today)
    assert rv.review_window(txs, PERSONS, today) == span

    before = {"owners": {}, "open_groups": 0, "open_amount": 0.0, "settle": {}}
    report = _report(txs, today=today, state={"started_snapshot": before})
    assert report["hh_year"]["split"]["shared"] == 600.0
    assert report["diff"]["owners"][OWNER_SHARED]["after"] == 600.0
    assert "Anna" not in report["diff"]["owners"]  # the 20th is not this year's cycle
    assert report["settle"]["year"]["Anna"]["household_owes"] == 600.0
    # before and after of the settlement are the same span
    assert report["diff"]["settle"]["Anna"]["after"] == report["settle"]["year"]["Anna"]["net"]

    review = rv.build_review(
        raw=txs, txs=txs, accounts=ACCOUNTS, plan=None, clf=CLF, persons=["Anna", "Max"],
        series_list=[], state={}, today=today, persons_cfg=PERSONS,
    )
    owner = next(st for st in review["steps"] if st["id"] == "owner")
    assert [g["amount"] for g in owner["groups"]] == [600.0]
    assert review["window"] == {"start": "2025-12-28", "end": today.isoformat()}


def test_year_span_ends_with_the_years_last_cycle_and_falls_back_to_january():
    txs = _turn_of_year()
    # 30 December 2025: January's cycle has begun and is not the old year's
    assert year_span(txs, PERSONS, date(2025, 12, 30))[1] == date(2025, 12, 27)
    assert year_span([], None, date(2026, 3, 10)) == (date(2026, 1, 1), date(2026, 3, 10))
    late = [tx("a", 4000, "income", date(2025, m, 15), "Arbeitgeber A") for m in (10, 11, 12)]
    assert year_span(late, PERSONS, date(2026, 1, 5)) == (date(2026, 1, 1), date(2026, 1, 5))


def test_review_leaves_out_the_cycle_the_ledger_starts_in():
    today = date(2026, 4, 10)
    txs = [tx("a", 4000, "income", date(2026, m, 28), "Arbeitgeber A") for m in (1, 2, 3)]
    txs += [
        # the bank delivers nothing before 12 January: 1-27 January is incomplete
        tx("a", -500, "insurance", date(2026, 1, 12), "Versicherung", _owner_override="shared"),
        tx("a", -100, "groceries", date(2026, 2, 10), "Markt", _owner_override="shared"),
        tx("a", -100, "groceries", date(2026, 3, 10), "Markt", _owner_override="shared"),
    ]
    before = {"owners": {}, "open_groups": 0, "open_amount": 0.0, "settle": {}}
    report = _report(txs, today=today, state={"started_snapshot": before})
    assert report["hh_year"]["split"]["shared"] == 200.0
    assert report["diff"]["owners"][OWNER_SHARED]["after"] == 200.0
    assert report["settle"]["year"]["Anna"]["household_owes"] == 200.0

    def review(ledger_earliest=None):
        out = rv.build_review(
            raw=txs, txs=txs, accounts=ACCOUNTS, plan=None, clf=CLF, persons=["Anna", "Max"],
            series_list=[], state={}, today=today, persons_cfg=PERSONS,
            ledger_earliest=ledger_earliest,
        )
        return out["window"]["start"]

    assert review() == "2026-01-28"
    # the ledger knows older bookings: January's cycle is complete and counts
    assert review({"a": "2025-11-03"}) == "2026-01-01"
    full = year_basis(txs, CLF, PERSONS, today, {"a": "2025-11-03"})
    assert full.used[0][1][0] == date(2026, 1, 1)


def test_review_still_has_a_span_while_no_cycle_counts():
    """A ledger younger than the running cycle: nothing counts, the review stays usable."""
    today = date(2026, 4, 10)
    txs = [tx("a", -80, "groceries", date(2026, 4, 5), "Markt")]
    assert year_basis(txs, CLF, PERSONS, today).used == []
    start, end = rv.review_window(txs, PERSONS, today)
    assert start <= date(2026, 4, 5) <= end == today


# --- the person's own cycle ---------------------------------------------------


def test_home_names_both_cycles_and_the_income_window():
    txs = household()
    s = summary(txs)
    anna = home(txs, view="person", person="Anna")
    # Anna's own salary opens her cycle three days after the household's
    assert anna["cycle"]["start"] == "2026-03-28"
    assert anna["cycle"]["household_start"] == s["cycle"]["start"] == "2026-03-25"
    assert anna["cycle"]["household_end"] == s["cycle"]["end"]
    assert anna["person_budget"]["income_window"] == "current"
    # Max's cycle is the household's: hero and cycle detail show the same figures
    maxv = home(txs, view="person", person="Max")
    assert maxv["cycle"]["start"] == maxv["cycle"]["household_start"]
    row = owner_row(s, "Max")
    assert (maxv["person_budget"]["budget"], maxv["person_budget"]["spent"]) == (
        row["income"], row["expenses"]
    )
    # no income in the running cycle yet: last cycle's stands in, and says so
    late = [t for t in txs if t["category"] != "income"]
    late.append(tx("a", 400, "income_refund", date(2026, 3, 20), "Finanzamt"))
    budget = home(late, view="person", person="Anna")["person_budget"]
    assert (budget["source"], budget["income_window"]) == ("history", "previous")
    assert budget["budget"] == 400.0


# --- one yearly cost per contract ---------------------------------------------


def test_a_contract_costs_the_same_in_every_view():
    (c,) = build_contracts(_energy(), blank_store(), today=CONTRACTS_TODAY)
    assert (c["annual_cost"], c["annual_total"]) == (1140.0, 1260.0)
    assert (c["monthly_equivalent"], c["monthly_total"]) == (95.0, 105.0)
    assert aggregate_view(c)["monthly_total"] == 105.0
    for totals in (contract_totals([c]), filter_totals([c])):
        assert (totals["fixed"]["yearly"], totals["fixed"]["monthly"]) == (1260.0, 105.0)

    card = fixed_year([{**c, "owner": "shared"}], "household", None)
    assert card["yearly"] == card["items"][0]["yearly"] == c["annual_total"]

    (group,) = rv.fixed_groups([c], _energy(), None, CLF, [], CONTRACTS_TODAY, {})
    assert group["amount"] == c["annual_total"]
