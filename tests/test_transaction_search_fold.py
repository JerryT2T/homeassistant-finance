"""#161: the booking search folds umlauts and accents like the contract search."""

from __future__ import annotations

import pytest

from custom_components.finance_dashboard.api.data import _tx_matches
from custom_components.finance_dashboard.contract_filter import fold

TXN = {
    "creditorName": "Bäckerei Müller GmbH",
    "remittanceInformationUnstructured": "Café Crème Rechnung 42",
    "debtorName": "",
    "_account_name": "Girokonto",
}


@pytest.mark.parametrize(
    "query",
    ["mueller", "Müller", "MÜLLER", "baeckerei", "cafe", "creme", "Café", "rechnung 42", "mueller cafe"],
)
def test_folded_queries_find_the_booking(query: str) -> None:
    assert _tx_matches(TXN, query)


@pytest.mark.parametrize("query", ["meier", "mueller schmidt", "strasse"])
def test_non_matching_queries(query: str) -> None:
    assert not _tx_matches(TXN, query)


def test_eszett_and_case() -> None:
    txn = {"creditorName": "Hauptstraße 5 Hausverwaltung"}
    assert _tx_matches(txn, "hauptstrasse")
    assert _tx_matches(txn, "HAUPTSTRASSE")


def test_same_fold_as_contract_search() -> None:
    # one fold for both searches: a name the contract filter matches, the booking search matches too
    name = "Müller Bäckerei"
    assert fold("mueller") in fold(name)
    assert _tx_matches({"creditorName": name}, "mueller")
