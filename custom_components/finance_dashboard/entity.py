"""Shared entity plumbing: device registry layout and the bank/account layout.

Device tree::

    main service device ("Finance Dashboard")   aggregates, household, refresh
    └── bank device   (DOMAIN, bank_<subentry_id>)   manufacturer = ASPSP name
        └── account device (DOMAIN, account_<identity key>)   via bank

Bank devices and the entities on them belong to the bank's config subentry,
so removing a bank in the UI removes its devices and entities with it.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .account_identity import account_key, linked_accounts
from .const import DOMAIN, LEGACY_BANK_ID
from .coordinator import FinanceDashboardCoordinator


def home_currency(hass: Any) -> str:
    """The Home Assistant currency for aggregates; EUR before an entity is added."""
    currency = getattr(getattr(hass, "config", None), "currency", None)
    return str(currency) if currency else "EUR"


MAIN_DEVICE_PREFIX = "main_"
BANK_DEVICE_MODEL = "Enable Banking (PSD2)"


def main_device_identifier(entry: ConfigEntry) -> tuple[str, str]:
    return (DOMAIN, f"{MAIN_DEVICE_PREFIX}{entry.entry_id}")


def bank_device_identifier(bank_id: str) -> tuple[str, str]:
    return (DOMAIN, f"bank_{bank_id}")


def account_device_identifier(key: str) -> tuple[str, str]:
    return (DOMAIN, f"account_{key}")


def main_device_info(entry: ConfigEntry) -> DeviceInfo:
    return DeviceInfo(
        identifiers={main_device_identifier(entry)},
        name="Finance Dashboard",
        manufacturer="Finance Dashboard",
        entry_type=DeviceEntryType.SERVICE,
    )


def bank_device_info(bank_id: str, title: str) -> DeviceInfo:
    return DeviceInfo(
        identifiers={bank_device_identifier(bank_id)},
        name=title or "Bank",
        manufacturer=title or None,
        model=BANK_DEVICE_MODEL,
        entry_type=DeviceEntryType.SERVICE,
    )


def links_by_device_id() -> bool:
    """Whether this Home Assistant links a device to its parent by device id.

    Read off the registry itself, so no version number has to be right.
    """
    from homeassistant.helpers import device_registry as dr

    return "via_device_id" in inspect.signature(dr.DeviceRegistry.async_get_or_create).parameters


def register_bank_device(hass: Any, entry: ConfigEntry, bank: BankLayout) -> str | None:
    """Register the bank's device and return its id, which account devices link to.

    Current Home Assistant links a device to its parent with ``via_device_id``,
    the registry id of a device that must already exist.  ``via_device``, the
    parent's identifier, logs a deprecation warning there and is removed in
    2027.8.  None on older versions, where the account devices name the bank by
    its identifier.
    """
    from homeassistant.helpers import device_registry as dr

    if not links_by_device_id():
        return None
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        config_subentry_id=bank.subentry_id,
        identifiers={bank_device_identifier(bank.bank_id)},
        name=bank.title or "Bank",
        manufacturer=bank.title or None,
        model=BANK_DEVICE_MODEL,
        entry_type=DeviceEntryType.SERVICE,
    )
    return device.id


def account_device_info(
    account: dict[str, Any],
    bank_id: str | None,
    title: str,
    bank_device_id: str | None = None,
) -> DeviceInfo:
    name = account.get("custom_name") or account.get("name") or "Account"
    institution = account.get("institution") or title
    # Built in one call: newer Home Assistant versions make ``DeviceInfo`` a
    # dataclass, where setting an item afterwards is deprecated.
    via: dict[str, Any] = {}
    if bank_device_id:
        via = {"via_device_id": bank_device_id}
    elif bank_id and not links_by_device_id():
        # Only a Home Assistant that cannot link by id still takes the identifier;
        # one that can gets no link rather than the deprecated field.
        via = {"via_device": bank_device_identifier(bank_id)}
    return DeviceInfo(
        identifiers={account_device_identifier(account_key(account))},
        name=f"{institution} {name}".strip(),
        manufacturer=institution or None,
        model=str(account.get("type") or "account"),
        entry_type=DeviceEntryType.SERVICE,
        **via,
    )


@dataclass
class BankLayout:
    """One bank with its accounts, as entities see it."""

    bank_id: str
    title: str
    accounts: list[dict[str, Any]] = field(default_factory=list)

    @property
    def subentry_id(self) -> str | None:
        """The config subentry id; None for the virtual legacy bank."""
        return None if self.bank_id == LEGACY_BANK_ID else self.bank_id


async def async_bank_layout(manager: Any, entry: ConfigEntry) -> list[BankLayout]:
    """Banks and their accounts.  Cache/credential reads only — no bank calls."""
    targets = await manager._async_bank_targets()
    layout = [
        BankLayout(t["bank_id"], t.get("title") or "", list(t.get("accounts") or []))
        for t in targets
    ]
    placed = {account_key(a) for bank in layout for a in bank.accounts}
    # With bank subentries, a stored account no subentry references belongs to
    # a removed bank or was dropped on a re-link: it gets no entities, or a
    # removed bank's accounts come back on a virtual "legacy" bank.
    orphans = [a for a in linked_accounts(entry) if account_key(a) not in placed]
    if orphans:
        # Accounts no bank claims keep their balance sensor under the legacy id.
        legacy = next((b for b in layout if b.bank_id == LEGACY_BANK_ID), None)
        if legacy is None:
            legacy = BankLayout(LEGACY_BANK_ID, orphans[0].get("institution") or "Bank")
            layout.append(legacy)
        legacy.accounts.extend(orphans)
    return layout


def layout_device_identifiers(entry: ConfigEntry, layout: list[BankLayout]) -> set[tuple[str, str]]:
    """Identifiers of every device the current layout creates."""
    wanted = {main_device_identifier(entry)}
    for bank in layout:
        wanted.add(bank_device_identifier(bank.bank_id))
        for account in bank.accounts:
            wanted.add(account_device_identifier(account_key(account)))
    return wanted


def is_layout_managed(identifiers: set[tuple[str, str]] | frozenset) -> bool:
    """Whether a device is a bank or account device of this integration."""
    return any(
        domain == DOMAIN and (ident.startswith("bank_") or ident.startswith("account_"))
        for domain, ident in identifiers
    )


def is_stale_device(identifiers: set[tuple[str, str]] | frozenset, wanted: set) -> bool:
    """A bank or account device the current layout no longer creates."""
    return is_layout_managed(identifiers) and not (set(identifiers) & wanted)


async def async_prune_stale_devices(hass: Any, entry: ConfigEntry, manager: Any) -> int:
    """Remove bank and account devices no linked bank or account owns any more.

    The virtual legacy bank after its session became a subentry, an account a
    re-link dropped: HA core only cleans up a removed subentry's devices.
    Removing a device removes its entities with it.  Skipped while no account
    is linked ("unknown", not "all orphaned").  Returns the number removed.
    """
    from homeassistant.helpers import device_registry as dr

    if not linked_accounts(entry):
        return 0
    wanted = layout_device_identifiers(entry, await async_bank_layout(manager, entry))
    registry = dr.async_get(hass)
    removed = 0
    for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
        if not is_stale_device(device.identifiers, wanted):
            continue
        registry.async_remove_device(device.id)
        removed += 1
    return removed


class AdminGatedEntityMixin:
    """Entity actions only an admin may take, as on the matching API and service.

    The core services behind entities (``button.press``, ``select.select_option``,
    ``number.set_value``) are open to every HA user. HA sets the caller's
    context on the entity before it runs the action, so the action checks it.
    A call without a user (an automation, a script, or a service of this
    integration forwarding an already admin-checked call) is allowed.
    """

    async def _async_require_admin(self) -> None:
        context = getattr(self, "_context", None)
        user_id = getattr(context, "user_id", None)
        if not user_id:
            return
        user = await self.hass.auth.async_get_user(user_id)  # type: ignore[attr-defined]
        if user is None or not user.is_admin:
            raise Unauthorized(context=context, user_id=user_id)


class FinanceMainEntity(CoordinatorEntity[FinanceDashboardCoordinator]):
    """Entity on the main service device."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: FinanceDashboardCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_device_info = main_device_info(entry)

    @property
    def available(self) -> bool:
        return super().available and bool(self.coordinator.data is not None)
