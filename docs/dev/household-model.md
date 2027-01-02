# Household model

Read this before touching split logic, month cycles, income or bonus detection.
The split modes below remain the transfer-plan model (`household.py`, `transfer_plan.py`).
Ownership (`ownership.py`, `plan_match.py`) and income cycles (`cycle.py`, `household_summary.py`)
are the Phase 4 building blocks (see `roadmap.md`) that the rest of the product reads.

## Split model

Four modes for cost distribution:
- **Pooled equal** (default, the household spreadsheet's model): shared costs are paid from the
  POOLED net income, the remainder is split equally, and each person then pays their own
  individual fixed costs out of their share. Two persons' pocket money differs *only* by their
  individual costs, and a person with negative net income is carried by the pool.
- **Equal**: shared costs split evenly, each person keeps their own income.
- **Proportional**: shared costs split by net income ratio.
- **Custom**: user sets percentages per person (entry option `custom_ratios` `{person: pct}`, Settings →
  "Aufteilung je Bereich", `PUT /setup/split`: every person, together 100 %). Without a share for every
  person the split pays (none set, or a person renamed since) the model splits equally.

The default and any unknown stored value read as `pooled_equal` (`household.configured_split_model`).
The transfer plan asks each person for their share under the configured model, capped by what they have.

`remainder_mode` is ignored in pooled mode: the remainder is already split equally there, and
applying it again would flatten exactly the individual-cost differences the model preserves.

Additional: remainder split ("no split" or "equal distribution"); optional category-level override
of the split: entry option `category_overrides` `{life_area: {person: pct}}` (Settings → "Aufteilung je
Bereich", `PUT /setup/split`). It applies to the ratio models (equal / proportional / custom) and only to
the areas it names; `pooled_equal` pays shared costs from the pool and ignores it. The plan path passes
the month's shared positions as cost items (`model_from_plan`), so a shared credit nets inside its area.
Only the persons the split pays may be named (the plan's persons, or without a plan the configured and
account persons); a stored row whose members' shares miss 100 % (it names a renamed person) is not
applied, the model's ratios decide that area, so no part of its cost goes to no one.

One helper reads the plan's split for every view: `household.split_model` / `plan_split` (pocket money:
Start's person budget, the plan wizard's result, the year bar) and `shared_share` (a person's part of
the shared spending: year view, review, a person's savings-rate goal).

## Account owner sets and who owns an expense (`ownership.py`)

An account has exactly one owner set: `{person}`, `{person, household}`, `{household}` or none yet
("open"). No other combination exists (two persons on one account is not allowed), so "not household"
always means the one person. Stored backward-compatibly: `type` (`personal`/`shared`), `person` and the
boolean `household_use` (only with a person; old configs lack it = `False`, same meaning as before).
`ownership.account_kind` reads it, `apply_owner_set` writes it and rejects other combinations. Changing
an owner set re-derives the stored bookings (`async_apply_owner_change`, ledger replay, no bank call);
corrections and rules live in the merchant memory and stay.

**Card signal (`{household}` accounts only).** A joint account can be used with each person's own card. The
account may carry `card_owners` (`{last 4 digits: person}`, user-owned like `household_use`, survives re-link).
The derive step stamps `_card_person` when a booking's card fields or remittance text carry a mapped suffix
(`ownership.card_suffixes`, needs a marker such as `*`, `xxxx`, `Karte`; parsed locally, never sent anywhere).
Resolution on `{H}`: correction > contract > series > merchant rule > plan > card (person, source `card`,
confidence 80, only outside the household categories) > household. Other owner sets ignore the mapping.

One resolver, `ownership.resolve_owner_detail(tx, position, correction) -> (owner, source, confidence)`;
`plan_match.resolve_owner` returns its first element and `Classifier.classify_detail` adds it to the
classification, so `figures` and `home.py` can never disagree. The chain:

| source | confidence | applies on |
|---|---|---|
| `correction` (this booking) | 100 | every account |
| `contract` (owner the user set on the contract it belongs to, stamped as `_contract_owner`) | 97 | every account |
| `series` (a recurring series decided once: the user's correction of the whole series) | 95 | every account |
| `merchant_rule` ("für alle von X merken") | 95 | every account |
| `plan` (matched plan position's owner) | 90 | every account |
| `series` (an old decision, see below) | 85 | `{P,H}` only |
| `category` (household categories; default housing_cold, housing_warm, groceries; configurable) | 70 | `{P,H}` only |
| `ai` (shared/personal tendency of the merchant) | 60 | `{P,H}` only |
| `account` default | 100 on `{P}`/`{H}`, 50 = the person on `{P,H}`, 0 = open | - |

A confidence of 85 or more counts as done without asking. The derive step stamps the inputs on each
booking (`_account_household_use`, `_owner_override` + `_owner_scope` booking|merchant,
`_series_owner`, `_series_owner_old`, `_ai_tendency`, `_household_categories`); the plan position is matched at read time.

A series decision covers the bookings it was made for plus those the contract detection puts in that
series (`remember_contract_categories` keeps the booking -> series map); another purchase at the same payee
is not part of it. It is narrower than a merchant rule and outranks it, so a merchant owner answered later
("für alle von X merken", a question, the review's merchant group) drops the decisions covering the
bookings it was given for (`forget_series_decisions`). Confirming a series in the review with the owner that
the plan, the account, a card or a rule already gives stores no decision (`_review_owner_settled`): it
would otherwise stand in the way of a later change there. The review used to store one for every series it
confirmed; a stored decision without the `explicit` mark may be one of those and keeps the rank it had
(`_series_owner_old`). The review's merchant group speaks for the bookings it shows, not for a recurring
series listed on its own: that series' contract keeps its owner, and an owner confirmed for it is stored as a
decision before the merchant rule is set (`_review_pin_series`).

A contract's owner is the one set in its sheet, else the chain's owner of its newest payment
(`contracts._owner_of`). The sheet's owner goes back to every booking of the contract
(`labels.contract_owners`, applied like the contract's category). The later explicit answer wins: a
merchant rule or series decision saved afterwards (owner chip, questions, review) also sets, or with
"Automatisch" clears, the owner of the contracts it reaches (`contracts.answer_contract_owner`); a
contract without an owner of its own stays automatic. A contract on a `{P,H}` account that
only the AI calls shared shows as shared to that person and admins (`owner_private`, `contracts.visible_to`).

Settlement (`household_settle.settlement_balances`): from the counted, netted bookings, personal spend
paid from a `{H}` account is owed to the household by that person; household spend paid from a `{P}` or
`{P,H}` account is owed by the household to the payer. `net` > 0: the person owes the household.
A refund that lands on another account than the bill it repays is settled by cash position
(`counted.refund_flows`): the bill counts in full where it was paid and the refund is taken off where it
arrived, for the bill's owner and on the bill's day; on one account the two cancel out. Passing such a
refund on by own-account transfer is not counted, as for any other repayment.

Which bill a refund repays (`refund_matcher.py`): an amount that equals an open medical bill to the cent is
applied without a question when a health fund pays it or the text says it settles bills; of several equal
bills the one booked around the cited day is taken. Partial amounts, ambiguous sums and general insurers
without such a text are asked. A confirmed insurer/payee pair is not asked about again (derived from the
stored answers, local, no AI); "no refund" applies to that one booking only.

## Year, review and settlement

The year view (`year_view.py`) and the review (`review.py`) add no counting of their own: every figure is
`household_summary.figures` inside a cycle from `windows_of_year`, owners from `Classifier.classify_detail`.
The windows are the household's consecutive cycles: before the first known salary the calendar months
stand in, the month holding that salary ending the day before it; each cycle goes by exactly one month
(`month_of_window`: the first 15th inside it, else its middle). A payday pushed past the 15th by a weekend
must not leave a month empty: a cycle that would skip the month before it goes by that month when it starts in
it, and of two cycles of the same month the later one goes by the free month after when it ends in it; only when
neither applies are they merged,
and any span longer than 35 days (merged, or stretched by an overdue salary) gets the plan budget scaled to its
length (`budget` per average month). So no day is counted twice and no cycle is lost when payday drifts across the 15th. A cycle before the first booking is
`before_history`, one after today `future`, a month already over that no cycle goes by (merged into its
neighbour) `merged`; the summary, plan against actual and the review name a cycle by the same month
(`month_of_cycle`), and the sequence is built from a fixed origin with a year of look-ahead, so a cycle at
the turn of the year goes by the same month in both years' views; the prior-year comparison needs every counted account to reach back
to the prior-year window start, else the whole `vs_last_year` block and every `delta_prev` are omitted. The
benchmark's actual side (`actual_year`) averages only finished cycles every counted account already
reaches, so a bank linked later does not pull the monthly averages down. In the
household view only the shared bucket carries categories and outliers; persons appear as totals. A plan
position may be marked `suspended` (paused on purpose): the review's plan check then does not expect a booking.
`settlement_balances` is shown per household cycle and in the review report.

## Income cycle (`cycle.py`, used by every view)

No view uses the calendar month; home, household summary, monthly summary (and with it the sensors
and budget events) and plan vs actual use the income cycle from
`household_summary.cycle_windows`. Asked for a month, they mean the cycle the year view gives that
month (`window_of_month` over `windows_of_year`); the payload's `period` says which days that is.

- **Person**: from one salary to the next. Candidates are credits in an income category that are
  no refund and no own-account transfer. Per payer, amounts that come back in another month form
  a level (the level carrying the most money, so a yearly bonus does not replace the salary);
  credits within +-20 % of the payer's neighbouring credits are salary events, a higher one only on
  payday (at least 25 days after the last one). A one-off credit from anyone else moves nothing.
  Payers below 80 % of the top level are not salaries. Bookings within the +-5-day tolerance of
  each other are one salary event (the earliest marks the start). Only when nothing recurs yet does
  the largest credit stand in. Without any income: confirmed payday, else calendar month. If the
  next salary is overdue the cycle runs on until it arrives. A new employer counts from its second
  salary on.
- **Household**: the highest income of all persons sets the start, unless another person's salary
  falls within the 7 days *before* it (1-7 days; 8 does not count, same day does not move it) -
  then that earlier salary is the start and that person is the "anchor". The rule and "ab Gehalt X"
  are shown only behind the info button of the cycle card.
- Pots (`pots.py`) accrue `cycle_budget / days_in_cycle` per day inside this cycle; unspent days
  carry forward, nothing crosses the cycle boundary. Status uses the +-10 % rule. A carry-over the user
  drops ("Verwerfen") stays dropped for the rest of the cycle.
- The automatic "Taschengeld" pot (`auto: "remainder"`, no categories of its own) takes its owner's
  spending that nothing else covers: no other pot of theirs (reserves included) takes the booking, it
  pays none of their own plan positions and its category is none of those positions' ("other" aside).
  `home.mark_remainder` decides it once per booking; the pot row keeps `category_keys: []`.

## Bonus detection (planned)

The +-5-day salary tolerance is built (see "Income cycle" above); bonus handling is not:

- Income >= 15% above the 3-month average triggers an HA notification for confirmation
  (threshold configurable). A confirmed bonus goes to pocket money, not into the monthly
  balance/split calculation.

## Privacy

Default display is aggregates only. Individual transactions are HA-admin only.
