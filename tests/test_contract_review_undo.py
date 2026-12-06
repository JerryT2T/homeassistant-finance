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
