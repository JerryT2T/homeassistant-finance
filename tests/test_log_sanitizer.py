"""The Enable Banking log sanitizer (S1): the real function, not a copy of it."""

from __future__ import annotations

import pytest

from custom_components.finance_dashboard.enablebanking_client import _sanitize_log

# Published documentation examples, no real accounts.
IBANS = [
    "DE89370400440532013000",
    "DE89 3704 0044 0532 0130 00",
    "DE89-3704-0044-0532-0130-00",
    "de89370400440532013000",
    "de89 3704 0044 0532 0130 00",
    "MT84MALT011000012345MTLCAST001S",
]


@pytest.mark.parametrize("iban", IBANS)
def test_iban_masked_in_every_spelling(iban):
    assert _sanitize_log(f'{{"iban": "{iban}", "status": "ok"}}') == (
        '{"iban": "***IBAN***", "status": "ok"}'
    )


def test_account_id_masked():
    """16-19 digit numeric strings (card / account IDs) must be masked."""
    result = _sanitize_log("account_id=1234567890123456 rejected")
    assert "1234567890123456" not in result
    assert "***ACCOUNT***" in result


@pytest.mark.parametrize(
    "amount",
    ["1234.56 EUR", "1.234,56 EUR", "12 345,67 EUR", "12,50 €", "0.99EUR", "1.234.567,89 eur"],
)
def test_amount_masked_whole(amount):
    """No digit of the amount survives, at the end of the text either."""
    assert _sanitize_log(f"balance: {amount}") == "balance: ***AMOUNT***"
    assert _sanitize_log(f"balance: {amount}, available") == "balance: ***AMOUNT***, available"


def test_combined_pii_all_masked():
    """A response body with all three PII types is fully sanitized."""
    raw = (
        '{"iban":"DE89370400440532013000",'
        '"account":"9876543210987654",'
        '"amount":"2500.00 EUR",'
        '"error":"consent_required"}'
    )
    result = _sanitize_log(raw)
    assert "DE89370400440532013000" not in result
    assert "9876543210987654" not in result
    assert "2500.00 EUR" not in result
    # Non-PII field must survive
    assert "consent_required" in result


def test_clean_text_unchanged():
    """Text without any PII must pass through unmodified."""
    raw = '{"error": "consent_required", "code": "ERR_429"}'
    assert _sanitize_log(raw) == raw
