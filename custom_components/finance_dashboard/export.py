"""CSV export of the booking ledger (admin only, cache read, never a bank call).

Two ways out, both admin-only:

- ``GET /api/finance_dashboard/export.csv`` (the "Exportieren" button of the
  transaction list): the CSV is built in memory and sent as a download. No file
  is written and nothing lands in a trace.
- the ``export_csv`` service: writes
  ``<config>/finance_dashboard_exports/finance_export_<timestamp>.csv`` (for
  automations and file-share access) and returns its path.

SECURITY: an export is plain text, because a spreadsheet must open it, so the
service file is short-lived. A timer deletes it after ``EXPORT_TTL_HOURS``,
setup removes any leftover older than that (a restart cancels the timer), and
unloading the integration removes every export. A backup taken inside that
hour still contains the file.

The export is the ledger, not a total: pending bookings, transfer-chain legs
and PayPal mirrors are listed too. The ``counted`` column says whether a
booking counts (``yes``) or why not (a :func:`counted.movement_reasons` reason,
``pending`` or ``undated``), so the rows marked ``yes`` are exactly
:func:`counted.counted_transactions`.

Text cells a spreadsheet would read as a formula (leading ``=``, ``+``, ``-``,
``@``, tab or CR) get a leading apostrophe: remittance text is chosen by whoever
sends the money. Amounts carry a decimal comma next to the ``;`` delimiter, as
German Excel expects. Accounts appear as name plus the IBAN's last four digits.
"""

from __future__ import annotations

import csv
import io
import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant

from .account_identity import account_key
from .const import DOMAIN
from .counted import amount_of, movement_reasons
from .iban_mask import iban_last4
from .tx_dates import effective_date_str, effective_day

_LOGGER = logging.getLogger(__name__)

EXPORT_DIR_NAME = f"{DOMAIN}_exports"
EXPORT_TTL_HOURS = 1
_TIMERS_KEY = "_export_timers"

FIELDNAMES = [
    "date",
    "amount",
    "currency",
    "counterparty",
    "description",
    "category",
    "owner",
    "account",
    "counted",
    "labels",
    "status",
]

COUNTED_YES = "yes"
COUNTED_PENDING = "pending"
COUNTED_UNDATED = "undated"

_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def _safe_cell(value: Any) -> str:
    """Text cell a spreadsheet will not run as a formula."""
    text = "" if value is None else str(value)
    if text and text[0] in _FORMULA_START:
        return "'" + text
    return text


def _amount_cell(txn: dict[str, Any]) -> str:
    """The booked amount with a decimal comma; a non-number is treated as text."""
    raw = str((txn.get("transactionAmount") or {}).get("amount", "0") or "0").strip()
    try:
        float(raw)
    except ValueError:
        return _safe_cell(raw)
    return raw.replace(".", ",")


def _counterparty(txn: dict[str, Any]) -> str:
    """Who the money went to (debit) or came from (credit)."""
    creditor = txn.get("creditorName") or ""
    debtor = txn.get("debtorName") or ""
    if amount_of(txn) > 0:
        return debtor or creditor
    return creditor or debtor


def account_last4(accounts: list[dict[str, Any]]) -> dict[str, str]:
    """Account key -> the IBAN's last four digits (never more)."""
    out: dict[str, str] = {}
    for acc in accounts or []:
        last4 = iban_last4(acc.get("iban"))
        if not last4:
            continue
        out[account_key(acc)] = last4
        if acc.get("id"):
            out[str(acc["id"])] = last4
    return out


def counted_marks(
    ledger: list[dict[str, Any]], accounts: list[dict[str, Any]]
) -> dict[int, str]:
    """``id(tx)`` -> the ``counted`` cell, by the one counting rule."""
    movement = movement_reasons(ledger, accounts)
    out: dict[int, str] = {}
    for tx in ledger:
        reason = movement.get(id(tx))
        if reason:
            out[id(tx)] = reason
        elif tx.get("_status", "booked") != "booked":
            out[id(tx)] = COUNTED_PENDING
        elif effective_day(tx) is None:
            out[id(tx)] = COUNTED_UNDATED
        else:
            out[id(tx)] = COUNTED_YES
    return out


def filter_transactions(
    transactions: list[dict[str, Any]],
    date_from: str | None = None,
    date_to: str | None = None,
    categories: list[str] | None = None,
) -> list[dict[str, Any]]:
    """The service's filter: inclusive date range and a category list."""
    out = transactions
    if date_from:
        out = [t for t in out if effective_date_str(t) >= str(date_from)]
    if date_to:
        out = [t for t in out if effective_date_str(t) <= str(date_to)]
    if categories:
        out = [t for t in out if (t.get("category") or "other") in categories]
    return out


def build_rows(
    transactions: list[dict[str, Any]],
    *,
    ledger: list[dict[str, Any]] | None = None,
    accounts: list[dict[str, Any]] | None = None,
    owner_of: Callable[[dict[str, Any]], str] | None = None,
    labels_of: Callable[[dict[str, Any]], list[str]] | None = None,
) -> list[dict[str, str]]:
    """One CSV row per booking, oldest first.

    ``ledger`` is the whole booking list the ``counted`` column is decided on
    (a PayPal mirror needs its partner, which a date filter may cut away);
    it defaults to ``transactions``.
    """
    accounts = accounts or []
    marks = counted_marks(ledger if ledger is not None else transactions, accounts)
    last4 = account_last4(accounts)
    rows: list[dict[str, str]] = []
    for txn in sorted(transactions, key=effective_date_str):
        key = str(txn.get("_account_key") or txn.get("_account_id") or "")
        name = str(txn.get("_account_name") or "")
        digits = last4.get(key) or last4.get(str(txn.get("_account_id") or ""))
        account = f"{name} (****{digits})" if digits else name
        rows.append(
            {
                "date": effective_date_str(txn),
                "amount": _amount_cell(txn),
                "currency": _safe_cell((txn.get("transactionAmount") or {}).get("currency", "EUR")),
                "counterparty": _safe_cell(_counterparty(txn)),
                "description": _safe_cell(txn.get("remittanceInformationUnstructured", "")),
                "category": _safe_cell(txn.get("category") or "other"),
                "owner": _safe_cell(owner_of(txn) if owner_of else ""),
                "account": _safe_cell(account.strip()),
                "counted": marks.get(id(txn), COUNTED_YES),
                "labels": _safe_cell(", ".join(labels_of(txn)) if labels_of else ""),
                "status": _safe_cell(txn.get("_status", "booked")),
            }
        )
    return rows


def render_csv(rows: list[dict[str, str]]) -> str:
    """The rows as ``;``-separated CSV text (no BOM)."""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=FIELDNAMES, delimiter=";")
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue()


def csv_bytes(rows: list[dict[str, str]]) -> bytes:
    """The download body: UTF-8 with BOM so Excel reads the umlauts."""
    return render_csv(rows).encode("utf-8-sig")


async def async_export_rows(
    hass: HomeAssistant, manager: Any, transactions: list[dict[str, Any]]
) -> list[dict[str, str]]:
    """Rows for ``transactions`` with owner and labels resolved (cache only)."""
    from .household_summary import owner_fields

    ledger = list(manager._transactions)  # noqa: SLF001
    accounts = list(manager._accounts)  # noqa: SLF001
    clf = manager._classifier()  # noqa: SLF001

    def owner_of(tx: dict[str, Any]) -> str:
        return owner_fields(clf, tx)["owner"]

    labels_of = await _async_labels_of(hass, manager, transactions)
    rows = build_rows(
        transactions, ledger=ledger, accounts=accounts, owner_of=owner_of, labels_of=labels_of
    )
    await _async_audit(manager)
    return rows


async def _async_labels_of(
    hass: HomeAssistant, manager: Any, transactions: list[dict[str, Any]]
) -> Callable[[dict[str, Any]], list[str]] | None:
    """Inherited, own and automatic labels per booking; ``None`` when unavailable."""
    from .contracts import async_get_store, build_contracts, own_account_names
    from .counted import counted_transactions
    from .household_summary import owner_lookup, pending_debits
    from .labels import async_get_label_store, booking_key, resolve_bookings

    try:
        labels = await async_get_label_store(hass)
        if getattr(type(manager), "async_contracts", None) is not None:  # the memoised list
            contracts = await manager.async_contracts()
        else:
            store = await async_get_store(hass)
            ledger = manager._transactions  # noqa: SLF001
            accounts = manager._accounts  # noqa: SLF001
            txns = counted_transactions(ledger, accounts) + pending_debits(ledger)
            contracts = build_contracts(
                txns,
                store,
                own_names=own_account_names(accounts),
                owner_of=owner_lookup(manager),
            )
            await store.async_save_if_changed()
        resolved = resolve_bookings(transactions, contracts, labels.bookings)
        names = dict(labels.custom)
    except Exception:  # noqa: BLE001 - labels are an addition, the export must still work
        _LOGGER.warning("Label resolution for the export failed", exc_info=True)
        return None

    def labels_of(tx: dict[str, Any]) -> list[str]:
        info = resolved.get(booking_key(tx) or "") or {}
        ids = [
            *(info.get("labels_inherited") or []),
            *(info.get("labels_own") or []),
            *(info.get("labels_auto") or []),
        ]
        return [names.get(i, i) for i in dict.fromkeys(ids)]

    return labels_of


async def _async_audit(manager: Any) -> None:
    """Audit trail: the event type only, never what was exported."""
    creds = getattr(manager, "_credential_manager", None)
    if creds is None:
        return
    try:
        await creds._audit_log("transactions_exported")  # noqa: SLF001
    except Exception:  # noqa: BLE001 - the audit trail must not block the export
        _LOGGER.debug("Export audit entry failed", exc_info=True)


async def async_export_csv(
    hass: HomeAssistant,
    manager: Any,
    date_from: str | None = None,
    date_to: str | None = None,
    categories: list[str] | None = None,
) -> str:
    """Write the filtered ledger to a short-lived CSV file; return its path."""
    filtered = filter_transactions(
        list(manager._transactions), date_from, date_to, categories  # noqa: SLF001
    )
    rows = await async_export_rows(hass, manager, filtered)
    export_dir = Path(hass.config.path(EXPORT_DIR_NAME))
    filepath = await hass.async_add_executor_job(_write_export, export_dir, rows)

    _schedule_expiry(hass, filepath, EXPORT_TTL_HOURS * 3600)

    _LOGGER.info("Exported %d transactions (deleted after %dh)", len(rows), EXPORT_TTL_HOURS)
    return str(filepath)


def _schedule_expiry(hass: HomeAssistant, filepath: Path, delay: float) -> None:
    """Delete ``filepath`` after ``delay`` seconds; unload cancels the timer."""
    from homeassistant.helpers.event import async_call_later

    timers = hass.data.setdefault(DOMAIN, {}).setdefault(_TIMERS_KEY, {})

    async def _expire(_now: Any) -> None:
        timers.pop(str(filepath), None)
        await hass.async_add_executor_job(_unlink, filepath)

    old = timers.pop(str(filepath), None)
    if old:
        old()
    timers[str(filepath)] = async_call_later(hass, max(delay, 0), _expire)


async def async_cleanup_exports(hass: HomeAssistant, *, remove_all: bool = False) -> None:
    """Remove stale exports (setup) or every export and its timers (unload).

    At setup a restart has dropped the deletion timers: a file still inside
    its TTL gets a timer again for the time it has left, so no export outlives
    the hour the service promises.

    Never raises: a failed cleanup must not block setup or unload.
    """
    try:
        if remove_all:
            for cancel in hass.data.get(DOMAIN, {}).pop(_TIMERS_KEY, {}).values():
                cancel()
        export_dir = Path(hass.config.path(EXPORT_DIR_NAME))
        survivors = await hass.async_add_executor_job(
            _cleanup_old_exports, export_dir, remove_all
        )
        timers = hass.data.get(DOMAIN, {}).get(_TIMERS_KEY, {})
        for filepath, remaining in survivors:
            if str(filepath) not in timers:
                _schedule_expiry(hass, filepath, remaining)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Export cleanup failed", exc_info=True)


def _write_export(export_dir: Path, rows: list[dict[str, str]]) -> Path:
    """Create the folder, drop stale files, write the new one (executor)."""
    export_dir.mkdir(exist_ok=True)
    _cleanup_old_exports(export_dir)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filepath = export_dir / f"finance_export_{timestamp}.csv"
    _write_csv(filepath, rows)
    return filepath


def _write_csv(filepath: Path, rows: list[dict[str, str]]) -> None:
    """Write export rows to a CSV file (sync, runs in executor)."""
    with filepath.open("w", newline="", encoding="utf-8-sig") as f:
        f.write(render_csv(rows))


def _unlink(filepath: Path) -> None:
    try:
        filepath.unlink(missing_ok=True)
    except OSError as err:
        _LOGGER.debug("Could not remove export %s: %s", filepath.name, err)


def _cleanup_old_exports(
    export_dir: Path, remove_all: bool = False
) -> list[tuple[Path, float]]:
    """Remove CSV files older than the TTL (every one with ``remove_all``).

    Returns the kept files with the seconds each has left of its TTL.
    """
    now = datetime.now()
    ttl_seconds = EXPORT_TTL_HOURS * 3600
    survivors: list[tuple[Path, float]] = []
    for f in export_dir.glob("finance_export_*.csv"):
        try:
            age_seconds = (now - datetime.fromtimestamp(f.stat().st_mtime)).total_seconds()
            if remove_all or age_seconds > ttl_seconds:
                f.unlink()
                _LOGGER.debug("Cleaned up old export: %s", f.name)
            else:
                # A future mtime (clock change) never extends the TTL.
                survivors.append((f, min(ttl_seconds - age_seconds, ttl_seconds)))
        except (OSError, ValueError, OverflowError) as err:
            # OSError: permission changes, concurrent removal.
            # ValueError / OverflowError: corrupted st_mtime values on weird
            # filesystems. Either way, don't abort the loop — log and skip.
            _LOGGER.debug("Could not clean up old export %s: %s", f.name, err)
    if remove_all:
        try:
            export_dir.rmdir()
        except OSError:
            pass  # missing, or someone put other files there
    return survivors
