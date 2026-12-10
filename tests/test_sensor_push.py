"""Corrections reach the sensors at once: the coordinator re-reads the cache, no bank call."""

from __future__ import annotations

from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.finance_dashboard.api import contracts as contracts_api
from custom_components.finance_dashboard.api import data as data_api
from custom_components.finance_dashboard.api import labels as labels_api
from custom_components.finance_dashboard.api import refunds as refunds_api
from custom_components.finance_dashboard.const import DOMAIN
from custom_components.finance_dashboard.contracts import build_contracts
from custom_components.finance_dashboard.manager import FinanceDashboardManager
from custom_components.finance_dashboard.manager._questions import QuestionsMixin
from tests.test_contract_restore_api import _put, _store
from tests.test_contracts import TODAY, monthly
from tests.test_questions import NOW, _mgr
from tests.test_refund_api import _Env


def _hass_with(coordinator):
    hass = MagicMock()
    hass.data = {DOMAIN: {"entry": SimpleNamespace(entry_id="e1"), "e1_coordinator": coordinator}}
    return hass


def _coordinator():
    return SimpleNamespace(async_request_refresh=AsyncMock(), async_refresh=AsyncMock())


class _Host(QuestionsMixin):
    """The manager methods a transfer answer and the categorize service run."""

    async_categorize_transactions = FinanceDashboardManager.async_categorize_transactions

    def __init__(self, coordinator, demo=False):
        self._hass = _hass_with(coordinator)
        self._demo_mode = demo
        self._categorizer = object()
        self._transactions: list = []
        self._transfer_overrides: dict = {}
        self.steps: list[str] = []

    def _derive_from_ledger(self, _overrides):
        self.steps.append("derive")

    async def _async_refresh_contract_categories(self):
        self.steps.append("contracts")

    async def async_confirm_transfer_chain(self, chain_id, confirmed):
        self.steps.append("confirm")


@pytest.mark.asyncio
async def test_an_answered_question_pushes_after_the_derive() -> None:
    m, coordinator = _mgr(), _coordinator()
    m._hass = _hass_with(coordinator)
    before = m.derived
    derived_at_push = []
    coordinator.async_request_refresh.side_effect = lambda: derived_at_push.append(m.derived)
    with patch("custom_components.finance_dashboard.manager._questions.dt_util") as du:
        du.now.return_value = NOW
        await m.async_answer_question(
            question_id="the studio", category="leisure", reach="merchant"
        )
    assert derived_at_push == [before + 1]


@pytest.mark.asyncio
async def test_a_failing_push_does_not_fail_the_answer() -> None:
    m, coordinator = _mgr(), _coordinator()
    m._hass = _hass_with(coordinator)
    coordinator.async_request_refresh.side_effect = RuntimeError("boom")
    with patch("custom_components.finance_dashboard.manager._questions.dt_util") as du:
        du.now.return_value = NOW
        out = await m.async_answer_question(
            question_id="the studio", category="leisure", reach="merchant"
        )
    assert out["answered_household"] == 1


@pytest.mark.asyncio
async def test_a_transfer_chain_answer_pushes_the_final_figures() -> None:
    coordinator = _coordinator()
    host = _Host(coordinator)
    coordinator.async_request_refresh.side_effect = lambda: host.steps.append("push")
    request = MagicMock()
    user = SimpleNamespace(is_admin=True)
    request.get.side_effect = lambda k, d=None: user if k == "hass_user" else d
    request.json = AsyncMock(return_value={"chain_id": "chain:x", "confirmed": True})
    view = data_api.FinanceDashboardTransferChainsView()
    view.json = lambda body, status_code=200: body
    with patch.object(data_api, "_get_manager", return_value=host):
        assert (await view.post(request))["success"] is True
    assert host.steps == ["confirm", "derive", "contracts", "push"]


@pytest.mark.asyncio
async def test_the_categorize_service_pushes_but_not_in_demo_mode() -> None:
    coordinator = _coordinator()
    await _Host(coordinator).async_categorize_transactions()
    coordinator.async_request_refresh.assert_awaited_once()
    demo = _coordinator()
    await _Host(demo, demo=True).async_categorize_transactions()
    demo.async_request_refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_refund_writes_push_and_reads_do_not() -> None:
    env = _Env()
    env.manager._request_push = push = AsyncMock()
    assert (await env.one("get", env.refund)).status == 200
    listed = await env.call(refunds_api.FinanceDashboardRefundsView, "get", env.request())
    assert listed.status == 200
    push.assert_not_awaited()

    res = await env.one("put", env.refund, {"expenses": [env.key(env.other)]})
    assert res.status == 200 and push.await_count == 1
    assert (await env.one("delete", env.refund)).status == 200
    assert push.await_count == 2
    assert (await env.one("put", env.refund, {"expenses": ["nope"]})).status == 400
    assert push.await_count == 2  # a refused write changes nothing


@pytest.mark.asyncio
async def test_a_booking_label_pushes_unless_refused() -> None:
    env = _Env()
    env.manager._request_push = push = AsyncMock()
    view = labels_api.FinanceDashboardBookingLabelsView()
    view.json = lambda data, status_code=200: SimpleNamespace(data=data, status=status_code)
    with patch.object(labels_api, "_get_manager", return_value=env.manager):
        res = await view.put(env.request({"labels": ["no such label"]}), env.key(env.other))
        assert res.status in (400, 404)
        push.assert_not_awaited()
        res = await view.put(env.request({"labels": ["refundable"]}), env.key(env.other))
    assert res.status == 200 and res.data["labels_own"] == ["refundable"]
    push.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_contract_edit_pushes_and_the_list_does_not() -> None:
    store, rows, push = _store(), monthly([-10] * 5), AsyncMock()
    (item,) = build_contracts(rows, store, today=TODAY)
    res = await _put(store, rows, item["id"], {"category": "media"}, push=push)
    assert res.status == 200
    push.assert_awaited_once()

    mgr = MagicMock()
    mgr._request_push = listed = AsyncMock()
    mgr._transactions, mgr._accounts = rows, []
    request = MagicMock()
    request.get.side_effect = lambda k, d=None: (
        SimpleNamespace(is_admin=True, name="Anna") if k == "hass_user" else d
    )
    request.app = {"hass": MagicMock()}
    request.query = {}
    view = contracts_api.FinanceDashboardContractsView()
    view.json = lambda data, status_code=200: SimpleNamespace(data=data, status=status_code)
    with (
        patch.object(contracts_api, "_get_manager", return_value=mgr),
        patch.object(contracts_api, "async_get_store", AsyncMock(return_value=store)),
        patch.object(contracts_api, "counted_transactions", lambda txns, _accounts: list(txns)),
        patch.object(contracts_api, "pending_debits", lambda _txns: []),
        patch.object(contracts_api, "build_contracts", partial(build_contracts, today=TODAY)),
    ):
        assert (await view.get(request)).status == 200
    listed.assert_not_awaited()
