"""Device triggers: the Finance events, offered on the main device.

Each trigger is Home Assistant's own event trigger on an event this integration
already fires, so nothing new is stored or fetched. ``budget_exceeded`` can be
narrowed to one ``category``, ``exception`` to one ``kind``.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.components.device_automation import DEVICE_TRIGGER_BASE_SCHEMA
from homeassistant.components.homeassistant.triggers import event as event_trigger
from homeassistant.const import CONF_DEVICE_ID, CONF_DOMAIN, CONF_PLATFORM, CONF_TYPE
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import selector
from homeassistant.helpers.translation import async_get_translations
from homeassistant.helpers.trigger import TriggerActionType, TriggerInfo
from homeassistant.helpers.typing import ConfigType

from .const import DEFAULT_CATEGORIES, DOMAIN
from .contracts import EVENT_NOTICE_DUE
from .entity import MAIN_DEVICE_PREFIX
from .events import (
    EVENT_BALANCE_CHANGED,
    EVENT_BUDGET_EXCEEDED,
    EVENT_RECURRING_DETECTED,
    EVENT_TRANSACTION_NEW,
)
from .notify import EVENT_EXCEPTION, EVENT_WEEKLY_DIGEST, EXCEPTION_KINDS

# Trigger type -> event type. The labels are device_automation.trigger_type.
TRIGGERS: dict[str, str] = {
    "transaction_new": EVENT_TRANSACTION_NEW,
    "balance_changed": EVENT_BALANCE_CHANGED,
    "budget_exceeded": EVENT_BUDGET_EXCEEDED,
    "recurring_detected": EVENT_RECURRING_DETECTED,
    "notice_due": EVENT_NOTICE_DUE,
    "exception": EVENT_EXCEPTION,
    "weekly_digest": EVENT_WEEKLY_DIGEST,
}

# Trigger type -> (payload field it can be narrowed by, its values, the selector
# translation that names them).
EXTRA_FIELDS: dict[str, tuple[str, tuple[str, ...], str]] = {
    "budget_exceeded": ("category", tuple(DEFAULT_CATEGORIES), "budget_category"),
    "exception": ("kind", EXCEPTION_KINDS, "exception_kind"),
}

TRIGGER_SCHEMA = DEVICE_TRIGGER_BASE_SCHEMA.extend(
    {
        vol.Required(CONF_TYPE): vol.In(list(TRIGGERS)),
        **{vol.Optional(name): vol.In(list(values)) for name, values, _ in EXTRA_FIELDS.values()},
    }
)


def _is_main_device(hass: HomeAssistant, device_id: str) -> bool:
    device = dr.async_get(hass).async_get(device_id)
    return device is not None and any(
        ident[0] == DOMAIN and str(ident[1]).startswith(MAIN_DEVICE_PREFIX)
        for ident in device.identifiers
    )


async def async_get_triggers(hass: HomeAssistant, device_id: str) -> list[dict[str, Any]]:
    """The triggers of a device: all of them on the main device, none on a bank or account."""
    if not _is_main_device(hass, device_id):
        return []
    return [
        {
            CONF_PLATFORM: "device",
            CONF_DOMAIN: DOMAIN,
            CONF_DEVICE_ID: device_id,
            CONF_TYPE: trigger,
        }
        for trigger in TRIGGERS
    ]


async def async_get_trigger_capabilities(
    hass: HomeAssistant, config: ConfigType
) -> dict[str, vol.Schema]:
    """The optional field of a trigger, as a list of named values."""
    extra = EXTRA_FIELDS.get(config[CONF_TYPE])
    if extra is None:
        return {}
    name, values, translation = extra
    texts = await async_get_translations(hass, hass.config.language, "selector", {DOMAIN})
    prefix = f"component.{DOMAIN}.selector.{translation}.options."
    options = [
        selector.SelectOptionDict(value=value, label=texts.get(f"{prefix}{value}", value))
        for value in values
    ]
    return {
        "extra_fields": vol.Schema(
            {
                vol.Optional(name): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=options, mode=selector.SelectSelectorMode.DROPDOWN
                    )
                )
            }
        )
    }


async def async_attach_trigger(
    hass: HomeAssistant,
    config: ConfigType,
    action: TriggerActionType,
    trigger_info: TriggerInfo,
) -> CALLBACK_TYPE:
    """Listen for the trigger's event; its payload is ``trigger.event.data``."""
    trigger = config[CONF_TYPE]
    event_config: dict[str, Any] = {
        CONF_PLATFORM: "event",
        event_trigger.CONF_EVENT_TYPE: TRIGGERS[trigger],
    }
    extra = EXTRA_FIELDS.get(trigger)
    if extra is not None and (value := config.get(extra[0])):
        event_config[event_trigger.CONF_EVENT_DATA] = {extra[0]: value}
    return await event_trigger.async_attach_trigger(
        hass,
        event_trigger.TRIGGER_SCHEMA(event_config),
        action,
        trigger_info,
        platform_type="device",
    )
