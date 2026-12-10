"""The indexed derive hot paths give exactly what the old full scans gave.

Transfer pairing and chains (#54, #62), the categorizer (#57), plan-position
matching (#55), the PayPal mirror (#63) and the memoised transfer questions
(#60). Each runs seeded synthetic ledgers through the frozen copies in
``tests/legacy_derive.py`` and through the live code; the results must be equal.
"""

from __future__ import annotations

import random
from datetime import date, timedelta
from itertools import pairwise

from custom_components.finance_dashboard import counted as counted_mod
from custom_components.finance_dashboard import transfer_detector as td
from custom_components.finance_dashboard.budget_plan import BudgetPlan, CostPosition
from custom_components.finance_dashboard.categorizer import (
    EXTRA_RULES,
    PRIORITY_RULES,
    TransactionCategorizer,
)
from custom_components.finance_dashboard.const import CATEGORIZATION_RULES
from custom_components.finance_dashboard.household_summary import Classifier
from custom_components.finance_dashboard.manager._questions import QuestionsMixin
from custom_components.finance_dashboard.ownership import resolve_owner_detail
from custom_components.finance_dashboard.plan_match import (
    ActivePositions,
    best_position,
    position_tokens,
)
from tests import legacy_derive as legacy

START = date(2022, 1, 1)
SEEDS = range(12)

ACCOUNTS = [
    {"id": "giro", "type": "personal", "person": "Anna", "name": "Girokonto",
     "institution": "Bank A", "iban": "DE00111"},
    {"id": "save", "type": "personal", "person": "Anna", "name": "Tagesgeld",
     "institution": "Bank B", "iban": "DE00222"},
    {"id": "joint", "type": "shared", "person": "", "name": "Haushaltskonto",
     "institution": "Bank C", "iban": "DE00333"},
    {"id": "pp", "type": "personal", "person": "Anna", "name": "Konto", "institution": "PayPal"},
    {"id": "card", "type": "personal", "person": "Max", "name": "Kreditkarte",
     "institution": "Bank D"},
]
_IDS = [a["id"] for a in ACCOUNTS]
_NAMES = {a["id"]: a["name"] for a in ACCOUNTS}
_IBANS = {a["id"]: a.get("iban") for a in ACCOUNTS}
AMOUNTS = [500.0, 500.0, 39.9, 40.1, 120.0, 9.99, 1000.0, 25.0, 25.3, 75.5]
MERCHANTS = ["Edeka", "Shop GmbH", "Oma Erna", "Stadtwerke", "Netflix", "", "Elektromarkt"]


class _Seq:
    def __init__(self) -> None:
        self.n = 0

    def next(self) -> int:
        self.n += 1
        return self.n


def _row(rng, seq, account, amount, day, **extra):
    n = seq.next()
    row = {
        "transactionAmount": {"amount": str(round(amount, 2)), "currency": "EUR"},
        "_account_id": account,
        "_account_name": _NAMES.get(account, ""),
        "_status": "pending" if rng.random() < 0.03 else "booked",
        "category": "transfers" if rng.random() < 0.15 else "other",
        "remittanceInformationUnstructured": "",
    }
    if rng.random() < 0.7:
        row["_ledger_id"] = f"id:{n}"
        row["_account_key"] = f"key-{account}"
    else:
        row["transactionId"] = f"t{n}"
    roll = rng.random()
    if day is None or roll < 0.02:
        pass  # no date at all
    elif roll < 0.1:
        row["valueDate"] = day.isoformat()
    elif roll < 0.15:
        row["transactionDate"] = day.isoformat()
    else:
        row["bookingDate"] = day.isoformat()
    row.update(extra)
    return row


def _evidence(rng, out_acc, in_acc):
    """Some way the two legs name each other, or nothing at all."""
    roll = rng.random()
    if roll < 0.2:
        return {"creditorName": _NAMES[in_acc]}, {"debtorName": _NAMES[out_acc]}
    if roll < 0.35 and _IBANS.get(in_acc):
        return {"creditorAccount": {"iban": _IBANS[in_acc]}}, {}
    if roll < 0.5:
        return {"remittanceInformationUnstructured": f"Umbuchung {_NAMES[in_acc]}"}, {}
    if roll < 0.6:
        return {"category": "transfers"}, {"category": "transfers"}
    name = rng.choice(MERCHANTS)
    return {"creditorName": name}, {"debtorName": rng.choice(MERCHANTS)}


def _ledger(seed: int, size: int = 260) -> list[dict]:
    """Transfers, multi-hop cascades, equal parallel amounts and noise."""
    rng = random.Random(seed)
    seq = _Seq()
    txs: list[dict] = []
    for _ in range(size):
        day = START + timedelta(days=rng.randrange(0, 400))
        amount = rng.choice(AMOUNTS)
        kind = rng.random()
        if kind < 0.45:  # one hop, maybe a fee off, maybe a few days apart
            out_acc, in_acc = rng.sample(_IDS, 2)
            out_extra, in_extra = _evidence(rng, out_acc, in_acc)
            fee = rng.choice([0.0, 0.0, 0.2, 0.5, 0.6])
            txs.append(_row(rng, seq, out_acc, -amount, day, **out_extra))
            in_day = day + timedelta(days=rng.randrange(-1, 5))
            txs.append(_row(rng, seq, in_acc, amount - fee, in_day, **in_extra))
        elif kind < 0.65:  # cascade A -> B -> C (-> D)
            hops = rng.sample(_IDS, rng.choice([3, 3, 4]))
            for a, b in pairwise(hops):
                out_extra, in_extra = _evidence(rng, a, b)
                txs.append(_row(rng, seq, a, -amount, day, **out_extra))
                day = day + timedelta(days=rng.randrange(0, 3))
                txs.append(_row(rng, seq, b, amount, day, **in_extra))
        else:  # noise of the same amounts
            acc = rng.choice(_IDS)
            sign = rng.choice([-1, 1])
            party = "creditorName" if sign < 0 else "debtorName"
            txs.append(_row(rng, seq, acc, sign * amount, day, **{party: rng.choice(MERCHANTS)}))
    if seed % 3 == 0:
        rng.shuffle(txs)  # any order, not only newest first
    else:
        txs.sort(key=lambda t: str(t.get("bookingDate") or ""), reverse=True)
    return txs


def _booked(txs):
    return [t for t in txs if t.get("_status") == "booked"]


def _decisions(seed, txs):
    """Random stored answers for some of the open questions."""
    rng = random.Random(seed + 1000)
    cfg = td._merge_config(None)
    _pairs, open_ = legacy.find_transfer_pairs(_booked(txs), ACCOUNTS, cfg)
    by_id = {td._txn_id(t): t for t in _booked(txs)}
    out = {}
    for pair in open_:
        if rng.random() < 0.5:
            ids = [by_id[pair.outgoing_txn_id], by_id[pair.incoming_txn_id]]
            out[td.stable_chain_id(ids)] = rng.random() < 0.6
    return out


# ---------------------------------------------------------------------------
# #54 / #62 transfer pairs and chains
# ---------------------------------------------------------------------------


def test_transfer_pairs_and_chains_match_the_full_scan():
    multi_hop = with_questions = 0
    for seed in SEEDS:
        txs = _ledger(seed)
        booked = _booked(txs)
        cfg = td._merge_config(None)
        for overrides in (None, _decisions(seed, txs)):
            pairs, open_ = td._find_transfer_pairs(booked, ACCOUNTS, cfg, overrides)
            old_pairs, old_open = legacy.find_transfer_pairs(booked, ACCOUNTS, cfg, overrides)
            assert pairs == old_pairs, seed
            assert open_ == old_open, seed
            chains = td._resolve_chains(pairs, booked)
            assert chains == legacy.resolve_chains(old_pairs, booked), seed
            multi_hop += sum(len(c.pairs) > 1 for c in chains)
            with_questions += bool(open_)
    # the fixtures do exercise cascades and open questions
    assert multi_hop > 0 and with_questions > 0


def test_chain_walk_matches_on_dense_parallel_pairs():
    """Many equal amounts within days of each other: first-in-order must still win."""
    for seed in SEEDS:
        rng = random.Random(seed)
        txs: dict[str, dict] = {}
        pairs = []
        for n in range(300):
            out_id, in_id = f"o{n}", f"i{n}"
            out_acc, in_acc = rng.sample(_IDS, 2)
            day = START + timedelta(days=rng.randrange(0, 20))
            in_day = day + timedelta(days=rng.randrange(0, 4))
            if rng.random() > 0.03:
                txs[out_id] = {"transactionId": out_id, "_account_id": out_acc,
                               "bookingDate": day.isoformat()}
            if rng.random() > 0.03:
                txs[in_id] = {"transactionId": in_id, "_account_id": in_acc,
                              "valueDate": in_day.isoformat()}
            pairs.append(td.TransferPair(
                outgoing_txn_id=out_id, incoming_txn_id=in_id,
                outgoing_account_id=out_acc, incoming_account_id=in_acc,
                amount=rng.choice([100.0, 100.3, 100.6, 250.0]),
                confidence=rng.choice([0.6, 0.7, 0.9]), date_delta_days=0,
            ))
        rows = list(txs.values())
        chains = td._resolve_chains(pairs, rows)
        assert chains == legacy.resolve_chains(pairs, rows), seed
        assert max(len(c.pairs) for c in chains) > 2


def test_detect_and_questions_unchanged_end_to_end():
    for seed in SEEDS:
        txs = _ledger(seed)
        overrides = _decisions(seed, txs)
        chains, refunds = td.detect_transfer_chains(txs, ACCOUNTS, overrides=overrides)
        booked = _booked(txs)
        old_pairs, old_open = legacy.find_transfer_pairs(
            booked, ACCOUNTS, td._merge_config(None), overrides
        )
        assert chains == legacy.resolve_chains(old_pairs, booked)
        cards = td.transfer_questions(txs, ACCOUNTS, overrides)
        assert [(td._txn_id(c["out"]), td._txn_id(c["in"]), c["confidence"]) for c in cards] == [
            (p.outgoing_txn_id, p.incoming_txn_id, p.confidence) for p in old_open
        ]
        assert refunds == td._detect_refunds(booked, td._merge_config(None))


# ---------------------------------------------------------------------------
# #57 categorizer
# ---------------------------------------------------------------------------


def _texts(seed: int) -> list[str]:
    """Every keyword alone, glued into words, cased and combined."""
    rng = random.Random(seed)
    keywords = [k for kws in CATEGORIZATION_RULES.values() for k in kws]
    keywords += [k for kws in EXTRA_RULES.values() for k in kws]
    keywords += [k for _c, kws in PRIORITY_RULES for k in kws]
    keywords += ["wero", "dauerauftrag", "gehalt", "zinsen", "erstattung", "gutschrift"]
    keywords += ["umbuchung", "übertrag", "transfer", "sepa credit transfer", "krankengeld"]
    keywords += ["vivaldi", "brewery", "iserlohn", "kreditkartenumsatz", "ferienwohnung"]
    out = []
    for kw in keywords:
        out += [kw, kw.upper(), f"x{kw}", f"{kw}x", f"Ihr Einkauf {kw}.", f"{kw}-123", f" {kw} "]
    for _ in range(400):
        out.append(" ".join(rng.sample(keywords, rng.choice([1, 2, 3]))))
        out.append("".join(rng.sample(keywords, 2)))
    out += ["", "   ", "Huber Bahnhofstraße 3", "gezahlt", "Leasing", "ÄÖÜ ß straße"]
    return out


def test_categorizer_matches_the_keyword_by_keyword_scan():
    custom = {"groceries": ["naschmarkt", "ab"], "hobby": ["modellbau", "rc", "  "]}
    for seed in range(3):
        rng = random.Random(seed)
        for categorizer in (TransactionCategorizer(), TransactionCategorizer(custom_rules=custom)):
            if seed == 2:
                categorizer.update_rules("leisure", ["kletterhalle", "spa"])
            for text in _texts(seed):
                amount = rng.choice([-12.5, 12.5, 0.0])
                field = rng.choice(
                    ["remittanceInformationUnstructured", "creditorName", "debtorName"]
                )
                tx = {"transactionAmount": {"amount": str(amount)}, field: text}
                if rng.random() < 0.1:
                    tx["creditorName"] = "PayPal Europe S.a.r.l. et Cie S.C.A"
                    tx["remittanceInformationUnstructured"] = f"PP.1.PP . {text}, Ihr Einkauf"
                assert categorizer._by_keywords(tx) == legacy.by_keywords(categorizer, tx), tx


# ---------------------------------------------------------------------------
# #55 plan-position matching
# ---------------------------------------------------------------------------

_POSITION_NAMES = [
    "Handy Anna", "Strom Abschlag", "Abschlag", "Netflix Abo", "Kfz Versicherung Auto",
    "Miete Wohnung", "Versicherung Haftpflicht", "Spotify Familie", "Kosten", "Max Fitness",
    "Rundfunkbeitrag", "Stadtwerke Strom Gas",
]


def _plan(seed: int) -> BudgetPlan:
    rng = random.Random(seed)
    positions = []
    for n, name in enumerate(_POSITION_NAMES * 2):
        start = rng.choice([None, "2022-03", "2022-09"])
        end = rng.choice([None, None, "2022-06", "2023-01"])
        positions.append(CostPosition(
            id=f"p{n}", name=name, owner=rng.choice(["Anna", "Max", "shared"]),
            amount=10.0, category="housing", valid_from=start, valid_until=end,
        ))
    return BudgetPlan(persons=["Anna", "Max"], positions=positions)


def _plan_txs(seed: int) -> list[dict]:
    rng = random.Random(seed)
    words = [w for n in _POSITION_NAMES for w in n.lower().split()] + ["rewe", "abo", "anna"]
    out = []
    for n in range(300):
        day = START + timedelta(days=rng.randrange(0, 420))
        out.append({
            "transactionId": f"t{n}",
            "bookingDate": day.isoformat(),
            "transactionAmount": {"amount": "-20.00"},
            "creditorName": " ".join(rng.sample(words, rng.choice([0, 1, 2]))).title(),
            "remittanceInformationUnstructured": " ".join(rng.sample(words, rng.choice([0, 1, 3]))),
            "_account_type": rng.choice(["shared", "personal"]),
            "_account_person": rng.choice(["Anna", "Max", ""]),
            "category": "housing",
        })
    return out


def test_best_position_matches_the_uncached_tokens():
    for seed in range(4):
        plan = _plan(seed)
        active = ActivePositions(plan)
        for persons in (None, [], ["Anna", "Max"], ["anna"]):
            for name in _POSITION_NAMES:
                assert position_tokens(name, persons) == legacy.position_tokens(name, persons)
            for tx in _plan_txs(seed):
                day = date.fromisoformat(tx["bookingDate"])
                positions = active.at(day.month, day.year)
                assert positions == plan.active_positions(day.month, day.year)
                assert best_position(tx, positions, persons) is legacy.best_position(
                    tx, plan.active_positions(day.month, day.year), persons
                )


def test_classifier_matches_the_uncached_chain():
    for seed in range(4):
        plan = _plan(seed)
        clf = Classifier(plan, [], None, ["Anna", "Max"])
        for tx in _plan_txs(seed):
            on = date.fromisoformat(tx["bookingDate"])
            active = plan.active_positions(on.month, on.year)
            pos = legacy.best_position(tx, active, ["Anna", "Max"])
            owner, _fixed, source, confidence = clf.classify_detail(tx, on)
            assert (owner, source, confidence) == resolve_owner_detail(tx, pos, None)


def test_classifier_follows_a_replaced_plan():
    first, second = _plan(1), BudgetPlan(persons=["Anna", "Max"])
    clf = Classifier(first, [], None, ["Anna", "Max"])
    tx = {"bookingDate": "2022-05-03", "creditorName": "Netflix Abo", "_account_type": "shared",
          "transactionAmount": {"amount": "-9.99"}}
    on = date(2022, 5, 3)
    people = ["Anna", "Max"]
    before = Classifier(first, [], None, people).classify_detail(tx, on)
    assert clf.classify_detail(tx, on) == before
    clf.plan = second
    after = Classifier(second, [], None, people).classify_detail(tx, on)
    assert clf.classify_detail(tx, on) == after


# ---------------------------------------------------------------------------
# #63 PayPal mirror
# ---------------------------------------------------------------------------


def _paypal_ledger(seed: int) -> list[dict]:
    rng = random.Random(seed)
    seq = _Seq()
    out = []
    amounts = [9.99, 9.99, 4.99, 25.0, 100.0]
    for _ in range(400):
        day = START + timedelta(days=rng.randrange(0, 60))
        amount = rng.choice(amounts)
        roll = rng.random()
        if roll < 0.35:  # bank debit to PayPal
            remit = rng.choice(["PP.1.PP . Shop", "PP.2.PP . Edeka", "PayPal Pay Later Rate", ""])
            out.append(_row(rng, seq, rng.choice(["giro", "joint"]), -amount, day,
                            creditorName="PayPal Europe S.a r.l.",
                            remittanceInformationUnstructured=remit))
        elif roll < 0.7:  # PayPal purchase line
            out.append(_row(rng, seq, "pp", -amount, day + timedelta(days=rng.randrange(-6, 7)),
                            creditorName=rng.choice(["Shop", "Edeka", "Other Ltd", ""]),
                            category="other"))
        elif roll < 0.9:  # PayPal funding credit (or a refund, which is none)
            out.append(_row(rng, seq, "pp", amount, day + timedelta(days=rng.randrange(-6, 7)),
                            debtorName="Bank Einzug",
                            category=rng.choice(["other", "income_refund", "groceries"])))
        else:
            out.append(_row(rng, seq, "giro", -amount, day, creditorName="Edeka"))
    for row in out:
        row["category"] = "other" if row["category"] == "transfers" else row["category"]
    return out


def test_paypal_mirror_matches_the_full_scan():
    matched = 0
    for seed in SEEDS:
        txs = _paypal_ledger(seed)
        booked = [t for t in txs if t.get("_status", "booked") == "booked"]
        pp_ids = counted_mod.paypal_account_ids(ACCOUNTS)
        new = counted_mod._paypal_movement(booked, pp_ids)
        assert new == legacy.paypal_movement(booked, pp_ids), seed
        matched += sum(r == counted_mod.MOVEMENT_PAYPAL for r in new.values())
        assert counted_mod._paypal_movement(booked, set()) == {}
    assert matched > 0


# ---------------------------------------------------------------------------
# #60 transfer questions memo
# ---------------------------------------------------------------------------


class _QMgr(QuestionsMixin):
    def __init__(self, txs):
        self._transactions = txs
        self._accounts = [dict(a) for a in ACCOUNTS]
        self._transfer_overrides = {}
        self._demo_mode = False
        self._derive_version = 1


def test_transfer_questions_are_memoised_per_data_version(monkeypatch):
    import custom_components.finance_dashboard.manager._questions as q

    calls = []
    real = q.transfer_questions

    def counting(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(q, "transfer_questions", counting)
    mgr = _QMgr(_ledger(4))
    first = mgr.get_transfer_questions()
    assert first and mgr.get_transfer_questions() == first and len(calls) == 1
    first[0]["out"]["amount"] = 0  # a caller's change never reaches the cache
    assert mgr.get_transfer_questions()[0]["out"]["amount"] != 0
    assert len(calls) == 1

    def fresh():
        return QuestionsMixin._build_transfer_questions(mgr)

    # each input of the search invalidates the memo
    mgr._transfer_overrides[first[0]["id"].removeprefix("transfer:")] = False
    assert mgr.get_transfer_questions() == fresh() and len(calls) == 3
    moved = mgr._transactions[0]  # a contract category moved it
    moved["category"] = "other" if moved.get("category") == "transfers" else "transfers"
    mgr._contract_cat_rev = 1  # what remember_contract_categories does with an in-place change
    assert mgr.get_transfer_questions() == fresh() and len(calls) == 5
    mgr._accounts[0]["name"] = "Neues Konto"
    assert mgr.get_transfer_questions() == fresh() and len(calls) == 7
    mgr._derive_version += 1
    mgr.get_transfer_questions()
    assert len(calls) == 8
    mgr._transactions = list(mgr._transactions)
    mgr.get_transfer_questions()
    assert len(calls) == 9


def test_demo_mode_asks_no_transfer_question():
    mgr = _QMgr(_ledger(4))
    mgr._demo_mode = True
    assert mgr.get_transfer_questions() == []


def test_settled_pair_leaves_the_memoised_list():
    out = {"transactionId": "o", "_account_id": "giro", "bookingDate": "2026-04-03",
           "transactionAmount": {"amount": "-49.99"}, "creditorName": "Elektromarkt",
           "_status": "booked", "category": "other"}
    into = {"transactionId": "i", "_account_id": "save", "bookingDate": "2026-04-03",
            "transactionAmount": {"amount": "49.99"}, "debtorName": "Oma Erna",
            "_status": "booked", "category": "other"}
    mgr = _QMgr([out, into])
    card = mgr.get_transfer_questions()[0]
    mgr._transfer_overrides[card["id"].removeprefix("transfer:")] = True
    assert mgr.get_transfer_questions() == []

