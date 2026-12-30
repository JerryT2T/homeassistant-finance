"""The bank -> account device link on the real Home Assistant device registry.

Every other device test fakes the registry, so what only the real one reports
(a deprecated ``via_device``, a device moved to another subentry) stays unseen
there.  Here the bank device is registered and an account entity is added
through a real entity platform, with the calls ``sensor.async_setup_entry``
makes.

Needs the ``hass`` fixture of pytest-homeassistant-custom-component.  Written
against the registry of Home Assistant 2026.10.4 (what the plugin pins) and
2026.12.4: a device has one config entry and one subentry and is looked up by
identifier within its entry.  The plugin's helpers are imported inside the
functions, so the module still collects where the plugin does not load.
"""

from __future__ import annotations

import logging

import pytest
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity import Entity

from custom_components.finance_dashboard import entity as entity_mod
from custom_components.finance_dashboard import sensor as sensor_mod
from custom_components.finance_dashboard.account_identity import account_key
from custom_components.finance_dashboard.const import (
    DOMAIN,
    LEGACY_BANK_ID,
    SUBENTRY_TYPE_BANK,
)

ACCOUNT = {
    "id": "uid-session-1",
    "iban": "DE89370400440532013000",
    "name": "Giro",
    "institution": "Testbank",
    "currency": "EUR",
    "type": "personal",
}
SUBENTRY_ID = "01SUBENTRY"


class _Probe(Entity):
    """The smallest entity that brings a device with it."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_should_poll = False
    _attr_unique_id = f"{DOMAIN}_registry_probe"

    def __init__(self, device_info) -> None:
        self._attr_device_info = device_info


def _config_entry(subentry_id):
    """A config entry; with a bank subentry when the bank is one."""
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    subentries = []
    if subentry_id:
        subentries.append(
            {
                "data": {},
                "subentry_id": subentry_id,
                "subentry_type": SUBENTRY_TYPE_BANK,
                "title": "Testbank",
                "unique_id": None,
            }
        )
    return MockConfigEntry(domain=DOMAIN, data={}, subentries_data=subentries)


async def _add_through_a_platform(hass, entry, entities, subentry_id):
    """Add entities the way the sensor platform does, on a real entity platform."""
    from pytest_homeassistant_custom_component.common import (
        MockEntityPlatform,
        MockPlatform,
    )

    async def async_setup_entry(hass, config_entry, async_add_entities):
        sensor_mod._add(async_add_entities, entities, subentry_id)

    platform = MockEntityPlatform(
        hass,
        domain="sensor",
        platform_name=DOMAIN,
        platform=MockPlatform(async_setup_entry=async_setup_entry),
    )
    assert await platform.async_setup_entry(entry)
    await hass.async_block_till_done()


def _reports(caplog):
    """Warnings about a deprecated or soon-to-break call, as Home Assistant words them."""
    marks = ("via_device", "deprecat", "stop working")
    messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    return [m for m in messages if any(mark in m.lower() for mark in marks)]


@pytest.mark.parametrize("bank_id", [LEGACY_BANK_ID, SUBENTRY_ID], ids=["legacy", "subentry"])
async def test_account_device_links_to_its_bank_without_a_warning(
    hass, enable_custom_integrations, caplog, bank_id
):
    bank = entity_mod.BankLayout(bank_id, "Testbank")
    entry = _config_entry(bank.subentry_id)
    entry.add_to_hass(hass)

    bank_device_id = entity_mod.register_bank_device(hass, entry, bank)
    assert bank_device_id, "this Home Assistant links devices by id"
    probe = _Probe(
        entity_mod.account_device_info(ACCOUNT, bank.bank_id, bank.title, bank_device_id)
    )
    await _add_through_a_platform(hass, entry, [probe], bank.subentry_id)

    registry = dr.async_get(hass)
    bank_device = registry.async_get_device_by_identifier(
        entity_mod.bank_device_identifier(bank.bank_id), entry.entry_id
    )
    account_device = registry.async_get_device_by_identifier(
        entity_mod.account_device_identifier(account_key(ACCOUNT)), entry.entry_id
    )
    assert bank_device is not None
    assert bank_device.id == bank_device_id
    assert account_device is not None, "the account entity was not added"
    assert account_device.via_device_id == bank_device_id
    # Both hang under the bank's subentry; under none for the legacy bank.
    for device in (bank_device, account_device):
        assert device.config_entry_id == entry.entry_id
        assert device.config_subentry_id == bank.subentry_id
    assert _reports(caplog) == []
