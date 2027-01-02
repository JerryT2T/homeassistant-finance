"""Refund matching (#119): matcher, manual allocation, netting, store. Invented figures."""

from __future__ import annotations

import asyncio
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from custom_components.finance_dashboard.const import DOMAIN
from custom_components.finance_dashboard.labels import LabelStore
from custom_components.finance_dashboard.manager._questions import QuestionError, QuestionsMixin
from custom_components.finance_dashboard.household_summary import build_household_summary
from custom_components.finance_dashboard.refund_matcher import (
    NAME_ONLY_CAP,
    analyse,
    cited_dates,
    match_refunds,
    net_refunds,
    open_claims,
    split_manual,
)
from custom_components.finance_dashboard.refund_store import RefundError, RefundStore
from tests.fakes import FakeStore
from tests.test_household_summary import ACCOUNTS, NOW, tx

_n = 0


def row(day: date, amount: float, name: str, text: str = "", **extra) -> dict:
    global _n  # noqa: PLW0603
    _n += 1
    d = {
        "transactionId": f"r{_n:03d}",
        "_status": "booked",
        "bookingDate": day.isoformat(),
        "transactionAmount": {"amount": f"{amount:.2f}", "currency": "EUR"},
        "creditorName" if amount < 0 else "debtorName": name,
        "remittanceInformationUnstructured": text,
    }
    d.update(extra)
    return d


def test_service_date_full_and_one_to_many():
    bill = row(date(2026, 8, 4), -120, "Dr. med. Beispiel")
    pharm = row(date(2026, 8, 20), -42.30, "Rosen-Apotheke")
    bill2 = row(date(2026, 9, 19), -85.50, "Dr. med. Beispiel")
    full = row(date(2026, 8, 29), 120, "Kranken AG", "KV-LSTG. 04.08.2026")
    many = row(date(2026, 10, 10), 110.70, "Kranken AG", "KV-LSTG. 20.08.2026 19.09.2026")
    out = match_refunds([bill, pharm, bill2, full, many])
    assert out == {
        full["transactionId"]: {bill["transactionId"]: 120.0},
        many["transactionId"]: {pharm["transactionId"]: 42.3, bill2["transactionId"]: 68.4},
    }


def test_expense_refunded_in_parts_by_two_refunds():
    bill = row(date(2026, 3, 2), -200, "Zahnarzt Dr. Muster")
    a = row(date(2026, 3, 20), 120, "Debeka Krankenversicherung", "Leistung 02.03.2026")
    b = row(date(2026, 4, 10), 80, "Debeka Krankenversicherung", "Leistung 02.03.2026")
    out = match_refunds([bill, a, b])
    assert out[a["transactionId"]] == {bill["transactionId"]: 120.0}
    assert out[b["transactionId"]] == {bill["transactionId"]: 80.0}


def test_amount_without_date_is_matched_when_unique():
    bill = row(date(2026, 5, 3), -64.20, "Praxis Dr. Muster")
    other = row(date(2026, 5, 4), -15, "Apotheke am Markt")
    refund = row(date(2026, 5, 30), 64.20, "AOK Krankenkasse", "Leistung")
    assert match_refunds([bill, other, refund]) == {
        refund["transactionId"]: {bill["transactionId"]: 64.2}
    }


def test_subset_sum_without_dates():
    a = row(date(2026, 5, 3), -30, "Apotheke A")
    b = row(date(2026, 5, 5), -12.50, "Apotheke B")
    c = row(date(2026, 5, 6), -99, "Praxis C")
    refund = row(date(2026, 5, 30), 42.50, "Barmer Krankenkasse", "Erstattung")
    assert match_refunds([a, b, c, refund]) == {
        refund["transactionId"]: {a["transactionId"]: 30.0, b["transactionId"]: 12.5}
    }


def test_partial_without_date_is_only_a_proposal():
    bill = row(date(2026, 5, 3), -100, "Praxis Dr. Muster")
    refund = row(date(2026, 5, 30), 60, "AOK Krankenkasse")
    result = analyse([bill, refund])
    assert result["allocations"] == {}
    assert [p["refund"] for p in result["proposals"]] == [refund["transactionId"]]
    assert result["proposals"][0]["confidence"] < 0.7


@pytest.mark.parametrize("second_payee", ["Apotheke A", "Praxis B"])
def test_a_full_amount_is_never_a_question_even_with_several_such_bills(second_payee):
    a = row(date(2026, 5, 3), -50, "Apotheke A")
    b = row(date(2026, 5, 9), -50, second_payee)
    refund = row(date(2026, 5, 30), 50, "AOK Krankenkasse")
    result = analyse([a, b, refund])
    assert result["proposals"] == []
    assert result["allocations"] == {refund["transactionId"]: {b["transactionId"]: 50.0}}


def test_outside_window_and_foreign_payee_do_not_match():
    bill = row(date(2026, 1, 3), -50, "Apotheke A")
    late = row(date(2026, 5, 30), 50, "AOK Krankenkasse")
    salary = row(date(2026, 1, 20), 50, "Arbeitgeber GmbH", "Gehalt")
    assert analyse([bill, late, salary]) == {"allocations": {}, "proposals": [], "confidence": {}}


def test_label_makes_any_payee_a_claim_candidate():
    bill = row(date(2026, 5, 3), -64.20, "Schuhhaus Müller", _ledger_id="L1", _account_key="k")
    refund = row(date(2026, 5, 30), 64.20, "Kranken AG", "Erstattung")
    assert match_refunds([bill, refund]) == {}
    out = match_refunds([bill, refund], labels={"k|L1": ["refundable"]})
    assert out == {refund["transactionId"]: {"k|L1": 64.2}}


def test_one_refund_does_not_take_what_another_already_covered():
    bill = row(date(2026, 5, 3), -50, "Apotheke A")
    r1 = row(date(2026, 5, 20), 50, "AOK Krankenkasse", "03.05.2026")
    r2 = row(date(2026, 5, 25), 50, "AOK Krankenkasse", "03.05.2026")
    out = match_refunds([bill, r1, r2])
    assert list(out) == [r1["transactionId"]]


def test_cited_dates_variants():
    assert cited_dates("KV-LSTG. 04.08.2026 und 5.9.26", date(2026, 10, 1)) == [
        date(2026, 8, 4), date(2026, 9, 5)
    ]
    assert cited_dates("Rechnung vom 12.08.", date(2026, 10, 1)) == [date(2026, 8, 12)]
    assert cited_dates("Rechnung vom 31.02.2026", date(2026, 10, 1)) == []


def test_manual_allocation_replaces_automatic_and_splits_oldest_first():
    a = row(date(2026, 5, 3), -30, "Kiosk")
    b = row(date(2026, 5, 5), -40, "Optiker Klar")
    refund = row(date(2026, 5, 30), 50, "Beihilfestelle")
    ids = [a["transactionId"], b["transactionId"]]
    out = match_refunds([a, b, refund], manual={refund["transactionId"]: ids})
    assert out[refund["transactionId"]] == {ids[0]: 30.0, ids[1]: 20.0}
    # an empty choice means "pays nothing back"
    assert match_refunds([a, b, refund], manual={refund["transactionId"]: []}) == {
        refund["transactionId"]: {}
    }


def test_split_manual_caps_at_expense():
    bill = row(date(2026, 5, 3), -30, "Kiosk")
    refund = row(date(2026, 5, 30), 100, "Beihilfestelle")
    assert split_manual(refund, [bill]) == {bill["transactionId"]: 30.0}


def test_open_claims_lists_uncovered_refundable_bookings():
    bill = row(date(2026, 5, 3), -100, "Praxis", _ledger_id="L1", _account_key="k")
    labels = {"k|L1": ["refundable"]}
    got = open_claims([bill], {"x": {"k|L1": 40.0}}, labels, today=date(2026, 6, 1))
    assert got == [{"id": "k|L1", "date": "2026-05-03", "open": 60.0, "age_days": 29}]
    assert open_claims([bill], {"x": {"k|L1": 100.0}}, labels, today=date(2026, 6, 1)) == []


def test_net_refunds_moves_the_refund_into_the_expense():
    bill = row(date(2026, 3, 3), -100, "Praxis", category="health")
    refund = row(date(2026, 4, 3), 60, "Kranken AG")
    out = net_refunds([bill, refund], {refund["transactionId"]: {bill["transactionId"]: 60.0}})
    assert [t["transactionAmount"]["amount"] for t in out] == ["-40.00"]
    assert out[0]["category"] == "health"
    # an expense that is not counted leaves the refund where it was
    out = net_refunds([refund], {refund["transactionId"]: {bill["transactionId"]: 60.0}})
    assert out == [refund]


def test_household_summary_nets_health_cost_in_the_expense_cycle():
    bill = tx("a3", -100, 10, "Praxis Dr. Muster", month=3, cat="health", tid="bill")
    refund = tx("a3", 100, 8, "Kranken AG", month=4, tid="refund")
    other = tx("a3", -20, 9, "Market", month=4, tid="m")
    plain = {"accounts": ACCOUNTS, "transactions": [bill, refund, other], "plan": None,
             "recurring": [], "now": NOW, "is_admin": True}
    before = build_household_summary(**plain, cycle="current")
    assert before["income"] == 100
    alloc = {"refund": {"bill": 100.0}}
    cur = build_household_summary(**plain, cycle="current", refund_allocations=alloc)
    prev = build_household_summary(**plain, cycle="previous", refund_allocations=alloc)
    assert cur["income"] == 0
    assert cur["expenses"] == 20
    assert prev["expenses"] == 0  # the bill is fully paid back: no health cost left


def test_store_set_clear_and_validation():
    store = RefundStore(None, store=FakeStore())
    asyncio.run(store.async_load())
    assert store.set("a|1", ["a|2", "a|2", "a|3"]) == ["a|2", "a|3"]
    asyncio.run(store.async_save())
    again = RefundStore(None, store=store._store)
    asyncio.run(again.async_load())
    assert again.manual == {"a|1": ["a|2", "a|3"]}
    again.clear("a|1")
    assert again.manual == {}
    with pytest.raises(RefundError):
        store.set("a|1", "a|2")
    with pytest.raises(RefundError):
        store.set("a|1", ["a|1"])
    with pytest.raises(RefundError):
        store.set("", [])


# --- QA regressions ---------------------------------------------------------


def test_insurer_name_alone_never_auto_applies():
    bill = row(date(2026, 8, 3), -3200, "Dr. med. Beispiel Privatklinik")
    pay = row(date(2026, 8, 28), 3200, "Allianz Versicherungs AG", "Gehalt August")
    assert analyse([bill, pay]) == {"allocations": {}, "proposals": [], "confidence": {}}
    # name-only with no excluded word: a proposal at most, never applied
    quiet = row(date(2026, 8, 28), 3200, "Allianz Versicherungs AG", "Zahlung")
    result = analyse([bill, quiet])
    assert result["allocations"] == {}
    assert result["proposals"] and result["proposals"][0]["confidence"] < 0.7


def test_refund_payer_is_read_sign_aware():
    """A bank that fills the creditor of a credit with the account holder (#15)."""
    from custom_components.finance_dashboard.refund_matcher import is_refund_source, view_row

    bill = row(date(2026, 8, 3), -80, "Praxis Dr. Muster")
    refund = row(date(2026, 8, 28), 80, "AOK Bayern", "Zahlung 4711", creditorName="Max Mustermann")
    assert is_refund_source(refund)
    assert view_row(refund)["party"] == "AOK Bayern"
    # a health fund paying back a bill to the cent: nothing to ask
    assert match_refunds([bill, refund]) == {refund["transactionId"]: {bill["transactionId"]: 80.0}}
    # the same name with a part of the bill stays a question
    part = row(date(2026, 8, 28), 50, "AOK Bayern", "Zahlung 4711", creditorName="Max Mustermann")
    (prop,) = analyse([bill, part])["proposals"]
    assert prop["refund"] == part["transactionId"] and prop["confidence"] <= NAME_ONLY_CAP


def _noted(day: date, amount: float, cited: str) -> dict:
    """A refund as one insurer really writes it: the cited day is its own settlement."""
    return row(day, amount, "Kranken AG", f"4711 KV-LSTG. {cited}")


def test_a_cited_day_proves_nothing_when_the_amounts_do_not_fit():
    """240 EUR are no refund of the 5 EUR spent on the cited day."""
    small = row(date(2026, 9, 10), -5, "Lara Beispiel", category="health")
    assert analyse([small, _noted(date(2026, 9, 17), 240.50, "10.09.2026")])["proposals"] == []
    # a small part of a big bill of that day (a deductible?) is asked, never applied
    huge = row(date(2026, 9, 10), -3000, "Privatklinik Dr. Beispiel")
    out = analyse([huge, _noted(date(2026, 9, 17), 12, "10.09.2026")])
    assert out["allocations"] == {} and len(out["proposals"]) == 1
    # the amount still decides when the date does not
    bill = row(date(2026, 9, 2), -240.50, "Praxis Dr. Muster")
    refund = _noted(date(2026, 9, 17), 240.50, "10.09.2026")
    assert match_refunds([small, bill, refund]) == {
        refund["transactionId"]: {bill["transactionId"]: 240.50}
    }


@pytest.mark.parametrize("payee", [
    "DM.DROGERIE.MUSTERSTADT", "dm-drogerie markt", "ROSSMANN 4711", "ALLIANZ VERSICHERUNGS",
    "AXA Versicherung Akt", "Barmer Krankenkas", "Barmer Zahnzusatzversicherung",
])
def test_premiums_and_drugstores_are_no_bills(payee):
    spent = row(date(2026, 9, 10), -80, payee, category="health", _ledger_id="L1", _account_key="k")
    refund = _noted(date(2026, 9, 17), 80, "10.09.2026")
    out = analyse([spent, refund])
    assert (out["allocations"], out["proposals"]) == ({}, [])
    # the user's own label wins
    assert match_refunds([spent, refund], labels={"k|L1": ["refundable"]})


@pytest.mark.parametrize("payee", ["Krankenhaus Nord", "Rosen-Apotheke", "Dr. Dm Muster"])
def test_medical_payees_stay_bills(payee):
    bill = row(date(2026, 9, 10), -80, payee)
    assert match_refunds([bill, _noted(date(2026, 9, 17), 80, "10.09.2026")])


def test_a_partial_refund_with_several_possible_bills_asks_nothing():
    a = row(date(2026, 9, 1), -90, "Praxis A")
    b = row(date(2026, 9, 2), -110, "Praxis B")
    refund = _noted(date(2026, 9, 17), 60, "10.09.2026")
    assert analyse([a, b, refund])["proposals"] == []
    (prop,) = analyse([a, refund])["proposals"]
    assert prop["allocation"] == {a["transactionId"]: 60.0}


def test_the_same_bill_every_month_is_matched_once_per_refund():
    bills = [row(date(2026, m, 27), -120.35, "Physio Muster") for m in (10, 11)]
    refunds = [_noted(date(2026, 12, 7), 120.35, f"{d}.11.2026") for d in (20, 26)]
    out = analyse([*bills, *refunds])
    assert out["proposals"] == []
    assert sorted(e for a in out["allocations"].values() for e in a) == sorted(
        b["transactionId"] for b in bills
    )
    # one refund for two such bills: the cited day says which, nobody is asked
    for refund, bill in zip(refunds, bills, strict=True):
        out = analyse([*bills, refund])
        assert out["proposals"] == []
        assert out["allocations"] == {refund["transactionId"]: {bill["transactionId"]: 120.35}}


def test_more_equal_bills_than_refunds_take_the_ones_around_the_cited_days():
    """A course of treatment: five equal bills, two refunds on one day, each citing its own."""
    days = [(10, 14), (10, 21), (10, 28), (11, 12), (11, 27)]
    bills = [row(date(2026, m, d), -95.10, "Therapie.Zentrum/Musterstadt") for m, d in days]
    refunds = [_noted(date(2026, 12, 7), 95.10, f"{d}.11.2026") for d in (26, 20)]
    out = analyse([*bills, *refunds])
    assert out["proposals"] == []
    assert out["allocations"] == {
        refunds[0]["transactionId"]: {bills[4]["transactionId"]: 95.10},
        refunds[1]["transactionId"]: {bills[3]["transactionId"]: 95.10},
    }


def test_equal_bills_all_after_the_cited_day_take_the_nearest():
    bills = [row(date(2026, 11, d), -95.10, "Praxis Dr. Muster") for d in (12, 20)]
    refund = _noted(date(2026, 12, 7), 95.10, "01.11.2026")
    out = analyse([*bills, refund])
    assert out["proposals"] == []
    assert out["allocations"] == {refund["transactionId"]: {bills[0]["transactionId"]: 95.10}}


def test_a_confirmed_payer_and_payee_are_not_asked_about_again():
    first = row(date(2026, 3, 2), -100, "Praxis Dr. Muster")
    paid = row(date(2026, 3, 20), 70, "Allianz Versicherung")
    later = row(date(2026, 7, 1), -200, "Praxis Dr. Muster")
    part = row(date(2026, 7, 20), 150, "Allianz Versicherung")
    txns = [first, paid, later, part]
    assert len(analyse(txns)["proposals"]) == 2
    out = analyse(txns, manual={paid["transactionId"]: [first["transactionId"]]})
    assert out["proposals"] == []
    assert out["allocations"][part["transactionId"]] == {later["transactionId"]: 150.0}
    # "no refund" teaches nothing, and neither does another insurer or another payee
    out = analyse(txns, manual={paid["transactionId"]: []})
    assert [p["refund"] for p in out["proposals"]] == [part["transactionId"]]
    other = row(date(2026, 7, 20), 150, "Generali Versicherung")
    out = analyse([first, paid, later, other], manual={paid["transactionId"]: [first["transactionId"]]})
    assert [p["refund"] for p in out["proposals"]] == [other["transactionId"]]


def test_a_confirmed_pair_does_not_settle_a_tiny_part_of_a_bill():
    first = row(date(2026, 3, 2), -100, "Klinik Muster")
    paid = row(date(2026, 3, 20), 70, "Kranken AG", "Erstattung")
    huge = row(date(2026, 9, 10), -3000, "Klinik Muster")
    out = analyse([first, paid, huge, _noted(date(2026, 9, 17), 12, "10.09.2026")],
                  manual={paid["transactionId"]: [first["transactionId"]]})
    assert len(out["proposals"]) == 1


def test_two_questions_never_propose_the_same_bill():
    bill = row(date(2026, 9, 1), -100, "Praxis Dr. Muster")
    refunds = [row(date(2026, 9, d), 100, "Allianz Versicherung") for d in (10, 12)]
    assert len(analyse([bill, *refunds])["proposals"]) == 1


def test_krankengeld_is_no_refund():
    bill = row(date(2026, 8, 3), -450, "Praxis Dr. Muster")
    pay = row(date(2026, 8, 28), 450, "Techniker Krankenkasse", "Krankengeld 08/2026")
    assert analyse([bill, pay]) == {"allocations": {}, "proposals": [], "confidence": {}}


def test_refund_never_matches_a_later_expense():
    refund = row(date(2026, 8, 28), 50, "Kranken AG", "Erstattung")
    later = row(date(2026, 8, 30), -50, "Apotheke A")
    assert analyse([later, refund]) == {"allocations": {}, "proposals": [], "confidence": {}}


def test_only_same_currency_matches():
    bill = row(date(2026, 8, 3), -50, "Apotheke A")
    bill["transactionAmount"]["currency"] = "CHF"
    refund = row(date(2026, 8, 28), 50, "Kranken AG", "Erstattung")
    assert analyse([bill, refund])["allocations"] == {}
    bill["transactionAmount"]["currency"] = "EUR"
    assert analyse([bill, refund])["allocations"]


# --- refund questions in the star flow --------------------------------------


class _Memory:
    answered = 0

    def record_answer(self, _today, _who=None):
        self.answered += 1
        return False

    def answered_of(self, _who):
        return self.answered

    def week_answered(self, _today):
        return self.answered

    async def async_save(self):
        return None


class _Mgr(QuestionsMixin):
    def __init__(self, txns):
        self._transactions = txns
        self._demo_mode = False
        self.persons: list = []
        self._accounts: list = []
        self._memory = _Memory()
        self.refunds = RefundStore(None, store=FakeStore())
        self._hass = SimpleNamespace(
            data={DOMAIN: {"_refund_store": self.refunds, "_label_store": LabelStore(None, FakeStore())}}
        )

    def get_refund_analysis(self):
        return analyse(self._transactions, manual=self.refunds.manual)


def _unsure():
    bill = row(date(2026, 5, 3), -100, "Praxis Dr. Muster")
    other = row(date(2026, 5, 10), -60, "Apotheke A")
    refund = row(date(2026, 5, 30), 60, "Allianz Versicherung")
    return _Mgr([bill, other, refund]), bill, other, refund


def _answer(m, **kw):
    with patch("custom_components.finance_dashboard.manager._questions.dt_util") as du:
        du.now.return_value = datetime(2026, 6, 1, 12)
        return asyncio.run(m.async_answer_question(category=None, reach=None, **kw))


def test_unsure_match_becomes_a_refund_question():
    m, bill, other, refund = _unsure()
    (q,) = m.get_refund_questions()
    assert q["kind"] == "refund" and q["id"] == "refund:" + refund["transactionId"]
    assert q["refund"]["amount"] == 60.0
    assert q["proposed"]
    assert {o["id"] for o in q["others"]} | {p["id"] for p in q["proposed"]} == {
        bill["transactionId"], other["transactionId"]
    }


def test_answer_confirm_no_and_other():
    m, bill, other, refund = _unsure()
    qid = "refund:" + refund["transactionId"]
    proposed = [p["id"] for p in m.get_refund_questions()[0]["proposed"]]
    out = _answer(m, question_id=qid, choice="confirm")
    assert out["answered_total"] == 1
    assert m.refunds.manual == {refund["transactionId"]: proposed}
    assert m.get_refund_questions() == []
    assert m.get_refund_analysis()["allocations"][refund["transactionId"]]
    # a question that is gone cannot be answered twice
    with pytest.raises(QuestionError) as err:
        _answer(m, question_id=qid, choice="confirm")
    assert err.value.code == "unknown_question"

    m, bill, other, refund = _unsure()
    _answer(m, question_id="refund:" + refund["transactionId"], choice="no")
    assert m.refunds.manual == {refund["transactionId"]: []}
    assert m.get_refund_analysis()["allocations"][refund["transactionId"]] == {}

    m, bill, other, refund = _unsure()
    qid = "refund:" + refund["transactionId"]
    with pytest.raises(QuestionError) as err:
        _answer(m, question_id=qid, choice="other", expenses=["not-a-booking"])
    assert err.value.code == "invalid_expenses"
    with pytest.raises(QuestionError) as err:
        _answer(m, question_id=qid, choice="maybe")
    assert err.value.code == "invalid_choice"
    _answer(m, question_id=qid, choice="other", expenses=[other["transactionId"]])
    assert m.get_refund_analysis()["allocations"][refund["transactionId"]] == {
        other["transactionId"]: 60.0
    }


def test_refund_question_offers_only_open_expenses_medical_first():
    bill = row(date(2026, 5, 3), -100, "Praxis Dr. Muster")
    other = row(date(2026, 5, 10), -60, "Apotheke A")
    paid = row(date(2026, 5, 5), -40, "Zahnarzt Dr. Beispiel")
    paid_back = row(date(2026, 5, 15), 40, "Kranken AG", "KV-LSTG. 05.05.2026")
    shop = row(date(2026, 5, 20), -25, "Supermarkt", "x" * 300)
    refund = row(date(2026, 5, 30), 60, "Allianz Versicherung")
    m = _Mgr([bill, other, paid, paid_back, shop, refund])
    (q,) = m.get_refund_questions()
    assert [p["id"] for p in q["proposed"]] == [other["transactionId"]]
    # the bill a refund already covered in full is no candidate; medical before the newer shop
    assert [o["id"] for o in q["others"]] == [bill["transactionId"], shop["transactionId"]]
    assert len(q["others"][1]["description"]) == 120
    # a non-medical expense from the search list can be picked
    _answer(m, question_id=q["id"], choice="other", expenses=[shop["transactionId"]])
    assert m.get_refund_analysis()["allocations"][refund["transactionId"]] == {
        shop["transactionId"]: 25.0
    }
