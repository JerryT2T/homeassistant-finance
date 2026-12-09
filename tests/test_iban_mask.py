"""IBAN masking stops at the IBAN: the ISO 13616 checksum finds its end."""

from __future__ import annotations

import pytest

from custom_components.finance_dashboard import ai_provider as ai
from custom_components.finance_dashboard import contract_filter as cf
from custom_components.finance_dashboard.iban_mask import iban_checksum_ok, mask_ibans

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
