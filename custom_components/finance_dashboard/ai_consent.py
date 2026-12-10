"""Per-purpose AI consent.

Consent is not one global switch: each purpose that sends data to an AI
provider is granted on its own, and says what it sends (see the endpoint
``/setup/ai/consents``).

* ``categorize``     (recurring) merchant + remittance text of unclassified bank
                     transactions; the answer is the category and a shared/personal
                     tendency (version 2: the purpose widened, so a version-1 grant
                     no longer counts and is asked again once). Stays granted until
                     revoked.
* ``sheet_analysis`` (once) names of budget-sheet positions local matching could
                     not place. Consumed by the first analysis that uses it.
* ``history_import`` (once) rows of an uploaded booking-history file the local
                     parser could not read, incl. amounts and dates, IBANs
                     masked locally. Consumed by the import that uses it.
* ``contract_query`` (recurring) the question typed into the contracts search plus
                     the names of categories, labels and persons (never amounts,
                     IBANs, dates or bookings). Stays granted until revoked.

Stored in its own HA store, and it fails closed: a missing or unreadable file
means no consent. The legacy setup-wizard flag ``ai_opt_in`` never grants
anything; on a first load without a store it only makes the settings ask again
(it was given for the narrower version-1 purpose). An unreadable file is never
overwritten: a change is refused with ``StorageReadOnlyError``. Nothing here
makes a call.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .storage_guard import StorageReadOnlyError

_LOGGER = logging.getLogger(__name__)

STORAGE_KEY = f"{DOMAIN}.ai_consent"
STORAGE_VERSION = 1

PURPOSES: dict[str, dict[str, str]] = {
    "categorize": {"mode": "recurring", "version": 2},
    "sheet_analysis": {"mode": "once"},
    "history_import": {"mode": "once"},
    "contract_query": {"mode": "recurring"},
}


def _version(purpose: str) -> int:
    return int(PURPOSES[purpose].get("version", 1))


def _store(hass: HomeAssistant) -> Store:
    data = hass.data.setdefault(DOMAIN, {})
    store = data.get("_ai_consent_store")
    if store is None:
        store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        data["_ai_consent_store"] = store
    return store


def _entry(raw: Any, purpose: str) -> dict[str, Any]:
    raw = raw if isinstance(raw, dict) else {}
    seen = raw.get("version") if isinstance(raw.get("version"), int) else 1
    # A grant given for an older, narrower purpose is void until asked again.
    stale = (raw.get("granted") is True and seen < _version(purpose)) or (
        raw.get("reconsent") is True
    )
    return {
        "granted": raw.get("granted") is True and not stale,
        "reconsent": stale,
        "version": _version(purpose) if not stale else seen,
        "mode": PURPOSES[purpose]["mode"],
        "granted_at": raw.get("granted_at") if isinstance(raw.get("granted_at"), str) else None,
        "used_at": raw.get("used_at") if isinstance(raw.get("used_at"), str) else None,
    }


def _check(purpose: str) -> None:
    if purpose not in PURPOSES:
        raise ValueError(f"unknown AI purpose: {purpose}")


async def _legacy_opt_in(hass: HomeAssistant) -> bool:
    from .setup_wizard import async_load_state

    try:
        return bool((await async_load_state(hass)).get("ai_opt_in"))
    except Exception:  # noqa: BLE001 - a broken wizard file must not block consent
        return False


async def _save(hass: HomeAssistant, state: dict[str, dict[str, Any]]) -> None:
    await _store(hass).async_save(state)


def _lock(hass: HomeAssistant) -> asyncio.Lock:
    """One lock per HA instance around every read-modify-write of the consents."""
    data = hass.data.setdefault(DOMAIN, {})
    lock = data.get("_ai_consent_lock")
    if lock is None:
        lock = data["_ai_consent_lock"] = asyncio.Lock()
    return lock


async def _read(hass: HomeAssistant) -> tuple[dict[str, dict[str, Any]], bool]:
    """``(every purpose, readable)``; the caller holds :func:`_lock`.

    Unreadable means all denied and nothing saved. A missing store is written
    once: HA moves a corrupt file aside and then reports "missing", so this
    case must not grant anything either - the legacy opt-in only becomes a
    version-1 grant, which is void until the user is asked again.
    """
    try:
        raw = await _store(hass).async_load()
    except Exception as err:  # unreadable = no consent
        _LOGGER.warning("AI consents could not be read (%s): treated as denied", type(err).__name__)
        return {p: _entry(None, p) for p in PURPOSES}, False
    if isinstance(raw, dict):
        return {p: _entry(raw.get(p), p) for p in PURPOSES}, True
    out = {p: _entry(None, p) for p in PURPOSES}
    if await _legacy_opt_in(hass):
        out["categorize"] = _entry({"granted": True, "version": 1}, "categorize")
    await _save(hass, out)
    return out, True


async def _read_for_change(hass: HomeAssistant) -> dict[str, dict[str, Any]]:
    """State to edit and save; refuses an unreadable file instead of replacing it."""
    state, readable = await _read(hass)
    if not readable:
        raise StorageReadOnlyError(STORAGE_KEY)
    return state


async def async_load(hass: HomeAssistant) -> dict[str, dict[str, Any]]:
    """Every purpose with its state; all denied when the file cannot be read."""
    async with _lock(hass):
        state, _readable = await _read(hass)
    return state


async def async_granted(hass: HomeAssistant, purpose: str) -> bool:
    _check(purpose)
    return bool((await async_load(hass))[purpose]["granted"])


async def async_set(hass: HomeAssistant, purpose: str, granted: bool) -> dict[str, dict[str, Any]]:
    """Grant or revoke; raises ``StorageReadOnlyError`` when the file is unreadable."""
    _check(purpose)
    async with _lock(hass):
        state = await _read_for_change(hass)
        entry = state[purpose]
        if bool(granted) != entry["granted"] or entry.get("reconsent"):
            entry["granted"] = bool(granted)
            entry["reconsent"] = False
            entry["version"] = _version(purpose)
            entry["granted_at"] = dt_util.utcnow().isoformat() if granted else None
            if granted:
                entry["used_at"] = None
            await _save(hass, state)
    return state


async def async_mark_used(hass: HomeAssistant, purpose: str) -> None:
    """Record a use; a ``once`` purpose is consumed (granted -> False)."""
    _check(purpose)
    async with _lock(hass):
        state = await _read_for_change(hass)
        entry = state[purpose]
        entry["used_at"] = dt_util.utcnow().isoformat()
        if entry["mode"] == "once":
            entry["granted"] = False
        await _save(hass, state)
