"""R8 — Corrupt storage file must not crash async_initialize.

Simulates a JSONDecodeError from the storage layer and verifies the
manager starts cleanly with empty state and raises a repair issue.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_mock_hass() -> MagicMock:
    hass = MagicMock()
    hass.data = {}
    return hass


def _make_mock_entry() -> MagicMock:
    entry = MagicMock()
    entry.data = {"accounts": []}
    entry.options = {}
    return entry


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_corrupt_storage_does_not_raise() -> None:
    """async_initialize must complete without raising when storage is corrupt."""
    from custom_components.finance_dashboard.data_store import Ledger
    from custom_components.finance_dashboard.manager import FinanceDashboardManager
    from tests.fakes import FakeEncryptedStore, FakeStore

    hass = _make_mock_hass()
    entry = _make_mock_entry()

    # Mock CredentialManager and TransactionCategorizer so we don't need HA;
    # plan and merchant memory read fine, only the transaction cache is corrupt
    with (
        patch(
            "custom_components.finance_dashboard.credential_manager.CredentialManager"
        ) as MockCred,
        patch(
            "custom_components.finance_dashboard.categorizer.TransactionCategorizer"
        ) as MockCat,
        patch("custom_components.finance_dashboard.merchants.Store", FakeStore),
    ):
        mock_cred_inst = AsyncMock()
        MockCred.return_value = mock_cred_inst
        MockCat.return_value = MagicMock()

        mgr = FinanceDashboardManager(hass, entry)
        mgr._plan_store._store = FakeStore()
        mgr._ledger = Ledger(FakeEncryptedStore())

        # Inject corrupt storage — Store.async_load raises JSONDecodeError
        mgr._transaction_store = AsyncMock()
        mgr._transaction_store.async_load.side_effect = json.JSONDecodeError(
            "Expecting value", "", 0
        )

        # Patch repair issue creation so it doesn't call real HA helpers
        with patch.object(mgr, "_raise_storage_corrupt_issue") as mock_repair:
            # Must NOT raise
            await mgr.async_initialize()

        # Manager must start with empty state
        assert mgr._transactions == [], (
            "Expected empty transactions after corrupt storage"
        )
        assert mgr._tx_by_account == {}, (
            "Expected empty tx_by_account after corrupt storage"
        )

        # Repair issue must have been raised
        mock_repair.assert_called_once()
        call_args = mock_repair.call_args
        assert call_args is not None
        # First arg is storage_key, second is error_class
        error_class_arg = call_args[0][1] if call_args[0] else call_args[1].get("error_class", "")
        assert error_class_arg == "JSONDecodeError", (
            f"Expected error_class='JSONDecodeError', got '{error_class_arg}'"
        )


@pytest.mark.asyncio
async def test_valid_storage_loads_normally() -> None:
    """async_initialize with valid storage must populate transactions."""
    from custom_components.finance_dashboard.data_store import Ledger
    from custom_components.finance_dashboard.manager import FinanceDashboardManager
    from tests.fakes import FakeEncryptedStore

    hass = _make_mock_hass()
    entry = _make_mock_entry()

    valid_cache = {
        "tx_by_account": {
            "acc1": [
                {
                    "transactionId": "t1",
                    "_account_id": "acc1",
                    "bookingDate": "2024-01-01",
                }
            ]
        },
        "balances": {},
        "last_refresh": "2024-01-01T12:00:00",
        "last_refresh_stats": {},
    }

    with (
        patch(
            "custom_components.finance_dashboard.credential_manager.CredentialManager"
        ) as MockCred,
        patch(
            "custom_components.finance_dashboard.categorizer.TransactionCategorizer"
        ) as MockCat,
    ):
        MockCred.return_value = AsyncMock()
        MockCat.return_value = MagicMock()

        mgr = FinanceDashboardManager(hass, entry)
        mgr._ledger = Ledger(FakeEncryptedStore())
        mgr._transaction_store = AsyncMock()
        mgr._transaction_store.async_load.return_value = valid_cache

        await mgr.async_initialize()

    assert len(mgr._transactions) == 1
    assert mgr._transactions[0]["transactionId"] == "t1"
    assert "acc1" in mgr._tx_by_account


# ---------------------------------------------------------------------------
# A store that could not be read is kept: saves are refused, never an
# empty state written over the user's file.
# ---------------------------------------------------------------------------


class _UnreadableStore:
    """Store whose file cannot be read (OS error / newer on-disk version)."""

    def __init__(self, *args, **kwargs):
        self.saved = []

    async def async_load(self):
        raise OSError("read failed")

    async def async_save(self, data):
        self.saved.append(data)


@pytest.mark.asyncio
async def test_unreadable_budget_plan_is_never_overwritten() -> None:
    from custom_components.finance_dashboard.budget_plan import BudgetPlan, BudgetPlanStore
    from custom_components.finance_dashboard.storage_guard import StorageReadOnlyError

    store = BudgetPlanStore.__new__(BudgetPlanStore)
    store._store = _UnreadableStore()
    store._plan = None
    store.writable, store.load_error = True, None

    plan = await store.async_load()
    assert plan.is_empty() and store.writable is False and store.load_error == "OSError"
    with pytest.raises(StorageReadOnlyError) as err:
        await store.async_save(BudgetPlan())
    assert err.value.translation_key == "storage_read_only"
    assert store._store.saved == []


@pytest.mark.asyncio
async def test_unreadable_merchant_memory_refuses_every_save() -> None:
    from custom_components.finance_dashboard.merchants import MerchantMemory
    from custom_components.finance_dashboard.storage_guard import StorageReadOnlyError

    raw = _UnreadableStore()
    mem = MerchantMemory(store=raw)
    with pytest.raises(OSError):
        await mem.async_load()
    assert mem.writable is False
    mem.learn_merchant("rewe", "groceries")
    with pytest.raises(StorageReadOnlyError):
        await mem.async_save()
    assert raw.saved == []


@pytest.mark.asyncio
async def test_unreadable_stores_raise_a_repair_and_answers_are_not_saved() -> None:
    """Startup keeps both files and raises the read-only repair; an answer is refused."""
    from custom_components.finance_dashboard.const import STORAGE_KEY_BUDGET_PLAN
    from custom_components.finance_dashboard.data_store import Ledger
    from custom_components.finance_dashboard.manager import FinanceDashboardManager
    from custom_components.finance_dashboard.merchants import STORAGE_KEY_MERCHANTS
    from custom_components.finance_dashboard.storage_guard import StorageReadOnlyError
    from tests.fakes import FakeEncryptedStore, FakeStore

    stores: list[_UnreadableStore] = []

    def _memory_store(*args, **kwargs):
        stores.append(_UnreadableStore())
        return stores[-1]

    with (
        patch(
            "custom_components.finance_dashboard.credential_manager.CredentialManager"
        ) as MockCred,
        patch(
            "custom_components.finance_dashboard.categorizer.TransactionCategorizer"
        ) as MockCat,
        patch("custom_components.finance_dashboard.merchants.Store", _memory_store),
    ):
        MockCred.return_value = AsyncMock()
        MockCat.return_value = MagicMock()
        mgr = FinanceDashboardManager(_make_mock_hass(), _make_mock_entry())
        plan_raw = _UnreadableStore()
        mgr._plan_store._store = plan_raw
        mgr._ledger = Ledger(FakeEncryptedStore())
        mgr._transaction_store = FakeStore()
        with patch.object(mgr, "_raise_storage_corrupt_issue") as mock_repair:
            await mgr.async_initialize()

    raised = {c.args[0]: c.kwargs.get("translation_key") for c in mock_repair.call_args_list}
    assert raised[STORAGE_KEY_MERCHANTS] == "storage_read_only"
    assert raised[STORAGE_KEY_BUDGET_PLAN] == "storage_read_only"
    assert mgr._memory.writable is False and mgr._plan_store.writable is False

    mgr._transactions = [
        {"_ledger_id": "L1", "_account_key": "k", "creditorName": "Kiosk", "category": "other"}
    ]
    with pytest.raises(StorageReadOnlyError):
        await mgr.async_answer_question(
            question_id="kiosk", category="food", reach="merchant", user_id="u1"
        )
    with pytest.raises(StorageReadOnlyError):
        await mgr._plan_store.async_save(mgr._plan_store.plan)
    assert plan_raw.saved == [] and all(not s.saved for s in stores)
