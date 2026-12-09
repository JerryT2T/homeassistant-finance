"""AI categorisation wiring: only leftovers, within the cap, opt-in, no amount/IBAN/date."""

from __future__ import annotations

import ast
import asyncio
import unicodedata
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from custom_components.finance_dashboard import ai_provider as ai
from custom_components.finance_dashboard.categorizer import TransactionCategorizer
from custom_components.finance_dashboard.manager._ownership import OwnershipMixin
from custom_components.finance_dashboard.manager._questions import QuestionsMixin
from custom_components.finance_dashboard.merchants import MerchantMemory, merchant_key
from custom_components.finance_dashboard.own_accounts import household_name_tokens
from tests.fakes import FakeStore

PKG = Path(__file__).resolve().parent.parent / "custom_components" / "finance_dashboard"


def _tx(creditor, amount=-10.0, remit="", lid="", chain=None, day=20):
    return {
        "bookingDate": f"2026-10-{day:02d}",
        "transactionAmount": {"amount": str(amount), "currency": "EUR"},
        "creditorName": creditor,
        "debtorName": "",
        "remittanceInformationUnstructured": remit,
        "_ledger_id": lid or f"{creditor}{amount}{day}",
        "_transfer_chain_id": chain,
        "_status": "booked",
    }


class _Mgr(QuestionsMixin):
    def __init__(self, txs, accounts=None):
        self._memory = MerchantMemory(store=FakeStore())
        self._categorizer = TransactionCategorizer(memory=self._memory)
        self._transactions = txs
        self._transfer_overrides = {}
        self._accounts = accounts or []
        self._demo_mode = False
        self._credential_manager = None
        self._hass = MagicMock()
        self._hass.data = {}
        self._hass.services.has_service.side_effect = lambda d, s: d == "ai_task"
        self._entry = MagicMock()
        self.derived = 0
        self._derive_from_ledger()

    def _derive_from_ledger(self, _o=None):
        self.derived += 1
        for t in self._transactions:
            t["category"], t["_owner_override"] = self._categorizer.resolve(t)


class _Env:
    """In-memory AI config + wizard state; records every prompt sent."""

    def __init__(self, opt_in=True, cap=100, answer="groceries", **cfg):
        self.cfg = ai.merge_config({"budget_cap": cap, **cfg})
        self.opt_in = opt_in
        self.answer = answer
        self.prompts: list[str] = []

    async def load_cfg(self, _hass):
        return ai.merge_config(self.cfg)

    async def save_cfg(self, _hass, cfg):
        self.cfg = ai.merge_config(cfg)

    async def granted(self, _hass, purpose):
        assert purpose == "categorize"
        return self.opt_in

    async def call_ha(self, _hass, _agent, prompt):
        self.prompts.append(prompt)
        return self.answer


def _run(mgr, env):
    with (
        patch.object(ai, "async_load_config", env.load_cfg),
        patch.object(ai, "async_save_config", env.save_cfg),
        patch.object(ai, "_call_ha", env.call_ha),
        patch("custom_components.finance_dashboard.ai_consent.async_granted", env.granted),
    ):
        return asyncio.run(mgr._async_ai_categorize())


def test_rules_and_memory_win_ai_only_for_leftovers() -> None:
    mgr = _Mgr([
        _tx("REWE Markt", -40),                 # keyword rule -> food
        _tx("Zorblax Quux", -30, lid="m"),      # unknown -> AI
        _tx("Taught Place", -20, lid="t"),      # user memory
    ])
    mgr._memory.learn_merchant("taught place", "leisure")
    mgr._derive_from_ledger()
    env = _Env()
    assert _run(mgr, env) == 1
    assert len(env.prompts) == 1 and "Zorblax Quux" in env.prompts[0]
    assert "REWE" not in env.prompts[0] and "Taught" not in env.prompts[0]
    rule = mgr._memory.known_merchants()["zorblax quux"]
    assert rule == {"category": "groceries", "source": "ai"} or rule["source"] == "ai"
    cats = {t["creditorName"]: t["category"] for t in mgr._transactions}
    assert cats["Zorblax Quux"] != "other" and cats["Taught Place"] == "leisure"
    assert env.cfg["cache"]["zorblax quux"] == rule["category"]


def test_user_answer_overrides_ai_entry() -> None:
    mgr = _Mgr([_tx("Zorblax Quux", -30, lid="m")])
    _run(mgr, _Env())
    mgr._memory.learn_merchant("zorblax quux", "leisure")
    assert mgr._memory.known_merchants()["zorblax quux"] == {"category": "leisure"}
    # and the AI never replaces a user rule
    assert mgr._memory.learn_ai_merchant("zorblax quux", "groceries") is False


def test_cap_respected_highest_impact_first() -> None:
    txs = [_tx("Zorblax Small", -5), _tx("Zorblax Big", -500), _tx("Zorblax Mid", -50)]
    mgr = _Mgr(txs)
    env = _Env(cap=2)
    assert _run(mgr, env) == 2
    assert len(env.prompts) == 2
    assert "Zorblax Big" in env.prompts[0] and "Zorblax Mid" in env.prompts[1]
    assert env.cfg["usage"]["calls"] == 2
    # a second pass in the same session makes no further call
    assert _run(mgr, env) == 0
    assert len(env.prompts) == 2


def test_opt_out_makes_zero_calls() -> None:
    mgr = _Mgr([_tx("Zorblax Quux", -30)])
    env = _Env(opt_in=False)
    assert _run(mgr, env) == 0
    assert env.prompts == [] and env.cfg["usage"]["calls"] == 0


def test_unusable_provider_makes_zero_calls() -> None:
    mgr = _Mgr([_tx("Zorblax Quux", -30)])
    env = _Env(provider="xai")  # keyed provider without a key
    assert _run(mgr, env) == 0
    assert env.prompts == []


def test_skips_income_chains_own_names_cache_and_invalid_answers() -> None:
    accounts = [{"name": "Jeremy Treder"}]
    mgr = _Mgr(
        [
            _tx("Jeremy Tim Treder", -300),           # own name
            _tx("Chainquux Inc", -80, chain="c1"),       # transfer chain
            _tx("Cachedquux Inc", -70),                  # in AI cache: learned, no call
            _tx("Refundquux Inc", +60),                  # income side
            _tx("Oddquux Inc", -20),                     # answer is not a category
        ],
        accounts,
    )
    env = _Env(answer="blorp", cache={"cachedquux": "groceries"})
    assert _run(mgr, env) == 1  # the cached merchant, without a call
    assert len(env.prompts) == 1 and "Oddquux Inc" in env.prompts[0]
    assert mgr._memory.known_merchants()["cachedquux"]["category"] == "groceries"
    assert "oddquux" not in mgr._memory.known_merchants()
    # a failed answer is not retried within the session
    assert _run(mgr, env) == 0 and len(env.prompts) == 1


def test_cached_answers_are_learned_even_when_the_budget_is_used_up() -> None:
    mgr = _Mgr([_tx("Cachedquux Inc", -70), _tx("Newquux Inc", -50)])
    env = _Env(cap=0, cache={"cachedquux": "groceries"})
    assert _run(mgr, env) == 1
    assert env.prompts == []
    assert mgr._memory.known_merchants()["cachedquux"]["category"] == "groceries"
    assert "newquux" not in mgr._memory.known_merchants()


def test_payload_has_no_amount_iban_or_date() -> None:
    mgr = _Mgr([
        _tx(
            "Zorblax Quux",
            -1234.56,
            remit="Rechnung 2026-10-20 DE89370400440532013000 EUR 1234,56 vom 20.10.2026",
        )
    ])
    env = _Env()
    _run(mgr, env)
    prompt = env.prompts[0]
    for needle in ("1234", "DE89", "2026", "20.10", "0532013000"):
        assert needle not in prompt
    assert "Zorblax Quux" in prompt



@pytest.mark.parametrize(
    ("remittance", "gone"),
    [
        ("Miete 950 EUR Oktober", "950"),
        ("Abschlag 85 EUR", "85"),
        ("Rate 12,5 EUR", "12"),
        ("Kauf 1.234 EUR", "4"),  # a thousands separator must not leave "4" behind
        ("EUR 45 Gutschrift", "45"),
        ("Beitrag 10/2026", "2026"),
        ("Oktober 2026", "2026"),
        ("Zahlung -12,34 €", "34"),
        ("Rechnung DE89370400440532013000 EUR 1234,56", "56"),
    ],
)
def test_payload_drops_whole_amounts_and_month_year_dates(remittance, gone) -> None:
    payload = ai.build_payload("Vermieter GmbH", remittance)
    assert gone not in payload["remittance"]
    assert not any(ch.isdigit() for ch in payload["remittance"])


@pytest.mark.parametrize("text", ["Netflix Abo", "1&1 Telecom", "24/7 Fitness", "Kd 4711"])
def test_payload_keeps_text_that_is_no_amount_or_date(text) -> None:
    assert ai.build_payload(text, text) == {"merchant": text, "remittance": text}


def test_payload_masks_household_names_as_whole_words() -> None:
    names = {"max beispiel", "max", "beispiel", "lisa"}
    payload = ai.build_payload("Stadtwerke", "Abschlag Kd 4711 Max Beispiel, Lisa", names=names)
    low = payload["remittance"].lower()
    assert "beispiel" not in low and "max" not in low and "lisa" not in low
    assert payload["remittance"].startswith("Abschlag Kd 4711 [NAME]")
    # a name inside another word is no name: "Maxi" and "Elisabeth" stay
    kept = ai.build_payload("Maxi Markt", "Elisabeth-Apotheke", names=names)
    assert kept == {"merchant": "Maxi Markt", "remittance": "Elisabeth-Apotheke"}


def test_person_names_never_reach_the_prompt() -> None:
    mgr = _Mgr([_tx("Zorblax Quux", -80, remit="Rechnung Lisa Beispiel Kd 4711")])
    mgr.persons = [{"name": "Lisa Beispiel", "display_name": "Lisa"}]
    env = _Env()
    _run(mgr, env)
    prompt = env.prompts[0]
    assert "Lisa" not in prompt and "Beispiel" not in prompt
    assert "Zorblax Quux" in prompt and "[NAME]" in prompt


def test_payload_masks_transliterated_names() -> None:
    """SEPA text writes "MUELLER JOERG" for Jörg Müller; both spellings are masked."""
    names = household_name_tokens([{"name": "Jörg Müller", "display_name": "Jörg"}], [])
    upper = ai.build_payload("X", "Miete MUELLER JOERG", names=names)
    assert upper["remittance"] == "Miete [NAME] [NAME]"
    mixed = ai.build_payload("X", "Miete Joerg Mueller", names=names)["remittance"].lower()
    assert "joerg" not in mixed and "mueller" not in mixed
    # umlaut dropped by a character-set conversion
    dropped = ai.build_payload("X", "Miete MULLER JORG", names=names)
    assert dropped["remittance"] == "Miete [NAME] [NAME]"
    # decomposed umlaut (NFD) in the text and in the configured name
    nfd = unicodedata.normalize("NFD", "Miete Müller Jörg")
    assert ai.build_payload("X", nfd, names=names)["remittance"] == "Miete [NAME] [NAME]"
    assert ai.mask_names("Miete Müller", {unicodedata.normalize("NFD", "müller")}) == (
        "Miete [NAME]"
    )
    # either direction: the configured spelling may be the transliterated one
    assert ai.mask_names("WEISS Taschengeld", {"weiß"}) == "[NAME] Taschengeld"
    assert ai.mask_names("Müller", {"mueller"}) == "[NAME]"
    # still whole words only
    assert ai.mask_names("Muellerstrasse", {"müller"}) == "Muellerstrasse"


class _ReviewMgr(OwnershipMixin):
    """Just enough manager for :meth:`OwnershipMixin.async_ai_review_pass`."""

    def __init__(self, txs, persons):
        self._memory = MerchantMemory(store=FakeStore())
        self._demo_mode = False
        self._transactions = txs
        self._accounts = []
        self.persons = persons
        self._credential_manager = None
        self._hass = MagicMock()
        self._hass.data = {}
        self._hass.services.has_service.side_effect = lambda d, s: (d, s) == (
            "ai_task",
            "generate_data",
        )
        self.applied = 0

    async def async_apply_owner_change(self):
        self.applied += 1


def test_review_pass_never_sends_person_names() -> None:
    """The review pass builds its own payload; it must mask names like the inbox does."""
    tx = _tx("Zorblax Quux", -80, remit="Rechnung Lisa Beispiel Kd 4711")
    mgr = _ReviewMgr([tx], [{"name": "Lisa Beispiel", "display_name": "Lisa"}])
    env = _Env()
    prompts: list[str] = []

    async def ask_raw(_hass, _cfg, _key, prompt, _max_tokens=ai.DEFAULT_MAX_TOKENS):
        prompts.append(prompt)
        return "groceries shared", None

    with (
        patch.object(ai, "async_load_config", env.load_cfg),
        patch.object(ai, "async_save_config", env.save_cfg),
        patch.object(ai, "_ask_raw", ask_raw),
        patch("custom_components.finance_dashboard.ai_consent.async_granted", env.granted),
    ):
        out = asyncio.run(mgr.async_ai_review_pass([merchant_key(tx)]))
    assert out["reason"] is None and out["asked"] == 1
    assert len(prompts) == 1
    prompt = prompts[0]
    assert "Zorblax Quux" in prompt and "[NAME]" in prompt
    assert "Lisa" not in prompt and "Beispiel" not in prompt

def test_schedule_is_background_and_single_flight() -> None:
    mgr = _Mgr([_tx("Zorblax Quux", -30)])
    task = MagicMock()
    task.done.return_value = False
    mgr._entry.async_create_background_task.side_effect = (
        lambda hass, coro, name: (coro.close(), task)[1]
    )
    mgr.schedule_ai_categorization()
    mgr.schedule_ai_categorization()  # still running -> no second task
    assert mgr._entry.async_create_background_task.call_count == 1


def test_schedule_task_is_owned_by_the_config_entry() -> None:
    """HA cancels an entry-owned task on unload/reload; a hass task would outlive it."""
    mgr = _Mgr([_tx("Zorblax Quux", -30)])
    mgr._entry.async_create_background_task.side_effect = (
        lambda hass, coro, name: (coro.close(), MagicMock())[1]
    )
    mgr.schedule_ai_categorization()
    mgr._entry.async_create_background_task.assert_called_once()
    hass_arg, _coro, name = mgr._entry.async_create_background_task.call_args.args
    assert hass_arg is mgr._hass
    assert name == "finance_dashboard_ai_categorize"
    mgr._hass.async_create_background_task.assert_not_called()


def test_schedule_never_raises() -> None:
    mgr = _Mgr([])
    mgr._entry.async_create_background_task.side_effect = RuntimeError("boom")
    mgr.schedule_ai_categorization()


@pytest.mark.parametrize(
    ("rel", "expect"),
    [("manager/_persistence.py", 1), ("manager/_refresh.py", 1)],
)
def test_ai_pass_is_triggered_only_from_derive_and_import_paths(rel, expect) -> None:
    src = (PKG / rel).read_text(encoding="utf-8")
    assert src.count("schedule_ai_categorization()") == expect
    callers = []
    for path in PKG.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Attribute) and node.attr in (
                "schedule_ai_categorization",
                "_async_ai_categorize",
            ):
                callers.append(path.relative_to(PKG).as_posix())
    assert not any(c.startswith("api/") or c in ("home.py", "coordinator.py") for c in callers)
