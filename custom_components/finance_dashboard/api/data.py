"""Data read endpoints for Finance.

Cache-read endpoints — never hit the banking API. Unbounded calls safe.

Provides:
- BalancesView        — per-account balance data (booked + available)
- BankStatusView      — per-bank consent / fetch budget / errors
- SettingsView        — panel options (show_household)
- TransactionsView    — admin: filtered + paged list; non-admin: aggregate summary
- ExportView          — admin: the same filter as a CSV download (built in memory)
- SummaryView         — monthly spending summary (non-admin: aggregates only)
- TransferChainsView  — transfer chain detection + confirmation
"""

from __future__ import annotations

import logging
from typing import Any

from aiohttp import web
from homeassistant.components.http import HomeAssistantView

from ..const import DOMAIN
from ..contract_filter import fold
from ..counted import (
    amount_of,
    counted_transactions,
    is_income_line,
    movement_reasons,
    net_counted,
)
from ..freshness import public_refresh_stats
from ..household_summary import owner_fields
from ..labels import booking_key
from ..manager._derived import DerivedMixin
from ..merchants import merchant_key
from ..tx_dates import effective_date_str
from ._helpers import _get_manager, is_admin, visible_account_ids

_LOGGER = logging.getLogger(__name__)

_BOOKED_TYPES = ("CLBD", "CLOSINGBOOKED", "ITBD", "INTERIMBOOKED", "OPBD", "OPENINGBOOKED")
_AVAILABLE_TYPES = ("ITAV", "INTERIMAVAILABLE", "CLAV", "CLOSINGAVAILABLE", "XPCD", "FWAV")

DEFAULT_PAGE_LIMIT = 50
MAX_PAGE_LIMIT = 500


def _pick_balance(balances: list, wanted: tuple[str, ...]) -> dict | None:
    """First balance whose type is in ``wanted`` (priority order), as a small dict."""
    by_type = {str(b.get("balanceType", "")).upper(): b for b in balances or []}
    for kind in wanted:
        bal = by_type.get(kind)
        if bal:
            amount = bal.get("balanceAmount") or {}
            return {
                "amount": amount.get("amount"),
                "currency": amount.get("currency", "EUR"),
                "type": bal.get("balanceType", ""),
            }
    return None


def _account_keys_by_uid(manager) -> dict[str, str]:
    """Map the (per-session) account uid to its stable IBAN-based key."""
    out: dict[str, str] = {}
    for acc in getattr(manager, "_accounts", None) or []:
        if isinstance(acc, dict) and acc.get("id") and acc.get("key"):
            out[str(acc["id"])] = str(acc["key"])
    return out


def _last_update(manager, key: str | None) -> str | None:
    """Timestamp of the newest stored balance point for an account."""
    if not key:
        return None
    try:
        series = manager.get_balance_history(key)
    except Exception:  # noqa: BLE001 - a history problem must not break the read
        return None
    stamps = [p.get("at") for p in series or [] if p.get("at")]
    return max(stamps) if stamps else None


class FinanceDashboardBalanceView(HomeAssistantView):
    """API endpoint for account balances (cache read)."""

    url = f"/api/{DOMAIN}/balances"
    name = f"api:{DOMAIN}:balances"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        """Get balances for all linked accounts."""
        hass = request.app["hass"]
        manager = _get_manager(hass)

        if not manager:
            return self.json({"error": "Not configured"}, status_code=404)

        balances = await manager.async_get_balance()
        keys = _account_keys_by_uid(manager)
        visible = visible_account_ids(manager, request)  # non-admin: own + shared only

        sanitized = {}
        for account_id, data in balances.items():
            if visible is not None and str(account_id) not in visible:
                continue
            raw = data.get("balances", [])
            key = keys.get(str(account_id))
            sanitized[account_id] = {
                "account_key": key or "",
                "account_name": data.get("account_name", "Unknown"),
                "iban_masked": data.get("iban_masked", "****"),
                "institution": data.get("institution", ""),
                "logo": data.get("logo", ""),
                "balances": raw,
                "booked": _pick_balance(raw, _BOOKED_TYPES),
                "available": _pick_balance(raw, _AVAILABLE_TYPES),
                "last_update": _last_update(manager, key),
            }

        return self.json(sanitized)


class FinanceDashboardBankStatusView(HomeAssistantView):
    """Per-bank health: consent, fetch budget, block, last error.

    Cache read, readable by every authenticated user: it carries no secrets,
    no IBANs and no transactions - only the class-level state of each link.
    """

    url = f"/api/{DOMAIN}/bank_status"
    name = f"api:{DOMAIN}:bank_status"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        manager = _get_manager(hass)
        if not manager:
            return self.json({"banks": [], "configured": False})

        banks = []
        for b in manager.get_bank_status():
            banks.append(
                {
                    "bank_id": b.get("bank_id", ""),
                    "title": b.get("title", ""),
                    "budget_used_today": b.get("budget_used_today", 0),
                    "budget_limit": b.get("budget_limit", 4),
                    "blocked_until": b.get("blocked_until"),
                    "last_success": b.get("last_success"),
                    "last_error": b.get("last_error"),
                    "last_attended_at": b.get("last_attended_at"),
                    "consent_valid_until": b.get("consent_valid_until"),
                    "consent_state": b.get("consent_state", "ok"),
                }
            )
        return self.json({"banks": banks, "configured": True})


class FinanceDashboardSettingsView(HomeAssistantView):
    """Panel-relevant integration options (no secrets)."""

    url = f"/api/{DOMAIN}/settings"
    name = f"api:{DOMAIN}:settings"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        hass = request.app["hass"]
        manager = _get_manager(hass)
        entry = getattr(manager, "_entry", None) if manager else None
        options = dict(getattr(entry, "options", None) or {})
        return self.json(
            {
                # Default on: existing installs keep the household features.
                "show_household": bool(options.get("show_household", True)),
                "is_admin": is_admin(request),
            }
        )


def _tx_matches(txn: dict, needle: str) -> bool:
    """Every word of the query appears in the booking's text (#161).

    Both sides go through ``contract_filter.fold`` (lower case, umlauts as
    ae/oe/ue/ss, accents dropped), so "mueller" finds "Müller" here exactly
    as it does in the contract search.
    """
    haystack = fold(
        " ".join(
            str(txn.get(k) or "")
            for k in (
                "remittanceInformationUnstructured",
                "creditorName",
                "debtorName",
                "_account_name",
            )
        )
    )
    return all(word in haystack for word in fold(needle).split())


def _filter_rows(
    rows: list[dict], request: web.Request, movement: dict[int, str] | None = None
) -> list[dict]:
    """The list's filter: ``q``, ``account``, ``category``, ``status``, ``from``/``to`` (incl.).

    ``sortable=1`` keeps only bookings the categoriser can sort: counted
    (no ``movement`` reason) and no transfer-chain leg. It needs ``movement``
    (``counted.movement_reasons``); without it the flag is ignored.
    """
    q = (request.query.get("q") or "").strip().lower()
    sortable = movement is not None and (request.query.get("sortable") or "") == "1"
    account = (request.query.get("account") or "").strip()
    # exact category, e.g. "other" for the drag-and-drop categoriser (#159)
    category = (request.query.get("category") or "").strip()
    # "pending": only bookings the bank has not booked yet (the list's "Vorgemerkt" chip, #182)
    pending_only = (request.query.get("status") or "").strip() == "pending"
    date_from = (request.query.get("from") or "").strip()
    date_to = (request.query.get("to") or "").strip()
    filtered = []
    for txn in rows:
        if account and txn.get("_account_key") != account:
            continue
        if category and (txn.get("category") or "other") != category:
            continue
        if pending_only and (txn.get("_status") or "booked") == "booked":
            continue
        day = effective_date_str(txn)
        if date_from and day < date_from:
            continue
        if date_to and day > date_to:
            continue
        if sortable and (id(txn) in movement or txn.get("_transfer_chain_id")):
            continue
        if q and not _tx_matches(txn, q):
            continue
        filtered.append(txn)
    return filtered


def _int_param(request: web.Request, name: str, default: int, lo: int, hi: int) -> int:
    try:
        value = int(request.query.get(name, default))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, value))


async def _resolve_page(request: web.Request, manager, page: list[dict]) -> dict[str, dict]:
    """Contract link and labels for one page of bookings (#113); never fails the list."""
    from ..labels import async_get_label_store, resolve_bookings
    from .contracts import _contracts_for

    try:
        _store, contracts = await _contracts_for(request, manager)
        labels = await async_get_label_store(request.app["hass"])
        return resolve_bookings(page, contracts, labels.bookings)
    except Exception:  # noqa: BLE001 - labels are an addition, the list must still load
        _LOGGER.warning("Label resolution failed", exc_info=True)
        return {}


async def _refund_analysis(request: web.Request, manager) -> dict[str, Any]:
    """The refund matcher's result (#119) for the list; empty when it fails."""
    from .refunds import load_refund_inputs  # noqa: PLC0415

    try:
        await load_refund_inputs(request.app["hass"])
        return manager.get_refund_analysis()
    except Exception:  # noqa: BLE001 - refund hints are an addition
        _LOGGER.warning("Refund analysis failed", exc_info=True)
        return {"allocations": {}, "proposals": []}


async def _refund_states(
    request: web.Request, manager, result: dict[str, Any] | None = None
) -> dict[str, dict]:
    """Per booking key: its refund match state (#119); never fails the list."""
    try:
        if result is None:
            result = await _refund_analysis(request, manager)
        out: dict[str, dict] = {}
        for rid, alloc in result["allocations"].items():
            out[rid] = {"role": "refund", "state": "matched", "amount": sum(alloc.values())}
            for eid, amount in alloc.items():
                cur = out.setdefault(eid, {"role": "expense", "state": "refunded", "amount": 0.0})
                cur["amount"] = round(cur["amount"] + amount, 2)
        for prop in result["proposals"]:
            out.setdefault(prop["refund"], {"role": "refund", "state": "proposal"})
        from ..labels import async_get_label_store  # noqa: PLC0415
        from ..refund_matcher import open_claims  # noqa: PLC0415
        from homeassistant.util import dt as dt_util  # noqa: PLC0415

        labels = (await async_get_label_store(request.app["hass"])).bookings
        for claim in open_claims(
            manager._transactions, result["allocations"], labels,  # noqa: SLF001
            today=dt_util.now().date(),
        ):
            out.setdefault(claim["id"], {"role": "expense", "state": "open_claim", "amount": claim["open"]})
        return out
    except Exception:  # noqa: BLE001 - refund hints are an addition
        _LOGGER.warning("Refund state failed", exc_info=True)
        return {}


class FinanceDashboardTransactionsView(HomeAssistantView):
    """API endpoint for transactions (cache read).

    PRIVACY-FIRST: Individual transaction details are only returned
    to HA admin users. Non-admin users receive only aggregated
    category summaries - no individual transaction data.

    Admin query params (all optional, server-side): ``q`` free text,
    ``account`` account key, ``category`` exact category (e.g. ``other``),
    ``status`` (``pending`` = not booked yet), ``sortable=1`` (counted, no
    chain leg: what the categoriser can sort), ``from`` / ``to`` booking date
    (YYYY-MM-DD, inclusive), ``limit`` (default 50, max 500), ``offset``.

    Contract detection, the refund matcher, the movement reasons and the
    netted totals come from the manager's data-version cache
    (``manager._derived``): a page or a keystroke reruns none of them.
    """

    url = f"/api/{DOMAIN}/transactions"
    name = f"api:{DOMAIN}:transactions"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        """Get transactions (admin-only detail view)."""
        hass = request.app["hass"]
        manager = _get_manager(hass)

        if not manager:
            return self.json({"error": "Not configured"}, status_code=404)

        if not is_admin(request):
            summary = await manager.async_get_monthly_summary()
            return self.json(
                {
                    "privacy": "aggregate_only",
                    "message": "Individual transactions require admin access.",
                    "categories": summary.get("categories", {}),
                    "total_income": summary.get("total_income", 0),
                    "total_expenses": summary.get("total_expenses", 0),
                    "transaction_count": summary.get("transaction_count", 0),
                }
            )

        limit = _int_param(request, "limit", DEFAULT_PAGE_LIMIT, 1, MAX_PAGE_LIMIT)
        offset = _int_param(request, "offset", 0, 0, 10**9)

        # Loads the stores (awaits) first: the rows, their reasons and the netted
        # lines below are read in one step, or a re-derive could mix two ledgers.
        refunds = await _refund_analysis(request, manager)
        allocations = refunds.get("allocations")
        rows = manager.get_cached_transactions(limit=10**9)
        lines = None
        if isinstance(manager, DerivedMixin):  # the ledger's own row objects: their ids match
            movement = manager.movement_view()
            lines = manager._derived(  # noqa: SLF001
                "list_lines",
                lambda: _netted_lines(rows, manager._accounts, allocations),  # noqa: SLF001
                copier=list,
            )
        else:
            movement = movement_reasons(rows, manager._accounts)  # noqa: SLF001
        filtered = _filter_rows(rows, request, movement)
        filtered.sort(key=effective_date_str, reverse=True)

        page = filtered[offset : offset + limit]
        resolved = await _resolve_page(request, manager, page)
        refund_state = await _refund_states(request, manager, refunds)
        sanitized = []
        clf = manager._classifier()  # noqa: SLF001
        for txn in page:
            entry = {
                "date": effective_date_str(txn),
                "amount": txn.get("transactionAmount", {}).get("amount", "0"),
                "currency": txn.get("transactionAmount", {}).get("currency", "EUR"),
                "description": txn.get("remittanceInformationUnstructured", ""),
                "creditor": txn.get("creditorName", ""),
                "debtor": txn.get("debtorName", ""),
                "category": txn.get("category", "other"),
                "status": txn.get("_status", "booked"),
                "account_name": txn.get("_account_name", ""),
                "account_key": txn.get("_account_key", ""),
                "ledger_id": booking_key(txn) or "",
                # the key a merchant rule is learned under (questions/answer, reach "merchant")
                "merchant": merchant_key(txn),
                **owner_fields(clf, txn),
            }
            # Contract link, inherited category and labels (#113)
            key = booking_key(txn) or ""
            info = resolved.get(key)
            if info:
                entry["ledger_id"] = key
                entry["own_category"] = txn.get("_own_category") or entry["category"]
                entry.update(info)

            state = refund_state.get(key)
            if state:
                entry["refund_state"] = state
                entry.setdefault("ledger_id", key)

            # Transfer chain metadata
            chain_id = txn.get("_transfer_chain_id")
            if chain_id:
                entry["transfer_chain_id"] = chain_id
                entry["transfer_role"] = txn.get("_transfer_role", "")
                entry["transfer_confidence"] = txn.get("_transfer_confidence")
                entry["transfer_confirmed"] = txn.get("_transfer_confirmed")

            # Money moved, not spent: shown, never added up (see ``totals``)
            reason = movement.get(id(txn))
            entry["counted"] = reason is None
            if reason:
                entry["movement"] = reason

            # Refund metadata
            refund_id = txn.get("_refund_pair_id")
            if refund_id:
                entry["refund_pair_id"] = refund_id
                entry["refund_role"] = txn.get("_refund_role", "")

            sanitized.append(entry)

        return self.json(
            {
                "privacy": "admin_full",
                "transactions": sanitized,
                "total": len(filtered),
                "totals": _list_totals(
                    rows, filtered, manager._accounts, allocations, lines=lines  # noqa: SLF001
                ),
                "limit": limit,
                "offset": offset,
            }
        )


_ORIGIN = "_list_origin"  # id() of the ledger row a netted booking came from


def _netted_lines(
    rows: list[dict],
    accounts: list[dict],
    allocations: dict[str, dict[str, float]] | None = None,
) -> list[tuple[int, bool, float]]:
    """``(id of the ledger row, income line?, amount)`` of every counted, netted booking.

    The same pipeline as every other total, in the same order as
    ``household_summary.figures``: ``counted_transactions`` and ``net_counted``
    over the whole ledger (a refund or settlement credit lowers its expense,
    it is no income, even when that expense is outside the filter).
    ``net_counted`` returns copies, so each booking carries its origin
    through the netting.
    """
    tagged = [{**t, _ORIGIN: id(t)} for t in counted_transactions(rows, accounts)]
    return [
        (txn.get(_ORIGIN), is_income_line(txn), amount_of(txn))
        for txn in net_counted(tagged, allocations)
    ]


def _list_totals(
    rows: list[dict],
    filtered: list[dict],
    accounts: list[dict],
    allocations: dict[str, dict[str, float]] | None = None,
    *,
    lines: list[tuple[int, bool, float]] | None = None,
) -> dict[str, float]:
    """Income and expenses of the listed rows by the one counting rule.

    The whole ledger is counted and netted first (``_netted_lines``, or the
    cached ``lines`` of it), and only then cut to the listed rows.
    """
    keep = {id(t) for t in filtered}
    if lines is None:
        lines = _netted_lines(rows, accounts, allocations)
    income = expenses = 0.0
    for origin, income_line, amount in lines:
        if origin not in keep:
            continue
        if income_line:
            income += amount
        else:
            expenses -= amount
    return {"income": round(income, 2), "expenses": round(expenses, 2)}


class FinanceDashboardExportView(HomeAssistantView):
    """CSV download of the filtered ledger (admin only, cache read).

    Same filter as the transaction list (``q``, ``account``, ``category``,
    ``from``, ``to``). Built in memory, sent as an attachment: no file is
    written, and the audit trail records the event type only. Columns and
    escaping: see :mod:`..export`.
    """

    url = f"/api/{DOMAIN}/export.csv"
    name = f"api:{DOMAIN}:export_csv"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        from homeassistant.util import dt as dt_util

        from ..export import async_export_rows, csv_bytes

        if not is_admin(request):
            return self.json({"error": "admin_required"}, status_code=403)
        hass = request.app["hass"]
        manager = _get_manager(hass)
        if not manager:
            return self.json({"error": "Not configured"}, status_code=404)
        filtered = _filter_rows(manager.get_cached_transactions(limit=10**9), request)
        rows = await async_export_rows(hass, manager, filtered)
        filename = f"finance_export_{dt_util.now().strftime('%Y%m%d_%H%M%S')}.csv"
        return web.Response(
            body=csv_bytes(rows),
            content_type="text/csv",
            charset="utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )


class FinanceDashboardTransferChainsView(HomeAssistantView):
    """API endpoint for transfer chain data.

    Returns detected cascading transfer chains for the frontend.
    Supports confirming/rejecting chains via POST.
    """

    url = f"/api/{DOMAIN}/transfer_chains"
    name = f"api:{DOMAIN}:transfer_chains"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        """Get all detected transfer chains."""
        hass = request.app["hass"]
        manager = _get_manager(hass)

        if not manager:
            return self.json({"error": "Not configured"}, status_code=404)

        if not is_admin(request):
            return self.json(
                {"error": "Admin access required"},
                status_code=403,
            )

        chains = manager.get_transfer_chains()
        return self.json({"chains": chains})

    async def post(self, request: web.Request) -> web.Response:
        """Confirm or reject a transfer chain."""
        hass = request.app["hass"]
        manager = _get_manager(hass)

        if not manager:
            return self.json({"error": "Not configured"}, status_code=404)

        if not is_admin(request):
            return self.json(
                {"error": "Admin access required"},
                status_code=403,
            )

        try:
            body = await request.json()
        except Exception:
            return self.json({"error": "Invalid JSON body"}, status_code=400)

        chain_id = body.get("chain_id", "")
        confirmed = body.get("confirmed")

        if not chain_id or confirmed is None:
            return self.json(
                {"error": "chain_id and confirmed required"},
                status_code=400,
            )

        await manager.async_confirm_transfer_chain(chain_id, bool(confirmed))
        # Derive again: a confirmed pair is linked at once, and the bookings a
        # rejected chain gives back count under their contract's category.
        await manager.async_categorize_transactions()
        return self.json({"success": True, "chain_id": chain_id})


# Summary keys that name people or counterparties: the recurring list (payee or
# payer, e.g. an employer, with its average amount) and the per-person split.
_PRIVATE_SUMMARY_KEYS = ("recurring", "household")


def public_summary(summary: dict[str, Any]) -> dict[str, Any]:
    """The monthly summary a non-admin may read: aggregates only.

    Drops the recurring list and the per-person household split (the person
    scoped split is ``/household``), and the refresh errors (account and bank names).
    """
    out = {k: v for k, v in (summary or {}).items() if k not in _PRIVATE_SUMMARY_KEYS}
    if "last_refresh_stats" in out:
        out["last_refresh_stats"] = public_refresh_stats(out["last_refresh_stats"])
    return out


class FinanceDashboardSummaryView(HomeAssistantView):
    """API endpoint for monthly summary."""

    url = f"/api/{DOMAIN}/summary"
    name = f"api:{DOMAIN}:summary"
    requires_auth = True

    async def get(self, request: web.Request) -> web.Response:
        """Get monthly spending summary."""
        hass = request.app["hass"]
        manager = _get_manager(hass)

        if not manager:
            return self.json({"error": "Not configured"}, status_code=404)

        summary = await manager.async_get_monthly_summary()
        return self.json(summary if is_admin(request) else public_summary(summary))
