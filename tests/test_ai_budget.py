"""The monthly AI call budget (security model rule 6): default 100, hard cap 1000.

Pure helpers only: merge_config (stored file), usage_view / spend_call
(month rollover, cap reached) and validate_update (the PUT body).
"""

from __future__ import annotations

from datetime import date

import pytest

from custom_components.finance_dashboard import ai_provider as ai

DEC = date(2026, 12, 1)


def test_defaults():
    assert ai.DEFAULT_CAP == 100
    assert ai.HARD_CAP == 1000
    assert ai.merge_config(None)["budget_cap"] == ai.DEFAULT_CAP
    assert ai.merge_config({})["usage"] == {"month": "", "calls": 0}


def test_month_rollover_resets_the_count():
    cfg = ai.merge_config({"budget_cap": 2, "usage": {"month": "2026-11", "calls": 2}})
    view = ai.usage_view(cfg, DEC)
    assert view["month"] == "2026-12"
    assert view["calls"] == 0
    assert view["remaining"] == 2
    assert view["cap"] == 2
    assert view["hard_cap"] == ai.HARD_CAP


def test_spend_until_the_cap_is_reached():
    cfg = ai.merge_config({"budget_cap": 2, "usage": {"month": "2026-11", "calls": 2}})
    assert ai.spend_call(cfg, DEC) is True
    assert ai.spend_call(cfg, DEC) is True
    assert ai.spend_call(cfg, DEC) is False
    assert cfg["usage"] == {"month": "2026-12", "calls": 2}
    assert ai.usage_view(cfg, DEC)["remaining"] == 0


def test_same_month_counts_on():
    cfg = ai.merge_config({"budget_cap": 5, "usage": {"month": "2026-12", "calls": 4}})
    assert ai.usage_view(cfg, DEC)["remaining"] == 1
    assert ai.spend_call(cfg, DEC) is True
    assert ai.spend_call(cfg, DEC) is False


def test_zero_cap_allows_no_call():
    assert ai.validate_update({"budget_cap": 0}) == {"budget_cap": 0}
    cfg = ai.merge_config({"budget_cap": 0})
    assert cfg["budget_cap"] == 0
    assert ai.usage_view(cfg, DEC)["remaining"] == 0
    assert ai.spend_call(cfg, DEC) is False
    assert cfg["usage"]["calls"] == 0


@pytest.mark.parametrize("stored", [5000, 1001, -1, True, 1.5, "50", None])
def test_stored_cap_out_of_range_falls_back_to_default(stored):
    assert ai.merge_config({"budget_cap": stored})["budget_cap"] == ai.DEFAULT_CAP


def test_usage_view_never_exceeds_the_hard_cap():
    cfg = ai.merge_config({})
    cfg["budget_cap"] = 5000  # a config that bypassed merge_config
    view = ai.usage_view(cfg, DEC)
    assert view["cap"] == ai.HARD_CAP
    assert view["remaining"] == ai.HARD_CAP


def test_hard_cap_itself_is_valid():
    assert ai.validate_update({"budget_cap": ai.HARD_CAP}) == {"budget_cap": ai.HARD_CAP}
    assert ai.merge_config({"budget_cap": ai.HARD_CAP})["budget_cap"] == ai.HARD_CAP


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"budget_cap": 1001}, "invalid_budget_cap"),
        ({"budget_cap": -1}, "invalid_budget_cap"),
        ({"budget_cap": True}, "invalid_budget_cap"),
        ({"budget_cap": 1.5}, "invalid_budget_cap"),
        ({"budget_cap": "100"}, "invalid_budget_cap"),
        ({"provider": "evil"}, "invalid_provider"),
        ({"api_key": "a b"}, "invalid_api_key"),
        ({"api_key": 123}, "invalid_api_key"),
        ({"api_key": "k" * 401}, "invalid_api_key"),
        ({"model": "m" * 81}, "invalid_model"),
    ],
)
def test_validate_update_rejects(body, code):
    with pytest.raises(ai.AiError) as err:
        ai.validate_update(body)
    assert err.value.code == code


def test_validate_update_strips_the_key():
    assert ai.validate_update({"api_key": "  sk-test  "}) == {"api_key": "sk-test"}
