"""Where a booking text used to mislead the categoriser. All texts are invented."""

from __future__ import annotations

import pytest

from custom_components.finance_dashboard.categorizer import TransactionCategorizer
from custom_components.finance_dashboard.counted import (
    counted_transactions,
    is_income_line,
    net_counted,
)
from custom_components.finance_dashboard.merchants import (
    MerchantMemory,
    former_merchant_key,
    merchant_key,
)
from custom_components.finance_dashboard.own_accounts import OwnAccounts
from custom_components.finance_dashboard.questions import select_questions
from custom_components.finance_dashboard.text_norm import fold, is_processor_only
from tests.fakes import FakeStore

CARD = "VISA Debitkartenumsatz vom 01.10.2026"
PAYPAL = "PayPal Europe S.a.r.l. et Cie S.C.A"


def _tx(name="", text="", amount=-10.0, **extra):
    """A booking whose counterparty is ``name``: creditor of a debit, debtor of a credit."""
    return {
        "bookingDate": "2026-10-20",
        "transactionAmount": {"amount": str(amount), "currency": "EUR"},
        "creditorName" if amount <= 0 else "debtorName": name,
        "remittanceInformationUnstructured": text,
        "_status": "booked",
        **extra,
    }


def _category(name, text, amount):
    return TransactionCategorizer().categorize(_tx(name, text, amount))


@pytest.mark.parametrize(
    ("name", "text", "amount", "expected"),
    [
        # the bank's spelling: dots for spaces, "/City", transliterated umlauts
        ("Burger.King/Koblenz", CARD, -10, "leisure"),
        ("Netto.Marken-Discount/Koblenz", CARD, -10, "groceries"),
        ("Too.Good.To.Go/Koblenz", CARD, -10, "groceries"),
        ("Mueller.Drogerie/Koblenz", CARD, -10, "groceries"),
        ("Doener.Palast/Koblenz", CARD, -10, "leisure"),
        ("Do\u0308ner Palast", "", -10, "leisure"),  # decomposed umlaut
        ("Shell/Wasserbillig", CARD, -10, "mobility"),
        ("Baeckerei.Mueller/Stromberg", CARD, -10, "groceries"),
        ("", "VERGUETUNG 11/2026", 900, "income_work"),
        ("", "AUSSCHUETTUNG Fonds", 20, "income_capital"),
        ("", "Bezüge", 900, "income_work"),
        # a dot or slash that belongs to the name
        ("E.ON Energie", CARD, -10, "housing_warm"),
        ("Booking.com", CARD, -10, "leisure"),
        ("APPLE.COM/BILL", CARD, -10, "media"),
        ("Stadtwerke/Abschlag Strom", "", -10, "housing_warm"),
        ("Kiosk/Wasserbillig", "", -10, "housing_warm"),  # no card payment: no city
        # a keyword inside another word
        ("Ristorante.Vivaldi/Koblenz", CARD, -10, "other"),
        ("Eiscafe.Garibaldi/Mainz", CARD, -10, "leisure"),
        ("Craft.Brewery", CARD, -10, "other"),
        ("Thalia", "Card transaction 123", -10, "other"),
        ("Praxis fuer Gastroenterologie", "", -10, "health"),
        ("Saturn", "Unterhaltungselektronik", -10, "other"),
        ("Thalia/Koblenz", "VISA Kreditkartenumsatz vom 01.10.2026", -10, "other"),
        ("Reisebüro", "Anzahlung Ferienwohnung Nordsee", -10, "leisure"),
        ("Globus.Tankstelle", CARD, -10, "mobility"),
        ("Pizzeria Stromboli", "", -10, "leisure"),
        ("Payback", "Belohnung Punkte", 10, "income_private"),
        # compounds that carry the keyword on purpose
        ("ALDI SUED", "", -10, "groceries"),
        ("REWE Markt", "", -10, "groceries"),
        ("Action 1234", "", -10, "groceries"),
        ("", "Kindesunterhalt", -10, "finance"),
        ("", "Arbeitslohn", 900, "income_work"),
        ("", "Rentenzahlung", 900, "income_state"),
        ("", "Kreditrate", -10, "finance"),
        ("", "Kreditkartenabrechnung", -10, "finance"),
        ("", "Stromabschlag", -10, "housing_warm"),
        ("", "Ökostrom", -10, "housing_warm"),
        ("", "Wohnungsvermietung", -10, "housing_cold"),
        ("Gastronomie X", "", -10, "leisure"),
        ("", "Geldautomat Aral Tankstelle", -10, "cash"),
        # "transfer" is said of any payment
        ("", "Flughafentransfer Palma", -10, "other"),
        ("Condor", "Umbuchung Flug Ticket", -10, "other"),
        ("Max Maler", "SEPA Credit Transfer Rechnung 12", -10, "other"),
        ("Acme GmbH", "SEPA Credit Transfer Payroll 11/2026", 3000, "income_work"),
        ("Max Maler", "SEPA Instant Transfer", -10, "other"),
        ("Max Maler", "SEPA Instant Transfer", 10, "income_private"),
        ("Max Maler", "Transfer", -10, "other"),
        ("", "Übertragung", -10, "other"),
        # the banks' own words for moving money
        ("", "Transfer to savings", -10, "transfers"),
        ("Lena Beispiel", "Umbuchung", -10, "transfers"),
        ("Lena Beispiel", "Kontoübertrag", -10, "transfers"),
        ("", "Umbuchung Termingeld", -10, "transfers"),
        ("Musterbank AG", "Umbuchung", -10, "transfers"),
        ("Muster Gartenbau GmbH", "Umbuchung", -10, "other"),
        ("", "Umbuchung Pflegegeld", 300, "transfers"),
        ("", "Umbuchung Reise 2027", -300, "transfers"),  # nobody named who would charge a fee
        ("Lena Beispiel", "Übertrag Reise", -300, "transfers"),  # never a fee
        ("Muster Reisebüro", "Umbuchung Reise", -30, "other"),
        # income from someone whose name is an expense keyword
        ("AOK Musterland", "Krankengeld", 1980, "income_state"),
        ("Techniker Krankenkasse", "Mutterschaftsgeld", 390, "income_state"),
        ("Finanzamt Musterstadt", "Steuererstattung EST 2025", 900, "income_state"),
        ("Allianz SE", "Entgelt 11/2026", 3200, "income_work"),
        ("Klinikum Musterstadt", "Bezuege 11/2026", 3200, "income_work"),
        ("", "Erstattung Finanzamt", 100, "income_refund"),
        ("Finanzamt", "Einkommensteuer", -500, "finance"),
        ("Stadtwerke", "Guthaben", 90, "housing_warm"),
        # returned payments
        ("Online Versand XY", "Rücklastschrift", 40, "income_refund"),
        ("Online Versand XY", "RUECKLASTSCHRIFT", 40, "income_refund"),
        ("Acme", "Reisekostenerstattung Oktober", 120, "income_refund"),
        ("Acme", "Kostenerstattung", 120, "income_refund"),
        ("Acme", "Kautionsrückzahlung", 120, "income_refund"),
        ("Acme", "Rückbuchung", 120, "income_refund"),
        ("Acme", "Kreditkartenrückzahlung", 120, "income_refund"),
        # a loan paid back is none
        ("Max Maler", "Darlehensrückzahlung", 500, "finance"),
        ("Max Maler", "Kreditrueckzahlung", 500, "finance"),
        ("Max Maler", "Privatdarlehensrückzahlung", 500, "finance"),
        ("Max", "Überweisungsgutschrift", 120, "income_private"),
        ("Max", "Warengutschrift 123", 120, "income_refund"),
        ("Max", "Teilstorno 123", 120, "income_refund"),
        ("Landeskasse", "Einkommensteuererstattung 2025", 120, "income_state"),
        # a payment processor's own name
        ("Klarna Bank AB (publ)", "Bestellung Zalando 4711", -10, "other"),
        ("Klarna Bank AB", "Klarna Rechnung Zalando", -10, "other"),
        ("Klarna Bank AB", "Ratenkauf 4711", -10, "finance"),
    ],
)
def test_category(name, text, amount, expected):
    assert _category(name, text, amount) == expected


def test_a_credit_with_a_shop_word_in_a_place_name_is_no_salary():
    assert _category("Stadtwerke Iserlohn", "Gutschrift Jahresabrechnung", 150) != "income_work"


def test_keywords_of_a_user_rule_are_folded_too():
    cat = TransactionCategorizer(custom_rules={"groceries": ["käseladen"]})
    assert cat.categorize(_tx("KAESELADEN NORD")) == "groceries"
    assert fold("KÄSE") == fold("Kaese") == "kaese"


def test_a_user_rule_for_transfers_still_matches_inside_a_word():
    cat = TransactionCategorizer(custom_rules={"transfers": ["sparschwein"]})
    assert cat.categorize(_tx("Max Maler", "Familiensparschweinchen")) == "transfers"


def test_transfer_to_a_member_of_the_household():
    cat = TransactionCategorizer()
    cat.set_own_accounts(OwnAccounts(), [{"name": "Anna Muster"}])
    assert cat.categorize(_tx("ANNA MUSTER", "Transfer")) == "transfers"
    assert cat.categorize(_tx("Max Maler", "Transfer")) == "other"
    # a travel fund is no rebooked journey
    assert cat.categorize(_tx("Anna Muster", "Übertrag Reise")) == "transfers"
    assert cat.categorize(_tx("Anna Muster", "Umbuchung Reise 2027")) == "transfers"


# --- a learned merchant and money that comes in ------------------------------


def _learned(category="health", owner="Anna"):
    memory = MerchantMemory(store=FakeStore())
    memory.learn_merchant("stadt koblenz", category, owner)
    return memory, TransactionCategorizer(memory=memory)


@pytest.mark.parametrize(
    ("text", "amount", "expected"),
    [
        ("Kita Oktober", -80, "health"),
        ("Gehalt 11/2026", 3200, "income_work"),
        ("Entgelt 11/2026", 3200, "income_work"),
        ("Erstattung Kita", 40, "health"),  # nets in the learned category
        ("Guthaben", 20, "health"),
    ],
)
def test_a_learned_expense_is_no_salary(text, amount, expected):
    _memory, cat = _learned()
    assert cat.resolve(_tx("Stadt Koblenz", text, amount)) == (expected, "Anna")


@pytest.mark.parametrize(
    ("payee", "text", "expected"),
    [
        # an income word in the learned payee's own name
        ("Lohnsteuerhilfeverein Muster e.V.", "Erstattung Mitgliedsbeitrag", "finance"),
        ("Lohnsteuerhilfeverein Muster e.V.", "Guthaben", "finance"),
        ("Stadt Lohne", "Erstattung Kita", "finance"),
        ("Stadt Lohne", "Gehalt 11/2026", "income_work"),
        # an income word in the text of a refund
        ("Sparkasse", "Erstattung Darlehenszinsen", "finance"),
        ("Allianz Lebensversicherung", "Beitragserstattung Rentenversicherung", "finance"),
        ("Sparkasse", "Habenzinsen", "income_capital"),
    ],
)
def test_a_refund_nets_in_the_learned_expense(payee, text, expected):
    memory = MerchantMemory(store=FakeStore())
    memory.learn_merchant(merchant_key(_tx(payee)), "finance")
    cat = TransactionCategorizer(memory=memory)
    assert cat.categorize(_tx(payee, text, 80)) == expected


def test_a_one_off_answer_still_decides_a_salary():
    memory, cat = _learned()
    salary = _tx("Stadt Koblenz", "Gehalt 11/2026", 3200, _account_key="k", _ledger_id="L1")
    memory.set_booking_owner("k|L1", "Ben")  # an owner alone says nothing about the category
    assert cat.resolve(salary) == ("income_work", "Ben")
    memory.learn_booking("k|L1", "leisure")
    assert cat.resolve(salary) == ("leisure", "Ben")


def test_a_learned_transfer_stays_one():
    _memory, cat = _learned("transfers", None)
    assert cat.categorize(_tx("Stadt Koblenz", "Gehalt 11/2026", 3200)) == "transfers"


def test_a_returned_debit_cancels_the_expense_and_is_no_income():
    cat = TransactionCategorizer()
    rows = [_tx("Online Versand XY", "Bestellung", -900),
            _tx("Online Versand XY", "Rücklastschrift", 900)]
    for row in rows:
        row["category"] = cat.categorize(row)
    out = net_counted(counted_transactions(rows, []))
    assert [is_income_line(t) for t in out] == [False, False]
    assert {t["category"] for t in out} == {"other"}
    assert sum(float(t["transactionAmount"]["amount"]) for t in out) == 0


# --- payment processors ------------------------------------------------------


@pytest.mark.parametrize("name", ["Klarna Bank AB (publ)", "SumUp Payments Limited",
                                  "PayPal Pte. Ltd."])
def test_processor_names(name):
    assert is_processor_only(name)
    assert not is_processor_only(f"{name} Bookingkit")


@pytest.mark.parametrize(
    ("name", "text", "key"),
    [
        ("Klarna Bank AB (publ)", "Bestellung Zalando 4711", "bestellung zalando"),
        (PAYPAL, "1040123456789/. Zalando", "zalando"),
        (PAYPAL, "1040123456789/PP.4471.PP/. Zalando", "zalando"),
        (PAYPAL, "1040123456789 . , Ihr Einkauf bei", ""),
        (PAYPAL, "Ihr Einkauf bei", ""),
        ("7 Eleven Nord", "1040123456789/. Rechnung", "eleven nord"),  # no processor
    ],
)
def test_processor_lines_are_read_for_their_merchant(name, text, key):
    assert merchant_key(_tx(name, text)) == key


@pytest.mark.asyncio
async def test_a_rule_learned_for_a_processor_keeps_reaching_its_bookings():
    klarna = "Klarna Bank AB (publ)"
    shop, other = _tx(klarna, "Bestellung Zalando 4711"), _tx(klarna, "Bestellung Moebelhaus 5")
    bare, done = (_tx(PAYPAL, "1040123456789 . , Ihr Einkauf bei") for _ in range(2))
    ai_line = _tx("SumUp Payments Limited", "Kiosk Nord")
    rows = [("k|1", shop), ("k|2", other), ("k|3", bare), ("k|4", done), ("k|5", ai_line)]
    store = FakeStore()
    store._data = {
        "merchants": {
            former_merchant_key(shop): {"category": "leisure", "owner": "Anna"},
            former_merchant_key(bare): {"category": "media"},
            former_merchant_key(ai_line): {"category": "groceries", "source": "ai"},
            merchant_key(other): {"category": "housing_cold"},
            "rewe": {"category": "health"},
        },
        "bookings": {"k|4": {"category": "mobility"}},
        "bookings_scoped": True,
    }
    memory = MerchantMemory(store=store)
    await memory.async_load()
    assert not memory.processors_split
    assert memory.split_processor_rules(rows)
    assert memory.known_merchants() == {
        "rewe": {"category": "health"},
        merchant_key(other): {"category": "housing_cold"},  # learned meanwhile: kept
        merchant_key(shop): {"category": "leisure", "owner": "Anna"},
    }
    assert memory._data["bookings"] == {
        "k|4": {"category": "mobility"}, "k|3": {"category": "media"},
    }
    assert memory.split_processor_rules(rows) is False  # once
    await memory.async_save()
    again = MerchantMemory(store=store)
    await again.async_load()
    assert again.processors_split


@pytest.mark.asyncio
async def test_a_processor_rule_does_not_reach_what_was_paid_directly():
    klarna = "Klarna Bank AB (publ)"
    via, direct = _tx(klarna, "IKEA 123"), _tx("IKEA", CARD)
    sumup = _tx("SumUp Payments Limited", "Kiosk Nord")
    other = _tx(klarna, "Kiosk Nord")
    store = FakeStore()
    store._data = {
        "merchants": {former_merchant_key(via): {"category": "finance", "owner": "Anna"}},
        "bookings": {"k|1": {"category": None, "owner": "Ben"}},
        "bookings_scoped": True,
    }
    memory = MerchantMemory(store=store)
    await memory.async_load()
    rows = [("k|1", via), ("k|2", direct), ("k|3", sumup), ("k|4", other)]
    assert memory.split_processor_rules(iter(rows))
    assert memory.known_merchants() == {}
    assert memory._data["bookings"] == {
        "k|1": {"category": "finance", "owner": "Ben"},  # the booking's own owner stays
        "k|4": {"category": "finance", "owner": "Anna"},  # SumUp sells "Kiosk Nord" too
    }
    cat = TransactionCategorizer(memory=memory)
    assert cat.resolve({**direct, "_account_key": "k", "_ledger_id": "2"}) == ("groceries", None)
    assert cat.resolve({**via, "_account_key": "k", "_ledger_id": "1"}) == ("finance", "Ben")


def test_a_fresh_memory_has_nothing_to_split():
    assert MerchantMemory(store=FakeStore()).split_processor_rules([]) is False


# --- questions about a booking without a merchant ----------------------------


def test_bookings_without_a_merchant_are_questions_of_their_own():
    from datetime import date

    rows = [
        {"merchant": "", "display": "", "amount": amount, "date": date(2026, 10, 20), "lid": lid,
         "ref": f"k|{lid}", "counterparty": PAYPAL, "text": f"10401234567{lid}"}
        for lid, amount in (("a", -20.0), ("b", -50.0))
    ]
    cards, total = select_questions([*rows, {**rows[0], "ref": ""}])
    assert total == 2
    assert [c["id"] for c in cards] == ["booking:k|b", "booking:k|a"]
    assert [c["kind"] for c in cards] == ["booking", "booking"]
    assert cards[0]["merchant"] == f"{PAYPAL} · 10401234567b"
    assert cards[0]["booking_refs"] == ["k|b"] and cards[0]["history"] is None
