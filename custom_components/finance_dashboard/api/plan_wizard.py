"""Household-plan wizard endpoints (admin only, cache/config only - never a bank call).

* ``GET/PUT /api/finance_dashboard/plan_wizard``                    wizard state
* ``GET /api/finance_dashboard/plan_wizard/gate``                   >= 3 finished cycles?
* ``GET /api/finance_dashboard/plan_wizard/income_suggestions``     salary per person
* ``PUT /api/finance_dashboard/plan_wizard/income``                 store accepted income
* ``GET/POST /api/finance_dashboard/plan_wizard/fixed``             alias of ``setup/plan_prefill``
* ``GET /api/finance_dashboard/plan_wizard/result``                 monthly balance + history
"""

from __future__ import annotations

from datetime import date, timedelta

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.util import dt as dt_util

from .. import plan_wizard as pw
from .. import savings_goals as goals_mod
from .. import setup_wizard as wiz
from ..const import DOMAIN
from ..household_summary import (
    Classifier,
    closed_windows,
    counted_transactions,
    cycle_windows,
    figures,
    plan_persons,
)
from ..storage_guard import StorageReadOnlyError, check_writable
from ..year_view import account_earliest, covers
from ._helpers import _get_manager, admin_denied, read_only_response
from .setup import FinanceDashboardPlanPrefillView, _body


def _manager_or_404(view, request):
    manager = _get_manager(request.app["hass"])
    if not manager:
        return None, view.json({"error": "Not configured"}, status_code=404)
    return manager, None


HISTORY_CYCLES = 12  # finished cycles the "left over on average" looks back over


async def _history_txns(manager) -> list[dict]:
    """The counted, netted bookings the gate and the history read (cache only)."""
    txns = counted_transactions(manager._transactions, manager._accounts)  # noqa: SLF001
    net = getattr(manager, "_net_matched_refunds", None)  # matched refunds are no income (#119)
    if net is not None:
        txns = await net(txns)
    return txns


def _earliest(manager, txns: list[dict]) -> dict[str, date | None]:
    return account_earliest(txns, pw.earliest_booked_by_key(getattr(manager, "_ledger", None)))


def covered_windows(manager, txns: list[dict], today: date, n: int) -> list[tuple[date, date]]:
    """The last ``n`` finished cycles every counted account covers, oldest first.

    The one cycle rule (``household_summary.closed_windows``) with the strict
    coverage the history averages over (``year_view.covers``): a window an
    account has no bookings for yet would read that account's spending as nil.
    """
    earliest = _earliest(manager, txns)
    return [w for w in closed_windows(txns, today, manager.persons, n) if covers(earliest, w[0])]


def _household_covers(earliest: dict[str, date | None], start: date) -> bool:
    """The household's ledger reaches back to ``start`` (any counted account)."""
    return any(d is not None and d <= start for d in earliest.values())


def gate_windows(manager, txns: list[dict], today: date, n: int) -> list[tuple[date, date]]:
    """The finished cycles the gate counts: the same cycles as the history
    (``closed_windows``), covered by the household's earliest booking.

    Looser than :func:`covered_windows` on purpose: an account linked later
    (a card the bank gave 90 days for) only shortens the history the averages
    read, it must not close the gate on years of data the other accounts hold.
    """
    earliest = _earliest(manager, txns)
    return [
        w for w in closed_windows(txns, today, manager.persons, n)
        if _household_covers(earliest, w[0])
    ]


def _projected_ready_from(manager, txns: list[dict], today: date, missing: int) -> date | None:
    """Day the last of ``missing`` cycles closes, projected from the running one.

    The running cycle closes the day after it ends and counts when the ledger
    covers its start; each later one is assumed as long as the running one.
    """
    current = cycle_windows(txns, today, manager.persons)[0][0]
    if current is None or missing <= 0:
        return None
    start, end = current
    length = timedelta(days=(end - start).days + 1)
    later = missing - 1 if _household_covers(_earliest(manager, txns), start) else missing
    return end + timedelta(days=1) + later * length


def _has_plan(manager) -> bool:
    plan = getattr(manager, "budget_plan", None)
    return plan is not None and not plan.is_empty()


async def _gate(manager, today: date) -> dict:
    """Gate payload. A household that already has a plan is never gated: the
    wizard re-runs on it (confirm mode) even when its history got shorter."""
    txns = await _history_txns(manager)
    cycles = len(gate_windows(manager, txns, today, HISTORY_CYCLES))
    return pw.build_gate(
        pw.earliest_booked(getattr(manager, "_ledger", None)),
        today,
        pw.household_payday(manager.persons),
        cycles=cycles,
        ready_from=_projected_ready_from(manager, txns, today, pw.REQUIRED_CYCLES - cycles),
        has_plan=_has_plan(manager),
    )


def _classifier(manager) -> Classifier:
    own = getattr(manager, "_classifier", None)
    if own is not None:
        return own()
    plan = getattr(manager, "budget_plan", None)
    return Classifier(
        plan,
        getattr(manager, "_recurring_patterns", None),
        None,
        plan_persons(plan, getattr(manager, "_accounts", None)),
    )


def history(manager, txns: list[dict], today) -> dict:
    """Averages of the last finished cycles the ledger covers (one counting rule).

    ``txns`` are counted and netted. The cycles are the ones every view uses
    (``household_summary.closed_windows``), the figures ``figures()``'s: the
    wizard's "left over on average" is the home screen's for the same months.
    """
    windows = covered_windows(manager, txns, today, HISTORY_CYCLES)
    clf = _classifier(manager)
    return pw.history_averages([figures(txns, w, clf) for w in windows])


async def _build_result(hass, manager) -> dict:
    today = dt_util.now().date()
    txns = await _history_txns(manager)
    return pw.build_result(
        manager.budget_plan,
        # The auto Taschengeld pots ARE the remainder; counting them would shrink it.
        [p for p in manager.pots if p.auto != "remainder"],
        await goals_mod.async_get_goals(hass),
        today,
        history(manager, txns, today),
        manager._split_options(),
    )


class FinanceDashboardPlanWizardView(HomeAssistantView):
    url = f"/api/{DOMAIN}/plan_wizard"
    name = f"api:{DOMAIN}:plan_wizard"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        if (denied := admin_denied(self, request)) is not None:
            return denied
        hass = request.app["hass"]
        _manager, err = _manager_or_404(self, request)
        if err:
            return err
        state = await wiz.async_load_state(hass)
        return self.json(pw.public_state(state["plan_wizard"]))

    async def put(self, request: web.Request) -> web.Response:
        """Body (all optional): ``step`` + ``status``, ``current_step``, ``complete``."""
        if (denied := admin_denied(self, request)) is not None:
            return denied
        hass = request.app["hass"]
        manager, err = _manager_or_404(self, request)
        if err:
            return err
        body = await _body(request)
        if body is None:
            return self.json(
                {"error": "invalid_body", "detail": "Body must be a JSON object"}, status_code=400
            )
        state = await wiz.async_load_state(hass)
        if body.get("restart") is True:
            if getattr(manager, "demo_mode", False):
                return self.json({"error": "demo_mode"}, status_code=400)
            # Rebuild: plan positions + income go, pots and goals stay.
            try:
                check_writable(manager._plan_store)
            except StorageReadOnlyError as err:
                return read_only_response(self, err)
            plan = await manager._plan_store.async_load()  # noqa: SLF001
            plan.positions = []
            plan.income = {}
            await manager._plan_store.async_save(plan)  # noqa: SLF001
            state["plan_wizard"] = pw.restart_state()
            await wiz.async_save_state(hass, state)
            return self.json(pw.public_state(state["plan_wizard"]))
        try:
            state["plan_wizard"] = pw.apply_update(state["plan_wizard"], body)
        except pw.PlanWizardError as e:
            return self.json({"error": e.code, "detail": e.detail}, status_code=400)
        remainder_pots = None
        if body.get("complete") is True:
            if getattr(manager, "demo_mode", False):
                return self.json({"error": "demo_mode"}, status_code=400)
            result = await _build_result(hass, manager)
            remainder_pots = await pw.async_upsert_remainder_pots(manager, result)
        await wiz.async_save_state(hass, state)
        payload = pw.public_state(state["plan_wizard"])
        if remainder_pots is not None:
            payload["remainder_pots"] = remainder_pots
        return self.json(payload)


class FinanceDashboardPlanWizardGateView(HomeAssistantView):
    url = f"/api/{DOMAIN}/plan_wizard/gate"
    name = f"api:{DOMAIN}:plan_wizard_gate"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        if (denied := admin_denied(self, request)) is not None:
            return denied
        manager, err = _manager_or_404(self, request)
        if err:
            return err
        return self.json(await _gate(manager, dt_util.now().date()))


class FinanceDashboardPlanWizardIncomeSuggestionsView(HomeAssistantView):
    url = f"/api/{DOMAIN}/plan_wizard/income_suggestions"
    name = f"api:{DOMAIN}:plan_wizard_income_suggestions"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        if (denied := admin_denied(self, request)) is not None:
            return denied
        manager, err = _manager_or_404(self, request)
        if err:
            return err
        txs = counted_transactions(manager._transactions, manager._accounts)  # noqa: SLF001
        return self.json({"suggestions": pw.suggest_income(txs, manager.persons)})


class FinanceDashboardPlanWizardIncomeView(HomeAssistantView):
    url = f"/api/{DOMAIN}/plan_wizard/income"
    name = f"api:{DOMAIN}:plan_wizard_income"
    requires_auth = True

    async def put(self, request: web.Request) -> web.Response:
        """``{"income": [{person, amount_net}]}`` -> ``{ok, income: [entry]}``."""
        if (denied := admin_denied(self, request)) is not None:
            return denied
        manager, err = _manager_or_404(self, request)
        if err:
            return err
        if getattr(manager, "demo_mode", False):
            return self.json({"error": "demo_mode"}, status_code=400)
        body = await _body(request)
        names = {str(p.get("name")) for p in manager.persons if p.get("name")}
        try:
            payloads = pw.validate_income(body, names)
        except pw.PlanWizardError as e:
            return self.json({"error": e.code, "detail": e.detail}, status_code=400)
        try:
            saved = [await manager.async_set_income(p) for p in payloads]
        except StorageReadOnlyError as err:
            return read_only_response(self, err)
        return self.json({"ok": True, "income": saved})


class FinanceDashboardPlanWizardFixedView(FinanceDashboardPlanPrefillView):
    """Fixed-cost step: same proposals / accept as ``setup/plan_prefill``."""

    url = f"/api/{DOMAIN}/plan_wizard/fixed"
    name = f"api:{DOMAIN}:plan_wizard_fixed"


class FinanceDashboardPlanWizardResultView(HomeAssistantView):
    url = f"/api/{DOMAIN}/plan_wizard/result"
    name = f"api:{DOMAIN}:plan_wizard_result"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        if (denied := admin_denied(self, request)) is not None:
            return denied
        hass = request.app["hass"]
        manager, err = _manager_or_404(self, request)
        if err:
            return err
        return self.json(await _build_result(hass, manager))
