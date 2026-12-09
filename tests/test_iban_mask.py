"""IBAN masking stops at the IBAN: the ISO 13616 checksum finds its end."""

from __future__ import annotations

import pytest

from custom_components.finance_dashboard import ai_provider as ai
from custom_components.finance_dashboard import contract_filter as cf
from custom_components.finance_dashboard.iban_mask import (
    iban_checksum_ok,
    iban_last4,
    mask_iban,
    mask_ibans,
)

# Published documentation examples with valid checksums, no real accounts.
SPACED = [
    "DE89 3704 0044 0532 0130 00",
    "AT61 1904 3002 3457 3201",
    "NL91 ABNA 0417 1643 00",
    "GB29 NWBK 6016 1331 9268 19",
    "FR14 2004 1010 0505 0001 3M02 606",
    "MT84 MALT 0110 0001 2345 MTLC AST0 01S",
]
FORMS = [*SPACED, *(iban.replace(" ", "") for iban in SPACED)]
# Every separator remittance text uses between the groups.
SEPARATORS = [" ", "  ", "-"]
SEPARATED = [iban.replace(" ", sep) for iban in SPACED for sep in SEPARATORS]
WORDS = ["Juni", "Lohn", "vom", "Gas"]


@pytest.mark.parametrize("iban", FORMS)
def test_examples_have_valid_checksums(iban) -> None:
    assert iban_checksum_ok(iban)


@pytest.mark.parametrize("word", WORDS)
@pytest.mark.parametrize("iban", FORMS)
def test_the_word_after_the_iban_survives(iban, word) -> None:
    masked = mask_ibans(f"Miete {iban} {word}")
    assert masked == f"Miete [IBAN] {word}"
    for group in iban.split():
        if len(group) == 4:
            assert group not in masked
    payload = ai.build_payload("Vermieter", f"Miete {iban} {word}")["remittance"]
    assert payload == f"Miete {word}"


def test_ai_payload_keeps_month_and_purpose_words() -> None:
    assert ai.sanitize("Miete AT611904300234573201 Juni", 140) == "Miete Juni"
    assert ai.sanitize("DE89370400440532013000 vom Konto", 140) == "vom Konto"


def test_two_ibans_in_a_row_are_both_masked() -> None:
    text = "DE89 3704 0044 0532 0130 00 AT61 1904 3002 3457 3201 Gas"
    assert mask_ibans(text) == "[IBAN] [IBAN] Gas"


@pytest.mark.parametrize(
    "text",
    [
        "DE89 3704 0044 0532 0130 01 Juni",  # last digit changed
        "DE89370400440532013001 Juni",
        "XX00 1234 5678 9012 3456",
    ],
)
def test_invalid_checksum_is_still_masked_whole(text) -> None:
    masked = mask_ibans(text)
    assert masked == "[IBAN]"
    assert not any(ch.isdigit() for ch in masked)


@pytest.mark.parametrize("text", ["KW12 Lohn", "Kd 4711", "Netflix Abo", "Rate 3 von 12"])
def test_text_that_is_no_iban_stays(text) -> None:
    assert mask_ibans(text) == text


def test_contract_question_keeps_the_words_after_an_iban() -> None:
    question = cf.clean_question("Abos ueber 20 Euro, Konto DE89 3704 0044 0532 0130 00 Strom")
    assert "DE89" not in question and "0532" not in question
    assert question.endswith("Konto Strom")


@pytest.mark.parametrize("word", WORDS)
@pytest.mark.parametrize("iban", SEPARATED)
def test_every_separator_is_masked_and_the_next_word_stays(iban, word) -> None:
    assert iban_checksum_ok(iban)
    masked = mask_ibans(f"Miete {iban} {word}")
    assert masked == f"Miete [IBAN] {word}"
    payload = ai.build_payload("Vermieter", f"Miete {iban} {word}")["remittance"]
    assert payload == f"Miete {word}"
    for group in iban.replace("-", " ").split():
        if len(group) == 4:
            assert group not in payload
            assert group not in cf.clean_question(f"Konto {iban} {word}")


def test_dashed_and_double_spaced_ibans_are_masked() -> None:
    assert mask_ibans("Miete DE89-3704-0044-0532-0130-00 Juni") == "Miete [IBAN] Juni"
    assert mask_ibans("DE89  3704 0044 0532 0130 00 Juni") == "[IBAN] Juni"
    assert mask_ibans("NL91-ABNA-0417-1643-00 Miete") == "[IBAN] Miete"
    assert iban_checksum_ok("DE89-3704-0044-0532-0130-00") is True


def test_dashed_iban_never_reaches_the_ai_payload() -> None:
    assert ai.sanitize("Miete DE89-3704-0044-0532-0130-00 Juni", 140) == "Miete Juni"
    payload = ai.build_payload("X", "Konto DE89-3704-0044-0532-0130-00 Strom")["remittance"]
    assert "3704" not in payload
    assert "3704" not in cf.clean_question("Konto DE89-3704-0044-0532-0130-00 Strom")


def test_display_mask_shows_the_last_four_only() -> None:
    assert iban_last4("DE89 3704 0044 0532 0130 00") == "3000"
    assert iban_last4("de89-3704-0044-0532-0130-00") == "3000"
    assert mask_iban("DE89370400440532013000") == "****3000"
    assert mask_iban(None) == ""
    assert mask_iban("", "****") == "****"
    assert mask_iban("AB1", "Konto") == "Konto"
    assert iban_last4(None) == ""
    assert iban_last4("12") == ""


@pytest.mark.parametrize("sep", SEPARATORS)
def test_invalid_iban_is_masked_but_the_merchant_behind_it_stays(sep) -> None:
    iban = sep.join(["DE00", "1234", "5678", "9012", "3456", "78"])
    masked = mask_ibans(f"Umsatz an {iban} Stadtwerke 89,00")
    assert masked == "Umsatz an [IBAN] Stadtwerke 89,00"


def test_a_plain_word_never_makes_a_short_code_an_iban() -> None:
    assert mask_ibans("KW12 Stadtwerke") == "KW12 Stadtwerke"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("KW45 Miete DE89 3704 0044 0532 0130 00", "KW45 Miete [IBAN]"),
        ("RE24 Abschlag NL91 ABNA 0417 1643 00", "RE24 Abschlag [IBAN]"),
        ("Miete KW45 Zahlung an DE89370400440532013000", "Miete KW45 Zahlung an [IBAN]"),
        ("KW45 Miete DE89-3704-0044-0532-0130-00 Juni", "KW45 Miete [IBAN] Juni"),
    ],
)
def test_a_short_code_never_hides_the_iban_behind_it(text, expected) -> None:
    masked = mask_ibans(text)
    assert masked == expected
    for group in ("3704", "0532", "ABNA", "0417"):
        assert group not in masked
