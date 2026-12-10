"""Sensor platform for Finance.

Entities (all read the shared coordinator / manager cache — never the bank):

* per account: balance, available balance (only if the bank reports one),
  last update (diagnostic, disabled by default)
* per bank: consent valid until, consent state, fetch budget used today,
  blocked until, last error (the last four diagnostic; budget used and
  blocked until disabled by default — the panel shows both)
* main device: total balance (optional) and the monthly summary

Monetary units: an account sensor uses its account's currency; the aggregates
use the one currency the accounts share (else the Home Assistant currency), and
the total never adds two currencies.
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any, ClassVar

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .account_identity import (
    AVAILABLE_BALANCE_UNIQUE_ID_SUFFIX,
    LAST_UPDATE_UNIQUE_ID_SUFFIX,
    account_key,
    balance_unique_id,
    total_balance_unique_id,
)
from .balances import amount_of, pick_available, pick_balance
from .const import BANK_ERROR_OPTIONS, CONSENT_STATES, DOMAIN
from .coordinator import FinanceDashboardCoordinator
from .entity import (
    FinanceMainEntity,
    account_device_info,
    async_bank_layout,
    bank_device_info,
    home_currency,
    register_bank_device,
)
from .freshness import public_refresh_stats
from .iban_mask import mask_iban
from .runtime import get_runtime
from .tx_dates import parse_utc

_LOGGER = logging.getLogger(__name__)

# Cache-only platform: no entity ever talks to the bank.
PARALLEL_UPDATES = 0


def classify_error(error: str | None) -> str:
    """Map the budget's class-level error text onto a translatable code."""
    if not error:
        return "none"
    text = str(error)
    if text in ("consent_expired", "rate_limited"):
        return text
    if text in ("http_401", "http_403"):
        return "unauthorized"
    if text.startswith("http_5"):
        return "server_error"
    lowered = text.lower()
    if any(m in lowered for m in ("timeout", "connect", "client", "network", "dns")):
        return "network"
    return "other"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Finance sensors from a config entry."""
    runtime = get_runtime(entry)
    coordinator: FinanceDashboardCoordinator = runtime.coordinator
    manager = runtime.manager
    layout = await async_bank_layout(manager, entry)

    # Banks first: an account device links to its bank's device.
    known_available: set[str] = set()
    pending_available: list[tuple[Any, dict[str, Any], str, str | None]] = []

    for bank in layout:
        device_id = register_bank_device(hass, entry, bank)
        entities: list[SensorEntity] = [
            BankConsentValidUntilSensor(coordinator, bank.bank_id, bank.title),
            BankConsentStateSensor(coordinator, bank.bank_id, bank.title),
            BankBudgetUsedSensor(coordinator, bank.bank_id, bank.title),
            BankBlockedUntilSensor(coordinator, bank.bank_id, bank.title),
            BankLastErrorSensor(coordinator, bank.bank_id, bank.title),
        ]
        for account in bank.accounts:
            entities.append(
                AccountBalanceSensor(
                    coordinator, entry, account, bank.bank_id, bank.title, device_id
                )
            )
            entities.append(
                AccountLastUpdateSensor(
                    coordinator, account, bank.bank_id, bank.title, device_id
                )
            )
            if _provides_available(coordinator, account):
                known_available.add(account_key(account))
                entities.append(
                    AccountAvailableBalanceSensor(
                        coordinator, account, bank.bank_id, bank.title, device_id
                    )
                )
            else:
                pending_available.append((bank, account, bank.title, device_id))
        _add(async_add_entities, entities, bank.subentry_id)

    main: list[SensorEntity] = []
    if entry.options.get("enable_total_balance_sensor", False):
        accounts = [a for bank in layout for a in bank.accounts]
        main.append(TotalBalanceSensor(coordinator, entry, accounts))
    main.append(
        MonthlySummarySensor(
            coordinator, entry, [a for bank in layout for a in bank.accounts]
        )
    )
    async_add_entities(main, update_before_add=False)

    if pending_available:
        # A bank may only reveal an available balance on a later fetch.
        def _add_when_reported() -> None:
            for item in list(pending_available):
                bank, account, title, via_id = item
                key = account_key(account)
                if key in known_available or not _provides_available(coordinator, account):
                    continue
                known_available.add(key)
                pending_available.remove(item)
                _add(
                    async_add_entities,
                    [
                        AccountAvailableBalanceSensor(
                            coordinator, account, bank.bank_id, title, via_id
                        )
                    ],
                    bank.subentry_id,
                )

        entry.async_on_unload(coordinator.async_add_listener(_add_when_reported))


def _add(async_add_entities: AddEntitiesCallback, entities: list, subentry_id: str | None) -> None:
    if subentry_id:
        async_add_entities(entities, update_before_add=False, config_subentry_id=subentry_id)
    else:
        async_add_entities(entities, update_before_add=False)


def _raw_balances(
    coordinator: FinanceDashboardCoordinator, account_uid: str
) -> list[dict[str, Any]]:
    if not coordinator.data:
        return []
    return (coordinator.data.get("balances", {}).get(account_uid) or {}).get("balances", [])


def _shows_demo(coordinator: FinanceDashboardCoordinator) -> bool:
    """Whether the figures are demo mode's inventions.

    A main-device sensor is the real entity: a demo figure as its state would
    stay in the recorder history and the long-term statistics for good. The
    snapshot counts too: right after switching off, the manager is real again
    while the snapshot still holds demo figures.
    """
    if getattr(coordinator.manager, "demo_mode", False) is True:
        return True
    status = (coordinator.data or {}).get("refresh_status") or {}
    return status.get("demo_mode") is True


def _provides_available(coordinator: FinanceDashboardCoordinator, account: dict[str, Any]) -> bool:
    return pick_available(_raw_balances(coordinator, account["id"])) is not None


# ---------------------------------------------------------------------------
# Account sensors
# ---------------------------------------------------------------------------


class _AccountEntity(CoordinatorEntity[FinanceDashboardCoordinator], SensorEntity):
    """Base for entities on an account device."""

    _attr_has_entity_name = True
    _suffix = ""

    def __init__(
        self,
        coordinator: FinanceDashboardCoordinator,
        account: dict[str, Any],
        bank_id: str | None,
        bank_title: str,
        bank_device_id: str | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._account = account
        self._account_id = account["id"]
        self._key = account_key(account)
        self._attr_device_info = account_device_info(
            account, bank_id, bank_title, bank_device_id
        )
        self._attr_unique_id = f"{DOMAIN}_{self._key}{self._suffix}"
        self._currency = account.get("currency", "EUR")

    def _balances(self) -> list[dict[str, Any]]:
        return _raw_balances(self.coordinator, self._account_id)


class AccountBalanceSensor(_AccountEntity):
    """Booked balance of one account (ISO currency, TOTAL state class)."""

    # Names and user ids: readable as attributes, but not for the database.
    _unrecorded_attributes = frozenset({"person", "ha_users"})
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = SensorStateClass.TOTAL
    _attr_translation_key = "balance"
    _attr_suggested_display_precision = 2

    def __init__(
        self,
        coordinator: FinanceDashboardCoordinator,
        entry: ConfigEntry,
        account: dict[str, Any],
        bank_id: str | None = None,
        bank_title: str = "",
        bank_device_id: str | None = None,
    ) -> None:
        super().__init__(coordinator, account, bank_id, bank_title, bank_device_id)
        self._entry = entry
        # Identity is the account, not the Enable Banking session uid — the
        # uid changes on every re-link and used to spawn duplicate entities.
        self._attr_unique_id = balance_unique_id(DOMAIN, account)
        self._attr_native_unit_of_measurement = self._currency

        self._base_attrs = {
            "iban_masked": mask_iban(account.get("iban")),
            "institution": account.get("institution", ""),
            "account_type": account.get("type", "personal"),
            "person": account.get("person", ""),
            # Entries are user ids since 0.19 and {id, name} dicts before;
            # a crash here takes the whole sensor platform down.
            "ha_users": [
                str(u.get("name", "")) if isinstance(u, dict) else str(u)
                for u in account.get("ha_users") or []
            ],
            "custom_name": account.get("custom_name", ""),
            "currency": self._currency,
        }
        logo = account.get("logo", "")
        if logo:
            self._attr_entity_picture = logo

    @property
    def available(self) -> bool:
        return super().available and pick_balance(self._balances()) is not None

    @property
    def native_value(self) -> float | None:
        return amount_of(pick_balance(self._balances()))

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = dict(self._base_attrs)
        balance = pick_balance(self._balances())
        if balance:
            attrs["balance_type"] = balance.get("balanceType", "unknown")
            attrs["reference_date"] = balance.get("referenceDate", "")
        return attrs

    @staticmethod
    def _pick_balance(balances: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Kept for callers/tests; see :func:`balances.pick_balance`."""
        return pick_balance(balances)


class AccountAvailableBalanceSensor(_AccountEntity):
    """Available balance — only exists for banks that report one."""

    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = SensorStateClass.TOTAL
    _attr_translation_key = "available_balance"
    _attr_suggested_display_precision = 2
    _suffix = AVAILABLE_BALANCE_UNIQUE_ID_SUFFIX

    def __init__(
        self, coordinator, account, bank_id=None, bank_title="", bank_device_id=None
    ) -> None:
        super().__init__(coordinator, account, bank_id, bank_title, bank_device_id)
        self._attr_native_unit_of_measurement = self._currency

    @property
    def available(self) -> bool:
        return super().available and pick_available(self._balances()) is not None

    @property
    def native_value(self) -> float | None:
        return amount_of(pick_available(self._balances()))


class AccountLastUpdateSensor(_AccountEntity):
    """When the bank last delivered a balance for this account."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_translation_key = "last_update"
    _suffix = LAST_UPDATE_UNIQUE_ID_SUFFIX

    @property
    def _latest(self) -> datetime | None:
        manager = self.coordinator.manager
        points = manager.get_balance_history(self._key)
        stamps = [d for d in (parse_utc(p.get("at")) for p in points) if d]
        return max(stamps) if stamps else None

    @property
    def available(self) -> bool:
        return super().available and self._latest is not None

    @property
    def native_value(self) -> datetime | None:
        return self._latest


# ---------------------------------------------------------------------------
# Bank sensors
# ---------------------------------------------------------------------------


class _BankEntity(CoordinatorEntity[FinanceDashboardCoordinator], SensorEntity):
    """Base for entities on a bank device."""

    _attr_has_entity_name = True
    _suffix = ""

    def __init__(self, coordinator: FinanceDashboardCoordinator, bank_id: str, title: str) -> None:
        super().__init__(coordinator)
        self._bank_id = bank_id
        self._attr_device_info = bank_device_info(bank_id, title)
        self._attr_unique_id = f"{DOMAIN}_bank_{bank_id}{self._suffix}"

    def _status(self) -> dict[str, Any] | None:
        for status in self.coordinator.manager.get_bank_status():
            if status.get("bank_id") == self._bank_id:
                return status
        return None

    @property
    def available(self) -> bool:
        return super().available and self._status() is not None


class BankConsentValidUntilSensor(_BankEntity):
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_translation_key = "consent_valid_until"
    _suffix = "_consent_valid_until"

    @property
    def available(self) -> bool:
        return super().available and self.native_value is not None

    @property
    def native_value(self) -> datetime | None:
        status = self._status()
        return parse_utc(status.get("consent_valid_until")) if status else None


class BankConsentStateSensor(_BankEntity):
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options: ClassVar[list[str]] = list(CONSENT_STATES)
    _attr_translation_key = "consent_state"
    _suffix = "_consent_state"

    @property
    def native_value(self) -> str | None:
        status = self._status()
        state = status.get("consent_state") if status else None
        return state if state in CONSENT_STATES else None


class BankBudgetUsedSensor(_BankEntity):
    """Background fetches spent today (the bank allows 4)."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_translation_key = "budget_used"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _suffix = "_budget_used"

    @property
    def native_value(self) -> int | None:
        status = self._status()
        return status.get("budget_used_today") if status else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        status = self._status() or {}
        return {"limit": status.get("budget_limit")}


class BankBlockedUntilSensor(_BankEntity):
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_translation_key = "blocked_until"
    _suffix = "_blocked_until"

    @property
    def native_value(self) -> datetime | None:
        status = self._status()
        return parse_utc(status.get("blocked_until")) if status else None


class BankLastErrorSensor(_BankEntity):
    """Class of the last failure, translated; never a bank payload."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options: ClassVar[list[str]] = list(BANK_ERROR_OPTIONS)
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "last_error"
    _suffix = "_last_error"

    @property
    def native_value(self) -> str | None:
        status = self._status()
        return classify_error(status.get("last_error")) if status else None


# ---------------------------------------------------------------------------
# Main-device sensors
# ---------------------------------------------------------------------------


class TotalBalanceSensor(FinanceMainEntity, SensorEntity):
    """Aggregated balance across the linked accounts, in one currency only.

    If every account reports in the same currency, that is the unit. With
    mixed currencies only the accounts in the Home Assistant currency are
    added up; the others are listed in ``excluded_accounts``. Two currencies
    are never added together. In demo mode it is unavailable.
    """

    # The balances per account stay out of the database.
    _unrecorded_attributes = frozenset({"accounts", "excluded_accounts"})
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = SensorStateClass.TOTAL
    _attr_translation_key = "total_balance"

    def __init__(
        self,
        coordinator: FinanceDashboardCoordinator,
        entry: ConfigEntry,
        accounts: list[dict[str, Any]],
    ) -> None:
        super().__init__(coordinator, entry)
        self._accounts = accounts
        self._attr_unique_id = total_balance_unique_id(DOMAIN)
        self._attr_suggested_display_precision = 2

    def _items(self) -> list[tuple[str, float, str | None]]:
        """``(label, balance, currency)`` per account that reports one.

        A list, not a dict keyed by the masked IBAN: cards and PayPal have no
        IBAN, and two IBANs can share their last four digits. Keyed by label,
        all but one of them silently dropped out of the total.
        """
        out: list[tuple[str, float, str | None]] = []
        if _shows_demo(self.coordinator):
            return out
        for account in self._accounts:
            balance = pick_balance(_raw_balances(self.coordinator, account["id"]))
            amount = amount_of(balance)
            if amount is None:
                continue
            label = mask_iban(
                account.get("iban"),
                str(account.get("custom_name") or account.get("name") or "?"),
            )
            currency = account.get("currency") or (
                (balance or {}).get("balanceAmount") or {}
            ).get("currency")
            out.append((label, amount, str(currency).upper() if currency else None))
        return out

    def _split(self) -> tuple[str, list[tuple[str, float]], list[tuple[str, str]]]:
        """``(unit, included (label, amount), excluded (label, currency))``.

        An account without a currency counts as the unit's currency.
        """
        items = self._items()
        known = {cur for _, _, cur in items if cur}
        unit = next(iter(known)) if len(known) == 1 else home_currency(self.hass)
        included = [(label, amount) for label, amount, cur in items if cur in (None, unit)]
        excluded = [(label, str(cur)) for label, _, cur in items if cur not in (None, unit)]
        return unit, included, excluded

    @staticmethod
    def _unique_labels(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        """Label -> value; a repeated label gets a suffix."""
        out: dict[str, Any] = {}
        for label, value in pairs:
            key, n = label, 2
            while key in out:
                key, n = f"{label} ({n})", n + 1
            out[key] = value
        return out

    def _amounts(self) -> dict[str, float]:
        """Per-account balances that are part of the total."""
        return self._unique_labels(self._split()[1])

    @property
    def native_unit_of_measurement(self) -> str:
        return self._split()[0]

    @property
    def available(self) -> bool:
        return super().available and bool(self._items())

    @property
    def native_value(self) -> float | None:
        included = self._split()[1]
        return sum(amount for _, amount in included) if included else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        _, included, excluded = self._split()
        attrs: dict[str, Any] = {
            "accounts": self._unique_labels(included),
            "account_count": len(self._accounts),
        }
        if excluded:
            attrs["excluded_accounts"] = self._unique_labels(excluded)
        return attrs


class MonthlySummarySensor(FinanceMainEntity, SensorEntity):
    """Monthly spending summary with category breakdown."""

    _attr_translation_key = "monthly_summary"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_state_class = SensorStateClass.TOTAL
    # State attributes are readable by every HA user and the recorder stores
    # them in plain text, outside the Fernet boundary: aggregates only, and the
    # per-category breakdown and refresh stats are not written to the database.
    _unrecorded_attributes = frozenset({"categories", "last_refresh_stats"})

    def __init__(
        self,
        coordinator: FinanceDashboardCoordinator,
        entry: ConfigEntry,
        accounts: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(coordinator, entry)
        self._accounts = accounts or []
        self._attr_unique_id = f"{DOMAIN}_monthly_summary"
        self._attr_suggested_display_precision = 2

    @property
    def native_unit_of_measurement(self) -> str:
        """The accounts' shared currency, else the Home Assistant currency.

        The sums are of the bookings as the bank reports them, never converted:
        a foreign-currency household must not see them relabelled.
        """
        known = {
            str(a["currency"]).upper() for a in self._accounts if a.get("currency")
        }
        return next(iter(known)) if len(known) == 1 else home_currency(self.hass)

    @property
    def native_value(self) -> float | None:
        """Balance of the income cycle (income - expenses); unknown without a summary.

        ``None``, never an invented 0: with state class TOTAL a 0 would enter
        the long-term statistics as a real value. Unknown in demo mode.
        """
        if not self.coordinator.data or _shows_demo(self.coordinator):
            return None
        summary = self.coordinator.data.get("summary") or {}
        return summary.get("balance")

    @property
    def last_reset(self) -> datetime | None:
        """Local midnight of the cycle's first day: the balance starts at 0 there.

        Without it the recorder books the jump at every salary as money saved
        or spent. Never made up from today or the month: cycles start on
        payday. A start that moves back afterwards (a partner's salary some
        days before the main one, a correction) counts the overlapping days in
        both cycles, and the statistic takes one step when this attribute
        first appears.
        """
        if not self.coordinator.data or _shows_demo(self.coordinator):
            return None
        summary = self.coordinator.data.get("summary") or {}
        if "balance" not in summary:
            return None
        try:
            start = date.fromisoformat((summary.get("period") or {}).get("start"))
        except (TypeError, ValueError):
            return None
        return dt_util.start_of_local_day(start)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Summary aggregates plus refresh status (durable across page reloads).

        No recurring list (payees and payers with their amounts) and no
        per-person household split: those name people and go through the
        person-scoped household API instead.
        """
        if not self.coordinator.data:
            return {}
        summary = self.coordinator.data.get("summary") or {}
        status = self.coordinator.data.get("refresh_status", {}) or {}
        demo = _shows_demo(self.coordinator)
        # No cache age here: the snapshot freezes it at the moment of the refresh
        # (``GET /refresh_status`` computes it live).
        refresh = {
            "last_refresh_stats": public_refresh_stats(status.get("stats")),
            "demo_mode": demo,
            "rate_limited_until": summary.get("rate_limited_until"),
        }
        if demo or "balance" not in summary:
            # No summary yet, or invented figures: refresh status only, no
            # aggregates made up as 0.
            return refresh
        return {
            "total_income": summary.get("total_income", 0),
            "total_expenses": summary.get("total_expenses", 0),
            "categories": summary.get("categories", {}),
            "transaction_count": summary.get("transaction_count", 0),
            "month": summary.get("month", 0),
            "year": summary.get("year", 0),
            "fixed_costs": summary.get("fixed_costs", 0),
            "variable_costs": summary.get("variable_costs", 0),
            "last_refresh": summary.get("last_refresh"),
            **refresh,
        }
