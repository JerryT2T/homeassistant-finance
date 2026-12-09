# Roadmap

Current version: see `manifest.json`. Branch `feat/rethink-foundation` completed the foundation.

## Done: Phases 1-2 (earlier)

Enable Banking client, credential manager, categorizer, N-person split (pooled_equal / equal /
proportional / custom), recurring detection, cost-position ledger, spreadsheet import, transfer
choreography with zero-sum invariant, settlement, plan-vs-actual, once-daily scheduled refresh,
budget Number entities, split Select, 4 automation events, benchmark with source attribution.

## Done: rethink-foundation

- [x] HACS packaging (add-on and payload sync removed)
- [x] Branding (icons, brand assets)
- [x] Bank connect as config subentries (`my.home-assistant.io` redirect)
- [x] Per-bank fetch budget (attended uncapped and debounced, 6h backoff)
- [x] Encrypted two-layer storage (raw snapshots + ledger)
- [x] Devices per bank/account, long-term statistics, diagnostics, repairs
- [x] Frontend kit, admin panel + auto-loaded cards, facts Overview tab, Household tab behind
  `show_household`

## Phase 4 - Intentions: built; remaining items

The intentions are defined in `product-concept.md` (decided 2026-10-26). Phase 4 was built in this
order; the unchecked sub-items below are still open and, like Phase 5, start only with explicit user
approval:

- [ ] **Phase 4 - Intentions** (scope per `product-concept.md`):
  - [x] 4a Household core: account owners (A / B / shared, N persons), ownership chain with saved
    rules (`ownership.py`, merchant rules), salary cycle wired (`cycle.py`), calendar-week steering
    (week horizon on the home screen), free-to-spend figure (`person_budget`).
  - [ ] 4b Data truth:
    - [x] normalisation, PayPal-first enrichment, links for own-account transfers, the PayPal
      mirror and refunds, any-interval series with tolerances, corrections with reach, review
      inbox (`review.py`).
    - [ ] Still open: true-duplicate link, several bookings as one purchase (merge suggestion),
      credit-card settlement link, restatement hint in the import log.
  - [x] 4c Categorisation: learned merchant memory (`merchants.py`), opt-in AI tail
    (`ai_provider.py`: HA AI functions first, then Grok / Claude / ChatGPT key, monthly budget
    default 100, hard cap 1000).
  - [x] 4d Contracts and reserves: contract model with notice and special-termination reminders
    (`contracts.py`), savings-account flag, virtual pots with coverage check (`pots.pot_coverage`),
    goals (`savings_goals.py`).
  - [x] 4e Benchmarks: bundled versioned dataset (`data/benchmarks_de.json`, no network), region
    fallback postcode -> district -> state -> country (the dataset carries no postcode values yet).
  - [ ] 4f Engagement:
    - [x] exception notifications + weekly digest (`notify.py`), points event (`points_target.py`),
      setup wizard (`setup_wizard.py`), README.
    - [ ] Still open: the web handbook (only `handbook-outline.md` exists).
- [ ] **Phase 5 - Visuals**: presentation of all of the above incl. mobile; input in
  `visual-round-handoff.md`.

## Visual round — home slice done, next slices (decided 2026-10-28)

The home screen (Heute · Woche · Zyklus · Jahr, pots, cycle rule, design system) shipped as the
first vertical slice. The household wants the remaining surfaces concepted the same way, one slice
at a time, each element refined in depth:

- [ ] Guided desktop check-up "Einnahmen · Ausgaben · Überschuss" (find the final wording), a rare,
  on-demand "review / improve my finances" flow; each part with its own statistics and improvement
  hints in place, visualising where action is needed and where not. Includes a debt view.
- [ ] Inside Ausgaben: fixed vs. variable costs; fixed costs split Haushalt vs. personal per person.
  Household fixed costs visible to all; a person's personal fixed and variable costs in detail only to
  that person (confirm whether others see a per-person total).
- [x] Contracts as their own entry (payments chart, notice deadlines, more contract analysis in the
  year view) — desktop-leaning, reachable on mobile without a classic submenu.
- [ ] Statistics behind a link/icon; the household home only shows a "Wusstest du schon?" top info.
- [x] Complex cycle analysis desktop-only (mobile: a simple summary; `fd-cycle-detail.js`).
- [ ] Year comparison incl. inflation, salary change, population and purchasing power (the bundled
  benchmark dataset from Phase 4e exists).
- [ ] Transaction view as one of the last slices, desktop only, across all household accounts: who
  started with how much since cycle / month / week start, and a flow visualisation (Sankey-like) of
  where money went and came back.
- [x] Questions as flash cards with a thematic counter (7 cards per point) and a celebration.
- [ ] Decide: "Was das heißt" analysis text AI-generated (opt-in) or rule-based (rule-based today).

Standing principle for every analysis view: never a one-dimensional "here is a statistic". Combine
dimensions (trend × plan × benchmark × owner × fixed/variable), say what it means, show where action
is needed and where not, and offer the concrete next step.

## Open backlog

- [ ] Bonus detection; logical-month assignment (see `household-model.md`)
- [x] Income recognition with +-5d window, month cycle wiring (`cycle.py`), category-level split
  override (`PUT /setup/split`)
- [x] Cost-position editing UI (`fd-budget-plan.js`)
- [ ] Household-labour compensation (the workbook's own open question)
- [ ] CSV export polish
- [x] Budget automation trigger (`finance_dashboard_budget_exceeded`, `set_budget_limit`)
