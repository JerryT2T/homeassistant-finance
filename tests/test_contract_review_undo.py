"""#158: "Kein Vertrag" can be taken back – resetting the answer brings the series back."""

from __future__ import annotations

from datetime import date

from custom_components.finance_dashboard.contracts import build_contracts
from tests.test_contract_cancel import blank_store, monthly


def test_not_contract_answer_can_be_reset() -> None:
    store = blank_store()
    rows = monthly(6)
    today = date(2026, 6, 15)
    (item,) = build_contracts(rows, store, today=today)
    sid = item["id"]
    c = store.get(sid)
    c.apply({"review": "not_contract"})
    store.contracts[sid] = c
    assert build_contracts(rows, store, today=today) == []
    c.apply({"review": None})
    (back,) = build_contracts(rows, store, today=today)
    assert back["id"] == sid


def test_an_empty_stored_record_keeps_a_candidate_a_candidate() -> None:
    """A "Kein Vertrag" taken back leaves no answer: the series is asked again."""
    from custom_components.finance_dashboard.contracts import Contract
    from tests.test_contracts import TODAY as T
    from tests.test_contracts import blank_store as fresh
    from tests.test_contracts import monthly as series

    rows = series(
        [-12.4, -13.1, -11.8], name="Cafe Bohne", start=date(2026, 3, 10), category="leisure",
        remittanceInformationUnstructured="VISA Debitkarte",
    )
    store = fresh()
    (cand,) = build_contracts(rows, store, today=T)
    assert cand["candidate"]
    store.contracts[cand["id"]] = Contract(series_id=cand["id"])
    assert store.contracts[cand["id"]].is_empty()
    (again,) = build_contracts(rows, store, today=T)
    assert again["candidate"]
    store.contracts[cand["id"]].apply({"review": "contract"})
    (confirmed,) = build_contracts(rows, store, today=T)
    assert not confirmed["candidate"]
