"""One implementation per transaction helper.

The same booking used to be read by several private copies of the same
helper with drifting semantics: an IBAN written with dashes was the same
account for identity but not "own" for transfer detection, and the purpose
text of a booking differed between merchant keys and the series detector.
These tests pin the shared helpers and that the modules use them.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from custom_components.finance_dashboard import (
    counted,
    freshness,
    labels,
    own_accounts,
    refund_matcher,
    settlement,
    setup_wizard,
    transfer_detector,
)
from custom_components.finance_dashboard.account_identity import normalize_iban
from custom_components.finance_dashboard.merchants import merchant_key
from custom_components.finance_dashboard.text_norm import remittance_text
from custom_components.finance_dashboard.tx_dates import parse_utc

_IBAN = "DE02120300000000202051"

# ---------------------------------------------------------------------------
# normalize_iban
# ---------------------------------------------------------------------------


def test_own_accounts_uses_identity_normalisation():
    assert own_accounts.normalize_iban is normalize_iban
    assert transfer_detector.normalize_iban is normalize_iban


def test_dashed_iban_is_own():
    """A linked IBAN written with dashes is still an own account."""
    accounts = [{"iban": "de02-1203-0000-0000-2020-51"}]
    assert own_accounts.own_ibans(accounts) == frozenset({_IBAN})


# ---------------------------------------------------------------------------
# remittance_text
# ---------------------------------------------------------------------------


def test_remittance_unstructured_wins():
    tx = {
        "remittanceInformationUnstructured": "Miete Mai",
        "remittanceInformationUnstructuredArray": ["other"],
    }
    assert remittance_text(tx) == "Miete Mai"
    assert remittance_text(tx, first_line_only=True) == "Miete Mai"


def test_remittance_array_lines_are_joined():
    tx = {"remittanceInformationUnstructuredArray": ["Abschlag", "Strom 2026"]}
    assert remittance_text(tx) == "Abschlag Strom 2026"
    assert remittance_text(tx, first_line_only=True) == "Abschlag"


def test_remittance_empty():
    assert remittance_text({}) == ""
    assert remittance_text({}, first_line_only=True) == ""


def test_merchant_key_keeps_first_line():
    """Merchant keys stay as they were: the memory and AI cache are keyed by them."""
    tx = {
        "transactionAmount": {"amount": "-9.99"},
        "remittanceInformationUnstructuredArray": ["Streamingdienst Abo", "Kundennr 4711"],
    }
    assert merchant_key(tx) == merchant_key(
        {"remittanceInformationUnstructured": "Streamingdienst Abo"}
    )


def test_settlement_reads_every_line():
    """A settlement keyword on the second line of the purpose is still found."""
    tx = {
        "creditorName": "Stadtwerke",
        "transactionAmount": {"amount": "-120.00"},
        "remittanceInformationUnstructuredArray": ["Kundennr 4711", "Jahresabrechnung Strom"],
    }
    assert settlement.is_settlement(tx)


# ---------------------------------------------------------------------------
# booking_key / amount_of
# ---------------------------------------------------------------------------


def test_settlement_shares_labels_booking_key():
    assert settlement.booking_key is labels.booking_key
    assert labels.booking_key({"_account_key": "a", "_ledger_id": "x"}) == "a|x"
    assert labels.booking_key({"_account_key": "a"}) is None


def test_one_amount_parser():
    assert counted.amount_of is refund_matcher.amount_of
    assert setup_wizard.amount_of is refund_matcher.amount_of
    assert freshness.amount_of is refund_matcher.amount_of


@pytest.mark.parametrize(
    ("tx", "expected"),
    [
        ({"transactionAmount": {"amount": "-12.50"}}, -12.5),
        ({"transactionAmount": {"amount": 3}}, 3.0),
        ({"transactionAmount": {"amount": "abc"}}, 0.0),
        ({"transactionAmount": {"amount": None}}, 0.0),
        ({"transactionAmount": None}, 0.0),
        ({}, 0.0),
    ],
)
def test_amount_of(tx, expected):
    assert refund_matcher.amount_of(tx) == expected


# ---------------------------------------------------------------------------
# parse_utc
# ---------------------------------------------------------------------------


def test_parse_utc_naive_is_utc():
    assert parse_utc("2026-12-01T06:30:00") == datetime(2026, 12, 1, 6, 30, tzinfo=UTC)


def test_parse_utc_keeps_offset():
    parsed = parse_utc("2026-12-01T07:30:00+01:00")
    assert parsed.utcoffset() == timedelta(hours=1)
    assert parsed == datetime(2026, 12, 1, 6, 30, tzinfo=UTC)
    assert parsed.tzinfo == timezone(timedelta(hours=1))


@pytest.mark.parametrize("value", [None, "", "not a date", 0])
def test_parse_utc_unusable(value):
    assert parse_utc(value) is None
