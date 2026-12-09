"""Number platform — budget limit entities per category.

Creates one Number entity per spending category, allowing users
to set budget limits directly from their HA dashboard. Each category has its
own translation key (``budget_limit_<category>``) for its name and its icon
(icons.json). They stay enabled by default: ``budget_limits`` reads a limit
from the entity state, and a disabled entity has none.
When spending in the current income cycle exceeds the limit, a
finance_dashboard_budget_exceeded event fires (``budget_limits.py``).
"""

from __future__ import annotations

import logging

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .const import DEFAULT_CATEGORIES, DOMAIN
from .entity import AdminGatedEntityMixin, home_currency, main_device_info

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up budget limit number entities."""
    entities = []
    for category in DEFAULT_CATEGORIES:
        entities.append(BudgetLimitNumber(entry, category))

    async_add_entities(entities, update_before_add=True)


class BudgetLimitNumber(AdminGatedEntityMixin, NumberEntity, RestoreEntity):
    """Number entity for a category budget limit.

    Inherits from RestoreEntity so user-set limits survive HA restarts —
    without this the limits silently reset to 0 on every reload, which
    is data loss from the user's point of view.
    """

    _attr_mode = NumberMode.BOX
    _attr_native_min_value = 0
    _attr_native_max_value = 10000
    _attr_native_step = 10
    _attr_device_class = NumberDeviceClass.MONETARY
    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, entry: ConfigEntry, category: str) -> None:
        """Initialize budget limit number."""
        self._entry = entry
        self._category = category
        self._attr_unique_id = f"{DOMAIN}_budget_{category}"
        self._attr_translation_key = f"budget_limit_{category}"
        self._attr_device_info = main_device_info(entry)
        # Default value: 0 = no limit set. Overridden from restored
        # state in async_added_to_hass() if the entity has been seen
        # before.
        self._attr_native_value = 0.0

    @property
    def native_unit_of_measurement(self) -> str:
        """The Home Assistant currency; EUR before the entity is added."""
        return home_currency(self.hass)

    async def async_added_to_hass(self) -> None:
        """Restore the previously set budget limit, if any."""
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is None or last_state.state in (None, "unknown", "unavailable"):
            return
        try:
            self._attr_native_value = float(last_state.state)
            _LOGGER.debug(
                "Restored budget limit for %s: %.2f EUR",
                self._category,
                self._attr_native_value,
            )
        except (TypeError, ValueError):
            _LOGGER.debug(
                "Could not parse restored budget limit for %s: %r",
                self._category,
                last_state.state,
            )

    async def async_set_native_value(self, value: float) -> None:
        """Update the budget limit (admin only, as the ``set_budget_limit`` service)."""
        await self._async_require_admin()
        self._attr_native_value = value
        self.async_write_ha_state()
        _LOGGER.debug(
            "Budget limit for %s set to %.2f EUR",
            self._category,
            value,
        )
