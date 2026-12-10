"""Plan wizard backend: state, gate, income, pot binding, result, step migration.

All figures are invented.
"""

from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from custom_components.finance_dashboard import plan_wizard as pw
from custom_components.finance_dashboard import setup_wizard as wiz
from custom_components.finance_dashboard.budget_plan import BudgetPlan, CostPosition, IncomeEntry
from custom_components.finance_dashboard.const import OWNER_SHARED
from custom_components.finance_dashboard.pots import Pot, pot_status
from tests.test_setup_wizard import _Json, _request, _salary

TODAY = date(2026, 10, 29)


# --- setup steps / migration ---------------------------------------------------


def test_setup_steps_new_order_and_skippable() -> None:
    assert wiz.STEPS == (
        "persons", "accounts", "payday", "region", "notifications", "ai", "points", "done",
    )
    assert wiz.SKIPPABLE == {"payday", "region", "notifications", "ai", "points"}


def test_old_state_is_migrated_gracefully() -> None:
    old = {
        "steps": {"persons": "done", "accounts": "done", "pots": "skipped", "plan": "done",
                  "goals": "skipped", "payday": "skipped", "ai": "pending"},
        "completed": False,
    }
    state = wiz._merge_state(old)
    assert set(state["steps"]) == {
        "persons", "accounts", "payday", "region", "notifications", "ai", "points"}
    assert state["steps"]["payday"] == "skipped"
    assert wiz.current_step(state, {}) == "region"  # first pending, old entries ignored
    assert state["plan_wizard"]["steps"]["income"] == "pending"


def test_region_and_points_hints_resolve_steps() -> None:
    state = wiz.default_state()
    hints = wiz.data_hints([{"name": "A"}], [], region=True, points=True)
    assert wiz.effective_steps(state, hints)["region"] == "done"
    assert wiz.effective_steps(state, hints)["points"] == "done"


# --- plan wizard state -----------------------------------------------------------


def test_plan_wizard_state_flow() -> None:
    st = pw.default_state()
    assert pw.public_state(st)["current_step"] == "income"
    st = pw.apply_update(st, {"step": "income"})
    assert st["steps"]["income"] == "done" and st["current_step"] == "fixed"
    st = pw.apply_update(st, {"step": "fixed", "status": "skipped"})
    assert st["current_step"] == "pots"
    st = pw.apply_update(st, {"complete": True})
    assert pw.public_state(st)["current_step"] == "result"


@pytest.mark.parametrize(
    "body,code",
    [
        ({"step": "nope"}, "unknown_step"),
        ({"step": "income", "status": "skipped"}, "not_skippable"),
        ({"step": "fixed", "status": "maybe"}, "invalid_status"),
        ({"current_step": "x"}, "unknown_step"),
        ({"complete": "yes"}, "invalid_complete"),
    ],
)
def test_plan_wizard_rejects_bad_updates(body, code) -> None:
    with pytest.raises(pw.PlanWizardError) as err:
        pw.apply_update(pw.default_state(), body)
    assert err.value.code == code


# --- gate ----------------------------------------------------------------------------


def test_gate_without_data() -> None:
    g = pw.build_gate(None, TODAY, 1)
    assert g == {"ready": False, "cycles": 0, "required": 3, "earliest_booked": None,
                 "ready_from": None}


def test_gate_payday_cycles_counted_from_first_payday() -> None:
    # Earliest 2026-08-10, payday 27: boundaries 08-27, 09-27, 10-27 -> 2 full cycles.
    g = pw.build_gate(date(2026, 8, 10), TODAY, 27)
    assert g["cycles"] == 2 and not g["ready"]
    assert g["ready_from"] == "2026-11-27"
    assert g["earliest_booked"] == "2026-08-10"


def test_gate_ready_after_three_cycles() -> None:
    g = pw.build_gate(date(2026, 7, 1), TODAY, 27)  # 07-27, 08-27, 09-27, 10-27 -> 3
    assert g["cycles"] == 3 and g["ready"] and g["ready_from"] is None


def test_gate_boundary_day_closes_the_cycle() -> None:
    assert pw.build_gate(date(2026, 7, 27), date(2026, 10, 26), 27)["cycles"] == 2
    assert pw.build_gate(date(2026, 7, 27), date(2026, 10, 27), 27)["cycles"] == 3


def test_gate_calendar_fallback_and_short_month() -> None:
    assert pw.household_payday([{"name": "A"}]) == 1
    assert pw.build_gate(date(2026, 7, 1), date(2026, 10, 1), 1)["cycles"] == 3
    assert pw.build_gate(date(2026, 7, 1), date(2026, 9, 30), 1)["cycles"] == 2
    # payday 31 clamps to the month end
    assert pw.build_gate(date(2026, 1, 31), date(2026, 5, 1), 31)["cycles"] == 3


def test_household_payday_uses_confirmed_person_payday() -> None:
    persons = [{"name": "A"}, {"name": "B", "payday": {"day": 15, "confirmed": True}}]
    assert pw.household_payday(persons) == 15


def test_earliest_booked_across_accounts_and_meta_fallback() -> None:
    class L:
        meta = {"history": {"b": {"earliest_booked": "2026-03-04"}}}

        def account_keys(self):
            return ["a", "b", "c"]

        def first_booked_date(self, key):
            return {"a": "2026-05-02", "b": None, "c": None}[key]

    assert pw.earliest_booked_by_key(L()) == {"a": "2026-05-02", "b": "2026-03-04", "c": None}
    assert pw.earliest_booked(L()) == date(2026, 3, 4)
    assert pw.earliest_booked(None) is None


# --- income ----------------------------------------------------------------------------


def test_income_suggestion_from_recurring_salary() -> None:
    txs = [_salary(m, amount=2500.0) for m in (7, 8, 9, 10)]
    out = pw.suggest_income(txs, [{"name": "Anna"}, {"name": "Max"}])
    assert len(out) == 1
    assert out[0]["person"] == "Anna"
    assert out[0]["amount_net"] == 2500.0  # plan sign, positive
    assert out[0]["samples"] >= 3 and out[0]["source"]


def test_income_validation_builds_entries() -> None:
    out = pw.validate_income({"income": [{"person": "Anna", "amount_net": 2500}]}, {"Anna"})
    assert IncomeEntry.from_dict(out[0]).net == 2500.0
    for bad, code in [
        ({"income": []}, "invalid_body"),
        ({"income": [{"person": "X", "amount_net": 1}]}, "unknown_person"),
        ({"income": [{"person": "Anna", "amount_net": -1}]}, "invalid_amount"),
        ({"income": [{"person": "Anna", "amount_net": True}]}, "invalid_amount"),
    ]:
        with pytest.raises(pw.PlanWizardError) as err:
            pw.validate_income(bad, {"Anna"})
        assert err.value.code == code


# --- pot account binding --------------------------------------------------------------------


def _bk(day, amount, key):
    return {"date": date(2026, 4, day), "amount": amount, "category": "food",
            "pending": False, "label": "x", "account_key": key}


def test_pot_binding_filters_spending_by_account() -> None:
    cycle = (date(2026, 4, 1), date(2026, 4, 30))
    bookings = [_bk(2, 40.0, "acc1"), _bk(3, 25.0, "acc2")]
    free = Pot(id="p", name="Food", cycle_budget=300, category_keys=["food"])
    bound = Pot(id="p", name="Food", cycle_budget=300, category_keys=["food"],
                account_keys=["acc1"])
    assert pot_status(free, bookings, cycle, date(2026, 4, 10))["spent"] == 65.0
    assert pot_status(bound, bookings, cycle, date(2026, 4, 10))["spent"] == 40.0


def test_pot_account_keys_model() -> None:
    assert Pot.from_dict({"name": "x"}).account_keys is None
    assert Pot.from_dict({"name": "x", "account_keys": []}).account_keys is None
    p = Pot.from_dict({"name": "x", "account_keys": ["a", "a", " b "]})
    assert p.account_keys == ["a", "b"] and p.to_dict()["account_keys"] == ["a", "b"]
    assert Pot.from_dict(p.to_dict()).account_keys == ["a", "b"]
    assert Pot.from_dict({"name": "x"}).to_dict()["account_keys"] is None
    with pytest.raises(ValueError):
        Pot.from_dict({"name": "x", "account_keys": "a"})


def test_pot_acceptance_takes_account_keys() -> None:
    out = wiz.validate_pot_acceptance(
        {"accept": [{"category": "food", "cycle_budget": 100, "account_keys": ["k1"]}]}, {"k1"}
    )
    assert out[0]["account_keys"] == ["k1"]
    with pytest.raises(wiz.SetupError) as err:
        wiz.validate_pot_acceptance(
            {"accept": [{"category": "food", "account_keys": ["zz"]}]}, {"k1"}
        )
    assert err.value.code == "unknown_account"
    plain = wiz.validate_pot_acceptance({"accept": [{"category": "food"}]}, {"k1"})
    assert "account_keys" not in plain[0]


def test_home_pot_bookings_respect_binding() -> None:
    from custom_components.finance_dashboard.home import _pot_bookings

    pot = Pot(id="p", name="F", owner="shared", category_keys=["food"], account_keys=["k1"])
    bks = [
        {"owner": "shared", "bank_amount": -5, "category": "food", "account_key": "k1"},
        {"owner": "shared", "bank_amount": -5, "category": "food", "account_key": "k2"},
        {"owner": "shared", "upcoming": True, "bank_amount": -5, "category": "food"},
    ]
    assert len(_pot_bookings(pot, bks)) == 2  # k1 + unknown-account upcoming


# --- result -------------------------------------------------------------------------------


def _plan() -> BudgetPlan:
    plan = BudgetPlan()
    plan.set_income(IncomeEntry(person="Anna", deposit=3000))
    plan.set_income(IncomeEntry(person="Max", deposit=1000))
    plan.upsert_position(CostPosition.from_dict({"name": "Rent", "owner": OWNER_SHARED, "amount": 1200}))
    plan.upsert_position(CostPosition.from_dict({"name": "Gym", "owner": "Max", "amount": 40}))
    return plan


def test_result_math_and_sign_convention() -> None:
    pots = [Pot(id="a", name="Food", owner="shared", cycle_budget=400, category_keys=["food"]),
            Pot(id="b", name="Fun", owner="Max", cycle_budget=60)]
    goals = [{"kind": "reserve_topup", "owner": "shared", "monthly_amount": 100},
             {"kind": "savings_rate", "owner": "Anna", "rate_percent": 10},
             {"kind": "target_by_date", "owner": "Max", "target_amount": 600,
              "target_date": "2027-04-29"},
             {"kind": "category_cap", "owner": "shared", "category": "food", "cap_amount": 300}]
    hist = {"months": 0, "avg_income": None, "avg_spent": None, "avg_left_over": None}
    r = pw.build_result(_plan(), pots, goals, TODAY, hist)
    assert r["income_total"] == 4000.0
    assert r["fixed_total"] == 1240.0  # expense positive
    assert r["pots_total"] == 460.0
    # topup + 10% of Anna's own 3000 (not the household's 4000) + 600/6 months; cap adds 0
    assert r["goals_total"] == 100 + 300 + 100
    assert r["left_over"] == 4000 - 1240 - 460 - 500
    assert r["balanced"] is True
    anna, max_ = r["per_person"]
    # The default split pools the income: shared = 1200 + 400 + 100 = 1700, the rest by two.
    assert anna["share"] == 0.5 and max_["share"] == 0.5
    assert anna["pocket_money"] == 1150 - 300
    assert max_["pocket_money"] == 1150 - (40 + 60 + 100)
    _adds_up(r)

    r = pw.build_result(_plan(), pots, goals, TODAY, hist, ("proportional", "none", {}, {}))
    anna, max_ = r["per_person"]
    assert anna["share"] == 0.75 and max_["share"] == 0.25
    assert anna["pocket_money"] == round(3000 - 1700 * 0.75 - 300, 2)
    assert max_["pocket_money"] == round(1000 - 1700 * 0.25 - (40 + 60 + 100), 2)
    _adds_up(r)


def _adds_up(r: dict) -> None:
    """Every euro left over is somebody's pocket money: no shared cost goes to nobody."""
    assert sum(p["pocket_money"] for p in r["per_person"]) == pytest.approx(
        r["left_over"], abs=0.02
    )


def test_result_charges_shared_pots_and_goals_under_category_overrides() -> None:
    pots = [Pot(id="a", name="Food", owner="shared", cycle_budget=400,
                category_keys=["groceries"]),
            Pot(id="b", name="Misc", owner="shared", cycle_budget=100,
                category_keys=["leisure", "media"])]
    goals = [{"kind": "reserve_topup", "owner": "shared", "monthly_amount": 60},
             {"kind": "reserve_topup", "monthly_amount": 40}]  # no owner: shared
    options = ("equal", "none", {}, {"groceries": {"Anna": 1.0, "Max": 0.0}})
    r = pw.build_result(_plan(), pots, goals, TODAY, {}, options)
    _adds_up(r)
    anna, max_ = r["per_person"]
    # Food is Anna's alone; rent 1200, misc 100 and the goals' 100 by halves.
    assert anna["pocket_money"] == 3000 - 400 - 700
    assert max_["pocket_money"] == 1000 - 700 - 40


def test_result_without_income_still_charges_the_shared_costs() -> None:
    plan = _plan()
    plan.income.clear()
    for mode in ("pooled_equal", "equal", "proportional"):
        r = pw.build_result(plan, [], [], TODAY, {}, (mode, "none", {}, {}))
        _adds_up(r)
        assert [p["pocket_money"] for p in r["per_person"]] == [-600.0, -640.0]


def test_result_not_balanced_when_overspent() -> None:
    pots = [Pot(id="a", name="Food", cycle_budget=4000)]
    r = pw.build_result(_plan(), pots, [], TODAY, {})
    assert r["balanced"] is False and r["left_over"] < 0


def test_history_averages_average_the_cycle_figures() -> None:
    figs = [{"income": 2000.0, "expenses": 500.0}, {"income": 2200.0, "expenses": 700.0}]
    h = pw.history_averages(figs)
    assert h == {"months": 2, "avg_income": 2100.0, "avg_spent": 600.0, "avg_left_over": 1500.0}
    assert pw.history_averages([])["months"] == 0


def _booked(m, d, amount, cat, y=2026):
    t = _salary(m, day=d, amount=amount, year=y) if cat == "income" else {
        "transactionAmount": {"amount": str(amount), "currency": "EUR"},
        "bookingDate": date(y, m, d).isoformat(),
        "creditorName" if amount < 0 else "debtorName": "Shop",
        "category": cat,
        "_status": "booked",
        "_account_person": "Anna",
        "_account_type": "personal",
    }
    return {**t, "_account_key": "k1"}


def test_history_reads_the_shared_finished_cycles_and_figures() -> None:
    """Salary on the 27th: the cycles are the home's (27th..26th), not calendar
    months; the running cycle stays out, a shop credit nets its category and a
    cycle before the first booking is not covered."""
    from custom_components.finance_dashboard.api import plan_wizard as view_mod

    txs = [_booked(m, 27, 2500.0, "income") for m in (6, 7, 8, 9, 10)]
    txs += [
        _booked(7, 5, -400.0, "groceries"),   # Jun 27 - Jul 26
        _booked(8, 5, -500.0, "groceries"),   # Jul 27 - Aug 26
        _booked(9, 5, -600.0, "groceries"),   # Aug 27 - Sep 26
        _booked(9, 10, 100.0, "groceries"),   # shop credit: nets, no income
        _booked(10, 5, -300.0, "groceries"),  # Sep 27 - Oct 26
        _booked(10, 28, -999.0, "groceries"),  # running cycle: out
    ]
    mgr = SimpleNamespace(persons=[{"name": "Anna"}], budget_plan=BudgetPlan(),
                          _accounts=[], _ledger=None)
    h = view_mod.history(mgr, txs, TODAY)
    assert h == {"months": 4, "avg_income": 2500.0, "avg_spent": 425.0,
                 "avg_left_over": 2075.0}


def test_history_skips_the_calendar_stand_in_before_the_first_salary() -> None:
    """Ledger starts just after a payday (Dec 16; salary on the 15th): Jan 1-14
    is only the calendar stand-in before the first salary in the ledger. Its
    real cycle opened with the Dec 15 salary outside the ledger, so averaging
    it in would add a cycle of spending without income."""
    from custom_components.finance_dashboard.api import plan_wizard as view_mod

    first = _booked(12, 16, -100.0, "groceries")
    first["bookingDate"] = date(2025, 12, 16).isoformat()  # the history starts here
    txs = [first] + [_booked(m, 15, 3000.0, "income") for m in (1, 2, 3, 4)]
    txs += [_booked(1, 5, -200.0, "groceries")]  # Jan 1-14: stand-in, out
    txs += [_booked(m, 20, -400.0, "groceries") for m in (1, 2, 3)]
    mgr = SimpleNamespace(persons=[{"name": "Anna"}], budget_plan=BudgetPlan(),
                          _accounts=[], _ledger=None)
    h = view_mod.history(mgr, txs, date(2026, 4, 20))
    assert h == {"months": 3, "avg_income": 3000.0, "avg_spent": 400.0,
                 "avg_left_over": 2600.0}


async def test_gate_counts_the_salary_cycles_the_history_averages(monkeypatch) -> None:
    """Ledger from 1 Sep, salary on the 27th, no confirmed payday, today 9 Dec:
    calendar months would make three (Sep, Oct, Nov), but the history averages
    only the two salary cycles (27 Sep - 26 Oct, 27 Oct - 26 Nov); the stand-in
    before the first salary is no cycle. The gate must agree with it."""
    from custom_components.finance_dashboard.api import plan_wizard as view_mod

    today = date(2026, 12, 9)
    txs = [_booked(9, 1, -20.0, "groceries")]  # the ledger starts here
    txs += [_booked(m, 27, 2500.0, "income") for m in (9, 10, 11)]
    txs += [_booked(m, 5, -300.0, "groceries") for m in (10, 11)]
    ledger = SimpleNamespace(meta={}, account_keys=lambda: ["k1"],
                             first_booked_date=lambda k: "2026-09-01")
    mgr = SimpleNamespace(persons=[{"name": "Anna"}], budget_plan=BudgetPlan(), _accounts=[],
                          _transactions=txs, _ledger=ledger)
    monkeypatch.setattr(view_mod, "counted_transactions", lambda t, a: list(t))
    gate = await view_mod._gate(mgr, today)
    hist = view_mod.history(mgr, txs, today)
    assert hist["months"] == 2
    assert gate["cycles"] == 2 and gate["ready"] is False
    # The third salary cycle (from 27 Nov) closes the day after it ends.
    current = view_mod.cycle_windows(txs, today, mgr.persons)[0][0]
    assert current[0] == date(2026, 11, 27)
    assert gate["ready_from"] == (current[1] + timedelta(days=1)).isoformat()


async def test_gate_stays_open_when_a_short_history_account_is_linked(monkeypatch) -> None:
    """k1 holds salaries on the 27th since Jan 2025; a card account k2 was linked
    later and the bank gave 90 days (from 15 Sep 2026). The household ledger
    still covers years of cycles, so the gate stays ready; only the history the
    averages read is limited to the cycles both accounts cover."""
    from custom_components.finance_dashboard.api import plan_wizard as view_mod

    today = date(2026, 12, 9)
    txs = []
    for y, m in [(2025, m) for m in range(1, 13)] + [(2026, m) for m in range(1, 12)]:
        txs += [_booked(m, 27, 2500.0, "income", y=y), _booked(m, 5, -300.0, "groceries", y=y)]
    card = [_booked(m, 20, -40.0, "groceries") for m in (9, 10, 11)]
    for t in card:
        t["_account_key"] = "k2"
    card[0]["bookingDate"] = "2026-09-15"
    txs += card
    first = {"k1": "2025-01-05", "k2": "2026-09-15"}
    ledger = SimpleNamespace(meta={}, account_keys=lambda: ["k1", "k2"],
                             first_booked_date=lambda k: first[k])
    mgr = SimpleNamespace(persons=[{"name": "Anna"}], budget_plan=BudgetPlan(), _accounts=[],
                          _transactions=txs, _ledger=ledger)
    monkeypatch.setattr(view_mod, "counted_transactions", lambda t, a: list(t))
    gate = await view_mod._gate(mgr, today)
    assert gate["ready"] is True and gate["cycles"] >= pw.REQUIRED_CYCLES
    assert gate["ready_from"] is None
    # The averages stay strict: only the cycles from 27 Sep on hold k2's bookings.
    assert view_mod.history(mgr, txs, today)["months"] == 2


def test_goal_monthly_past_target_asks_nothing_and_keeps_pocket_money() -> None:
    today = date(2026, 12, 9)
    late = {"kind": "target_by_date", "owner": "Anna", "target_amount": 6000,
            "target_date": "2026-06-30"}
    assert pw.goal_monthly(late, 4000.0, today) == 0.0
    with_goal = pw.build_result(_plan(), [], [late], today, {})
    without = pw.build_result(_plan(), [], [], today, {})
    assert with_goal["per_person"] == without["per_person"]
    assert with_goal["goals_total"] == 0.0


def test_goal_monthly_due_this_month_asks_the_full_amount() -> None:
    goal = {"kind": "target_by_date", "owner": "Anna", "target_amount": 6000,
            "target_date": "2026-12-31"}
    assert pw.goal_monthly(goal, 0.0, date(2026, 12, 9)) == 6000.0


def test_shared_savings_rate_uses_household_income() -> None:
    shared = {"kind": "savings_rate", "owner": "shared", "rate_percent": 10}
    r = pw.build_result(_plan(), [], [shared], TODAY, {})
    assert r["goals_total"] == 400.0  # 10 % of 3000 + 1000
    person = {"kind": "savings_rate", "owner": "Max", "rate_percent": 10}
    assert pw.build_result(_plan(), [], [person], TODAY, {})["goals_total"] == 100.0


def test_goal_monthly_is_one_rate_from_the_start_to_the_due_month() -> None:
    goal = {"kind": "target_by_date", "owner": "Anna", "target_amount": 1200,
            "target_date": "2026-12-31", "start": "2026-01"}
    paid = [pw.goal_monthly(goal, 0.0, date(2026, m, 15)) for m in range(1, 13)]
    assert [round(p, 2) for p in paid] == [109.09] * 11 + [0.0]
    assert sum(paid) == pytest.approx(1200.0)
    assert pw.goal_monthly(goal, 0.0, date(2027, 1, 1)) == 0.0  # overdue
    # created in its due month: the full amount at once
    late = {**goal, "start": "2026-12"}
    assert pw.goal_monthly(late, 0.0, date(2026, 12, 1)) == 1200.0
    # no usable start, or one still to come: from today on
    for start in (None, "bogus", "2026-13", "2026-11"):
        assert pw.goal_monthly({**goal, "start": start}, 0.0, date(2026, 6, 1)) == 200.0


# --- endpoints ----------------------------------------------------------------------------------


@pytest.fixture
def api(monkeypatch):
    from custom_components.finance_dashboard.api import plan_wizard as view_mod

    store: dict = {}
    ledger = SimpleNamespace(
        meta={},
        account_keys=lambda: ["k1"],
        first_booked_date=lambda k: "2026-07-01",
    )
    saved = []

    async def set_income(payload):
        saved.append(payload)
        return payload

    mgr = SimpleNamespace(
        persons=[{"name": "Anna", "payday": {"day": 27, "confirmed": True}}],
        pots=[], _accounts=[], _transactions=[], _ledger=ledger, demo_mode=False,
        budget_plan=_plan(), async_set_income=set_income,
        _split_options=lambda: ("pooled_equal", "none", {}, {}),
    )
    monkeypatch.setattr(view_mod, "_get_manager", lambda hass: mgr)

    async def _load(hass):
        return wiz._merge_state(store.get("s"))

    async def _save(hass, state):
        store["s"] = state

    monkeypatch.setattr(view_mod.wiz, "async_load_state", _load)
    monkeypatch.setattr(view_mod.wiz, "async_save_state", _save)
    monkeypatch.setattr(view_mod.dt_util, "now", lambda: SimpleNamespace(date=lambda: TODAY))
    return SimpleNamespace(mod=view_mod, saved=saved, mgr=mgr)


def _view(cls):
    v = cls()
    v.json = _Json().json
    return v


async def test_endpoints_state_gate_income_result(api, monkeypatch) -> None:
    m = api.mod
    r = await _view(m.FinanceDashboardPlanWizardView).get(_request(True))
    assert r._data == {"current_step": "income", "completed": False,
                       "steps": dict.fromkeys(pw.STEPS, "pending")}
    r = await _view(m.FinanceDashboardPlanWizardView).put(
        _request(True, body={"step": "fixed", "status": "skipped"}))
    assert r._data["steps"]["fixed"] == "skipped"
    r = await _view(m.FinanceDashboardPlanWizardView).put(_request(True, body={"step": "x"}))
    assert r._status == 400

    r = await _view(m.FinanceDashboardPlanWizardGateView).get(_request(True))
    # Ledger since 2026-07-01 but no counted booking: no covered cycle to average.
    # The household has a plan already, so the wizard stays open to edit it.
    assert r._data["cycles"] == 0 and r._data["ready"] is True
    assert r._data["ready_from"] is None
    api.mgr.budget_plan = BudgetPlan()
    pw_gate = (await _view(m.FinanceDashboardPlanWizardGateView).get(_request(True)))._data
    assert pw_gate["cycles"] == 0 and pw_gate["ready"] is False  # no plan: gated
    assert pw_gate["ready_from"] > TODAY.isoformat()
    api.mgr.budget_plan = _plan()

    r = await _view(m.FinanceDashboardPlanWizardIncomeView).put(
        _request(True, body={"income": [{"person": "Anna", "amount_net": 2400}]}))
    assert r._status == 200 and api.saved[0]["deposit"] == 2400.0
    r = await _view(m.FinanceDashboardPlanWizardIncomeView).put(
        _request(True, body={"income": [{"person": "Zed", "amount_net": 1}]}))
    assert r._status == 400 and r._data["error"] == "unknown_person"

    async def goals(hass):
        return []

    monkeypatch.setattr(m.goals_mod, "async_get_goals", goals)
    monkeypatch.setattr(m, "counted_transactions", lambda t, a: [])
    r = await _view(m.FinanceDashboardPlanWizardResultView).get(_request(True))
    assert r._data["income_total"] == 4000.0
    assert r._data["history"]["months"] == 0  # no bookings: no covered cycle to average

    for cls in (m.FinanceDashboardPlanWizardGateView, m.FinanceDashboardPlanWizardResultView,
                m.FinanceDashboardPlanWizardView):
        assert (await _view(cls).get(_request(False)))._status == 403


async def test_assignments_payload_gets_earliest_and_type() -> None:
    from custom_components.finance_dashboard.account_identity import account_key
    from custom_components.finance_dashboard.api.assignments import (
        FinanceDashboardAssignmentsView,
    )

    acc = {"id": "uid1", "iban": "DE00 1234", "institution": "Bank", "account_type": "SVGS"}
    key = account_key(acc)
    ledger = SimpleNamespace(meta={}, account_keys=lambda: [key],
                             first_booked_date=lambda k: "2026-02-03")
    mgr = SimpleNamespace(_accounts=[acc], _ledger=ledger)
    payload = {"accounts": [{"key": key}, {"key": "other"}]}
    out = FinanceDashboardAssignmentsView._with_account_info(mgr, payload)
    assert out["accounts"][0]["earliest_booked"] == "2026-02-03"
    assert out["accounts"][0]["account_type"] == "SVGS"
    assert out["accounts"][1] == {"key": "other", "earliest_booked": None, "account_type": None}


async def test_ai_opt_in_routes_through_ai_consent(monkeypatch) -> None:
    import sys
    import types

    from custom_components.finance_dashboard.api import setup

    calls = []
    fake = types.ModuleType("custom_components.finance_dashboard.ai_consent")

    async def granted(hass, purpose):
        return purpose == "categorize"

    async def set_(hass, purpose, value):
        calls.append((purpose, value))
        return {}

    fake.async_granted, fake.async_set = granted, set_
    monkeypatch.setitem(sys.modules, "custom_components.finance_dashboard.ai_consent", fake)
    monkeypatch.setattr("custom_components.finance_dashboard.ai_consent", fake, raising=False)
    assert await setup._ai_opt_in(None, {"ai_opt_in": False}) is True
    await setup._set_ai_opt_in(None, {}, False)
    assert calls == [("categorize", False)]


# --- rebuild + remainder pots ---------------------------------------------------------------------


def _pot_mgr(api):
    """Give the fake manager a plan store and a pot list backed by the real Pot class."""
    mgr = api.mgr
    mgr.pots = []

    async def load():
        return mgr.budget_plan

    async def save(plan):
        mgr.budget_plan = plan

    mgr._plan_store = SimpleNamespace(async_load=load, async_save=save)

    async def save_pot(data, *, replace):
        pot = Pot.from_dict({**data, "id": data.get("id") if replace else ""})
        if replace:
            mgr.pots[[p.id for p in mgr.pots].index(pot.id)] = pot
        else:
            base, n = pot.id, 2
            while any(p.id == pot.id for p in mgr.pots):
                pot.id = f"{base}_{n}"
                n += 1
            mgr.pots.append(pot)
        return pot.to_dict()

    mgr.async_save_pot = save_pot
    return mgr


def _goals_none(api, monkeypatch):
    async def goals(hass):
        return []

    monkeypatch.setattr(api.mod.goals_mod, "async_get_goals", goals)
    monkeypatch.setattr(api.mod, "counted_transactions", lambda t, a: [])


async def test_restart_rebuilds_plan_and_keeps_pots(api, monkeypatch) -> None:
    mgr = _pot_mgr(api)
    _goals_none(api, monkeypatch)
    mgr.pots.append(Pot(id="keep", name="Food", owner="shared", cycle_budget=100))
    view = api.mod.FinanceDashboardPlanWizardView
    await _view(view).put(_request(True, body={"step": "income"}))

    r = await _view(view).put(_request(True, body={"restart": True}))
    assert r._status == 200
    assert r._data == {"current_step": "income", "completed": False,
                       "steps": dict.fromkeys(pw.STEPS, "pending")}
    assert mgr.budget_plan.positions == [] and mgr.budget_plan.income == {}
    assert [p.id for p in mgr.pots] == ["keep"]

    assert (await _view(view).put(_request(False, body={"restart": True})))._status == 403
    mgr.demo_mode = True
    r = await _view(view).put(_request(True, body={"restart": True}))
    assert r._status == 400 and r._data["error"] == "demo_mode"


async def test_complete_upserts_remainder_pots(api, monkeypatch) -> None:
    mgr = _pot_mgr(api)
    _goals_none(api, monkeypatch)
    manual = Pot(id="manual", name="Taschengeld", owner="Anna", cycle_budget=5)
    mgr.pots.append(manual)
    options = ("proportional", "none", {}, {})  # the configured model, not the default
    mgr._split_options = lambda: options
    view = api.mod.FinanceDashboardPlanWizardView

    planned = pw.build_result(_plan(), [manual], [], TODAY, {}, options)
    expected = {r["person"]: r["pocket_money"] for r in planned["per_person"]}
    assert expected["Anna"] > 0

    r = await _view(view).put(_request(True, body={"complete": True}))
    assert r._status == 200 and r._data["completed"] is True
    rp = {x["person"]: x for x in r._data["remainder_pots"]}
    assert rp["Anna"]["cycle_budget"] == max(0, expected["Anna"])
    assert rp["Anna"]["pot_id"] != "manual"
    assert manual.cycle_budget == 5  # manual pot untouched
    assert sorted(p.owner for p in mgr.pots if p.auto == "remainder") == ["Anna", "Max"]

    # Second completion updates, never duplicates; a negative remainder floors at 0.
    mgr.budget_plan.income["Max"] = IncomeEntry.from_dict({"person": "Max", "deposit": 0})
    await _view(view).put(_request(True, body={"complete": True}))
    assert len(mgr.pots) == 3
    assert all(p.cycle_budget >= 0 for p in mgr.pots)
    assert next(p for p in mgr.pots if p.auto and p.owner == "Max").cycle_budget == 0

    # The result excludes auto pots and exposes the remainder (negative allowed).
    r = await _view(api.mod.FinanceDashboardPlanWizardResultView).get(_request(True))
    rem = r._data["remainder"]
    assert rem["total"] == r._data["left_over"]
    assert {x["person"]: x["amount"] for x in rem["per_person"]} == {
        x["person"]: x["pocket_money"] for x in r._data["per_person"]}
    assert min(x["amount"] for x in rem["per_person"]) < 0


def test_pot_auto_field_roundtrip() -> None:
    p = Pot.from_dict({"name": "Taschengeld", "owner": "Anna", "auto": "remainder"})
    assert Pot.from_dict(p.to_dict()).auto == "remainder"
    assert Pot.from_dict({"name": "x"}).auto is None
    with pytest.raises(ValueError):
        Pot.from_dict({"name": "x", "auto": "bogus"})
