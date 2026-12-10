# Contracts, series, reserves, pot coverage (Phase 4d) - handoff

Modules: `recurring.py` (`detect_series`), `contracts.py`, `pots.py` (`pot_coverage`, `Pot.account_key`), `api/contracts.py`.
Everything is cache-only; no bank call is added.

## Series (`recurring.detect_series(transactions, today=, amount_tolerance=0.20, date_tolerance_days=5, overrides=)`)
Intervals: weekly (>=4 payments), monthly, quarterly, half_yearly, yearly (>=2). Amounts in bank sign.
Payees are grouped by `text_norm.canonical_name` (encoding repaired, umlauts/accents, punctuation and legal forms removed), so
a bank changing "S.à r.l." to "S.Ã  r.l." or dropping "GmbH" does not split a series. Id (`resolve_series_id`): the stored
alias of the group (`ContractStore.aliases`, key `<canonical>|out|in`, names only), else a stored contract id of one of its
spellings, else `sha1(first-seen normalized name|direction)` - identical to the pre-alias id, so stored contracts never move.
Callers persist newly learned aliases with `ContractStore.async_save_if_changed()`.
One payee, several series (#108, `_series_parts`): a payee group is split by contract reference
(`contract_reference`: a number after a keyword such as Darlehen, Vertrag, Kd-Nr, Mandat, Police, Mitglieds-Nr - never a bare
order number) when two or more references each recur and run in parallel; a reference that only changes once is a successor.
Only when the whole group is no series, it is searched for amount bands (+-5 % around its most frequent amounts); a band counts only with >= 3
payments each within the date tolerance of the predicted date, finite instalments ("Teil 1/3", "Rate 2 von 6") never form
a band, and a band that continues where another stopped is joined (price step), so a real price step is never split. The part with the earliest payment keeps the payee id;
other parts get `sha1(name tag)`. Each part remembers its id under `alias_keys`: the payee key (earliest part), a
name-independent hashed reference key and a hashed band key - never a number or an amount in clear.
Price steps are allowed (one, or several when every price but the latest was paid at least three times), and with >= 4
payments one single outlier (a doubled instalment); anything noisier is rejected.
Two contracts with one payee: a payee paid from several accounts is split by account (tag `@<account hash>`), same-day bookings
(>= 3 days and at least half of all days) by account, amount or their order within the day (`=<n>`), only when at least two
regular parts run in parallel (two payments of each inside the time both cover). The old series keeps its tag and id
(`_adopt`); a newborn part never takes the payee id.
Pauses (#114): weekly and monthly series may skip whole periods (gaps of 2-4 periods) as long as at most a third of the
gaps are pauses; quarterly and longer gaps stay strict. Last resort after the bands (`_broken_series`): a history with longer
gaps (moved debit day, long break, import that ends before the live data) stays one series with all its payments when runs
of >= 3 strictly regular payments hold two thirds of them (at least 5). A contract the user confirmed or edited
(`confirmed_ids`) is listed even when that fails (`_relaxed_part`: +-20 days, amounts within 0.5-2x of the median, no more
payments than the rhythm allows; the user's interval when none fits); reference or amount parts of a split payee are not
rescued. Fields: `id`, `alias_key`, `alias_keys`,
`interval`, `next_expected`, `expected_amount`/`plan_amount`, `plan_mode` (`auto` default: the new price after a price step -
two payments at it, or one after a steady price that is below 1.8x - else the median since the latest price, over the last 12
payments, so a single catch-up never moves the plan; explicit `highest` / `average` / `last` / `median` / `fixed`), `annual_cost` (always the full rhythm, pauses ignored),
`pauses` (skipped periods), `pauses_recent` (within the last 12 periods), `pause_pattern` (>= 3 recent; the question whether
to project with the pause rate belongs to the review flow #117), `pending_since` (#115: a pending debit of the payee at
most 14 days old, on the expected next date (+- a quarter period, at least the date tolerance) and within the amount tolerance
of the plan counts as the next payment; with several series per payee it goes to the one with its contract reference, else
the closest amount (a tie proves nothing) -
it moves `last_seen`, `next_expected` and the status, never the amounts; callers add `household_summary.pending_debits`
to the counted transactions), `status` (`active` / `missing` > date tolerance overdue / `ended` > 2 periods overdue, at most half a year: `recurring.ended_after_days`),
`price_change {previous,last,change_pct,increase,date}` (a single payment >= 1.8x the steady price, `is_catch_up`, raises no
price notice and no Start hint until it is paid twice (`questions.price_rise_open`), and no special termination until it is
paid twice or answered "neuer Preis"), `streams`, `category`, `account_key`, `account_type`, `account_person`.
Confidence (#129, `series_confidence.score_series`): every series carries `confidence {score 0-100, reasons[]}` and
`candidate` (score < 50). Signals: contract reference / direct-debit marker (+), card-payment marker (-), contract keywords
(Abo, Beitrag, Miete, Abschlag ...) (+), stable amount or one price step (+) vs varying (-), >= 4 payments (+) vs only 2 for
weekly/monthly (-), day-of-month regularity on a 31-day circle, contract areas (+: housing_cold, housing_warm, media, finance; health with an insurance word) vs everyday ones (groceries, leisure; health otherwise,
shopping) (-). Reasons are codes, never amounts or names. Review (#130): `Contract.review` = `contract` (confirmed, never a
candidate again) or `not_contract` (the series is dropped from `build_contracts` for good); any stored contract fields
also end the candidate status. The contracts page lists candidates for admins under "Prüfen" with the reason codes as a
tooltip; `PUT /contracts/{id}` with `{"review": "not_contract"}` answers `{"id", "dismissed": true}`; `{"review": null}`
restores. `GET /contracts?include=dismissed` (admin) adds `dismissed`: those series as `contracts.dismissed_view`
(id, name, interval, monthly amount; no payment history), listed under "Ausgeblendete anzeigen" for restoring (#158). Own names (#109): a series to an
own account holder's name is dropped as a transfer, unless its text carries a contract word or number and the amount is
stable (`series_confidence.own_name_contract`) - then it is a candidate with the first reason `own_name`. Candidates are left out of reserves, plan prefill, notice
events and the contracts page list/totals; non-admin views carry `candidate` too.
Start's costs still to come are read from this view (`home._upcoming_contracts`): running contracts of every interval,
due up to 5 days ago counts as due today, nothing after a cancellation's end, no weekly habit. `detect_recurring` (monthly
patterns) only stands in when the view fails, without patterns not seen for 45 days (`recurring.pattern_alive`). `recurring.add_months` is a public helper.

## Contract model (`contracts.Contract`, stored in `.storage/finance_dashboard_contracts`)
Fields (all optional, `null` = prefilled default): `start`, `min_term_months`, `renewal_months`, `notice_value`,
`notice_unit` (days/weeks/months), `notice_reference` (`end_of_term`/`end_of_month`), `owner`, `category`,
`plan_position_id`, `special_termination` (null = derive), `plan_mode`, `plan_fixed_amount`, `review` (#130), `kind` (#111),
`display_name` and `interval` (#117 A: the user's name and rhythm; yearly cost, next date, status and reserves follow the
interval, the view keeps `display_name_detected` / `interval_detected`), `price_reviewed` (#117 G: date of the answered price step) with
`price_answer` (`new_price` / `one_off`),
`cancelled_to` (#157: ISO date, the contract's last day after the user cancelled it; `null` = not cancelled).

## Review flow (#117)
- **Full edit**: the sheet edits name, kind, category, labels, interval, plan mode / fixed amount, owner and terms; the
  detected name/interval are sent as `null` so a better detection still applies.
- **Questions** (`questions.contract_questions`, `api/questions.py`): every non-ended candidate becomes a card
  `{type: "contract", id: "contract:<sid>"}` ("Vertrag, Abo, regelmäßige Ausgabe oder Zufall?"), every series whose last
  payment jumped after a steady price, or rose again on a quarterly to yearly contract that only ever got dearer (<= 60 days ago, not yet answered) a card `{type: "price", id: "price:<sid>"}`
  ("neuer Preis oder einmaliger Betrag?"). At most 5 per week, in front of the merchant cards, same weekly quota and points
  (`manager.async_count_contract_answer`). `contracts.answer_fields` maps answers onto the sheet's fields: a kind ->
  `review: contract` + `kind` (null when it is the suggestion), `coincidence` -> `review: not_contract`; `new_price` /
  `one_off` -> `price_answer` + `price_reviewed`; the plan mode stays `auto`, where a new price counts from its payment on and
  a one-off payment is left out. `last` / `median`, stored by such an answer before, go back to `auto` with the next answer.
- **Manual contracts** (#117 D): `ContractStore.manual {id: {name, interval, created}}` in the contracts store, id
  `m_<slug>`. Amount (= `plan_mode: fixed` + `plan_fixed_amount`), kind, category, owner, start live in the normal
  contract fields, so the same sheet edits them (PUT rejects another plan mode with `manual_needs_amount`). The view is a
  synthetic series (`source: "manual"`, no payments, next due rolled from the start) and counts in list, totals,
  reserves, notice events and plan prefill. Detected items carry `source: "detected"`. The amounts never leave HA.
  Validation: owner a person or `shared` (`invalid_owner`), start between 2000-01-01 and a year ahead (`invalid_start`),
  a name already used by a manual contract is rejected (`manual_duplicate`). Without a start the next due date is
  `null` (no notice deadline, reserve sorted last); with one it is computed arithmetically (`contracts.next_due`).
  The frontend offers a checklist (car, liability, contents insurance, broadcasting fee, automobile club, membership,
  domain/software) that prefills name, interval, kind and category.
- **Merge / split / assign** (#117 E/F, decision d-overrides): `contracts.ContractStructure`, own store
  `.storage/finance_dashboard_contract_overrides` = `{merges: {target: [sources]}, splits: {payee_key: reference|amount},
  assignments: {booking_key: series id}}` - ids and keys only, no names or amounts, never in the ledger.
  `detect_series(merges=, splits=, assignments=, external_ids=)` applies them on every pass: a split forces
  `_series_parts` (by contract reference or amount band; fewer than two parts = no split); an assigned booking leaves its
  payee group and joins the target (same sign = payment, opposite sign = hand-assigned settlement; to a manual contract
  it is only linked via `ledger_ids`); merge sources' payments move into the target (`merged_from: [{id, name}]`); a source that
  continues the target is one stream with it, one that runs in parallel (the earlier one is still paid after the later one
  began; one shared period at the same price after a longer history is a switch) is priced on its own and the contract costs the
  sum of the streams that have not ended (`streams: [{amounts, dates}]`, empty for one stream).
  A booking assigned to an id that is neither detected nor manual returns to its payee. Merges stay flat (a merge into
  a merged series goes to its final target; cycles are rejected), need one direction and interval
  (`merge_sign_mismatch` / `merge_interval_mismatch`) and carry the source's settlements over. "Kein Vertrag" on a
  merge target releases its sources. A contract or price answer only counts (and earns a point) while that question is
  open; "neuer Preis" keeps a fixed amount the user set (no price question is asked then). Ids stay the detector's, so
  every undo restores the old series under their old ids. Series carry `payee_key`, `split_by`, `merged_from`,
  `assigned: [{key, date, amount, name}]` (admin only).

### Kinds (#111, `contract_kind.py`)
`kind` is how binding a payment is, separate from its category: `contract` (term, renewal, notice), `subscription`
(cancelable monthly), `regular` (habit without contract), `irregular` (recurring but irregular). `detect_series` sets
`kind_suggested` and `kind_trait` (`telecom` from the payment text) on every read; the stored `Contract.kind` overrides
the suggestion, `null` follows it — nothing is migrated. Suggestion order: yearly/quarterly/half-yearly -> contract;
contract word or number -> contract; subscription word -> subscription; not monthly or an everyday category -> regular;
health without an insurance word -> irregular; leisure -> subscription with a subscription or gym word, else regular;
contract area (or media with the telecom trait) -> contract; fixed monthly price -> subscription; else regular.
Defaults by kind: subscription 1/1 + 0 days (paid quarterly, half-yearly or yearly: 3, 6 or 12 months); contract by life area (health 12/12 + 3 months, housing_warm/finance/housing_cold
12/12 + 1/3/3 months, telecom trait 24/12 + 1 month, else 12/12 + 1 month). `regular` and `irregular` have no notice:
`next_deadline`, `effective_end`, `days_until_deadline` are `null`, `notice_due_soon` false, no notice event. A contract that renews by the month with at most a month's notice has `cancel_any_time: true` and no
`next_deadline` (`contracts.cancelable_any_time`), so it sorts after real deadlines and fires no notice event; a longer
first term reminds until its own deadline. The
payload carries `kind`, `kind_suggested`, `kind_trait` and `contract.defaults` / `contract.has_notice`.
`contracts.category_defaults` is kept for old callers.
Start falls back to the first seen payment. The term end is the contract's last day, the day before start + term. Deadline = the last day
that leaves the whole notice period before it (or before the end of its month); rolls to the next renewal if passed.
Special termination prefill: last 3 payments, traits amount / booking day / gap; >=2 traits differing -> unchecked, else checked.
`special_termination_available` = latest price change is an increase and the (stored or prefilled) flag is checked and the contract is not cancelled.
Cancelled (#157): the view carries `cancelled = {end, paid_after}` (also in the member view). No deadline, no notice
warning, `next_expected` is dropped once it lies after `end`; after `end` the status becomes `ended` unless a payment
arrived after it (`paid_after`), which the page flags as "Zahlung nach Kündigung". `review: null` resets a "Kein Vertrag"
answer (the page's undo, #158); merges dropped by that answer do not come back.

## Labels (#113, `labels.py`, `api/labels.py`)
Labels are non-exclusive tags next to the one exclusive category. Catalogue: 15 starter labels (`energy`,
`communication`, `streaming_media`, `software_cloud_ai`, `insurance`, `credit_rate`, `fees_interest`, `membership`,
`settlement_refund`, `refundable`, `business_expense`, `household_service`, `family_child`, `optimizable`,
`taxes_levies`; names translated in the frontend as `label.<id>`) plus own labels (`.storage/finance_dashboard_labels`,
`custom {id: name}`, at most 100, names <= 40 chars, never leave HA). `Contract.labels` (<= 20 catalogue ids) are
inherited at read time by every booking of the series (`series.ledger_ids`); the booking also shows the contract's
category (`category_source = "contract"`, the booking's own one as `own_category`). Candidates pass nothing on.
Own labels per booking: `bookings {ledger_id: [ids]}`. Automatic labels, computed on read and never stored or
editable: payment channel per booking (`auto_bnpl` > `auto_paypal` > `auto_card` > `auto_direct_debit`) and
`auto_price_increased` / `auto_special_termination` per contract. Deleting an own label removes it from every booking
and contract. Category totals still use the booking's own category (inheritance is shown where bookings are read).
- `GET /labels` -> `{labels: [{id, name, kind: starter|custom|auto}]}`; `POST /labels {name}`, `PUT /labels/{id} {name}`,
  `DELETE /labels/{id}` (admin, own labels only).
- `PUT /transactions/{ledger_id}/labels {labels: [...]}` (admin) -> `{ledger_id, labels_own}`; 404 `unknown_booking`.
- `GET /transactions` rows add `ledger_id`, `own_category`, `contract_id`, `contract_name`, `category_source`,
  `labels_inherited`, `labels_own`, `labels_auto`; `PUT /contracts/{id}` accepts `labels`.

## Advance payments and settlements (#116, `settlement.py`)
Usage-based payees (advance, energy, water, heating or service-charge words in most bookings, never an insurer) are split before the
series are cut: bookings with Abrechnung / Nachzahlung / Erstattung / Guthaben / Schlussrechnung (but no Abschlag / Vorauszahlung) leave the advance series
when they are the minority and the rest still forms a series (a monthly "Kreditkartenabrechnung" stays a series);
incoming keyword bookings of the same payee join them. Each series carries `settlements` (`{date, amount, key, source:
keyword|manual}`, bank sign) and `settlement_candidates` (the payee's other loose bookings, 24 months, max 10); a keyword
settlement goes to the part with its contract reference, else to the payee's earliest part. Trait `usage_based` is set
for a usage payee or a series with settlements.
`Contract.usage_based` (null = detected trait) and `Contract.settlements` (booking keys assigned by hand, max 50; same
payee only - any booking can be assigned via `contract_overrides`, #117 F) are stored; `ContractStore.overrides()` passes the keys to the detector.
The view's `settlement` block: `usage_based`, `usage_based_detected`, `history`, `candidates`, `expected` =
last settlement within 18 months (bookings within 45 days summed) minus the yearly effect of an advance change made
after it (measured on the full payment history: `advance_at_settlement` vs. the last advance) -> `{amount (plan sign,
+ back-payment), last_amount, advance_step, next_due (+1 year, today when overdue), monthly_reserve}`. A payee split by
spelling (`_keep_known_apart`) keeps each spelling's settlements. Members' reserve items carry `type` too.
`annual_total` = `annual_cost` + expected amount (a refund lowers it) and feeds `contract_totals`, the contract's
row and detail, the year card and the review; `monthly_total` is a twelfth of it. `annual_cost` (and `monthly_equivalent`)
stay the advance plan. History and candidates are admin-only (not in `aggregate_view`).
`price_change` also reports a step the last payments kept (85, 85, 95, 95) within a year, after a steady previous price;
a single outlier in between (doubled instalment) is no step.

## Insurance refunds (#119, `refund_matcher.py`, `refund_store.py`, `api/refunds.py`)
Health insurers repay a doctor's or pharmacy bill days to weeks later, often in another cycle. `refund_matcher.analyse`
(pure, no AI, no external call) allocates each incoming booking from an insurer / health fund (insurer name or
"KV-LSTG./Beihilfe/Leistungsabrechnung" text) to expenses: result `{refund_id: {expense_id: amount}}`; ids are booking
keys (`labels.booking_key`, `transactionId` for a row without ledger id). Signals: service dates in the remittance
("KV-LSTG. 12.08.2026", several allowed) > exact amount (one expense) > subset sum (<= 4 of the 12 newest candidates) >
partial refund of one bigger bill; window 56 days before the refund. Candidate expenses: medical payee, category
`health` or the label `refundable`. One refund may cover several expenses, one expense may be refunded by several
refunds (the open amount is tracked). Confidence >= 0.7 is applied; 0.35-0.7 is a *proposal* (shown, not applied).

Netting (`net_refunds`, called by `build_household_summary` via `refund_allocations`): the expense shrinks by the refunded
amount and keeps its date, category and owner, so it is netted in the expense's cycle (retroactive); the refund leaves
income. A refund part whose expense is not counted (e.g. a transfer) stays as it was.

Manual choice (`.storage/finance_dashboard_refunds`, `manual {refund_key: [expense_keys]}`; amounts derived oldest first,
capped at the expense's open amount; `[]` = "pays nothing back") replaces the automatic match of that refund.
- `GET /refunds` (admin) -> `{open_claims: [{id, date, open, age_days}], proposals: [{refund, allocation, confidence, reason}], matched}`.
  Open claims = bookings labelled `refundable` not yet fully covered.
- `GET /refunds/{ledger_id}` (admin) -> refund: `{kind: "refund", allocated, source: auto|manual|null, proposal, candidates}`;
  expense: `{kind: "expense", refunded}`; 404 `unknown_booking`.
- `PUT /refunds/{ledger_id} {expenses: [keys]}` (admin) assigns; 400 `not_a_refund | unknown_expense | invalid_expenses`.
  `DELETE` restores the automatic match.
- `GET /transactions` rows gain `refund_state {role, state: matched|proposal|refunded|open_claim, amount}`.
- Unsure matches are questions in the ★ flow: `GET /questions` puts cards with `kind: "refund"` first
  (`id` `refund:<refund key>`, `refund`, `proposed` (expenses + refunded amount), `others` (candidates), `confidence`).
  `POST /questions/answer {id, choice: confirm|no|other, expenses?}` stores the manual choice (`other` needs ids from
  `proposed`/`others`), counts as an answer and earns points like a category answer; a settled card is `unknown_question`.
  The endpoint loads the refund and label stores first, so manual choices survive a restart.
  The booking dialog of `fd-transactions.js` ("Erstattung zuordnen", multi-select) edits any refund at any time.

Evidence rules: a payer that only *looks* like an insurer (name) never reaches the applied tiers - the text must say it
settles bills (health wording, "Leistung/Erstattung/Abrechnung" or a cited service date), else the match is capped below
0.7 and stays a proposal. Pay and benefits (Gehalt, Krankengeld, Rente, Elterngeld, Beitragsrückerstattung ...) are
never refunds. An expense dated after the refund, or in another currency, never matches (another account is fine).

Where netting applies: the household summary, the plan wizard's history averages and the calendar-month summary
(`async_get_monthly_summary`, hence its `total_income`). Not netted: the home screen, notifications and per-account views.

## Endpoints
- `GET /api/finance_dashboard/contracts` - expense series + `contract` block + `next_deadline`, `effective_end`, `days_until_deadline`,
  `notice_due_soon`, `special_termination_available`, `monthly_total`, `monthly_equivalent`; sorted by next deadline. Admin full; non-admin only
  shared/own, reduced to aggregates (`aggregate_view`: no payment history). `totals` (#115, `contracts.contract_totals`):
  `{fixed, regular}` each `{monthly, yearly, count}` - fixed = contracts + subscriptions, regular = regular + irregular;
  candidates and ended series excluded; members get the totals of what they see.
- `PUT /api/finance_dashboard/contracts/{series_id}` (admin) partial edit; 400 `{error,detail}` on invalid, 404 `unknown_series`. Returns the updated contract.
- `POST /api/finance_dashboard/contracts` (admin) `{name, amount, interval?, kind?, category?, owner?, start?, labels?}` -> 201 the new manual contract.
- `DELETE /api/finance_dashboard/contracts/{id}` (admin) - manual contracts only (404 `not_manual`); its booking assignments are dropped.
- `POST /api/finance_dashboard/contract_overrides` (admin) `{action: merge|unmerge, target, source}`, `{action: split, series_id, by}`,
  `{action: unsplit, series_id}`, `{action: assign, booking, series_id}`, `{action: unassign, booking}` -> `{contracts, totals}`;
  400 `nothing_to_split` / `invalid_*`, 404 `unknown_series` / `unknown_booking` / `unknown_merge` / `unknown_assignment`.
- `GET /api/finance_dashboard/reserves` - `{reserves:{items,by_owner,total_monthly}, coverage}`; coverage is admin-only (`null` for others).
- `PUT /api/finance_dashboard/accounts/{key}/savings` `{savings: bool}` (admin) - sets `savings` on the account record via `async_set_accounts`; kept across `async_refresh_accounts`.

## Reserves and coverage
Reserve = every quarterly/half-yearly/yearly expense series (not `ended`, no candidate, not cancelled with its last payment behind it): `annual_cost / 12`, grouped by owner,
plus one `type: "settlement"` item per usage-based contract with an expected back-payment (`monthly_reserve`, `next_due`).
Coverage: `Pot.account_key` (new optional field) names the account a `reserve`-kind pot sits on; per account
virtual total (pot `cycle_budget`) vs real balance (`pick_balance`) -> `covered` / `shortfall` (+`top_up`) / `unknown` (no cached balance).
Pots without `account_key` are counted in `unassigned_pots`. The pots endpoint may expose `account_key` via `Pot.to_dict`.

## Search, filters and AI query (#118)
One **filter spec** (`q`, `kinds`, `statuses`, `categories`, `labels`, `owners`, `amount_min`, `amount_max`,
`sort`, `aggregate`) drives the contracts tab, whether set by hand (search box, chips, filter sheet) or
returned by the AI. Lists are OR inside a field, AND across fields. Statuses: `active`, `overdue`
(= series status `missing`), `ended`, `candidate`; without a status filter candidates are hidden and ended
series are listed last but not counted. Amounts compare the monthly equivalent. Owners: `me`, `partner`,
`shared` or a person name ("ich" -> me, "wir" -> shared). Search folds case and umlauts (`ä` = `ae`, `ß` = `ss`)
over name, display name, detected name and remittance text; every word must occur. Totals sum the filtered set,
grouped fixed / regular like `contract_totals`. The filter is kept per user in localStorage. The logic exists twice
(`contract_filter.py`, `frontend/fd-contract-filter.js`); change both and the shared fixture together.

## Notice event hook
`await contracts.async_fire_contract_events(hass, counted_transactions(manager._transactions, manager._accounts))` - called by
`notify.async_after_refresh` after every refresh, also with in-app notifications off. Fires `finance_dashboard_notice_due`
(`series_id, creditor, deadline, effective_end, days_left, owner`; no amount) for deadlines 0..30 days away (never a monthly cancelable contract), once per contract per
deadline, and `finance_dashboard_recurring_detected` once per newly confirmed series (markers persisted in the contract store).
Returns `{notice_due, recurring_detected, contracts}`.

## Open
- Views are registered in `api/__init__.py`.
- No frontend; no strings/translations added (API returns codes only).
- Plan position link is stored only; no plan-vs-actual use yet.
