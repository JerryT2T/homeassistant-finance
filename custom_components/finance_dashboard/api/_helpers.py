"""Shared helpers for Finance API endpoints.

Provides manager lookup, the setup client factory and access helpers
used across multiple view modules.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from ..const import DOMAIN
from ..tx_dates import parse_utc

_LOGGER = logging.getLogger(__name__)

# hass.data key for global (manager-independent) rate-limit timestamp
_GLOBAL_RATE_LIMIT_KEY = "_global_rate_limit_until"


def _get_manager(hass: HomeAssistant):
    """Find the FinanceDashboardManager in hass.data."""
    domain_data = hass.data.get(DOMAIN, {})
    entry = domain_data.get("entry")
    if entry:
        mgr = domain_data.get(entry.entry_id)
        if mgr is not None:
            return mgr
    # Fallback: scan for manager by type
    from ..manager import FinanceDashboardManager

    for val in domain_data.values():
        if isinstance(val, FinanceDashboardManager):
            return val
    return None


async def push_sensors(manager) -> None:
    """Let the sensors re-read the cache after a correction (never a bank call)."""
    push = getattr(manager, "_request_push", None)
    if push is not None:  # a slim host without the questions mixin has no sensors
        await push()


async def _get_setup_client(hass: HomeAssistant, *, enforce_rate_limit: bool = True):
    """Return an EnableBankingClient for setup-wizard endpoints.

    Enforces the 4/day ASPSP rate-limit gate before handing back a client.
    Checks BOTH the manager rate-limit state (when available) AND the
    persistent ``hass.data`` global rate-limit timestamp so that a
    fresh-setup flow (manager=None) cannot bypass the quota gate (F2).

    Args:
        enforce_rate_limit: Set to False for calls that do not touch an
            ASPSP.  The ``/aspsps`` catalog is served by Enable Banking
            itself, not by a bank, so it neither spends nor is bound by
            the per-ASPSP quota — gating it would lock a rate-limited
            user out of connecting any new bank at all.

    Returns:
        EnableBankingClient instance.

    Raises:
        RateLimitExceeded: when the API is still rate-limited and the gate
            is enforced.
        RuntimeError: when credentials are unavailable.
    """
    from ..enablebanking_client import RateLimitExceeded

    if enforce_rate_limit:
        # --- Rate-limit gate via manager (preferred) ---
        manager = _get_manager(hass)
        if manager is not None and manager.rate_limited_until:
            raise RateLimitExceeded(
                f"API rate-limited until {manager.rate_limited_until.isoformat()}"
            )

        # --- Rate-limit gate via persistent hass.data (fresh-setup fallback, F2) ---
        domain_data = hass.data.get(DOMAIN, {})
        global_rl = domain_data.get(_GLOBAL_RATE_LIMIT_KEY)
        if global_rl:
            # Naive timestamps count as UTC: no mixed naive/aware comparison (F3).
            rl_dt = parse_utc(global_rl)
            if rl_dt is None:
                # Corrupt timestamp — clear it and proceed
                domain_data.pop(_GLOBAL_RATE_LIMIT_KEY, None)
            elif rl_dt > datetime.now(UTC):
                raise RateLimitExceeded(
                    f"API rate-limited until {rl_dt.isoformat()} "
                    "— bitte morgen erneut versuchen."
                )

    # --- Credentials ---
    from ..credential_manager import CredentialManager
    from ..enablebanking_client import EnableBankingClient

    cred_mgr = CredentialManager(hass)
    await cred_mgr.async_initialize()
    credentials = await cred_mgr.async_get_api_credentials()

    if not credentials:
        raise RuntimeError("No Enable Banking credentials stored")

    return EnableBankingClient(
        credentials["application_id"],
        credentials["private_key_pem"],
        session=async_get_clientsession(hass),
    )


# ---------------------------------------------------------------------------
# Access helpers (non-admin household members may open the panel)
# ---------------------------------------------------------------------------


def read_only_response(view, err):
    """409 for an edit refused because the stored file could not be read.

    ``err`` is a :class:`storage_guard.StorageReadOnlyError`; its ``detail``
    names the storage key only, never data. The edit was not applied.
    """
    return view.json({"error": "storage_read_only", "detail": err.api_detail()}, status_code=409)


def question_error_response(view, err):
    """A refused answer: ``{error, detail}``, 400 — or 409 for an unreadable store.

    ``err`` is a ``QuestionError``. ``storage_read_only`` answers 409 like the
    plan paths (:func:`read_only_response`): one store state, one status.
    """
    status = 409 if err.code == "storage_read_only" else 400
    return view.json({"error": err.code, "detail": err.detail}, status_code=status)


def is_admin(request) -> bool:
    """True when the authenticated HA user is an administrator."""
    user = request.get("hass_user")
    return bool(user and user.is_admin)


def admin_denied(view, request):
    """403 response for non-admins, else ``None``. One-line gate for views."""
    if is_admin(request):
        return None
    return view.json({"error": "admin_required"}, status_code=403)


def visible_account_ids(manager, request) -> set[str] | None:
    """Account uids the caller may see at account level; ``None`` means all.

    Non-admin: the mapped person's own accounts plus shared accounts; an
    unmapped non-admin sees shared accounts only.
    """
    if is_admin(request):
        return None
    person = manager.resolve_person(request.get("hass_user"))
    ids: set[str] = set()
    for acc in getattr(manager, "_accounts", []) or []:
        shared = acc.get("type") == "shared"
        mine = bool(person) and str(acc.get("person") or "") == person
        if shared or mine:
            ids.add(str(acc.get("id")))
    return ids
