"""How a question card names the household's own accounts. Invented names and IBANs."""

from __future__ import annotations

import json

import pytest

from custom_components.finance_dashboard.account_identity import account_key
from custom_components.finance_dashboard.account_label import account_label, account_labels

PERSONS = [{"name": "Anna", "display_name": "Anni", "ha_users": ["u1"]}, {"name": "Max", "ha_users": ["u2"]}]
GIRO = {"id": "1", "iban": "DE00 0000 0000 0000 0001 23", "institution": "Bank A",
        "name": "Anna Muster", "type": "personal", "person": "Anna"}


def test_the_holder_name_is_never_the_accounts_name() -> None:
    label = account_label(GIRO, PERSONS, "Anna")
    assert label["name"] == "" and label["holder"] == "Anna Muster"
    assert (label["institution"], label["iban_last4"]) == ("Bank A", "0123")


@pytest.mark.parametrize("name", ["Tagesgeld", "Visa Card", "Bank A Cash", "Girokonto"])
def test_a_product_name_is_the_accounts_name(name: str) -> None:
    label = account_label({**GIRO, "name": name}, PERSONS)
    assert label["name"] == name and label["holder"] == ""


def test_the_users_own_name_wins() -> None:
    label = account_label({**GIRO, "custom_name": " Mein  Giro "}, PERSONS)
    assert label["name"] == "Mein Giro" and label["holder"] == "Anna Muster"


def test_mine_depends_on_the_viewer() -> None:
    assert account_label(GIRO, PERSONS, "Anna")["mine"] is True
    other = account_label(GIRO, PERSONS, "Max")
    assert other["mine"] is False and other["person_name"] == "Anni"
    assert account_label(GIRO, PERSONS, None)["mine"] is False


def test_shared_and_unassigned_accounts_belong_to_nobody() -> None:
    shared = account_label({**GIRO, "type": "shared"}, PERSONS, "Anna")
    assert (shared["owner_kind"], shared["person"], shared["mine"]) == ("household", "", False)
    nobody = account_label({**GIRO, "person": ""}, PERSONS, None)
    assert (nobody["owner_kind"], nobody["mine"]) == ("open", False)


def test_labels_are_keyed_and_carry_no_full_iban() -> None:
    labels = account_labels([GIRO], PERSONS, "Anna")
    assert list(labels) == [account_key(GIRO)]
    assert "0000000000" not in json.dumps(labels[account_key(GIRO)]).replace(" ", "")
