# Entities, services, events

Read this before adding or changing entities, services, events or HTTP endpoints.

## Entities

- Devices: one per bank, one per account (`entity.py`). With bank subentries, only accounts a
  subentry references get a device; on every setup the bank and account devices the layout no
  longer creates are removed with their entities, and `async_remove_config_entry_device` lets the
  user delete one by hand.
- Sensors per account: balance (with bank logo, IBAN masked), available balance, last update
  (diagnostic, disabled by default).
- Sensors per bank: consent valid-until, consent state, budget used, blocked-until, last error.
  Budget used and blocked-until are diagnostic and disabled by default (the panel shows both);
  consent state and last error stay enabled because the repairs build on them.
- Button: one `refresh` button, named "Neu importieren" / "Import again", on the main device
  (`button.py`, admin only). A press has no HTTP
  request behind it, so it is a *background* fetch: it spends one of each bank's 4 daily slots and
  skips a bank that is blocked or spent. The panel's "Neu importieren" is the attended path.
- Aggregates: `total_balance` (optional), `monthly_summary`. There are no per-person sensors.
  Account sensors use the account's currency; the aggregates and the budget numbers use the Home
  Assistant currency. `total_balance` never adds two currencies: with mixed currencies it sums the
  accounts in the HA currency and lists the others in `excluded_accounts`.
  `monthly_summary` carries `last_reset` = the first day of the income cycle (local midnight), so its
  long-term statistics add up per cycle. In demo mode `monthly_summary` is unknown and `total_balance`
  unavailable: invented figures never reach the real history or statistics.
- The cached snapshot is loaded before the platforms are set up, so after a restart the entities
  start with their cached value. Shortly after midnight the coordinator re-reads the cache once
  (consent state, fetch budget, current cycle), and corrections (answered questions, transfers,
  refunds, contract edits, `categorize_transactions`) trigger a debounced re-read. Neither calls the
  bank.
- Number per category: budget limit, translation key `budget_limit_<category>` (name and icon in
  `icons.json`). Selects: `split_model` and `remainder_mode` (`select.py`). All three are
  `EntityCategory.CONFIG`; the numbers stay enabled because `budget_limits.py` reads their state.
- Unique ids go through `account_identity.py` (IBAN-based), never the raw uid. Registry
  reconciliation only touches per-account ids (`account_suffix_of`); `total_balance` also ends in
  `_balance` and must never be a removal candidate.
- Balance history is imported as long-term statistics (`balance_statistics.py`): arithmetic mean, no
  sum. About one point per day, so chart it in a statistics-graph card with period `day` or longer.

## Services (see `services.yaml`)

`refresh_accounts`, `refresh_transactions` (both return refresh stats via
`SupportsResponse.OPTIONAL`), `get_balance`, `get_monthly_summary`, `categorize_transactions`,
`set_budget_limit`, `export_csv`, `toggle_demo`, `import_spreadsheet` (path checked against
`allowlist_external_dirs`), `get_transfer_plan`,
`reprocess_data` (rebuilds the ledger from the raw archive, no bank call, returns rebuild stats).
Cost positions and income are edited over HTTP only (`POST`/`DELETE /budget_plan/position`,
`POST /budget_plan/income`, admin-only); there is no service for them.
`refresh_transactions` updates balances + transactions + recurring in one round;
`refresh_accounts` only re-reads account metadata (IBAN, name). Both are background calls (no
request context) and count against the bank's daily budget.

Registration: once, in `async_setup`, each with a voluptuous schema mirroring `services.yaml`
(`SERVICE_SCHEMAS` in `__init__.py`: `days` 1..365, `month` 1..12, `year` 2020..2100, a known
budget category and a limit 0..10000, ISO dates for `export_csv`, no unknown keys). Every
handler resolves the loaded config entry at call time; with none (unloaded, disabled, still
setting up) it raises `ServiceValidationError` `not_loaded` and never reaches the manager. A
shut-down manager also refuses to build a bank client. `toggle_demo`, `POST /demo/toggle` and
the `demo_mode` option share `async_apply_demo_mode` (real-data backup, option persisted,
applied live without a reload, serialised with imports and reprocesses on `_refresh_lock`;
switching off re-derives from the ledger). In demo mode nothing reads the real ledger:
`reprocess_data` and `POST /reprocess` answer `outcome`/`reason` `demo`/`demo_mode`, the derive
step keeps the demo data, contracts use an in-memory store of their own, and
`PUT /accounts/{key}/savings`, `PUT /transactions/{id}/labels` and `PUT`/`DELETE
/refunds/{id}` return 400 `demo_mode` (demo booking refs never reach the real stores); `enable_total_balance_sensor` reloads the entry.

Admin-only (like `POST /refresh`): `refresh_accounts`, `refresh_transactions`,
`categorize_transactions`, `set_budget_limit`, `export_csv`, `toggle_demo`, `import_spreadsheet`,
`reprocess_data`, `get_transfer_plan` (like `GET /transfer_plan`), the refresh button, the
`split_model` / `remainder_mode` selects (like the split settings over HTTP) and the budget-limit
numbers (like `set_budget_limit`). The entity actions run through core services that every user
may call (`button.press`, `select.select_option`, `number.set_value`), so the entity checks the
caller itself (`entity.AdminGatedEntityMixin`). A non-admin user gets `Unauthorized`; a call without a
user (an automation or script, which only admins write) is allowed, as in Home Assistant's own
admin services. One non-admin press would otherwise spend the budget the 06:30 run needs.

Errors are translated (`strings.json` `exceptions`): input errors raise `ServiceValidationError`
(`path_required`, `path_not_allowed`, `file_not_found`, `unknown_category`, `not_loaded`), failures
`HomeAssistantError` (`demo_active`, `refresh_failed`, `import_failed`).

Responses: `get_balance` and `get_monthly_summary` (`OPTIONAL`) return the cached data;
`get_balance` carries `iban_masked` only, never the IBAN; its rows are keyed by the stable account key
(`account_identity.account_key`, the `account_key` of the events), the same across re-links, and carry
`balance` and `currency` of the balance the sensor shows next to the raw `balances`. **Breaking**: the key
used to be the bank's account uid, which changes with every re-link; a template using one must be updated
once. `get_monthly_summary` for a non-admin
user is aggregates only (no `recurring`, no `household`, refresh errors as `error_count`), like
`GET /summary`. `export_csv` (`OPTIONAL`) returns `{path}`: a plain-text file under
`<config>/finance_dashboard_exports/` that a timer deletes after one hour; setup removes leftovers a
restart outlived, unload removes all. Columns and escaping are in `export.py` (counterparty, owner,
account with IBAN last 4, `counted` = `yes` or why not, labels; formula-like text cells get a
leading `'`).

The `monthly_summary` sensor's attributes are aggregates only: no recurring list, no per-person
split, refresh errors as a count. **Breaking**: the attributes `is_refreshing`, `cache_age_seconds` and
`cache_is_stale` are gone, they were frozen at the moment of the last refresh; use a template on
`last_refresh` instead.

Not recorded (readable, but not written to the database): `categories` and `last_refresh_stats` on
`monthly_summary`, `person` and `ha_users` on an account's balance, `accounts` and
`excluded_accounts` on `total_balance`.

## Events

`finance_dashboard_transaction_new`, `finance_dashboard_balance_changed`,
`finance_dashboard_budget_exceeded`, `finance_dashboard_recurring_detected` (`events.py`), plus
`finance_dashboard_exception` and `finance_dashboard_weekly_digest` (`notify.py`),
`finance_dashboard_notice_due` (`contracts.py`) and `finance_dashboard_points_awarded`
(`points_target.py`).

| Event type | Fires | Payload |
|---|---|---|
| `finance_dashboard_transaction_new` | per booking a live fetch adds (scheduled refresh, user import, `refresh_transactions`, refresh button); not for history: an account's first fetch and bookings older than its last known one (or, while it has none, its last fetch; minus the 7-day overlap, at most 90 days back) stay silent | `amount` (bank sign), `creditor` (the counterparty: the payee, or the payer of incoming money), `category`, `account_name`, `account_key`, `date` (`YYYY-MM-DD`) |
| `finance_dashboard_balance_changed` | a live fetch moves an account's balance, the one its sensor shows, by at least 1 EUR against the last fetch | `account_name`, `account_key`, `old_balance`, `new_balance`, `change` |
| `finance_dashboard_budget_exceeded` | a category's spending in the current income cycle passes its limit; once per category and cycle | `category`, `limit`, `actual`, `overshoot`, `overshoot_pct` |
| `finance_dashboard_recurring_detected` | a newly confirmed detected series; once per series | `creditor` (display name), `amount` (plan or last amount, positive), `frequency` |
| `finance_dashboard_notice_due` | a contract's notice deadline is within 30 days; once per deadline | `series_id`, `creditor`, `display_name`, `deadline`, `effective_end`, `days_left`, `owner` |
| `finance_dashboard_exception` | an exception of an enabled kind (below); once per exception | `kind`, `person` (the booking's owner, `shared`, or `""` while nobody is assigned), `merchant`, `amount` (left out for consent kinds), `date`; `price_increase` adds `previous`, `change_pct`, `special_termination` |
| `finance_dashboard_weekly_digest` | once per ISO week when the digest is on | `week`, `status`, `top_changes` (`category`, `delta`), `questions_open`, `text` (summary in the HA language, de/en, with the cycle's free amount) |
| `finance_dashboard_points_awarded` | every seventh answered question (`merchants.POINT_EVERY`) | `user_id`, `person`, `points`, `answered_total` |

No event carries an IBAN or account number. `account_key` is the account's stable id, a hash
(`account_identity.account_key`): unlike `account_name` it is unique and survives renaming and
re-linking. The recorder exclusion below already covers both events that carry it.

Device triggers (`device_trigger.py`): the main device offers every event above except
`points_awarded` in the automation editor, as HA's event trigger on the same event
(`trigger.event.data` is the payload); `budget_exceeded` can be narrowed to a `category`, `exception`
to a `kind`.

The notification pass (`notify.async_after_refresh`) runs after the scheduled daily refresh and
after every user-triggered import (`POST /refresh`, the refresh button, `refresh_transactions`). It
reads the cache the import just wrote and never calls the bank; every event is deduped. Exception
kinds: `large_debit`, `double_charge`, `missing_salary`, `consent_expiring` / `consent_expired`
and `pot_shortfall` (the reserve pots on an account exceed its cached balance; `amount` is the
top-up, `person` the account owner or `shared`; once per account, cycle and top-up in 10 EUR
steps), `price_increase` (a confirmed contract's price rose after a steady price, at most 35 days
ago, not yet answered on the contracts page; `amount` the new price plus `previous`, `change_pct`,
`special_termination`; once per series and new price) and `projected_shortfall` (the scope's spend
pots end the cycle over budget: spent + daily allowance x days left + known debits still to come in
those pots, from the cached home `projection`; gap at least 5 % of the budget and 20 EUR, from
day 4 of the cycle; household = shared pots with `person` `shared`, plus each person; once per
scope and cycle; `amount` the gap, `date` the cycle end). Each kind has its own toggle.
`recurring_detected` fires once per newly confirmed detected series (no candidates, no
ended series) from the same contract pass as `notice_due`; the first pass only records the
existing series, so an update does not announce every known contract.

`notice_due` and `recurring_detected` are automation triggers like `budget_exceeded`: the contract
pass runs before the `notifications.enabled` gate, so they fire (and seed their markers in the
contract store) with in-app notifications off. That switch gates the exceptions and the digest only.

`budget_exceeded` (`budget_limits.py`) is checked in the notification pass after the scheduled
refresh and after every user import, never from a GET, a summary or the coordinator, and also when
in-app notifications are off. Spending is
`household_summary.figures` over the current income cycle; it fires once per category per cycle
(key `budget:{category}:{cycle_start}` in the notification store). The budget-limit numbers and
`set_budget_limit` resolve the entity through the registry by unique id
(`finance_dashboard_budget_{category}`), never by a built entity id: HA generates the id from the
device and translation name, and the user may rename it. An unknown category is a
`ServiceValidationError`.
**Recorder privacy.** The recorder stores every event with its payload in plain text, outside the
Fernet boundary. Seven events carry amounts, balances, merchants or names; to keep them out of the
database, exclude them:

```yaml
recorder:
  exclude:
    event_types:
      - finance_dashboard_transaction_new
      - finance_dashboard_balance_changed
      - finance_dashboard_budget_exceeded
      - finance_dashboard_recurring_detected
      - finance_dashboard_notice_due
      - finance_dashboard_exception
      - finance_dashboard_weekly_digest
```

`points_awarded` carries no amount (only a user id, the person and a count); add it as well if the
person's name should not be recorded. An excluded event still triggers automations: the exclusion
only keeps it out of the history.

## HTTP endpoints (`api/`, all require HA auth)

Every route lives under `/api/finance_dashboard` and is registered in `api/__init__.py`. Access: `all` = every
authenticated user, `all (reduced)` = non-admins get a reduced or own-data-only answer, `admin` = 403
`admin_required` otherwise. Kind: `cache` reads stored data only, `write` changes stored data, never a bank
call; **bank** is the one live Enable Banking call, **AI** a call to the opt-in AI provider (per-purpose
consent, monthly budget), **sheet** the user-triggered Google Sheets export download. IBANs are truncated
to the last 4 digits everywhere. `tests/test_docs_routes.py` fails when a registered route is missing here.

### Route index

| Method | Path | Access | Kind | Purpose |
|---|---|---|---|---|
| GET | `/balances` | all (reduced) | cache | Balances; non-admins see their own and shared accounts, IBAN last 4 only |
| GET | `/transactions` | all (reduced) | cache | Admin: filtered, paged rows with `counted`, `movement`, owner fields (`sortable=1`: counted, no chain leg); non-admin: aggregates |
| GET | `/export.csv` | admin | cache | The list's filter as a CSV download built in memory (no file) |
| GET | `/summary` | all (reduced) | cache | Counted figures of one income cycle; non-admin: aggregates only |
| GET | `/household_summary` | all (reduced) | cache | Cycle summary (`?cycle=current|previous`); other persons as totals |
| GET | `/refresh_status` | all (reduced) | cache | Refresh snapshot plus `import` (id, running, outcome) of the user import; errors are codes with parameters (`shell.err.<code>` in the panel locales), non-admins get only their number |
| POST | `/refresh` | admin | **bank** | User import; needs `{"trigger": "user_import"}` (else 400), attended with PSU headers; starts the import and returns at once |
| POST | `/reprocess` | admin | write | "Aktualisieren": rebuild from the stored raw data, no bank call |
| GET | `/freshness` | all (reduced) | cache | Data freshness, import log, monthly validity; non-admin: `as_of` / `last_import` / `daily_refresh` |
| GET | `/bank_status` | all | cache | Per-bank consent, fetch budget, block, last error (no IBANs, no bookings) |
| GET | `/settings` | all | cache | Panel options (`show_household`) and `is_admin` |
| GET, POST | `/transfer_chains` | admin | cache / write | Detected transfer chains; POST confirms or rejects one |
| POST | `/demo/toggle` | admin | write | Set demo mode to `{"enabled": bool}` (idempotent; no body flips, for older panels) |
| GET | `/demo/data` | all | cache | A generated demo dataset (invented data) |
| GET | `/budget_plan` | all (reduced) | cache | The plan for a month; non-admins get shared positions only |
| GET | `/transfer_plan` | admin | cache | Transfer plan for a month |
| GET | `/plan_vs_actual` | all (reduced) | cache | Plan vs actual for one cycle; non-admins without `positions` |
| GET | `/benchmark` | admin | cache | Benchmark comparisons from the bundled dataset |
| POST, DELETE | `/budget_plan/position` | admin | write | Create / update / delete a cost position |
| POST | `/budget_plan/income` | admin | write | Set one person's income entry |
| POST | `/budget_plan/import` | admin | write | Import a workbook by path (inside `allowlist_external_dirs` or the config dir) |
| POST | `/budget_plan/upload` | admin | write | Import an uploaded `.xlsx` (base64, max 5 MB, parsed in memory) |
| POST | `/budget_plan/import_url` | admin | **sheet** | Import a Google Sheets link: xlsx export built from the sheet id (`sheet_source.py`) |
| GET | `/home` | all (reduced) | cache | Home screen (`horizon`, `view`); see below |
| POST, PUT, DELETE | `/pots` | all (reduced) | write | Pot CRUD; non-admins only their own personal pots |
| POST | `/pots/carry` | admin | write | Accept / drop a pot's carry-over into the current week |
| GET, PUT | `/assignments` | admin | cache / write | Persons & accounts settings |
| GET, POST | `/contracts` | all (reduced) | cache / write | Contracts (non-admin: reduced aggregate view); POST adds one by hand (admin) |
| GET, POST | `/contracts/query` | all (reduced) | cache / **AI** | GET: is the AI search offered; POST (admin): question -> filter spec |
| PUT, DELETE | `/contracts/{series_id}` | admin | write | Edit a contract (`plan_position_id` links its bookings to a plan position); DELETE only manual contracts |
| POST | `/contract_overrides` | admin | write | Merge / split series, assign bookings |
| GET | `/reserves` | all (reduced) | cache | Monthly reserves; pot coverage for admins only |
| PUT | `/accounts/{key}/savings` | admin | write | Flag an account as savings account |
| GET | `/questions` | admin | cache | Open question cards |
| GET | `/questions/history` | admin | cache | Past categorisations |
| POST | `/questions/answer` | admin | write | Answer a merchant, contract, price or transfer card |
| GET, PUT | `/setup` | admin | cache / write | Setup wizard state; PUT also paydays, region, nicknames |
| GET | `/setup/payday_suggestions` | admin | cache | Payday suggestions from booked salaries |
| GET, POST | `/setup/pot_suggestions` | admin | cache / write | Pot suggestions (none from accounts without an owner); POST accepts a subset |
| GET, PUT | `/setup/split` | admin | cache / write | Split shares: per category (`category_overrides`) and of the custom model (`custom_ratios`); a key left out stays |
| GET, POST | `/setup/plan_prefill` | admin | cache / write | Plan positions proposed from detected contracts; POST accepts and links each contract to its position |
| GET, POST | `/setup/goals` | admin | cache / write | Savings goals |
| DELETE | `/setup/goals/{goal_id}` | admin | write | Delete a savings goal |
| GET, PUT | `/setup/points` | admin | cache / write | Optional helper entity incremented per awarded point |
| GET, PUT | `/setup/ai` | admin | cache / write | AI provider, model, key (write-only), monthly budget |
| POST | `/setup/ai/test` | admin | **AI** | One test call with a made-up merchant (counts as one call) |
| GET, PUT | `/setup/ai/consents` | admin | cache / write | AI consent per purpose |
| GET, PUT | `/plan_wizard` | admin | cache / write | Plan wizard state |
| GET | `/plan_wizard/gate` | admin | cache | Enough full cycles of history for the wizard? (`ready`, `cycles`, `ready_from`) |
| GET | `/plan_wizard/income_suggestions` | admin | cache | Income suggestions from booked salaries |
| PUT | `/plan_wizard/income` | admin | write | Store the wizard's income step |
| GET, POST | `/plan_wizard/fixed` | admin | cache / write | Fixed costs from detected contracts (same as `/setup/plan_prefill`) |
| GET | `/plan_wizard/result` | admin | cache | Wizard result summary |
| POST | `/plan_wizard/sheet_ideas` | admin | cache / **AI** / **sheet** | Sheet position names as ideas; AI only with `sheet_analysis` consent |
| GET, POST | `/labels` | all (reduced) | cache / write | Label catalogue (all); POST adds an own label (admin) |
| PUT, DELETE | `/labels/{label_id}` | admin | write | Rename / remove an own label |
| PUT | `/transactions/{ledger_id}/labels` | admin | write | Set the own labels of one booking |
| GET | `/refunds` | admin | cache | Open refund claims and proposals (#119) |
| GET, PUT, DELETE | `/refunds/{ledger_id}` | admin | cache / write | One booking's refund state; PUT assigns, DELETE resets |
| GET | `/history_import` | admin | cache | Accounts, batches and AI state for the history import |
| POST | `/history_import/preview` | admin | cache / **AI** | Parse a statement file; AI only for an unreadable layout with `history_import` consent |
| POST | `/history_import/commit` | admin | write | Store a preview's new rows |
| POST | `/history_import/undo` | admin | write | Remove an import batch |
| POST | `/ownership/correct` | admin | write | Owner correction for a booking or a merchant |
| POST | `/ownership/series` | admin | write | Decide a recurring series' owner once |
| GET, PUT | `/ownership/household-categories` | admin | cache / write | Categories treated as household on a `{P,H}` account |
| POST | `/ownership/ai-review` | admin | **AI** | Category + tendency for merchants (categorisation consent, monthly budget) |
| GET | `/review` | admin | cache | Reconciliation review steps |
| GET | `/review/report` | admin | cache | Review report |
| POST | `/review/start` | admin | write | Store the before-snapshot |
| POST | `/review/confirm` | admin | write | Confirm a group (writes the rule) |
| POST | `/review/link` | admin | write | Undo or restore one automatic PayPal pair |
| POST | `/review/ai` | admin | **AI** | AI review pass for the given groups |
| POST | `/review/complete` | admin | write | Store `reviewed_at` and the seen groups |

Home screen (`api/home.py`, `home.py`, `pots.py`, `cycle.py`):

- `GET /home?horizon=today|week|cycle|year&view=person|household[&demo=1]` - cache read only, never a
  bank call. The person comes from the logged-in HA user (account `ha_users`, matched by HA user id;
  only a legacy entry without an id still matches by name), never from a parameter; without a mapping `view=person` degrades to `household`. Household view shows shared
  pots in full and every person only as totals (`persons[]`). Contract: see
  `docs/concepts/20261027-2210-finance-visual-round/briefs/home-api-contract.md`.
  Identity fields, present on every view: `person` = `{id, name, display_name}` | null (`id`/`name`
  is the stable key, `display_name` the nickname from the persons config, falling back to `name`);
  `viewer_person` = the calling HA user's person key or null, **also in the household view** (and
  when `view=person` degraded to household), so the UI can always offer the person/household toggle.
  Person view only: `person_budget {budget, spent, remaining, source}` = the person's own Spielraum
  for the current cycle, plan sign, own items only. `source: "plan"` when the plan names the person
  and has income: `budget` = the pocket money the configured split leaves the person
  (`household.plan_split`, so after their part of the shared costs and their own ones) + their own
  buffers, never below 0; `spent` = own booked
  expenses in the cycle except categories an own fixed position already covers. `source: "contracts"`
  when that plan has an income but no costs: `budget` = the same income less the monthly cost of the
  person's contracts and their part of the shared ones (also sent as `income` and `fixed`), `spent` =
  everything else of their own plus their part of the other shared spending. `source: "history"`
  otherwise: `budget` = own income booked in the cycle (previous cycle if none yet; `income_window`
  `current` | `previous` says which), `spent` = all own booked expenses. `remaining = budget - spent`; transfers, chain bookings and pending items
  are excluded. The key is absent in the household view. (Demo payloads do not carry the new
  fields yet.)
  Horizons `cycle` / `year`: `fixed_costs_covered` (bool, `null` = unknown) compares the cycle's income
  with the plan's fixed costs, or with the known contracts while the plan names no costs;
  `plan_costs: false` says that it names none (absent without a plan).
  `cycle` also carries `household_start` / `household_end`, the household's cycle that
  `/household_summary` counts (in the person view `start` / `end` are the person's own cycle).
  Household view only: `unassigned {income, expenses}` = the cycle's booked money on accounts
  without an owner. It is in `totals` but never in a pot, `recent`, `next` or `did_you_know`.
  Individual bank bookings are admin only: `recent`, and the pending lines in `next` / `next_all` (cycle,
  year) and `week.upcoming.items`. Everybody else gets the expected recurring costs plus **one** row
  for all remaining pending lines, `{date (today), label: "", amount (sum), pending: true, count}`; a
  pending line that is an expected cost's own payment stays that cost. `next_total` and
  `week.upcoming.count` count the rows served; `week.upcoming.sum`, `projection` and the pots read
  every line for everybody.
- `POST|PUT|DELETE /pots` - pot CRUD. Admins manage every pot; other users only their own
  personal pots (also checked against the existing owner on update/delete, so a pot cannot be
  taken over). Ids are server-generated on create. `PUT` is a partial edit: a field the body leaves out
  (`account_key`, `account_keys`, `auto`, `carry_decisions`) keeps its stored value; one it sends, even `null`, wins. Pots are stored in `.storage/finance_dashboard_pots`.
  Bounds: 200 pots in all, 30 own pots per non-admin person (400 `too many pots`), 20 account keys and
  50 category keys of at most 64 characters per pot. A non-admin may bind a pot only to their own and
  the shared accounts (identity keys; 403 otherwise), and `carry_decisions` in a non-admin body are
  dropped (carry-over stays with the admin-only `POST /pots/carry`).
- `GET|PUT /assignments` (`api/assignments.py`, admin only, 403 `admin_required`) - the "Personen & Konten"
  settings. GET returns `persons` (name + `ha_users`), `ha_users` (id, name, is_admin, `suggested`,
  `reason` person|active_user|system|inactive), `accounts` (`key`, name, institution, `iban_last4`,
  `owner` person|shared|"", `household` bool, `owner_kind` open|person|person_household|household,
  `card_owners` `{last 4 digits: person}`, only kept for `shared` accounts)
  and `plan_persons`. PUT takes `{persons, accounts:[{key, owner, household?, card_owners?}]}` (`card_owners`: keys exactly 4 digits and values existing persons, else 400 `invalid_card_suffix`/`unknown_card_person`/`invalid_card_owners`; dropped when the account is not household-only) (`household: true` only
  with a person; `shared`/"" + household, or a non-boolean, is 400 `invalid_owner_set`/`invalid_household`),
  validates (unique names <= 40 chars, existing HA users, one person per user, owner shared or a
  person, known account keys; else 400 `{error, detail}`), stores `persons` in the config entry and
  writes `type`/`person`/`household_use`/`ha_users` onto the accounts (user-owned fields, kept on bank
  re-link) and, when an owner set or the set of person names changed, re-derives the stored bookings
  from the ledger (no bank call), so corrections naming a removed person stop counting at once.
  `/home` carries `setup {persons, user_mapped, accounts_total, accounts_assigned, pots}`.
- Demo mode (`manager.demo_mode`, or `demo=1`) serves the same payload from invented data
  (`demo.generate_demo_home`).

Contracts (`api/contracts.py`, details in `docs/dev/contracts/contracts-series-reserves.md`):
`GET /contracts`, `POST /contracts` (admin, add by hand, #117 D), `PUT|DELETE /contracts/{id}`
(admin; DELETE only for manual contracts), `POST /contract_overrides` (admin; merge / split /
booking assignment, #117 E/F), `GET /reserves`, `PUT /accounts/{key}/savings`.
`GET /contracts` also answers `viewer: {me, persons}` (resolves the owner filters "me" / "partner");
`?include=dismissed` (admin) adds `dismissed`, the series answered "Kein Vertrag" (#158).
Search and filters (#118): `contract_filter.py` (spec, `validate_spec`, `apply`, totals) is mirrored by
`frontend/fd-contract-filter.js`; both run `tests/fixtures/contract_filter_cases.json`.
`GET /contracts/query` -> `{available, usable, consented, remaining}` (offer the AI search? non-admins get `available: false`);
`POST /contracts/query` `{question}` -> `{spec, errors}` (admin only: 403 `admin_required`; purpose `contract_query` consent
required: 403 `consent_required`; `no_provider` / `budget_exhausted` 400; provider failure 502). The AI
returns a filter spec only; it is validated against the schema, valid parts are kept and dropped parts
are listed in `errors` (an unreadable answer gives `[{field: "_", reason: "unparsable"}]` and an empty
spec). The prompt holds the question plus allowed names only. Series carry `remittance` (up to 3 recent
purpose texts) for the search; non-admins get the reduced aggregate view without it. The page asks the
AI from the regular search field ("Mit KI fragen", consent dialog on first use); the answer card offers
"Rückgängig" to the filter it replaced; revoking lives in Settings (#156).
Counted figures: `/summary`, `/plan_vs_actual` and the `get_monthly_summary` service report one
income cycle (`period: {start, end, rule, anchor}`; `month`/`year` name the plan month it goes by,
always the month the year view files that cycle under, `month_of_cycle`; a requested month means the
cycle the year view gives that month, `windows_of_year`; a month without a cycle of its own answers
with the cycle holding its 15th, else the latest, under the month that owns it). `/plan_vs_actual`
also takes `cycle=current|previous` (the cycle detail's selection; `period.selected` says which one
was answered, `previous` falls back to `current` before the second known salary) and scales every
planned amount to the span's length past 35 days (`plan_scaled: true`). `/transactions`
returns the effective date for every row, `counted` and `movement` (reason) per row and
`totals: {income, expenses}` over the filtered rows by the same rule (`counted_transactions`, then
`net_counted` with the refund matcher's allocations: undated rows are out, a settlement credit lowers
its expense); `category` is what the booking counts under (a contract's category
wins, `own_category` keeps its own).

Questions (`api/questions.py`): pairs of a debit and a credit that match on amount (to the cent)
and date only are never linked but asked (`kind: "transfer"`, `id: "transfer:<chain id>"`, at most 5,
newest first, `choice: confirm|no`). Every booking on a card carries its `account_key`; the payload's
`accounts` map (`account_label.py`) names each account for the viewer: the user's own name or the
bank's product name (`name`), `institution`, `iban_last4`, the bank's `holder`, `owner_kind`, `person`,
`person_name` and `mine`. A card never shows the holder's name as the account's name. The user's own
name is `accounts[].custom_name` of `PUT /assignments` (Einstellungen → Konten; "" = the bank's name). Answering `category: "transfers"` for a merchant marks the
counterparty as an own account; it applies retroactively on every derive.
`GET /questions` puts contract and price-change cards (#117 B/G)
in front of the merchant cards (shared weekly quota); `POST /questions/answer` takes
`{id, type: "contract"|"price", answer}` besides the merchant answer. A merchant answer with
`reach: "booking"` also needs `bookings` (the card's `booking_refs`): only those still in "other" change
(`invalid_bookings` without them).

Ownership (`api/ownership.py`, all admin only, 403 `admin_required`; cache and merchant memory, never a
bank call; errors are 400 `{error, detail}`):
- `POST /ownership/correct` `{ledger_id, owner, reach}` - `owner` a person name, `"shared"` or `null`
  (undo); `reach` `"booking"` (this booking) or `"merchant"` (every booking of its merchant, "für alle
  von X merken"). Works for a booking of any category. Answers `{ledger_id, reach, owner, merchant}`.
  Errors `invalid_id`, `invalid_reach`, `invalid_owner`, `unknown_booking`, `no_merchant`.
- `POST /ownership/series` `{series_id, owner, ledger_ids?}` - decides a recurring series once
  (`ledger_ids` as `"<account_key>|<ledger_id>"`), on every account; `owner: null` forgets it.
- `GET|PUT /ownership/household-categories` - `{categories, defaults, available}`; PUT `{categories}`
  (`null` = defaults) sets the categories treated as household on a `{P,H}` account.
- `POST /ownership/ai-review` `{merchants: [merchant keys]}` - category + shared/personal tendency for
  those merchants in the monthly AI budget and only with the categorisation consent; answers
  `{asked, categorized, tendencies, skipped_budget, reason}` (`reason` `no_consent` |
  `provider_unusable` | `provider_rejected` (two merchants refused in a row, or the last one) | `unavailable` | null; a pass that stops half way keeps the
  answers it already has). An AI category never replaces a user rule.

Year view and benchmark (cache only, `year_view.py`, `benchmark.py`):
- `GET /home?horizon=year` (both views) -> `year`: `cycles[12]` `{month, year, start, end, current, future,
  merged (a month already over without a cycle of its own: its money is in the neighbouring cycle), before_history, spent, income, budget (that month's plan, null without a plan; scaled to the span's length for a span over 35 days), status, spent_shared}`
  (the household's consecutive cycles, each going by exactly one month: `windows_of_year`); `balance` `{income, expenses, saved, savings_rate, fixed,
  variable, through, cycles_counted}` year to date; `categories` top 8 `{category, amount, share,
  delta_prev?}` (`delta_prev` only with a complete prior year; `categories_scope` `own` | `shared`);
  `fixed_year` `{yearly, monthly, count, link: "contracts", items}`; `split` `{shared, persons: {name: total},
  open?, own?: {person, total, shared_share}}` (other persons as totals only; `shared_share` charges each cycle's shared spending by the
  configured split model, as the split card does); `outliers` `{count, total,
  items}` (items admin only, each with `ledger_id`, `owner`, `owner_source`, `owner_confidence`);
  `vs_last_year` `{through, spent, spent_last_year, delta, delta_pct, income(_last_year), saved(_last_year)}`
  **only present** when every counted account has bookings from before the prior-year window opens;
  `benchmark_teaser` (admin, top 3 deviations), `reviewed_at`, `review_hint` `{open_groups, open_amount}`
  (admin, only when new unreviewed groups sum to >= 100 EUR or > 2 % of the year's expenses).
  Household cycle/year payloads also carry `settlement` `{start, end, balances: {person: {owes_household,
  household_owes, net}}}` (net > 0: the person owes the household).
- `GET /benchmark` (admin): `comparisons` ordered by relative deviation, each with the dataset labels
  (`statistic`, `source`, `survey_year`, `level`) plus `basis` (`actual` | `plan`), `user_value`, `actual_value`,
  `plan_value`, `deviation_pct`, `position` (0..1, 0.5 typical), `band` (`below` | `typical` | `above`, +-10 %),
  `extrapolated`, `months_covered`; top-level `basis` `{year, months_covered, extrapolated, has_actual}`, `teaser`.

Reconciliation review (`review.py`, `api/review.py`, admin only, cache only; `?demo=1` answers from the demo
household and stores nothing):
- `GET /review[?since=last]` -> `{steps: [acc, links, fixed, owner, cat, check], start_step, window, reviewed_at,
  threshold}`; a step is `{id, open_count, auto_count, new_count, open_amount, group_ids, groups}`; a group is
  `{group_id "<kind>:<key>", kind series|merchant|category|account|chain|position|link|paypal, label, amount, count,
  owner, source, confidence, reason, auto (confidence >= 85), confirmed, category, bookings[<=20 with ledger_id,
  owner, owner_source, owner_confidence]}`. `check` carries `criteria` `accounts, open_ownership (>50 EUR),
  transfers, reconcile (difference to the cent + group ids), plan (shortfalls)` and `ok`.
- `POST /review/start` stores the before-snapshot (idempotent); `POST /review/confirm` `{group_id, kind, owner?,
  category?, confirmed? (chain), suspended? (position)}` writes the rule (merchant rule / series decision /
  contract category / booking rules / account or plan position owner) and marks the group done at 95, owner and
  category each for itself; a `category:` group is never marked (its answer goes to the bookings shown). An
  answer the group cannot keep is 400 `invalid_body`, category `other` is `invalid_category`; `POST /review/ai` `{group_ids}` runs the AI review pass for
  those groups' merchants (consent + monthly budget; `reason` when refused) and returns `{..., groups}`;
  `POST /review/complete` stores `reviewed_at` and the seen groups.
- `POST /review/link` `{booking "<account_key>|<ledger_id>" of the bank debit, action reject|restore}` undoes one
  automatic PayPal pair (kind `paypal`): rejected, the debit and its PayPal line both count, a funding credit in the
  pair stays a top-up. Stored in the merchant
  memory, stamped `_paypal_link_rejected` when the ledger is derived.
- `GET /review/report` -> `{hh_year, hh_cycle (plan vs actual per position), p_year, p_cycle (full detail for the
  viewer, totals for others), settle {cycle, year}, diff (before/after/delta), reviewed_at}`. "Year" is the same
  span everywhere in the review (groups, snapshots, `settle.year`, `diff`): the cycles the year view counts
  (`year_view.year_span`), so a December salary opens January's cycle here too, and a cycle the ledger starts
  in the middle of (`before_history`) is left out of both. While no cycle counts yet, the begun ones stand in.
- `GET /transactions` (admin) rows carry `ledger_id` (`"<account_key>|<id>"`, accepted by `/ownership/correct`),
  `owner` (`"shared"` | person | `""`), `owner_source`, `owner_confidence`.

## AI consent and spreadsheet ideas

AI consent is per purpose (`ai_consent.py`, own store `finance_dashboard.ai_consent`). It fails closed:
a missing or unreadable file means no consent, and a change to an unreadable one is refused (409
`storage_read_only`). The legacy wizard flag `ai_opt_in` never grants anything; on a first load
without a store it only makes `categorize` read `reconsent: true`, so the settings ask. Purposes: `categorize`
(`recurring`: merchant + remittance text of unclassified transactions, stays granted; the answer is the
category plus a shared/personal tendency per merchant, same call; the purpose has `version: 2`, so an
older grant reads `granted: false, reconsent: true` until the user grants it again) and
`history_import` (`once`: see below), `contract_query` (`recurring`: the contracts-search question plus names of
categories, labels and persons, never amounts, IBANs, dates or bookings) and
`sheet_analysis` (`once`: names of budget-sheet positions local matching could not place, household
names masked; consumed by the first analysis that gets a real AI answer). `manager/_questions.py` gates the categorisation
pass on `async_granted(hass, "categorize")`, read again before every single call: a revoke stops a
running pass.

- `GET /setup/ai/consents` (admin) -> `{consents: {purpose: {granted, reconsent, version, mode,
  granted_at, used_at}},
  purposes: {purpose: {mode, pros: [i18n key x<=3], risks: [i18n key x<=3]}}}`.
- `PUT /setup/ai/consents` (admin) body `{purpose, granted: bool}` -> same payload; unknown purpose
  or non-boolean -> 400 `invalid_body`.
- `POST /plan_wizard/sheet_ideas` (admin) body `{content_base64}` or `{url}` (Google Sheets, URL
  built from the sheet id only). Reads position **names** only (amounts ignored), matches them
  locally against recurring series (`recurring.detect_series`) and category names/spend in the
  cached ledger, never a bank call, never writes the plan. Response
  `{ideas: [{name, matched: "series"|"category"|"ai"|null, series_id, category, amount (monthly,
  plan sign, from ledger data only, else null), kind: "fixed"|"pot"|"reserve"|null}],
  needs_consent, ai_used}`. Unmatched names go to the AI only with `sheet_analysis` consent (names
  only, one batched call, counts against the monthly budget); without it `needs_consent` is true
  and no call is made.

## Booking-history import (#121)

Optional, admin only, never a bank call. `history_import.py` (pure: reader, column guess, validation,
duplicate check, AI prompt/answer parsing), `api/history_import.py` (endpoints), `Ledger.add_import_batch`
/ `remove_import_batch` (`data_store.py`), manager methods in `manager/_persistence.py`.

- Local first: CSV (`;,	|` sniffed, cp1252/UTF-8) and XLSX (first sheet) are mapped by header synonyms
  (de/en, preamble lines skipped, `Soll`/`Haben` or a signed `Betrag`). PDF statements (#147): text
  extracted locally with `pypdf` (layout mode, empty-password encryption opened, max 300 pages, no OCR);
  `rows_from_pdf_lines` takes every line that starts with a booking date (year-less `01.03.` gets the year
  from the statement's latest full date) and ends with an amount (a running balance after it is ignored),
  the next up to 3 lines are its purpose; balance/carry-over lines are skipped. A PDF whose amounts carry
  no debit marker (`-`, trailing `-`, `S`) is not guessed: it counts as unreadable and goes the AI way
  below. Errors `pdf_encrypted`, `pdf_no_text` (scan), `pdf_unavailable`. Only a file with no
  recognisable columns or booking lines can go to the AI: purpose
  `history_import` (`once`), IBANs, card numbers (4-4-4-4, 4-6-5), labelled account numbers
  (`Konto`, `Kto`, `BLZ`, `Account`, `Karte`) and long numbers masked by `mask_sensitive`, one call per 100 lines
  (max 12), refused up front when the monthly budget cannot cover all calls. The AI returns a JSON
  array of `{date, amount (expense negative), counterparty, text, currency}`; local and AI rows pass the
  same `validate_rows`. Invalid rows are listed with line + reason, never dropped silently.
- `GET /history_import` -> `{allowed, accounts[{key,name,iban_masked}], batches[{id,at,method,count,first,last,account_key}], ai{usable,consented,remaining}}`.
- `POST /history_import/preview` `{content_base64, account_key, use_ai?}` -> `{preview_id, method, summary{new,duplicate,overlap,invalid,total,window_start}, rows[{line,date,amount,counterparty,text,currency,status}], invalid[{line,reason,raw}]}`;
  or `{needs_ai: true, calls, ai}` when the layout is unreadable and `use_ai` is not set. Rows wait in memory
  (30 min, max 3 previews), nothing is stored. Errors (400 `{error, detail}` unless noted): `empty`, `too_large`
  (over 5 MB, or an xlsx too large once unpacked), `too_many_rows`, `too_many_columns`, `unreadable`,
  `xlsx_unavailable`, `pdf_unavailable`, `pdf_encrypted`, `pdf_no_text`, `too_large_for_ai` (more than 12 AI
  calls), `consent_required`, `no_provider`, `budget_exhausted`, `unknown_account`; `unparsable` and provider
  errors 502; `import_unavailable` 409 (demo).
- Row status: `duplicate` = the ledger already holds the same booking by the rule `reconcile_imports` uses (`import_match`: equal amount, dates within +-2 days, one normalised counterparty contained in the other, the counterparty read by sign (creditor of a debit, debtor of a credit); a missing counterparty only matches on the same day; one-to-one, nearest day first);
  `overlap` = inside the bank fetch window (last 90 days, `fetch_window_start`), so the bank's data wins; `new` = older. Only `new` is stored, re-classified against the ledger at commit.
- `POST /history_import/commit` `{preview_id}` -> `{batch_id, added}` (`added` = rows the batch keeps after the commit's own `reconcile_imports`). Rows become ledger entries tagged
  `_source = "import:<batch_id>"`, `_ledger_id = imp:<batch>:<n>`; the ledger meta keeps `import_batches`.
  Imported rows survive `ingest` and the raw-archive rebuild (`merge_uncovered`) unless the bank wins afterwards: `Ledger.reconcile_imports` drops an imported row that a bank row covers (the preview's `import_match` rule; batch `count` falls, `removed_by_bank` rises). A bank row the commit's preview matched to a `duplicate` file row is kept in the batch's `covers` (ledger ids, never returned by the API) and covers no imported row, or it would swallow the `new` twin a day or two off. They do not move
  `last_booked_date` / `first_booked_date` (fetch window, backfill, plan wizard). Parsing runs in the executor; the one-time consent is spent before the AI call.
- Commit errors: `preview_expired` 404 (older than 30 min or pushed out), `unknown_account` 400,
  `nothing_to_import` 400 (no `new` row left), `import_unavailable` 409 (demo).
- `POST /history_import/undo` `{batch_id}` removes the whole batch; an unknown id is 404 `unknown_batch`.
- Frontend: `fd-history-import.js`, embedded as settings section `history`.

Options flow (`init`): `raw_retention_days`, `show_household`, `demo_mode`,
`enable_total_balance_sensor`. There is no refresh interval (no polling); the split model is the
`select.fd_split_model` entity (a stored `split_model` option stays its default).
