"""Household-plan wizard ("Haushaltsplan erstellen"): state, gate, income, result.

Everything here is a cache/config read - never a bank call. The wizard state
lives inside the setup-wizard Store (``state["plan_wizard"]``), so there is one
file and no extra reload trigger.

Plan vs. actual: all result figures are PLAN side, monthly, expense positive.
The history comes from ``household_summary.figures``, whose expenses are
already positive magnitudes; income is positive on both sides.

``setup_wizard`` imports this module for the state helpers, so the functions
that need ``setup_wizard`` (payday helpers) import it lazily.
"""

from __future__ import annotations

import calendar
from datetime import date, timedelta
from typing import Any

from .const import OWNER_SHARED

STEPS = ("income", "fixed", "pots", "goals", "result")
SKIPPABLE = {"fixed", "pots", "goals"}
STATUSES = ("pending", "done", "skipped")
REQUIRED_CYCLES = 3
MAX_AMOUNT = 1_000_000


class PlanWizardError(ValueError):
    """Invalid plan-wizard input; ``code`` is the API error code."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or code


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


def default_state() -> dict[str, Any]:
    return {"steps": dict.fromkeys(STEPS, "pending"), "current_step": STEPS[0], "completed": False}


def merge_state(raw: Any) -> dict[str, Any]:
    state = default_state()
    if not isinstance(raw, dict):
        return state
    for step, status in (raw.get("steps") or {}).items():
        if step in state["steps"] and status in STATUSES:
            state["steps"][step] = status
    if raw.get("current_step") in STEPS:
        state["current_step"] = raw["current_step"]
    state["completed"] = bool(raw.get("completed"))
    return state


def first_open_step(state: dict[str, Any]) -> str:
    for step, status in state["steps"].items():
        if status == "pending":
            return step
    return STEPS[-1]


def public_state(state: dict[str, Any]) -> dict[str, Any]:
    """GET payload: ``current_step`` is the stored one, ``result`` once completed."""
    pw = merge_state(state)
    current = STEPS[-1] if pw["completed"] else pw["current_step"]
    return {"current_step": current, "steps": dict(pw["steps"]), "completed": pw["completed"]}


def apply_update(state: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
    """Validate ``body`` and return the new plan-wizard state."""
    new = merge_state(state)
    step = body.get("step")
    if step is not None:
        status = body.get("status", "done")
        if step not in new["steps"]:
            raise PlanWizardError("unknown_step", "Unknown plan wizard step")
        if status not in STATUSES:
            raise PlanWizardError("invalid_status", "Status must be pending, done or skipped")
        if status == "skipped" and step not in SKIPPABLE:
            raise PlanWizardError("not_skippable", "This step cannot be skipped")
        new["steps"][step] = status
        if status != "pending":
            new["current_step"] = first_open_step(new)
    if "current_step" in body:
        if body["current_step"] not in STEPS:
            raise PlanWizardError("unknown_step", "Unknown plan wizard step")
        new["current_step"] = body["current_step"]
    if "complete" in body:
        if not isinstance(body["complete"], bool):
            raise PlanWizardError("invalid_complete", "complete must be a boolean")
        new["completed"] = body["complete"]
    return new


# ---------------------------------------------------------------------------
# Payday cycles and the gate
# ---------------------------------------------------------------------------


def household_payday(persons: list[dict[str, Any]]) -> int:
    """First confirmed payday of the household; 1 (calendar month) without one."""
    from .setup_wizard import person_payday

    for p in persons:
        if (day := person_payday(p)) is not None:
            return day
    return 1


def _on(day: int, y: int, m: int) -> date:
    return date(y, m, min(day, calendar.monthrange(y, m)[1]))


def cycle_boundaries(day: int, earliest: date, today: date) -> list[date]:
    """Payday dates from the first one on/after ``earliest`` up to ``today``.

    Consecutive boundaries delimit one full payday cycle. A boundary equal to
    ``today`` closes the cycle that ended yesterday.
    """
    out: list[date] = []
    y, m = earliest.year, earliest.month
    while True:
        b = _on(day, y, m)
        if b > today:
            return out
        if b >= earliest:
            out.append(b)
        y, m = y + (m == 12), m % 12 + 1


def full_cycles(day: int, earliest: date | None, today: date) -> list[tuple[date, date]]:
    """Complete payday cycles ``(start, end)`` between ``earliest`` and ``today``."""
    if earliest is None:
        return []
    b = cycle_boundaries(day, earliest, today)
    return [(b[i], b[i + 1] - timedelta(days=1)) for i in range(len(b) - 1)]


def _ready_from(day: int, earliest: date, required: int) -> date:
    """Payday on which the ``required``-th full cycle is closed."""
    y, m = earliest.year, earliest.month
    if _on(day, y, m) < earliest:
        y, m = y + (m == 12), m % 12 + 1
    total = m - 1 + required
    return _on(day, y + total // 12, total % 12 + 1)


def build_gate(  # noqa: PLR0913
    earliest: date | None,
    today: date,
    day: int,
    *,
    cycles: int | None = None,
    ready_from: date | None = None,
    has_plan: bool = False,
) -> dict[str, Any]:
    """Gate payload: are ``REQUIRED_CYCLES`` finished cycles there to plan from?

    ``cycles`` is the count of finished cycles the wizard's history averages
    (``api.plan_wizard``: ``household_summary.closed_windows`` the ledger
    covers), so the gate and the history agree on what a cycle is; without it
    the payday cycles since ``earliest`` stand in. ``ready_from`` is the
    caller's projection of the day the last missing cycle closes; without one
    the payday estimate stands in. ``has_plan`` opens the gate regardless: a
    plan that exists stays editable through the wizard.
    """
    if cycles is None:
        cycles = len(full_cycles(day, earliest, today))
    ready = cycles >= REQUIRED_CYCLES or has_plan
    if ready or earliest is None:
        when = None
    else:
        when = (ready_from or _ready_from(day, earliest, REQUIRED_CYCLES)).isoformat()
    return {
        "ready": ready,
        "cycles": cycles,
        "required": REQUIRED_CYCLES,
        "earliest_booked": earliest.isoformat() if earliest else None,
        "ready_from": when,
    }


def _parse(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def earliest_booked_by_key(ledger: Any) -> dict[str, str | None]:
    """``{account key: earliest booked date}`` from the ledger (cache only)."""
    if ledger is None:
        return {}
    meta = getattr(ledger, "meta", None) or {}
    history = meta.get("history") if isinstance(meta, dict) else None
    out: dict[str, str | None] = {}
    for key in ledger.account_keys():
        first = ledger.first_booked_date(key)
        if not first and isinstance(history, dict):
            first = (history.get(key) or {}).get("earliest_booked")
        out[key] = str(first)[:10] if first else None
    return out


def earliest_booked(ledger: Any) -> date | None:
    dates = [d for v in earliest_booked_by_key(ledger).values() if (d := _parse(v))]
    return min(dates) if dates else None


# ---------------------------------------------------------------------------
# Income suggestions
# ---------------------------------------------------------------------------


def suggest_income(
    transactions: list[dict[str, Any]], persons: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Largest recurring credit on each person's own accounts, as net income."""
    from .const import CATEGORY_TRANSFERS
    from .recurring import detect_recurring
    from .setup_wizard import amount_of, tx_owner

    out = []
    for p in persons:
        name = str(p.get("name") or "")
        if not name:
            continue
        credits = [
            t
            for t in transactions
            if tx_owner(t) == name
            and t.get("_status", "booked") == "booked"
            and amount_of(t) > 0
            and t.get("category") != CATEGORY_TRANSFERS
        ]
        patterns = [x for x in detect_recurring(credits) if x["average_amount"] > 0]
        if not patterns:
            continue
        best = max(patterns, key=lambda x: x["average_amount"])
        out.append(
            {
                "person": name,
                "amount_net": round(best["average_amount"], 2),
                "source": best["creditor"],
                "samples": int(best.get("occurrences") or 0),
            }
        )
    return out


def validate_income(raw: Any, persons: set[str]) -> list[dict[str, Any]]:
    """``{"income": [{person, amount_net}]}`` -> income entry payloads."""
    items = raw.get("income") if isinstance(raw, dict) else None
    if not isinstance(items, list) or not items:
        raise PlanWizardError("invalid_body", "income must be a non-empty list")
    out = []
    for item in items:
        if not isinstance(item, dict):
            raise PlanWizardError("invalid_body", "Each income must be an object")
        person = str(item.get("person") or "")
        if person not in persons:
            raise PlanWizardError("unknown_person", "Unknown person")
        amount = item.get("amount_net")
        if isinstance(amount, bool) or not isinstance(amount, int | float):
            raise PlanWizardError("invalid_amount", "amount_net must be a number")
        if amount != amount or not 0 <= float(amount) <= MAX_AMOUNT:
            raise PlanWizardError("invalid_amount", "amount_net out of range")
        out.append(
            {
                "person": person,
                "deposit": round(float(amount), 2),
            }
        )
    return out


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------


def goal_months(goal: dict[str, Any], today: date) -> int | None:
    """Calendar months from this month to a dated goal's target month.

    Negative once the target month has passed, 0 in the target month itself,
    ``None`` without a valid date.
    """
    due = _parse(goal.get("target_date"))
    if due is None:
        return None
    return (due.year - today.year) * 12 + due.month - today.month


def goal_start(goal: dict[str, Any]) -> date | None:
    """First day of the month a dated goal started (``start``, ``YYYY-MM``)."""
    return _parse(f"{str(goal.get('start') or '')[:7]}-01")


def goal_monthly(goal: dict[str, Any], income: float, today: date) -> float:
    """Monthly set-aside a goal asks for (plan sign). Caps add nothing.

    ``income`` is the income a savings rate is taken of: the goal owner's for a
    person's goal, the household's for a shared one. A dated goal asks for
    target_amount / months from start to due, constant; 0 in the due month and
    after, unless the goal was created in its due month (then the full amount).
    The payments from the start to the month before the due month add up to the
    target. Without a usable ``start`` it starts today.
    """
    kind = goal.get("kind")
    if kind == "reserve_topup":
        return float(goal.get("monthly_amount") or 0)
    if kind == "savings_rate":
        return max(0.0, income) * float(goal.get("rate_percent") or 0) / 100
    if kind == "target_by_date":
        left = goal_months(goal, today)
        if left is None or left < 0:
            return 0.0
        started = goal_start(goal) or today
        total = goal_months(goal, min(started, today)) or 0
        amount = float(goal.get("target_amount") or 0)
        if total <= 0:  # created in its due month
            return amount
        return 0.0 if left == 0 else amount / total
    return 0.0


def history_averages(figs: list[dict[str, Any]]) -> dict[str, Any]:
    """Average income / spend / left over (plan sign) over finished cycles.

    ``figs`` are :func:`household_summary.figures` of each cycle, so income,
    spend and refunds follow the one counting rule; nothing is summed here.
    """
    if not figs:
        return {"months": 0, "avg_income": None, "avg_spent": None, "avg_left_over": None}
    n = len(figs)
    avg_in = sum(float(f.get("income") or 0) for f in figs) / n
    avg_out = sum(float(f.get("expenses") or 0) for f in figs) / n
    return {
        "months": n,
        "avg_income": round(avg_in, 2),
        "avg_spent": round(avg_out, 2),
        "avg_left_over": round(avg_in - avg_out, 2),
    }


def _goal_income(plan: Any, goal: dict[str, Any]) -> float:
    """Income a savings-rate goal is taken of: its owner's, or the household's."""
    owner = goal.get("owner") or "shared"
    if owner in ("shared", OWNER_SHARED):
        return plan.income_net_total()
    return plan.income_net(owner)


def build_result(
    plan: Any,
    pots: list[Any],
    goals: list[dict[str, Any]],
    today: date,
    history: dict[str, Any],
    split_options: tuple | None = None,
) -> dict[str, Any]:
    """Monthly balance of the plan: income - fixed - pots - goals = left over.

    Each person's pocket money is what the configured split model
    (``split_options``, as ``household.split_model`` reads them) leaves them,
    the shared pots and goals being shared costs and their own ones theirs.
    """
    from .household import split_model

    month, year = today.month, today.year
    income_total = plan.income_net_total()
    fixed_total = plan.cost_grand_total(month, year)
    pots_total = round(sum(p.cycle_budget for p in pots), 2)
    goal_amounts = [(g, goal_monthly(g, _goal_income(plan, g), today)) for g in goals]
    goals_total = round(sum(a for _, a in goal_amounts), 2)
    left_over = round(income_total - fixed_total - pots_total - goals_total, 2)

    model, shared = split_model(plan, month, year, split_options)
    # Shared pots and goals as items too: with category overrides the engine
    # splits the items, so one left out would be charged to nobody.
    items = [
        (p.category_keys[0] if len(p.category_keys) == 1 else "", p.cycle_budget)
        for p in pots
        if p.owner == "shared"
    ]
    items += [("", a) for g, a in goal_amounts if (g.get("owner") or "shared") == "shared"]
    shared += sum(amount for _category, amount in items)
    model.shared_cost_items = [
        *(model.shared_cost_items or []),
        *({"category": category, "amount": amount} for category, amount in items),
    ]
    for member in model.members:
        member.individual_costs += sum(p.cycle_budget for p in pots if p.owner == member.name)
        member.individual_costs += sum(
            a for g, a in goal_amounts if g.get("owner") == member.name
        )
    ratios = model.shared_cost_ratios(shared)
    per_person = [
        {
            "person": r.person,
            "income": round(r.net_income, 2),
            "share": round(ratios.get(r.person, 0.0), 4),
            "pocket_money": r.spielgeld,
        }
        for r in model.calculate_split(shared)
        if r.person not in (OWNER_SHARED, "shared")
    ]
    remainder = {
        "total": left_over,
        "per_person": [{"person": x["person"], "amount": x["pocket_money"]} for x in per_person],
    }
    return {
        "income_total": round(income_total, 2),
        "fixed_total": round(fixed_total, 2),
        "pots_total": pots_total,
        "goals_total": goals_total,
        "left_over": left_over,
        "balanced": left_over >= 0,
        "per_person": per_person,
        "remainder": remainder,
        "history": history,
    }


REMAINDER_POT_NAME = "Taschengeld"


async def async_upsert_remainder_pots(manager: Any, result: dict[str, Any]) -> list[dict[str, Any]]:
    """Upsert one auto "Taschengeld" pot per person from the result's pocket money.

    An existing auto-remainder pot of the person is updated, never duplicated; a
    manually created pot of the same name is left alone. Pocket money <= 0 sets the
    auto pot to 0 (kept, not deleted). Pots use ``"shared"`` as shared owner, the
    plan ``__shared__``; only real persons get a pot, so the keys never meet here.
    """
    from .pots import POT_AUTO_REMAINDER

    out = []
    for row in result["per_person"]:
        person = row["person"]
        budget = round(max(0.0, float(row["pocket_money"])), 2)
        existing = next(
            (p for p in manager.pots if p.auto == POT_AUTO_REMAINDER and p.owner == person),
            None,
        )
        if existing is not None:
            saved = await manager.async_save_pot(
                {**existing.to_dict(), "cycle_budget": budget}, replace=True
            )
        else:
            saved = await manager.async_save_pot(
                {
                    "name": REMAINDER_POT_NAME,
                    "owner": person,
                    "cycle_budget": budget,
                    "auto": POT_AUTO_REMAINDER,
                },
                replace=False,
            )
        out.append({"person": person, "pot_id": saved["id"], "cycle_budget": saved["cycle_budget"]})
    return out


def restart_state() -> dict[str, Any]:
    """Fresh wizard state for a rebuild: all steps pending, not completed."""
    return default_state()
