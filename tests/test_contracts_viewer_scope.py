"""#160: GET /contracts scopes the viewer block and the list to what a member may see.

An admin gets every contract and every household person name (for the "Ich" /
"Partner" owner filters). A member gets only shared contracts plus their own,
reduced to aggregates, and the viewer block names only themselves.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.finance_dashboard.api import contracts as api


def _item(cid: str, owner: str) -> dict:
    return {
        "id": cid, "creditor": cid, "display_name": cid, "interval": "monthly", "status": "active",
        "category": "other", "kind": "contract", "owner": owner, "annual_cost": 120.0,
        "annual_total": 120.0, "monthly_total": 10.0, "monthly_equivalent": 10.0, "next_expected": None, "last_seen": None,
        "pending_since": None, "next_deadline": None, "effective_end": None,
        "days_until_deadline": None, "notice_due_soon": False,
        "special_termination_available": False, "labels": [],
        "amounts": [-10.0, -10.0], "remittance": ["purpose text"], "contract": {},
    }


CONTRACTS = [_item("shared-1", "shared"), _item("anna-1", "Anna"), _item("ben-1", "Ben")]


def _request(*, admin: bool, name: str) -> MagicMock:
    user = SimpleNamespace(is_admin=admin, name=name)
    request = MagicMock()
    request.get.side_effect = lambda key, default=None: user if key == "hass_user" else default
    request.app = {"hass": MagicMock()}
    return request


def _manager() -> MagicMock:
    mgr = MagicMock()
    mgr.persons = [{"name": "Anna"}, {"name": "Ben"}]
    mgr.resolve_person = lambda user: user.name if user else None
    return mgr


async def _get(request: MagicMock) -> dict:
    view = api.FinanceDashboardContractsView()
    view.json = lambda data, status_code=200: SimpleNamespace(data=data, status=status_code)
    with (
        patch.object(api, "_get_manager", return_value=_manager()),
        patch.object(api, "_contracts_for", AsyncMock(return_value=(None, CONTRACTS))),
    ):
        resp = await view.get(request)
    assert resp.status == 200
    return resp.data


@pytest.mark.asyncio
async def test_admin_sees_all_contracts_and_all_persons() -> None:
    data = await _get(_request(admin=True, name="Anna"))
    assert {c["id"] for c in data["contracts"]} == {"shared-1", "anna-1", "ben-1"}
    assert data["viewer"] == {"me": "Anna", "persons": ["Anna", "Ben"]}


@pytest.mark.asyncio
async def test_member_gets_only_own_and_shared_and_only_themselves_as_viewer() -> None:
    data = await _get(_request(admin=False, name="Ben"))
    assert {c["id"] for c in data["contracts"]} == {"shared-1", "ben-1"}
    # no other household member's name leaks through the viewer block
    assert data["viewer"] == {"me": "Ben", "persons": ["Ben"]}
    assert "Anna" not in repr(data)
    for c in data["contracts"]:
        # aggregate view: no payment history, no purpose text, no contract terms
        assert "amounts" not in c and "remittance" not in c and "contract" not in c


@pytest.mark.asyncio
async def test_member_without_person_gets_an_empty_viewer() -> None:
    request = _request(admin=False, name="Guest")
    mgr = _manager()
    mgr.resolve_person = lambda user: None
    view = api.FinanceDashboardContractsView()
    view.json = lambda data, status_code=200: SimpleNamespace(data=data, status=status_code)
    with (
        patch.object(api, "_get_manager", return_value=mgr),
        patch.object(api, "_contracts_for", AsyncMock(return_value=(None, CONTRACTS))),
    ):
        resp = await view.get(request)
    assert resp.data["viewer"] == {"me": None, "persons": []}
    assert {c["id"] for c in resp.data["contracts"]} == {"shared-1"}
