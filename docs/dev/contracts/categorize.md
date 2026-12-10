# Contract: categorisation and open questions

Cache-only; no bank call anywhere. Merchant memory lives in the HA Store
`finance_dashboard_merchants` (merchant keys, categories, owners, booking ledger
ids, counters; never amounts, IBANs or dates).

## Categorisation chain (per booking, derived from the ledger)

1. one-off booking answer (`reach: "booking"`) ->
2. learned merchant (`reach: "merchant"`); a learned *expense* category steps back for a
   credit whose own words are income ("Gehalt", "Krankengeld"; its text, not the payee's
   name), any other credit, a refund above all, nets in it ->
3. own account (`own_accounts`) -> `transfers` ->
4. for a credit: income words, then a refund (`income_refund`) ->
5. keyword rules (`const.CATEGORIZATION_RULES` + `categorizer.EXTRA_RULES`) ->
6. "Umbuchung" / "Übertrag" / "Transfer" in the text -> `transfers`
   (`categorizer._says_transfer`; the word alone does not decide) ->
7. positive amount -> an income area ->
8. `other`.

Rules read the text through `text_norm.fold` (lower case, umlauts as digraphs); a card
payment's "Name/City" is read without the city and with and without its dots. Keywords match
inside German compounds on purpose; the ones that hit unrelated words have a pattern in
`categorizer._PATTERNS`.

New category ids produced only by keyword rules / answers: `shopping`, `health`,
`leisure` (not in `DEFAULT_CATEGORIES`, so no budget-limit entities exist for
them). The frontend needs labels for these. Any slug `^[a-z][a-z0-9_]{0,31}$`
except `other` is a valid answer category.

A merchant answer may carry an `owner` (`shared` or a person name): it is exposed
on the derived booking as `_owner_override` and replaces the account default in
`home.py` ownership.

## Home payload additions (`GET /api/finance_dashboard/home`, unchanged URL)

- `questions_open` (int): `build_home` counts the merchants asked this calendar
  week = open "other" booked expenses of the cycle, not in a transfer chain,
  grouped per merchant, capped at `10 - answered_this_week`. For an admin the
  endpoint replaces it with the whole household queue of `GET /questions`
  (refund, transfer, contract and merchant cards,
  `manager._questions.merge_question_queue`), so the Start badge and the page
  agree; the weekly digest names the same number. Members' badge is hidden.
- `questions_total` (int): total merchants still waiting (backlog).
- `did_you_know` never reports category `other`.

## `GET /api/finance_dashboard/questions` (admin only, 403 `admin_required`)

Household-cycle view. Response:

```json
{
  "questions": [
    {"id": "the studio", "merchant": "The Studio", "count": 3, "total": 84.5,
     "dates": ["2026-10-21", "2026-10-09"], "booking_ids": ["..."],
     "suggested": ["leisure", "shopping", "food"]}
  ],
  "questions_open": 1, "questions_total": 12,
  "answered_total": 31, "week_answered": 4,
  "points": 1, "points_every": 30
}
```

A booking that names no merchant (a PayPal line with only a number) is a card of its own:
`kind: "booking"`, `id: "booking:<account_key>|<ledger_id>"`, `merchant` its counterparty and
text. It only takes `reach: "booking"`.

`id` is the stable merchant key; `total` is the absolute euro sum of the open
bookings; `dates` holds up to 3 newest booking dates; `suggested` is the top 3
categories (most-taught first, padded with defaults).

## `POST /api/finance_dashboard/questions/answer` (admin only)

Body: `{"id": "the studio", "category": "leisure", "reach": "merchant"|"booking", "owner": "Anna"?}`

- `merchant`: writes the memory; all matching bookings (past and future) are
  re-derived from the ledger.
- `booking`: one-off for the currently open bookings of that merchant only.

200: `{"answered_total": 31, "week_answered": 5, "point_awarded": false}`.
Every 30th answered question sets `point_awarded: true` and fires the HA event
`finance_dashboard_points_awarded` with `{"user_id", "person", "points": 1, "answered_total"}` and, if a helper is configured (`/setup/points`), increments it (see setup-wizard.md)
(a merchant-wide rule counts once).

400 `{"error": code, "detail"}`: `invalid_body`, `invalid_id`, `invalid_category`,
`invalid_reach`, `invalid_owner` (not `shared` / a known person),
`unknown_question` (booking reach with no open booking), `unavailable`
(demo mode / memory not loaded).

## AI pass (opt-in)

After a reprocess/derive or a successful import, `QuestionsMixin.schedule_ai_categorization()` starts one background task (never from a GET). If the `categorize` consent is granted (read again before every call) and a provider is usable (HA AI Task, a configured conversation agent without device control, or an own key), booked expenses still in `other` (outside transfer chains, not own-name) whose merchant is neither in the AI cache nor in merchant memory are sent highest euro impact first as merchant + remittance only (sanitised, never amount/IBAN/date), until the monthly cap (`ai_provider.spend_call`) is reached. A valid category is learned as a merchant-memory entry with `source: "ai"`; a user answer replaces it, the AI never replaces a user rule. A failed or unparseable answer is not retried in the same session; a request the provider rejects as invalid (HTTP 4xx) ends the pass, costs no budget and is tried again later. One re-derive follows.
