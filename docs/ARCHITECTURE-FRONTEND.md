# Frontend Component Architecture

## Overview

The Finance panel is built with vanilla Web Components (Custom Elements, Shadow DOM). Every component
reads the integration's **cache-only HTTP API** itself; no component reads sensor attributes. The panel
follows the decided visual concept (`docs/concepts/20261027-2210-finance-visual-round/`,
gap spec `docs/dev/ui-concept-gap.md`): **one screen, no tab bar**.

- Axis 1, horizon: segment control Heute · Woche · Zyklus · Jahr at the top (with sub-labels, swipeable).
- Axis 2, perspective: Person ⇄ Haushalt as an oval pill toggle fixed to the bottom of the screen, in both views.
- Everything else sits behind an icon or entry and opens a **subpage** with a back button.

## Component tree

```
finance-dashboard-panel            shell: fd-home + subpage router + toast host
 |-- fd-home                       Start (the one screen)
 |    |-- [slot menu] ha-menu-button   narrow screens only, inside the top bar
 |    '-- fd-cycle-detail          Zyklus: strip under the tank (mobile) / analysis in the side column (desktop)
 '-- subpage (one at a time, #viewSub)
      |-- fd-subpage-header + fd-freshness       Datenstand
      |-- fd-subpage-header + fd-settings mode=page section=…   Einstellungen
      |-- fd-transactions          (own header) transaction list (read-only on phones and tablets, categorising on desktop)
      |-- fd-questions             (own header) Fragen / flash cards
      |-- fd-contracts             (own header) Verträge
      |-- fd-benchmark             (own header) Vergleich (overview on one deviation scale; reachable only from Jahr)
      |-- fd-review                (own header) Abgleich (stepper Konten..Abschluss-Check, KI fragen, report; from Einstellungen)
      '-- fd-budget-plan           (own header) Haushaltsplan
 fd-setup                          Einrichtung wizard (persons, accounts, payday, region, notifications, AI, points, done), its own full-screen layer
 fd-categorize (dialog)            desktop link from Fragen
```

Lovelace cards (`finance-dashboard-card`, `finance-status-chip`, `fd-budget-config`, `fd-categorize`)
are separate and not part of the panel. None of them reads sensor attributes: `fd-budget-config`
drives the split/remainder select entities and takes its option list from them. They sit on a dashboard next to
other cards, so they keep Home Assistant's `<ha-card>` (the status chip is a bare pill) and never use the panel's
`.card`. They have no SHARED_CSS: each puts `window._fd.SCALE_TOKENS` on its own element to get the type and
radius scale; the two that move add `MOTION_TOKENS` and their own reduced-motion rule.

## Start (`fd-home.js`)

Top bar: `[menu (narrow)] [freshness ✓ 06:30] · [Eilmeldung pill, only with alerts] · [★ questions] [⚙ settings]`.
No "Finance" title. The freshness button shows the `as_of` time (`HH:MM` today, `gestern HH:MM`, else `dd.mm.`;
desktop prefixes the status word, "aktuell · 06:30") and opens **Datenstand**. The gear opens **Einstellungen**
on every width. The star opens **Fragen**.

Segment sub-labels: `Mi., 29.10.` · `KW 44` · `noch N Tage` (desktop: `dd.mm.–dd.mm.`) · `2026`.

Bottom pill: avatar initial + `person.display_name` (fallback: first token of the name; ellipsis, full name in the
tooltip and aria-label) with "deine Töpfe", and ⌂ Haushalt with "gemeinsam". `position: fixed`, aligned to the
panel's content box from JS (ResizeObserver), so it never floats mid-screen and clears the HA sidebar. It stays
visible in the household view; it is hidden only when the viewer maps to no person (`viewer_person: null`).

Horizons (person view = own items only; household view = shared pots + persons as totals):

| Horizon | Main column |
|---|---|
| Heute | coloured "noch frei" figure with the verdict pill of the Zyklus hero (Gut dabei / Knapp im Rahmen / Über dem Rahmen; none without a budget or income to judge by), meter of what is left, today's spend, per day; "Deine/Gemeinsame Töpfe" with "+", one sentence on what a pot is and up to two suggestion chips (or "+ Neuer Topf") when empty; persons totals in the household view |
| Woche | verdict band with the same verdict pill, carry-over "+x € aus KW nn mitgenommen", day bars vs. the Soll line, thin dashed zero-carry line, day amounts for past days only, "wird diese Woche noch abgebucht" |
| Zyklus | **hero** (free money = budget − spent until cycle end, verdict pill + distance to the Soll line, bar from 0 to the budget with one dashed line = today's Soll, labelled with the day above and the Soll amount below; ONE row of three KPI tiles under a scope label ("Deine Töpfe", "Dein Budget aus dem Haushaltsplan", "Deine Konten", household variants); household with pots: shared pots + each person's own pots; ⓘ flips to the cycle rule), "Fixkosten gedeckt" (only with a plan), then two columns: **ledger** of the last 14 days by day (`recent` in `/home`, admin only and left out for members; link "Alle Buchungen" to fd-transactions) and Als Nächstes (top 3 + mehr) + the one **Einrichten · N offen** strip; fd-cycle-detail under the grid (mobile, as a named-scope list, not a second tile row) or in the desktop cards below; when the hero already shows the same scope and cycle (person view without pots or plan, `cycle.start/end` = `cycle.household_start/end`, this cycle's income) fd-cycle-detail gets `nostrip` and is left out on phones |
| Jahr | Jan–Dec status squares of the calendar year ("keine Daten" for empty months), vs. Vorjahr, entries Verträge · Vergleich · Haushaltsplan |

**Spielraum without pots** (spec § 1.4): with no pot budget the screen never collapses to "Noch keine Töpfe".
It shows the view's own Spielraum: `person_budget {budget, spent, remaining, source}` from `/home` (person view),
else `GET household_summary?cycle=current[&view=person]` — the viewer's own owner row (person view) or the
household totals (household view): income − expenses, Soll-Linie over the cycle, "Gehalt erwartet am …" while
income is pending.

Setup lives in the one **Einrichten · N offen** strip on Heute, Woche and Zyklus (#178), on every width: wizard
not completed, accounts unassigned (→ Einstellungen › accounts), no pots yet and, on Zyklus (the payload that says
so), no plan. It is a `<details>`, closed by default, and "Für jetzt ausblenden" hides its current hints for the session
(`sessionStorage` `fd_home_strip_off`; a new hint brings it back). A full setup card above the content remains only
for the blocking case — no bank connected (wizard CTA while it is open, else "Bank verbinden").

An empty card either says in one sentence what it will show and offers its one action (Als Nächstes → Verträge,
Buchungen → Datenstand, Rücklagen, Töpfe, Konten, Jahresbilanz), or is left out (a pot's history without carry-over,
fixed/variable and plan-vs-actual without data, Budget anpassen with fewer than two pots). A member never gets an
action the backend would refuse: no setup, plan or import buttons, and pot buttons only for their own pots.

Desktop side column (`@container ≥ 760 px`, purple ◆ marker; with nothing to show the page falls back to one column):

| Horizon | Side column |
|---|---|
| Zyklus | fd-cycle-detail analysis, **Optimierung** (per pot: spent / plan, deviation from the Soll-Linie, projected gap, buttons Plan anpassen · Regel anlegen · Zum Vertrag) |
| Woche | **Budget anpassen** (move cycle budget between two pots via two `PUT /pots`) |
| Jahr | Optimierung light + Verträge |
| all | **Konten** (`/balances` + `/assignments`): own accounts in detail, another person's accounts as a total only ("Details sieht nur X"); pot management + dismissible "neuer Topf" suggestions |

## Subpage router (`finance-dashboard-panel.js`)

`fd-navigate {target, section?}` (bubbling, composed) from any component:

| target | opens |
|---|---|
| `freshness` | Datenstand (fd-freshness, shell draws fd-subpage-header) |
| `settings` | `<fd-settings mode="page" section=…>` (shell draws the header) |
| `transactions`, `questions`, `contracts`, `benchmark`, `review`, `plan` | the component, which draws its own header |
| `setup` | the wizard layer (fd-setup) |
| `back`, `settings-closed` | closes the subpage |

Opening a subpage pushes a history entry `#sub=<target>`; browser back and the header's back button close it, and
a reload with the hash reopens it. Esc closes it too. A subpage opened by the user fades up (`#viewSub.enter`), its
body reserves 60vh so the loading state does not shift the page, focus lands on its title. Closing it shows Start at
once, scrolled back to where it was; the subpage fades out over it (`#viewSub.leave`: fixed, inert, emptied when the
fade or a 400 ms timer ends, and before the next subpage opens). Every subpage uses the shell's width (1200 px);
Fragen centres its cards in a 560 px column inside it. Legacy close events `fd-questions-close` and
`fd-freshness-back` are honoured.

The Haushaltsplan subpage gets its actuals from `GET /household_summary` (mapped onto the `data` shape
fd-budget-plan reads), not from the retired sensor tree.

## Bank calls and data actions

Opening the panel **never** fetches from the bank. The only live fetch is the Datenstand button
**Neu importieren** → `fd-refresh-requested` → the shell POSTs `finance_dashboard/refresh` with body
`{"trigger":"user_import"}` (the backend refuses a bare POST with 400). The request carries the PSU context,
so it is attended and not bound to the bank's background 4/day cap. **Aktualisieren** →
`fd-reprocess-requested` → `POST finance_dashboard/reprocess` (stored raw data only). Both report through the
shell's toast host and reload Start and Datenstand. In demo mode Neu importieren only shows a note.

Datenstand (`fd-freshness`) shows Stand, last import / processing, the bank connections from `/bank_status`
(consent, today's background budget, last manual fetch, block, last error, renew / manage link), the import log,
monthly validity and the derivation check (`/freshness`, admin details). Desktop pointers get a link to the
transaction list.

## Owner chip (`fd-owner-chip.js`)

One tap-to-correct component for "whose is this booking?". Used in the transaction list; Jahr and the review reuse it unchanged.

- Properties: `ledgerId` (attr `ledger-id`), `owner` (`"shared"` | person name | `""`), `source` (`correction|merchant_rule|plan|series|category|ai|account`), `confidence` (0-100), `merchant` (enables "für alle von X merken" = reach `merchant`), `persons` (names or `{name, display_name}`; default: an admin chip reads them from `GET /assignments` as soon as `hass` is set, one request shared by every chip; `window._fd.invalidatePersons()` drops that list after persons change), `hass`, `editable` (default `hass.user.is_admin`; read-only label otherwise), `compact`.
- Events: `fd-owner-changed` `{ledgerId, owner, reach, merchant}` (owner `null` = back to automatic; the host re-fetches), `fd-toast`.
- Backend: `POST /ownership/correct {ledger_id, owner, reach}`. Keyboard: Enter/Space opens, `1..n` pick, Esc closes; below 520 px (the shared phone breakpoint) the popover is a bottom sheet; clicks inside it do not reach a clickable host row.
- Needed payload fields per booking: `ledger_id`, `owner`, `owner_source`, `owner_confidence`.

Settings -> Konten (`fd-settings.js`) offers per account one person OR Haushalt (or Offen) plus the toggle "Auch für den Haushalt genutzt" for a person, and an editor for the household categories (`/ownership/household-categories`).

## Events

| Event | Source | Handled by | Purpose |
|---|---|---|---|
| `fd-navigate {target, section?}` | fd-home, fd-freshness, fd-subpage-header, fd-cycle-detail, fd-settings, … | shell | subpage router (above) |
| `fd-open-plan-wizard` | fd-setup (done step), fd-home, fd-budget-plan | shell | open the plan wizard ("Haushaltsplan erstellen"); entry points show the expected date instead of a button while `GET /plan_wizard/gate` is not ready |
| `fd-refresh-requested` | fd-freshness | shell | Neu importieren (attended bank fetch) |
| `fd-reprocess-requested` | fd-freshness | shell | Aktualisieren (`POST /reprocess`) |
| `fd-toast {message, type}` | any | shell | toast host |
| `fd-assignments-saved`, `fd-settings-saved`, `fd-pots-changed` | fd-settings, … | shell | reload Start |
| `fd-plan-changed` | fd-budget-plan (after an admin saved or deleted a position or an income entry) | shell | re-read the plan subpage's actuals (`GET /household_summary`, cache read); the card re-reads the plan itself |
| `fd-demo-toggle` | fd-home (first-run cards: no bank yet / not configured), settings › Erweitert, the shell's demo marker | shell | `POST /demo/toggle` with `{enabled: !demo}` (the state the button promises, never a blind flip); on 503 (no manager) or 403 (member) a view-only demo; Start reads `?demo=1`. The shell reads the persisted state once from `GET /refresh_status` (`demo_mode`, cache only) on load and after an import or reprocess, shows the "Beispieldaten" marker while it is on and hands `demo` to Start, settings and the demo-aware subpages |
| `fd-categorize-requested` | (legacy) | shell | opens Fragen |
| `fd-questions-all` | fd-questions | shell | categorise dialog (desktop) |

## Data sources (all cache reads)

`/home`, `/household_summary`, `/plan_vs_actual`, `/budget_plan`, `/balances`, `/assignments` (admin),
`/bank_status`, `/freshness`, `/refresh_status`, `/transactions` (admin), `/pots`. Writes: `/pots`,
`/setup…`, `/assignments`, `/demo/toggle`, `/reprocess`, `/refresh` (explicit trigger only).

## Localisation

`frontend/locales/de.json` and `en.json` hold every text. `window._fd.t()` loads the locale and is awaited
before the first render; `tSync()` reads it from then on and falls back per key to English, then to the key.
Only `finance-status-chip` carries its own fallback dictionary: it can render before the kit is ready. A test
keeps the two files in parity, every key in use and every literal key defined.
Placeholders use `$name` (filled in one pass by `window._fd.fill`); plurals use a `_one` sibling key.

## Kit loading

`finance-dashboard-kit.js` is the single entry point: it loads `fd-shared-styles.js` first (defines
`window._fd`, tokens, tooltip and scrollbar styles), then every component with `Promise.allSettled`, so one
broken module leaves its element undefined instead of blanking the panel. The panel and every card share
the same `?v=<VERSION>` query for cache-busting.

## Responsive and overflow rules

- Every flex/grid text column has `min-width: 0`; amounts are `flex: none` / `white-space: nowrap`.
- Long merchant labels (Als Nächstes, upcoming) wrap with `overflow-wrap: anywhere`, clamped to two lines; the
  `vorgemerkt` tag sits inline after the date.
- Names in the pill, pot rows and account rows truncate with an ellipsis; the full name is in the tooltip.
- Touch targets ≥ 44 px; tooltips via `data-tip` (never `title`), shown only on devices that hover and kept inside the
  viewport (`clampTip` in fd-shared-styles sets `--fd-tip-dx`); every action has a touch path.
- Panel padding: 24 px desktop, 8 px below 520 px. Breakpoints come from the list in fd-shared-styles
  (520 / 640 / 760 / 900 container, 1024 viewport for desktop-only analysis), nothing in between.
- One `.card` in SHARED_CSS, reading `--ha-card-background/-border-radius/-box-shadow/-border-width/-border-color`
  when a theme sets them. Every box on a panel page is a `.card`; a component rule on it sets only spacing and
  at most one accent (a left border or a tint), `.card.dcard` is the dashed desktop-only one. Sheets, dialogs,
  popovers and toasts are overlays, sunk tiles and notes are content: neither is a card. The legacy `--bg/--sf/--tx/--r/--sp-*/--fs-*` aliases
  are gone: use the `--fd-*` tokens.
- `--fd-nav-h` (Start's bottom pill) drives the toast offset and Start's bottom padding; the panel sets it to 0 on
  subpages (`:host([sub])`).
- Colours follow the role table in fd-shared-styles (#180); status hues come from HA's `--success-color` /
  `--warning-color` / `--error-color` where HA has one, mixed towards the text colour for contrast.
  Persons always come from `MEMBER_COLORS` (no component keeps its own list). Text on a status fill uses
  `--fd-on-status` (the card colour, the readable opposite of the theme-mixed hue in light and dark themes), text
  on a person or household fill `--fd-on-person`; sheet and dialog backdrops use `--fd-scrim`.
- Controls (#153) are drawn once, in fd-shared-styles; a component rule on them sets layout only (flex, width,
  margin, padding), never background, colour, weight, height or border. `tests/test_design_system.py` fails otherwise.
  - `.btn` (`.ghost`, `.text`, `.danger`, `.sm`): an action. `.ib`: a bare icon on a round target. `.lnk`: a text
    link as a control, `.lnk.inline` inside a sentence.
  - `.chip-btn`: a choice (pick-one with `role="radio"`/`aria-checked`, pick-many with `aria-pressed` or a `<label>`
    around a checkbox). One font weight; selected is a fill plus a check, never a faint tint alone. `.add` is the
    dashed chip that adds something.
  - `.seg`: two to four short options of which exactly one is on (horizon, period, tabs). Selected is a fill; the
    state is `aria-selected` on tabs, `aria-checked` on radios, `aria-pressed` on plain buttons.
  - `.sw`: a switch (`role="switch"`), a 52x32 track in a 44 px target.
  - Target: every button, select, summary and field is at least 44 px high by default. `.btn.sm` is 36 px with a mouse
    and 44 px on touch; anything else that looks smaller takes `.hit`, an invisible 44 px area (the element must not
    clip). Exempt: links in running text, and the year chart's twelve columns, which share the phone's width.
  - Feedback: every control gets the same tint of its own text colour on hover (`--fd-hover`, only where a pointer
    hovers) and stronger while pressed (`--fd-press`, plus a 2 % dip that reduced motion drops); on an accent fill the
    fill deepens instead. A row, card or banner that acts as one button takes `.tap`.
  - Focus: one ring for everything, 2 px `--fd-a700` at offset 2; a component may only pull it inward
    (`outline-offset`) where a scroll container would clip it.
  - The Lovelace cards have no SHARED_CSS and style their few controls themselves, with the same 44 px and feedback.
- Type and radius scale (#181, #154): `SCALE_TOKENS` in fd-shared-styles is the only place a size is a number.
  Text: `--fd-fs-cap` 12 / `-body` 13 / `-sub` 14 / `-title` 16 px; `-figure` 20 (amounts, icon glyphs), `-hero` 30
  and `-display` 40 (the one big number of a page), `-glyph` 64 (emoji art). Radius: `--fd-r-xs` 3 (swatches, key
  caps) / `-sm` 8 (rows) / `-md` 10 (fields, tiles) / `-lg` 14 (cards, notes) / `-xl` 18 (sheets) / `-pill` (chips,
  switches, bars). `0` and `50%` stay. `scripts/check_type_scale.py` (run by `tests/test_design_system.py`) fails on
  a literal font size or radius, on an undefined scale token and on a text size below 12 px.
- Captions use `--fd-t2`: HA's `--secondary-text-color` mixed a quarter towards the text colour, because alone it is
  4.3:1 on `--fd-sunk` / `--fd-a50` in the default light theme. It holds at least 4.5:1 on the card, the page and
  every tint (`tests/test_contrast_tokens.py`). Captions are never dimmed with `opacity`. `--fd-t3` is for decoration
  (chevrons, dots), never for text.
- Motion (#152): `MOTION_TOKENS` in fd-shared-styles is the only place a duration or easing is a number:
  `--fd-dur-fast/--fd-dur/--fd-dur-slow`, `--fd-ease`, one named token per long loop (`-spin`, `-shimmer`, `-pop`,
  `-star`, `-confetti`) and the delays (`--fd-delay-*`). The `prefers-reduced-motion` rule in SHARED_CSS stops
  everything. `tests/test_design_system.py` holds the rules below.
  - Layers: a `.scrim` fades in, the `.sheet`/`.dlg` on it and a `.pop` rise. This runs once per node, so a component
    that repaints an open layer keeps the node (or marks the new one `.still`). Closing goes through
    `window._fd.leaveLayer(el, slot)`: the layer stays for one short fade as an inert picture without ids or
    data attributes, so nothing finds or clicks it.
  - Bars: `window._fd.fillBar(key, ratio, color)` draws the fill in a positioned track (clipped, scaled with
    `transform`), `playFills(root, map)` after the paint grows it from its last value; an unchanged bar stays still.
    Stacked bars size their parts by width and do not move.
  - Loading: `window._fd.skeleton(text, shape)` draws blocks of about the coming size (one letter each: `s` row,
    `m` card, `l` tall card); the text is for screen readers.

## Security

- IBANs arrive masked from the API; the Konten column shows `iban_masked` only.
- Individual transactions are admin-only (`/transactions`); another person's accounts appear as totals only.
- All user-provided text goes through `window._fd.escHtml`; amounts never go into `data-*` attributes.
- Shadow DOM per component for style isolation.
