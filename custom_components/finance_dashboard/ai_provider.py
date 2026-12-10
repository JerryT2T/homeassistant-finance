"""Opt-in AI categorisation: provider settings, monthly call budget, merchant cache.

Rules (CLAUDE.md security rule 6, product-concept § AI categorisation):

* per purpose consent only (``ai_consent.py``); nothing is sent otherwise, and the
  unattended categorisation reads it again right before every single call
* provider: Home Assistant's own AI first (``ha``), or an own API key for xAI
  (Grok), Anthropic (Claude) or OpenAI (ChatGPT)
* payload is ONLY merchant + remittance text - never amount, IBAN, date or a
  person's name; both are scrubbed of IBAN-, date-, amount- and long-number-
  looking text, and the household's own names become ``[NAME]``, first
* a user-set budget (default ``DEFAULT_CAP``, at most ``HARD_CAP``) of calls per
  calendar month (persisted, resets monthly);
  an attempt counts, a failed call is not retried; a request the provider
  rejects as invalid (HTTP 4xx) is given back
* a Home Assistant conversation agent that can control devices is never used:
  bank texts come from third parties (:func:`conversation_agent_safe`)
* results are cached per merchant permanently
* the API key is Fernet-encrypted (credential manager) in its own Store and is
  never logged or returned by any endpoint
"""

from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
from collections.abc import Callable
from datetime import date
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .iban_mask import mask_ibans

_LOGGER = logging.getLogger(__name__)

STORAGE_KEY = f"{DOMAIN}.ai_provider"
STORAGE_VERSION = 1
HARD_CAP = 1000  # user-settable monthly budget, at most this many calls
DEFAULT_CAP = 100
REQUEST_TIMEOUT = 20
MAX_REMITTANCE = 140
MAX_MERCHANT = 80
MAX_CACHE = 5000
DEFAULT_MAX_TOKENS = 20

PROVIDER_HA = "ha"
# provider -> (endpoint, default model). The default models are cheap, current
# aliases of each vendor and stay user-configurable.
PROVIDERS: dict[str, tuple[str, str]] = {
    PROVIDER_HA: ("", ""),
    "xai": ("https://api.x.ai/v1/chat/completions", "grok-4-fast"),
    "anthropic": ("https://api.anthropic.com/v1/messages", "claude-haiku-4-5"),
    "openai": ("https://api.openai.com/v1/chat/completions", "gpt-5-mini"),
}
KEYED = ("xai", "anthropic", "openai")

_DATE = re.compile(r"\b\d{1,4}[./-]\d{1,2}[./-]\d{1,4}\b")
_LONG_NUM = re.compile(r"\d[\d.,\s]{4,}\d")
# A whole number, thousands groups included, so "1.234" is never cut to "4".
_NUM = r"(?<![\w.,])[-+]?(?:\d{1,3}(?:[.,]\d{3})+|\d+)(?:[.,]\d{1,2})?(?![.,]?\d)"
_CURRENCY = r"(?:eur|euro|€)"
# Any number next to a currency marker ("950 EUR", "EUR 45", "12,5 €")...
_AMOUNT = re.compile(
    rf"{_NUM}\s?{_CURRENCY}(?![a-z])|(?<![a-z]){_CURRENCY}\s?{_NUM}", re.I
)
# ...and any decimal number without one ("12,50", "1.234,56").
_DECIMAL = re.compile(
    r"(?<![\w.,])[-+]?(?:\d{1,3}(?:[.,]\d{3})+|\d+)[.,]\d{1,2}(?![.,]?\d)"
)
# Month/year ("10/2026", "03.26") and a month name with a year ("Oktober 2026").
_MONTH_YEAR = re.compile(r"\b\d{1,2}[./-]\d{2,4}\b")
_MONTH_NAME_YEAR = re.compile(
    r"\b((?:jan(?:uar|uary)?|feb(?:ruar|ruary)?|m(?:ä|ae)rz|mar(?:ch)?|apr(?:il)?|mai|may"
    r"|jun[ei]?|jul[iy]?|aug(?:ust)?|sep(?:t(?:ember)?)?|okt(?:ober)?|oct(?:ober)?"
    r"|nov(?:ember)?|de[cz](?:ember)?)\.?)\s?(?:\d{4}|\d{2})\b",
    re.I,
)
# Name particles that are no name on their own ("von", "van der").
_NAME_STOPWORDS = frozenset(
    {"von", "van", "der", "den", "del", "dos", "und", "vom", "zur", "ten", "ter"}
)
NAME_PLACEHOLDER = "[NAME]"


ERR_REJECTED = "rejected"  # the provider refused the request itself (model, key, parameters)


# Merchants refused one after the other before a pass takes the provider, not the
# text of one booking, for the reason and stops.
MAX_REFUSALS = 2


class AiError(ValueError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or code


def default_config() -> dict[str, Any]:
    return {
        "provider": PROVIDER_HA,
        "model": "",
        "ha_agent": "",
        "budget_cap": DEFAULT_CAP,
        "key_enc": "",
        "usage": {"month": "", "calls": 0},
        "cache": {},
        "tendency": {},
        "last_run": None,
        "last_test": None,
    }


def month_key(today: date) -> str:
    return f"{today.year}-{today.month:02d}"


def sanitize(text: str, limit: int) -> str:
    """Strip IBANs, dates, amounts and long numbers; collapse whitespace; truncate.

    Amounts go before IBANs: the spaced-IBAN pattern would otherwise swallow
    "EUR 1234" behind an IBAN and leave ",56" of the amount behind.
    """
    for pattern in (_DATE, _AMOUNT, _DECIMAL):
        text = pattern.sub(" ", text)
    text = mask_ibans(text, " ")  # stops at the IBAN: "… 0130 00 Juni" keeps "Juni"
    for pattern in (_MONTH_YEAR, _LONG_NUM):
        text = pattern.sub(" ", text)
    text = _MONTH_NAME_YEAR.sub(lambda m: f"{m.group(1)} ", text)  # the month alone is no date
    return " ".join(text.split())[:limit]


# Every spelling of a German letter: SEPA text is mostly transliterated
# ("MUELLER JOERG", "WEISS") or has the umlaut dropped by a character-set
# conversion ("MULLER JORG"); the configured name mostly is neither ("Müller").
_TRANSLIT = {
    "ä": "(?:ä|ae|a)", "ae": "(?:ä|ae|a)",
    "ö": "(?:ö|oe|o)", "oe": "(?:ö|oe|o)",
    "ü": "(?:ü|ue|u)", "ue": "(?:ü|ue|u)",
    "ß": "(?:ß|ss)", "ss": "(?:ß|ss)",
}


def _nfc(text: str) -> str:
    """Composed form, so a decomposed "u + combining diaeresis" is one ``ü``."""
    return unicodedata.normalize("NFC", text)


def _name_regex(name: str) -> str:
    """One lower-cased name as a regex that matches every spelling of ä/ö/ü/ß."""
    out: list[str] = []
    i = 0
    while i < len(name):
        pair = name[i : i + 2]
        if pair in _TRANSLIT:
            out.append(_TRANSLIT[pair])
            i += 2
        elif name[i] in _TRANSLIT:
            out.append(_TRANSLIT[name[i]])
            i += 1
        elif name[i].isspace():
            out.append(r"\s+")
            i += 1
        else:
            out.append(re.escape(name[i]))
            i += 1
    return "".join(out)


def _name_pattern(names: Any) -> re.Pattern[str] | None:
    """One whole-word, case-insensitive pattern for every name, longest first.

    "Müller" also matches "MUELLER" and "MULLER", and "mueller" also matches
    "Müller", so a transliterated remittance never carries a household name
    out. The text must be NFC-normalised before matching (:func:`_nfc`).
    """
    words = {
        " ".join(_nfc(n).lower().split())
        for n in names or ()
        if isinstance(n, str)
    }
    words = {w for w in words if len(w) >= 3 and w not in _NAME_STOPWORDS}
    if not words:
        return None
    alts = [_name_regex(w) for w in sorted(words, key=len, reverse=True)]
    return re.compile(rf"(?<!\w)(?:{'|'.join(alts)})(?!\w)", re.I)


def mask_names(text: str, names: Any) -> str:
    """Replace the household's own names with ``[NAME]`` (whole words only)."""
    pattern = _name_pattern(names)
    return pattern.sub(NAME_PLACEHOLDER, _nfc(text)) if pattern else text


def build_payload(merchant: str, remittance: str, *, names: Any = ()) -> dict[str, str]:
    """The ONLY data that ever leaves the system.

    ``names`` are the household's own names and their parts
    (:func:`own_accounts.household_name_tokens`); they are masked before
    anything is truncated, so a name in a remittance never reaches a provider.
    """
    pattern = _name_pattern(names)

    def _clean(text: str, limit: int) -> str:
        text = _nfc(str(text or ""))
        if pattern is not None:
            text = pattern.sub(NAME_PLACEHOLDER, text)
        return sanitize(text, limit)

    return {
        "merchant": _clean(merchant, MAX_MERCHANT),
        "remittance": _clean(remittance, MAX_REMITTANCE),
    }


TENDENCIES = ("shared", "personal")


def build_prompt(payload: dict[str, str], categories: list[str]) -> str:
    return (
        "Classify a bank-statement merchant into exactly one category. "
        f"Allowed categories: {', '.join(categories)}. "
        "Then say whether the purchase usually serves the whole household (shared) "
        "or one person alone (personal). "
        "Answer with the category slug, a space, then shared or personal.\n"
        f"Merchant: {payload['merchant']}\nPurpose: {payload['remittance']}"
    )


def parse_category(text: str, categories: list[str]) -> str | None:
    """First allowed category slug found in the model answer."""
    answer = (text or "").strip().lower()
    for cat in categories:
        if re.search(rf"(?<![a-z_]){re.escape(cat)}(?![a-z_])", answer):
            return cat
    return None


def parse_tendency(text: str) -> str | None:
    """``shared`` / ``personal`` from the model answer (the last one named wins)."""
    found = re.findall(r"(?<![a-z_])(shared|personal)(?![a-z_])", (text or "").lower())
    return found[-1] if found else None


# ---------------------------------------------------------------------------
# Config + budget (pure)
# ---------------------------------------------------------------------------


def merge_config(raw: Any) -> dict[str, Any]:
    cfg = default_config()
    if not isinstance(raw, dict):
        return cfg
    if raw.get("provider") in PROVIDERS:
        cfg["provider"] = raw["provider"]
    cfg["model"] = str(raw.get("model") or "")[:80]
    cfg["ha_agent"] = str(raw.get("ha_agent") or "")[:120]
    cap = raw.get("budget_cap")
    if isinstance(cap, int) and not isinstance(cap, bool) and 0 <= cap <= HARD_CAP:
        cfg["budget_cap"] = cap
    cfg["key_enc"] = str(raw.get("key_enc") or "")
    usage = raw.get("usage")
    if isinstance(usage, dict):
        cfg["usage"] = {
            "month": str(usage.get("month") or ""),
            "calls": max(0, int(usage.get("calls") or 0)),
        }
    cache = raw.get("cache")
    cfg["cache"] = {str(k): str(v) for k, v in cache.items()} if isinstance(cache, dict) else {}
    tendency = raw.get("tendency")
    cfg["tendency"] = (
        {str(k): str(v) for k, v in tendency.items() if v in TENDENCIES}
        if isinstance(tendency, dict)
        else {}
    )
    for key in ("last_run", "last_test"):
        cfg[key] = _merge_outcome(raw.get(key))
    return cfg


def _merge_outcome(raw: Any) -> dict[str, Any] | None:
    """A stored call outcome: when, whether it worked, the category or an error code."""
    if not isinstance(raw, dict) or not raw.get("at"):
        return None
    return {
        "at": str(raw["at"]),
        "ok": bool(raw.get("ok")),
        "category": str(raw.get("category") or "") or None,
        "error": str(raw.get("error") or "") or None,
    }


def outcome(at: str, category: str | None, error: str | None) -> dict[str, Any]:
    return {"at": at, "ok": bool(category), "category": category, "error": error}


def results_view(cfg: dict[str, Any], recent: int = 8) -> dict[str, Any]:
    """What the AI has learned so far: merchants per category and the latest ones."""
    by_category: dict[str, int] = {}
    for category in cfg["cache"].values():
        by_category[category] = by_category.get(category, 0) + 1
    latest = list(cfg["cache"].items())[-recent:][::-1]
    return {
        "by_category": dict(sorted(by_category.items(), key=lambda kv: (-kv[1], kv[0]))),
        "recent": [{"merchant": m, "category": c} for m, c in latest],
    }


def usage_view(cfg: dict[str, Any], today: date) -> dict[str, Any]:
    """Calls this month, the cap and what is left (rolls over on a new month)."""
    month = month_key(today)
    used = cfg["usage"]["calls"] if cfg["usage"]["month"] == month else 0
    cap = min(int(cfg["budget_cap"]), HARD_CAP)
    return {
        "month": month,
        "calls": used,
        "cap": cap,
        "hard_cap": HARD_CAP,
        "remaining": max(0, cap - used),
    }


def spend_call(cfg: dict[str, Any], today: date) -> bool:
    """Reserve one call; False when the monthly cap is reached."""
    view = usage_view(cfg, today)
    if view["remaining"] <= 0:
        return False
    cfg["usage"] = {"month": view["month"], "calls": view["calls"] + 1}
    return True


def refund_call(cfg: dict[str, Any], month: str) -> bool:
    """Give back one call spent in ``month``; False when there is none to give back."""
    usage = cfg["usage"]
    if usage["month"] != month or usage["calls"] <= 0:
        return False
    usage["calls"] -= 1
    return True


def validate_update(body: dict[str, Any]) -> dict[str, Any]:
    """Validate the PUT body; returns only the keys to change. Raises :class:`AiError`."""
    out: dict[str, Any] = {}
    if "provider" in body:
        if body["provider"] not in PROVIDERS:
            raise AiError("invalid_provider", "provider must be ha, xai, anthropic or openai")
        out["provider"] = body["provider"]
    for key, limit in (("model", 80), ("ha_agent", 120)):
        if key in body:
            if not isinstance(body[key], str) or len(body[key]) > limit:
                raise AiError(f"invalid_{key}", f"{key} must be a short string")
            out[key] = body[key].strip()
    if "budget_cap" in body:
        cap = body["budget_cap"]
        if isinstance(cap, bool) or not isinstance(cap, int) or not 0 <= cap <= HARD_CAP:
            raise AiError("invalid_budget_cap", f"budget_cap must be an integer 0-{HARD_CAP}")
        out["budget_cap"] = cap
    if "api_key" in body:
        key = body["api_key"]
        if not isinstance(key, str) or len(key) > 400 or any(c.isspace() for c in key.strip()):
            raise AiError("invalid_api_key", "api_key must be a string without whitespace")
        out["api_key"] = key.strip()
    return out


# ---------------------------------------------------------------------------
# Persistence + key
# ---------------------------------------------------------------------------


def _store(hass: HomeAssistant) -> Store:
    data = hass.data.setdefault(DOMAIN, {})
    store = data.get("_ai_provider_store")
    if store is None:
        store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        data["_ai_provider_store"] = store
    return store


async def async_load_config(hass: HomeAssistant) -> dict[str, Any]:
    try:
        raw = await _store(hass).async_load()
    except Exception:  # noqa: BLE001 - a broken file must not block setup
        raw = None
    return merge_config(raw)


async def async_save_config(hass: HomeAssistant, cfg: dict[str, Any]) -> None:
    await _store(hass).async_save(cfg)


def _cfg_lock(hass: HomeAssistant) -> asyncio.Lock:
    """One lock per HA instance around every read-modify-write of the AI config."""
    data = getattr(hass, "data", None)
    bucket = data.setdefault(DOMAIN, {}) if isinstance(data, dict) else None
    if not isinstance(bucket, dict):
        return asyncio.Lock()  # no shared state to guard (a bare test double)
    lock = bucket.get("_ai_cfg_lock")
    if not isinstance(lock, asyncio.Lock):
        lock = bucket["_ai_cfg_lock"] = asyncio.Lock()
    return lock


async def async_update_config(
    hass: HomeAssistant, fn: Callable[[dict[str, Any]], Any]
) -> dict[str, Any] | None:
    """Load, change and save the AI config as one step; the saved config, or None.

    ``fn`` gets the freshly loaded config and changes it in place, returns a
    replacement dict, or returns ``False`` to save nothing. Never await a
    provider call inside ``fn``: a config read before a call that takes
    seconds and saved after it would bring back a key removed meanwhile and
    lose the calls other purposes counted.
    """
    async with _cfg_lock(hass):
        cfg = await async_load_config(hass)
        result = fn(cfg)
        if result is False:
            return None
        if isinstance(result, dict):
            cfg = result
        await async_save_config(hass, cfg)
        return cfg


async def _async_reserve_call(
    hass: HomeAssistant, credentials: Any, today: date
) -> tuple[dict[str, Any] | None, str | None, str | None]:
    """Spend one call on the current config: ``(cfg, key, None)`` or ``(None, None, error)``.

    Key and provider are read from the config the spend is saved into, so a
    key removed or a cap lowered while another call ran is respected.
    """
    got: dict[str, Any] = {}

    def _spend(cfg: dict[str, Any]) -> bool | None:
        key = None
        if cfg["provider"] in KEYED:
            key = read_key(cfg, credentials)
            if not key:
                got["error"] = "no_key"
                return False
        if not spend_call(cfg, today):
            got["error"] = "budget_exhausted"
            return False
        got["key"] = key
        return None

    cfg = await async_update_config(hass, _spend)
    if cfg is None:
        return None, None, got.get("error", "budget_exhausted")
    return cfg, got.get("key"), None


def apply_update(cfg: dict[str, Any], changes: dict[str, Any], credentials: Any) -> dict[str, Any]:
    """New config with ``changes`` applied; the key is encrypted, never kept plain."""
    new = merge_config(cfg)
    for key in ("provider", "model", "ha_agent", "budget_cap"):
        if key in changes:
            new[key] = changes[key]
    if "api_key" in changes:
        key = changes["api_key"]
        if key and credentials is None:
            raise AiError("unavailable", "Credential store not ready")
        new["key_enc"] = credentials.encrypt_json({"k": key}) if key else ""
    return new


def read_key(cfg: dict[str, Any], credentials: Any) -> str | None:
    if not cfg["key_enc"] or credentials is None:
        return None
    try:
        return str(credentials.decrypt_json(cfg["key_enc"]).get("k") or "") or None
    except Exception:  # noqa: BLE001 - lost key / damaged token
        _LOGGER.warning("Stored AI key could not be decrypted")
        return None


def public_view(cfg: dict[str, Any], today: date, opt_in: bool) -> dict[str, Any]:
    """What GET returns - the key itself is never part of it."""
    provider = cfg["provider"]
    return {
        "opt_in": opt_in,
        "provider": provider,
        "model": cfg["model"],
        "effective_model": cfg["model"] or PROVIDERS[provider][1],
        "ha_agent": cfg["ha_agent"],
        "has_key": bool(cfg["key_enc"]),
        "budget": usage_view(cfg, today),
        "cached_merchants": len(cfg["cache"]),
        "last_run": cfg["last_run"],
        "last_test": cfg["last_test"],
        "results": results_view(cfg),
        "providers": [
            {
                "id": p,
                "needs_key": p in KEYED,
                "default_model": m,
                "host": endpoint.split("/")[2] if endpoint else "",
            }
            for p, (endpoint, m) in PROVIDERS.items()
        ],
    }


# ---------------------------------------------------------------------------
# Candidate selection + usability (pure)
# ---------------------------------------------------------------------------

NEVER_AI = (
    "other",
    "transfers",
    "income",
    "income_work",
    "income_state",
    "income_capital",
    "income_refund",
    "income_private",
)


# homeassistant.components.conversation.ConversationEntityFeature.CONTROL
_AGENT_CAN_CONTROL = 1


def conversation_agent_safe(hass: HomeAssistant, agent: str) -> bool:
    """Whether ``agent`` may get bank text: an existing conversation entity without device control.

    Merchant and remittance text are written by whoever pays or is paid, so an
    agent with tools could be told to act on the home. Anything that cannot be
    checked (no agent chosen, no state, an old entry id) counts as unsafe.
    """
    if not isinstance(agent, str) or not agent.startswith("conversation."):
        return False
    if not hass.services.has_service("conversation", "process"):
        return False
    state = hass.states.get(agent)
    if state is None:
        return False
    try:
        features = int(state.attributes.get("supported_features") or 0)
    except (TypeError, ValueError):
        return False
    return not features & _AGENT_CAN_CONTROL


def provider_usable(
    cfg: dict[str, Any], *, has_key: bool, has_ai_task: bool, has_conversation: bool
) -> bool:
    """A provider is usable when HA has a configured agent, or an own key is stored.

    ``has_conversation`` is :func:`conversation_agent_safe` of the configured agent.
    """
    if cfg["provider"] in KEYED:
        return has_key
    if has_ai_task:  # AI Task falls back to the agent chosen in HA's AI settings
        return True
    return has_conversation and bool(cfg["ha_agent"])


def select_candidates(
    transactions: list[dict[str, Any]],
    *,
    key_of: Any,
    counterparty_of: Any,
    own_names: Any,
    is_own: Any,
    skip: set[str] | frozenset[str],
    has_rule: Any = None,
) -> list[dict[str, Any]]:
    """Merchants worth asking the AI about, highest euro impact first.

    Only booked expenses still in ``other`` outside transfer chains and not
    paid to the household itself; ``skip`` = AI cache + merchants already tried.
    Each result carries ``id``, ``merchant`` and ``remittance`` (what the
    payload may contain) plus the internal ``total`` used for the ordering.
    """
    groups: dict[str, dict[str, Any]] = {}
    for tx in transactions:
        if tx.get("category") != "other" or tx.get("_transfer_chain_id"):
            continue
        try:
            amount = float((tx.get("transactionAmount") or {}).get("amount", 0) or 0)
        except (TypeError, ValueError):
            continue
        if amount >= 0:
            continue
        key = key_of(tx)
        if not key or key in skip or (has_rule and has_rule(key)):
            continue
        name = counterparty_of(tx)
        if is_own(name.lower(), own_names):
            continue
        g = groups.setdefault(
            key, {"id": key, "merchant": name or key, "remittance": "", "total": 0.0}
        )
        g["total"] += abs(amount)
        if not g["remittance"]:
            g["remittance"] = str(tx.get("remittanceInformationUnstructured") or "")
    return sorted(groups.values(), key=lambda g: (-g["total"], g["id"]))


# ---------------------------------------------------------------------------
# Provider calls
# ---------------------------------------------------------------------------


# HTTP 4xx that says nothing about the request itself: worth another try later.
_TRANSIENT_4XX = (408, 429)
# OpenAI models that think before they answer, inside the same token limit.
_REASONING_MODEL = re.compile(r"^(?:gpt-5|o\d)")
_REASONING_TOKENS = 1000


def request_body(provider: str, model: str, prompt: str, max_tokens: int) -> dict[str, Any]:
    """The JSON body of one call; only what the provider's API accepts."""
    body: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
    }
    if provider == "openai":
        # GPT-5 and the o-series reject max_tokens and any temperature but their own.
        body["max_completion_tokens"] = max_tokens
        if _REASONING_MODEL.match(model) and "-chat" not in model:
            body["max_completion_tokens"] = max(max_tokens + _REASONING_TOKENS, 1024)
            if "-pro" not in model:  # the pro models only think hard
                body["reasoning_effort"] = "low"
        return body
    body["max_tokens"] = max_tokens
    if provider != "anthropic":
        body["temperature"] = 0
    return body


async def _call_http(
    hass: HomeAssistant,
    provider: str,
    model: str,
    key: str,
    prompt: str,
    max_tokens: int = DEFAULT_MAX_TOKENS,
) -> str | None:
    """The answer text; None on a provider error. Raises :class:`AiError` ``rejected``."""
    endpoint = PROVIDERS[provider][0]
    session = async_get_clientsession(hass)
    if provider == "anthropic":
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
    else:  # OpenAI-compatible (xAI, OpenAI)
        headers = {"Authorization": f"Bearer {key}"}
    body = request_body(provider, model, prompt, max_tokens)
    async with session.post(endpoint, json=body, headers=headers, timeout=REQUEST_TIMEOUT) as resp:
        if resp.status != 200:
            # the status only, never the provider's text
            _LOGGER.warning("AI provider %s answered HTTP %s", provider, resp.status)
            if 400 <= resp.status < 500 and resp.status not in _TRANSIENT_4XX:
                raise AiError(ERR_REJECTED)
            return None
        data = await resp.json()
    if provider == "anthropic":
        return "".join(b.get("text", "") for b in data.get("content", []) if isinstance(b, dict))
    return str(data["choices"][0]["message"]["content"])


async def _call_ha(hass: HomeAssistant, agent: str, prompt: str) -> str | None:
    """HA's own AI: AI Task when available, else a conversation agent without device control."""
    if hass.services.has_service("ai_task", "generate_data"):
        data: dict[str, Any] = {"task_name": "finance_categorize", "instructions": prompt}
        if agent:
            data["entity_id"] = agent
        res = await hass.services.async_call(
            "ai_task", "generate_data", data, blocking=True, return_response=True
        )
        return str((res or {}).get("data") or "") or None
    if conversation_agent_safe(hass, agent):
        data = {"text": prompt, "agent_id": agent}
        res = await hass.services.async_call(
            "conversation", "process", data, blocking=True, return_response=True
        )
        speech = ((res or {}).get("response") or {}).get("speech") or {}
        return str((speech.get("plain") or {}).get("speech") or "") or None
    return None


async def async_categorize(
    hass: HomeAssistant,
    *,
    credentials: Any,
    merchant_id: str,
    merchant: str,
    remittance: str,
    categories: list[str],
    today: date,
    names: Any = (),
) -> str | None:
    """Category for a merchant, or None (no consent, cap reached, error, no match)."""
    try:
        category, _tendency = await async_categorize_full(
            hass,
            credentials=credentials,
            merchant_id=merchant_id,
            merchant=merchant,
            remittance=remittance,
            categories=categories,
            today=today,
            names=names,
        )
    except AiError:
        return None
    return category


async def async_categorize_full(  # noqa: PLR0913 - keyword-only call context
    hass: HomeAssistant,
    *,
    credentials: Any,
    merchant_id: str,
    merchant: str,
    remittance: str,
    categories: list[str],
    today: date,
    ask_missing_tendency: bool = False,
    names: Any = (),
) -> tuple[str | None, str | None]:
    """``(category, tendency)`` for a merchant; one call answers both.

    The payload is unchanged (merchant + remittance text); the tendency is
    ``shared`` / ``personal`` and never names a person. Both are cached per
    merchant. ``ask_missing_tendency`` re-asks a merchant cached before the
    tendency existed (spends one call); otherwise a cached category is free.
    ``names`` are masked out of the payload (see :func:`build_payload`).

    The ``categorize`` consent is read right before the call: revoking it stops
    a running pass, while answers already cached stay free. Raises
    :class:`AiError` ``rejected`` when the provider refuses the request: a wrong
    model or key, or this one text (a content filter). A pass tells them apart
    by the next merchant (``MAX_REFUSALS``).
    """
    from . import ai_consent

    if not categories:
        return None, None
    cfg = await async_load_config(hass)
    cached = cfg["cache"].get(merchant_id)
    cached_tendency = cfg["tendency"].get(merchant_id)
    if cached and (cached_tendency or not ask_missing_tendency):
        return cached, cached_tendency
    if not await ai_consent.async_granted(hass, "categorize"):
        return cached, None
    # persist the spend before the call, on the current config
    spent, key, _error = await _async_reserve_call(hass, credentials, today)
    if spent is None:
        return cached, None
    prompt = build_prompt(build_payload(merchant, remittance, names=names), categories)
    answer, error = await _ask_raw(hass, spent, key, prompt)
    category = None if error else parse_category(answer or "", categories)
    tendency = parse_tendency(answer or "") if category else None
    error = error or (None if category else "unparsable")
    last_run = outcome(dt_util.utcnow().isoformat(), category, error)

    def _record(fresh: dict[str, Any]) -> None:
        # Only the outcome is written back: the key, cap and usage saved
        # while the call ran stay as they are.
        fresh["last_run"] = last_run
        if category and len(fresh["cache"]) < MAX_CACHE:
            fresh["cache"][merchant_id] = category
            if tendency:
                fresh["tendency"][merchant_id] = tendency

    await async_update_config(hass, _record)
    if error == ERR_REJECTED:
        raise AiError(ERR_REJECTED)
    return category, tendency


async def _ask(
    hass: HomeAssistant, cfg: dict[str, Any], key: str | None, prompt: str, categories: list[str]
) -> tuple[str | None, str | None]:
    """One provider call: (category, None) or (None, error code). Never raises."""
    answer, error = await _ask_raw(hass, cfg, key, prompt)
    if error:
        return None, error
    category = parse_category(answer or "", categories)
    return (category, None) if category else (None, "unparsable")


async def _ask_raw(
    hass: HomeAssistant,
    cfg: dict[str, Any],
    key: str | None,
    prompt: str,
    max_tokens: int = DEFAULT_MAX_TOKENS,
) -> tuple[str | None, str | None]:
    """One provider call: (answer text, None) or (None, error code). Never raises.

    ``cfg`` is the config the call was spent in; a rejected request is given
    back to that month's budget.
    """
    provider = cfg["provider"]
    try:
        if provider == PROVIDER_HA:
            answer = await _call_ha(hass, cfg["ha_agent"], prompt)
        else:
            model = cfg["model"] or PROVIDERS[provider][1]
            extra = (max_tokens,) if max_tokens != DEFAULT_MAX_TOKENS else ()
            answer = await _call_http(hass, provider, model, key or "", prompt, *extra)
    except AiError as err:
        month = cfg["usage"]["month"]
        await async_update_config(hass, lambda fresh: refund_call(fresh, month))
        return None, err.code
    except TimeoutError:
        return None, "timeout"
    except Exception as err:  # noqa: BLE001 - never leak provider text or the key
        _LOGGER.warning("AI request failed (%s)", type(err).__name__)
        return None, "request_failed"
    return (answer, None) if answer else (None, "no_answer")


# A made-up merchant: the connection test never sends real bank data.
TEST_MERCHANT = ("REWE Markt", "Einkauf Lebensmittel")


async def async_test(  # noqa: PLR0913 - keyword-only call context
    hass: HomeAssistant,
    *,
    credentials: Any,
    opt_in: bool,
    categories: list[str],
    today: date,
    usable: bool,
) -> dict[str, Any]:
    """Classify :data:`TEST_MERCHANT` once and store the outcome as ``last_test``.

    Counts against the monthly cap like any call; the answer is not cached.
    """
    cfg = await async_load_config(hass)
    key = read_key(cfg, credentials) if cfg["provider"] in KEYED else None
    if not opt_in:
        category, error = None, "not_opted_in"
    elif cfg["provider"] in KEYED and not key:
        category, error = None, "no_key"
    elif not usable:
        category, error = None, "no_provider"
    else:
        spent, key, error = await _async_reserve_call(hass, credentials, today)
        category = None
        if spent is not None:
            prompt = build_prompt(build_payload(*TEST_MERCHANT), categories)
            category, error = await _ask(hass, spent, key, prompt, categories)
    last_test = outcome(dt_util.utcnow().isoformat(), category, error)
    # A categorisation pass may have saved while we waited - do not overwrite it.
    await async_update_config(hass, lambda fresh: fresh.__setitem__("last_test", last_test))
    return last_test


# ---------------------------------------------------------------------------
# Budget-sheet position names (purpose "sheet_analysis")
# ---------------------------------------------------------------------------

POSITION_KINDS = ("fixed", "pot", "reserve")
MAX_NAMES = 40
MAX_NAME = 60


def build_names_prompt(names: list[str]) -> str:
    """Prompt for position NAMES only - no amounts, no bank data."""
    listing = "\n".join(f"{i}: {n}" for i, n in enumerate(names, 1))
    return (
        "Classify household budget positions by name. For each numbered name answer one "
        "line 'number: kind' where kind is fixed (recurring contract or fixed bill), "
        "pot (variable spending such as groceries or leisure) or reserve (saving for "
        "irregular or yearly costs).\n" + listing
    )


def parse_kinds(text: str, count: int) -> dict[int, str]:
    """``{index (1-based): kind}`` from the model answer; unknown lines are skipped."""
    out: dict[int, str] = {}
    for m in re.finditer(r"(\d+)\s*[:.)-]\s*(fixed|pot|reserve)\b", (text or "").lower()):
        idx = int(m.group(1))
        if 1 <= idx <= count:
            out[idx] = m.group(2)
    return out


async def async_classify_names(
    hass: HomeAssistant,
    *,
    credentials: Any,
    names: list[str],
    today: date,
    usable: bool,
    household: Any = (),
) -> dict[str, str] | None:
    """Kind per position name via the configured provider, or None (not usable,
    no key, budget exhausted, error). One call for the whole batch; the payload is
    the (sanitised) names only, the household's own names (``household``) masked
    before anything is cut. Counts as one call against the monthly budget."""
    names = names[:MAX_NAMES]
    clean = [sanitize(mask_names(n, household), MAX_NAME) for n in names]
    if not clean or not usable:
        return None
    spent, key, _error = await _async_reserve_call(hass, credentials, today)
    if spent is None:
        return None
    answer, error = await _ask_raw(hass, spent, key, build_names_prompt(clean), 400)
    if error:
        return None
    kinds = parse_kinds(answer or "", len(clean))
    return {names[i - 1]: kind for i, kind in kinds.items()}


# ---------------------------------------------------------------------------
# Booking-history file rows (purpose "history_import")
# ---------------------------------------------------------------------------


async def async_extract_history(
    hass: HomeAssistant,
    *,
    credentials: Any,
    prompts: list[str],
    max_tokens: int,
    today: date,
    usable: bool,
) -> tuple[list[str] | None, str | None]:
    """One call per prompt: (answers, None) or (None, error code).

    The prompts hold masked file content (amounts and dates included) and are
    only built after the ``history_import`` consent. Every call counts against
    the monthly budget; the whole import is refused up front when the
    remaining budget cannot cover all of them.
    """
    if not usable:
        return None, "no_provider"
    cfg = await async_load_config(hass)
    if cfg["provider"] in KEYED and not read_key(cfg, credentials):
        return None, "no_key"
    if usage_view(cfg, today)["remaining"] < len(prompts):
        return None, "budget_exhausted"
    answers: list[str] = []
    for prompt in prompts:
        # Each spend goes into the current config (a key removed meanwhile
        # stops the import), never a copy read before the previous call.
        spent, key, error = await _async_reserve_call(hass, credentials, today)
        if spent is None:
            return None, error
        answer, error = await _ask_raw(hass, spent, key, prompt, max_tokens)
        if error:
            return None, error
        answers.append(answer or "")
    return answers, None
