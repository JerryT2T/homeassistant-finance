"""CSV export: layout, formula guard, counted column, file lifecycle, download view.

Covers:
1. build_rows / _write_csv: header order, umlauts, defaults, decimal comma
2. formula injection: text cells starting with = + - @ TAB CR get a leading apostrophe,
   the amount column stays a number
3. counterparty: creditor for a debit, debtor for a credit
4. counted: the rows marked "yes" are exactly counted.counted_transactions
5. account: name plus the IBAN's last four digits, never the IBAN
6. _cleanup_old_exports: TTL, non-matching names, swallowed errors, remove_all
7. async_export_csv: the file is written and a timer deletes it without a further export
8. async_cleanup_exports: re-arms the timer of a young leftover after a restart, never raises
9. GET /export.csv: 403 for non-admins, CSV attachment for admins, no bank call
"""

from __future__ import annotations

import csv
import io
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from custom_components.finance_dashboard import export as export_mod
from custom_components.finance_dashboard.counted import counted_transactions
from custom_components.finance_dashboard.export import (
    EXPORT_TTL_HOURS,
    FIELDNAMES,
    _cleanup_old_exports,
    _write_csv,
    build_rows,
    csv_bytes,
)

IBAN = "DE89370400440532013000"


def _read(fp: Path) -> list[dict[str, str]]:
    with fp.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f, delimiter=";"))


def _tx(day: str, amount: str, **extra) -> dict:
    return {
        "bookingDate": day,
        "transactionAmount": {"amount": amount, "currency": "EUR"},
        **extra,
    }


# ---------------------------------------------------------------------------
# Layout
# ---------------------------------------------------------------------------


def test_write_csv_header_and_standard_row(tmp_path: Path):
    fp = tmp_path / "out.csv"
    txns = [
        _tx(
            "2026-05-10",
            "-49.99",
            creditorName="Amazon",
            remittanceInformationUnstructured="Order 123",
            category="subscriptions",
            _status="booked",
        )
    ]
    _write_csv(fp, build_rows(txns))

    first = fp.read_text(encoding="utf-8-sig").splitlines()[0]
    assert first == ";".join(FIELDNAMES)
    row = _read(fp)[0]
    assert row["date"] == "2026-05-10"
    assert row["amount"] == "-49,99"  # decimal comma for German Excel, still a number
    assert row["currency"] == "EUR"
    assert row["counterparty"] == "Amazon"
    assert row["description"] == "Order 123"
    assert row["category"] == "subscriptions"
    assert row["counted"] == "yes"
    assert row["status"] == "booked"


def test_write_csv_empty_list_writes_header_only(tmp_path: Path):
    fp = tmp_path / "empty.csv"
    _write_csv(fp, build_rows([]))
    lines = [line for line in fp.read_text(encoding="utf-8-sig").splitlines() if line]
    assert lines == [";".join(FIELDNAMES)]


def test_write_csv_umlauts_roundtrip(tmp_path: Path):
    fp = tmp_path / "umlauts.csv"
    txns = [
        _tx(
            "2026-05-10",
            "-12.50",
            creditorName="Müller Gärtnerei",
            remittanceInformationUnstructured="Rechnung Ü-Ber Größe",
        )
    ]
    _write_csv(fp, build_rows(txns))
    row = _read(fp)[0]
    assert row["counterparty"] == "Müller Gärtnerei"
    assert row["description"] == "Rechnung Ü-Ber Größe"


def test_missing_keys_fall_back_to_defaults():
    row = build_rows([{"bookingDate": "2026-05-10"}])[0]
    assert row["amount"] == "0"
    assert row["currency"] == "EUR"
    assert row["counterparty"] == ""
    assert row["description"] == ""
    assert row["category"] == "other"
    assert row["owner"] == ""
    assert row["labels"] == ""
    assert row["status"] == "booked"


def test_rows_are_oldest_first_and_carry_owner_and_labels():
    txns = [_tx("2026-05-12", "-1.00"), _tx("2026-05-01", "-2.00")]
    rows = build_rows(
        txns,
        owner_of=lambda tx: "Anna",
        labels_of=lambda tx: ["energy", "Mein Label"],
    )
    assert [r["date"] for r in rows] == ["2026-05-01", "2026-05-12"]
    assert rows[0]["owner"] == "Anna"
    assert rows[0]["labels"] == "energy, Mein Label"


# ---------------------------------------------------------------------------
# Formula injection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        '=HYPERLINK("http://x","Rechnung")',
        "+cmd|' /C calc'!A0",
        "-2+3",
        "@SUM(A1)",
        "\tTab",
        "\rCR",
    ],
)
def test_formula_like_text_gets_an_apostrophe(tmp_path: Path, text: str):
    fp = tmp_path / "inj.csv"
    txns = [_tx("2026-05-10", "25.00", debtorName=text, remittanceInformationUnstructured=text)]
    _write_csv(fp, build_rows(txns, owner_of=lambda tx: text, labels_of=lambda tx: [text]))
    row = _read(fp)[0]
    for col in ("counterparty", "description", "owner", "labels"):
        assert row[col] == "'" + text, col


def test_amount_and_plain_text_are_left_alone():
    txns = [
        _tx("2026-05-10", "-25.00", creditorName="Miete",
            remittanceInformationUnstructured="Größe"),
        _tx("2026-05-11", "=1+1", creditorName="X"),
    ]
    rows = build_rows(txns)
    assert rows[0]["amount"] == "-25,00"
    assert rows[0]["counterparty"] == "Miete"
    assert rows[0]["description"] == "Größe"
    # a non-numeric amount is text and gets escaped like any other cell
    assert rows[1]["amount"] == "'=1+1"


# ---------------------------------------------------------------------------
# Counterparty, account
# ---------------------------------------------------------------------------


def test_counterparty_is_the_payer_of_a_credit():
    txns = [
        _tx("2026-05-01", "2500.00", debtorName="Arbeitgeber GmbH", creditorName="Anna Muster"),
        _tx("2026-05-02", "-80.00", debtorName="Anna Muster", creditorName="Stadtwerke"),
    ]
    rows = build_rows(txns)
    assert rows[0]["counterparty"] == "Arbeitgeber GmbH"
    assert rows[1]["counterparty"] == "Stadtwerke"


def test_account_shows_name_and_last_four_digits_only():
    accounts = [{"id": "uid-1", "key": "k1", "iban": IBAN}]
    txns = [_tx("2026-05-01", "-1.00", _account_key="k1", _account_name="Giro")]
    row = build_rows(txns, accounts=accounts)[0]
    assert row["account"] == "Giro (****3000)"
    assert IBAN not in csv_bytes([row]).decode("utf-8-sig")


# ---------------------------------------------------------------------------
# Counted column = the one counting rule
# ---------------------------------------------------------------------------


def test_counted_yes_rows_are_exactly_the_counted_transactions():
    ledger = [
        _tx("2026-05-01", "-50.00", remittanceInformationUnstructured="rewe"),
        _tx("2026-05-02", "-200.00", remittanceInformationUnstructured="chain",
            _transfer_chain_id="c1"),
        _tx("2026-05-03", "-300.00", remittanceInformationUnstructured="own",
            category="transfers"),
        _tx("2026-05-04", "-9.00", remittanceInformationUnstructured="pending",
            _status="pending"),
        {"transactionAmount": {"amount": "-1.00"}, "remittanceInformationUnstructured": "undated"},
        _tx("2026-05-05", "1000.00", remittanceInformationUnstructured="salary"),
    ]
    rows = build_rows(ledger, ledger=ledger, accounts=[])
    marked = {r["description"]: r["counted"] for r in rows}
    expected = {t["remittanceInformationUnstructured"] for t in counted_transactions(ledger, [])}
    assert {d for d, c in marked.items() if c == "yes"} == expected == {"rewe", "salary"}
    assert marked["chain"] == "transfer_chain"
    assert marked["own"] == "own_transfer"
    assert marked["pending"] == "pending"
    assert marked["undated"] == "undated"


def test_counted_is_decided_on_the_whole_ledger_not_the_filtered_slice():
    leg = _tx("2026-05-02", "-200.00", _transfer_chain_id="c1")
    other = _tx("2026-05-01", "-5.00")
    rows = build_rows([leg], ledger=[other, leg])
    assert rows[0]["counted"] == "transfer_chain"


# ---------------------------------------------------------------------------
# _cleanup_old_exports
# ---------------------------------------------------------------------------


def _backdate(path: Path, hours: float) -> None:
    ts = time.time() - hours * 3600
    os.utime(path, (ts, ts))


def test_cleanup_removes_files_older_than_ttl(tmp_path: Path):
    old = tmp_path / "finance_export_old.csv"
    fresh = tmp_path / "finance_export_fresh.csv"
    old.write_text("stale")
    fresh.write_text("fresh")
    _backdate(old, EXPORT_TTL_HOURS + 1)

    _cleanup_old_exports(tmp_path)

    assert not old.exists()
    assert fresh.exists()


def test_cleanup_remove_all_takes_fresh_files_and_the_folder(tmp_path: Path):
    folder = tmp_path / "exports"
    folder.mkdir()
    (folder / "finance_export_fresh.csv").write_text("fresh")

    _cleanup_old_exports(folder, remove_all=True)

    assert not folder.exists()


def test_cleanup_ignores_non_matching_filenames(tmp_path: Path):
    unrelated = tmp_path / "other.csv"
    unrelated.write_text("keep me")
    _backdate(unrelated, 10)

    _cleanup_old_exports(tmp_path, remove_all=True)

    assert unrelated.exists()  # and the folder stays because it is not empty


def test_cleanup_missing_directory_is_a_noop(tmp_path: Path):
    _cleanup_old_exports(tmp_path / "missing")
    _cleanup_old_exports(tmp_path / "missing", remove_all=True)


def test_cleanup_swallows_oserror_on_unlink(tmp_path: Path, monkeypatch):
    locked = tmp_path / "finance_export_locked.csv"
    other = tmp_path / "finance_export_other.csv"
    locked.write_text("locked")
    other.write_text("other")
    _backdate(locked, EXPORT_TTL_HOURS + 1)
    _backdate(other, EXPORT_TTL_HOURS + 1)

    original_unlink = Path.unlink

    def _selective_unlink(self: Path, *args, **kwargs):
        if self.name == "finance_export_locked.csv":
            raise PermissionError(f"locked: {self}")
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", _selective_unlink)

    _cleanup_old_exports(tmp_path)

    assert locked.exists()
    assert not other.exists()


def test_cleanup_swallows_valueerror_on_corrupt_mtime(tmp_path: Path, monkeypatch):
    target = tmp_path / "finance_export_corrupt.csv"
    target.write_text("x")

    import datetime as _dt

    real_fromtimestamp = _dt.datetime.fromtimestamp
    call_count = {"n": 0}

    def _bad_fromtimestamp(ts):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise OverflowError("mtime out of range")
        return real_fromtimestamp(ts)

    monkeypatch.setattr(
        "custom_components.finance_dashboard.export.datetime",
        type("_DT", (), {
            "fromtimestamp": staticmethod(_bad_fromtimestamp),
            "now": _dt.datetime.now,
        }),
    )

    _cleanup_old_exports(tmp_path)
    assert target.exists()


# ---------------------------------------------------------------------------
# Service file lifecycle
# ---------------------------------------------------------------------------


class _Manager:
    def __init__(self, txs: list[dict] | None = None) -> None:
        self._transactions = txs if txs is not None else [
            _tx(f"2026-01-{d:02d}", str(-d), remittanceInformationUnstructured="Rewe Markt",
                _account_key="k1", _account_name="Giro")
            for d in range(1, 6)
        ]
        self._accounts = [{"id": "uid-1", "key": "k1", "iban": IBAN}]
        self.live_calls = 0

    def _classifier(self):
        from custom_components.finance_dashboard.household_summary import Classifier

        return Classifier(None, [], None, [])

    def get_cached_transactions(self, limit=100):
        return self._transactions[:limit]

    async def async_refresh_transactions(self, *a, **k):  # pragma: no cover
        self.live_calls += 1
        raise AssertionError("an export must not hit the bank")


def _fake_hass(tmp_path: Path):
    async def _run(func, *args):
        return func(*args)

    return SimpleNamespace(
        config=SimpleNamespace(path=lambda name: str(tmp_path / name)),
        data={},
        async_add_executor_job=_run,
    )


async def test_service_export_file_is_deleted_by_its_timer(tmp_path: Path, monkeypatch):
    hass = _fake_hass(tmp_path)
    scheduled: list = []

    def _call_later(_hass, delay, action):
        scheduled.append((delay, action))
        return lambda: scheduled.append("cancelled")

    monkeypatch.setattr("homeassistant.helpers.event.async_call_later", _call_later)
    manager = _Manager()

    path = Path(await export_mod.async_export_csv(hass, manager, date_from="2026-01-03"))

    assert path.exists()
    assert path.parent.name == export_mod.EXPORT_DIR_NAME
    rows = _read(path)
    assert [r["date"] for r in rows] == ["2026-01-03", "2026-01-04", "2026-01-05"]
    assert rows[0]["account"] == "Giro (****3000)"
    assert manager.live_calls == 0

    delay, action = scheduled[0]
    assert delay == EXPORT_TTL_HOURS * 3600
    await action(None)  # no further export needed for the file to go
    assert not path.exists()


async def test_unload_cleanup_cancels_timers_and_removes_every_export(tmp_path: Path, monkeypatch):
    hass = _fake_hass(tmp_path)
    cancelled: list = []
    monkeypatch.setattr(
        "homeassistant.helpers.event.async_call_later",
        lambda _h, _d, _a: lambda: cancelled.append(True),
    )
    path = Path(await export_mod.async_export_csv(hass, _Manager()))
    assert path.exists()

    await export_mod.async_cleanup_exports(hass, remove_all=True)

    assert cancelled == [True]
    assert not path.exists()
    assert not path.parent.exists()


async def test_setup_cleanup_rearms_timer_for_a_young_leftover(tmp_path: Path, monkeypatch):
    """A restart drops the deletion timer: setup must arm it again for the rest."""
    hass = _fake_hass(tmp_path)
    scheduled: list = []

    def _call_later(_hass, delay, action):
        scheduled.append((delay, action))
        return lambda: None

    monkeypatch.setattr("homeassistant.helpers.event.async_call_later", _call_later)
    folder = tmp_path / export_mod.EXPORT_DIR_NAME
    folder.mkdir()
    young = folder / "finance_export_20261209_100000.csv"
    young.write_text("x", encoding="utf-8")
    half_hour_ago = time.time() - 0.5 * 3600
    os.utime(young, (half_hour_ago, half_hour_ago))
    stale = folder / "finance_export_20261209_080000.csv"
    stale.write_text("x", encoding="utf-8")
    two_hours_ago = time.time() - 2 * 3600
    os.utime(stale, (two_hours_ago, two_hours_ago))

    await export_mod.async_cleanup_exports(hass)

    assert not stale.exists()
    assert young.exists()
    assert len(scheduled) == 1
    delay, action = scheduled[0]
    assert 0 < delay <= EXPORT_TTL_HOURS * 3600 / 2 + 60
    assert str(young) in hass.data[export_mod.DOMAIN][export_mod._TIMERS_KEY]

    await action(None)
    assert not young.exists()
    assert str(young) not in hass.data[export_mod.DOMAIN][export_mod._TIMERS_KEY]


async def test_setup_cleanup_keeps_a_live_timer(tmp_path: Path, monkeypatch):
    """A file whose timer is still running is not scheduled twice."""
    hass = _fake_hass(tmp_path)
    scheduled: list = []
    monkeypatch.setattr(
        "homeassistant.helpers.event.async_call_later",
        lambda _h, delay, _a: scheduled.append(delay) or (lambda: None),
    )
    await export_mod.async_export_csv(hass, _Manager())

    await export_mod.async_cleanup_exports(hass)

    assert scheduled == [EXPORT_TTL_HOURS * 3600]


async def test_cleanup_exports_never_raises():
    broken = SimpleNamespace(data={}, config=None)  # .config.path raises
    await export_mod.async_cleanup_exports(broken)
    await export_mod.async_cleanup_exports(broken, remove_all=True)


# ---------------------------------------------------------------------------
# GET /export.csv
# ---------------------------------------------------------------------------


def _request(admin: bool, query: dict | None = None):
    user = MagicMock()
    user.is_admin = admin
    req = MagicMock()
    req.get.side_effect = lambda k, d=None: user if k == "hass_user" else d
    req.query = query or {}
    req.app = {"hass": MagicMock()}
    return req


async def _get(request, manager):
    from custom_components.finance_dashboard.api import data as api_data

    view = api_data.FinanceDashboardExportView()
    view.json = lambda data, status_code=200: SimpleNamespace(data=data, status=status_code)
    with patch.object(api_data, "_get_manager", return_value=manager):
        return await view.get(request)


async def test_export_view_refuses_non_admins():
    manager = _Manager()
    resp = await _get(_request(False), manager)
    assert resp.status == 403
    assert resp.data == {"error": "admin_required"}


async def test_export_view_sends_the_filtered_csv_as_attachment():
    manager = _Manager()
    manager._transactions[1]["remittanceInformationUnstructured"] = '=HYPERLINK("http://x")'
    resp = await _get(_request(True, {"from": "2026-01-02", "to": "2026-01-04"}), manager)

    assert resp.status == 200
    assert resp.content_type == "text/csv"
    assert resp.headers["Content-Disposition"].startswith('attachment; filename="finance_export_')
    assert resp.headers["Cache-Control"] == "no-store"
    rows = list(csv.DictReader(io.StringIO(resp.body.decode("utf-8-sig")), delimiter=";"))
    assert [r["date"] for r in rows] == ["2026-01-02", "2026-01-03", "2026-01-04"]
    assert rows[0]["description"] == "'=HYPERLINK(\"http://x\")"
    assert IBAN not in resp.body.decode("utf-8-sig")
    assert manager.live_calls == 0


async def test_export_view_unconfigured():
    resp = await _get(_request(True), None)
    assert resp.status == 404
