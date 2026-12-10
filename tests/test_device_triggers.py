"""Device triggers: the Finance events on the main device, nothing on banks or accounts."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import voluptuous as vol

from custom_components.finance_dashboard import device_trigger as dt
from custom_components.finance_dashboard.const import DOMAIN

PKG = Path(dt.__file__).parent
LANGUAGES = ("strings.json", "translations/en.json", "translations/de.json")


def _config(trigger: str, **extra) -> dict:
    return dt.TRIGGER_SCHEMA(
        {"platform": "device", "domain": DOMAIN, "device_id": "dev", "type": trigger, **extra}
    )


def _devices(monkeypatch, **devices) -> None:
    registry = SimpleNamespace(async_get=devices.get)
    monkeypatch.setattr(dt.dr, "async_get", lambda _hass: registry)


@pytest.mark.asyncio
async def test_only_the_main_device_offers_triggers(monkeypatch) -> None:
    _devices(
        monkeypatch,
        main=SimpleNamespace(identifiers={(DOMAIN, "main_e1")}),
        bank=SimpleNamespace(identifiers={(DOMAIN, "bank_b1")}),
        account=SimpleNamespace(identifiers={(DOMAIN, "account_k")}),
        other=SimpleNamespace(identifiers={("hue", "main_x")}),
    )
    triggers = await dt.async_get_triggers(None, "main")
    assert [t["type"] for t in triggers] == list(dt.TRIGGERS)
    for trigger in triggers:
        assert trigger["device_id"] == "main" and dt.TRIGGER_SCHEMA(trigger)
    for device_id in ("bank", "account", "other", "gone"):
        assert await dt.async_get_triggers(None, device_id) == []


def test_every_trigger_and_value_is_translated() -> None:
    for rel in LANGUAGES:
        data = json.loads((PKG / rel).read_text(encoding="utf-8"))
        labels = data["device_automation"]
        assert set(labels["trigger_type"]) == set(dt.TRIGGERS), rel
        assert set(labels["extra_fields"]) == {f[0] for f in dt.EXTRA_FIELDS.values()}, rel
        for _name, values, translation in dt.EXTRA_FIELDS.values():
            assert set(data["selector"][translation]["options"]) == set(values), rel


@pytest.mark.parametrize(
    ("trigger", "extra"),
    [
        ("points_awarded", {}),
        ("budget_exceeded", {"category": "yachts"}),
        ("exception", {"kind": "nonsense"}),
        ("budget_exceeded", {"anything": True}),
    ],
)
def test_bad_config_is_refused(trigger, extra) -> None:
    with pytest.raises(vol.Invalid):
        _config(trigger, **extra)


@pytest.mark.asyncio
async def test_the_optional_field_lists_translated_values(monkeypatch) -> None:
    prefix = f"component.{DOMAIN}.selector.budget_category.options."
    monkeypatch.setattr(
        dt, "async_get_translations", AsyncMock(return_value={f"{prefix}groceries": "Lebensmittel"})
    )
    hass = SimpleNamespace(config=SimpleNamespace(language="de"))
    caps = await dt.async_get_trigger_capabilities(hass, _config("budget_exceeded"))
    ((name, field),) = caps["extra_fields"].schema.items()
    assert str(name) == "category" and isinstance(name, vol.Optional)
    options = {o["value"]: o["label"] for o in field.config["options"]}
    assert options["groceries"] == "Lebensmittel"
    assert options["mobility"] == "mobility"  # no text: the value itself
    assert await dt.async_get_trigger_capabilities(hass, _config("notice_due")) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", list(dt.TRIGGERS))
async def test_a_trigger_runs_on_its_event(hass, trigger) -> None:
    runs: list = []

    async def action(variables, context=None) -> None:
        runs.append(variables["trigger"])

    remove = await dt.async_attach_trigger(
        hass, _config(trigger), action, {"trigger_data": {"id": "0"}, "variables": {}}
    )
    hass.bus.async_fire(dt.TRIGGERS[trigger], {"category": "media", "kind": "large_debit"})
    hass.bus.async_fire(f"{DOMAIN}_points_awarded", {})
    await hass.async_block_till_done()
    assert len(runs) == 1
    assert runs[0]["platform"] == "device" and runs[0]["event"].data["category"] == "media"

    remove()
    hass.bus.async_fire(dt.TRIGGERS[trigger], {})
    await hass.async_block_till_done()
    assert len(runs) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("trigger", "field", "value", "other"),
    [
        ("budget_exceeded", "category", "groceries", "media"),
        ("exception", "kind", "double_charge", "large_debit"),
    ],
)
async def test_a_trigger_can_be_narrowed(hass, trigger, field, value, other) -> None:
    runs: list = []

    async def action(variables, context=None) -> None:
        runs.append(variables["trigger"]["event"].data[field])

    remove = await dt.async_attach_trigger(
        hass,
        _config(trigger, **{field: value}),
        action,
        {"trigger_data": {"id": "0"}, "variables": {}},
    )
    hass.bus.async_fire(dt.TRIGGERS[trigger], {field: other, "amount": 1})
    hass.bus.async_fire(dt.TRIGGERS[trigger], {field: value, "amount": 1})
    await hass.async_block_till_done()
    assert runs == [value]
    remove()
