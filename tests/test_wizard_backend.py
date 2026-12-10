"""Wizard backend: plan prefill, goals, points hand-off, AI budget/key, nicknames.

All figures are invented.
"""

from __future__ import annotations

from datetime import date, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.finance_dashboard import ai_provider as ai
from custom_components.finance_dashboard import plan_prefill as prefill
from custom_components.finance_dashboard import points_target as pts
from custom_components.finance_dashboard import savings_goals as goals
from custom_components.finance_dashboard import setup_wizard as wiz
from custom_components.finance_dashboard.budget_plan import CostPosition

TODAY = date(2026, 10, 29)


def _contract(sid, name, owner, monthly, **kw):
    return {
        "id": sid,
        "creditor": name.lower(),
        "display_name": name,
        "owner": owner,
        "category": "subscriptions",
        "interval": "monthly",
        "monthly_equivalent": monthly,
        "status": "active",
        "contract": {"plan_position_id": None, "stored": {"plan_mode": None}},
        **kw,
    }


# --- notifications default ----------------------------------------------------


def test_wizard_default_notifications_on() -> None:
    assert wiz.default_state()["notifications"]["enabled"] is True


# --- plan prefill --------------------------------------------------------------


def test_prefill_proposes_live_contracts_with_owner_and_monthly_amount() -> None:
    contracts = [
        _contract("s1", "Streamflix", "shared", 12.99),
        _contract("s2", "Gym", "Anna", 29.0),
        _contract("s3", "Old", "Anna", 5.0, status="ended"),
        _contract("s4", "Zero", "Anna", 0.0),
    ]
    out = prefill.propose_positions(contracts, [])
    assert [p["series_id"] for p in out] == ["s2", "s1"]
    assert out[0]["amount"] == 29.0
    assert out[1]["owner"] == "shared"


def test_prefill_flags_positions_already_in_plan() -> None:
    existing = [CostPosition.from_dict({"name": "Gym", "owner": "Anna", "amount": 25})]
    out = prefill.propose_positions([_contract("s2", "Gym", "Anna", 29.0)], existing)
    assert out[0]["already_in_plan"] is True


def test_prefill_acceptance_applies_edits_and_maps_shared() -> None:
    proposals = prefill.propose_positions(
        [_contract("s1", "Streamflix", "shared", 12.99), _contract("s2", "Gym", "Anna", 29.0)], []
    )
    positions = prefill.validate_acceptance(
        {"accept": [{"series_id": "s1"}, {"series_id": "s2", "amount": 25, "owner": "Ben"}]},
        proposals,
        {"Anna", "Ben"},
    )
    assert positions[0].is_shared and positions[0].amount == 12.99
    assert positions[1].owner == "Ben" and positions[1].amount == 25.0
    assert positions[1].amount > 0  # plan sign: expense positive


@pytest.mark.parametrize(
    ("item", "code"),
    [
        ({"series_id": "nope"}, "unknown_series"),
        ({"series_id": "s2", "owner": "Mallory"}, "unknown_owner"),
        ({"series_id": "s2", "amount": -3}, "invalid_amount"),
        ({"series_id": "s2", "amount": "9"}, "invalid_amount"),
    ],
)
def test_prefill_rejects_bad_items(item, code) -> None:
    proposals = prefill.propose_positions([_contract("s2", "Gym", "Anna", 29.0)], [])
    with pytest.raises(prefill.PrefillError) as err:
        prefill.validate_acceptance({"accept": [item]}, proposals, {"Anna"})
    assert err.value.code == code


# --- goals --------------------------------------------------------------------


def test_goal_validation_per_kind() -> None:
    owners = {"Anna"}
    g = goals.validate_goal(
        {"kind": "target_by_date", "name": "Trip", "target_amount": 2000,
         "target_date": "2027-06-01", "owner": "Anna"}, owners)
    assert g["target_date"] == "2027-06-01"
    assert goals.validate_goal(
        {"kind": "savings_rate", "name": "Save", "rate_percent": 10}, owners
    )["owner"] == "shared"
    for bad in (
        {"kind": "nope", "name": "x"},
        {"kind": "savings_rate", "name": "x", "rate_percent": 120},
        {"kind": "category_cap", "name": "x", "category": "Bad Cat", "cap_amount": 5},
        {"kind": "target_by_date", "name": "x", "target_amount": 5, "target_date": "soon"},
        {"kind": "savings_rate", "name": "x", "rate_percent": 5, "owner": "Mallory"},
    ):
        with pytest.raises(goals.GoalError):
            goals.validate_goal(bad, owners)


class _GoalStore:
    """HA Store stand-in: counts writes, may fail on demand."""

    def __init__(self, data=None, *, load_fails=False, save_fails=False):
        self.data, self.saves = data, 0
        self.load_fails, self.save_fails = load_fails, save_fails

    async def async_load(self):
        if self.load_fails:
            raise ValueError("broken file")
        return self.data

    async def async_save(self, data):
        self.saves += 1
        if self.save_fails:
            raise OSError("disk full")
        self.data = data


def _goal_store(monkeypatch, store, month=1):
    monkeypatch.setattr(goals, "_store", lambda hass: store)
    monkeypatch.setattr(goals.dt_util, "now", lambda: datetime(2026, month, 10, 12, 0))


async def test_a_dated_goal_starts_the_month_it_is_added(monkeypatch) -> None:
    store = _GoalStore()
    _goal_store(monkeypatch, store)
    body = {"kind": "target_by_date", "name": "Trip", "target_amount": 1200,
            "target_date": "2026-12-31", "start": "2020-01"}  # a client cannot set it
    assert (await goals.async_add_goal(None, body, set()))["start"] == "2026-01"
    other = {"kind": "savings_rate", "name": "Save", "rate_percent": 10}
    assert "start" not in await goals.async_add_goal(None, other, set())


async def test_an_old_dated_goal_gets_its_start_once(monkeypatch) -> None:
    old = {"id": "t", "kind": "target_by_date", "target_amount": 1200,
           "target_date": "2026-12-31"}
    cap = {"id": "c", "kind": "category_cap"}
    store = _GoalStore({"goals": [old, cap]})
    _goal_store(monkeypatch, store, month=3)
    assert [g.get("start") for g in await goals.async_get_goals(None)] == ["2026-03", None]
    assert store.saves == 1
    _goal_store(monkeypatch, store, month=6)
    assert (await goals.async_get_goals(None))[0]["start"] == "2026-03"  # never moves later
    assert store.saves == 1


async def test_the_start_month_never_breaks_reading_the_goals(monkeypatch) -> None:
    broken = _GoalStore(load_fails=True)
    _goal_store(monkeypatch, broken)
    assert await goals.async_get_goals(None) == [] and broken.saves == 0
    full = _GoalStore({"goals": [{"id": "t", "kind": "target_by_date"}]}, save_fails=True)
    _goal_store(monkeypatch, full)
    assert [g["id"] for g in await goals.async_get_goals(None)] == ["t"]


# --- points -------------------------------------------------------------------


def _hass(entities=()):
    hass = MagicMock()
    hass.states.get.side_effect = lambda e: object() if e in entities else None
    hass.services.async_call = AsyncMock()
    return hass


def test_points_target_validation() -> None:
    hass = _hass({"counter.points", "light.x"})
    assert pts.validate_target(hass, "") == ""
    assert pts.validate_target(hass, "counter.points") == "counter.points"
    for bad in ("light.x", "counter.missing", 5):
        with pytest.raises(pts.PointsTargetError):
            pts.validate_target(hass, bad)


@pytest.mark.asyncio
async def test_award_fires_event_and_increments_helper() -> None:
    hass = _hass({"counter.points"})
    await pts.async_award(hass, target="counter.points", user_id="u1", person="Anna", answered=30)
    hass.bus.async_fire.assert_called_once_with(
        "finance_dashboard_points_awarded",
        {"user_id": "u1", "person": "Anna", "points": 1, "answered_total": 30},
    )
    hass.services.async_call.assert_awaited_once_with(
        "counter", "increment", {"entity_id": "counter.points"}, blocking=False
    )


@pytest.mark.asyncio
async def test_award_without_target_only_fires_event() -> None:
    hass = _hass()
    await pts.async_award(hass, target="", user_id=None, person=None, answered=60)
    hass.bus.async_fire.assert_called_once()
    hass.services.async_call.assert_not_awaited()


def test_person_of_user() -> None:
    persons = [{"name": "Anna", "ha_users": ["u1"]}, {"name": "Ben"}]
    assert pts.person_of_user(persons, "u1") == "Anna"
    assert pts.person_of_user(persons, "zz") is None


# --- AI -----------------------------------------------------------------------


class _Creds:
    def encrypt_json(self, payload):
        return "ENC:" + payload["k"][::-1]

    def decrypt_json(self, token):
        return {"k": token[4:][::-1]}


def test_payload_never_carries_iban_date_or_amount() -> None:
    payload = ai.build_payload(
        "Stadtwerke Musterstadt", "Abschlag 29.10.2026 DE89 3704 0044 0532 0130 00 EUR 54,90"
    )
    text = " ".join(payload.values())
    assert set(payload) == {"merchant", "remittance"}
    for leak in ("DE89", "2026", "54,90", "0130"):
        assert leak not in text
    assert "Abschlag" in text


def test_budget_caps_at_hard_limit_and_resets_monthly() -> None:
    cfg = ai.default_config()
    cfg["budget_cap"] = 2
    assert ai.spend_call(cfg, TODAY) and ai.spend_call(cfg, TODAY)
    assert ai.spend_call(cfg, TODAY) is False
    assert ai.usage_view(cfg, TODAY)["remaining"] == 0
    assert ai.usage_view(cfg, date(2026, 11, 1))["calls"] == 0
    assert ai.spend_call(cfg, date(2026, 11, 1)) is True


def test_update_validation_and_key_is_encrypted_never_public() -> None:
    with pytest.raises(ai.AiError):
        ai.validate_update({"budget_cap": ai.HARD_CAP + 1})
    with pytest.raises(ai.AiError):
        ai.validate_update({"provider": "skynet"})
    with pytest.raises(ai.AiError):
        ai.validate_update({"api_key": "has space"})
    cfg = ai.apply_update(
        ai.default_config(),
        ai.validate_update({"provider": "xai", "api_key": "xai-secret-123"}),
        _Creds(),
    )
    assert "xai-secret-123" not in repr(cfg)
    assert ai.read_key(cfg, _Creds()) == "xai-secret-123"
    view = ai.public_view(cfg, TODAY, True)
    assert view["has_key"] is True and "xai-secret-123" not in repr(view)
    assert view["effective_model"] == "grok-4-fast"
    cleared = ai.apply_update(cfg, {"api_key": ""}, _Creds())
    assert cleared["key_enc"] == ""


def test_parse_category_matches_whole_slug() -> None:
    cats = ["food", "shopping", "leisure"]
    assert ai.parse_category("Category: Shopping.", cats) == "shopping"
    assert ai.parse_category("unknown", cats) is None


@pytest.mark.asyncio
async def test_categorize_requires_consent_caches_and_counts(monkeypatch) -> None:
    from custom_components.finance_dashboard import ai_consent

    saved = {}
    consent = {"granted": False}

    async def granted(_h, purpose):
        assert purpose == "categorize"
        return consent["granted"]

    monkeypatch.setattr(ai_consent, "async_granted", granted)
    store = MagicMock()
    store.async_load = AsyncMock(side_effect=lambda: saved.get("d"))
    store.async_save = AsyncMock(side_effect=lambda d: saved.__setitem__("d", d))
    hass = MagicMock()
    hass.data = {"finance_dashboard": {"_ai_provider_store": store}}
    calls = []

    async def fake_http(_h, provider, model, key, prompt):
        calls.append((provider, model, key, prompt))
        return "shopping"

    monkeypatch.setattr(ai, "_call_http", fake_http)
    creds = _Creds()
    cfg = ai.apply_update(ai.default_config(), {"provider": "xai", "api_key": "k-1"}, creds)
    saved["d"] = cfg
    kw = dict(credentials=creds, merchant_id="shop a", merchant="Shop A",
              remittance="Order 1", categories=["food", "shopping"], today=TODAY)
    assert await ai.async_categorize(hass, **kw) is None
    assert calls == []
    consent["granted"] = True
    assert await ai.async_categorize(hass, **kw) == "shopping"
    assert await ai.async_categorize(hass, **kw) == "shopping"  # cache hit
    assert len(calls) == 1
    assert ai.usage_view(saved["d"], TODAY)["calls"] == 1
    assert calls[0][2] == "k-1"
    assert saved["d"]["last_run"]["ok"] is True
    assert saved["d"]["last_run"]["category"] == "shopping"


def _ai_hass(saved: dict) -> MagicMock:
    store = MagicMock()
    store.async_load = AsyncMock(side_effect=lambda: saved.get("d"))
    store.async_save = AsyncMock(side_effect=lambda d: saved.__setitem__("d", d))
    hass = MagicMock()
    hass.data = {"finance_dashboard": {"_ai_provider_store": store}}
    return hass


@pytest.mark.asyncio
async def test_connection_test_uses_made_up_merchant_and_records_outcome(monkeypatch) -> None:
    saved: dict = {}
    hass = _ai_hass(saved)
    prompts = []

    async def fake_http(_h, provider, model, key, prompt):
        prompts.append(prompt)
        return "food"

    monkeypatch.setattr(ai, "_call_http", fake_http)
    creds = _Creds()
    saved["d"] = ai.apply_update(ai.default_config(), {"provider": "xai", "api_key": "k-1"}, creds)
    kw = dict(credentials=creds, categories=["food", "shopping"], today=TODAY, usable=True)
    result = await ai.async_test(hass, opt_in=True, **kw)
    assert result["ok"] is True and result["category"] == "food"
    assert "REWE Markt" in prompts[0]
    cfg = ai.merge_config(saved["d"])
    assert cfg["last_test"]["ok"] is True
    assert cfg["cache"] == {}  # the test answer is never learned
    assert ai.usage_view(cfg, TODAY)["calls"] == 1

    assert (await ai.async_test(hass, opt_in=False, **kw))["error"] == "not_opted_in"
    saved["d"]["budget_cap"] = 1
    assert (await ai.async_test(hass, opt_in=True, **kw))["error"] == "budget_exhausted"
    assert len(prompts) == 1


@pytest.mark.asyncio
async def test_connection_test_reports_missing_key_and_bad_answers(monkeypatch) -> None:
    saved: dict = {"d": ai.apply_update(ai.default_config(), {"provider": "openai"}, _Creds())}
    hass = _ai_hass(saved)
    kw = dict(credentials=_Creds(), opt_in=True, categories=["food"], today=TODAY, usable=False)
    assert (await ai.async_test(hass, **kw))["error"] == "no_key"

    async def chatty(_h, provider, model, key, prompt):
        return "I am not sure"

    monkeypatch.setattr(ai, "_call_http", chatty)
    saved["d"] = ai.apply_update(
        ai.default_config(), {"provider": "openai", "api_key": "k"}, _Creds()
    )
    kw["usable"] = True
    assert (await ai.async_test(hass, **kw))["error"] == "unparsable"

    async def boom(_h, provider, model, key, prompt):
        raise TimeoutError

    monkeypatch.setattr(ai, "_call_http", boom)
    assert (await ai.async_test(hass, **kw))["error"] == "timeout"


def test_results_view_counts_categories_and_lists_latest_first() -> None:
    cfg = ai.default_config()
    cfg["cache"] = {"a": "food", "b": "shopping", "c": "food"}
    view = ai.results_view(cfg, recent=2)
    assert view["by_category"] == {"food": 2, "shopping": 1}
    assert view["recent"] == [
        {"merchant": "c", "category": "food"},
        {"merchant": "b", "category": "shopping"},
    ]
    public = ai.public_view(cfg, TODAY, True)
    assert public["last_test"] is None and public["results"]["by_category"]["food"] == 2
    assert "key_enc" not in public


def test_merge_config_drops_malformed_outcomes() -> None:
    at = "2026-10-29T10:00:00"
    cfg = ai.merge_config({"last_run": "x", "last_test": {"at": at, "ok": 1, "error": ""}})
    assert cfg["last_run"] is None
    assert cfg["last_test"] == {"at": at, "ok": True, "category": None, "error": None}


# --- nicknames ----------------------------------------------------------------


def test_nicknames_keep_the_key_and_clear_when_empty() -> None:
    persons = [{"name": "Anna", "ha_users": []}, {"name": "Ben"}]
    nicks = wiz.validate_nicknames(
        [{"person": "Anna", "display_name": " Schatz "}, {"person": "Ben", "display_name": ""}],
        persons,
    )
    out = wiz.apply_nicknames(persons, nicks)
    assert out[0]["name"] == "Anna" and out[0]["display_name"] == "Schatz"
    assert "display_name" not in out[1]
    cleared = wiz.apply_nicknames(out, {"Anna": ""})
    assert "display_name" not in cleared[0]


@pytest.mark.parametrize(
    "raw", ["x", [{"person": "Zed", "display_name": "z"}], [{"person": "Anna", "display_name": "x" * 41}]]
)
def test_nickname_validation(raw) -> None:
    with pytest.raises(wiz.SetupError):
        wiz.validate_nicknames(raw, [{"name": "Anna"}])


def test_points_target_survives_state_merge() -> None:
    state = wiz.apply_update(wiz.default_state(), {})
    state["points_target"] = "counter.points"
    assert wiz._merge_state(state)["points_target"] == "counter.points"
