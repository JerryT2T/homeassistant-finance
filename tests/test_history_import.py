"""History import (#121): local parsing, validation, duplicates, batches, detection."""

from __future__ import annotations

from datetime import date

import pytest

from custom_components.finance_dashboard import history_import as hi
from custom_components.finance_dashboard.categorizer import TransactionCategorizer
from custom_components.finance_dashboard.contracts import build_contracts, own_account_names
from custom_components.finance_dashboard.data_store import Ledger
from custom_components.finance_dashboard.household_summary import counted_transactions, pending_debits
from custom_components.finance_dashboard.transfer_detector import (
    detect_transfer_chains,
    enrich_transactions,
)
from tests.fixtures.contracts.cases import GIRO, build
from tests.test_contract_acceptance import EXPECTED, SPEC, _pair
from tests.test_contracts import blank_store

TODAY = date(2026, 11, 1)


def _german_csv(txns: list[dict]) -> bytes:
    """A bank-style export of fixture rows: preamble, German headers, decimal comma."""
    lines = [
        "Umsatzanzeige;;;",
        "Konto;Muster;;",
        "",
        "Buchungstag;Beguenstigter/Zahlungspflichtiger;Verwendungszweck;Betrag",
    ]
    for t in txns:
        d = date.fromisoformat(t["bookingDate"])
        amt = float(t["transactionAmount"]["amount"])
        name = t.get("creditorName") or t.get("debtorName")
        text = t["remittanceInformationUnstructured"]
        lines.append(f"{d:%d.%m.%Y};{name};{text};" + f"{amt:.2f}".replace(".", ","))
    return ("\n".join(lines) + "\n").encode("cp1252")


def _parse(data: bytes):
    table = hi.read_table(data)
    cands, mapping = hi.rows_from_table(table)
    assert mapping is not None
    return hi.validate_rows(cands, today=TODAY)


def test_amount_formats():
    assert hi.parse_amount("-1.234,56") == -1234.56
    assert hi.parse_amount("89,00-") == -89.0
    assert hi.parse_amount("1,234.56") == 1234.56
    assert hi.parse_amount("+12.5 EUR") == 12.5
    assert hi.parse_amount("1.234") == 1234.0
    assert hi.parse_amount("abc") is None


def test_date_formats():
    assert hi.parse_date("20.11.2025") == date(2025, 11, 20)
    assert hi.parse_date("2025-11-20T00:00:00") == date(2025, 11, 20)
    assert hi.parse_date("31.02.2025") is None


def test_german_csv_with_preamble_and_debit_credit_columns():
    csv = (
        "Auszug\n\nDatum;Name;Zweck;Soll;Haben\n"
        "01.10.2025;Muster GmbH;Miete;800,00;\n05.10.2025;Arbeitgeber;Lohn;;2.500,00\n"
    )
    valid, invalid = _parse(csv.encode("utf-8"))
    assert not invalid
    assert [r["amount"] for r in valid] == [-800.0, 2500.0]


def test_invalid_rows_are_listed_not_dropped():
    csv = "Datum;Name;Betrag\n01.10.2025;A;-5,00\nkaputt;B;-3,00\n02.10.2025;C;viel\n02.10.2099;D;-1,00\n"
    valid, invalid = _parse(csv.encode())
    assert len(valid) == 1
    assert [i["reason"] for i in invalid] == ["bad_date", "bad_amount", "date_out_of_range"]
    assert all(i["line"] for i in invalid)


def test_unreadable_layout_has_no_mapping():
    table = hi.read_table(b"foo bar\nbaz qux\n")
    assert hi.rows_from_table(table)[1] is None


def test_binary_is_rejected():
    with pytest.raises(hi.ImportFileError):
        hi.read_table(b"\x00\x01\x02" * 100)


# --- PDF statements (#147) ------------------------------------------------------------
# Invented sample statements only: no real names, accounts or amounts.


def _pdf(pages: list[list[tuple[float, str]]] | list[list[list[tuple[float, str]]]]) -> bytes:
    """A minimal text PDF.  Each page is a list of lines, each line a list of (x, text) cells."""

    def esc(text: str) -> bytes:
        raw = text.encode("cp1252")
        return raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")

    objects: list[bytes] = []
    kids = []
    font_id = 3
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(b"")  # pages, filled below
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    for page in pages:
        ops = []
        y = 800
        for line in page:
            for x, text in line:
                ops.append(b"BT /F1 9 Tf %d %d Td (" % (x, y) + esc(text) + b") Tj ET")
            y -= 14
        stream = b"\n".join(ops)
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
        content_id = len(objects)
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents %d 0 R "
            b"/Resources << /Font << /F1 %d 0 R >> >> >>" % (content_id, font_id)
        )
        kids.append(len(objects))
    objects[1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (
        b" ".join(b"%d 0 R" % k for k in kids),
        len(kids),
    )
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for n, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % n + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)


def _cells(*cells: str) -> list[tuple[float, str]]:
    """One table row: booking day, value day, description, amount, balance at fixed columns."""
    xs = (40, 90, 140, 420, 500)
    return [(x, c) for x, c in zip(xs, cells, strict=False) if c]


STATEMENT = [
    [
        [(40, "Musterbank - Kontoauszug 3/2025")],
        [(40, "IBAN DE00 1234 5678 9012 3456 78")],
        [(40, "Zeitraum 01.03.2025 bis 31.03.2025")],
        _cells("Buchung", "Valuta", "Vorgang", "Betrag", "Saldo"),
        _cells("01.03.", "01.03.", "Alter Kontostand", "", "1.000,00"),
        _cells("03.03.", "03.03.", "SEPA-Lastschrift Stadtwerke Beispielstadt", "-89,00", "911,00"),
        [(140, "Abschlag Strom März")],
        [(140, "Kundennr 4711")],
        _cells("15.03.", "15.03.", "Gutschrift", "2.500,00", "3.411,00"),
        [(140, "Erika Beispiel")],
        [(140, "Gehalt März")],
        _cells("20.03.", "20.03.", "Kartenzahlung Bäckerei Kornfeld", "12,40-", "3.398,60"),
    ],
    [
        [(40, "Seite 2 von 2")],
        _cells("28.03.", "28.03.", "Dauerauftrag Muster Wohnbau GmbH", "-800,00", "2.598,60"),
        [(140, "Miete Wohnung 3 OG")],
        _cells("31.03.", "31.03.", "Neuer Kontostand", "", "2.598,60"),
    ],
]


def test_pdf_statement_rows_through_the_same_validation():
    pytest.importorskip("pypdf")
    table = hi.read_table(_pdf(STATEMENT))
    assert table.kind == "pdf"
    cands, mapping = hi.rows_from_table(table)
    assert mapping == {}
    valid, invalid = hi.validate_rows(cands, today=TODAY)
    assert not invalid
    assert [(r["date"], r["amount"]) for r in valid] == [
        ("2025-03-03", -89.0),
        ("2025-03-15", 2500.0),
        ("2025-03-20", -12.4),
        ("2025-03-28", -800.0),
    ]
    first, credit, card, rent = valid
    assert first["counterparty"] == "Stadtwerke Beispielstadt"
    assert "Abschlag Strom März" in first["text"] and first["text"].startswith("SEPA-Lastschrift")
    assert credit["counterparty"] == "Erika Beispiel" and "Gehalt März" in credit["text"]
    assert card["counterparty"] == "Bäckerei Kornfeld"
    # the page header between bookings is not swallowed as purpose text
    assert rent["counterparty"] == "Muster Wohnbau GmbH" and "Seite" not in rent["text"]


def test_pdf_preview_classifies_like_csv():
    pytest.importorskip("pypdf")
    _, cands, mapping = hi.parse_upload(_pdf(STATEMENT))
    valid, _ = hi.validate_rows(cands, today=TODAY)
    ledger = Ledger(None)
    ledger.ingest(
        "acc",
        [
            {
                "transactionId": "b1",
                "bookingDate": "2025-03-03",
                "transactionAmount": {"amount": "-89.00", "currency": "EUR"},
                "creditorName": "Stadtwerke Beispielstadt",
                "remittanceInformationUnstructured": "Abschlag",
            }
        ],
        [],
        date_from="2025-03-01",
    )
    rows, summary = hi.classify_rows(valid, ledger.transactions("acc"), window_start="2025-03-25")
    assert [r["status"] for r in rows] == ["duplicate", "new", "new", "overlap"]
    assert (summary["new"], summary["duplicate"], summary["overlap"]) == (2, 1, 1)
    new = [r for r in rows if r["status"] == "new"]
    assert ledger.add_import_batch("acc", "p1", hi.to_ledger_transactions(new, "p1"), hi.batch_summary(new)) == 2
    assert ledger.remove_import_batch("p1") == 2


def test_pdf_lines_year_rollover_and_markers():
    lines = [
        "Kontoauszug 1/2026 vom 02.01.2026",
        "30.12. 30.12. Lastschrift",
        "Versicherung Beispiel AG",
        "Beitrag 2026 120,00 S",
        "02.01. Gutschrift Erstattung Beispiel 15,00 H",
        "02.01.2026 Abschluss Entgelt -4,90",
    ]
    rows = hi.rows_from_pdf_lines(lines)
    assert [(r["date"], r["amount"], r["counterparty"]) for r in rows] == [
        ("2025-12-30", -120.0, "Versicherung Beispiel AG"),  # amount from the line below
        ("2026-01-02", 15.0, "Erstattung Beispiel"),
        ("2026-01-02", -4.9, "Entgelt"),
    ]


def test_pdf_yearless_dates_roll_over_after_a_december_reference():
    # Codex #147: the only full date is in December, the statement runs into January
    lines = [
        "Auszug erstellt am 28.12.2025",
        "30.12. Lastschrift Beispiel Strom -50,00",
        "02.01. Lastschrift Beispiel Wasser -20,00",
        "15.01. Gutschrift Beispiel Lohn 1.000,00",
    ]
    rows = hi.rows_from_pdf_lines(lines)
    assert [r["date"] for r in rows] == ["2025-12-30", "2026-01-02", "2026-01-15"]


def test_pdf_oversized_page_content_is_refused(monkeypatch):
    pytest.importorskip("pypdf")
    monkeypatch.setattr(hi, "MAX_PDF_PAGE_BYTES", 50)
    with pytest.raises(hi.ImportFileError) as exc:
        hi.read_table(_pdf(STATEMENT))
    assert exc.value.code == "too_many_rows"


def test_pdf_without_debit_markers_goes_the_ai_way():
    # separate Soll/Haben columns flatten to unsigned numbers: never guess the sign
    lines = ["Datum Text Soll Haben", "03.03.2025 Stadtwerke 89,00", "15.03.2025 Gehalt 2.500,00"]
    assert hi.rows_from_pdf_lines(lines) is None
    assert hi.rows_from_pdf_lines(["Sehr geehrte Kundin", "Ihr Auszug liegt bei"]) is None


def test_pdf_ai_fallback_masks_the_text():
    pytest.importorskip("pypdf")
    data = _pdf([[[(40, "Umsatz an DE00 1234 5678 9012 3456 78 Stadtwerke 89,00")]]])
    table, cands, mapping = hi.parse_upload(data)
    assert mapping is None and not cands
    chunk = "\n".join(hi.ai_chunks(table))
    assert "Stadtwerke" in chunk and "5678" not in chunk and "[IBAN]" in chunk


def test_pdf_without_text_and_with_password_are_rejected():
    pypdf = pytest.importorskip("pypdf")
    import io

    with pytest.raises(hi.ImportFileError) as exc:
        hi.read_table(_pdf([[]]))
    assert exc.value.code == "pdf_no_text"

    def encrypted(user_password: str) -> bytes:
        writer = pypdf.PdfWriter(clone_from=io.BytesIO(_pdf(STATEMENT)))
        writer.encrypt(user_password=user_password, owner_password="owner-x", algorithm="AES-128")
        buf = io.BytesIO()
        writer.write(buf)
        return buf.getvalue()

    with pytest.raises(hi.ImportFileError) as exc:
        hi.read_table(encrypted("secret"))
    assert exc.value.code == "pdf_encrypted"
    # print/copy protection with an empty user password is readable
    assert hi.rows_from_table(hi.read_table(encrypted("")))[1] == {}


def test_damaged_pdf_is_unreadable():
    pytest.importorskip("pypdf")
    with pytest.raises(hi.ImportFileError) as exc:
        hi.read_table(b"%PDF-1.7 truncated garbage")
    assert exc.value.code in ("unreadable", "pdf_no_text")


def test_ai_payload_masks_ibans():
    table = hi.read_table(
        b"Datum;Name;Zweck;Betrag\n01.10.2025;X;DE89 3704 0044 0532 0130 00 Ref 123456789012;-5,00\n"
    )
    chunk = "\n".join(hi.ai_chunks(table))
    assert "DE89" not in chunk and "0532" not in chunk and "123456789012" not in chunk
    assert "[IBAN]" in chunk and "[NUM]" in chunk


def test_ai_answer_parsing_and_validation():
    answer = (
        'Here you go:\n```json\n[{"date":"2025-03-01","amount":-12.5,"counterparty":"Shop","text":"x"},'
        '{"date":"nope","amount":1,"counterparty":"Y"}, 5]\n```'
    )
    rows = hi.parse_ai_answer(answer)
    valid, invalid = hi.validate_rows(rows, today=TODAY)
    assert len(valid) == 1 and valid[0]["currency"] == "EUR"
    assert [i["reason"] for i in invalid] == ["bad_date", "not_an_object"]
    assert hi.parse_ai_answer("no json here") is None


def _ledger_with_bank_rows() -> Ledger:
    ledger = Ledger(None)
    bank = [
        {
            "transactionId": "b1",
            "bookingDate": "2026-09-01",
            "transactionAmount": {"amount": "-50.00", "currency": "EUR"},
            "creditorName": "Strom AG",
            "remittanceInformationUnstructured": "Abschlag",
        }
    ]
    ledger.ingest("acc", bank, [], date_from="2026-08-01")
    return ledger


def test_classification_duplicate_overlap_new():
    ledger = _ledger_with_bank_rows()
    base = {"text": "", "currency": "EUR"}
    rows = [
        {"line": 1, "date": "2026-09-01", "amount": -50.0, "counterparty": "STROM AG", **base},
        {"line": 2, "date": "2026-09-10", "amount": -9.0, "counterparty": "Foo", **base},
        {"line": 3, "date": "2025-01-10", "amount": -9.0, "counterparty": "Foo", **base},
    ]
    out, summary = hi.classify_rows(rows, ledger.transactions("acc"), window_start="2026-08-03")
    assert [r["status"] for r in out] == ["duplicate", "overlap", "new"]
    assert summary["new"] == summary["duplicate"] == summary["overlap"] == 1


def test_batch_commit_reimport_and_undo():
    ledger = _ledger_with_bank_rows()
    row = {"line": 1, "date": "2025-01-10", "amount": -9.0, "counterparty": "Foo", "text": "t", "currency": "EUR"}
    rows = [row, dict(row, line=2)]
    txs = hi.to_ledger_transactions(rows, "b2")
    assert ledger.add_import_batch("acc", "b2", txs, hi.batch_summary(rows)) == 2  # genuine twins kept
    assert len(ledger.transactions("acc")) == 3
    assert ledger.import_batches()[0]["count"] == 2
    # the same file again is all duplicates
    again, _ = hi.classify_rows(rows, ledger.transactions("acc"), window_start="2026-08-03")
    assert {r["status"] for r in again} == {"duplicate"}
    # a later bank fetch keeps history older than its window
    ledger.ingest("acc", [], [], date_from="2026-08-01", truncated=False)
    assert len([t for t in ledger.transactions("acc") if t.get("_source")]) == 2
    assert ledger.remove_import_batch("b2") == 2
    assert ledger.import_batches() == []
    assert not [t for t in ledger.transactions("acc") if t.get("_source")]


def test_yearly_contracts_detected_after_import():
    """Fixture 'yearly contracts in 13-24 months' through the import path (#121)."""
    case = "yearly_contracts_long_history"
    accounts, fixture_txns = build(case)
    valid, invalid = _parse(_german_csv(fixture_txns))
    assert not invalid and len(valid) == len(fixture_txns)

    ledger = Ledger(None)
    rows, summary = hi.classify_rows(valid, [], window_start=None)
    assert summary["new"] == len(valid)
    ledger.add_import_batch(GIRO["id"], "t1", hi.to_ledger_transactions(rows, "t1"), hi.batch_summary(rows))

    categorizer = TransactionCategorizer()
    txns = ledger.transactions(GIRO["id"])
    for tx in txns:
        tx.update(
            {
                "_account_id": GIRO["id"],
                "_account_key": GIRO["id"],
                "_account_type": GIRO["type"],
                "_account_person": GIRO["person"],
            }
        )
        tx["category"] = categorizer.categorize(tx)
    chains, refunds = detect_transfer_chains(txns, accounts)
    txns = enrich_transactions(txns, chains, refunds)
    counted = counted_transactions(txns, accounts) + pending_debits(txns)
    found = build_contracts(
        counted,
        blank_store(),
        today=date.fromisoformat(SPEC[case].get("today", EXPECTED["today"])),
        own_names=own_account_names(accounts),
    )
    pairs, _ = _pair(found, SPEC[case]["contracts"])
    assert not [w for w, hit in pairs if hit is None]


def test_xlsx_roundtrip():
    openpyxl = pytest.importorskip("openpyxl")
    import io

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Buchungstag", "Name", "Verwendungszweck", "Betrag"])
    ws.append([date(2025, 3, 1), "Verein", "Beitrag", -30.0])
    buf = io.BytesIO()
    wb.save(buf)
    valid, invalid = _parse(buf.getvalue())
    assert not invalid and valid[0]["date"] == "2025-03-01" and valid[0]["amount"] == -30.0


def _xlsx(fill) -> bytes:
    openpyxl = pytest.importorskip("openpyxl")
    import io

    wb = openpyxl.Workbook()
    fill(wb.active)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_xlsx_zip_bomb_is_too_large():
    import io
    import zipfile

    pytest.importorskip("openpyxl")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/worksheets/sheet1.xml", b"0" * (4 * 1024 * 1024))
    with pytest.raises(hi.ImportFileError) as err:
        hi.read_table(buf.getvalue())
    assert err.value.code == "too_large_unpacked"


def test_xlsx_value_past_the_column_cap_is_refused():
    def fill(ws):
        ws.append(["Buchungstag", "Name", "Betrag"])
        ws.cell(row=2, column=hi.MAX_COLUMNS + 1, value="x")

    with pytest.raises(hi.ImportFileError) as err:
        hi.read_table(_xlsx(fill))
    assert err.value.code == "too_many_columns"


def test_xlsx_empty_rows_count_against_the_raw_cap(monkeypatch):
    monkeypatch.setattr(hi, "MAX_RAW_ROWS", 50)

    def fill(ws):
        ws.append(["Buchungstag", "Name", "Betrag"])
        ws.cell(row=60, column=1, value="x")

    with pytest.raises(hi.ImportFileError) as err:
        hi.read_table(_xlsx(fill))
    assert err.value.code == "too_many_rows"


def test_xlsx_rows_keep_their_declared_width():
    def fill(ws):
        ws.append(["Buchungstag", "Name", "Verwendungszweck", "Betrag"])
        ws.append([date(2025, 3, 1), "Verein", "Beitrag", -30.0])

    table = hi.read_table(_xlsx(fill))
    assert [len(r) for r in table.rows] == [4, 4]


def test_xlsx_without_a_dimension_tag_is_not_padded():
    import io
    import re
    import zipfile

    def fill(ws):
        ws.append(["Buchungstag", "Name", "Betrag"])
        ws.append([date(2025, 3, 1), "Verein", -30.0])

    src = zipfile.ZipFile(io.BytesIO(_xlsx(fill)))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename.startswith("xl/worksheets/"):
                data = re.sub(rb"<dimension[^>]*/>", b"", data)
            dst.writestr(item, data)
    table = hi.read_table(out.getvalue())
    assert [len(r) for r in table.rows] == [3, 3]


@pytest.mark.parametrize(
    "iban", ["DE89370400440532013000", "DE89 3704 0044 0532 0130 00", "de89370400440532013000",
     "GB29 NWBK 6016 1331 9268 19"]
)
def test_every_iban_spelling_is_masked(iban):
    # Codex #121: a short last group left the IBAN readable
    from custom_components.finance_dashboard.history_import import mask_sensitive

    assert mask_sensitive(f"Miete {iban} Juni") == "Miete [IBAN] Juni"


# --- DKB: payer and payee in two columns (#43) ---------------------------------------
# Invented names and amounts only.

DKB_CSV = (
    '"Buchungsdatum";"Wertstellung";"Status";"Zahlungspflichtige*r";"Zahlungsempfänger*in";'
    '"Verwendungszweck";"Umsatztyp";"IBAN";"Betrag (€)"\n'
    '"15.01.25";"15.01.25";"Gebucht";"Muster Arbeitgeber GmbH";"Erika Beispiel";'
    '"Gehalt Januar";"Eingang";"DE00 0000";"2.500,00"\n'
    '"20.01.25";"20.01.25";"Gebucht";"Erika Beispiel";"Bäckerei Kornfeld";'
    '"Kartenzahlung";"Ausgang";"DE00 0001";"-12,40"\n'
)


def test_dkb_header_maps_payer_and_payee():
    header = ["Zahlungspflichtige*r", "Zahlungsempfänger*in", "Betrag (€)"]
    assert [hi._norm_header(h) for h in header] == ["zahlungspflichtige", "zahlungsempfänger", "betrag"]
    mapping = hi.guess_mapping(["Buchungsdatum", *header])
    assert mapping["payer"] == 1 and mapping["counterparty"] == 2


def test_dkb_credit_takes_the_payer_debit_the_payee():
    valid, invalid = _parse(DKB_CSV.encode("utf-8-sig"))
    assert not invalid
    credit, debit = valid
    assert (credit["amount"], credit["counterparty"]) == (2500.0, "Muster Arbeitgeber GmbH")
    assert (debit["amount"], debit["counterparty"]) == (-12.4, "Bäckerei Kornfeld")
    salary, card = hi.to_ledger_transactions(valid, "dkb")
    assert salary["debtorName"] == "Muster Arbeitgeber GmbH" and "creditorName" not in salary
    assert card["creditorName"] == "Bäckerei Kornfeld" and "debtorName" not in card


def test_payer_column_fills_an_empty_payee():
    assert hi._row_party("-5,00", "", "Verein") == "Verein"
    assert hi._row_party("5,00", "Verein", "") == "Verein"
    assert hi._row_party("", "Verein", "Erika Beispiel") == "Verein"


def test_amount_formats_shared_with_the_sheet_import():
    from custom_components.finance_dashboard import number_parse

    assert hi.parse_amount is number_parse.parse_amount
    assert hi.parse_amount("0,125") == 0.125  # a leading zero is never a thousands group
    assert hi.parse_amount("1,2345") == 1.2345
    assert hi.parse_amount("1.200") == 1200.0


# --- one duplicate rule for preview and ledger (#50) ---------------------------------

WINDOW = "2026-08-03"


def _old_bank_ledger(*rows: tuple[str, str, str]) -> Ledger:
    """A ledger holding bank rows older than the fetch window (the ledger keeps them)."""
    ledger = Ledger(None)
    bank = [
        {
            "transactionId": f"o{n}",
            "bookingDate": day,
            "transactionAmount": {"amount": amount, "currency": "EUR"},
            "creditorName": party,
            "remittanceInformationUnstructured": "",
        }
        for n, (day, amount, party) in enumerate(rows)
    ]
    ledger.ingest("acc", bank, [], date_from=None, truncated=True)
    return ledger


def _file_row(line: int, day: str, amount: float, party: str) -> dict:
    return {"line": line, "date": day, "amount": amount, "counterparty": party, "text": "", "currency": "EUR"}


def test_file_row_a_day_off_a_bank_row_is_a_duplicate():
    ledger = _old_bank_ledger(("2025-01-10", "-23.90", "Kiosk am Markt"))
    out, _ = hi.classify_rows(
        [_file_row(1, "2025-01-11", -23.9, "Kiosk am Markt")], ledger.transactions("acc"), window_start=WINDOW
    )
    assert out[0]["status"] == "duplicate"


def test_file_party_contained_in_the_bank_party_is_a_duplicate():
    ledger = _old_bank_ledger(("2025-01-10", "-23.90", "Kiosk am Markt GmbH"))
    out, _ = hi.classify_rows(
        [_file_row(1, "2025-01-11", -23.9, "KIOSK AM MARKT")], ledger.transactions("acc"), window_start=WINDOW
    )
    assert out[0]["status"] == "duplicate"


def test_one_bank_row_swallows_one_of_two_file_rows():
    ledger = _old_bank_ledger(("2025-01-10", "-4.50", "Kiosk am Markt"))
    rows = [_file_row(1, "2025-01-11", -4.5, "Kiosk am Markt"), _file_row(2, "2025-01-10", -4.5, "Kiosk am Markt")]
    out, summary = hi.classify_rows(rows, ledger.transactions("acc"), window_start=WINDOW)
    assert (summary["duplicate"], summary["new"]) == (1, 1)
    # the nearer day is the match: the exact one is the duplicate
    assert [r["status"] for r in out] == ["new", "duplicate"]


def test_rows_the_preview_lets_in_are_never_reconciled_away():
    ledger = _old_bank_ledger(
        ("2025-01-10", "-23.90", "Kiosk am Markt GmbH"),
        ("2025-02-10", "-50.00", "Stadtwerke Muster"),
        ("2025-03-10", "-9.99", ""),
    )
    rows = [
        _file_row(1, "2025-01-12", -23.9, "Kiosk am Markt"),  # 2 days, contained party: duplicate
        _file_row(2, "2025-02-14", -50.0, "Stadtwerke Muster"),  # 4 days: another booking
        _file_row(3, "2025-02-10", -50.0, "Verein Muster"),  # same day, other party
        _file_row(4, "2025-03-11", -9.99, "Streamingdienst"),  # no bank party, other day
        _file_row(5, "2025-03-10", -9.99, "Streamingdienst"),  # no bank party, same day: duplicate
    ]
    out, _ = hi.classify_rows(rows, ledger.transactions("acc"), window_start=WINDOW)
    assert [r["status"] for r in out] == ["duplicate", "new", "new", "new", "duplicate"]
    new = [r for r in out if r["status"] == "new"]
    assert ledger.add_import_batch("acc", "c1", hi.to_ledger_transactions(new, "c1"), hi.batch_summary(new)) == 3
    assert ledger.reconcile_imports("acc") == 0
    assert ledger.import_batches()[0]["count"] == 3


def test_ledger_reconciles_a_contained_party_like_the_preview():
    ledger = Ledger(None)
    row = _file_row(1, "2025-01-11", -23.9, "Kiosk am Markt")
    ledger.add_import_batch("acc", "c2", hi.to_ledger_transactions([row], "c2"), hi.batch_summary([row]))
    bank = {
        "transactionId": "k", "bookingDate": "2025-01-10",
        "transactionAmount": {"amount": "-23.90", "currency": "EUR"}, "creditorName": "Kiosk am Markt GmbH",
        "remittanceInformationUnstructured": "",
    }
    ledger.ingest("acc", [bank], [], date_from=None, truncated=True)
    assert not [t for t in ledger.transactions("acc") if t.get("_source")]
    assert ledger.import_batches()[0]["removed_by_bank"] == 1


def test_commit_reconciles_with_the_ledger_at_once():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from custom_components.finance_dashboard.manager._persistence import PersistenceMixin

    ledger = _old_bank_ledger(("2025-01-10", "-23.90", "Kiosk am Markt"))
    # one row the bank already covers (the ledger changed after the preview), one genuinely new
    rows = [_file_row(1, "2025-01-11", -23.9, "Kiosk am Markt"), _file_row(2, "2025-01-20", -7.0, "Verein")]
    fake = SimpleNamespace(_ledger=ledger, _after_ledger_edit=AsyncMock())

    async def run() -> int:
        fake._refresh_lock = asyncio.Lock()
        return await PersistenceMixin.async_commit_history_import(
            fake, "acc", "c3", hi.to_ledger_transactions(rows, "c3"), hi.batch_summary(rows)
        )

    assert asyncio.run(run()) == 1
    imported = [t for t in ledger.transactions("acc") if t.get("_source")]
    assert [t["creditorName"] for t in imported] == ["Verein"]
    assert ledger.import_batches()[0]["removed_by_bank"] == 1
    fake._after_ledger_edit.assert_awaited_once()


def _bank_credit(tid: str, day: str, amount: str, *, creditor: str, debtor: str) -> dict:
    return {
        "transactionId": tid,
        "bookingDate": day,
        "transactionAmount": {"amount": amount, "currency": "EUR"},
        "creditorName": creditor,
        "debtorName": debtor,
        "remittanceInformationUnstructured": "",
    }


def test_dkb_credit_is_a_duplicate_of_a_bank_credit_naming_the_holder():
    # the bank puts the holder into a credit's creditorName, the payer into debtorName
    ledger = Ledger(None)
    salary = _bank_credit(
        "s1", "2025-01-15", "2500.00", creditor="Erika Beispiel", debtor="Muster Arbeitgeber GmbH"
    )
    ledger.ingest("acc", [salary], [], date_from=None, truncated=True)
    valid, _ = _parse(DKB_CSV.encode("utf-8-sig"))
    out, _ = hi.classify_rows(valid, ledger.transactions("acc"), window_start=WINDOW)
    assert [r["status"] for r in out] == ["duplicate", "new"]


def test_ledger_reconciles_an_imported_credit_with_a_bank_credit_naming_the_holder():
    ledger = Ledger(None)
    row = _file_row(1, "2025-01-15", 2500.0, "Muster Arbeitgeber GmbH")
    ledger.add_import_batch("acc", "cr", hi.to_ledger_transactions([row], "cr"), hi.batch_summary([row]))
    salary = _bank_credit(
        "s1", "2025-01-15", "2500.00", creditor="Erika Beispiel", debtor="Muster Arbeitgeber GmbH"
    )
    ledger.ingest("acc", [salary], [], date_from=None, truncated=True)
    assert not [t for t in ledger.transactions("acc") if t.get("_source")]
    assert ledger.import_batches()[0]["removed_by_bank"] == 1


def test_committed_new_row_survives_the_bank_row_its_twin_used_up():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from custom_components.finance_dashboard.manager._persistence import PersistenceMixin

    ledger = _old_bank_ledger(("2025-01-08", "-4.50", "Kiosk"))
    rows = [_file_row(1, "2025-01-06", -4.5, "Kiosk"), _file_row(2, "2025-01-08", -4.5, "Kiosk")]
    previewed, _ = hi.classify_rows(rows, ledger.transactions("acc"), window_start=WINDOW)
    assert [r["status"] for r in previewed] == ["new", "duplicate"]

    new, covers = hi.commit_plan(previewed, ledger.transactions("acc"), window_start=WINDOW)
    assert [r["date"] for r in new] == ["2025-01-06"]
    assert covers == ["id:o0"]
    info = {**hi.batch_summary(new), "covers": covers}
    fake = SimpleNamespace(_ledger=ledger, _after_ledger_edit=AsyncMock())

    async def run() -> int:
        fake._refresh_lock = asyncio.Lock()
        return await PersistenceMixin.async_commit_history_import(
            fake, "acc", "k1", hi.to_ledger_transactions(new, "k1"), info
        )

    assert asyncio.run(run()) == 1
    # the bank re-delivers its row later: still the twin's, the imported row stays
    again = {
        "transactionId": "o0", "bookingDate": "2025-01-08",
        "transactionAmount": {"amount": "-4.50", "currency": "EUR"}, "creditorName": "Kiosk",
        "remittanceInformationUnstructured": "",
    }
    ledger.ingest("acc", [again], [], date_from=None, truncated=True)
    assert ledger.reconcile_imports() == 0
    kept = [t["bookingDate"] for t in ledger.transactions("acc") if t.get("_source")]
    assert kept == ["2025-01-06"]
    batch = ledger.import_batches()[0]
    assert batch["count"] == 1 and "covers" not in batch  # ledger ids never leave the store
    # undo releases the bank row again
    assert ledger.remove_import_batch("k1") == 1
    assert ledger._held_bank_rows("acc") == set()


# ---------------------------------------------------------------------------
# import_match: order-independent maximum matching, spelling-independent names
# ---------------------------------------------------------------------------


def _d(month: int, day: int) -> date:
    return date(2025, month, day)


def test_crossed_card_payments_match_both_rows_newest_first():
    from custom_components.finance_dashboard.import_match import match_pairs

    # two equal card payments, each booked a day after the purchase; DKB lists newest first
    pairs = match_pairs(
        [(_d(3, 3), "cafe"), (_d(3, 1), "cafe")], [(_d(3, 2), "cafe"), (_d(3, 4), "cafe")]
    )
    assert len(pairs) == 2
    assert len(set(pairs.values())) == 2


def test_match_size_does_not_depend_on_the_order():
    from itertools import permutations

    from custom_components.finance_dashboard.import_match import match_pairs

    items = [(_d(3, 3), "cafe"), (_d(3, 1), "cafe")]
    candidates = [(_d(3, 2), "cafe"), (_d(3, 4), "cafe")]
    sizes = {
        len(match_pairs(list(i), list(c)))
        for i in permutations(items)
        for c in permutations(candidates)
    }
    assert sizes == {2}


def test_exact_day_still_wins_over_a_row_listed_first():
    from custom_components.finance_dashboard.import_match import match_pairs

    items = [(_d(1, 11), "kiosk"), (_d(1, 10), "kiosk")]
    assert match_pairs(items, [(_d(1, 10), "kiosk")]) == {1: 0}


def test_newest_first_statement_does_not_double_count_end_to_end():
    ledger = _old_bank_ledger(("2025-03-02", "-4.50", "Cafe"), ("2025-03-04", "-4.50", "Cafe"))
    rows = [_file_row(1, "2025-03-03", -4.5, "Cafe"), _file_row(2, "2025-03-01", -4.5, "Cafe")]
    out, _ = hi.classify_rows(rows, ledger.transactions("acc"), window_start=WINDOW)
    assert [r["status"] for r in out] == ["duplicate", "duplicate"]
    new, covers = hi.commit_plan(out, ledger.transactions("acc"), window_start=WINDOW)
    assert new == []
    assert covers == ["id:o0", "id:o1"]
    assert ledger.reconcile_imports() == 0
    assert len(ledger.transactions("acc")) == 2


@pytest.mark.parametrize(
    ("file_party", "bank_party"),
    [
        ("Bäckerei Müller", "BAECKEREI MUELLER"),
        ("Müller", "Mu\u0308ller"),  # precomposed vs decomposed (PDF text)
        ("PayPal (Europe) S.à r.l. et Cie, S.C.A.", "PAYPAL EUROPE S.A.R.L. ET CIE S.C.A"),
        ("Bäckerei Müller", "BÃ¤ckerei MÃ¼ller"),  # legacy ledger rows stored before #126
    ],
)
def test_spelling_variants_of_one_payee_are_a_duplicate(file_party, bank_party):
    ledger = _old_bank_ledger(("2025-01-10", "-12.80", bank_party))
    out, _ = hi.classify_rows(
        [_file_row(1, "2025-01-10", -12.8, file_party)], ledger.transactions("acc"), window_start=WINDOW
    )
    assert out[0]["status"] == "duplicate"


def test_ledger_reconciles_a_transliterated_payee_like_the_preview():
    ledger = Ledger(None)
    row = _file_row(1, "2025-01-10", -12.8, "BAECKEREI MUELLER")
    batch = hi.to_ledger_transactions([row], "u1")
    ledger.add_import_batch("acc", "u1", batch, hi.batch_summary([row]))
    bank = {
        "transactionId": "b",
        "bookingDate": "2025-01-10",
        "transactionAmount": {"amount": "-12.80", "currency": "EUR"},
        "creditorName": "Bäckerei Müller",
        "remittanceInformationUnstructured": "",
    }
    ledger.ingest("acc", [bank], [], date_from=None, truncated=True)
    assert [t["creditorName"] for t in ledger.transactions("acc")] == ["Bäckerei Müller"]
    assert ledger.import_batches()[0]["removed_by_bank"] == 1


def test_other_payee_same_day_and_amount_stays_new():
    ledger = _old_bank_ledger(("2025-01-10", "-12.80", "Rewe"))
    out, _ = hi.classify_rows(
        [_file_row(1, "2025-01-10", -12.8, "Edeka")], ledger.transactions("acc"), window_start=WINDOW
    )
    assert out[0]["status"] == "new"


def test_two_genuine_payments_a_day_apart_still_match_one_to_one():
    ledger = _old_bank_ledger(("2025-01-10", "-4.50", "Bäckerei Müller"))
    rows = [
        _file_row(1, "2025-01-10", -4.5, "BAECKEREI MUELLER"),
        _file_row(2, "2025-01-11", -4.5, "BAECKEREI MUELLER"),
    ]
    out, _ = hi.classify_rows(rows, ledger.transactions("acc"), window_start=WINDOW)
    assert [r["status"] for r in out] == ["duplicate", "new"]
