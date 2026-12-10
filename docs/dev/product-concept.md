# Product concept

Read this before planning features, the panel, cards or notifications. It records what Finance is
for and which interactions it supports, as decided with the household in the concept rounds of
2026-10-26 (the interactive decision pages were not kept in the repo). Visual design is out of
scope here; see `visual-round-handoff.md`.

## Purpose

Finance answers one question first: **"Are we on plan — and is there anything we need to do?"**
The plan is the front door; bank data confirms or contradicts it. Categories and bookings are
drill-downs, not the main screen.

Not in scope: payments or transfers, investments / net worth, gamified pressure, pretending to be
real-time, blaming a person for spending.

## Jobs to be done

1. Before spending: a trustworthy *free to spend* figure, without opening banking apps.
2. When money moves unexpectedly (large debit, double charge, price increase, missing salary): be
   told once, briefly.
3. At cycle close: plan vs. actual per position and per person, plus the settle-up.
4. Before a contract renews or an annual bill lands: know it and whether it is covered.
5. For the less finance-minded partner: a one-glance answer in plain words.
6. When planning: compare with similar households.

## Rhythms

| Rhythm | What happens |
|---|---|
| Glance | Status, *free to spend* = remaining variable plan budget of the period, next debits, freshness stamp ("as of 06:30"), pending shown apart |
| Week (calendar week) | Weekly digest + review inbox (max. 10 items per week, highest euro impact first; owner first, then category) |
| Cycle (salary cycle) | Planning unit. A calendar week crossing payday is split pro rata by days. Cycle close: plan vs. actual, settle-up, plan-adjustment prompts |
| Year | Contracts, annual cost, benchmark comparison, plan revision |
| Event | Exceptions only (consent expiring, unusual debit, projected shortfall), routed to the person concerned |

Not chosen for now: voice answers, tax export.

### The three status words

Spending is judged against the **target line** (Soll): the budget of the period, spread evenly over
its days, up to today. `pots.status_for` and `_statusOf` in `fd-home.js` hold the limits.

| Word | When |
|---|---|
| Gut dabei / passt | spent up to the target line |
| Knapp im Rahmen / knapp | up to 110 % of it |
| Über dem Rahmen / drüber | above that, and always once the free money is below zero |

Without a budget or an income to judge by there is no word. The plan page compares whole positions
instead of a day's target, so it allows 2 % rounding before "knapp"; its upper limit is the same.

## Household and privacy

- N persons supported; presentation optimised for two.
- Joint accounts and the plan are fully visible to all members; personal accounts show totals only
  to the others. Sensors expose aggregates only (the HA recorder is outside the Fernet boundary).

## Ownership (mine / yours / ours)

1. Every account belongs to person A, B (… N) or *shared* — the default owner of its bookings.
2. A matched plan position overrides the account default.
3. A user decision overrides both, and can be saved as a rule for the recurring bookings it matches.

## Data truth

Pipeline: ingest (raw archive) → normalise (merchant key, remittance tokens) → link → enrich
(category, owner, series) → aggregate (period, plan position) → surface (sensors, inbox, digest).

- Links detected automatically, always visible and undoable: own-account transfers (IBAN),
  PayPal mirror (the PayPal line is the spend, the bank debit is funding), true duplicates,
  refunds/reversals, several bookings that are one purchase (merge as a suggestion), credit-card
  settlement.
- PayPal details are attached to the bank booking **before** any rule or AI step.
- Corrections offer a reach (this booking / merchant / remittance pattern, merchant preselected).
  Default tolerances ±20 % amount and ±5 days date, adjustable per rule and per series.
- Reprocessing on a new processing version: yes. User corrections survive every rebuild; changed
  closed periods appear only as a hint in the report log.

## AI categorisation

Opt-in. Order: rules → learned merchant memory → AI for unknown merchants only. Payload: merchant +
remittance text, never amount, IBAN, date or a person's name (the household's own person and
holder names become `[NAME]`). Results cached per merchant permanently. Hard cap
a monthly budget of calls the user sets (default 100, at most 1000). Provider: Home Assistant's own AI functions first (AI Task / conversation
agents the user already configured); otherwise an own API key for a fixed set (Grok, Claude,
ChatGPT). A conversation agent that can control devices is refused: bank texts are written by third
parties and must not reach an agent with tools.

The answer is the category plus a shared/personal tendency for that merchant, from the same call
and cached with the category. Because that widened the purpose, a consent given before is asked
again once (`ai_consent.py`, `categorize` version 2).

### Other AI purposes

Consent is per purpose, never global: each purpose is asked where it is needed, states whether it
runs once or recurring, and is revocable on its own in Settings → KI. Without that purpose's
consent nothing leaves HA. Every call counts against the same monthly budget.

| Purpose | Mode | Payload |
|---|---|---|
| `categorize` | recurring | merchant + remittance text of unclassified bookings |
| `sheet_analysis` | once | names of budget-sheet positions local matching could not place, never an amount |
| `history_import` | once | rows of an uploaded statement file the local reader could not map, amounts and dates included, IBANs masked locally; one call per 100 lines |
| `contract_query` | recurring | the question typed in the contracts search plus the names of categories, labels and persons; the answer is a filter spec only |

Endpoints and consent shape: `entities-and-services.md` § AI consent and spreadsheet ideas.

## Points

Finance does not keep points. It fires an HA event / increments a counter helper; the household's
existing points system books it. Rule: 7 answered review-inbox questions = 1 point for the person who answered, regardless of whose booking it was. Counted per answerer (the HA user's person, else the HA user): the household's 7th answer earns nothing unless it is that person's own 7th; the progress ring shows the viewer's own count. Fully
automatic, deletable only by the recipient, never grantable via a button; a merchant-wide rule
counts once. The household's points budget stays separate; Finance only recognises its bookings as
a booking class by remittance text.

## Contracts and subscriptions

- Series of any interval, with expected date and amount, *missing* state, price-change detection,
  link to a plan position, annual cost.
- Plan amount of a series: default **highest value**; per plan position switchable to average,
  last, median or a fixed value — applied the same across intervals, never edited by hand.
- Contract model, all prefilled: start, minimum term, renewal, notice period with unit and
  reference (end of term / end of month), defaults per category, reminder to the contract owner.
- Special termination after a price increase only when the increase is not implicit in the
  contract: a checkbox prefilled from the detected pattern (even payments → checked; differing in
  at least 2 of 3 cases → unchecked).

## Benchmarks

- Germany fixed, federal state selectable, postcode asked in the setup wizard (prefilled from the
  HA location). Each comparison uses the finest available level: postcode → district → state →
  country. Nothing location-specific in this public repo.
- Dimensions: rent per m², electricity (kWh and €), heating (district heating, gas, oil, heat
  pump), food, mobility, insurance, communication/subscriptions, debt ratio, savings rate,
  equivalised income, Bürgergeld Regelbedarf as a floor.
- Median where published, otherwise mean — always labelled with statistic, source and year.
- A bundled, versioned dataset; sources from a fixed allowlist kept in this repo (official
  statistics and recognised bodies only). No runtime fetch.

## Goals and reserves

- Savings hints are evidence-based (price increase, double subscription, above the benchmark
  median, unused contract) and neutral — never addressed at a person.
- Goals: amount by date, category cap, savings rate, reserve top-up, dynamic suggestion.
- Annual and irregular costs become monthly reserves in the plan. Accounts can be marked as
  savings accounts. **Virtual pots** split one account into pots that behave like separate
  accounts (full feature set; the view can switch back to the real account). The pots together should
  always cover the real account position on both sides; a shortfall warns and names the top-up
  amount. Pots may finance ad-hoc spending.

## Setup wizard

Two wizards, never mixed (decision record: `setup-and-plan-wizards.md`).

**Einrichtung** runs until completed once: persons (display name), accounts → owner, payday per
person, region (state and postcode), notifications and digest, AI (the categorisation consent),
points, done. Payday, region, notifications, AI and points can be skipped; a step the data already
proves counts as done (`setup_wizard.py`, contract in `contracts/setup-wizard.md`).

**Haushaltsplan erstellen** is separate: income, fixed costs (detected series), pots, savings
goals, result, every number a suggestion from the history (`plan_wizard.py`). It opens once the
ledger covers 3 finished cycles, or at once when a plan already exists.

## Impact on the codebase

All five gaps named here on 2026-10-26 are closed: the benchmark reads a bundled dataset, series
are detected at any interval, the categorizer has merchant memory and an optional AI tail, the
income cycle (`cycle.py`) is wired into every view, and the panel opens for non-admin household
members. What is still open is tracked in `roadmap.md`.
