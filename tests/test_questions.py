"""Merchant normalisation, learned memory, categorisation chain and open questions."""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.finance_dashboard.budget_plan import BudgetPlan
from custom_components.finance_dashboard.categorizer import TransactionCategorizer
from custom_components.finance_dashboard.home import build_home
from custom_components.finance_dashboard.manager._questions import (
    QuestionError,
    QuestionsMixin,
)
from custom_components.finance_dashboard.merchants import (
    MerchantMemory,
    display_name,
    merchant_key,
)
from custom_components.finance_dashboard.questions import select_questions
from tests.fakes import FakeStore

NOW = datetime(2026, 10, 28, 12, 0).astimezone()


def _tx(creditor="", remit="", amount=-10.0, day=20, lid="", chain=None, debtor=""):
    return {
        "bookingDate": f"2026-10-{day:02d}",
        "transactionAmount": {"amount": str(amount), "currency": "EUR"},
        "creditorName": creditor,
        "debtorName": debtor,
        "remittanceInformationUnstructured": remit,
        "_ledger_id": lid,
        "_transfer_chain_id": chain,
        "_account_type": "shared",
        "_account_person": "",
        "_status": "booked",
    }


@pytest.mark.parametrize(
    ("creditor", "remit", "key"),
    [
        ("Globus.Markthalle/Koblenz", "VISA Debitkartenumsatz vom 27.10.2026", "globus markthalle"),
        ("SumUp...The.Studio/Koblenz", "VISA Debitkartenumsatz vom 01.10.2026", "the studio"),
        ("PAYPAL...BOOKINGKIT/3060985033", "", "bookingkit"),
        ("PP.1234.PP . Spotify", "", "spotify"),
        ("REWE Markt GmbH", "", "rewe markt"),
        ("Foo Bar SE", "", "foo bar"),
        ("", "VISA Debitkartenumsatz vom 27.10.2026 Bäckerei Kamps 12345678", "baeckerei kamps"),
        # the processor itself is the counterparty: the merchant comes from the text
        (
            "PayPal Europe S.a.r.l. et Cie S.C.A",
            "PP.4471.PP . Streamly Media, Ihr Einkauf bei Streamly Media",
            "streamly media",
        ),
        (
            "PayPal (Europe) S.à r.l. et Cie, S.C.A.",
            "1040123 PP.5555.PP . Lieferheld",
            "lieferheld",
        ),
    ],
)
def test_merchant_key(creditor, remit, key) -> None:
    assert merchant_key(_tx(creditor, remit)) == key


def test_purchases_through_one_processor_keep_separate_merchants() -> None:
    paypal = "PayPal Europe S.a.r.l. et Cie S.C.A"
    pizza = _tx(paypal, "PP.1.PP . Pizzeria Roma, Ihr Einkauf bei Pizzeria Roma")
    taxi = _tx(paypal, "PP.2.PP . Taxi Zentrale, Ihr Einkauf bei Taxi Zentrale")
    assert merchant_key(pizza) != merchant_key(taxi)
    assert "europe" not in merchant_key(pizza)


def test_same_merchant_different_cities_and_dates_share_a_key() -> None:
    a = _tx("Globus.Markthalle/Koblenz", "VISA Debitkartenumsatz vom 27.10.2026")
    b = _tx("GLOBUS.MARKTHALLE/Mainz", "VISA Debitkartenumsatz vom 03.09.2026")
    assert merchant_key(a) == merchant_key(b)
    assert display_name(a) == "Globus Markthalle"


def test_income_uses_the_debtor() -> None:
    assert merchant_key(_tx(creditor="Me", debtor="Acme GmbH", amount=100)) == "acme"


@pytest.mark.parametrize(
    ("creditor", "cat"),
    [("dm-drogerie markt", "groceries"), ("Rossmann", "groceries"), ("IKEA", "groceries"),
     ("Stadt-Apotheke", "health"), ("Esso Tankstelle", "mobility"), ("Gastronomie X", "leisure"),
     ("Mietpool Koblenz", "housing_cold"), ("ARD ZDF Beitragsservice", "media"),
     ("Zalando", "other")],
)
def test_extended_keywords(creditor, cat) -> None:
    assert TransactionCategorizer().categorize(_tx(creditor)) == cat


def test_short_keywords_need_word_start() -> None:
    cat = TransactionCategorizer()
    assert cat.categorize(_tx("Adm Foo")) == "other"  # "dm" inside a word
    assert cat.categorize(_tx("Mogas Bar")) == "other"


@pytest.mark.asyncio
async def test_chain_order_booking_then_merchant_then_keywords() -> None:
    mem = MerchantMemory(store=FakeStore())
    cat = TransactionCategorizer(memory=mem)
    tx = _tx("Rossmann", lid="L1")
    assert cat.categorize(tx) == "groceries"  # keyword
    mem.learn_merchant("rossmann", "health", "Anna")
    assert cat.resolve(tx) == ("health", "Anna")  # merchant memory beats keywords
    mem.learn_booking(mem.booking_ref(tx), "food")
    # one-off category beats the merchant's; the merchant's owner still applies
    assert cat.resolve(tx) == ("food", "Anna")


@pytest.mark.asyncio
async def test_memory_persists_without_amounts_or_dates() -> None:
    store = FakeStore()
    mem = MerchantMemory(store=store)
    mem.learn_merchant("the studio", "leisure")
    mem.record_answer(date(2026, 10, 28))
    await mem.async_save()
    assert "amount" not in str(store._data) and "2026-10" not in str(store._data["merchants"])
    again = MerchantMemory(store=store)
    await again.async_load()
    assert again.known_merchants() == {"the studio": {"category": "leisure"}}
    assert again.answered == 1 and again.week_answered(date(2026, 10, 29)) == 1
    assert again.week_answered(date(2026, 11, 9)) == 0  # next week


def test_points_every_seven_answers() -> None:
    mem = MerchantMemory(store=FakeStore())
    awarded = [mem.record_answer(date(2026, 10, 28)) for _ in range(14)]
    assert [i for i, a in enumerate(awarded, 1) if a] == [7, 14]
    assert mem.points == 2


def test_points_are_counted_per_answerer() -> None:
    """7 answers of the household are no point; 7 of one person are (#74)."""
    mem = MerchantMemory(store=FakeStore())
    day = date(2026, 10, 28)
    alternating = [mem.record_answer(day, "Anna" if i % 2 else "Ben") for i in range(7)]
    assert not any(alternating) and mem.points == 0 and mem.answered == 7
    assert (mem.answered_of("Ben"), mem.answered_of("Anna")) == (4, 3)
    more = [mem.record_answer(day, "Ben") for _ in range(3)]
    assert more == [False, False, True] and mem.points == 1
    assert mem.answered_of("Anna") == 3 and mem.answered_of(None) == 0


@pytest.mark.asyncio
async def test_point_goes_to_the_person_with_their_own_seventh_answer() -> None:
    m = _mgr()
    m.persons = [{"name": "Anna", "ha_users": ["u1"]}, {"name": "Ben", "ha_users": ["u2"]}]
    m._memory._data["answered_by"] = {"Anna": 6, "Ben": 5}
    m._memory._data["answered"] = 11
    with patch("custom_components.finance_dashboard.manager._questions.dt_util") as du:
        du.now.return_value = NOW
        out = await m.async_answer_question(
            question_id="unknown kiosk", category="leisure", reach="booking", user_id="u2",
            bookings=["|c"])
        assert out["point_awarded"] is False and out["answered_total"] == 6
        assert out["answered_household"] == 12
        m._hass.bus.async_fire.assert_not_called()
        out = await m.async_count_contract_answer(user_id="u1")
    assert out["point_awarded"] is True and out["answered_total"] == 7
    m._hass.bus.async_fire.assert_called_once_with(
        "finance_dashboard_points_awarded",
        {"user_id": "u1", "person": "Anna", "points": 1, "answered_total": 7})
    assert m._memory.points == 1
    with patch("custom_components.finance_dashboard.manager._questions.dt_util") as du:
        du.now.return_value = NOW
        viewer = m.get_questions("u2")
    assert viewer["answered_total"] == 6 and viewer["answered_household"] == 13


def test_the_cards_say_whose_account_it_is_to_each_viewer() -> None:
    m = _mgr()
    m.persons = [{"name": "Anna", "ha_users": ["u1"]}, {"name": "Ben", "ha_users": ["u2"]}]
    m._accounts = [{"key": "k1", "type": "personal", "person": "Anna", "name": "Anna Muster"},
                   {"key": "k2", "type": "shared", "name": "Girokonto"}]
    with patch("custom_components.finance_dashboard.manager._questions.dt_util") as du:
        du.now.return_value = NOW
        seen = {u: m.get_questions(u)["accounts"] for u in ("u1", "u2", None)}
    assert {u: a["k1"]["mine"] for u, a in seen.items()} == {"u1": True, "u2": False, None: False}
    assert seen["u1"]["k2"]["owner_kind"] == "household" and seen["u1"]["k2"]["mine"] is False


@pytest.mark.asyncio
async def test_stored_counter_without_answered_by_loads_empty() -> None:
    store = FakeStore()
    store._data = {"answered": 20, "points": 2, "bookings": {}, "merchants": {}}
    mem = MerchantMemory(store=store)
    await mem.async_load()
    assert mem.answered == 20 and mem.points == 2 and mem.answered_of("Anna") == 0


def test_booking_owner_pins_no_category() -> None:
    """An owner set on an "other" booking must not freeze its category (#44)."""
    mem = MerchantMemory(store=FakeStore())
    cat = TransactionCategorizer(memory=mem)
    tx = _tx("Unknown Kiosk", lid="L9")
    assert cat.resolve(tx) == ("other", None)
    mem.set_booking_owner(mem.booking_ref(tx), "Anna")
    assert mem.booking_rule(tx) == {"category": None, "owner": "Anna"}
    assert cat.resolve(tx) == ("other", "Anna")
    mem.learn_merchant("unknown kiosk", "groceries")
    assert cat.resolve(tx) == ("groceries", "Anna")
    mem.set_booking_owner(mem.booking_ref(tx), None)
    assert mem.booking_rule(tx) is None
    assert cat.resolve(tx) == ("groceries", None)


def test_booking_answer_without_owner_keeps_the_earlier_owner() -> None:
    mem = MerchantMemory(store=FakeStore())
    tx = {"_ledger_id": "L1", "_account_key": "k"}
    mem.set_booking_owner("k|L1", "Anna")
    mem.learn_booking("k|L1", "food")
    assert mem.booking_rule(tx) == {"category": "food", "owner": "Anna"}
    mem.learn_booking("k|L1", "health", "shared")
    assert mem.booking_rule(tx) == {"category": "health", "owner": "shared"}
    # clearing the owner keeps a real one-off category answer
    mem.set_booking_owner("k|L1", None)
    assert mem.booking_rule(tx) == {"category": "health"}


@pytest.mark.asyncio
async def test_load_releases_categories_pinned_by_an_owner_correction() -> None:
    store = FakeStore()
    store._data = {"bookings": {
        "L1": {"category": "other", "owner": "Anna"},  # old set_booking_owner on an "other" booking
        "L2": {"category": "other"},                    # nothing left: dropped
        "L3": {"category": "food", "owner": "Ben"},     # a real answer: kept
    }}
    mem = MerchantMemory(store=store)
    await mem.async_load()
    assert mem._data["bookings"] == {
        "L1": {"category": None, "owner": "Anna"},
        "L3": {"category": "food", "owner": "Ben"},
    }


@pytest.mark.asyncio
async def test_load_drops_merchant_rules_that_say_other() -> None:
    """Confirming an uncategorised group stored one; it blocked keywords and the AI."""
    store = FakeStore()
    store._data = {
        "merchants": {
            "kletterhalle": {"category": "other"},
            "kino": {"category": "other", "owner": "Anna", "source": "ai"},
            "rewe": {"category": "food"},
        },
        "review": {"confirmed": {"merchant:kletterhalle": "x", "merchant:kino": "x"}},
    }
    mem = MerchantMemory(store=store)
    await mem.async_load()
    assert mem.known_merchants() == {
        "kino": {"category": None, "owner": "Anna"}, "rewe": {"category": "food"},
    }
    assert mem.review_state()["confirmed"] == {"merchant:kino": "x"}
    assert mem.learn_ai_merchant("kletterhalle", "leisure")
    assert mem.learn_ai_merchant("kino", "leisure")
    assert mem.known_merchants()["kino"]["owner"] == "Anna"


def test_history_is_newest_first_and_a_user_answer_moves_the_merchant_up() -> None:
    mem = MerchantMemory(store=FakeStore())
    mem.learn_merchant("rewe", "food")
    assert mem.learn_ai_merchant("aral", "transport")
    mem.learn_merchant("ikea", "shopping", "shared")
    mem.learn_merchant("aral", "leisure")  # user overrides the AI entry
    mem.learn_booking("lid-1", "health")
    h = mem.history()
    assert [i["merchant"] for i in h["items"]] == ["aral", "ikea", "rewe"]
    assert h["items"][0] == {
        "merchant": "aral", "category": "leisure", "owner": None, "source": "user"
    }
    assert h["items"][1]["owner"] == "shared"
    assert (h["total"], h["by_user"], h["by_ai"], h["bookings"]) == (3, 3, 0, 1)
    assert mem.learn_ai_merchant("dm", "health")
    assert mem.history(limit=1)["items"] == [
        {"merchant": "dm", "category": "health", "owner": None, "source": "ai"}
    ]
    assert mem.history()["by_ai"] == 1


def test_select_groups_orders_and_caps() -> None:
    cands = [
        {"merchant": f"m{i}", "display": f"M{i}", "amount": -float(i), "date": date(2026, 10, 1),
         "lid": f"l{i}"}
        for i in range(1, 16)
    ]
    cands.append({"merchant": "m1", "display": "M1", "amount": -100.0, "date": date(2026, 10, 9)})
    visible, total = select_questions(cands)
    assert total == 15 and len(visible) == 10
    assert visible[0]["id"] == "m1" and visible[0]["count"] == 2 and visible[0]["total"] == 101.0
    assert visible[0]["dates"] == ["2026-10-09", "2026-10-01"]
    # Answered questions count against the weekly quota.
    visible, total = select_questions(cands, week_answered=4)
    assert len(visible) == 6 and total == 15
    assert select_questions(cands, week_answered=12)[0] == []


def _home(txs, **kw):
    return build_home(
        accounts=[{"id": "a3", "type": "shared"}], transactions=txs, plan=BudgetPlan(), pots=[],
        recurring=[], banks=[], as_of=NOW, now=NOW, person=None, view="household",
        horizon="cycle", **kw,
    )


def test_home_counts_open_merchant_questions_not_chain_not_pending() -> None:
    txs = [
        _tx("Globus.Markthalle/Koblenz", amount=-30, lid="a"),
        _tx("Globus.Markthalle/Koblenz", amount=-20, lid="b", day=21),
        _tx("Unknown Kiosk", amount=-5, lid="c"),
        _tx("Own Transfer", amount=-500, lid="d", chain="chain-1"),
        {**_tx("Pending Shop", amount=-9, lid="e"), "_status": "pending"},
        {**_tx("Known", amount=-9, lid="f"), "category": "food"},
    ]
    for t in txs:
        t.setdefault("category", "other")
    out = _home(txs)
    assert out["questions_open"] == 2 and out["questions_total"] == 2
    assert "questions" not in out
    full = _home(txs, include_questions=True)
    assert [q["id"] for q in full["questions"]] == ["globus markthalle", "unknown kiosk"]
    assert full["questions"][0]["count"] == 2 and full["questions"][0]["total"] == 50.0


def test_question_card_carries_bookings_and_history_masked() -> None:
    old = {**_tx("Treder", remit="Miete Garage", amount=-50, lid="o"), "bookingDate": "2026-03-20",
           "category": "food"}
    txs = [old] + [
        {**_tx("Treder", remit=f"Ueberweisung {d}", amount=-(400 + d), lid=f"t{d}", day=d),
         "_account_name": "Girokonto", "creditorAccount": {"iban": "DE89 3704 0044 0532 0130 00"},
         "category": "other"}
        for d in (1, 2)
    ]
    q = _home(txs, include_questions=True)["questions"][0]
    first = q["bookings"][0]
    assert first == {"date": "2026-10-02", "amount": -402.0, "account": "Girokonto", "account_key": "",
                     "counterparty": "Treder", "iban_last4": "3000", "text": "Ueberweisung 2"}
    assert len(q["bookings"]) == 2
    assert "DE89" not in str(q)  # IBAN never leaves beyond the last four digits
    # History spans every expense of the merchant, also already categorised ones.
    assert q["history"] == {"count": 3, "first": "2026-03-20", "last": "2026-10-02", "months": 2}


@pytest.mark.parametrize(
    ("rules", "owner"),
    [(["Anna"], "Anna"), (["shared"], "shared"), ([""], ""), ([None], ""), (["", "Anna"], "Anna")],
)
def test_question_owner_is_the_merchants_rule(rules, owner) -> None:
    cands = [
        {"merchant": "m", "amount": -10.0, "date": date(2026, 10, 1 + i),
         **({} if rule is None else {"owner_rule": rule})}
        for i, rule in enumerate(rules)
    ]
    visible, _ = select_questions(cands)
    assert visible[0]["owner"] == owner
    assert all("owner_rule" not in b for b in visible[0]["bookings"])


@pytest.mark.parametrize("stored", ["shared", "__shared__"])
def test_question_card_owner_ignores_a_one_off_owner(stored) -> None:
    """The owner of one booking is not the merchant's rule; the account is no rule either."""
    kiosk = [
        {**_tx("Unknown Kiosk", amount=-5, lid="a", day=3), "_owner_override": "Anna",
         "_owner_scope": "booking"},
        {**_tx("Unknown Kiosk", amount=-5, lid="b", day=2), "_owner_override": stored,
         "_owner_scope": "merchant"},
    ]
    plain = {**_tx("Plain Shop", amount=-1, lid="c"), "_owner_override": None,
             "_owner_scope": "merchant"}
    one_off = {**_tx("One Off", amount=-2, lid="d"), "_owner_override": "Anna",
               "_owner_scope": "booking"}
    txs = [{**t, "category": "other"} for t in (*kiosk, plain, one_off)]
    got = {x["id"]: x["owner"] for x in _home(txs, include_questions=True)["questions"]}
    assert got == {"unknown kiosk": "shared", "plain shop": "", "one off": ""}


def test_home_questions_capped_at_ten_but_total_shows_backlog() -> None:
    txs = [{**_tx(f"Shop {chr(97 + i)}x", amount=-(i + 1), lid=str(i)), "category": "other"}
           for i in range(14)]
    out = _home(txs)
    assert out["questions_open"] == 10 and out["questions_total"] == 14


def test_did_you_know_never_reports_other() -> None:
    txs = [{**_tx("Mystery", amount=-100, lid="x"), "category": "other"},
           {**_tx("Edeka", amount=-10, lid="y"), "category": "food"}]
    dyk = _home(txs)["did_you_know"]
    assert dyk is None or dyk["params"]["category"] != "other"


class _Mgr(QuestionsMixin):
    def __init__(self, txs):
        self._memory = MerchantMemory(store=FakeStore())
        self._categorizer = TransactionCategorizer(memory=self._memory)
        self._transactions = txs
        self._transfer_overrides = {}
        self._accounts = [{"id": "a3", "type": "shared", "person": "Anna"}]
        self.persons = [{"name": "Anna"}]
        self._demo_mode = False
        self._hass = MagicMock()
        self.derived = 0

    def _derive_from_ledger(self, _o=None):
        self.derived += 1
        for t in self._transactions:
            t["category"], t["_owner_override"] = self._categorizer.resolve(t)

    def get_home(self, **kw):
        return _home(self._transactions, **self._question_kwargs(),
                     include_questions=kw.get("include_questions", False))


def _mgr():
    txs = [_tx("SumUp...The.Studio/Koblenz", amount=-30, lid="a"),
           _tx("SumUp...The.Studio/Koblenz", amount=-20, lid="b", day=21),
           _tx("Unknown Kiosk", amount=-5, lid="c")]
    m = _Mgr(txs)
    m._derive_from_ledger()
    return m


@pytest.mark.asyncio
async def test_answer_merchant_recategorises_all_and_counts_once() -> None:
    m = _mgr()
    with patch("custom_components.finance_dashboard.manager._questions.dt_util") as du:
        du.now.return_value = NOW
        out = await m.async_answer_question(
            question_id="the studio", category="leisure", reach="merchant", owner="Anna")
    assert out == {
        "answered_total": 1, "answered_household": 1, "week_answered": 1, "point_awarded": False,
    }
    assert {t["category"] for t in m._transactions[:2]} == {"leisure"}
    assert m._transactions[0]["_owner_override"] == "Anna"
    assert m.get_questions()["questions_open"] == 1  # only the kiosk is left
    assert m._memory.known_merchants()["the studio"]["category"] == "leisure"


@pytest.mark.asyncio
async def test_answer_booking_reach_is_one_off_and_7th_fires_point() -> None:
    m = _mgr()
    m._memory._data["answered"] = 6
    m._memory._data["answered_by"] = {"user:u1": 6}
    with patch("custom_components.finance_dashboard.manager._questions.dt_util") as du:
        du.now.return_value = NOW
        out = await m.async_answer_question(
            question_id="unknown kiosk", category="leisure", reach="booking", user_id="u1",
            bookings=["|c"])
    assert out["point_awarded"] is True
    m._hass.bus.async_fire.assert_called_once_with(
        "finance_dashboard_points_awarded",
        {"user_id": "u1", "person": None, "points": 1, "answered_total": 7})
    assert m._memory.known_merchants() == {}  # no merchant rule
    assert m._transactions[2]["category"] == "leisure"


@pytest.mark.asyncio
async def test_answer_for_only_these_bookings_leaves_the_older_ones_alone() -> None:
    now = {**_tx("Unknown Kiosk", amount=-35, lid="now"), "_account_key": "k"}
    old = {**_tx("Unknown Kiosk", amount=-20, lid="old"), "_account_key": "k",
           "bookingDate": "2025-10-20"}
    m = _Mgr([now, old])
    m._derive_from_ledger()
    (card,) = m.get_questions()["questions"]
    assert card["count"] == 1 and card["booking_refs"] == ["k|now"]
    with patch("custom_components.finance_dashboard.manager._questions.dt_util") as du:
        du.now.return_value = NOW
        await m.async_answer_question(
            question_id=card["id"], category="leisure", reach="booking",
            bookings=card["booking_refs"])
    assert (now["category"], old["category"]) == ("leisure", "other")
    assert m._memory._data["bookings"] == {"k|now": {"category": "leisure"}}
    assert m._memory.known_merchants() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kw", "code"),
    [({"category": "other"}, "invalid_category"), ({"category": "Bad Cat!"}, "invalid_category"),
     ({"reach": "everything"}, "invalid_reach"), ({"owner": "Mallory"}, "invalid_owner"),
     ({"question_id": ""}, "invalid_id"), ({"question_id": "nope", "reach": "booking",
                                            "bookings": ["|c"]}, "unknown_question"),
     # a booking of another merchant, none at all, not a list of keys
     ({"reach": "booking", "bookings": ["|a"]}, "unknown_question"),
     ({"reach": "booking"}, "invalid_bookings"),
     ({"reach": "booking", "bookings": []}, "invalid_bookings"),
     ({"reach": "booking", "bookings": [{}]}, "invalid_bookings")],
)
async def test_answer_validation(kw, code) -> None:
    args = {"question_id": "unknown kiosk", "category": "food", "reach": "merchant"} | kw
    with pytest.raises(QuestionError) as err:
        await _mgr().async_answer_question(**args)
    assert err.value.code == code


@pytest.mark.asyncio
async def test_views_admin_only() -> None:
    from custom_components.finance_dashboard.api.questions import (
        FinanceDashboardQuestionAnswerView,
        FinanceDashboardQuestionsView,
    )

    def _j(data, status_code=200):
        return SimpleNamespace(_data=data, _status=status_code)

    def _req(admin, body=None):
        req = MagicMock()
        user = SimpleNamespace(is_admin=admin, id="u1")
        req.get.side_effect = lambda k, d=None: user if k == "hass_user" else d
        req.__getitem__.side_effect = lambda k: user
        req.app = {"hass": MagicMock()}
        req.json = AsyncMock(return_value=body)
        return req

    lst, ans = FinanceDashboardQuestionsView(), FinanceDashboardQuestionAnswerView()
    lst.json = ans.json = _j
    assert (await lst.get(_req(False)))._status == 403
    assert (await ans.post(_req(False, {})))._status == 403
    mgr = _mgr()
    target = "custom_components.finance_dashboard.api.questions._get_manager"
    with patch(target, return_value=mgr):
        resp = await lst.get(_req(True))
        assert resp._status == 200 and resp._data["questions_open"] == 2
        assert len(resp._data["questions"][0]["suggested"]) == 3
        resp = await ans.post(_req(True, {"id": "x", "category": "other", "reach": "merchant"}))
        assert resp._status == 400 and resp._data["error"] == "invalid_category"
        resp = await ans.post(_req(True, [1]))
        assert resp._data["error"] == "invalid_body"


def test_forget_merchant_removes_only_that_rule() -> None:
    mem = MerchantMemory(store=FakeStore())
    mem.learn_merchant("rossmann", "health")
    mem.learn_merchant("aldi", "food")
    assert mem.forget_merchant("rossmann") is True
    assert mem.forget_merchant("rossmann") is False
    assert mem.resolve(_tx("Rossmann")) is None
    assert mem.resolve(_tx("Aldi"))["category"] == "food"


def test_booking_answer_with_explicit_account_owner_clears_the_earlier_owner() -> None:
    mem = MerchantMemory(store=FakeStore())
    mem.set_booking_owner("k|L1", "Anna")
    mem.learn_booking("k|L1", "food", "")
    assert mem.booking_rule({"_ledger_id": "L1", "_account_key": "k"}) == {"category": "food"}


# ---------------------------------------------------------------------------
# One question queue: the Start badge counts what the Fragen page shows
# ---------------------------------------------------------------------------


def _candidate(sid: str, annual: float = 120.0) -> dict:
    return {"id": sid, "candidate": True, "status": "active", "annual_cost": annual,
            "creditor": f"Creditor {sid}", "dates": []}


def test_queue_merges_refund_transfer_contract_and_merchant_cards() -> None:
    from custom_components.finance_dashboard.manager._questions import merge_question_queue

    data = {
        "questions": [{"kind": "refund", "id": "r"}, {"kind": "transfer", "id": "t"},
                      {"id": "m1"}, {"id": "m2"}],
        "questions_open": 4, "questions_total": 4, "week_answered": 0,
    }
    out = merge_question_queue(data, [_candidate("c1")], date(2026, 4, 15))
    assert [q["id"] for q in out["questions"]] == ["r", "t", "contract:c1", "m1", "m2"]
    assert out["questions_open"] == 5 and out["questions_total"] == 5


def test_queue_contract_and_merchant_cards_share_the_weekly_quota() -> None:
    from custom_components.finance_dashboard.manager._questions import merge_question_queue

    data = {"questions": [{"kind": "refund", "id": "r"}, *({"id": f"m{i}"} for i in range(10))],
            "questions_total": 11, "week_answered": 8}  # 2 left this week
    out = merge_question_queue(data, [_candidate("c1"), _candidate("c2"), _candidate("c3")],
                               date(2026, 4, 15))
    # refunds sit outside the quota; contract cards fill the two slots first
    assert [q["id"] for q in out["questions"]] == ["r", "contract:c1", "contract:c2"]
    assert out["questions_open"] == 3


def test_queue_without_contracts_keeps_refund_and_merchant_cards() -> None:
    from custom_components.finance_dashboard.manager._questions import merge_question_queue

    data = {"questions": [{"kind": "transfer", "id": "t"}, {"id": "m1"}], "week_answered": 0}
    out = merge_question_queue(data, None, date(2026, 4, 15))
    assert out["questions_open"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("admin", "expected"), [(True, 7), (False, None)])
async def test_home_badge_counts_the_whole_queue_for_admins(admin, expected) -> None:
    from custom_components.finance_dashboard.api import home

    def _get_home(**kw):
        return {"view": kw["view"], "questions_open": 0}

    mgr = SimpleNamespace(resolve_person=lambda u: None, get_home=_get_home, demo_mode=False)
    queue = AsyncMock(return_value={"questions_open": 7})
    view = home.FinanceDashboardHomeView()
    view.json = lambda data, status_code=200: SimpleNamespace(_data=data, _status=status_code)
    req = MagicMock()
    user = SimpleNamespace(id="u1", is_admin=admin)
    req.get.side_effect = lambda k, d=None: user if k == "hass_user" else d
    req.query = {"horizon": "week", "view": "household"}
    req.app = {"hass": MagicMock()}
    with patch.object(home, "_get_manager", return_value=mgr), \
         patch.object(home, "load_refund_inputs", AsyncMock()), \
         patch("custom_components.finance_dashboard.api.questions.async_question_queue", queue):
        resp = await view.get(req)
    assert resp._status == 200
    # members keep the merchant count: their badge is hidden, the page is admin-only
    assert resp._data["questions_open"] == (expected if admin else 0)
    assert queue.await_count == (1 if admin else 0)


def test_digest_names_the_whole_queue() -> None:
    from custom_components.finance_dashboard import notify

    seen = {}

    def _queue(user_id, contracts):
        seen["contracts"] = contracts
        return {"questions_open": 4}

    mgr = SimpleNamespace(get_question_queue=_queue)
    out = notify._with_question_queue(mgr, {"status": "good", "questions_open": 1}, ["c"])
    assert out == {"status": "good", "questions_open": 4} and seen["contracts"] == ["c"]
    assert notify._with_question_queue(SimpleNamespace(), {"questions_open": 1}, []) == {
        "questions_open": 1}
    assert notify._with_question_queue(mgr, None, []) is None


@pytest.mark.asyncio
async def test_a_booking_without_a_merchant_is_answered_on_its_own() -> None:
    paypal = "PayPal Europe S.a.r.l. et Cie S.C.A"
    one, two = (
        {**_tx(paypal, f"10401234567{n} . , Ihr Einkauf bei", amount=-n, lid=f"id:{n}"),
         "_account_key": "k"}
        for n in (10, 20)
    )
    m = _Mgr([one, two])
    m._derive_from_ledger()
    cards = m.get_questions()["questions"]
    assert [c["id"] for c in cards] == ["booking:k|id:20", "booking:k|id:10"]
    with patch("custom_components.finance_dashboard.manager._questions.dt_util") as du:
        du.now.return_value = NOW
        with pytest.raises(QuestionError) as err:
            await m.async_answer_question(
                question_id=cards[0]["id"], category="leisure", reach="merchant")
        assert err.value.code == "invalid_reach"
        await m.async_answer_question(
            question_id=cards[0]["id"], category="leisure", reach="booking",
            bookings=cards[0]["booking_refs"])
        assert (two["category"], one["category"]) == ("leisure", "other")
        with pytest.raises(QuestionError) as err:  # already answered
            await m.async_answer_question(
                question_id=cards[0]["id"], category="leisure", reach="booking")
        assert err.value.code == "unknown_question"
    assert m._memory.known_merchants() == {}
    assert [c["id"] for c in m.get_questions()["questions"]] == ["booking:k|id:10"]
