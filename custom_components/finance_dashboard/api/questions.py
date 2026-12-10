"""Open-question endpoints (admin only; the list shows bookings)."""

from __future__ import annotations

import logging

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.util import dt as dt_util

from ..const import DOMAIN
from ..contracts import ContractError, answer_fields
from ..manager._derived import DerivedMixin
from ..manager._questions import QuestionError, merge_question_queue, require_writable
from ..questions import (
    QUESTION_CONTRACT,
    QUESTION_PRICE,
    open_contract_questions,
)
from ._helpers import _get_manager, is_admin, question_error_response
from .refunds import load_refund_inputs

_LOGGER = logging.getLogger(__name__)


class _AdminView(HomeAssistantView):
    requires_auth = True


class FinanceDashboardQuestionsView(_AdminView):
    """``GET /api/finance_dashboard/questions`` -- this week's open questions."""

    url = f"/api/{DOMAIN}/questions"
    name = f"api:{DOMAIN}:questions"

    async def get(self, request: web.Request) -> web.Response:
        if not is_admin(request):
            return self.json({"error": "admin_required"}, status_code=403)
        manager = _get_manager(request.app["hass"])
        if not manager:
            return self.json({"error": "Not configured"}, status_code=404)
        await load_refund_inputs(request.app["hass"])  # manual allocations survive a restart
        return self.json(await async_question_queue(request, manager))


async def async_question_queue(request: web.Request, manager) -> dict:
    """The whole open-question queue of the household (cache read, no bank call).

    Refund, transfer, contract and merchant questions, merged by
    ``manager._questions.merge_question_queue``: ``GET /questions`` serves it
    and the Start badge counts it, so both show the same number. The
    contracts come from the memoised list (``DerivedMixin.async_contracts``):
    a GET neither reruns detection, nor saves the contract store, nor rewrites
    booking categories (the derive and a contract answer keep those current).
    """
    from .contracts import _contracts_for

    user = request.get("hass_user")
    data = manager.get_questions(getattr(user, "id", None))
    contracts = None
    try:
        if isinstance(manager, DerivedMixin):
            contracts = await manager.async_contracts(persist=False)
        else:
            _store, contracts = await _contracts_for(request, manager)
    except Exception:  # noqa: BLE001 - contract questions are an addition
        _LOGGER.debug("Contract questions unavailable", exc_info=True)
    return merge_question_queue(data, contracts, dt_util.now().date())


async def _answer_contract_question(request: web.Request, manager, body: dict) -> dict:
    """Write a contract-question answer into the contract (the sheet's fields)."""
    from .contracts import _contracts_for

    qtype = body.get("type")
    qid = body.get("id")
    if not isinstance(qid, str) or not qid.startswith(f"{qtype}:"):
        raise QuestionError("invalid_id")
    if getattr(manager, "_memory", None) is None or getattr(manager, "_demo_mode", False):
        raise QuestionError("unavailable")
    sid = qid.split(":", 1)[1]
    store, contracts = await _contracts_for(request, manager)
    # the answer is saved, a "Kein Vertrag" also drops its merges: refused
    # before anything changes while a contracts file could not be read
    require_writable(store)
    require_writable(getattr(store, "structure", None))
    item = next((c for c in contracts if c["id"] == sid), None)
    # only a question that is open right now counts: a replay earns nothing
    open_ids = {q["id"] for q in open_contract_questions(contracts, dt_util.now().date())}
    if item is None or qid not in open_ids:
        raise QuestionError("unknown_question")
    try:
        fields = answer_fields(qtype, body.get("answer"), item)
        contract = store.get(sid)
        contract.apply(fields)
    except ContractError as err:
        raise QuestionError(err.code, err.detail) from err
    store.contracts[sid] = contract
    await store.async_save()
    structure = getattr(store, "structure", None)
    if contract.review == "not_contract" and structure and structure.merges.pop(sid, None):
        await structure.async_save()  # its merged sources come back on their own
    # the answer decides which bookings count under the contract's category;
    # no derive follows it, and the question queue never rewrites bookings
    refresh = getattr(manager, "_async_refresh_contract_categories", None)
    if refresh is not None:
        await refresh()
    count = getattr(manager, "async_count_contract_answer", None)
    if count is None:  # a host without the questions mixin awards nothing
        return {"point_awarded": False}
    return await count(request["hass_user"].id)


class FinanceDashboardQuestionHistoryView(_AdminView):
    """``GET /api/finance_dashboard/questions/history`` -- past categorisations."""

    url = f"/api/{DOMAIN}/questions/history"
    name = f"api:{DOMAIN}:questions:history"

    async def get(self, request: web.Request) -> web.Response:
        if not is_admin(request):
            return self.json({"error": "admin_required"}, status_code=403)
        manager = _get_manager(request.app["hass"])
        if not manager:
            return self.json({"error": "Not configured"}, status_code=404)
        return self.json(manager.get_question_history())


class FinanceDashboardQuestionAnswerView(_AdminView):
    """``POST /api/finance_dashboard/questions/answer``."""

    url = f"/api/{DOMAIN}/questions/answer"
    name = f"api:{DOMAIN}:questions:answer"

    async def post(self, request: web.Request) -> web.Response:
        if not is_admin(request):
            return self.json({"error": "admin_required"}, status_code=403)
        manager = _get_manager(request.app["hass"])
        if not manager:
            return self.json({"error": "Not configured"}, status_code=404)
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return self.json({"error": "invalid_body"}, status_code=400)
        if body.get("type") in (QUESTION_CONTRACT, QUESTION_PRICE):
            try:
                return self.json(await _answer_contract_question(request, manager, body))
            except QuestionError as err:
                return question_error_response(self, err)
        try:
            result = await manager.async_answer_question(
                question_id=body.get("id"),
                category=body.get("category"),
                reach=body.get("reach"),
                owner=body["owner"] if body.get("owner") == "" else (body.get("owner") or None),
                choice=body.get("choice"),
                expenses=body.get("expenses"),
                bookings=body.get("bookings"),
                user_id=request["hass_user"].id,
            )
        except QuestionError as err:
            return question_error_response(self, err)
        return self.json(result)
