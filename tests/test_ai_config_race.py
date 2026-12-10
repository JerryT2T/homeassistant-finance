"""The AI config is never saved from a copy read before a provider call.

A categorisation call takes seconds. A config read before it and written
back after it used to restore an API key the user had removed in the
meantime and drop the calls other purposes had counted (security rule 6:
the monthly cap must hold).
"""

from __future__ import annotations

import asyncio
import copy
from datetime import date
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.finance_dashboard import ai_consent
from custom_components.finance_dashboard import ai_provider as ai

TODAY = date(2026, 10, 15)


class _Creds:
    def encrypt_json(self, payload):
        return "ENC:" + payload["k"][::-1]

    def decrypt_json(self, token):
        return {"k": token[4:][::-1]}


def _hass(saved: dict) -> MagicMock:
    """A hass whose AI store behaves like disk: every load is a fresh copy."""
    store = MagicMock()
    store.async_load = AsyncMock(side_effect=lambda: copy.deepcopy(saved.get("d")))
    store.async_save = AsyncMock(side_effect=lambda d: saved.__setitem__("d", copy.deepcopy(d)))
    hass = MagicMock()
    hass.data = {"finance_dashboard": {"_ai_provider_store": store}}
    return hass


def _keyed(saved: dict, creds: _Creds) -> None:
    saved["d"] = ai.apply_update(
        ai.default_config(), {"provider": "xai", "api_key": "k-1", "budget_cap": 10}, creds
    )


@pytest.mark.asyncio
async def test_key_removed_during_a_call_stays_removed_and_all_calls_count(monkeypatch) -> None:
    saved: dict = {}
    creds = _Creds()
    _keyed(saved, creds)
    hass = _hass(saved)
    started, release = asyncio.Event(), asyncio.Event()

    async def fake_http(_h, _provider, _model, _key, prompt, *_extra):
        if prompt.startswith("Classify household budget positions"):
            return "1: fixed"
        started.set()
        await release.wait()
        return "shopping shared"

    async def granted(_hass, purpose):
        return purpose == "categorize"

    monkeypatch.setattr(ai, "_call_http", fake_http)
    monkeypatch.setattr(ai_consent, "async_granted", granted)
    task = asyncio.create_task(
        ai.async_categorize_full(
            hass, credentials=creds, merchant_id="shop a", merchant="Shop A",
            remittance="Order 1", categories=["food", "shopping"], today=TODAY,
        )
    )
    await started.wait()
    # another purpose spends a call while the categorisation waits
    kinds = await ai.async_classify_names(
        hass, credentials=creds, names=["Miete"], today=TODAY, usable=True
    )
    assert kinds == {"Miete": "fixed"}
    # the settings PUT removes the key and lowers the cap (as api/setup.py does it)
    changes = {"api_key": "", "budget_cap": 0}
    await ai.async_update_config(hass, lambda cfg: ai.apply_update(cfg, changes, creds))
    release.set()
    category, tendency = await task

    cfg = ai.merge_config(saved["d"])
    assert cfg["key_enc"] == ""
    assert cfg["budget_cap"] == 0
    assert cfg["usage"]["calls"] == 2
    assert category == "shopping" and tendency == "shared"
    assert cfg["cache"]["shop a"] == "shopping"
    assert cfg["last_run"]["ok"] is True


@pytest.mark.asyncio
async def test_history_import_stops_when_the_key_is_removed_between_calls(monkeypatch) -> None:
    saved: dict = {}
    creds = _Creds()
    _keyed(saved, creds)
    hass = _hass(saved)
    sent: list[str] = []

    async def fake_http(_h, _provider, _model, _key, prompt, *_extra):
        sent.append(prompt)
        # the user removes the key while the first chunk is being answered
        await ai.async_update_config(
            hass, lambda cfg: ai.apply_update(cfg, {"api_key": ""}, creds)
        )
        return "rows"

    monkeypatch.setattr(ai, "_call_http", fake_http)
    answers, error = await ai.async_extract_history(
        hass, credentials=creds, prompts=["a", "b"], max_tokens=10, today=TODAY, usable=True
    )
    assert (answers, error) == (None, "no_key")
    assert sent == ["a"]
    cfg = ai.merge_config(saved["d"])
    assert cfg["key_enc"] == "" and cfg["usage"]["calls"] == 1


@pytest.mark.asyncio
async def test_connection_test_keeps_a_cap_lowered_meanwhile(monkeypatch) -> None:
    saved: dict = {}
    creds = _Creds()
    _keyed(saved, creds)
    hass = _hass(saved)

    async def fake_http(_h, _provider, _model, _key, _prompt, *_extra):
        await ai.async_update_config(
            hass, lambda cfg: ai.apply_update(cfg, {"budget_cap": 1}, creds)
        )
        return "food"

    monkeypatch.setattr(ai, "_call_http", fake_http)
    result = await ai.async_test(
        hass, credentials=creds, opt_in=True, categories=["food"], today=TODAY, usable=True
    )
    assert result["ok"] is True
    cfg = ai.merge_config(saved["d"])
    assert cfg["budget_cap"] == 1 and cfg["usage"]["calls"] == 1
    assert cfg["last_test"]["ok"] is True


@pytest.mark.asyncio
async def test_update_helper_saves_nothing_when_the_change_is_refused() -> None:
    saved: dict = {"d": ai.default_config()}
    hass = _hass(saved)
    assert await ai.async_update_config(hass, lambda _cfg: False) is None
    hass.data["finance_dashboard"]["_ai_provider_store"].async_save.assert_not_awaited()
    out = await ai.async_update_config(hass, lambda cfg: cfg.__setitem__("model", "m"))
    assert out is not None and saved["d"]["model"] == "m"
