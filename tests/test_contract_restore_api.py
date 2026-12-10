"""#158 through the API: PUT {review: null} restores a series answered "Kein Vertrag".

The restore list and the short undo toast both send this request. A dismissed
series is not in the contract list, so the PUT must still know it; and a
restored candidate goes back to "Prüfen" instead of becoming a contract.
"""

from __future__ import annotations

from datetime import date
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.finance_dashboard.api import contracts as api
from custom_components.finance_dashboard.contracts import build_contracts
from tests.test_contracts import TODAY, blank_store, monthly


def _cafe():
    return monthly(
        [-12.4, -13.1, -11.8], name="Cafe Bohne", start=date(2026, 3, 10), category="leisure",
        remittanceInformationUnstructured="VISA Debitkarte",
    )


def _store():
    store = blank_store()
    store.structure = SimpleNamespace(
        merges={}, splits=None, assignments=None, async_save=AsyncMock()
    )
    store.async_save = AsyncMock()
    return store


def _request(body: dict) -> MagicMock:
    user = SimpleNamespace(is_admin=True, name="Anna")
    request = MagicMock()
    request.get.side_effect = lambda key, default=None: user if key == "hass_user" else default
    request.app = {"hass": MagicMock()}
    request.json = AsyncMock(return_value=body)
    return request


async def _put(store, rows, series_id: str, body: dict, plan=None, *, push=None) -> SimpleNamespace:
    mgr = MagicMock()
    mgr._request_push = push or AsyncMock()
    if plan is not None:
        mgr.budget_plan = plan
    mgr._transactions = rows
    mgr._accounts = []
    view = api.FinanceDashboardContractView()
    view.json = lambda data, status_code=200: SimpleNamespace(data=data, status=status_code)
    with (
        patch.object(api, "_get_manager", return_value=mgr),
        patch.object(api, "async_get_store", AsyncMock(return_value=store)),
        patch.object(api, "counted_transactions", lambda txns, _accounts: list(txns)),
        patch.object(api, "pending_debits", lambda _txns: []),
        patch.object(api, "build_contracts", partial(build_contracts, today=TODAY)),
    ):
        return await view.put(_request(body), series_id)


@pytest.mark.asyncio
async def test_dismissed_candidate_is_restored_to_the_review_list() -> None:
    store, rows = _store(), _cafe()
    (cand,) = build_contracts(rows, store, today=TODAY)
    assert cand["candidate"]
    sid = cand["id"]

    gone = await _put(store, rows, sid, {"review": "not_contract"})
    assert gone.status == 200 and gone.data == {"id": sid, "dismissed": True}

    back = await _put(store, rows, sid, {"review": None})
    assert back.status == 200
    assert back.data["id"] == sid
    # still a question, not a confirmed contract: it stays out of the totals
    assert back.data["candidate"] is True
    assert sid not in store.contracts


@pytest.mark.asyncio
async def test_dismissed_contract_is_restored_into_the_list() -> None:
    store, rows = _store(), monthly([-10] * 5)
    (item,) = build_contracts(rows, store, today=TODAY)
    assert not item["candidate"]
    sid = item["id"]
    await _put(store, rows, sid, {"category": "media"})
    await _put(store, rows, sid, {"review": "not_contract"})

    back = await _put(store, rows, sid, {"review": None})
    assert back.status == 200
    assert back.data["id"] == sid and not back.data["candidate"]
    # the user's other edits survive the round trip
    assert store.contracts[sid].category == "media"


@pytest.mark.asyncio
async def test_unknown_series_is_still_rejected() -> None:
    store, rows = _store(), _cafe()
    resp = await _put(store, rows, "s_nope", {"review": None})
    assert resp.status == 404
    assert resp.data == {"error": "unknown_series"}
