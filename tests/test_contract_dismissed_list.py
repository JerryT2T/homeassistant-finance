"""#158: series answered "Kein Vertrag" stay listable, so they can be restored after the toast."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.finance_dashboard.api import contracts as api
from custom_components.finance_dashboard.contracts import build_contracts
from tests.test_contract_cancel import blank_store, monthly

TODAY = date(2026, 6, 15)


def _dismiss(store, rows) -> str:
    (item,) = build_contracts(rows, store, today=TODAY)
    c = store.get(item["id"])
    c.apply({"review": "not_contract"})
    store.contracts[item["id"]] = c
    return item["id"]


def test_dismissed_series_are_collected_with_name_and_monthly_amount() -> None:
    store = blank_store()
    rows = monthly(6)
    sid = _dismiss(store, rows)
    dismissed: list[dict] = []
    assert build_contracts(rows, store, today=TODAY, dismissed=dismissed) == []
    (d,) = dismissed
    assert d["id"] == sid
    assert d["display_name"]
    assert d["monthly_equivalent"] == pytest.approx(30.0)
    # the restore list carries no payment history
    assert "amounts" not in d and "remittance" not in d


def test_restored_series_leaves_the_dismissed_list() -> None:
    store = blank_store()
    rows = monthly(6)
    sid = _dismiss(store, rows)
    store.contracts[sid].apply({"review": None})
    dismissed: list[dict] = []
    (back,) = build_contracts(rows, store, today=TODAY, dismissed=dismissed)
    assert back["id"] == sid
    assert dismissed == []


def test_without_a_list_nothing_is_collected() -> None:
    store = blank_store()
    rows = monthly(6)
    _dismiss(store, rows)
    assert build_contracts(rows, store, today=TODAY) == []


def _request(*, admin: bool, include: str | None) -> MagicMock:
    user = SimpleNamespace(is_admin=admin, name="Anna")
    request = MagicMock()
    request.get.side_effect = lambda key, default=None: user if key == "hass_user" else default
    request.app = {"hass": MagicMock()}
    request.query = {"include": include} if include else {}
    return request


async def _get(request: MagicMock) -> tuple[dict, list]:
    seen: list = []

    async def fake_contracts_for(_request, _manager, dismissed=None):
        seen.append(dismissed)
        if dismissed is not None:
            dismissed.append({"id": "b", "display_name": "beta", "monthly_equivalent": 5.0})
            dismissed.append({"id": "a", "display_name": "Alpha", "monthly_equivalent": 9.0})
        return None, []

    mgr = MagicMock()
    mgr.persons = [{"name": "Anna"}]
    mgr.resolve_person = lambda user: user.name if user else None
    view = api.FinanceDashboardContractsView()
    view.json = lambda data, status_code=200: SimpleNamespace(data=data, status=status_code)
    with (
        patch.object(api, "_get_manager", return_value=mgr),
        patch.object(api, "_contracts_for", AsyncMock(side_effect=fake_contracts_for)),
    ):
        resp = await view.get(request)
    assert resp.status == 200
    return resp.data, seen


@pytest.mark.asyncio
async def test_admin_gets_the_dismissed_series_on_request_sorted_by_name() -> None:
    data, _seen = await _get(_request(admin=True, include="dismissed"))
    assert [d["id"] for d in data["dismissed"]] == ["a", "b"]


@pytest.mark.asyncio
async def test_plain_get_has_no_dismissed_block() -> None:
    data, seen = await _get(_request(admin=True, include=None))
    assert "dismissed" not in data
    assert seen == [None]


@pytest.mark.asyncio
async def test_member_never_gets_the_dismissed_block() -> None:
    data, seen = await _get(_request(admin=False, include="dismissed"))
    assert "dismissed" not in data
    assert seen == [None]
