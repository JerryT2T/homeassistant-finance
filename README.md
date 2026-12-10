# Finance Dashboard for Home Assistant

**Your personal finance command center — right inside Home Assistant.**

**Version: 0.48.0**

> [!WARNING]
> **Alpha — not recommended for use.** Finance is under active redesign. Features, data model and storage format may change without migration, and things may break. Do not rely on it for your real finances yet.

[![Version](https://img.shields.io/github/v/release/JerryT2T/homeassistant-finance?style=flat-square)](https://github.com/JerryT2T/homeassistant-finance/releases)
[![License](https://img.shields.io/badge/license-MIT-green?style=flat-square)](LICENSE)
[![HACS](https://img.shields.io/badge/HACS-compatible-orange?style=flat-square)](https://hacs.xyz)
[![CI](https://img.shields.io/github/actions/workflow/status/JerryT2T/homeassistant-finance/validate.yml?style=flat-square&label=CI)](https://github.com/JerryT2T/homeassistant-finance/actions)
[![HA](https://img.shields.io/badge/Home%20Assistant-2026.3+-41BDF5?style=flat-square&logo=homeassistant&logoColor=white)](https://www.home-assistant.io)

<!-- TODO: Add screenshot of the Finance Dashboard sidebar panel -->

## Table of Contents

- [What is this?](#-what-is-this)
- [Features](#-features)
- [Getting Started](#-getting-started)
- [How to Use](#-how-to-use)
- [Architecture](#-architecture)
- [Security](#-security)
- [Contributing](#-contributing)
- [License](#-license)

## 💡 What is this?

Finance Dashboard connects your bank accounts to Home Assistant via [Enable Banking](https://enablebanking.com) (PSD2 Open Banking), giving you a real-time overview of balances, transactions, and household budgets. Track spending across multiple people, auto-categorize transactions, and see where your money goes — all from your HA dashboard, with banking-grade security.

## ✨ Features

- 🏦 **Live Banking Data** — Connect European banks via the Enable Banking PSD2 API (free restricted mode for your own accounts); one scheduled refresh per day plus imports you trigger yourself, no polling
- 🏠 **Home View** — Today, week, income cycle and year at a glance, with virtual pots and a "free to spend" figure per person
- 🧾 **Budget Plan** — Cost positions with an owner and income per person, compared against the real bookings (plan vs. actual); import from an `.xlsx` workbook or a Google Sheets link
- 📑 **Contracts** — Recurring payments of any interval detected as contracts, with payment history, notice deadlines and an optional AI search
- 📊 **Categorisation** — Rules plus a learned merchant memory; an optional AI tail (Home Assistant AI first, or your own xAI / Anthropic / OpenAI key) with per-purpose consent and a monthly call budget
- 👥 **Multi-Person Households** — Account owners, ownership corrections and rules, configurable split models for any number of household members
- 📥 **History Import** — Older bookings from a CSV, XLSX or PDF bank statement (read locally)
- 🔒 **Banking-Grade Security** — Fernet encryption, short-lived signed JWTs, session timeouts, audit trail
- 📱 **Sidebar Panel** — Dedicated finance overview accessible from the HA sidebar, also for non-admin household members (aggregates only)
- 🎴 **Lovelace Cards** — Balance and transactions card, data-freshness status chip, split and remainder config, and drag-and-drop categorisation (admin only)
- 🔄 **HACS Distribution** — Install and update through HACS
- 🌍 **Multilingual** — English and German translations included
- 🤖 **HA Automations** — Events for new transactions, balance changes, exceeded budgets, new recurring payments, notice deadlines, exceptions, the weekly digest and points; services for refresh, balances, cycle summary and CSV export

## 🚀 Getting Started

### Prerequisites

- Home Assistant 2026.3 or newer
- [HACS](https://hacs.xyz) installed
- A free [Enable Banking](https://enablebanking.com) application in restricted mode (links only your own accounts, non-commercial use)
- A bank supported by Enable Banking (e.g. DKB)

### Installation via HACS

HACS is the only supported install path. The integration is not yet in the HACS default list, so add it as a custom repository first.

1. Open HACS in Home Assistant
2. Open the three-dot menu → **Custom repositories**
3. Add `https://github.com/JerryT2T/homeassistant-finance` with category **Integration**
4. Search for **Finance** in HACS and download it
5. Restart Home Assistant
6. Go to **Settings → Devices & services → Add integration** and select **Finance**

Updates are offered by HACS whenever a new GitHub Release is published.

> **Upgrading from the old companion add-on?** This repository no longer ships an add-on (app). If it is still listed under **Settings → Apps → App store → ⋮ → Repositories** (shown as `unknown`), remove it there.

The sidebar panel and the Lovelace cards ship inside the integration and load automatically — no Lovelace resource needs to be added.

## 📖 How to Use

### 1. Create an Enable Banking application

1. Sign up at the [Enable Banking control panel](https://enablebanking.com/cp/applications)
2. Create a production application in restricted mode and download its RSA private key
3. Register the redirect URL `https://my.home-assistant.io/redirect/oauth`

### 2. Configure the Integration

1. Go to **Settings** → **Devices & Services** → **Add Integration** and select **Finance**
2. Enter the application ID and paste the private key
3. On the integration page choose **Add bank**, pick country and bank, and approve access in your banking app
4. Repeat step 3 for every bank. When a bank's consent nears expiry, a repair notice links to **Reconfigure** for that bank

### 3. View Your Finances

- **Sidebar**: Click the Finance Dashboard icon in the HA sidebar for the full overview
- **Lovelace Card**: Add a `custom:finance-dashboard-card` to any dashboard

```yaml
type: custom:finance-dashboard-card
show_transactions: true
max_transactions: 5
```

#### Keeping the data current

Banks cap PSD2 account access at four fetches per 24h — but only for requests
made while you are *not* in session. Anything you trigger yourself (the
"Neu importieren" button) carries PSU headers, counts as attended, and is not
capped. Opening the dashboard or pressing "Aktualisieren" never calls the bank;
they only read or re-process stored data.

The scheduled daily refresh (06:30), the **Refresh** button entity on the
device page and the `refresh_transactions` / `refresh_accounts` services run
without a user session: each of them spends one of the bank's four background
fetches. To fetch by hand, use "Neu importieren" in the panel instead.

### 4. Use in Automations

The built-in daily refresh already fetches once a day; do not add a second
scheduled `refresh_transactions` call, it would spend another of the bank's
four background fetches. Its time is fixed at 06:30 and cannot be changed from
the UI yet. Build your automations on what the integration reports instead: in the automation
editor add a device trigger and pick the device **Finance Dashboard** (for example "Category over its
budget", optionally for one category). In YAML:

```yaml
# Notify when a category exceeds its budget in the current income cycle
automation:
  - alias: "Finance budget exceeded"
    trigger:
      - platform: device
        domain: finance_dashboard
        device_id: 0123456789abcdef0123456789abcdef # the editor fills this in
        type: budget_exceeded
    action:
      - service: notify.notify
        data:
          message: "Budget exceeded: {{ trigger.event.data.category }}"
```

Every trigger is also a plain event for `platform: event` triggers:

| Event type | Fires when | Key fields |
|---|---|---|
| `finance_dashboard_transaction_new` | an import adds a recent booking (an account's first import and old history stay silent) | `amount`, `creditor` (payee, or payer of incoming money), `category`, `account_name`, `account_key`, `date` |
| `finance_dashboard_balance_changed` | a balance moved by at least 1 EUR | `account_name`, `account_key`, `old_balance`, `new_balance`, `change` |
| `finance_dashboard_budget_exceeded` | a category passes its limit in the income cycle | `category`, `limit`, `actual`, `overshoot` |
| `finance_dashboard_recurring_detected` | a new recurring payment is confirmed | `creditor`, `amount`, `frequency` |
| `finance_dashboard_notice_due` | a contract's notice deadline is within 30 days | `display_name`, `deadline`, `days_left`, `owner` |
| `finance_dashboard_exception` | something looks off (large debit, double charge, missing salary, …) | `kind`, `person`, `merchant`, `amount`, `date` |
| `finance_dashboard_weekly_digest` | once a week, when the digest is on | `week`, `status`, `top_changes`, `questions_open`, `text` |
| `finance_dashboard_points_awarded` | every seventh question a person answers | `user_id`, `person`, `points`, `answered_total` |

`account_key` is a stable id per account, a hash and not an IBAN: use it instead of the name, which
may not be unique.

The full payloads are in [docs/dev/entities-and-services.md](docs/dev/entities-and-services.md#events).

**Keep financial data out of the recorder.** Home Assistant's recorder stores
every event with its payload in plain text, outside Finance's encryption. Add
this to `configuration.yaml` to keep the events that carry amounts, balances or
names out of the database:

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

Excluded events still trigger your automations; they are only not written to
the history.

## 🏗 Architecture

```
┌─────────────────────────────────────────────────┐
│                 Home Assistant                   │
│                                                  │
│  ┌──────────────┐  ┌─────────────────────────┐  │
│  │  Sidebar      │  │  Lovelace Card          │  │
│  │  Panel (JS)   │  │  (JS Web Component)     │  │
│  └──────┬───────┘  └──────────┬──────────────┘  │
│         │     HTTP API         │                 │
│  ┌──────┴──────────────────────┴──────────────┐  │
│  │         Finance Dashboard Integration       │  │
│  │  ┌──────────┐ ┌────────────┐ ┌──────────┐  │  │
│  │  │ Manager  │ │ Categorizer│ │ Cred Mgr │  │  │
│  │  └────┬─────┘ └────────────┘ └──┬───────┘  │  │
│  │       │                          │          │  │
│  │  ┌────┴──────────────────────────┴───────┐  │  │
│  │  │     Enable Banking API Client         │  │  │
│  │  └────────────────┬──────────────────────┘  │  │
│  └───────────────────┼─────────────────────────┘  │
│                      │                            │
└──────────────────────┼─────────────────────────┘
                       │ HTTPS
              ┌────────┴────────┐
              │ Enable Banking  │
              │  (Open Banking)  │
              └────────┬────────┘
                       │ PSD2
              ┌────────┴────────┐
              │   Your Bank      │
              └─────────────────┘
```

## 🔒 Security

Finance Dashboard follows banking-grade security practices:

| Layer | Protection |
|-------|-----------|
| **Credential Storage** | Fernet symmetric encryption (AES-128-CBC + HMAC) in HA `.storage/` |
| **Token Management** | A short-lived (60 s) RS256-signed JWT per request, RSA key only in memory; bank consent at most 180 days, re-auth after 90 |
| **Session Security** | 30-minute inactivity timeout |
| **Data Display** | IBANs masked to last 4 digits in all API responses |
| **Audit Trail** | Every credential operation logged (event type + timestamp only) |
| **API Security** | All endpoints require HA Bearer token authentication |
| **Git Safety** | `.gitignore` blocks all runtime data, credentials, and tokens |
| **Bank Data at Rest** | Raw bank responses and the transaction ledger are Fernet-encrypted in `.storage/` |
| **Network** | HTTPS only. Enable Banking; the opt-in AI provider you chose (api.x.ai, api.anthropic.com or api.openai.com), only with that purpose's consent; the Google Sheets export on docs.google.com when you import a plan from a link. No telemetry |

**No financial data is ever stored in git, logs, or configuration files.**

## 🤝 Contributing

Contributions are welcome! Please note the strict security requirements — any PR that could leak financial data will be rejected.

1. Fork the repository
2. Create a feature branch (`feat/42-your-feature`)
3. Run validation: `python scripts/bump_versions.py --check`
4. Submit a Pull Request

## 📄 License

[MIT](LICENSE) — Copyright (c) 2026 JerryT2T
