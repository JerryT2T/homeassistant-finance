# Architecture

Read this before touching the manager, storage, config flow, API or frontend.

## Layout

```
custom_components/finance_dashboard/
├── __init__.py            # Setup, services, restart handling, daily scheduled refresh
├── config_flow.py         # `user` (application id + key), BankSubentryFlow, reconfigure, options
├── connect.py             # Bank connect: PSU redirect via my.home-assistant.io, code exchange
├── const.py, runtime.py   # Constants, categories, service names; per-entry runtime data
├── manager/               # Orchestrator: __init__ (cache reads), _refresh, _persistence, _banks,
│                          #   _ownership, _questions, _review
├── fetch_budget.py        # Per-bank fetch budget (pure logic, injectable time)
├── data_store.py, storage_guard.py, reprocess.py, taxonomy_migration.py   # Encrypted storage,
│                          #   unreadable-store guard, raw → ledger replay, slug migration
├── enablebanking_client.py, credential_manager.py   # API client (JWT RS256), Fernet + audit
├── account_identity.py, own_accounts.py, iban_mask.py   # IBAN-based key, own accounts, masking
├── balances.py, balance_statistics.py   # Balance series, long-term statistics import
├── coordinator.py         # DataUpdateCoordinator, cache-only reads
├── entity.py, sensor.py, button.py, number.py, select.py   # Entities and devices
├── diagnostics.py, repairs.py, panel.py, events.py, notify.py, points_target.py, freshness.py
├── counted.py (the one counting rule), tx_dates.py, cycle.py, household_summary.py, year_view.py
├── categorizer.py, life_areas.py, merchants.py, labels.py, questions.py, text_norm.py
├── ownership.py, plan_match.py, household.py, household_settle.py, transfer_plan.py,
│   transfer_detector.py, settlement.py
├── recurring.py, series_confidence.py, contract_kind.py, contracts.py, contract_filter.py
├── refund_matcher.py, refund_store.py, budget_limits.py, pots.py, savings_goals.py
├── budget_plan.py, spreadsheet_import.py, sheet_source.py, plan_prefill.py, plan_ideas.py
├── setup_wizard.py, plan_wizard.py, home.py, review.py, benchmark.py, export.py, demo.py
├── ai_provider.py, ai_consent.py   # Opt-in AI: provider, budget, merchant cache; per-purpose consent
├── history_import.py, import_match.py, number_parse.py   # Statement-file history import
├── api/                   # HTTP views: data, refresh, demo, home, household, plan, plan_wizard,
│                          #   plan_ideas, setup, assignments, ownership, questions, review,
│                          #   contracts, labels, refunds, ai_consent, history_import, _helpers
└── frontend/              # One web-component kit, panel + cards
```

## Config flow

1. `user`: Enable Banking application id + RSA private key, validated live.
2. Banks are added as **config subentries** (`BankSubentryFlow`, `connect.py`): ASPSP choice, PSU
   redirect through `my.home-assistant.io`, code exchange, test call, account assignment
   (personal vs. shared).
3. Reconfigure flow (credentials) and options flow (total-balance sensor, demo mode,
   `raw_retention_days`, `show_household`). The daily refresh time (`daily_refresh_*`) is read but
   not offered in the UI yet; it stays at the 06:30 default.
4. Reauth flow (`reauth_confirm`, same credentials form): setup raises `ConfigEntryAuthFailed`
   when the stored key is missing or cannot be parsed; a refresh in which every bank that was
   called answered 401/403 probes the quota-free `/aspsps` catalog once and, if that is rejected
   too, starts reauth instead of marking each bank's consent expired. When the rejection's `Date`
   header shows the local clock off by more than `CLOCK_SKEW_TOLERANCE_SECONDS` (30), the client
   raises `ClockSkewError`: the refresh raises the `clock_skew` repair instead of a reauth, and the
   flows report `clock_skew` instead of `invalid_credentials`. One bank reporting the skew is
   enough for the probe; if the probe proves nothing (network), the repair uses the bank's own
   skew and that consent is not marked. A bank's own rejection of a consent
   is kept in ledger meta `consent_errors` (per bank, for the `valid_until` it applied to) until
   the consent is renewed or any account of that bank is fetched; a rejected account next to one
   that answered never marks the consent. Meanwhile the bank's `consent_state` is `expired`, which
   never gates a fetch. Removing a bank deletes its consent repairs.

## Refresh and rate limit (per bank)

`fetch_budget.py` holds the budget per bank (ASPSP), never global:
- Background calls (no PSU headers) are counted per account per local day; the scheduled daily
  refresh may use at most `SCHEDULED_BACKGROUND_SHARE` of the limit. That share is counted on its
  own (`scheduled_today`): an earlier button press or service call does not cancel the daily
  refresh, only the bank's whole limit does. A second scheduled run on the same day is skipped
  quietly (`scheduled_done`, not reported as a rate limit).
- Attended calls (PSU headers from a real request) are uncapped, never gated on a block, only
  debounced (`ATTENDED_DEBOUNCE_SECONDS`). `Psu-Ip-Address` is the request's remote address and
  `Psu-User-Agent` the request's own `User-Agent` header (dropped when absent or malformed); the
  integration never sends a UA of its own.
- A 429 blocks that bank's background access for `RATE_LIMIT_BACKOFF_HOURS` (6h; 15 min after an
  attended 429; `Retry-After` when sent); other banks are unaffected. A later 429 only ever
  extends a running block, never shortens it. State is persisted across restarts.

Flow: "Neu importieren" -> `POST /api/finance_dashboard/refresh` (attended, PSU headers from the
request) starts a background task and returns `{ok, started, status}` at once ->
`manager.async_refresh_transactions()` (lock-guarded) -> balances + transactions per
bank in one round -> stats written to cache -> coordinator pushes to entities -> notification pass.
The panel polls `GET /refresh_status` (cache only) until `import.running` is false and reports
`import.outcome`; a panel opened meanwhile follows the same import, a second POST joins it. An unload (reload,
disable) cancels a running import: `async_shutdown` stops the fetch, waits for it and for a rebuild
or history import holding `_refresh_lock`, saves once and closes the ledger, so the next manager
never shares the file; the run's outcome is `interrupted`, bookings and balances already fetched are kept.
New bookings wait in the ledger meta (`unannounced`) until a run gets to its end, which fires their
`transaction_new`; the 60 s debounce of a bank the run did not finish is taken back, so the import can be
repeated at once. The `refresh_transactions` service and the refresh button call
the manager directly, without a request and so as background fetches. Cache-read endpoints (`/balances`, `/transactions`, `/summary`, `/refresh_status`)
never hit the bank.

### Fetch triggers

Imports are rate limited, so page views and re-processing must never cost a call. The server
enforces this; the frontend is not trusted to behave.

| Trigger | Calls the bank? | Notes |
|---|---|---|
| "Neu importieren" (`POST /refresh` with body `{"trigger": "user_import"}`, admin) | yes, attended | A POST without that body is rejected with HTTP 400 `explicit_trigger_required` before any client is built |
| `refresh_transactions` / `refresh_accounts` service, refresh button entity | yes | Explicit user/automation action; no PSU IP -> background, capped (both go through `fetch_budget`; `refresh_accounts` merges details into the stored record, so the account key never moves) |
| Setup bootstrap (config flow, setup wizard) | yes, attended | Part of connecting a bank |
| Scheduled daily refresh (`daily_refresh_*`) | yes, background | Exactly one per day |
| Panel open, page views, every HTTP GET | never | Cache reads only |
| "Aktualisieren" (`POST /reprocess`, `reprocess_data` service) | never | Replays stored raw data |
| Coordinator refresh / entity updates | never | Cache reads only |

`refresh_status` still carries `auto_refresh_on_open` (always `false`) and
`auto_refresh_max_age_seconds` (always `0`) for older frontends; the options were removed.
`tests/test_fetch_triggers.py` pins this, including an AST check that only the known trigger
modules reference the live-fetch methods.

## Storage

`data_store.py`: every store is HA `Store` with a Fernet-encrypted payload (key from the credential
manager), versioned with a migrate hook. JSON serialisation (orjson) runs on the event loop;
Fernet encryption, decryption and parsing run in the executor. The on-disk envelope is unchanged.
- **Raw layer**: every bank response unaltered, immutable snapshots, one store per month. Kept
  forever by default (option `raw_retention_days`, 0 = lifelong). Each snapshot carries replay
  metadata (`account_key`, `fetch_id`, `date_from`); a `transactions_window` snapshot closes a fetch
  with its `truncated` flag. A flush keeps unwritten snapshots queued and never overwrites a month
  it cannot decrypt: new snapshots go to `<month>_recovered` and a `raw_archive_unreadable` repair
  names the file. A full read without an unreadable month ("Aktualisieren") clears it.
- **Ledger layer**: processed, deduplicated per-account transactions and balance time series,
  lifelong (no pruning, no cap). Categories, summaries and splits are derived, never stored here.
  A fetch is evidence only for the span the bank reported: a bank that answers a long request
  with less history never erases older ledger entries.
- **Reprocessing** (`reprocess.py`): `PROCESSING_VERSION` (const) versions the raw → ledger
  processing. Bump it with every change to normalisation, ingest or transaction identity. On
  start, a ledger written by another version is rebuilt by replaying the raw archive through the
  live code path (no bank call); the old ledger is saved to `…_ledger_backup_v<old>_<UTC stamp>`
  first (the last three are kept, plus the newest one taken across a version change, so repeated
  "Aktualisieren" never removes the pre-upgrade copy; listed in ledger meta `ledger_backups`), and
  an unreadable or missing archive month is skipped (with no readable snapshot at all the rebuild
  aborts). A rebuild that lost a month takes no window as proof that a booking is gone, and keeps
  the old ledger's pending rows and that month's balance points. Otherwise an old booked row
  the rebuild lacks is dropped only when an untruncated archived window spanning its date left it out, or when the rebuild holds a
  booking with the same amount and currency no old row claims, dated the same or within
  `REIDENTIFY_DAYS` (7; changed identity and date, exact dates claimed first); every other row,
  e.g. one whose snapshot was lost, is carried over. Stats report `carried`, `dropped` and
  `renamed`. A dropped row matched to its re-identified successor (also one dropped inside an
  untruncated window, matched against what the carried rows left) takes its one-off answers,
  series membership, labels, manual refunds, contract assignments, hand-assigned settlements and
  transfer decisions (a chain's id is recomputed from the new ids) along: the old→new ids go
  to ledger meta `lid_renames` with the rebuilt ledger and are cleared once every store has
  followed, so a crash halfway is retried at the next start. Imported rows are never renamed.
  Service `reprocess_data` forces it.
- **Unreadable plain stores** (`storage_guard.py`): a budget plan, merchant memory, contract store
  or contract-overrides store whose file cannot be read (OS error, file from a newer version) runs
  on an empty in-memory state, refuses every save with `StorageReadOnlyError` (checked before
  anything is edited; HTTP 409 `storage_read_only` on the plan, question, owner, review, contract
  and label endpoints alike) and raises a `storage_read_only` repair; the AI pass is skipped
  meanwhile. The file is kept. Background contract saves (learned aliases, notified markers) are
  skipped instead of raised: they stay in memory, so no page load overwrites the file and no
  event fires twice before a restart.
- **Data-version cache** (`manager/_derived.py`): contract detection, the refund matcher, the
  counted view, the movement reasons and the booking list's netted totals are built once per data
  version and served as copies. The key holds `_derive_version` (every re-derive),
  `_contract_cat_rev` (contract categories rewritten in place), the label / refund stores'
  `revision` (bumped inside their own saves), the ledger list, accounts, transfer overrides and
  the day; the contract list also keys on the contract store's state. Read the key in the same
  synchronous step as the build. `GET /home` reads contracts with `persist=False`: it never
  saves. Demo mode
  bypasses it. A new input to one of these views must become part of that key.
- **History backfill**: the first attended fetch of an account per bank session requests
  `HISTORY_BACKFILL_DAYS` (3650 → 730 → 365 → 90, stepping down on HTTP 400/422, a timeout or a
  5xx). Background fetches never backfill (each rejected window would spend the 4/day cap). Later
  fetches are incremental. A bank too slow for the long window is asked for it again after
  `BACKFILL_RETRY_DAYS`; when no step succeeds the same round falls back to the incremental window.
- **Broken-off fetches**: a failure on a later transaction page keeps the pages before it (ingested
  merge-only); `ledger.meta["refetch_from"]` makes the next window cover the hole; during a backfill
  it also steps the window down. An attended GET
  is retried once on 502/503/504, timeout or connection loss; a background call never (it would
  spend the cap). Bank errors are kept per account (`fetch_budget`), so one account's success never
  clears a sibling's; a run is `rate_limited` only when no account was fetched, else `partial`.

## Entities and devices

One device per bank and per account (`entity.py`). Per account: balance, available balance,
last-update sensors (`sensor.py`). Per bank: consent valid-until, consent state, budget used,
blocked-until, last error. One refresh button on the main device (`button.py`, admin only, a
background fetch). Aggregates: total balance, monthly summary. Balance history is imported as long-term statistics (`balance_statistics.py`).
`diagnostics.py` redacts financial data. See `entities-and-services.md`.

## Frontend

One kit (`finance-dashboard-kit.js`, `fd-*` components), see `docs/ARCHITECTURE-FRONTEND.md`.
- Sidebar panel via `panel_custom`, open to every household member (`panel.py`,
  `require_admin=False`); each endpoint gates itself and non-admins get reduced answers.
- Cards auto-loaded through `frontend.add_extra_js_url`, no manual resource entry.
- One screen (`fd-home`, horizon segment and Person/Haushalt switch) plus full-screen subpages, no
  tab bar; see `docs/ARCHITECTURE-FRONTEND.md`.

## Distribution

HACS only (`hacs.json`). There is no companion add-on and no payload sync.

## Frontend dev harness

`scripts/dev/panel_harness.py` (stdlib only, never loaded by the integration) serves `custom_components/finance_dashboard/frontend/` and answers `/api/finance_dashboard/*` from `demo.py` (`home`, `review`, `review/report`, `benchmark`; other reads `{}`, writes `{"ok": true}`). It needs the repo venv (Home Assistant importable); on Windows `fcntl`/`resource` are stubbed.

```
python scripts/dev/panel_harness.py --port 8765
http://localhost:8765/?el=fd-home&width=375&theme=dark&lang=en&admin=1
```

The bar on top toggles the element (`fd-home`, `fd-benchmark`, ...), admin/member, de/en, light/dark and the stage width (375 / 768 / 1100); the same keys work as URL parameters. `fd-navigate`, `fd-toast` and `fd-demo-toggle` are shown in the bar. The Jahr tab (`Start` > `Jahr`) renders from `GET /home?horizon=year`; the demo has no settlement balances, set `d._data.settlement` in the console to see the Ausgleich card.
