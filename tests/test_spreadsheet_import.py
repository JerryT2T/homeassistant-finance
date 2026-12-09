"""Budget-sheet import: buffer factors per cell, German text amounts (#47, #52).

Invented positions and amounts only.
"""

from __future__ import annotations

import pytest

from custom_components.finance_dashboard.const import (
    OWNER_SHARED,
    POSITION_KIND_BUFFER,
)
from custom_components.finance_dashboard.spreadsheet_import import (
    ImportReport,
    _to_float,
    parse_costs_sheet,
    parse_income_sheet,
)

openpyxl = pytest.importorskip("openpyxl")


def _sheets(rows: list[list]) -> tuple:
    """A cost sheet as (cached values, formulas), like the two views of one workbook.

    openpyxl computes no cached values, so the value view is written by hand:
    a formula cell ``=a*b`` holds the product there.
    """
    values, formulas = openpyxl.Workbook().active, openpyxl.Workbook().active
    for row in rows:
        formulas.append(row)
        values.append([_cached(cell) for cell in row])
    return values, formulas


def _cached(cell):
    if isinstance(cell, str) and cell.startswith("="):
        a, b = cell[1:].split("*")
        return float(a) * float(b)
    return cell


def _by_owner(positions) -> dict:
    return {(p.name, p.owner): p for p in positions}


def test_two_owners_of_one_buffer_row_keep_their_own_factors():
    values, formulas = _sheets(
        [
            ["Position", "Alex", "Sam", "Gemeinsam"],
            ["Lebensmittel Puffer", "=80*4.5", "=60*4.5", None],
        ]
    )
    positions = _by_owner(parse_costs_sheet(values, ImportReport(), formulas))
    alex = positions[("Lebensmittel Puffer", "Alex")]
    sam = positions[("Lebensmittel Puffer", "Sam")]
    assert alex.kind == sam.kind == POSITION_KIND_BUFFER
    assert (alex.buffer_units, alex.buffer_unit_price) == (4.5, 80.0)
    assert (sam.buffer_units, sam.buffer_unit_price) == (4.5, 60.0)
    assert alex.planned_amount == alex.amount == 360.0
    assert sam.planned_amount == sam.amount == 270.0


def test_same_named_buffer_rows_keep_their_own_factors():
    values, formulas = _sheets(
        [
            ["Position", "Alex", "Sam", "Gemeinsam"],
            ["Puffer", "=50*4", None, None],
            ["Puffer", None, None, "=30*4"],
        ]
    )
    positions = _by_owner(parse_costs_sheet(values, ImportReport(), formulas))
    first, second = positions[("Puffer", "Alex")], positions[("Puffer", OWNER_SHARED)]
    assert (first.buffer_units, first.buffer_unit_price) == (4.0, 50.0)
    assert (second.buffer_units, second.buffer_unit_price) == (4.0, 30.0)
    assert first.planned_amount == 200.0 and second.planned_amount == 120.0


def test_buffer_in_a_column_beyond_the_seventh_keeps_its_factors():
    header = ["Position", "A", "B", "C", "D", "E", "F", "G", "Gemeinsam"]
    values, formulas = _sheets([header, ["Puffer", *[None] * 7, "=25*4"]])
    (position,) = parse_costs_sheet(values, ImportReport(), formulas)
    assert position.owner == OWNER_SHARED
    assert (position.buffer_units, position.buffer_unit_price) == (4.0, 25.0)


def test_stale_formula_falls_back_to_the_cached_amount():
    # the sheet was edited without recalculation: the cached 300 is what it shows
    values, formulas = _sheets([["Position", "Alex", "Sam"], ["Puffer", "=80*4.5", None]])
    values.cell(row=2, column=2).value = 300.0
    (position,) = parse_costs_sheet(values, ImportReport(), formulas)
    assert (position.buffer_units, position.buffer_unit_price) == (1.0, 300.0)
    assert position.planned_amount == position.amount == 300.0


@pytest.mark.parametrize(
    ("cell", "expected"),
    [
        ("1.234,56", 1234.56),
        ("1.200", 1200.0),
        ("12,50", 12.5),
        ("1,234.56", 1234.56),
        ("-50", -50.0),
        ("1\u00a0234,56 €", 1234.56),
        ("0,125", 0.125),
        (42, 42.0),
        ("2x50", None),
        ("50 (Hälfte)", None),
        (True, None),
        (None, None),
        ("", None),
    ],
)
def test_text_amounts(cell, expected):
    assert _to_float(cell) == expected


def test_unreadable_text_amount_is_reported_not_dropped_silently():
    values, _ = _sheets(
        [
            ["Position", "Alex", "Sam", "Gemeinsam"],
            ["Miete", None, None, "1.200"],
            ["Verein", "2x50", None, None],
            ["Zeitung", None, "-", None],
        ]
    )
    report = ImportReport()
    positions = parse_costs_sheet(values, report)
    assert [(p.name, p.amount) for p in positions] == [("Miete", 1200.0)]
    assert len(report.warnings) == 1
    assert "Verein" in report.warnings[0] and "Alex" in report.warnings[0]
    assert "2x50" not in report.warnings[0]  # structure only, never the value


def test_income_sheet_reads_german_text_and_reports_the_rest():
    sheet = openpyxl.Workbook().active
    sheet.append(["", "Alex", "Sam", "Gesamt"])
    sheet.append(["Einkommen (Einzahlung)", "2.500,00", "1.800,5x", None])
    report = ImportReport()
    entries = parse_income_sheet(sheet, report)
    assert entries["Alex"].deposit == 2500.0
    assert entries["Sam"].deposit == 0.0
    assert any("Sam" in w for w in report.warnings)
