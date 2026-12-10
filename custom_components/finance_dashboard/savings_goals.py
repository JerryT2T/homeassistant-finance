"""Savings goals (product-concept § Goals and reserves): data, validation, progress.

Four kinds, each with the fields it needs:

* ``target_by_date``  ``target_amount`` by ``target_date`` (``YYYY-MM-DD``); the
  server adds ``start`` (``YYYY-MM``), the month its monthly amount counts from
* ``category_cap``    monthly ``cap_amount`` for a ``category``
* ``savings_rate``    ``rate_percent`` (0-100) of net income
* ``reserve_topup``   ``monthly_amount`` set aside for the reserve ``reserve_id``

All amounts are positive plan-side numbers (EUR). ``owner`` is ``shared`` or a
person key. Goals live in their own HA Store (``.storage`` only, never git).
Readers (home/household) use :func:`async_get_goals`; :func:`goal_progress`
reads one cycle's ``household_summary.figures`` (cache only).
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import date
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

STORAGE_KEY = f"{DOMAIN}.savings_goals"
STORAGE_VERSION = 1
MAX_GOALS = 50
KINDS = ("target_by_date", "category_cap", "savings_rate", "reserve_topup")
_SLUG = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_MAX_AMOUNT = 100_000_000


class GoalError(ValueError):
    """Invalid goal; ``code`` is the API error code."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or code


def _amount(raw: Any, field: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        raise GoalError("invalid_goal", f"{field} must be a number")
    if not 0 < float(raw) <= _MAX_AMOUNT:
        raise GoalError("invalid_goal", f"{field} out of range")
    return round(float(raw), 2)


def validate_goal(raw: Any, valid_owners: set[str]) -> dict[str, Any]:
    """Body of the add call -> stored goal (without id). Raises :class:`GoalError`."""
    if not isinstance(raw, dict):
        raise GoalError("invalid_body", "Body must be a JSON object")
    kind = raw.get("kind")
    if kind not in KINDS:
        raise GoalError("invalid_kind", "Unknown goal kind")
    name = str(raw.get("name") or "").strip()
    if not name or len(name) > 60:  # noqa: PLR2004
        raise GoalError("invalid_goal", "name must be 1-60 characters")
    owner = str(raw.get("owner") or "shared")
    if owner != "shared" and owner not in valid_owners:
        raise GoalError("unknown_owner", "Owner must be shared or a person")
    goal: dict[str, Any] = {"kind": kind, "name": name, "owner": owner}
    if kind == "target_by_date":
        goal["target_amount"] = _amount(raw.get("target_amount"), "target_amount")
        try:
            goal["target_date"] = date.fromisoformat(str(raw.get("target_date")))
            goal["target_date"] = goal["target_date"].isoformat()
        except ValueError as err:
            raise GoalError("invalid_goal", "target_date must be YYYY-MM-DD") from err
    elif kind == "category_cap":
        category = str(raw.get("category") or "")
        if not _SLUG.match(category):
            raise GoalError("invalid_goal", "category must be a slug")
        goal["category"] = category
        goal["cap_amount"] = _amount(raw.get("cap_amount"), "cap_amount")
    elif kind == "savings_rate":
        rate = _amount(raw.get("rate_percent"), "rate_percent")
        if rate > 100:  # noqa: PLR2004
            raise GoalError("invalid_goal", "rate_percent must be <= 100")
        goal["rate_percent"] = rate
    else:  # reserve_topup
        reserve = str(raw.get("reserve_id") or "").strip()
        if not reserve or len(reserve) > 120:  # noqa: PLR2004
            raise GoalError("invalid_goal", "reserve_id required")
        goal["reserve_id"] = reserve
        goal["monthly_amount"] = _amount(raw.get("monthly_amount"), "monthly_amount")
    return goal


def _store(hass: HomeAssistant) -> Store:
    data = hass.data.setdefault(DOMAIN, {})
    store = data.get("_savings_goals_store")
    if store is None:
        store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        data["_savings_goals_store"] = store
    return store


def _this_month() -> str:
    return dt_util.now().strftime("%Y-%m")


def _backfill_start(goals: list[dict[str, Any]]) -> bool:
    """Give every dated goal from before ``start`` existed this month as its start."""
    from .plan_wizard import goal_start

    changed = False
    for goal in goals:
        if goal.get("kind") == "target_by_date" and goal_start(goal) is None:
            goal["start"] = _this_month()
            changed = True
    return changed


async def async_get_goals(hass: HomeAssistant) -> list[dict[str, Any]]:
    """All goals (cache read). Stores a dated goal's missing ``start`` once."""
    try:
        raw = await _store(hass).async_load()
    except Exception:  # noqa: BLE001 - a broken file must not break readers
        return []
    stored = raw.get("goals") if isinstance(raw, dict) else None
    goals = [g for g in stored if isinstance(g, dict)] if isinstance(stored, list) else []
    if _backfill_start(goals):
        try:
            await _store(hass).async_save({"goals": goals})
        except Exception:  # noqa: BLE001 - a failed write must not break readers
            _LOGGER.warning("The start month of a savings goal could not be saved")
    return goals


async def async_add_goal(
    hass: HomeAssistant, raw: Any, valid_owners: set[str]
) -> dict[str, Any]:
    goals = await async_get_goals(hass)
    if len(goals) >= MAX_GOALS:
        raise GoalError("too_many_goals", "Goal limit reached")
    goal = {"id": uuid.uuid4().hex[:12], **validate_goal(raw, valid_owners)}
    if goal["kind"] == "target_by_date":
        goal["start"] = _this_month()  # set here: the rate is spread from this month on
    goals.append(goal)
    await _store(hass).async_save({"goals": goals})
    return goal


async def async_remove_goal(hass: HomeAssistant, goal_id: str) -> bool:
    goals = await async_get_goals(hass)
    kept = [g for g in goals if g.get("id") != goal_id]
    if len(kept) == len(goals):
        return False
    await _store(hass).async_save({"goals": kept})
    return True


def goal_owner(goal: dict[str, Any]) -> str:
    """``"shared"`` or the person a goal belongs to (missing owner = shared)."""
    return str(goal.get("owner") or "shared")


def _visible(goal: dict[str, Any], person: str | None) -> bool:
    """Household view: shared goals only. Person view: own plus shared."""
    owner = goal_owner(goal)
    return owner == "shared" or (bool(person) and owner == person)


def _cap_row(goal: dict[str, Any], fig: dict[str, Any], bucket: str, share: float) -> dict:
    from .pots import status_for

    cap = float(goal.get("cap_amount") or 0)
    spent = float((fig.get("categories") or {}).get((bucket, goal.get("category")), 0.0))
    return {
        "category": goal.get("category"),
        "cap": round(cap, 2),
        "spent": round(spent, 2),
        "status": status_for(spent, cap * share),
    }


def _rate_row(
    goal: dict[str, Any], fig: dict[str, Any], bucket: str | None, shared_part: float = 0.0
) -> dict:
    from .pots import KNAPP_TOLERANCE, STATUS_GOOD, STATUS_KNAPP, STATUS_OVER

    scope = fig if bucket is None else (fig.get("owners") or {}).get(bucket) or {}
    income, expenses = float(scope.get("income") or 0), float(scope.get("expenses") or 0)
    if bucket is not None:  # the household's expenses hold the shared ones already
        expenses += shared_part
    target = float(goal.get("rate_percent") or 0)
    rate = round((income - expenses) / income * 100, 1) if income > 0 else None
    status = None
    if rate is not None:
        status = (
            STATUS_GOOD if rate >= target
            else STATUS_KNAPP if rate >= target * (1 - KNAPP_TOLERANCE)
            else STATUS_OVER
        )
    return {"target_percent": target, "rate_percent": rate, "status": status}


def _target_row(goal: dict[str, Any], today: date) -> dict:
    from .plan_wizard import goal_monthly, goal_months

    try:
        due: date | None = date.fromisoformat(str(goal.get("target_date")))
    except ValueError:
        due = None
    months = goal_months(goal, today) if due else None
    return {
        "target_amount": round(float(goal.get("target_amount") or 0), 2),
        "target_date": due.isoformat() if due else None,
        "months_left": max(0, months) if months is not None else None,
        "overdue": months is not None and months < 0,
        "monthly": round(goal_monthly(goal, 0.0, today), 2),
    }


def _reserve_row(goal: dict[str, Any], reserves: list[dict[str, Any]]) -> dict:
    ref = str(goal.get("reserve_id") or "").strip().lower()
    pot = next(
        (
            r for r in reserves
            if ref and ref in (str(r.get("id") or "").lower(), str(r.get("name") or "").lower())
        ),
        None,
    )
    return {
        "monthly": round(float(goal.get("monthly_amount") or 0), 2),
        "pot_name": pot.get("name") if pot else None,
        "pot_balance": round(float(pot.get("balance") or 0), 2) if pot else None,
    }


def goal_progress(  # noqa: PLR0913
    goals: list[dict[str, Any]],
    fig: dict[str, Any],
    window: tuple[date, date],
    today: date,
    *,
    person: str | None = None,
    reserves: list[dict[str, Any]] | None = None,
    shared_part: float = 0.0,
) -> list[dict[str, Any]]:
    """How the current cycle is going against each visible goal (pure).

    ``fig`` is :func:`household_summary.figures` of the cycle ``window`` - the
    one counting rule; nothing here filters bookings. A shared goal reads the
    household: its category cap the shared bucket, its savings rate the whole
    household's income and spending, so its ``window`` is the household's
    cycle in every view. A person's goal reads that person's bucket over the
    person's own cycle (the home passes each goal its owner's window).

    * ``category_cap``    spent vs. the cap, status by the pots' ±10 % rule
                          against the pro-rata cap of the elapsed days
    * ``savings_rate``    ``(income - expenses) / income`` vs. ``rate_percent``
                          (None while the cycle has no income yet); a person's
                          expenses include ``shared_part``, the part of the
                          window's shared spending their income pays, as in
                          the year view
    * ``target_by_date``  the monthly set-aside (``plan_wizard.goal_monthly``:
                          target_amount / months from start to due, constant)
                          and the months left; no "saved so far" (nothing
                          defines it); ``overdue`` once the target month has
                          passed (asks for 0)
    * ``reserve_topup``   the monthly amount and the balance of the reserve pot
                          named by ``reserve_id`` (id or name), when there is one
    """
    from .const import OWNER_SHARED

    start, end = window
    days = max(1, (end - start).days + 1)
    share = min(days, max(1, (today - start).days + 1)) / days
    out: list[dict[str, Any]] = []
    for goal in goals:
        if not isinstance(goal, dict) or not _visible(goal, person):
            continue
        owner = goal_owner(goal)
        bucket = OWNER_SHARED if owner == "shared" else owner
        kind = goal.get("kind")
        if kind == "category_cap":
            extra = _cap_row(goal, fig, bucket, share)
        elif kind == "savings_rate":
            extra = _rate_row(goal, fig, None if owner == "shared" else bucket, shared_part)
        elif kind == "target_by_date":
            extra = _target_row(goal, today)
        elif kind == "reserve_topup":
            extra = _reserve_row(goal, reserves or [])
        else:
            continue
        out.append(
            {"id": goal.get("id"), "name": goal.get("name"), "kind": kind, "owner": owner, **extra}
        )
    return out
