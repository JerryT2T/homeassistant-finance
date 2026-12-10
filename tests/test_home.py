"""Home payload: ownership, privacy, contract shape, HTTP gating. Invented figures only."""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.finance_dashboard.budget_plan import BudgetPlan
from custom_components.finance_dashboard.home import build_home, resolve_person
from custom_components.finance_dashboard.pots import Pot

NOW = datetime(2026, 4, 15, 12, 0).astimezone()

ACCOUNTS = [
    {"id": "a1", "type": "personal", "person": "Anna", "ha_users": [{"id": "u-anna", "name": "anna"}]},
    {"id": "a2", "type": "personal", "person": "Max", "ha_users": [{"id": "u-max"}]},
    {"id": "a3", "type": "shared", "person": "", "ha_users": []},
]


def _tx(acc: str, amount: float, cat: str, day: int, name: str = "Shop", month: int = 4,
        status: str = "booked") -> dict:
    owner = {"a1": ("personal", "Anna"), "a2": ("personal", "Max"), "a3": ("shared", "")}[acc]
    return {
        "bookingDate": f"2026-{month:02d}-{day:02d}",
        "transactionAmount": {"amount": str(amount), "currency": "EUR"},
        "creditorName": name,
        "category": cat,
        "_account_type": owner[0],
        "_account_person": owner[1],
        "_status": status,
    }


TXS = [
    _tx("a1", 3100, "income", 1),
    _tx("a1", 3100, "income", 1, month=3),
    _tx("a2", 2400, "income", 1, month=3),
    _tx("a2", 2400, "income", 1),
    _tx("a3", -80.0, "food", 5, "Shared Market"),
    _tx("a1", -60.0, "leisure", 6, "Secret Hobby Shop"),
    _tx("a2", -45.0, "transport", 7, "Max Garage"),
    _tx("a3", -12.0, "food", 15, "Pending Market", status="pending"),
]

POTS = [
    Pot("food", "Food", "shared", 300.0, ["food"]),
    Pot("fun", "Anna Fun", "Anna", 150.0, ["leisure"]),
    Pot("car", "Max Car", "Max", 150.0, ["transport"]),
]


def _home(view: str, person: str | None, horizon: str = "cycle", pots=POTS) -> dict:
    return build_home(
        accounts=ACCOUNTS, transactions=TXS, plan=BudgetPlan(), pots=pots,
        recurring=[], banks=[], as_of=NOW, now=NOW, person=person, view=view, horizon=horizon,
    )


def test_person_view_contains_only_own_data() -> None:
    out = _home("person", "Anna")
    assert out["view"] == "person" and out["person"]["id"] == "Anna"
    assert [p["id"] for p in out["pots"]] == ["fun"]
    blob = str(out)
    assert "Max Car" not in blob and "Max Garage" not in blob and "Shared Market" not in blob


def test_household_view_shows_persons_only_as_totals() -> None:
    out = _home("household", None)
    assert [p["id"] for p in out["pots"]] == ["food"]  # shared pots only
    names = {p["name"] for p in out["persons"]}
    assert names == {"Anna", "Max"}
    for entry in out["persons"]:
        assert set(entry) == {"id", "name", "budget", "spent", "balance", "status"}
    blob = str(out)
    assert "Anna Fun" not in blob and "Secret Hobby Shop" not in blob and "Max Garage" not in blob


def test_household_cycle_uses_seven_day_rule_anchor() -> None:
    out = _home("household", None)
    assert out["cycle"]["start"] == "2026-04-01"
    assert out["cycle"]["anchor"] == "Anna"
    assert out["cycle"]["rule"] == "household_7_day"


def test_personal_pot_is_fed_only_from_personal_accounts() -> None:
    # A shared-account leisure booking must not feed Anna's personal pot.
    txs = [*TXS, _tx("a3", -500.0, "leisure", 8, "Joint Leisure")]
    out = build_home(accounts=ACCOUNTS, transactions=txs, plan=None, pots=POTS, recurring=[],
                     banks=[], as_of=NOW, now=NOW, person="Anna", view="person", horizon="cycle")
    assert out["pots"][0]["spent"] == 60.0


def _question_merchants(creditor: str, holder: str) -> list[str]:
    accounts = [{**ACCOUNTS[2], "name": holder}]
    txs = [_tx("a3", -250.0, "other", 10, creditor)]
    out = build_home(accounts=accounts, transactions=txs, plan=None, pots=[], recurring=[],
                     banks=[], as_of=NOW, now=NOW, person=None, view="household",
                     horizon="cycle", include_questions=True)
    return [q["merchant"] for q in out["questions"]]


def test_payment_to_own_name_is_never_a_question() -> None:
    # Middle name tolerated, same rule as contracts since 0.20.2.
    assert _question_merchants("Jeremy Tim Treder", "Jeremy Treder") == []
    assert _question_merchants("Treder, Jeremy", "Jeremy Treder und Anna Muster") == []


def test_look_alike_business_name_stays_a_question() -> None:
    assert _question_merchants("Treder Gartenbau GmbH", "Jeremy Treder") != []
    assert _question_merchants("Jeremy Handels GmbH", "Jeremy Treder") != []


def test_person_without_mapping_degrades_to_household() -> None:
    out = _home("person", None)
    assert out["view"] == "household" and out["person"] is None


def test_pending_booking_listed_in_next_with_label_flag() -> None:
    out = _recent("household", None, include_recent=True)  # an admin's request
    assert out["next"][0]["pending"] is True
    assert out["next"][0]["label"] == "Pending Market"


def test_contract_fields_per_horizon() -> None:
    cyc = _home("person", "Anna", "cycle")
    for key in ("freshness", "alerts", "questions_open", "cycle", "status", "remaining", "pots",
                "next", "did_you_know", "reserves", "fixed_costs_covered"):
        assert key in cyc
    assert cyc["freshness"]["status"] == "fresh"
    assert {"id", "name", "owner", "balance", "per_day", "status", "kind"} <= set(cyc["pots"][0])
    assert "days" in _home("person", "Anna", "week")["week"]
    assert "cycles" in _home("person", "Anna", "year")["year"]
    assert "can_spend" in _home("person", "Anna", "today")["today"]


def test_resolve_person_maps_ha_user() -> None:
    assert resolve_person(SimpleNamespace(id="u-anna", name="x"), ACCOUNTS) == "Anna"
    assert resolve_person(SimpleNamespace(id="zzz", name="MAX"), ACCOUNTS) is None
    assert resolve_person(SimpleNamespace(id="u-max", name="x"), ACCOUNTS) == "Max"


def test_resolve_person_never_maps_a_user_by_a_shared_display_name() -> None:
    """A display name is no identity: another HA user named "Anna" is not Anna."""
    other = SimpleNamespace(id="u-other", name="Anna")
    assert resolve_person(other, ACCOUNTS) is None
    assert resolve_person(SimpleNamespace(id="u-anna", name="x"), ACCOUNTS) == "Anna"
    # a plain id entry never matches a display name either
    plain = [{"type": "personal", "person": "Max", "ha_users": ["u-max"]}]
    assert resolve_person(SimpleNamespace(id="u-x", name="u-max"), plain) is None


def test_resolve_person_keeps_legacy_name_only_entries() -> None:
    legacy = [{"type": "personal", "person": "Anna", "ha_users": [{"name": "anna"}]}]
    assert resolve_person(SimpleNamespace(id="u-1", name="Anna"), legacy) == "Anna"
    assert resolve_person(SimpleNamespace(id="u-1", name="Ann"), legacy) is None


def test_demo_home_serves_same_contract() -> None:
    from custom_components.finance_dashboard.demo import generate_demo_home

    for horizon in ("today", "week", "cycle", "year"):
        for view, person in (("person", "Anna"), ("household", None)):
            out = generate_demo_home(person=person, view=view, horizon=horizon, now=NOW)
            assert out["view"] == view and out["horizon"] == horizon
            assert out["cycle"]["start"] and out["pots"]
    household = generate_demo_home(person=None, view="household", horizon="cycle", now=NOW)
    assert household["cycle"]["anchor"] in {"Anna", "Max"}


# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------


class _Json:
    def json(self, data, status_code=200):
        r = MagicMock()
        r._data, r._status = data, status_code
        return r


def _request(user, query=None, body=None):
    req = MagicMock()
    req.get.side_effect = lambda k, d=None: user if k == "hass_user" else d
    req.query = query or {}
    req.app = {"hass": MagicMock()}
    req.json = AsyncMock(return_value=body or {})
    return req


def _manager():
    from custom_components.finance_dashboard.manager import FinanceDashboardManager

    pots = [Pot("fun", "Anna Fun", "Anna", 150.0, ["leisure"]),
            Pot("food", "Food", "shared", 300.0, ["food"])]
    mgr = SimpleNamespace(
        _demo_mode=False, _accounts=ACCOUNTS, persons=[], _transactions=TXS, budget_plan=BudgetPlan(),
        pots=pots, _recurring_patterns=[], _last_refresh=NOW,
        get_bank_status=lambda: [], _banking_client=MagicMock(), _refresh_lock=MagicMock(),
        _split_options=lambda: ("pooled_equal", "none", {}, {}),
    )
    mgr.resolve_person = lambda user: FinanceDashboardManager.resolve_person(mgr, user)
    mgr.get_home = lambda **kw: FinanceDashboardManager.get_home(mgr, **kw)
    mgr.async_save_pot = AsyncMock(side_effect=lambda data, replace: dict(data))
    mgr.async_delete_pot = AsyncMock(return_value=True)
    return mgr


@pytest.mark.asyncio
async def test_home_view_reads_cache_and_never_touches_the_bank() -> None:
    from custom_components.finance_dashboard.api import FinanceDashboardHomeView

    mgr = _manager()
    view = FinanceDashboardHomeView()
    view.json = _Json().json
    user = SimpleNamespace(id="u-anna", name="a", is_admin=False)
    with patch("custom_components.finance_dashboard.api.home._get_manager", return_value=mgr):
        resp = await view.get(_request(user, {"horizon": "week", "view": "person"}))
    assert resp._status == 200 and resp._data["person"]["id"] == "Anna"
    assert mgr._banking_client.mock_calls == []
    assert mgr._refresh_lock.mock_calls == []


@pytest.mark.asyncio
async def test_home_view_rejects_bad_params_and_requires_auth_flag() -> None:
    from custom_components.finance_dashboard.api import FinanceDashboardHomeView

    assert FinanceDashboardHomeView.requires_auth is True
    view = FinanceDashboardHomeView()
    view.json = _Json().json
    resp = await view.get(_request(None, {"horizon": "decade"}))
    assert resp._status == 400


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_admin", "uid", "owner", "expected"),
    [
        (False, "u-anna", "Anna", 201),   # own personal pot
        (False, "u-anna", "Max", 403),    # someone else's pot
        (False, "u-anna", "shared", 403),  # shared needs admin
        (True, "admin", "Max", 201),
    ],
)
async def test_pot_create_gating(is_admin, uid, owner, expected) -> None:
    from custom_components.finance_dashboard.api import FinanceDashboardPotsView

    view = FinanceDashboardPotsView()
    view.json = _Json().json
    user = SimpleNamespace(id=uid, name="n", is_admin=is_admin)
    with patch("custom_components.finance_dashboard.api.home._get_manager",
               return_value=_manager()):
        resp = await view.post(_request(user, body={"name": "New", "owner": owner}))
    assert resp._status == expected


@pytest.mark.asyncio
async def test_pot_update_and_delete_check_existing_owner() -> None:
    from custom_components.finance_dashboard.api import FinanceDashboardPotsView

    view = FinanceDashboardPotsView()
    view.json = _Json().json
    anna = SimpleNamespace(id="u-anna", name="n", is_admin=False)
    max_ = SimpleNamespace(id="u-max", name="n", is_admin=False)
    mgr = _manager()
    with patch("custom_components.finance_dashboard.api.home._get_manager", return_value=mgr):
        # Max may not hijack Anna's pot by claiming it as his own on update.
        resp = await view.put(_request(max_, body={"id": "fun", "name": "X", "owner": "Max"}))
        assert resp._status == 403
        resp = await view.delete(_request(max_, {"id": "fun"}))
        assert resp._status == 403
        resp = await view.delete(_request(anna, {"id": "fun"}))
        assert resp._status == 200
        resp = await view.delete(_request(anna, {"id": "nope"}))
        assert resp._status == 404
        resp = await view.delete(_request(anna, {"id": "food"}))  # shared pot
        assert resp._status == 403


def _pots_view():
    from custom_components.finance_dashboard.api import FinanceDashboardPotsView

    view = FinanceDashboardPotsView()
    view.json = _Json().json
    return view


ANNA = SimpleNamespace(id="u-anna", name="n", is_admin=False)
ADMIN = SimpleNamespace(id="admin", name="n", is_admin=True)


@pytest.mark.asyncio
async def test_member_pot_edit_cannot_set_carry_decisions() -> None:
    """Carry decisions are admin-only (POST /pots/carry); a member PUT drops them."""
    mgr = _manager()
    body = {"id": "fun", "name": "Anna Fun", "owner": "Anna",
            "carry_decisions": {"2026-04-13": "drop"}}
    with patch("custom_components.finance_dashboard.api.home._get_manager", return_value=mgr):
        resp = await _pots_view().put(_request(ANNA, body=dict(body)))
        assert resp._status == 200
        sent = mgr.async_save_pot.await_args.args[0]
        assert "carry_decisions" not in sent
        resp = await _pots_view().put(_request(ADMIN, body=dict(body)))
        assert resp._status == 200
        assert mgr.async_save_pot.await_args.args[0]["carry_decisions"] == {"2026-04-13": "drop"}


@pytest.mark.asyncio
async def test_member_pot_may_bind_only_own_or_shared_accounts() -> None:
    from custom_components.finance_dashboard.account_identity import account_key

    own, partner, shared = (account_key(a) for a in ACCOUNTS)
    mgr = _manager()
    with patch("custom_components.finance_dashboard.api.home._get_manager", return_value=mgr):
        view = _pots_view()
        for body in (
            {"name": "R", "owner": "Anna", "kind": "reserve", "account_key": partner},
            {"name": "S", "owner": "Anna", "account_keys": [own, partner]},
        ):
            assert (await view.post(_request(ANNA, body=body)))._status == 403
        ok = {"name": "S", "owner": "Anna", "account_keys": [own, shared], "account_key": own}
        assert (await view.post(_request(ANNA, body=ok)))._status == 201
        admin = {"name": "R", "owner": "Anna", "kind": "reserve", "account_key": partner}
        assert (await view.post(_request(ADMIN, body=admin)))._status == 201


@pytest.mark.asyncio
async def test_member_pot_count_is_capped_but_not_for_an_admin() -> None:
    from custom_components.finance_dashboard.pots import MAX_PERSONAL_POTS

    mgr = _manager()
    mgr.pots = [Pot(f"p{i}", f"P{i}", "Anna", 1.0, []) for i in range(MAX_PERSONAL_POTS)]
    with patch("custom_components.finance_dashboard.api.home._get_manager", return_value=mgr):
        view = _pots_view()
        body = {"name": "One more", "owner": "Anna"}
        assert (await view.post(_request(ANNA, body=dict(body))))._status == 400
        assert (await view.post(_request(ADMIN, body=dict(body))))._status == 201
        edit = {"id": "p0", "name": "P0", "owner": "Anna"}
        assert (await view.put(_request(ANNA, body=edit)))._status == 200


def _plan() -> BudgetPlan:
    from custom_components.finance_dashboard.budget_plan import CostPosition, IncomeEntry

    plan = BudgetPlan(persons=["Anna", "Max"])
    plan.set_income(IncomeEntry(person="Anna", deposit=3000.0))
    plan.upsert_position(
        CostPosition(id="rent", name="Rent", owner="Anna", amount=1000.0, category="housing")
    )
    plan.upsert_position(
        CostPosition(id="maxcar", name="Max Car", owner="Max", amount=400.0, category="transport")
    )
    return plan


def test_person_display_name_falls_back_to_name() -> None:
    out = build_home(
        accounts=ACCOUNTS, transactions=TXS, plan=BudgetPlan(), pots=POTS, recurring=[],
        banks=[], as_of=NOW, now=NOW, person="Anna", view="person", horizon="cycle",
        persons=[{"name": "Anna", "display_name": "Annie"}, {"name": "Max"}],
    )
    assert out["person"] == {"id": "Anna", "name": "Anna", "display_name": "Annie"}
    assert _home("person", "Anna")["person"]["display_name"] == "Anna"


def test_person_budget_from_history() -> None:
    pb = _home("person", "Anna")["person_budget"]
    assert pb == {"budget": 3100.0, "spent": 60.0, "remaining": 3040.0, "source": "history",
                  "income_window": "current"}


def test_person_budget_from_plan_uses_own_items_only() -> None:
    out = build_home(
        accounts=ACCOUNTS, transactions=TXS, plan=_plan(), pots=POTS, recurring=[],
        banks=[], as_of=NOW, now=NOW, person="Anna", view="person", horizon="cycle",
    )
    pb = out["person_budget"]
    assert pb["source"] == "plan"
    assert pb["budget"] == 500.0  # half of the pooled 3000 - 1000 own fixed (Max's 400 ignored)
    assert pb["spent"] == 60.0 and pb["remaining"] == 440.0
    assert "Max" not in str(pb)


def _budget_of(plan: BudgetPlan, person: str = "Anna", split_options=None) -> dict:
    return build_home(
        accounts=ACCOUNTS, transactions=TXS, plan=plan, pots=[], recurring=[], banks=[],
        as_of=NOW, now=NOW, person=person, view="person", horizon="cycle",
        split_options=split_options,
    )["person_budget"]


def _split_plan(shared: float, *own, incomes=(3000.0, 3000.0)) -> BudgetPlan:
    """Anna and Max with a shared rent and ``own`` positions of Anna's."""
    from custom_components.finance_dashboard.budget_plan import CostPosition, IncomeEntry
    from custom_components.finance_dashboard.const import OWNER_SHARED

    plan = BudgetPlan(persons=["Anna", "Max"])
    for person, deposit in zip(plan.persons, incomes, strict=True):
        plan.set_income(IncomeEntry(person=person, deposit=deposit))
    plan.upsert_position(CostPosition(id="rent", name="Rent", owner=OWNER_SHARED, amount=shared,
                                      category="housing"))
    for position in own:
        plan.upsert_position(position)
    return plan


def test_person_budget_pays_the_persons_part_of_the_shared_costs() -> None:
    from custom_components.finance_dashboard.budget_plan import CostPosition

    fixed = CostPosition(id="phone", name="Mobilfunk", owner="Anna", amount=300.0,
                         category="communication")
    pb = _budget_of(_split_plan(2000.0, fixed))
    assert (pb["source"], pb["budget"], pb["spent"]) == ("plan", 1700.0, 60.0)
    # Max's budget carries no cost of Anna's.
    assert _budget_of(_split_plan(2000.0, fixed), "Max")["budget"] == 2000.0

    # An own buffer is the person's to spend: its bookings count in ``spent``.
    buffer = CostPosition(id="food", name="Essen", owner="Anna", kind="buffer",
                          category="groceries", buffer_units=4, buffer_unit_price=50.0)
    assert _budget_of(_split_plan(2000.0, fixed, buffer))["budget"] == 1700.0


def test_person_budget_follows_the_configured_split_model() -> None:
    plan = _split_plan(2000.0, incomes=(4000.0, 1000.0))
    assert _budget_of(plan)["budget"] == 1500.0  # pooled: (5000 - 2000) / 2
    proportional = ("proportional", "none", {}, {})
    assert _budget_of(plan, split_options=proportional)["budget"] == 2400.0  # 4000 - 80 %


def test_person_budget_is_never_below_zero_and_needs_planned_income() -> None:
    pb = _budget_of(_split_plan(9000.0))
    assert (pb["source"], pb["budget"], pb["remaining"]) == ("plan", 0.0, -60.0)
    # a plan without income says nothing about the free money
    assert _budget_of(_split_plan(2000.0, incomes=(0.0, 0.0)))["source"] == "history"


def _income_only(contracts, view="person", transactions=None) -> dict:
    """A plan with two incomes and no costs at all."""
    plan = _split_plan(0.0)
    return build_home(
        accounts=ACCOUNTS, transactions=TXS if transactions is None else transactions, plan=plan,
        pots=[], recurring=[], banks=[], as_of=NOW, now=NOW, person="Anna", view=view,
        horizon="cycle", contracts=contracts, include_recent=True,
    )


def _contract(cid: str, owner: str, yearly: float, **extra) -> dict:
    return {"id": cid, "owner": owner, "kind": "contract", "status": "active", "candidate": False,
            "annual_total": yearly, "annual_cost": yearly, "interval": "monthly",
            "creditor": cid, "display_name": cid, "next_expected": None, **extra}


def test_a_plan_without_costs_takes_the_known_contracts_as_fixed_costs() -> None:
    """The plan holds the incomes only: 3000 EUR are not all free to spend."""
    contracts = [
        _contract("phone", "Anna", 1200.0), _contract("rent", "shared", 24000.0),
        _contract("car", "Max", 6000.0), _contract("old", "Anna", 9600.0, status="ended"),
        _contract("maybe", "Anna", 9600.0, candidate=True),
        _contract("food", "Anna", 9600.0, kind="regular"),
    ]
    out = _income_only(contracts)
    pb = out["person_budget"]
    assert (pb["source"], pb["income"], pb["fixed"]) == ("contracts", 3000.0, 1100.0)
    assert pb["budget"] == 1900.0  # 3000 - 100 own - half of the shared 2000
    assert pb["remaining"] == round(pb["budget"] - pb["spent"], 2)
    assert out["plan_costs"] is False and out["fixed_costs_covered"] is True
    # an income that does not pay them is not "covered"
    assert _income_only([_contract("rent", "shared", 240000.0)])["fixed_costs_covered"] is False
    # no plan costs and no contracts: nothing is known, so nothing is claimed
    assert _income_only([])["fixed_costs_covered"] is None
    # an ended contract's last bookings are spent money again, not a fixed cost
    ended = [{**c, "status": "ended"} for c in contracts]
    assert _income_only(ended)["person_budget"]["fixed"] == 0.0
    household = _income_only(contracts, view="household")
    assert household["fixed_costs_covered"] is True and household["plan_costs"] is False


def test_a_member_reads_the_same_household_answer_and_no_foreign_contract() -> None:
    """Max's 5500 EUR a month are no figure of Anna's, but the household's yes or no."""
    contracts = [_contract("rent", "shared", 12000.0), _contract("car", "Max", 66000.0)]

    def home(view: str, admin: bool) -> dict:
        return build_home(
            accounts=ACCOUNTS, transactions=TXS, plan=_split_plan(0.0), pots=[], recurring=[],
            banks=[], as_of=NOW, now=NOW, person="Anna", view=view, horizon="cycle",
            contracts=contracts, include_recent=admin,
        )

    assert home("person", False)["person_budget"] == home("person", True)["person_budget"]
    assert home("person", False)["person_budget"]["fixed"] == 500.0
    for admin in (True, False):
        assert home("household", admin)["fixed_costs_covered"] is False


def test_a_contract_booking_is_not_spent_twice_without_plan_costs() -> None:
    rows = [{**t, "_ledger_id": f"L{i}", "_account_key": "k"} for i, t in enumerate(TXS)]
    hobby = next(t for t in rows if t["creditorName"] == "Secret Hobby Shop")
    before = _income_only([], transactions=rows)["person_budget"]["spent"]
    contract = _contract("gym", "Anna", 720.0, ledger_ids=[f"k|{hobby['_ledger_id']}"])
    after = _income_only([contract], transactions=rows)["person_budget"]["spent"]
    # own 60 and half of the shared 80; the contract's 60 are in its monthly cost already
    assert (before, after) == (100.0, 40.0)


def test_plan_costs_keep_the_plan_budget() -> None:
    plan = _split_plan(2000.0)
    out = build_home(
        accounts=ACCOUNTS, transactions=TXS, plan=plan, pots=[], recurring=[], banks=[],
        as_of=NOW, now=NOW, person="Anna", view="person", horizon="cycle",
        contracts=[_contract("rent", "shared", 24000.0)],
    )
    assert out["person_budget"]["source"] == "plan" and out["plan_costs"] is True


def test_person_budget_absent_in_household_view() -> None:
    assert "person_budget" not in _home("household", None)
    assert "person_budget" not in _home("household", "Anna")


def test_viewer_person_present_on_every_view() -> None:
    assert _home("person", "Anna")["viewer_person"] == "Anna"
    household = _home("household", "Anna")
    assert household["view"] == "household" and household["person"] is None
    assert household["viewer_person"] == "Anna"  # UI keeps the person <-> household toggle
    assert _home("household", None)["viewer_person"] is None
    assert _home("person", None)["viewer_person"] is None


def test_today_is_a_date() -> None:
    assert isinstance(NOW.date(), date)


def test_confirmed_payday_anchors_cycle_without_salary_bookings() -> None:
    persons = [{"name": "Anna", "ha_users": [], "payday": {"day": 25, "confirmed": True}}]
    out = build_home(
        accounts=ACCOUNTS, transactions=[], plan=BudgetPlan(), pots=[],
        recurring=[], banks=[], as_of=NOW, now=NOW, person=None, view="household",
        horizon="cycle", persons=persons,
    )
    assert out["cycle"]["rule"] == "payday_confirmed"
    assert out["cycle"]["start"].endswith("-25")


# --- recent bookings for the cycle ledger (admin only) -------------------------


def _recent(view: str, person: str | None, **kw) -> dict:
    return build_home(
        accounts=ACCOUNTS, transactions=TXS, plan=BudgetPlan(), pots=POTS, recurring=[],
        banks=[], as_of=NOW, now=NOW, person=person, view=view, horizon=kw.pop("horizon", "cycle"),
        **kw,
    )


def test_recent_absent_unless_requested_or_not_cycle() -> None:
    assert "recent" not in _recent("person", "Anna")
    assert "recent" not in _recent("person", "Anna", horizon="week", include_recent=True)


def test_recent_person_view_is_own_bookings_newest_first_and_sanitised() -> None:
    tx = _tx("a1", -9.99, "media", 15, "Stream Co", status="pending")
    tx["creditorAccount"] = {"iban": "DE00123456780000001234"}
    tx["remittanceInformationUnstructured"] = "Customer 4711 secret text"
    out = build_home(
        accounts=ACCOUNTS, transactions=[*TXS, tx], plan=BudgetPlan(), pots=POTS, recurring=[],
        banks=[], as_of=NOW, now=NOW, person="Anna", view="person", horizon="cycle",
        include_recent=True,
    )
    rows = out["recent"]
    # newest first, the pending booking (dated today) on top; the April salary is inside the window too
    assert [r["label"] for r in rows][:2] == ["Stream Co", "Secret Hobby Shop"]
    assert {r["owner"] for r in rows} == {"Anna"}
    assert rows[0]["pending"] is True and rows[0]["amount"] == -9.99
    assert set(rows[0]) == {"date", "label", "category", "amount", "pending", "owner"}
    blob = str(rows)
    assert "1234" not in blob and "secret text" not in blob and "Max Garage" not in blob


def test_recent_household_view_has_shared_bookings_only() -> None:
    rows = _recent("household", None, include_recent=True)["recent"]
    assert {r["label"] for r in rows} == {"Pending Market", "Shared Market"}
    assert all(r["owner"] == "shared" for r in rows)


def test_recent_window_is_fourteen_days() -> None:
    old = _tx("a3", -5.0, "food", 1, "Old Shop")  # 14 days before the 15th -> still in, day 0 -> out
    older = _tx("a3", -5.0, "food", 1, "Older Shop", month=3)
    rows = build_home(
        accounts=ACCOUNTS, transactions=[old, older], plan=BudgetPlan(), pots=POTS, recurring=[],
        banks=[], as_of=NOW, now=NOW, person=None, view="household", horizon="cycle",
        include_recent=True,
    )["recent"]
    assert [r["label"] for r in rows] == ["Old Shop"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("is_admin", "expect"), [(True, True), (False, False)])
async def test_home_view_serves_recent_rows_to_admins_only(is_admin, expect) -> None:
    from custom_components.finance_dashboard.api import FinanceDashboardHomeView

    mgr = _manager()
    view = FinanceDashboardHomeView()
    view.json = _Json().json
    user = SimpleNamespace(id="u-anna", name="a", is_admin=is_admin)
    with patch("custom_components.finance_dashboard.api.home._get_manager", return_value=mgr):
        resp = await view.get(_request(user, {"horizon": "cycle", "view": "person"}))
    assert resp._status == 200 and ("recent" in resp._data) is expect


# --- pending lines: rows for admins, one sum for everybody else (security rule 5) ---


def _pending_text(amount: float, day: int, text: str) -> dict:
    """A pending line of Anna's that only its remittance text names."""
    tx = _tx("a1", amount, "leisure", day, "", status="pending")
    return {**tx, "remittanceInformationUnstructured": text}


async def _home_response(horizon: str, view: str, uid: str, is_admin: bool) -> dict:
    from custom_components.finance_dashboard.api import FinanceDashboardHomeView

    mgr = _manager()
    mgr._transactions = [*TXS, _pending_text(-19.0, 15, "Geheime Praxis Rechnung")]
    api = FinanceDashboardHomeView()
    api.json = _Json().json
    user = SimpleNamespace(id=uid, name="n", is_admin=is_admin)
    with patch("custom_components.finance_dashboard.api.home._get_manager", return_value=mgr):
        resp = await api.get(_request(user, {"horizon": horizon, "view": view}))
    assert resp._status == 200
    return resp._data


@pytest.mark.asyncio
@pytest.mark.parametrize("horizon", ["today", "week", "cycle", "year"])
@pytest.mark.parametrize(
    ("view", "uid"),
    [("person", "u-anna"), ("household", "u-anna"), ("person", "u-none"), ("household", "u-none")],
)
async def test_home_view_names_no_pending_booking_to_a_member(horizon, view, uid) -> None:
    blob = str(await _home_response(horizon, view, uid, is_admin=False))
    assert "Pending Market" not in blob and "Geheime Praxis" not in blob


@pytest.mark.asyncio
async def test_home_view_lists_pending_bookings_for_an_admin() -> None:
    for horizon in ("cycle", "year"):
        out = await _home_response(horizon, "person", "u-anna", is_admin=True)
        assert "Geheime Praxis Rechnung" in [r["label"] for r in out["next_all"]]
        out = await _home_response(horizon, "household", "u-anna", is_admin=True)
        assert "Pending Market" in [r["label"] for r in out["next"]]
    out = await _home_response("week", "household", "u-anna", is_admin=True)
    assert "Pending Market" in [r["label"] for r in out["week"]["upcoming"]["items"]]


def test_member_rows_fold_pending_lines_and_keep_the_expected_contract() -> None:
    """Two pending lines become one row; the third is a known contract's and stays that."""
    txs = [
        *TXS,
        _tx("a1", -12.0, "leisure", 16, "Kino", status="pending"),
        _tx("a1", -8.0, "leisure", 17, "Arzt", status="pending"),
        _tx("a1", -35.0, "leisure", 18, "Gym", status="pending"),
    ]
    gym = {"creditor": "Gym", "average_amount": -35.0, "expected_day": 20, "category": "leisure"}

    def home(horizon: str, admin: bool) -> dict:
        return build_home(
            accounts=ACCOUNTS, transactions=txs, plan=BudgetPlan(), pots=POTS, recurring=[gym],
            banks=[], as_of=NOW, now=NOW, person="Anna", view="person", horizon=horizon,
            include_recent=admin,
        )

    admin, member = home("cycle", True), home("cycle", False)
    assert [r["label"] for r in admin["next_all"]] == ["Kino", "Arzt", "Gym"]
    assert member["next_all"] == [
        {"date": "2026-04-15", "label": "", "amount": 20.0, "pending": True, "count": 2},
        {"date": "2026-04-20", "label": "Gym", "amount": 35.0, "pending": False},
    ]
    assert member["next"] == member["next_all"] and member["next_total"] == 2
    assert member["projection"] == admin["projection"]
    assert member["pots"] == admin["pots"]

    week = home("week", False)["week"]["upcoming"]
    assert week["sum"] == home("week", True)["week"]["upcoming"]["sum"] == 55.0
    assert week["count"] == 1 and week["items"][0]["count"] == 2
    assert week["items"][0]["label"] == "" and "category" not in week["items"][0]


def test_demo_home_names_no_pending_booking_to_a_member() -> None:
    from custom_components.finance_dashboard.demo import generate_demo_home

    for horizon in ("cycle", "year"):
        out = generate_demo_home(person="Anna", view="person", horizon=horizon, now=NOW)
        assert all(not r["label"] for r in out["next_all"] if r["pending"])


# --- the automatic "Taschengeld" pot: whatever nothing else covers ------------------


def _pocket_home(txs: list[dict], *, plan=None, pots=(), day: int = 30, **kw) -> dict:
    tg = Pot("tg", "Taschengeld", "Anna", 300.0, auto="remainder")
    now = datetime(2026, 4, day, 12, 0).astimezone()
    args = {"person": "Anna", "view": "person", "horizon": "cycle", **kw}
    salaries = [t for t in TXS if t["category"] == "income"]
    return build_home(
        accounts=ACCOUNTS, transactions=[*salaries, *txs], plan=plan, pots=[tg, *pots],
        recurring=[], banks=[], as_of=now, now=now, **args,
    )


def test_remainder_pot_counts_the_owners_uncovered_spending() -> None:
    txs = [
        _tx("a1", -500.0, "leisure", 10),
        _tx("a2", -70.0, "leisure", 10),  # Max's
        _tx("a3", -90.0, "leisure", 10),  # shared
        _tx("a1", -60.0, "leisure", 11, status="pending"),
    ]
    out = _pocket_home(txs)
    assert (out["cycle"]["day"], out["cycle"]["days"]) == (30, 31)
    (pot,) = out["pots"]
    left = round(300 * 30 / 31 - 500, 2)
    assert (pot["spent"], pot["balance"], pot["status"]) == (500.0, left, "over")
    assert pot["category_keys"] == []  # the stored list: an edit must not freeze the catch-all
    assert out["projection"]["upcoming"] == 60.0

    household = _pocket_home(txs, person=None, view="household")
    (row,) = household["persons"]
    assert (row["spent"], row["balance"], row["status"]) == (500.0, left, "over")

    assert _pocket_home(txs, day=10, horizon="today")["today"]["spent"] == 500.0
    assert _pocket_home(txs, day=10, horizon="week")["week"]["spent"] == 500.0


def test_remainder_pot_leaves_out_what_a_pot_or_plan_position_covers() -> None:
    from custom_components.finance_dashboard.budget_plan import CostPosition

    plan = BudgetPlan(persons=["Anna"])
    for pid, name, category in (
        ("phone", "Mobilfunk", "other"),  # uncategorised: hides only its own booking
        ("gym", "Fitnessclub", "sports"),
    ):
        plan.upsert_position(CostPosition(id=pid, name=name, owner="Anna", amount=30.0,
                                          category=category))
    pots = [
        Pot("fun", "Freizeit", "Anna", 100.0, ["leisure"]),
        Pot("trip", "Reise", "Anna", 100.0, ["travel"], kind="reserve"),
    ]
    txs = [
        _tx("a1", -40.0, "leisure", 5),  # own pot
        _tx("a1", -50.0, "travel", 5),  # own reserve
        _tx("a1", -30.0, "other", 5, "Mobilfunk GmbH"),  # own plan position
        _tx("a1", -20.0, "sports", 5, "Verein"),  # category of an own plan position
        _tx("a1", -7.0, "other", 5, "Kiosk"),  # uncovered
        _tx("a1", -9.0, "media", 5, "Buchladen"),  # uncovered
    ]
    rows = {p["id"]: p for p in _pocket_home(txs, plan=plan, pots=pots)["pots"]}
    assert rows["tg"]["spent"] == 16.0
    assert rows["fun"]["spent"] == 40.0


def test_remainder_pot_takes_a_booking_another_pot_refuses_by_account() -> None:
    bound = Pot("fun", "Freizeit", "Anna", 100.0, ["leisure"], account_keys=["acc-x"])
    txs = [{**_tx("a1", -40.0, "leisure", 5), "_account_key": "acc-y"},
           {**_tx("a1", -15.0, "leisure", 6), "_account_key": "acc-x"}]
    rows = {p["id"]: p for p in _pocket_home(txs, pots=[bound])["pots"]}
    assert rows["tg"]["spent"] == 40.0 and rows["fun"]["spent"] == 15.0


def test_personal_pots_keep_shared_debits_in_the_household_week() -> None:
    """Only a shared pot narrows the shared debits; a person's pot never owns one."""
    rent = _tx("a3", -1150.0, "housing", 16, "Vermieter", status="pending")
    max_tg = Pot("tg_max", "Taschengeld", "Max", 200.0, auto="remainder")
    fun = Pot("fun", "Freizeit", "Max", 100.0, ["leisure"])
    food = Pot("food", "Essen", "shared", 300.0, ["food"])

    def upcoming(pots: list[Pot], admin: bool = True) -> dict:
        return _pocket_home([rent], pots=pots, day=15, person=None, view="household",
                            horizon="week", include_recent=admin)["week"]["upcoming"]

    for pots in ([max_tg], [max_tg, fun]):
        up = upcoming(pots)
        assert (up["sum"], up["count"]) == (1150.0, 1)
        assert [r["label"] for r in up["items"]] == ["Vermieter"]
        member = upcoming(pots, admin=False)
        assert (member["sum"], member["count"]) == (1150.0, 1)
        assert member["items"][0]["label"] == ""
    assert upcoming([max_tg, food])["sum"] == 0


def test_remainder_pot_still_narrows_its_owners_week() -> None:
    txs = [_tx("a1", -60.0, "leisure", 16, "Kino", status="pending"),
           _tx("a1", -45.0, "travel", 16, "Bahn", status="pending")]
    trip = Pot("trip", "Reise", "Anna", 100.0, ["travel"], kind="reserve")
    out = _pocket_home(txs, pots=[trip], day=15, horizon="week", include_recent=True)
    up = out["week"]["upcoming"]
    assert [r["label"] for r in up["items"]] == ["Kino"] and up["sum"] == 60.0


def test_remainder_pot_with_picked_categories_keeps_to_them() -> None:
    picked = Pot("tg2", "Taschengeld", "Max", 100.0, ["media"], auto="remainder")
    out = _pocket_home(
        [_tx("a2", -40.0, "leisure", 5), _tx("a2", -5.0, "media", 5)], pots=[picked], person="Max"
    )
    (pot,) = out["pots"]
    assert pot["spent"] == 5.0


# ---------------------------------------------------------------------------
# Freshness follows the daily refresh schedule (#183)
# ---------------------------------------------------------------------------


def _fresh(as_of: datetime | None, now: datetime, schedule=(6, 30), banks=None) -> str:
    from custom_components.finance_dashboard.home import _freshness

    return _freshness(as_of, now, banks or [], schedule)["status"]


def test_scheduled_import_stays_fresh_all_day() -> None:
    imported = datetime(2026, 4, 15, 6, 31).astimezone()
    assert _fresh(imported, datetime(2026, 4, 15, 18, 0).astimezone()) == "fresh"
    # Until the next slot (and its grace) has passed.
    assert _fresh(imported, datetime(2026, 4, 16, 6, 45).astimezone()) == "fresh"


def test_missed_slot_is_stale() -> None:
    yesterday = datetime(2026, 4, 14, 6, 31).astimezone()
    assert _fresh(yesterday, datetime(2026, 4, 15, 7, 30).astimezone()) == "stale"
    assert _fresh(None, datetime(2026, 4, 15, 7, 30).astimezone()) == "stale"


def test_import_shortly_before_slot_counts_for_that_slot() -> None:
    manual = datetime(2026, 4, 15, 6, 10).astimezone()
    assert _fresh(manual, datetime(2026, 4, 15, 20, 0).astimezone()) == "fresh"


def test_without_schedule_data_is_fresh_for_a_day() -> None:
    imported = datetime(2026, 4, 15, 9, 0).astimezone()
    assert _fresh(imported, datetime(2026, 4, 16, 8, 0).astimezone(), None) == "fresh"
    assert _fresh(imported, datetime(2026, 4, 16, 10, 0).astimezone(), None) == "stale"


def test_bank_error_wins_over_fresh() -> None:
    assert _fresh(NOW, NOW, banks=[{"last_error": "x"}]) == "error"


def test_daily_refresh_schedule_reads_options() -> None:
    from custom_components.finance_dashboard.home import daily_refresh_schedule as sched

    assert sched({}) == (6, 30)
    assert sched(None) == (6, 30)
    assert sched({"daily_refresh_enabled": False}) is None
    assert sched({"daily_refresh_hour": 30, "daily_refresh_minute": -5}) == (23, 0)
    assert sched({"daily_refresh_hour": "7", "daily_refresh_minute": 15}) == (7, 15)


def test_pending_booking_and_expected_recurring_count_once() -> None:
    from custom_components.finance_dashboard.home import _without_pending_twin  # noqa: PLC0415
    from custom_components.finance_dashboard.pots import pot_projection  # noqa: PLC0415

    pending = {"date": date(2026, 11, 15), "amount": 35.0, "label": "Gym", "category": "leisure"}
    expected = {"date": date(2026, 11, 15), "amount": 35.0, "label": "gym ", "category": "leisure"}
    other = {"date": date(2026, 11, 25), "amount": 35.0, "label": "Gym", "category": "leisure"}
    unrelated = {"date": date(2026, 11, 15), "amount": 35.0, "label": "Netflix", "category": "leisure"}
    kept = _without_pending_twin([expected, other, unrelated], [pending])
    assert kept == [other, unrelated]  # a payment ten days later is a different one
    future = [pending, *_without_pending_twin([expected], [pending])]
    pot = Pot(id="fun", name="Fun", owner="Anna", category_keys=["leisure"], cycle_budget=150.0)
    proj = pot_projection([pot], [{"cycle_budget": 150.0, "spent": 0.0, "per_day_typical": 0.0}], future, date(2026, 11, 30))
    assert proj["upcoming"] == 35.0


# --- plan month of the cycle (one period rule) --------------------------------------


def _plan_month_home(salary_day: int, months: tuple[int, ...], now: datetime, position) -> dict:
    """Home with Anna's salary on ``salary_day`` and one fixed plan position of hers."""
    from custom_components.finance_dashboard.budget_plan import IncomeEntry

    plan = BudgetPlan(persons=["Anna"])
    plan.set_income(IncomeEntry(person="Anna", deposit=3000.0))
    plan.upsert_position(position)
    txs = [_tx("a1", 3000, "income", salary_day, "Employer", month=m) for m in months]

    def home(view: str, person: str | None) -> dict:
        return build_home(
            accounts=ACCOUNTS, transactions=txs, plan=plan, pots=[], recurring=[], banks=[],
            as_of=now, now=now, person=person, view=view, horizon="cycle",
        )

    return {"txs": txs, "household": home("household", None), "anna": home("person", "Anna")}


def test_plan_month_is_the_month_the_cycle_goes_by_not_today() -> None:
    """Salary on the 27th: on 28 Nov the cycle 27 Nov - 26 Dec goes by December,
    so a position valid from December is in the home's plan figures already,
    as in the summary's (``month_of_cycle``)."""
    from custom_components.finance_dashboard.budget_plan import CostPosition
    from custom_components.finance_dashboard.household_summary import month_of_cycle

    rent = CostPosition(id="rent", name="Rent", owner="Anna", amount=5000.0,
                        category="housing", valid_from="2026-12")
    now = datetime(2026, 11, 28, 12, 0).astimezone()
    out = _plan_month_home(27, (9, 10, 11), now, rent)
    cycle = out["household"]["cycle"]
    assert cycle["start"] == "2026-11-27"
    window = (date.fromisoformat(cycle["start"]), date.fromisoformat(cycle["end"]))
    assert month_of_cycle(out["txs"], window, now.date()) == (12, 2026)
    assert out["anna"]["person_budget"]["budget"] == 0.0  # 3000 - December's 5000, floored
    assert out["household"]["fixed_costs_covered"] is False  # 3000 income < 5000 fixed


def test_plan_month_of_a_cycle_that_runs_into_the_next_month() -> None:
    """Salary on the 10th: on 5 Dec the cycle 10 Nov - 9 Dec goes by November,
    so a position valid until November still counts."""
    from custom_components.finance_dashboard.budget_plan import CostPosition
    from custom_components.finance_dashboard.household_summary import month_of_cycle

    rent = CostPosition(id="rent", name="Rent", owner="Anna", amount=5000.0,
                        category="housing", valid_until="2026-11")
    now = datetime(2026, 12, 5, 12, 0).astimezone()
    out = _plan_month_home(10, (9, 10, 11), now, rent)
    cycle = out["household"]["cycle"]
    assert cycle["start"] == "2026-11-10"
    window = (date.fromisoformat(cycle["start"]), date.fromisoformat(cycle["end"]))
    assert month_of_cycle(out["txs"], window, now.date()) == (11, 2026)
    assert out["anna"]["person_budget"]["budget"] == 0.0  # 3000 - November's 5000, floored
    assert out["household"]["fixed_costs_covered"] is False


def test_plan_month_of_a_person_cycle_that_starts_in_the_previous_household_cycle() -> None:
    """Max (main earner) is paid on the 10th, Anna on the 1st. On 20 Dec Anna's
    own cycle 1 - 30 Dec starts inside the household cycle 10 Nov - 9 Dec, but
    it is no household cycle and goes by its own month, December: her rent
    valid from December is in her Spielraum (also on 5 Dec, before Max's payday)."""
    from custom_components.finance_dashboard.budget_plan import CostPosition, IncomeEntry

    plan = BudgetPlan(persons=["Anna", "Max"])
    plan.set_income(IncomeEntry(person="Anna", deposit=2000.0))
    plan.set_income(IncomeEntry(person="Max", deposit=4000.0))
    plan.upsert_position(CostPosition(id="rent", name="Rent", owner="Anna", amount=500.0,
                                      category="housing", valid_from="2026-12"))
    txs = [_tx("a2", 4000, "income", 10, "Employer M", month=m) for m in (9, 10, 11, 12)]
    txs += [_tx("a1", 2000, "income", 1, "Employer A", month=m) for m in (10, 11, 12)]
    for day in (20, 5):
        now = datetime(2026, 12, day, 12, 0).astimezone()
        out = build_home(
            accounts=ACCOUNTS, transactions=txs, plan=plan, pots=[], recurring=[], banks=[],
            as_of=now, now=now, person="Anna", view="person", horizon="cycle",
        )
        assert out["cycle"]["start"] == "2026-12-01"
        assert out["person_budget"]["budget"] == 2500.0  # 6000 / 2 - December's 500


def test_alert_actions_follow_the_alert_kind() -> None:
    from custom_components.finance_dashboard.home import _alerts

    out = {a["kind"]: a for a in _alerts([
        {"bank_id": "b1", "title": "B1", "consent_state": "expired"},
        {"bank_id": "b2", "title": "B2", "last_error": "timeout"},
        {"bank_id": "b3", "title": "B3", "blocked_until": "2026-04-15T13:00:00+00:00"},
    ])}
    assert [x["id"] for x in out["consent_expired"]["actions"]] == ["renew_consent"]
    # a failed fetch or a bank limit does not ask to renew a consent that is still valid
    assert [x["id"] for x in out["bank_error"]["actions"]] == ["open_bank_status"]
    # a limit pauses only the scheduled fetch: a manual import still works, so
    # the alert leads to the data status where it is started
    assert [x["id"] for x in out["bank_limit"]["actions"]] == ["open_bank_status"]
    assert out["bank_limit"]["actions"][0]["bank_id"] == "b3"
    assert out["bank_limit"]["until"] == "2026-04-15T13:00:00+00:00"


def test_bank_limit_alert_text_does_not_gate_the_manual_import() -> None:
    import json
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    loc = root / "custom_components" / "finance_dashboard" / "frontend" / "locales"
    de = json.loads((loc / "de.json").read_text(encoding="utf-8"))["home.alert.bank_limit_until"]
    en = json.loads((loc / "en.json").read_text(encoding="utf-8"))["home.alert.bank_limit_until"]
    # blocked_until gates only the background fetch (fetch_budget.decide):
    # the text must not tell the user to wait before importing by hand
    assert "$time" in de and "$time" in en
    assert "Automatischer Abruf" in de and "manueller Import" in de
    assert "Automatic fetch" in en and "manual import" in en
    assert "Wieder möglich" not in de and "Possible again" not in en
