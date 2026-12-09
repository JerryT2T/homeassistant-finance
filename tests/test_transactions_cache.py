"""#52: the booking list reads contracts, refunds and totals from the data-version cache.

Every page, every keystroke of the search and the contract sheet's booking
search call ``GET /transactions``. Contract detection and the refund matcher
must run once per data version, not per request; ``sortable=1`` lets the
categoriser read what it can sort in one request.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from custom_components.finance_dashboard import contracts as contracts_mod
from custom_components.finance_dashboard.api import contracts as api_contracts
from custom_components.finance_dashboard.api import data as api_data
from custom_components.finance_dashboard.manager._derived import DerivedMixin
from tests.test_contracts import blank_store
from tests.test_facts_api import _call, _Manager, _request


async def test_sortable_leaves_out_chain_legs_and_movements() -> None:
    view = api_data.FinanceDashboardTransactionsView
    m = _Manager()
    m._txs[0]["_transfer_chain_id"] = "chain:1"
    m._txs[1]["category"] = "transfers"  # money moved between own accounts: not counted
    every = await _call(view, _request(True, {"limit": "500"}), m)
    assert every.data["total"] == 10
    sortable = await _call(view, _request(True, {"limit": "500", "sortable": "1"}), m)
    assert sortable.data["total"] == 8
    rows = sortable.data["transactions"]
    assert all(r["counted"] and "transfer_chain_id" not in r for r in rows)


class _CachedManager(_Manager, DerivedMixin):
    """The facts-panel fake with the manager's cache: counts the expensive passes."""

    def __init__(self):
        super().__init__()
        self._hass = SimpleNamespace(data={})
        self._demo_mode = False
        self.analysed = 0

    @property
    def _transactions(self):
        return self._txs

    def remember_contract_categories(self, _contracts):
        return None

    def get_refund_analysis(self):
        def build():
            self.analysed += 1
            return {"allocations": {}, "proposals": [], "confidence": {}}

        return self._derived("refunds", build)


async def test_a_second_page_reruns_no_detection_and_no_refund_matching() -> None:
    view = api_data.FinanceDashboardTransactionsView
    m = _CachedManager()
    store = blank_store()
    store.structure = None
    builds = []

    def fake_build(*_a, **_k):
        builds.append(1)
        return []

    labels = SimpleNamespace(bookings={})
    with (
        patch.object(contracts_mod, "async_get_store", AsyncMock(return_value=store)),
        patch.object(api_contracts, "async_get_store", AsyncMock(return_value=store)),
        patch.object(contracts_mod, "build_contracts", fake_build),
        patch(
            "custom_components.finance_dashboard.labels.async_get_label_store",
            AsyncMock(return_value=labels),
        ),
        patch(
            "custom_components.finance_dashboard.api.refunds.load_refund_inputs",
            AsyncMock(return_value=None),
        ),
    ):
        store.async_save_if_changed = AsyncMock()
        first = await _call(view, _request(True, {"limit": "3"}), m)
        second = await _call(view, _request(True, {"limit": "3", "offset": "3", "q": "rewe"}), m)
        assert len(builds) == 1 and m.analysed == 1
        again = await _call(view, _request(True, {"limit": "3"}), m)
        assert again.data["totals"] == first.data["totals"]
        assert second.data["total"] == 5

        m._derive_version = 1  # a re-derive: the next page builds afresh
        await _call(view, _request(True, {"limit": "3"}), m)
        assert len(builds) == 2 and m.analysed == 2
    assert m.live_calls == 0


def test_list_totals_from_cached_lines_match_a_fresh_count() -> None:
    from tests.test_numbers_overhaul import ACCOUNTS, tx

    rows = [tx("a1", -30, 3, "Shop", cat="groceries"), tx("a1", -20, 4, "Shop", cat="groceries")]
    lines = api_data._netted_lines(rows, ACCOUNTS)
    assert api_data._list_totals(rows, rows[:1], ACCOUNTS, lines=lines) == api_data._list_totals(
        rows, rows[:1], ACCOUNTS
    ) == {"income": 0.0, "expenses": 30.0}
