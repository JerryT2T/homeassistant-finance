/**
 * fd-contracts — "Verträge und Abos" with notice deadlines, plus the reserves
 * for yearly payments and the pot coverage. Opened from the Start "Jahr" tab.
 *
 *   GET  finance_dashboard/contracts            {contracts:[series + contract block + deadlines]}
 *        (?include=dismissed, admin: + dismissed:[series answered "Kein Vertrag"], restored by PUT {review:null}, #158)
 *        (non-admins get aggregates only: no `amounts`/`contract`, so no edit and no chart)
 *   PUT  finance_dashboard/contracts/{id}       partial edit (admin) -> the updated series
 *   POST finance_dashboard/contracts            add by hand (admin, #117 D) -> the new contract (source "manual")
 *   DELETE finance_dashboard/contracts/{id}     delete a manual contract (admin)
 *   POST finance_dashboard/contract_overrides   {action: merge|unmerge|split|unsplit|assign|unassign, ...}
 *        (admin, #117 E/F) -> {contracts, totals}
 *   GET  finance_dashboard/transactions?q=      booking search for "assign" in the sheet (admin)
 *   GET  finance_dashboard/contracts/query      {usable, consented, remaining} - whether the AI search is offered (#118)
 *   POST finance_dashboard/contracts/query      {question} -> {spec, errors}: a validated filter spec (purpose contract_query)
 *   GET/PUT finance_dashboard/setup/ai/consents purpose "contract_query" (recurring), asked in a dialog on first use
 *        Filter logic: fd-contract-filter.js (twin of contract_filter.py); the spec is kept per user in localStorage.
 *   GET  finance_dashboard/reserves             {reserves:{items,by_owner,total_monthly}, coverage|null}
 *   PUT  finance_dashboard/accounts/{key}/savings {savings:bool} (admin)
 *   GET  finance_dashboard/balances             account list for the savings toggles (admin)
 *
 * Every series carries a `kind` (contract · subscription · regular · irregular,
 * #111); regular and irregular spending has no notice deadline.
 *
 * Properties: hass (required).
 * Events (bubbling, composed): fd-toast {message, type}.
 */

const DOMAIN = "finance_dashboard";

// Fallback texts: used until locales/*.json carry the ct.* / rs.* keys.
const FB = {
  "de": {
    "ct.next_open": "nächste Fälligkeit offen",
    "ct.add.start_hint": "Bestimmt die Fälligkeiten. Ohne Datum bleibt die nächste Fälligkeit offen.",
    "ct.add.err.manual_duplicate": "Einen Vertrag mit diesem Namen gibt es schon.",
    "ct.add.err.invalid_start": "Das Datum muss zwischen 2000 und einem Jahr ab heute liegen.",
    "ct.add.err.invalid_owner": "Diese Person ist unbekannt.",
    "ct.st.merge_none": "Keine andere Zahlungsreihe mit dem Rhythmus „$interval“ zum Zusammenführen.",
    "ct.st.err.merge_interval_mismatch": "Nur Zahlungsreihen mit gleichem Rhythmus lassen sich zusammenführen.",
    "ct.st.err.merge_sign_mismatch": "Ausgaben und Einnahmen lassen sich nicht zusammenführen.",
    "ct.st.err.invalid_merge": "Diese Zahlungsreihe steckt schon in der anderen.",
    "ct.st.title": "Zusammenführen, teilen, Buchungen",
    "ct.st.say": "Wirkt sofort und lässt sich jederzeit rückgängig machen.",
    "ct.st.merged": "zusammengeführt",
    "ct.st.unmerge": "Wieder trennen",
    "ct.st.merge_with": "Mit einer anderen Zahlungsreihe zusammenführen (z. B. PayPal und Bank)",
    "ct.st.merge": "Zusammenführen",
    "ct.st.split_ref": "Nach Vertragsnummer teilen",
    "ct.st.split_amount": "Nach Betrag teilen",
    "ct.st.unsplit": "Teilung aufheben",
    "ct.st.assigned": "Von Hand zugeordnete Buchungen",
    "ct.st.none": "Keine.",
    "ct.st.search": "Buchung suchen und zuordnen",
    "ct.st.search_ph": "Name oder Verwendungszweck",
    "ct.st.no_hits": "Keine passende Buchung gefunden.",
    "ct.st.now_in": "jetzt bei $name",
    "ct.st.assign": "Zuordnen",
    "ct.st.unassign": "Zuordnung entfernen",
    "ct.st.done.merge": "Zusammengeführt",
    "ct.st.done.unmerge": "Wieder getrennt",
    "ct.st.done.split": "Geteilt",
    "ct.st.done.unsplit": "Teilung aufgehoben",
    "ct.st.done.assign": "Buchung zugeordnet",
    "ct.st.done.unassign": "Zuordnung entfernt",
    "ct.st.err.nothing_to_split": "Keine zweite Zahlungsreihe gefunden – hier gibt es nichts zu teilen.",
    "ct.st.err.unknown_series": "Diese Zahlungsreihe gibt es nicht mehr. Lade die Seite neu.",
    "ct.st.err.unknown_booking": "Diese Buchung gibt es nicht mehr.",
    "ct.manual": "von Hand",
    "ct.f.amount": "Betrag pro Zahlung",
    "ct.delete": "Löschen",
    "ct.delete_confirm": "„$name“ löschen?",
    "ct.deleted": "Vertrag gelöscht",
    "ct.add.open": "+ Vertrag hinzufügen",
    "ct.add.title": "Vertrag hinzufügen",
    "ct.add.say": "Manche Verträge zahlst du nur einmal im Jahr oder über Dritte. Wähle, was fehlt – ✓ heißt: schon in der Liste.",
    "ct.add.found": "vorhanden",
    "ct.add.other": "Etwas anderes",
    "ct.add.back": "Zurück",
    "ct.add.save": "Hinzufügen",
    "ct.add.done": "Vertrag hinzugefügt",
    "ct.add.need_name": "Bitte einen Namen eingeben.",
    "ct.add.need_amount": "Bitte einen Betrag größer 0 eingeben.",
    "ct.add.private": "Der Betrag bleibt in Home Assistant. Er geht weder an die Bank noch an eine KI.",
    "ct.add.t.car": "Kfz-Versicherung",
    "ct.add.t.liability": "Haftpflichtversicherung",
    "ct.add.t.contents": "Hausratversicherung",
    "ct.add.t.broadcast": "Rundfunkbeitrag",
    "ct.add.t.auto_club": "Automobilclub",
    "ct.add.t.membership": "Mitgliedschaft",
    "ct.add.t.software": "Domain oder Software",
    "ct.f.name": "Name",
    "ct.f.category": "Kategorie",
    "ct.f.plan_position": "Planposition",
    "ct.position.auto": "Automatisch (über den Namen)",
    "ct.f.interval": "Rhythmus",
    "ct.interval_detected": "Erkannt war: $interval. Jahreskosten und nächste Zahlung folgen deiner Wahl.",
    "ct.title": "Verträge und Abos",
    "ct.back": "Zurück",
    "ct.loading": "Lade Verträge…",
    "ct.error": "Verträge konnten nicht geladen werden.",
    "ct.retry": "Erneut versuchen",
    "ct.total_month": "Pro Monat",
    "ct.total_year": "Pro Jahr",
    "ct.total_note": "Feste Kosten aus $n Verträgen und Abos",
    "ct.empty": "Noch keine wiederkehrenden Zahlungen erkannt. Sobald ein Posten mehrfach gebucht wurde, erscheint er hier.",
    "ct.member_note": "Du siehst die Verträge, die dir oder dem Haushalt gehören, als Überblick.",
    "ct.notice_by": "Kündigen bis $date",
    "ct.days_left": "noch $n Tage",
    "ct.days_one": "noch 1 Tag",
    "ct.days_today": "heute",
    "ct.next_deadline": "Nächste Kündigungsfrist",
    "ct.cancel_any_time": "Monatlich kündbar",
    "ct.effective_end": "Laufzeitende",
    "ct.price_up": "Preis +$pct %",
    "ct.price_down": "Preis $pct %",
    "ct.price_change": "Preisänderung: von $previous auf $last",
    "ct.special": "Sonderkündigung möglich",
    "ct.f.cancelled": "Gekündigt zum",
    "ct.f.cancelled_hint": "Der letzte Vertragstag, falls du schon gekündigt hast. Dann kommen keine Kündigungs-Erinnerungen mehr, und nach diesem Tag gilt der Vertrag als beendet.",
    "ct.cancelled": "Gekündigt zum $date",
    "ct.paid_after_cancel": "Zahlung nach Kündigung",
    "ct.paid_after_cancel_tip": "Nach dem $date kam noch eine Zahlung. Prüf, ob die Kündigung angekommen ist.",
    "ct.next_label": "Nächste Zahlung",
    "ct.details": "Details",
    "ct.close": "Schließen",
    "ct.delete_confirm_yes": "Ja, löschen",
    "ct.delete_confirm_hint": "Das lässt sich nicht rückgängig machen.",
    "ct.review.banner": "$n Vorschläge prüfen",
    "ct.review.banner_one": "1 Vorschlag prüfen",
    "ct.review.hidden": "„$name“ ausgeblendet.",
    "ct.review.undo": "Rückgängig",
    "ct.review.restored": "Wieder in der Prüfliste",
    "ct.missing": "Zahlung steht aus",
    "ct.ended": "Nicht mehr aktiv",
    "ct.next": "Nächste Zahlung $date",
    "ct.per_year": "$amount pro Jahr",
    "ct.per_month": "$amount pro Monat",
    "ct.advance_back": "davon Abschläge $base, erwartete Nachzahlung $extra",
    "ct.advance_refund": "Abschläge $base, abzüglich erwarteter Erstattung $extra",
    "ct.payments": "Letzte Zahlungen",
    "ct.interval.weekly": "wöchentlich",
    "ct.interval.monthly": "monatlich",
    "ct.interval.quarterly": "vierteljährlich",
    "ct.interval.half_yearly": "halbjährlich",
    "ct.interval.yearly": "jährlich",
    "ct.edit": "Vertrag bearbeiten",
    "ct.f.start": "Vertragsbeginn",
    "ct.f.min_term": "Mindestlaufzeit (Monate)",
    "ct.f.renewal": "Verlängerung um (Monate)",
    "ct.f.notice": "Kündigungsfrist",
    "ct.f.reference": "Die Frist gilt zum",
    "ct.f.owner": "Gehört zu",
    "ct.f.special": "Sonderkündigungsrecht bei Preiserhöhung",
    "ct.special_prefilled": "Aus den letzten Zahlungen vorbelegt – bitte prüfen.",
    "ct.unit.days": "Tage",
    "ct.unit.weeks": "Wochen",
    "ct.unit.months": "Monate",
    "ct.ref.end_of_term": "Laufzeitende",
    "ct.ref.end_of_month": "Monatsende",
    "ct.owner.shared": "Haushalt",
    "ct.owner.auto": "Automatisch",
    "ct.defaults": "Üblich für $cat: $term Monate Laufzeit, Verlängerung um $renewal Monate, Kündigungsfrist $notice $unit.",
    "ct.reset": "Auf Standard zurücksetzen",
    "ct.save": "Speichern",
    "ct.saving": "Speichere…",
    "ct.cancel": "Abbrechen",
    "ct.saved": "Vertrag gespeichert",
    "ct.save_failed": "Speichern fehlgeschlagen",
    "ct.err.read_only": "Nicht gespeichert: Die gespeicherten Verträge konnten nicht gelesen werden und sind vor dem Überschreiben geschützt. Siehe den Reparaturhinweis.",
    "ct.cat.telecom": "Telekommunikation",
    "rs.title": "Rücklagen für jährliche Zahlungen",
    "rs.intro": "Seltene Zahlungen, auf den Monat verteilt. So liegt das Geld bereit, wenn sie fällig werden.",
    "rs.total": "Zusammen $amount pro Monat",
    "rs.month": "$amount pro Monat",
    "rs.due": "fällig $date",
    "st.title": "Abrechnungen",
    "st.usage": "Verbrauchsabhängig (Abschlag + Jahresabrechnung)",
    "st.detected": "erkannt",
    "st.none": "Noch keine Abrechnung zugeordnet.",
    "st.back": "Nachzahlung $amount",
    "st.refund": "Erstattung $amount",
    "st.src.keyword": "erkannt",
    "st.src.manual": "zugeordnet",
    "st.remove": "Zuordnung entfernen",
    "st.expected_back": "Erwartet: Nachzahlung $amount bis $date · Rücklage $month/Monat",
    "st.expected_refund": "Erwartet: Erstattung $amount bis $date · senkt die Jahreskosten",
    "st.expected_none": "Keine Nachzahlung erwartet: der neue Abschlag deckt die letzte Abrechnung.",
    "st.step": "Abschlag seit der letzten Abrechnung $step/Monat geändert",
    "st.candidates": "Weitere Buchungen dieses Zahlungsempfängers",
    "st.assign": "Als Abrechnung",
    "st.recalc": "Wird nach dem Speichern neu berechnet.",
    "rs.settlement": "Erwartete Jahresabrechnung",
    "rs.empty": "Keine jährlichen oder vierteljährlichen Zahlungen erkannt.",
    "rs.owner_total": "$owner: $amount pro Monat",
    "rs.coverage": "Töpfe und Kontostand",
    "rs.covered": "Gedeckt",
    "rs.shortfall": "Es fehlen $amount",
    "rs.unknown": "Kontostand noch unbekannt",
    "rs.virtual": "Töpfe $amount",
    "rs.real": "Kontostand $amount",
    "rs.topup": "Zum Auffüllen: $amount",
    "rs.unassigned": "Töpfe ohne Konto: $n",
    "rs.accounts": "Sparkonten",
    "rs.accounts_hint": "Markiere Konten, auf denen Rücklagen liegen.",
    "rs.savings": "Ist ein Sparkonto",
    "rs.savings_failed": "Konnte nicht gespeichert werden"
  },
  "en": {
    "ct.next_open": "next due date open",
    "ct.add.start_hint": "Sets the due dates. Without a date the next due date stays open.",
    "ct.add.err.manual_duplicate": "A contract with this name already exists.",
    "ct.add.err.invalid_start": "The date must lie between 2000 and one year from today.",
    "ct.add.err.invalid_owner": "This person is unknown.",
    "ct.st.merge_none": "No other payment series with the rhythm “$interval” to merge with.",
    "ct.st.err.merge_interval_mismatch": "Only payment series with the same rhythm can be merged.",
    "ct.st.err.merge_sign_mismatch": "Expenses and income cannot be merged.",
    "ct.st.err.invalid_merge": "This payment series is already part of the other one.",
    "ct.st.title": "Merge, split, bookings",
    "ct.st.say": "Takes effect right away and can be undone at any time.",
    "ct.st.merged": "merged",
    "ct.st.unmerge": "Separate again",
    "ct.st.merge_with": "Merge with another payment series (e.g. PayPal and bank)",
    "ct.st.merge": "Merge",
    "ct.st.split_ref": "Split by contract number",
    "ct.st.split_amount": "Split by amount",
    "ct.st.unsplit": "Undo split",
    "ct.st.assigned": "Bookings assigned by hand",
    "ct.st.none": "None.",
    "ct.st.search": "Find and assign a booking",
    "ct.st.search_ph": "Name or remittance text",
    "ct.st.no_hits": "No matching booking found.",
    "ct.st.now_in": "now in $name",
    "ct.st.assign": "Assign",
    "ct.st.unassign": "Remove assignment",
    "ct.st.done.merge": "Merged",
    "ct.st.done.unmerge": "Separated again",
    "ct.st.done.split": "Split",
    "ct.st.done.unsplit": "Split undone",
    "ct.st.done.assign": "Booking assigned",
    "ct.st.done.unassign": "Assignment removed",
    "ct.st.err.nothing_to_split": "No second payment series found – nothing to split here.",
    "ct.st.err.unknown_series": "This payment series no longer exists. Reload the page.",
    "ct.st.err.unknown_booking": "This booking no longer exists.",
    "ct.manual": "added by hand",
    "ct.f.amount": "Amount per payment",
    "ct.delete": "Delete",
    "ct.delete_confirm": "Delete “$name”?",
    "ct.deleted": "Contract deleted",
    "ct.add.open": "+ Add contract",
    "ct.add.title": "Add contract",
    "ct.add.say": "Some contracts are paid once a year or through a third party. Pick what is missing – ✓ means it is already listed.",
    "ct.add.found": "listed",
    "ct.add.other": "Something else",
    "ct.add.back": "Back",
    "ct.add.save": "Add",
    "ct.add.done": "Contract added",
    "ct.add.need_name": "Please enter a name.",
    "ct.add.need_amount": "Please enter an amount above 0.",
    "ct.add.private": "The amount stays in Home Assistant. It never goes to the bank or an AI.",
    "ct.add.t.car": "Car insurance",
    "ct.add.t.liability": "Liability insurance",
    "ct.add.t.contents": "Contents insurance",
    "ct.add.t.broadcast": "Broadcasting fee",
    "ct.add.t.auto_club": "Automobile club",
    "ct.add.t.membership": "Membership",
    "ct.add.t.software": "Domain or software",
    "ct.f.name": "Name",
    "ct.f.category": "Category",
    "ct.f.plan_position": "Plan position",
    "ct.position.auto": "Automatic (by name)",
    "ct.f.interval": "Rhythm",
    "ct.interval_detected": "Detected: $interval. Yearly cost and next payment follow your choice.",
    "ct.title": "Contracts and subscriptions",
    "ct.back": "Back",
    "ct.loading": "Loading contracts…",
    "ct.error": "Contracts could not be loaded.",
    "ct.retry": "Try again",
    "ct.total_month": "Per month",
    "ct.total_year": "Per year",
    "ct.total_note": "Fixed costs from $n contracts and subscriptions",
    "ct.empty": "No recurring payments detected yet. Once an item has been booked several times it shows up here.",
    "ct.member_note": "You see the contracts that belong to you or the household as an overview.",
    "ct.notice_by": "Cancel by $date",
    "ct.days_left": "$n days left",
    "ct.days_one": "1 day left",
    "ct.days_today": "today",
    "ct.next_deadline": "Next notice deadline",
    "ct.cancel_any_time": "Cancelable monthly",
    "ct.effective_end": "End of term",
    "ct.price_up": "Price +$pct %",
    "ct.price_down": "Price $pct %",
    "ct.price_change": "Price change: from $previous to $last",
    "ct.special": "Special termination possible",
    "ct.f.cancelled": "Cancelled as of",
    "ct.f.cancelled_hint": "The contract's last day if you have already cancelled. Notice reminders stop, and after this day the contract counts as ended.",
    "ct.cancelled": "Cancelled as of $date",
    "ct.paid_after_cancel": "Payment after cancellation",
    "ct.paid_after_cancel_tip": "A payment arrived after $date. Check that the cancellation went through.",
    "ct.next_label": "Next payment",
    "ct.details": "Details",
    "ct.close": "Close",
    "ct.delete_confirm_yes": "Yes, delete",
    "ct.delete_confirm_hint": "This cannot be undone.",
    "ct.review.banner": "Review $n suggestions",
    "ct.review.banner_one": "Review 1 suggestion",
    "ct.review.hidden": "“$name” hidden.",
    "ct.review.undo": "Undo",
    "ct.review.restored": "Back in the review list",
    "ct.missing": "Payment is due",
    "ct.ended": "No longer active",
    "ct.next": "Next payment $date",
    "ct.per_year": "$amount per year",
    "ct.per_month": "$amount per month",
    "ct.advance_back": "of which advances $base, expected back-payment $extra",
    "ct.advance_refund": "advances $base, less an expected refund of $extra",
    "ct.payments": "Recent payments",
    "ct.interval.weekly": "weekly",
    "ct.interval.monthly": "monthly",
    "ct.interval.quarterly": "quarterly",
    "ct.interval.half_yearly": "half-yearly",
    "ct.interval.yearly": "yearly",
    "ct.edit": "Edit contract",
    "ct.f.start": "Contract start",
    "ct.f.min_term": "Minimum term (months)",
    "ct.f.renewal": "Renews by (months)",
    "ct.f.notice": "Notice period",
    "ct.f.reference": "The period counts to",
    "ct.f.owner": "Belongs to",
    "ct.f.special": "Special termination right on a price increase",
    "ct.special_prefilled": "Prefilled from the latest payments – please check.",
    "ct.unit.days": "days",
    "ct.unit.weeks": "weeks",
    "ct.unit.months": "months",
    "ct.ref.end_of_term": "End of term",
    "ct.ref.end_of_month": "End of month",
    "ct.owner.shared": "Household",
    "ct.owner.auto": "Automatic",
    "ct.defaults": "Usual for $cat: $term months term, renewal by $renewal months, notice period $notice $unit.",
    "ct.reset": "Reset to defaults",
    "ct.save": "Save",
    "ct.saving": "Saving…",
    "ct.cancel": "Cancel",
    "ct.saved": "Contract saved",
    "ct.save_failed": "Saving failed",
    "ct.err.read_only": "Not saved: the stored contracts could not be read and are protected from being overwritten. See the repair notice.",
    "ct.cat.telecom": "Telecom",
    "rs.title": "Reserves for yearly payments",
    "rs.intro": "Rare payments spread over the months, so the money is ready when they fall due.",
    "rs.total": "Together $amount per month",
    "rs.month": "$amount per month",
    "rs.due": "due $date",
    "st.title": "Settlements",
    "st.usage": "Usage-based (advance + annual settlement)",
    "st.detected": "detected",
    "st.none": "No settlement assigned yet.",
    "st.back": "Back-payment $amount",
    "st.refund": "Refund $amount",
    "st.src.keyword": "detected",
    "st.src.manual": "assigned",
    "st.remove": "Remove assignment",
    "st.expected_back": "Expected: back-payment $amount by $date · reserve $month/month",
    "st.expected_refund": "Expected: refund $amount by $date · lowers the yearly cost",
    "st.expected_none": "No back-payment expected: the new advance covers the last settlement.",
    "st.step": "Advance changed by $step/month since the last settlement",
    "st.candidates": "Other bookings of this payee",
    "st.assign": "As settlement",
    "st.recalc": "Recalculated after saving.",
    "rs.settlement": "Expected annual settlement",
    "rs.empty": "No yearly or quarterly payments detected.",
    "rs.owner_total": "$owner: $amount per month",
    "rs.coverage": "Pots and account balance",
    "rs.covered": "Covered",
    "rs.shortfall": "$amount missing",
    "rs.unknown": "Balance not known yet",
    "rs.virtual": "Pots $amount",
    "rs.real": "Balance $amount",
    "rs.topup": "To top up: $amount",
    "rs.unassigned": "Pots without an account: $n",
    "rs.accounts": "Savings accounts",
    "rs.accounts_hint": "Mark the accounts that hold reserves.",
    "rs.savings": "Is a savings account",
    "rs.savings_failed": "Could not be saved"
  }
};

// Old servers without `contract.defaults`: mirrors contracts.CATEGORY_DEFAULTS.
const CAT_DEFAULTS = {
  health: [12, 12, 3, "months"],
  housing_warm: [12, 12, 1, "months"],
  finance: [12, 12, 3, "months"],
  housing_cold: [12, 12, 3, "months"],
};
const FALLBACK_DEFAULTS = [1, 1, 0, "days"];
const KINDS = ["contract", "subscription", "regular", "irregular"];
const NO_NOTICE = new Set(["regular", "irregular"]);
const PLAN_MODES = ["auto", "highest", "average", "last", "median", "fixed"];
const PER_YEAR = { weekly: 52, monthly: 12, quarterly: 4, half_yearly: 2, yearly: 1 };

// Mirrors recurring.plan_amount (#114) for the live preview in the sheet.
function planAmount(amounts, mode, fixed) {
  const m = (amounts || []).map((a) => Math.abs(a));
  // No payments (a contract added by hand): the fixed amount is the plan.
  if (!m.length) return fixed != null && fixed !== "" ? Math.round(Math.abs(Number(fixed)) * 100) / 100 : 0;
  const r2 = (v) => Math.round(v * 100) / 100;
  const median = (xs) => { const s = [...xs].sort((a, b) => a - b); const h = s.length >> 1; return s.length % 2 ? s[h] : (s[h - 1] + s[h]) / 2; };
  if (mode === "fixed" && fixed != null && fixed !== "") return r2(Math.abs(Number(fixed)));
  if (mode === "average") return r2(m.reduce((a, b) => a + b, 0) / m.length);
  if (mode === "last") return r2(m[m.length - 1]);
  if (mode === "median") return r2(median(m));
  if (mode === "highest" || mode === "fixed") return r2(Math.max(...m));  // fixed without amount: like the server
  const w = m.slice(-12);
  const paid = w.map(r2);
  const n = paid.length;
  if (n >= 2 && paid[n - 1] === paid[n - 2]) return paid[n - 1];
  let start = -1;
  for (let i = n - 1; i > 0 && start < 0; i--) if (paid[i] === paid[i - 1]) start = i;
  if (start < 0) return r2(median(w));
  while (start > 0 && paid[start - 1] === paid[start]) start--;
  const base = w.slice(start, -1);
  const usual = median(base);
  const steady = Math.max(...base) <= Math.min(...base) * 1.01;
  const ratio = usual ? w[n - 1] / usual : 0;
  if (steady && ratio > 0.5 && ratio < 1.8) return paid[n - 1];
  return r2(median(w.slice(start)));
}

// Mirrors recurring._answered_amounts: what a "new price" / "one-off" answer leaves for the automatic plan.
function answeredAmounts(amounts, dates, stored) {
  const day = stored && stored.price_reviewed;
  const answer = stored && stored.price_answer;
  if (!day || !amounts || !dates) return amounts;
  if (answer === "one_off") {
    const kept = amounts.filter((_, i) => dates[i] !== day);
    return kept.length ? kept : amounts;
  }
  if (answer === "new_price") {
    const since = amounts.filter((_, i) => dates[i] >= day);
    return since.length ? [since[0], ...since] : amounts;
  }
  return amounts;
}

// Plan amount of a contract: a merge of parallel contracts (`streams`) costs the sum of them.
function contractPlan(c, mode, fixed) {
  const stored = (c.contract && c.contract.stored) || {};
  const plan = (x) => planAmount(mode === "auto" ? answeredAmounts(x.amounts, x.dates, stored) : x.amounts, mode, fixed);
  const streams = c.streams || [];
  if (!streams.length || (mode === "fixed" && fixed != null && fixed !== "")) return plan(c);
  return Math.round(streams.reduce((sum, x) => sum + plan(x), 0) * 100) / 100;
}

// Typical yearly contracts a bank rarely shows as a series (#117 D). `words`
// mark an entry as already found when a contract name contains one of them.
const CHECKLIST = [
  { id: "car", interval: "yearly", kind: "contract", category: "mobility", words: ["kfz", "autoversicherung"] },
  { id: "liability", interval: "yearly", kind: "contract", category: "finance", words: ["haftpflicht", "liability"] },
  { id: "contents", interval: "yearly", kind: "contract", category: "finance", words: ["hausrat", "contents"] },
  { id: "broadcast", interval: "quarterly", kind: "contract", category: "media", words: ["rundfunk", "beitragsservice"] },
  { id: "auto_club", interval: "yearly", kind: "contract", category: "mobility", words: ["adac", "automobil", "acv", "avd"] },
  { id: "membership", interval: "yearly", kind: "contract", category: "leisure", words: ["verein", "mitglied", "membership"] },
  { id: "software", interval: "yearly", kind: "subscription", category: "media", words: ["domain", "software", "lizenz", "license"] },
];

const TERM_FIELDS = ["min_term_months", "renewal_months", "notice_value", "notice_unit", "notice_reference"];

const READ_ONLY = "storage_read_only"; // a write refused: the stored file could not be read

function tr(key, vars = {}) {
  let s = window._fd.tSync(key, vars);
  if (s !== key) return s;
  const raw = ((window._fd._hass && window._fd._hass.language) || navigator.language || "en").toLowerCase();
  s = (FB[raw.startsWith("de") ? "de" : "en"][key]) || key;
  for (const [k, v] of Object.entries(vars)) s = s.replace(new RegExp(`\\$${k}`, "g"), String(v));
  return s;
}

const CSS = `
:host { display: block; }
.root { container: contracts / inline-size; position: relative; color: var(--fd-t1); font-size: var(--fd-fs-body); line-height: 1.4; }
button { font: inherit; color: inherit; cursor: pointer; }
h3 { margin: 0 0 4px; font-size: var(--fd-fs-sub); font-weight: 500; }
.muted { color: var(--fd-t2); font-size: var(--fd-fs-cap); }
.root, .cols > div { min-width: 0; }
.ct .l3 > * { min-width: 0; }
.rw > span:first-child, .cov .l1 > * { overflow-wrap: anywhere; }
.msg { padding: 28px 12px; text-align: center; color: var(--fd-t2); }
.msg .btn { margin-top: 12px; }
.tot { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 8px; }
.tot > div { padding: 8px 10px; border-radius: 10px; background: var(--fd-sunk); }
.tot span { display: block; font-size: var(--fd-fs-cap); color: var(--fd-t2); }
.tot b { display: block; font-size: 22px; font-weight: 500; }
.tl { margin: 0 0 2px; font-size: var(--fd-fs-body); color: var(--fd-t2); }
.tsep { height: 1px; margin: 12px 0; background: var(--fd-line); }
.ct { display: block; width: 100%; padding: 10px 0; border: 0; background: transparent; text-align: left; }
.ct + .ct { border-top: 1px solid var(--fd-line); }
button.ct { min-height: var(--fd-touch); }
.ct .l1 { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.ct .nm { min-width: 0; display: flex; align-items: center; gap: 8px; font-weight: 500; }
.ct .nm i { flex: none; font-style: normal; }
.ct .nm span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ct .amt { flex: none; text-align: right; }
.ct .amt b { display: block; font-weight: 500; }
.ct .l1 .chev { flex: none; margin-left: -2px; color: var(--fd-t3); font-size: 18px; line-height: 1; } /* icon */
.l2.sb { display: flex; flex-wrap: wrap; gap: 4px 6px; margin: 8px 0 0; }
.l2.sb:empty { display: none; }
.note { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 4px 12px; margin: 0 0 12px; padding: 10px 14px; border-radius: var(--fd-r-card); background: var(--fd-a50); color: var(--fd-a900); font-size: var(--fd-fs-cap); }
.banner { display: flex; align-items: center; justify-content: space-between; gap: 8px; width: 100%; min-height: var(--fd-touch); margin: 0 0 12px; padding: 0 14px; border: 0; border-radius: var(--fd-r-card); background: color-mix(in srgb, var(--fd-attn) 18%, var(--fd-card)); color: color-mix(in srgb, var(--fd-attn) 55%, var(--fd-t1)); font-weight: 500; text-align: left; }
@media (hover: hover) { .banner:hover { background: color-mix(in srgb, var(--fd-attn) 26%, var(--fd-card)); } }
.cfm { display: grid; gap: 4px; margin: 12px 0 0; padding: 12px; border-radius: 12px; background: var(--fd-sunk); }
.cfm .acts { margin-top: 4px; }
.ct .l2 { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 6px; margin-top: 4px; }
.ct .l3 { display: flex; align-items: flex-end; justify-content: space-between; gap: 10px; margin-top: 4px; }
.ct.ended { opacity: .6; }
.badge { display: inline-flex; align-items: center; padding: 1px 9px; border-radius: var(--fd-r-pill); font-size: var(--fd-fs-cap); font-weight: 500; white-space: nowrap; background: var(--fd-sunk); color: var(--fd-t2); }
/* urgency (#165): urgent = a notice deadline within a week; warn = within 30 days; attn = a payment or reserve is missing */
.badge.urgent { background: var(--fd-over-bg); color: color-mix(in srgb, var(--fd-over) 72%, var(--fd-t1)); }
.badge.warn, .badge.attn { background: color-mix(in srgb, var(--fd-attn) 18%, var(--fd-card)); color: color-mix(in srgb, var(--fd-attn) 55%, var(--fd-t1)); }
.badge.ok { background: var(--fd-ok-bg); color: color-mix(in srgb, var(--fd-ok) 72%, var(--fd-t1)); }
.badge.info { background: var(--fd-a50); color: var(--fd-a900); }
.spw { flex: none; display: inline-flex; align-items: flex-end; gap: 6px; }
.spark { flex: none; width: 96px; height: 26px; }
.spv { display: none; color: var(--fd-t2); font-size: var(--fd-fs-cap); font-variant-numeric: tabular-nums; white-space: nowrap; }
.spark rect { fill: var(--fd-a300); }
.spark rect.last { fill: var(--fd-a700); }
.sw { flex: none; position: relative; width: 48px; height: 28px; border-radius: 14px; border: 1px solid var(--fd-line); background: var(--fd-sunk); padding: 0; }
.sw::after { content: ""; position: absolute; top: 3px; left: 3px; width: 20px; height: 20px; border-radius: 50%; background: var(--fd-t3); transition: transform .15s, background .15s; }
.sw[aria-checked="true"] { background: var(--fd-a-fill); border-color: var(--fd-a-fill); }
.sw[aria-checked="true"]::after { transform: translateX(20px); background: var(--fd-on-accent); }
.hit { display: inline-flex; align-items: center; min-height: var(--fd-touch); }
.rw { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 8px 0; }
.rw + .rw { border-top: 1px solid var(--fd-line); }
.rw > span:first-child { min-width: 0; display: flex; flex-direction: column; }
.rw b { font-weight: 500; }
.cov { padding: 10px 0; }
.cov + .cov { border-top: 1px solid var(--fd-line); }
.cov .bar { position: relative; height: 10px; margin: 8px 0 4px; border-radius: 5px; background: var(--fd-sunk); overflow: hidden; }
.cov .bar i { position: absolute; left: 0; top: 0; bottom: 0; border-radius: 5px; background: var(--fd-ok); }
.cov.short .bar i { background: var(--fd-attn); }
.cov .l1 { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.rv { padding: 10px 0; }
.rv + .rv { border-top: 1px solid var(--fd-line); }
.rv .sub { font-size: var(--fd-fs-cap); margin: 2px 0 8px; }
.rvb { display: flex; gap: 8px; flex-wrap: wrap; }
.dlink { margin: -4px 0 12px; }
.kf { display: flex; flex-wrap: wrap; gap: 6px; margin: 0 0 4px; }
/* Chips (#153): 40px to the eye, 44px to the finger (::after), one weight so a
   selection never reflows the row; selected = filled + check. */
.kf button, .opts button { position: relative; flex: none; min-height: 40px; padding: 0 12px; border: 1px solid var(--fd-line); border-radius: var(--fd-r-pill); background: transparent; font-size: var(--fd-fs-cap); font-weight: 500; white-space: nowrap; transition: background-color var(--fd-dur-fast) var(--fd-ease), transform var(--fd-dur-fast) var(--fd-ease); }
.kf button::after, .opts button::after { content: ""; position: absolute; inset: -2px 0; }
.kf button[aria-pressed="true"], .opts button[aria-checked="true"] { background: var(--fd-a-fill); border-color: var(--fd-a-fill); color: var(--fd-on-accent); }
.kf button[aria-pressed="true"]::before, .opts button[aria-checked="true"]::before { content: "✓ "; }
.fb { display: flex; flex-wrap: wrap; gap: 8px; margin: 0 0 8px; }
.sq { position: relative; display: flex; flex: 1 1 260px; min-width: 0; }
.sq input[type=search] { flex: 1 1 auto; width: 100%; }
.sq.ai input[type=search] { padding-right: 140px; }
.aib { position: absolute; right: 4px; top: 50%; transform: translateY(-50%); display: inline-flex; align-items: center; gap: 2px; min-height: 36px; max-width: 60%; padding: 0 10px; border: 1px solid var(--fd-a500); border-radius: var(--fd-r-pill); background: var(--fd-a50); color: var(--fd-a900); font-size: var(--fd-fs-cap); font-weight: 500; white-space: nowrap; overflow: hidden; }
.aib::after { content: ""; position: absolute; inset: -4px 0; }
.aib[disabled] { opacity: .7; cursor: progress; }
@media (hover: hover) { .aib:hover:not([disabled]) { background: color-mix(in srgb, var(--fd-a500) 18%, var(--fd-card)); } }
.sortw { display: inline-flex; align-items: center; gap: 6px; flex: 0 1 auto; min-width: 0; }
.sortw label { flex: none; color: var(--fd-t2); font-size: var(--fd-fs-cap); }
.sortw select { min-width: 0; }
.fb input[type=search] { flex: 1 1 160px; min-width: 0; box-sizing: border-box; min-height: var(--fd-touch); padding: 0 12px; border: 1px solid var(--fd-line); border-radius: 10px; background: var(--fd-page); color: var(--fd-t1); font: inherit; }
.fb select { flex: 0 1 auto; min-width: 0; max-width: 100%; min-height: var(--fd-touch); padding: 0 8px; border: 1px solid var(--fd-line); border-radius: 10px; background: var(--fd-page); color: var(--fd-t1); font: inherit; }
.fbtn { display: inline-flex; align-items: center; gap: 6px; min-height: var(--fd-touch); padding: 0 14px; border: 1px solid var(--fd-line); border-radius: var(--fd-r-pill); background: transparent; transition: background-color var(--fd-dur-fast) var(--fd-ease), transform var(--fd-dur-fast) var(--fd-ease); }
@media (hover: hover) { .kf button:hover, .opts button:hover, .fbtn:hover, .afc:hover { background: color-mix(in srgb, var(--fd-t1) 6%, transparent); } .kf button[aria-pressed="true"]:hover, .opts button[aria-checked="true"]:hover { background: var(--fd-a-fill-hi); } .lnk:hover { text-decoration-thickness: 2px; } }
.kf button:active, .opts button:active, .fbtn:active, .afc:active { transform: scale(.98); }
@media (prefers-reduced-motion: reduce) { .kf button, .opts button, .fbtn { transition: none; } .kf button:active, .opts button:active, .fbtn:active, .afc:active { transform: none; } }
.cnt { display: inline-flex; align-items: center; justify-content: center; min-width: 20px; height: 20px; padding: 0 5px; border-radius: 10px; background: var(--fd-a-fill); color: var(--fd-on-accent); font-size: var(--fd-fs-cap); }
.lnk { position: relative; padding: 0; border: 0; background: transparent; color: var(--fd-a-tx); text-decoration: underline; font-size: inherit; min-height: 32px; }
.lnk::after { content: ""; position: absolute; inset: -6px -4px; }
.fcount { margin: 4px 0 6px; }
[hidden] { display: none !important; }
.afl { display: flex; flex-wrap: wrap; gap: 6px; margin: 4px 0 2px; }
.afc { display: inline-flex; align-items: center; gap: 6px; max-width: 100%; min-height: 36px; padding: 0 6px 0 12px; border: 1px solid var(--fd-a500); border-radius: var(--fd-r-pill); background: var(--fd-a50); color: var(--fd-a900); font-size: var(--fd-fs-cap); }
.afc span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.afc i { display: inline-flex; align-items: center; justify-content: center; width: 22px; height: 22px; border-radius: 50%; font-style: normal; font-size: var(--fd-fs-cap); }
.afc:hover i { background: color-mix(in srgb, var(--fd-a500) 22%, transparent); }
.money { position: relative; display: block; }
.money input { padding-right: 28px !important; }
.money span { position: absolute; right: 12px; top: 50%; transform: translateY(-50%); color: var(--fd-t2); pointer-events: none; }
.aihint { margin: 0 0 6px; }
.aiinfo { min-width: 32px; text-decoration: none; }
.plist { margin: 4px 0 4px; padding-left: 18px; }
.nrow2 { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
.nrow2 input { box-sizing: border-box; width: 100%; min-height: var(--fd-touch); padding: 0 12px; border: 1px solid var(--fd-line); border-radius: 10px; background: var(--fd-page); color: var(--fd-t1); font: inherit; }
.tot > div.hl { outline: 2px solid var(--fd-a500); }
.scrim { position: fixed; inset: 0; z-index: 50; display: flex; align-items: flex-end; justify-content: center; background: var(--fd-scrim); animation: ct-fade .2s ease-out; }
.scrim > .sheet { animation: ct-rise .2s ease-out; }
@keyframes ct-fade { from { opacity: 0; } }
@keyframes ct-rise { from { transform: translateY(16px); opacity: 0; } }
@media (prefers-reduced-motion: reduce) { .scrim, .scrim > .sheet { animation: none; } }
.sheet:focus { outline: none; }
.sheet { width: min(480px, 100%); max-height: 90dvh; overflow: auto; padding: 16px; border-radius: 18px 18px 0 0; background: var(--fd-card); box-shadow: var(--fd-sh2); }
.sheet label, .sheet .lbl { display: block; margin: 12px 0 4px; font-size: var(--fd-fs-cap); color: var(--fd-t2); }
.sheet input[type=number], .sheet input[type=date], .sheet input[type=text], .sheet input[type=search], .sheet select { box-sizing: border-box; width: 100%; min-height: var(--fd-touch); padding: 0 12px; border: 1px solid var(--fd-line); border-radius: 10px; background: var(--fd-page); color: var(--fd-t1); font: inherit; }
.nrow { display: grid; grid-template-columns: 90px 1fr; gap: 8px; align-items: center; }
.opts { display: flex; flex-wrap: wrap; gap: 6px; }
.hint { margin-top: 10px; padding: 8px 10px; border-radius: 10px; background: var(--fd-sunk); color: var(--fd-t2); font-size: var(--fd-fs-cap); }
.acts { display: flex; flex-wrap: wrap; justify-content: flex-end; gap: 8px; margin-top: 16px; }
.err { margin-top: 8px; color: var(--fd-danger-tx); font-size: var(--fd-fs-cap); }
button:focus-visible, input:focus-visible, select:focus-visible { outline: 2px solid var(--fd-a500); outline-offset: 2px; }
/* phones (#153): search alone on row one, Filter + sort share row two; the chip rows
   scroll sideways in one line instead of wrapping into two or three */
.fb select { border-radius: var(--fd-r-pill); padding: 0 12px; }
@container contracts (max-width: 519px) {
  .fb .sq { flex-basis: 100%; }
  .fb .fbtn { flex: none; }
  .fb .sortw { flex: 1 1 0; }
  .fb .sortw select { flex: 1 1 auto; }
  #s-chips .kf { flex-wrap: nowrap; overflow-x: auto; scrollbar-width: none; padding: 2px 0; }
  #s-chips .kf::-webkit-scrollbar { display: none; }
}
@container contracts (min-width: 760px) {
  .cols { display: grid; grid-template-columns: minmax(0, 1.5fr) minmax(280px, 1fr); gap: 16px; align-items: start; }
  .scrim { align-items: center; }
  .sheet { border-radius: 18px; }
  .spark { width: 140px; height: 30px; }
  .spv { display: inline; }
}
`;

class FdContracts extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._hass = null;
    this._items = null;
    this._f = null; // the filter spec (contract_filter.py / fd-contract-filter.js)
    this._me = null;
    this._persons = [];
    this._ai = null;
    this._aiMsg = null; // AI answer card: {spec, before, question, errors} | {error} | {need}
    this._fs = null;
    this._consent = null;
    this._reserves = null;
    this._coverage = null;
    this._accounts = [];
    this._err = false;
    this._sheet = null;
    this._dismissed = [];
    this._dis = null; // the "Ausgeblendete" sheet (#158)
    this._wired = false;
  }

  /** A filter spec to open with (e.g. {owners: ["shared"]}); applied on the next load. */
  set initialSpec(spec) { this._initSpec = spec && typeof spec === "object" ? spec : null; }

  get hass() { return this._hass; }
  set hass(h) {
    const first = !this._hass;
    this._hass = h;
    if (first) this.load();
  }

  get _isAdmin() { return !!(this._hass && this._hass.user && this._hass.user.is_admin); }

  /** Subpage contract: the panel calls reload() after a wizard or dialog closes. */
  reload() { return window._fd.refreshing(this, () => this.load()); }

  async load() {
    if (!this._hass) return;
    // Only the newest load may apply its answers: a retry or reload while an
    // older load is still waiting must not be overwritten by it.
    const seq = (this._loadSeq = (this._loadSeq || 0) + 1);
    const stale = () => seq !== this._loadSeq;
    await window._fd.t("ct.title");
    if (stale()) return;
    const failed = this._err;
    this._err = false;
    if (failed || !this._items) this._render(); // "loading" only while there is no list yet
    // The pure filter logic is its own file; same cache-busting query as this module.
    // A failed import is cached per URL, so a retry asks with a fresh query (#150).
    if (!this._cf()) {
      const u = new URL("fd-contract-filter.js" + new URL(import.meta.url).search, import.meta.url);
      if (this._loadTry) u.searchParams.set("retry", String(this._loadTry));
      this._loadTry = (this._loadTry || 0) + 1;
      try { await import(u.href); }
      catch (e) { console.error("fd-contracts: filter module failed to load", e); }
    }
    if (stale()) return;
    if (!this._cf()) {
      // without the filter logic there is no list: show the error state with a retry, never "loading" forever
      this._err = true;
      return this._render();
    }
    if (!this._f) { this._f = this._cf().defaultSpec(); this._restoreSpec(); this._syncToolbar(true); }
    if (this._initSpec) {
      // Opened from a pre-filtered link: that filter alone, so a remembered one cannot hide its scope.
      this._f = this._cf().validateSpec({ ...this._cf().defaultSpec(), ...this._initSpec }).spec;
      this._initSpec = null;
      this._syncToolbar(true);
      if (this._items) this._render(); // the list that is already shown follows the new filter
    }
    // The add-ons (AI search status, reserves, the account list) start now, in
    // parallel, and must not hold the contracts back: the list renders as soon
    // as /contracts and the labels are in.
    const addOns = Promise.allSettled([
      this._hass.callApi("GET", `${DOMAIN}/contracts/query`),
      this._hass.callApi("GET", `${DOMAIN}/reserves`),
      this._isAdmin ? this._hass.callApi("GET", `${DOMAIN}/balances`) : Promise.resolve(null),
      this._isAdmin ? this._hass.callApi("GET", `${DOMAIN}/budget_plan`) : Promise.resolve(null),
    ]);
    try {
      const [r, labels] = await Promise.all([
        // admins also get the series answered "Kein Vertrag", to restore them (#158)
        this._hass.callApi("GET", `${DOMAIN}/contracts${this._isAdmin ? "?include=dismissed" : ""}`),
        window._fd.getLabels(this._hass),
      ]);
      if (stale()) return;
      this._labels = labels;
      // Candidates (#129) are not sure to be contracts: kept out of the list
      // and the totals, asked under "Prüfen" (#130).
      this._me = (r && r.viewer && r.viewer.me) || null;
      this._persons = (r && r.viewer && r.viewer.persons) || [];
      const all = (r && r.contracts) || [];
      this._items = all.filter((c) => !c.candidate);
      this._candidates = all.filter((c) => c.candidate && c.status !== "ended");
      this._dismissed = (r && r.dismissed) || [];
    } catch (e) {
      if (stale()) return;
      console.warn("fd-contracts: load failed:", e);
      this._err = true;
      this._items = null;
    }
    this._render();

    const [ai, res, bal, plan] = await addOns;
    if (stale()) return;
    // The AI search is an add-on too: no status, no AI row.
    this._ai = ai.status === "fulfilled" ? ai.value : null;
    // Reserves are an add-on: a failure there must not hide the contracts.
    const rv = res.status === "fulfilled" ? res.value : null;
    this._reserves = (rv && rv.reserves) || null;
    this._coverage = (rv && rv.coverage) || null;
    // Without the plan's positions the contract sheet hides their select.
    this._positions = (plan.status === "fulfilled" && plan.value && plan.value.positions) || [];
    this._accounts = [];
    // No account list on failure: the toggles simply stay hidden.
    if (bal.status === "fulfilled" && bal.value) {
      const saved = new Map(((this._coverage && this._coverage.accounts) || []).map((a) => [a.account_key, a.savings]));
      this._accounts = Object.values(bal.value)
        .filter((a) => a && typeof a === "object" && !a.error && a.account_key)
        .map((a) => ({
          key: a.account_key,
          name: a.custom_name || a.account_name || a.name || a.institution || a.account_key,
          institution: [a.institution, a.iban_masked].filter(Boolean).join(" · "),
          savings: a.savings != null ? !!a.savings : !!saved.get(a.account_key),
        }));
    }
    this._render();
  }

  // ---- formatting -------------------------------------------------------
  _m(v, dec = 0) {
    return window._fd.money(v, { dec });
  }
  _lang() { return (this._hass && this._hass.language) || navigator.language || "de"; }
  _date(iso, long = false) {
    const d = new Date(`${iso}T12:00:00`);
    if (isNaN(d)) return "";
    return d.toLocaleDateString(this._lang(), long ? { day: "numeric", month: "short", year: "numeric" } : { day: "numeric", month: "short" });
  }
  _catLabel(c) {
    const k = `ct.cat.${c}`;
    const s = tr(k);
    return s !== k ? s : (window._fd.CAT_LABELS || {})[c] || c || "";
  }
  _catIcon(c) { return (window._fd.CAT_ICONS || {})[c] || "📦"; }
  _ownerLabel(o) { return o === "shared" ? tr("ct.owner.shared") : o || ""; }

  // ---- render -----------------------------------------------------------
  // The shell (styles, header, toolbar with the search field) is built once (#151);
  // a render only refills the slots whose markup changed, so typing, hover and
  // focus survive every filter change and the stylesheet is parsed once.
  _shell() {
    const sh = this.shadowRoot;
    if (sh.querySelector(".root")) return;
    const e = window._fd.escHtml;
    const head = this.hasAttribute("embedded") ? "" : `<fd-subpage-header title="${e(tr("ct.title"))}"></fd-subpage-header>`;
    // members get no payment purposes (aggregate view), so the field only promises names (#160)
    const ph = tr(this._isAdmin ? "ct.search.ph" : "ct.search.ph_member");
    const sortOpt = (v) => `<option value="${v}">${e(tr(`ct.sort.${v}`))}</option>`;
    sh.innerHTML = `<style>${window._fd.SHARED_CSS}${CSS}</style><div class="root">${head}
<div id="s-state"></div>
<div class="cols" hidden><div class="main">
  <div id="s-banner"></div><div id="s-tot"></div>
  <section class="card" aria-label="${e(tr("ct.title"))}">
    <div class="fb" role="search">
      <span class="sq"><input type="search" id="f-q" maxlength="200" autocomplete="off" placeholder="${e(ph)}" aria-label="${e(tr("ct.search.label"))}">
        <button type="button" class="aib" id="ai-go" data-act="ai-ask" hidden><span aria-hidden="true">✨</span> <span>${e(tr("ct.ai.ask"))}</span></button></span>
      <button type="button" class="fbtn" id="f-open" data-act="fsheet" aria-haspopup="dialog">${e(tr("ct.filter.open"))}<span class="cnt" hidden></span></button>
      <span class="sortw"><label for="f-sort">${e(tr("ct.sort.by"))}</label><select id="f-sort">${sortOpt("deadline")}${sortOpt("amount")}</select></span>
    </div>
    <div id="s-ai"></div><div id="s-chips"></div><div id="s-list"></div><div id="s-add"></div>
  </section>
  <div id="s-review"></div>
</div><div id="s-side"></div></div>
<div id="sheet"></div></div>`;
    this._slots = {};
    if (!this._wired) { this._wired = true; this._wire(); }
  }

  /** Fill one slot; unchanged markup is left alone (keeps hover, focus and running transitions). */
  _put(id, html) {
    if (this._slots[id] === html) return;
    this._slots[id] = html;
    const el = this.shadowRoot.getElementById(id);
    if (el) el.innerHTML = html;
  }

  /** Toolbar state from the spec. The search text is only written on `force` (restore, reset,
   *  removing the search chip) – never while typing, so a trailing space survives (#150). */
  _syncToolbar(force = false) {
    const sh = this.shadowRoot;
    if (!this._f || !sh.getElementById("f-q")) return;
    if (force) sh.getElementById("f-q").value = this._f.q;
    sh.getElementById("f-sort").value = this._f.sort;
    const n = this._active().length;
    const cnt = sh.querySelector("#f-open .cnt");
    cnt.hidden = !n;
    cnt.textContent = n ? String(n) : "";
    if (n) cnt.setAttribute("aria-label", tr("ct.filter.active", { n })); else cnt.removeAttribute("aria-label");
  }

  _render() {
    this._shell();
    const sh = this.shadowRoot;
    const e = window._fd.escHtml;
    // A re-render (e.g. reserves arriving late) must not drop the keyboard focus (QA #117).
    const keep = this._focusAfter || this._focusSel();
    this._focusAfter = null;
    const state = sh.getElementById("s-state");
    const cols = sh.querySelector(".cols");
    if (this._err || !this._items) {
      state.innerHTML = this._err
        ? `<div class="msg" role="alert">${e(tr("ct.error"))}<br><button class="btn" data-act="retry">${e(tr("ct.retry"))}</button></div>`
        : `<div class="msg" role="status">${e(tr("ct.loading"))}</div>`;
      state.hidden = false;
      cols.hidden = true;
    } else {
      state.innerHTML = "";
      state.hidden = true;
      cols.hidden = false;
      this._main();
      this._syncToolbar();
      this._syncAi();
    }
    if (this._fs) this._paintSheet(); // the filter sheet shows the live count
    if (keep) {
      const el = sh.querySelector(keep);
      if (el && sh.activeElement !== el) el.focus();
    }
    this._keepFocusInSheet();
  }

  /** Selector of the focused control (its id or its data-* attributes), to find it again after a repaint. */
  _focusSel() {
    const a = this.shadowRoot.activeElement;
    if (!a) return null;
    if (a.id) return `#${window.CSS.escape(a.id)}`;
    const ds = Object.entries(a.dataset || {});
    if (!ds.length) return null;
    const attr = (k) => k.replace(/[A-Z]/g, (m) => `-${m.toLowerCase()}`);
    return a.tagName.toLowerCase() + ds.map(([k, v]) => `[data-${attr(k)}="${window.CSS.escape(v)}"]`).join("");
  }

  _kindOf(c) { return c.kind || "contract"; }

  _cf() { return window._fd.contractFilter; }

  /** Everything the filter works on: confirmed series plus (admin) the candidates under review. */
  _pool() { return [...(this._items || []), ...(this._candidates || [])]; }

  _ctx() { return { me: this._me, persons: this._persons }; }

  _storageKey() {
    const u = this._hass && this._hass.user;
    return `fd_contracts_filter_${(u && u.id) || "anon"}`;
  }

  _restoreSpec() {
    try {
      const raw = window.localStorage.getItem(this._storageKey());
      if (raw) this._f = this._cf().validateSpec(JSON.parse(raw)).spec;
    } catch (e) { /* storage blocked or damaged: start with no filter */ }
  }

  _saveSpec() {
    try { window.localStorage.setItem(this._storageKey(), JSON.stringify(this._f)); }
    catch (e) { /* storage blocked: the filter just is not remembered */ }
  }

  /** The one way every control (chips, sheet, AI answer) changes the filter. */
  _setSpec(partial) {
    this._f = this._cf().validateSpec({ ...this._f, ...partial }).spec;
    this._saveSpec();
    this._render();
  }

  _toggleIn(field, value) {
    const cur = this._f[field];
    this._setSpec({ [field]: cur.includes(value) ? cur.filter((v) => v !== value) : [...cur, value] });
  }

  /** Every active filter, one entry per removable value: the one definition behind the
   *  counter, the Filter badge, the reset link and the chip row (#149, #155). */
  _active() {
    const f = this._f;
    if (!f) return [];
    const out = [];
    if (f.q) out.push({ key: "q", label: tr("ct.af.q", { v: f.q }) });
    for (const k of f.kinds) out.push({ key: `kind:${k}`, label: `${tr("ct.fld.kinds")}: ${tr(`ct.kind.${k}`)}`, chip: true });
    for (const s of f.statuses) out.push({ key: `status:${s}`, label: `${tr("ct.fld.statuses")}: ${tr(`ct.status.${s}`)}`, chip: true });
    for (const c of f.categories) out.push({ key: `cat:${c}`, label: `${tr("ct.f.category")}: ${this._catLabel(c)}` });
    for (const l of f.labels) out.push({ key: `lbl:${l}`, label: `${tr("ct.fld.labels")}: ${window._fd.labelName(l, this._labels)}` });
    for (const o of f.owners) out.push({ key: `own:${o}`, label: `${tr("ct.f.owner")}: ${this._ownerName(o)}` });
    if (f.amount_min != null || f.amount_max != null) {
      const lo = f.amount_min, hi = f.amount_max;
      const key = lo != null && hi != null ? "ct.af.range" : lo != null ? "ct.af.min" : "ct.af.max";
      out.push({ key: "range", label: tr(key, { min: this._m(lo), max: this._m(hi) }) });
    }
    return out;
  }

  /** The spec without one active filter (see _active keys). */
  _without(key) {
    const f = this._f;
    const [kind, ...rest] = key.split(":");
    const v = rest.join(":");
    const drop = (field) => ({ [field]: f[field].filter((x) => x !== v) });
    if (kind === "q") return { q: "" };
    if (kind === "range") return { amount_min: null, amount_max: null };
    return drop({ kind: "kinds", status: "statuses", cat: "categories", lbl: "labels", own: "owners" }[kind]);
  }

  _removeFilter(key) {
    if (key === "range" && this._fs) this._fs = { min: "", max: "", rangeErr: false };
    this._setSpec(this._without(key));
    if (key === "q") this._syncToolbar(true);
  }

  /** Rows a spec would show (same pool and context as the list). */
  _countWith(partial) {
    return this._cf().apply(this._pool(), { ...this._f, ...partial }, this._ctx()).items.length;
  }

  /** The set "n of m" counts against: the default view, plus the candidates once "Zu prüfen" is picked. */
  _reachable() {
    const cf = this._cf();
    const statuses = this._f.statuses.length ? [...new Set(["active", "overdue", "ended", ...this._f.statuses])] : [];
    return cf.apply(this._pool(), { ...cf.defaultSpec(), statuses }, this._ctx()).items.length;
  }

  _chip(attr, value, label, n, pressed) {
    const e = window._fd.escHtml;
    return `<button type="button" data-${attr}="${e(value)}" aria-pressed="${pressed}">${e(label)}${n == null ? "" : ` · ${n}`}</button>`;
  }

  // Chip counts: the pool filtered by every other dimension, so a chip never promises rows it cannot show (#149).
  _kindFilterHtml() {
    const present = (k) => (this._items || []).some((c) => this._kindOf(c) === k);
    const kinds = KINDS.filter((k) => present(k) || this._f.kinds.includes(k));
    if (kinds.length < 2 && !this._f.kinds.length) return "";
    const e = window._fd.escHtml;
    return `<div class="kf" role="group" aria-label="${e(tr("ct.kind.filter"))}">${this._chip("kind", "all", tr("ct.kind.all"), this._countWith({ kinds: [] }), !this._f.kinds.length)}${kinds.map((k) => this._chip("kind", k, tr(`ct.kind.${k}`), this._countWith({ kinds: [k] }), this._f.kinds.includes(k))).join("")}</div>`;
  }

  _statusFilterHtml() {
    const cf = this._cf();
    const pool = this._pool();
    const shown = cf.STATUSES.filter((s) => pool.some((c) => cf.statusOf(c) === s) || this._f.statuses.includes(s));
    if (shown.length < 2 && !this._f.statuses.length) return "";
    const e = window._fd.escHtml;
    // "Alle" = the default: active, overdue and ended – the candidates have their own chip
    return `<div class="kf" role="group" aria-label="${e(tr("ct.status.filter"))}">${this._chip("status", "all", tr("ct.status.all"), this._countWith({ statuses: [] }), !this._f.statuses.length)}${shown.map((s) => this._chip("status", s, tr(`ct.status.${s}`), this._countWith({ statuses: [s] }), this._f.statuses.includes(s))).join("")}</div>`;
  }

  /** Removable chips for the filters that are not visible as a pressed chip above (#155). */
  _activeChipsHtml() {
    const e = window._fd.escHtml;
    const list = this._active().filter((a) => !a.chip);
    if (!list.length) return "";
    return `<div class="afl" role="group" aria-label="${e(tr("ct.af.title"))}">${list.map((a) => `<button type="button" class="afc" data-rm="${e(a.key)}" aria-label="${e(tr("ct.af.remove", { filter: a.label }))}"><span>${e(a.label)}</span><i aria-hidden="true">✕</i></button>`).join("")}</div>`;
  }

  _countHtml(res) {
    const e = window._fd.escHtml;
    const filtered = this._active().length > 0;
    const cands = this._isAdmin ? (this._candidates || []).length : 0;
    let h;
    if (!filtered) {
      h = e(tr(res.items.length === 1 ? "ct.filter.count_one" : "ct.filter.count_all", { n: res.items.length }));
      if (cands) h += ` · <button type="button" class="lnk" data-act="goreview">${e(tr("ct.filter.review", { n: cands }))}</button>`;
    } else {
      h = `${e(tr("ct.filter.count", { n: res.items.length, total: this._reachable() }))} <button type="button" class="lnk" data-act="freset">${e(tr("ct.filter.reset_all"))}</button>`;
    }
    return `<p class="muted fcount" role="status" aria-live="polite">${h}</p>`;
  }

  /** No rows: name the filter whose removal brings back the most rows, with a one-tap removal (#155). */
  _noMatchHtml() {
    const e = window._fd.escHtml;
    let best = null;
    for (const a of this._active()) {
      const n = this._countWith(this._without(a.key));
      if (n > 0 && (!best || n > best.n)) best = { ...a, n };
    }
    if (!best) return `<p class="muted">${e(tr("ct.no_match"))} <button type="button" class="lnk" data-act="freset">${e(tr("ct.filter.reset_all"))}</button></p>`;
    return `<p class="muted">${e(tr("ct.no_match"))} ${e(tr(best.n === 1 ? "ct.no_match_one" : "ct.no_match_cause", { filter: best.label, n: best.n }))}</p>
  <div class="rvb"><button type="button" class="btn ghost" data-rm="${e(best.key)}">${e(tr("ct.af.remove", { filter: best.label }))}</button>
  <button type="button" class="btn ghost" data-act="freset">${e(tr("ct.filter.reset_all"))}</button></div>`;
  }

  // ---- optional AI search (#118, purpose contract_query) --------------------
  _aiOffered() {
    const a = this._ai;
    return !!(a && a.available !== false && a.usable && this._isAdmin);
  }

  /** What an AI answer changed against the filter it replaced (#156): one entry per
   *  changed field, the sort only when it changed. Values inside a field are "or". */
  _specChanges(spec, before) {
    const lang = this._lang();
    const or = (xs) => { try { return new Intl.ListFormat(lang, { type: "disjunction" }).format(xs); } catch (e) { return xs.join(" / "); } };
    const same = (a, b) => a.length === b.length && a.every((x) => b.includes(x));
    const cleared = tr("ct.ai.cleared");
    const out = [];
    const arr = (field, fn) => {
      if (same(spec[field], before[field] || [])) return;
      out.push(`${tr(`ct.fld.${field}`)}: ${spec[field].length ? or(spec[field].map(fn)) : cleared}`);
    };
    if (spec.q !== (before.q || "")) out.push(`${tr("ct.fld.q")}: ${spec.q ? `„${spec.q}“` : cleared}`);
    arr("kinds", (k) => tr(`ct.kind.${k}`));
    arr("statuses", (s) => tr(`ct.status.${s}`));
    arr("categories", (c) => this._catLabel(c));
    arr("labels", (i) => window._fd.labelName(i, this._labels));
    arr("owners", (o) => this._ownerName(o));
    for (const f of ["amount_min", "amount_max"]) {
      if (spec[f] !== (before[f] ?? null)) out.push(`${tr(`ct.fld.${f}`)}: ${spec[f] != null ? this._m(spec[f]) : cleared}`);
    }
    if (spec.aggregate !== (before.aggregate ?? null)) out.push(`${tr("ct.fld.aggregate")}: ${spec.aggregate ? tr(`ct.agg.${spec.aggregate}`) : cleared}`);
    if (spec.sort !== before.sort) out.push(`${tr("ct.fld.sort")}: ${tr(`ct.sort.${spec.sort}`)}`);
    return out;
  }

  /** The changes as one sentence. Built here, not through tr(): the parts carry user text. */
  _changesSentence(spec, before) {
    const parts = this._specChanges(spec, before);
    if (!parts.length) return tr("ct.ai.nochange");
    let joined;
    try { joined = new Intl.ListFormat(this._lang(), { type: "conjunction" }).format(parts); } catch (e) { joined = parts.join("; "); }
    return `${tr("ct.ai.result")} ${joined}.`;
  }

  /** Under the search row: the answer card, an error, the empty-field hint and one short
   *  privacy line (#156). Revoking lives in Settings only. */
  _aiHtml() {
    if (!this._aiOffered()) return "";
    const e = window._fd.escHtml;
    const a = this._ai;
    if (!a.consented) return `<p class="muted aihint">${e(tr("ct.ai.offer"))}</p>`;
    let html = "";
    const m = this._aiMsg;
    if (m && m.need) html += `<p class="muted aihint" role="status">${e(tr("ct.ai.need"))}</p>`;
    if (m && m.error) html += `<p class="err aihint" role="alert">${e(m.error)}</p>`;
    if (m && m.spec) {
      const dropped = [...new Set((m.errors || []).map((x) => x.field))];
      const unreadable = dropped.includes("_");
      const names = dropped.filter((f) => f !== "_").map((f) => { const t = tr(`ct.fld.${f}`); return t === `ct.fld.${f}` ? f : t; });
      html += `<div class="hint aicard" role="status"><b>${e(tr("ct.ai.parsed"))}</b> <span>„${e(m.question)}“</span>
  <div>${e(this._changesSentence(m.spec, m.before))}</div>
  ${unreadable ? `<div>${e(tr("ct.ai.unreadable"))}</div>` : ""}
  ${names.length ? `<div>${e(tr("ct.ai.dropped", { fields: names.join(", ") }))}</div>` : ""}
  <div class="rvb" style="margin-top:6px"><button type="button" class="btn ghost" data-act="ai-undo">${e(tr("ct.ai.undo"))}</button>
  <button type="button" class="btn ghost" data-act="fsheet">${e(tr("ct.ai.adjust"))}</button>
  <button type="button" class="btn ghost" data-act="ai-keep">${e(tr("ct.ai.keep"))}</button></div></div>`;
    }
    const r = a.remaining;
    const low = r != null && r <= 5 ? ` ${e(tr("ct.ai.left", { n: r }))}` : "";
    const open = !!this._aiInfo;
    html += `<p class="muted aihint">${e(tr("ct.ai.privacy"))}${low} <button type="button" class="lnk aiinfo" data-act="ai-info" aria-expanded="${open}" aria-controls="ai-more" aria-label="${e(tr("ct.ai.privacy_more"))}">ⓘ</button></p>
  <p class="muted aihint" id="ai-more"${open ? "" : " hidden"}>${e(tr("ct.ai.sends"))}</p>`;
    return html;
  }

  /** The ✨ button in the search field: shown with the AI offered, busy while a question runs. */
  _syncAi() {
    const sh = this.shadowRoot;
    const b = sh.getElementById("ai-go");
    if (!b) return;
    const on = this._aiOffered();
    b.hidden = !on;
    sh.querySelector(".sq").classList.toggle("ai", on);
    b.disabled = !!this._aiBusy;
    if (this._aiBusy) b.setAttribute("aria-busy", "true"); else b.removeAttribute("aria-busy");
    const label = tr(this._aiBusy ? "ct.ai.busy" : "ct.ai.ask");
    if (b.lastElementChild.textContent !== label) b.lastElementChild.textContent = label;
  }

  _aiErr(err) {
    const code = err && err.body && err.body.error;
    const key = code ? `ct.ai.err.${code}` : "";
    const t = key ? tr(key) : "";
    return t && t !== key ? t : tr("ct.ai.err.generic");
  }

  /** No consent yet: ask first (admin grants it; the dialog shows what leaves Home Assistant). */
  async _aiConsentOpen() {
    this._consent = { error: "", busy: false, meta: null };
    try {
      const c = await this._hass.callApi("GET", `${DOMAIN}/setup/ai/consents`);
      this._consent.meta = ((c && c.purposes) || {}).contract_query || null;
    } catch (e) { /* the dialog still states the essentials */ }
    this._paintSheet();
    this.shadowRoot.querySelector("#sheet button")?.focus();
  }

  async _consentGrant(granted) {
    const c = this._consent;
    if (!c || c.busy) return;
    c.busy = true;
    try {
      await this._hass.callApi("PUT", `${DOMAIN}/setup/ai/consents`, { purpose: "contract_query", granted });
    } catch (e) {
      c.busy = false;
      c.error = tr("ct.ai.err.generic");
      return this._paintSheet();
    }
    this._ai = { ...this._ai, consented: granted };
    this._closeSheet();
    this._render();
    // the question that led to the dialog is still in the field: ask it now
    // (after _closeSheet's focus return, so an empty field can take the focus)
    if (granted) setTimeout(() => this._aiAsk(), 0);
  }

  /** The search field's text goes to the AI as a question (#156). The filter it replaces is
   *  kept, so "Rückgängig" brings it back; a second question keeps the first one's starting point. */
  async _aiAsk() {
    if (this._aiBusy || !this._aiOffered()) return;
    if (!this._ai.consented) return this._aiConsentOpen();
    const field = this.shadowRoot.getElementById("f-q");
    const q = ((field && field.value) || "").trim();
    if (!q) {
      this._aiMsg = { need: true };
      this._render();
      return field?.focus();
    }
    // the field held a question, not a search text: the filter to come back to has none
    clearTimeout(this._qTimer);
    const before = this._aiMsg && this._aiMsg.spec ? this._aiMsg.before : { ...structuredClone(this._f), q: "" };
    this._aiBusy = true;
    this._aiMsg = null;
    this._render();
    try {
      const r = await this._hass.callApi("POST", `${DOMAIN}/contracts/query`, { question: q });
      // the very same normalisation as a hand-set filter
      const spec = this._cf().validateSpec(r.spec).spec;
      this._f = spec;
      this._saveSpec();
      this._syncToolbar(true);
      this._aiMsg = { spec, before, question: q, errors: r.errors || [] };
      if (this._ai.remaining != null) this._ai = { ...this._ai, remaining: Math.max(0, this._ai.remaining - 1) };
    } catch (e) {
      const code = e && e.body && e.body.error;
      if (code === "consent_required") this._ai = { ...this._ai, consented: false };
      // the question stays in the field; the list filters by it like any typed text
      this._f = this._cf().validateSpec({ ...this._f, q }).spec;
      this._saveSpec();
      this._aiMsg = { error: this._aiErr(e) };
    }
    this._aiBusy = false;
    this._focusAfter = "#ai-go";
    this._render();
  }

  /** "Rückgängig": back to the filter the AI answer replaced, also in the saved spec. */
  _aiUndo() {
    const m = this._aiMsg;
    if (!m || !m.before) return;
    this._f = this._cf().validateSpec(m.before).spec;
    this._aiMsg = null;
    this._saveSpec();
    this._syncToolbar(true);
    this._focusAfter = "#f-q";
    this._render();
  }

  _paintConsent(host) {
    const e = window._fd.escHtml;
    const c = this._consent;
    const meta = c.meta || { pros: [], risks: [] };
    const list = (keys) => `<ul class="plist">${(keys || []).slice(0, 3).map((k) => `<li>${e(tr(k))}</li>`).join("")}</ul>`;
    const admin = this._isAdmin;
    this._putSheet(host, "aria-label", tr("ct.ai.consent.title"), `
  <h3>${e(tr("ct.ai.consent.title"))}</h3>
  <p class="muted" style="margin:0">${e(tr("ct.ai.consent.mode"))}</p>
  <p>${e(tr("ct.ai.consent.sends"))}</p>
  <div class="lbl">${e(tr("settings.ai.pros"))}</div>${list(meta.pros)}
  <div class="lbl">${e(tr("settings.ai.risks"))}</div>${list(meta.risks)}
  <p class="muted">${e(tr("ct.ai.consent.revoke"))}</p>
  ${admin ? "" : `<div class="hint">${e(tr("ct.ai.consent.admin"))}</div>`}
  ${c.error ? `<div class="err" role="alert">${e(c.error)}</div>` : ""}
  <div class="acts"><button type="button" class="btn ghost" data-act="cancel">${e(tr("ct.cancel"))}</button>
  ${admin ? `<button type="button" class="btn" data-act="consent-yes" ${c.busy ? "disabled" : ""}>${e(tr("ct.ai.consent.yes"))}</button>` : ""}</div>`);
  }

  /** Mount or refill the one sheet. The scrim and dialog nodes stay across repaints (#151),
   *  so only a fresh open plays the enter transition. */
  _putSheet(host, ariaAttr, ariaValue, inner) {
    let scrim = host.querySelector(":scope > .scrim");
    if (!scrim) {
      // the enter animation runs once per node; refills keep the node, so it never replays
      host.innerHTML = `<div class="scrim" data-act="scrim"><div class="sheet" role="dialog" aria-modal="true" tabindex="-1"></div></div>`;
      scrim = host.firstElementChild;
    }
    const sheet = scrim.firstElementChild;
    sheet.removeAttribute("aria-label");
    sheet.removeAttribute("aria-labelledby");
    sheet.setAttribute(ariaAttr, ariaValue);
    sheet.innerHTML = inner;
  }

  // ---- filter sheet -----------------------------------------------------------
  _ownerName(o) {
    if (o === "me") return tr("ct.owner.me");
    if (o === "partner") return tr("ct.owner.partner");
    return this._ownerLabel(o);
  }

  _openFilterSheet() {
    this._sheet = null;
    this._add = null;
    this._fs = { min: this._f.amount_min ?? "", max: this._f.amount_max ?? "", rangeErr: false };
    this._paintSheet();
    this.shadowRoot.querySelector("#sheet button")?.focus();
  }

  _paintFilter(host) {
    const e = window._fd.escHtml;
    const f = this._f;
    const pool = this._pool();
    const press = (attr, v, label, on) => `<button type="button" data-${attr}="${e(v)}" aria-pressed="${on}">${e(label)}</button>`;
    const cats = [...new Set([...pool.map((c) => c.category).filter(Boolean), ...f.categories])];
    const ids = [...new Set([...pool.flatMap((c) => c.labels || []), ...f.labels])];
    const owners = [];
    if (this._me) owners.push("me");
    // members only receive shared contracts and their own: a "Partner" chip could never match (#160)
    if (this._isAdmin && (this._persons || []).some((p) => p && p !== this._me)) owners.push("partner");
    owners.push("shared");
    for (const o of f.owners) if (!owners.includes(o)) owners.push(o);
    const res = this._cf().apply(pool, f, this._ctx());
    const fs = this._fs;
    const money = (id, fa, v, ph, label) => `<span class="money"><input type="number" inputmode="decimal" min="0" step="1" id="${id}" data-fa="${fa}" value="${e(String(v))}" placeholder="${e(ph)}" aria-label="${e(label)}"><span aria-hidden="true">€</span></span>`;
    this._putSheet(host, "aria-label", tr("ct.filter.title"), `
  <h3>${e(tr("ct.filter.title"))}</h3>
  ${cats.length ? `<div class="lbl" id="fl-cat">${e(tr("ct.f.category"))}</div><div class="kf" role="group" aria-labelledby="fl-cat">${cats.map((c) => press("fcat", c, this._catLabel(c), f.categories.includes(c))).join("")}</div>` : ""}
  ${ids.length ? `<div class="lbl" id="fl-lbl">${e(tr("ct.fld.labels"))}</div><div class="kf" role="group" aria-labelledby="fl-lbl">${ids.map((i) => press("flbl", i, window._fd.labelName(i, this._labels), f.labels.includes(i))).join("")}</div>` : ""}
  <div class="lbl" id="fl-own">${e(tr("ct.f.owner"))}</div><div class="kf" role="group" aria-labelledby="fl-own">${owners.map((o) => press("fown", o, this._ownerName(o), f.owners.includes(o))).join("")}</div>
  <div class="lbl" id="fl-amt">${e(tr("ct.f.range"))}</div>
  <div class="nrow2" role="group" aria-labelledby="fl-amt">
    ${money("fa-min", "min", fs.min, tr("ct.f.from"), tr("ct.fld.amount_min"))}
    ${money("fa-max", "max", fs.max, tr("ct.f.to"), tr("ct.fld.amount_max"))}
  </div>
  ${fs.rangeErr ? `<div class="err" role="alert">${e(tr("ct.f.range_err"))}</div>` : ""}
  <p class="muted fcount" role="status" aria-live="polite">${e(this._active().length ? tr("ct.filter.count", { n: res.items.length, total: this._reachable() }) : tr(res.items.length === 1 ? "ct.filter.count_one" : "ct.filter.count_all", { n: res.items.length }))}</p>
  <div class="acts"><button type="button" class="btn ghost" data-act="freset">${e(tr("ct.filter.reset_all"))}</button>
  <button type="button" class="btn" data-act="cancel">${e(tr("ct.filter.done"))}</button></div>`);
  }

  _setRange() {
    const num = (v) => (v === "" || v == null ? null : Number(v));
    const lo = num(this._fs.min), hi = num(this._fs.max);
    this._fs.rangeErr = lo != null && hi != null && lo > hi;
    this._f = this._cf().validateSpec({ ...this._f, amount_min: lo, amount_max: this._fs.rangeErr ? null : hi }).spec;
    this._saveSpec();
    this._render();
  }

  /** Refill the slots of the shell; slots whose markup did not change stay untouched. */
  _main() {
    const e = window._fd.escHtml;
    const pool = this._pool();
    const res = this._cf().apply(pool, this._f, this._ctx());
    const oneKind = res.items.length > 1 && new Set(res.items.map((c) => this._kindOf(c))).size === 1;
    const list = res.items.length
      ? res.items.map((c) => this._row(c, oneKind)).join("")
      : pool.length ? this._noMatchHtml() : `<p class="muted">${e(tr("ct.empty"))}</p>`;
    this._put("s-banner", this._bannerHtml());
    this._put("s-tot", res.totals.count ? `<section class="card">${this._totalsHtml(res.totals, res.items)}</section>` : "");
    this._put("s-ai", this._aiHtml());
    this._put("s-chips", `${this._kindFilterHtml()}${this._statusFilterHtml()}${this._activeChipsHtml()}${this._countHtml(res)}`);
    this._put("s-list", list);
    this._put("s-add", this._isAdmin ? `<div class="acts" style="margin-top:8px"><button type="button" class="btn ghost" data-act="add">${e(tr("ct.add.open"))}</button></div>` : "");
    this._put("s-review", this._reviewHtml());
    this._put("s-side", this._reservesHtml());
  }

  // The totals of the filtered set (contract_filter.totals): fixed = contracts + subscriptions,
  // regular = regular + irregular spending. Without a status filter ended contracts stay
  // listed but are not summed – the note says so (#149).
  _totalsHtml(t, shown) {
    const e = window._fd.escHtml;
    const hl = this._f.aggregate;
    const filtered = this._active().length > 0;
    const cf = this._cf();
    const endedOut = this._f.statuses.length ? 0 : (shown || []).filter((c) => cf.statusOf(c) === "ended").length;
    const excl = endedOut ? `<p class="muted" style="margin:4px 0 0">${e(tr(endedOut === 1 ? "ct.total_excl_ended_one" : "ct.total_excl_ended", { n: endedOut }))}</p>` : "";
    const block = (g, label, note) => `${label ? `<h3 class="tl">${e(label)}</h3>` : ""}<div class="tot"><div${hl === "month" ? ' class="hl"' : ""}><span>${e(tr("ct.total_month"))}</span><b>${e(this._m(g.monthly))}</b></div>
      <div${hl === "year" ? ' class="hl"' : ""}><span>${e(tr("ct.total_year"))}</span><b>${e(this._m(g.yearly))}</b></div></div>
      <p class="muted" style="margin:8px 0 0">${e(note)}</p>`;
    if (filtered && !(t.fixed.count && t.regular.count)) {
      return block(t, "", tr("ct.total_note_filtered", { n: t.count })) + excl;
    }
    if (!t.regular.count) return block(t.fixed, "", tr("ct.total_note", { n: t.fixed.count })) + excl;
    const parts = [];
    if (t.fixed.count) parts.push(block(t.fixed, tr("ct.total_fixed"), filtered ? tr("ct.total_note_filtered", { n: t.fixed.count }) : tr("ct.total_note", { n: t.fixed.count })));
    parts.push(block(t.regular, tr("ct.total_regular"), filtered ? tr("ct.total_note_filtered", { n: t.regular.count }) : tr("ct.total_regular_note", { n: t.regular.count })));
    return parts.join(`<div class="tsep"></div>`) + excl;
  }

  /** Top of the page (#158): the member note, or "N Vorschläge prüfen" while candidates wait,
   *  plus the undo line after "Kein Vertrag". */
  _bannerHtml() {
    const e = window._fd.escHtml;
    if (!this._isAdmin) return `<p class="note" role="note">${e(tr("ct.member_note"))}</p>`;
    const n = (this._candidates || []).length;
    const undo = this._undo ? `<div class="note" role="status"><span>${e(tr("ct.review.hidden", { name: this._undo.name }))}</span>
  <button type="button" class="lnk" data-act="undo-review">${e(tr("ct.review.undo"))}</button></div>` : "";
    // after the short undo, "Kein Vertrag" stays reversible from here (#158)
    const nd = (this._dismissed || []).length;
    const dis = nd ? `<p class="muted dlink"><button type="button" class="lnk" data-act="dis-open" aria-haspopup="dialog">${e(tr("ct.dismissed.open", { n: nd }))}</button></p>` : "";
    if (!n) return undo + dis;
    return `${undo}<button type="button" class="banner" data-act="goreview"><span>${e(tr(n === 1 ? "ct.review.banner_one" : "ct.review.banner", { n }))}</span><span aria-hidden="true">›</span></button>${dis}`;
  }

  _reviewHtml() {
    const cands = this._isAdmin ? this._candidates || [] : [];
    if (!cands.length) return "";
    const e = window._fd.escHtml;
    const rows = cands.map((c) => {
      const why = ((c.confidence && c.confidence.reasons) || []).map((r) => tr(`ct.reason.${r}`)).join(" · ");
      const sub = [tr(`ct.interval.${c.interval}`), tr("ct.per_month", { amount: this._m(this._monthly(c), 2) })].join(" · ");
      const busy = this._reviewing === c.id ? " disabled" : "";
      return `<div class="rv"><div class="l1"><span class="nm"><i aria-hidden="true">${this._catIcon(c.category)}</i><span>${e(c.display_name || c.creditor)}</span></span>
  <span class="badge info" data-tip="${e(why)}" aria-label="${e(tr("ct.review.why") + ": " + why)}">${e(tr("ct.review.why"))}</span></div>
<div class="sub muted">${e(sub)}</div>
<div class="rvb"><button type="button" class="btn" data-review="contract" data-id="${e(c.id)}"${busy}>${e(tr("ct.review.yes"))}</button>
  <button type="button" class="btn ghost" data-review="not_contract" data-id="${e(c.id)}"${busy}>${e(tr("ct.review.no"))}</button></div></div>`;
    }).join("");
    return `<section class="card" aria-label="${e(tr("ct.review.title"))}"><h3 id="rv-h" tabindex="-1">${e(tr("ct.review.title"))}</h3>
  <p class="muted" style="margin:0 0 8px">${e(tr("ct.review.say"))}</p>${rows}</section>`;
  }

  async _review(id, answer) {
    if (this._reviewing) return;
    this._reviewing = id;
    this._render();
    try {
      const upd = await this._hass.callApi("PUT", `${DOMAIN}/contracts/${encodeURIComponent(id)}`, { review: answer });
      const cand = (this._candidates || []).find((c) => c.id === id);
      this._candidates = (this._candidates || []).filter((c) => c.id !== id);
      if (upd && !upd.dismissed && !upd.candidate) this._items = [...(this._items || []), upd];
      if (answer !== "contract" && cand) {
        this._dismissed = [...(this._dismissed || []).filter((d) => d.id !== id),
          { id, creditor: cand.creditor, display_name: cand.display_name || cand.creditor, category: cand.category, interval: cand.interval, monthly_equivalent: cand.monthly_equivalent }];
      }
      if (answer === "contract") this._toast(tr("ct.review.done_yes"));
      // "Kein Vertrag" can be taken back for a few seconds (#158): the answer is reset to "not asked".
      else this._offerUndo(id, cand ? cand.display_name || cand.creditor : "");
    } catch (e) {
      this._toast(this._errText(e, "ct.review.failed"), "error");
    } finally {
      this._reviewing = null;
      this._render();
    }
  }

  /** The error text of a refused write: a contracts file that could not be read has its own (HTTP 409). */
  _errText(err, key) {
    return err && err.body && err.body.error === READ_ONLY ? tr("ct.err.read_only") : tr(key);
  }

  _offerUndo(id, name) {
    clearTimeout(this._undoTimer);
    this._undo = { id, name };
    this._undoTimer = setTimeout(() => { this._undo = null; this._render(); }, 8000);
  }

  async _undoReview() {
    const u = this._undo;
    if (!u || this._reviewing) return;
    clearTimeout(this._undoTimer);
    this._undo = null;
    this._reviewing = u.id;
    try {
      this._restored(u.id, await this._hass.callApi("PUT", `${DOMAIN}/contracts/${encodeURIComponent(u.id)}`, { review: null }));
      this._toast(tr("ct.review.restored"), "success");
    } catch (e) {
      this._toast(this._errText(e, "ct.review.failed"), "error");
    } finally {
      this._reviewing = null;
      this._render();
    }
  }

  /** A series whose "Kein Vertrag" was taken back: out of the dismissed list, back where it belongs. */
  _restored(id, upd) {
    this._dismissed = (this._dismissed || []).filter((d) => d.id !== id);
    if (upd && upd.id && upd.candidate) this._candidates = [...(this._candidates || []).filter((c) => c.id !== id), upd];
    else if (upd && upd.id && !upd.dismissed) this._items = [...(this._items || []).filter((c) => c.id !== id), upd];
  }

  _openDismissed() {
    this._sheet = null;
    this._add = null;
    this._fs = null;
    this._view = null;
    this._dis = { busy: null, error: "" };
    this._paintSheet();
    this.shadowRoot.querySelector("#sheet button")?.focus();
  }

  _paintDismissed(host) {
    const e = window._fd.escHtml;
    const d = this._dis;
    const rows = (this._dismissed || []).map((x) => {
      const name = x.display_name || x.creditor || "";
      const sub = [x.interval ? tr(`ct.interval.${x.interval}`) : "", tr("ct.per_month", { amount: this._m(x.monthly_equivalent, 2) })].filter(Boolean).join(" · ");
      return `<div class="rw"><span><b>${e(name)}</b><span class="muted">${e(sub)}</span></span>
  <button type="button" class="btn ghost" data-restore="${e(x.id)}" aria-label="${e(`${tr("ct.dismissed.restore")}: ${name}`)}"${d.busy ? " disabled" : ""}${d.busy === x.id ? ' aria-busy="true"' : ""}>${e(tr("ct.dismissed.restore"))}</button></div>`;
    }).join("");
    this._putSheet(host, "aria-labelledby", "ds-h", `
  <h3 id="ds-h">${e(tr("ct.dismissed.title"))}</h3>
  <p class="muted" style="margin:0 0 8px">${e(tr("ct.dismissed.say"))}</p>
  ${rows || `<p class="muted">${e(tr("ct.dismissed.empty"))}</p>`}
  ${d.error ? `<div class="err" role="alert">${e(d.error)}</div>` : ""}
  <div class="acts"><button type="button" class="btn" data-act="cancel">${e(tr("ct.close"))}</button></div>`);
  }

  /** "Wiederherstellen": the answer goes back to "not asked" (PUT review:null), as the short undo does. */
  async _restoreDismissed(id) {
    const d = this._dis;
    if (!d || d.busy) return;
    const ids = (this._dismissed || []).map((x) => x.id);
    const at = ids.indexOf(id);
    d.busy = id;
    d.error = "";
    this._paintSheet();
    try {
      this._restored(id, await this._hass.callApi("PUT", `${DOMAIN}/contracts/${encodeURIComponent(id)}`, { review: null }));
      this._toast(tr("ct.review.restored"), "success");
    } catch (e) {
      d.error = this._errText(e, "ct.review.failed");
    }
    d.busy = null;
    this._render();
    if (this._dis !== d) return;
    this._paintSheet();
    // keyboard: the next row's button, else the close button
    const left = [...this.shadowRoot.querySelectorAll("#sheet [data-restore]")];
    (left[Math.min(at, left.length - 1)] || this.shadowRoot.querySelector('#sheet [data-act="cancel"]'))?.focus();
  }

  _spark(c) {
    const a = (c.amounts || []).map((v) => Math.abs(v));
    if (a.length < 2) return "";
    const mx = Math.max(...a, 1);
    const w = 100 / a.length;
    const bars = a.map((v, i) => {
      const h = Math.max(2, (v / mx) * 24);
      return `<rect class="${i === a.length - 1 ? "last" : ""}" x="${(i * w + w * 0.12).toFixed(2)}" y="${(26 - h).toFixed(2)}" width="${(w * 0.76).toFixed(2)}" height="${h.toFixed(2)}" rx="1"/>`;
    }).join("");
    // the bars alone carry no number (#158): first and last amount in the label, the range as a
    // tooltip, and the last amount printed beside it where there is room
    const e = window._fd.escHtml;
    const last = this._m(a[a.length - 1], 2);
    const label = tr("ct.spark.label", { n: a.length, first: this._m(a[0], 2), last });
    const tip = tr("ct.spark.range", { min: this._m(Math.min(...a), 2), max: this._m(Math.max(...a), 2) });
    return `<span class="spw" data-tip="${e(tip)}"><svg class="spark" viewBox="0 0 100 26" preserveAspectRatio="none" role="img" aria-label="${e(label)}">${bars}</svg><span class="spv" aria-hidden="true">${e(last)}</span></span>`;
  }

  /** Every badge of a row with its urgency (lower = more urgent). The row shows the two most
   *  urgent ones, the detail sheet all of them (#158). */
  _badges(c) {
    const e = window._fd.escHtml;
    const out = [];
    const add = (prio, html) => out.push({ prio, html });
    const ended = c.status === "ended";
    const cx = c.cancelled;
    if (cx && cx.paid_after) {
      const tip = tr("ct.paid_after_cancel_tip", { date: this._date(cx.end) });
      add(0, `<span class="badge attn" data-tip="${e(tip)}" aria-label="${e(tip)}">${e(tr("ct.paid_after_cancel"))}</span>`);
    }
    if (ended) add(4, `<span class="badge">${e(tr("ct.ended"))}</span>`);
    else if (c.status === "missing") add(2, `<span class="badge attn">${e(tr("ct.missing"))}</span>`);
    if (cx) add(4, `<span class="badge">${e(tr("ct.cancelled", { date: this._date(cx.end) }))}</span>`);
    const notice = !ended && !cx && !NO_NOTICE.has(this._kindOf(c));
    if (notice && c.notice_due_soon) {
      const n = c.days_until_deadline;
      const left = n <= 0 ? tr("ct.days_today") : n === 1 ? tr("ct.days_one") : tr("ct.days_left", { n });
      // colour by urgency (#165): a week or less is urgent, the rest of the 30-day window a warning
      add(n <= 7 ? 1 : 3, `<span class="badge ${n <= 7 ? "urgent" : "warn"}">${e(tr("ct.notice_by", { date: this._date(c.next_deadline) }))} · ${e(left)}</span>`);
    } else if (notice && c.next_deadline) {
      add(7, `<span class="badge">${e(tr("ct.next_deadline"))}: ${e(this._date(c.next_deadline, true))}</span>`);
    } else if (notice && c.cancel_any_time) {
      add(8, `<span class="badge">${e(tr("ct.cancel_any_time"))}</span>`);
    }
    const pc = c.price_change;
    if (pc && pc.change_pct != null) {
      const pct = (pc.change_pct > 0 ? "+" : "") + String(pc.change_pct).replace(".", ",");
      const tip = tr("ct.price_change", { previous: this._m(Math.abs(pc.previous), 2), last: this._m(Math.abs(pc.last), 2) });
      add(pc.increase ? 5 : 8, `<span class="badge info" data-tip="${e(tip)}" aria-label="${e(tip)}">${pc.increase ? "▲ " : "▼ "}${e(pct + " %")}</span>`);
    }
    if (c.special_termination_available) add(6, `<span class="badge ok">${e(tr("ct.special"))}</span>`);
    if (!ended && c.pauses_recent > 0) add(8, `<span class="badge">${e(tr("ct.paused", { n: c.pauses_recent }))}</span>`);
    add(9, `<span class="badge" data-k="kind">${e(tr(`ct.kind.${this._kindOf(c)}`))}</span>`);
    if (c.source === "manual") add(10, `<span class="badge info">${e(tr("ct.manual"))}</span>`);
    // Auto labels are not stored on the contract; the price / special-termination ones already have badges above.
    for (const id of c.labels || []) add(11, window._fd.labelChip(id, this._labels, "own"));
    return out.sort((a, b) => a.prio - b.prio);
  }

  /** Sub line of a row and of the member detail: rhythm · next payment · owner. */
  _subLine(c) {
    const ended = c.status === "ended";
    const next = c.next_expected ? tr("ct.next", { date: this._date(c.next_expected) }) : tr("ct.next_open");
    return [tr(`ct.interval.${c.interval}`), ended ? "" : next, this._ownerLabel(c.owner)].filter(Boolean).join(" · ");
  }

  /** What a contract costs: one figure in the row, the detail, the totals and the year card. */
  _monthly(c) { return c.monthly_total ?? c.monthly_equivalent; }
  _yearly(c) { return c.annual_total ?? c.annual_cost; }

  /** Muted line: how much of the yearly cost is advance and how much the expected settlement. */
  _advanceNote(c) {
    const extra = Number(c.annual_total ?? c.annual_cost) - Number(c.annual_cost);
    if (!(Math.abs(extra) >= 0.01)) return "";
    const text = tr(extra > 0 ? "ct.advance_back" : "ct.advance_refund", { base: this._m(c.annual_cost), extra: this._m(Math.abs(extra)) });
    return `<div class="hint">${window._fd.escHtml(text)}</div>`;
  }

  _row(c, oneKind) {
    const e = window._fd.escHtml;
    const ended = c.status === "ended";
    // the kind badge says nothing when every listed row has the same kind (#158)
    const shown = this._badges(c).filter((b) => !(oneKind && b.prio === 9)).slice(0, 2);
    const name = c.display_name || c.creditor;
    const edit = this._isAdmin && c.contract;
    const inner = `<div class="l1"><span class="nm"><i aria-hidden="true">${this._catIcon(c.category)}</i><span>${e(name)}</span></span>
  <span class="amt"><b>${e(tr("ct.per_month", { amount: this._m(this._monthly(c), 2) }))}</b><span class="muted">${e(tr("ct.per_year", { amount: this._m(this._yearly(c)) }))}</span></span><span class="chev" aria-hidden="true">›</span></div>
${shown.length ? `<div class="l2">${shown.map((b) => b.html).join("")}</div>` : ""}
<div class="l3"><span class="muted">${e(this._subLine(c))}</span>${this._spark(c)}</div>`;
    const cls = `ct${ended ? " ended" : ""}`;
    return edit
      ? `<button type="button" class="${cls}" data-edit="${e(c.id)}" aria-label="${e(tr("ct.edit") + ": " + name)}">${inner}</button>`
      : `<button type="button" class="${cls}" data-view="${e(c.id)}" aria-label="${e(tr("ct.details") + ": " + name)}">${inner}</button>`;
  }

  _reservesHtml() {
    const e = window._fd.escHtml;
    const r = this._reserves;
    if (!r) return "";
    const items = r.items || [];
    const owners = Object.entries(r.by_owner || {});
    let h = `<section class="card"><h3>${e(tr("rs.title"))}</h3><p class="muted" style="margin:0 0 6px">${e(tr("rs.intro"))}</p>`;
    if (!items.length) h += `<p class="muted">${e(tr("rs.empty"))}</p>`;
    else {
      h += items.map((i) => `<div class="rw"><span><b>${e(i.display_name || i.creditor)}</b><span class="muted">${e(i.type === "settlement" ? tr("rs.settlement") : tr(`ct.interval.${i.interval}`))} · ${e(i.next_due ? tr("rs.due", { date: this._date(i.next_due) }) : tr("ct.next_open"))}</span></span>
        <b>${e(tr("rs.month", { amount: this._m(i.monthly_reserve, 2) }))}</b></div>`).join("");
      h += `<div class="rw"><span><b>${e(tr("rs.total", { amount: this._m(r.total_monthly, 2) }))}</b>${owners.length > 1
        ? `<span class="muted">${owners.map(([o, v]) => e(tr("rs.owner_total", { owner: this._ownerLabel(o), amount: this._m(v, 2) }))).join(" · ")}</span>` : ""}</span></div>`;
    }
    h += `</section>`;
    const cov = this._coverage;
    if (cov && (cov.accounts || []).length) {
      h += `<section class="card"><h3>${e(tr("rs.coverage"))}</h3>`;
      h += cov.accounts.map((a) => {
        const short = a.status === "shortfall";
        const unknown = a.status === "unknown";
        const pct = unknown || !a.virtual_total ? 0 : Math.min(100, Math.max(0, (a.real_balance / a.virtual_total) * 100));
        const badge = unknown ? `<span class="badge">${e(tr("rs.unknown"))}</span>`
          : short ? `<span class="badge attn">${e(tr("rs.shortfall", { amount: this._m(a.top_up, 2) }))}</span>`
            : `<span class="badge ok">${e(tr("rs.covered"))}</span>`;
        return `<div class="cov${short ? " short" : ""}"><div class="l1"><b>${e(a.name)}</b>${badge}</div>
          <div class="bar" role="img" aria-label="${Math.round(pct)} %"><i style="width:${pct}%"></i></div>
          <div class="muted">${e(tr("rs.virtual", { amount: this._m(a.virtual_total, 2) }))}${a.real_balance != null ? " · " + e(tr("rs.real", { amount: this._m(a.real_balance, 2) })) : ""}${short ? " · " + e(tr("rs.topup", { amount: this._m(a.top_up, 2) })) : ""}</div></div>`;
      }).join("");
      if (cov.unassigned_pots) h += `<p class="muted">${e(tr("rs.unassigned", { n: cov.unassigned_pots }))}</p>`;
      h += `</section>`;
    }
    if (this._accounts.length) {
      h += `<section class="card"><h3>${e(tr("rs.accounts"))}</h3><p class="muted" style="margin:0 0 4px">${e(tr("rs.accounts_hint"))}</p>`;
      h += this._accounts.map((a) => `<div class="rw"><span><b>${e(a.name)}</b><span class="muted">${e(a.institution)}</span></span>
        <span class="hit" data-tip="${e(tr("rs.savings"))}"><button type="button" class="sw" role="switch" aria-checked="${a.savings}" data-sav="${e(a.key)}" aria-label="${e(tr("rs.savings") + ": " + a.name)}"></button></span></div>`).join("");
      h += `</section>`;
    }
    return h;
  }

  // ---- edit sheet ---------------------------------------------------------
  _defaultsFor(c, kind) {
    const k = c.contract || {};
    const byKind = k.defaults_by_kind || {};
    // Kinds without notice keep the contract terms for a later switch back.
    const d = byKind[kind] || byKind.contract || k.defaults;
    if (d) return { ...d };
    const [term, renewal, notice, unit] = CAT_DEFAULTS[c.category] || FALLBACK_DEFAULTS;
    return { min_term_months: term, renewal_months: renewal, notice_value: notice, notice_unit: unit, notice_reference: "end_of_term" };
  }

  _openSheet(id) {
    const c = (this._items || []).find((x) => x.id === id);
    if (!c || !c.contract) return;
    const k = c.contract;
    this._add = null;
    this._fs = null;
    this._view = null;
    this._sheet = {
      id, c, error: "", saving: false, touched: new Set(),
      d: {
        start: k.start || c.first_seen || "",
        min_term_months: k.min_term_months, renewal_months: k.renewal_months,
        notice_value: k.notice_value, notice_unit: k.notice_unit, notice_reference: k.notice_reference,
        owner: this._setOwner(c), special_termination: !!k.special_termination,
        kind: this._kindOf(c),
        plan_mode: c.plan_mode || "auto",
        plan_fixed_amount: c.plan_fixed_amount ?? "",
        labels: [...(c.labels || [])],
        usage_based: !!(c.settlement && c.settlement.usage_based),
        settlements: [...((k.stored || {}).settlements || [])],
        display_name: (k.stored || {}).display_name || "",
        cancelled_to: (c.cancelled && c.cancelled.end) || "",
        category: c.category || "other",
        plan_position_id: (k.stored || {}).plan_position_id || "",
        interval: c.interval,
      },
    };
    this._paintSheet();
    this.shadowRoot.querySelector("#sheet button, #sheet input")?.focus();
  }

  _closeSheet() {
    const back = this._sheet ? this._sheet.id : null;
    const backView = this._view;
    const hadDis = !!this._dis;
    this._view = null;
    this._dis = null;
    this._sheet = null;
    this._add = null;
    const hadConsent = !!this._consent;
    const hadFilter = !!(this._fs || this._consent);
    this._fs = null;
    this._consent = null;
    if (hadFilter) {
      // the consent dialog was opened from the ✨ button in the search field; the filter sheet from the filter button
      const back = hadConsent ? "ai-go" : "f-open";
      setTimeout(() => this.shadowRoot.getElementById(back)?.focus(), 0);
    }
    // keyboard users land back on the row they opened
    if (back) setTimeout(() => [...this.shadowRoot.querySelectorAll("[data-edit]")].find((b) => b.dataset.edit === back)?.focus(), 0);
    if (hadDis) setTimeout(() => (this.shadowRoot.querySelector('[data-act="dis-open"]') || this.shadowRoot.getElementById("f-q"))?.focus(), 0);
    if (backView) setTimeout(() => [...this.shadowRoot.querySelectorAll("[data-view]")].find((b) => b.dataset.view === backView)?.focus(), 0);
    const el = this.shadowRoot.getElementById("sheet");
    if (el) el.innerHTML = "";
  }

  /** Expense areas a contract can sit in (no income, no transfers), the current one always included. */
  _categoryOptions(cur) {
    const keys = Object.keys(window._fd.CAT_LABELS || {}).filter((k) => !k.startsWith("income") && k !== "transfers");
    if (cur && !keys.includes(cur)) keys.push(cur);
    return keys;
  }

  /** Which plan position the contract's bookings count for; "" = found by its name. */
  _positionSelect(cur) {
    const e = window._fd.escHtml;
    const list = this._positions || [];
    if (!list.length) return "";
    const opt = (id, label) => `<option value="${e(id)}"${id === cur ? " selected" : ""}>${e(label)}</option>`;
    return `<label for="f-pos">${e(tr("ct.f.plan_position"))}</label><select id="f-pos" data-f="plan_position_id">${opt("", tr("ct.position.auto"))}${list.map((p) => opt(p.id, `${p.name} · ${this._ownerLabel(p.owner === "__shared__" ? "shared" : p.owner)}`)).join("")}</select>`;
  }

  /** The owner set on the contract; "" = automatic (its payments decide). A manual one always has an owner. */
  _setOwner(c) {
    return c.source === "manual" ? c.owner || "shared" : ((c.contract && c.contract.stored) || {}).owner || "";
  }

  /** The "automatic" choice of the sheet; names the owner it stands for while it is the stored one. */
  _autoOwnerLabel(c) {
    const now = this._setOwner(c) ? "" : this._ownerLabel(c.owner);
    return now ? `${tr("ct.owner.auto")} (${now})` : tr("ct.owner.auto");
  }

  _owners(s) {
    const set = new Set(["shared"]);
    for (const c of this._items || []) if (c.owner) set.add(c.owner);
    if (s.d.owner) set.add(s.d.owner);
    return [...set];
  }

  // ---- manual contracts (#117 D) -------------------------------------------
  _openAdd() {
    this._sheet = null;
    this._fs = null;
    this._add = { step: "pick", error: "", saving: false, d: null };
    this._paintSheet();
    this.shadowRoot.querySelector("#sheet button")?.focus();
  }

  _pickTemplate(i) {
    const t = CHECKLIST[i];
    this._add.d = t
      ? { name: tr(`ct.add.t.${t.id}`), amount: "", interval: t.interval, kind: t.kind, category: t.category, start: "", owner: "shared" }
      : { name: "", amount: "", interval: "yearly", kind: "contract", category: "other", start: "", owner: "shared" };
    this._add.step = "form";
    this._paintSheet();
    this.shadowRoot.querySelector("#sheet input")?.focus();
  }

  /** A checklist entry whose word already shows up in a contract name counts as "found". */
  _found(t) {
    const names = (this._items || []).map((c) => String(c.display_name || c.creditor || "").toLowerCase());
    return t.words.some((w) => names.some((n) => n.includes(w)));
  }

  _paintAdd(el) {
    const a = this._add;
    const e = window._fd.escHtml;
    let inner;
    if (a.step === "pick") {
      inner = `<h3 id="addh">${e(tr("ct.add.title"))}</h3><p class="muted" style="margin:0 0 8px">${e(tr("ct.add.say"))}</p>
  <div class="opts" role="group" aria-labelledby="addh">${CHECKLIST.map((t, i) => {
        const found = this._found(t);
        return `<button type="button" data-pick="${i}"${found ? ` aria-describedby="found${i}"` : ""}>${e(tr(`ct.add.t.${t.id}`))}${found ? ` <span id="found${i}" class="muted">✓ ${e(tr("ct.add.found"))}</span>` : ""}</button>`;
      }).join("")}
    <button type="button" data-pick="-1">${e(tr("ct.add.other"))}</button></div>
  <div class="acts"><button type="button" class="btn ghost" data-act="cancel">${e(tr("ct.cancel"))}</button></div>`;
    } else {
      const d = a.d;
      const opt = (grp, val, label) => `<button type="button" role="radio" aria-checked="${d[grp] === val}" data-agrp="${grp}" data-val="${e(val)}">${e(label)}</button>`;
      inner = `<h3 id="addh">${e(tr("ct.add.title"))}</h3>
  <label for="a-name">${e(tr("ct.f.name"))}</label><input id="a-name" type="text" maxlength="80" autocomplete="off" data-af="name" value="${e(d.name)}">
  <label for="a-amt">${e(tr("ct.f.amount"))}</label><input id="a-amt" type="number" min="0" step="0.01" inputmode="decimal" data-af="amount" value="${e(String(d.amount))}">
  <div class="lbl" id="a-ivh">${e(tr("ct.f.interval"))}</div>
  <div class="opts" role="radiogroup" aria-labelledby="a-ivh">${Object.keys(PER_YEAR).map((iv) => opt("interval", iv, tr(`ct.interval.${iv}`))).join("")}</div>
  <div class="lbl" id="a-kh">${e(tr("ct.f.kind"))}</div>
  <div class="opts" role="radiogroup" aria-labelledby="a-kh">${KINDS.map((k) => opt("kind", k, tr(`ct.kind.${k}`))).join("")}</div>
  <label for="a-cat">${e(tr("ct.f.category"))}</label><select id="a-cat" data-af="category">${this._categoryOptions(d.category).map((k) => `<option value="${e(k)}"${k === d.category ? " selected" : ""}>${e(this._catLabel(k))}</option>`).join("")}</select>
  <label for="a-start">${e(tr("ct.f.start"))}</label><input id="a-start" type="date" data-af="start" min="2000-01-01" value="${e(d.start)}" aria-describedby="a-start-h">
  <div class="muted" id="a-start-h" style="margin-top:4px">${e(tr("ct.add.start_hint"))}</div>
  <div class="lbl" id="a-oh">${e(tr("ct.f.owner"))}</div>
  <div class="opts" role="radiogroup" aria-labelledby="a-oh">${this._owners({ d }).map((o) => opt("owner", o, this._ownerLabel(o))).join("")}</div>
  <div class="hint">${e(tr("ct.add.private"))}</div>
  <div class="err" role="alert">${e(a.error)}</div>
  <div class="acts"><button type="button" class="btn ghost" data-act="add-back">${e(tr("ct.add.back"))}</button>
    <button type="button" class="btn" data-act="add-save" ${a.saving ? "disabled" : ""}>${e(tr(a.saving ? "ct.saving" : "ct.add.save"))}</button></div>`;
    }
    this._putSheet(el, "aria-labelledby", "addh", inner);
  }

  async _saveAdd() {
    const a = this._add;
    if (!a || a.saving || !a.d) return;
    const d = a.d;
    const amount = Number(d.amount);
    // a validation error puts the focus on the field to fix
    const invalid = (key, sel) => { a.error = tr(key); this._paintSheet(); this.shadowRoot.querySelector(sel)?.focus(); };
    if (!String(d.name).trim()) return invalid("ct.add.need_name", "#a-name");
    if (!(amount > 0)) return invalid("ct.add.need_amount", "#a-amt");
    a.saving = true;
    a.error = "";
    this._paintSheet();
    try {
      const body = { name: String(d.name).trim(), amount, interval: d.interval, kind: d.kind, category: d.category, owner: d.owner };
      if (d.start) body.start = d.start;
      const item = await this._hass.callApi("POST", `${DOMAIN}/contracts`, body);
      this._items = [...(this._items || []), item];
      this._closeSheet();
      this._focusAfter = `[data-edit="${window.CSS.escape(item.id)}"]`; // the new row
      this._render();
      this._toast(tr("ct.add.done"), "success");
      this._reloadReserves();
    } catch (err) {
      a.saving = false;
      const code = (err && err.body && err.body.error) || "";
      const field = { manual_duplicate: "#a-name", invalid_name: "#a-name", invalid_amount: "#a-amt", invalid_start: "#a-start" }[code];
      const known = code && tr(`ct.add.err.${code}`) !== `ct.add.err.${code}`;
      const detail = (err && err.body && err.body.detail) || code;
      a.error = code === READ_ONLY ? tr("ct.err.read_only")
        : known ? tr(`ct.add.err.${code}`) : detail ? `${tr("ct.save_failed")}: ${detail}` : tr("ct.save_failed");
      this._paintSheet();
      this.shadowRoot.querySelector(field || '[data-act="add-save"]')?.focus();
    }
  }

  async _deleteManual() {
    const s = this._sheet;
    if (!s || s.saving) return;
    s.confirmDelete = false;
    s.saving = true;
    this._paintSheet();
    try {
      await this._hass.callApi("DELETE", `${DOMAIN}/contracts/${encodeURIComponent(s.id)}`);
      this._items = this._items.filter((c) => c.id !== s.id);
      this._sheet = null;
      this._closeSheet();
      this._render();
      this._toast(tr("ct.deleted"), "success");
      this._reloadReserves();
    } catch (err) {
      s.saving = false;
      s.error = this._errText(err, "ct.save_failed");
      this._paintSheet();
    }
  }

  async _reloadReserves() {
    try {
      const r = await this._hass.callApi("GET", `${DOMAIN}/reserves`);
      this._reserves = (r && r.reserves) || null;
      this._coverage = (r && r.coverage) || null;
      this._render();
    } catch (e) { /* reserves stay as they were */ }
  }

  /** Repaint the open sheet; the focused control keeps the focus (QA #117). */
  _paintSheet() {
    const keep = this._focusSel();
    this._paintSheetRaw();
    if (keep && !this.shadowRoot.activeElement) this.shadowRoot.querySelector(keep)?.focus();
    this._keepFocusInSheet();
  }

  _paintSheetRaw() {
    if (this._consent || this._fs) {
      const host = this.shadowRoot.getElementById("sheet");
      if (host) { if (this._consent) this._paintConsent(host); else this._paintFilter(host); }
      return;
    }
    if (this._add) {
      const host = this.shadowRoot.getElementById("sheet");
      if (host) this._paintAdd(host);
      return;
    }
    if (this._view) {
      const host = this.shadowRoot.getElementById("sheet");
      if (host) this._paintView(host);
      return;
    }
    if (this._dis) {
      const host = this.shadowRoot.getElementById("sheet");
      if (host) this._paintDismissed(host);
      return;
    }
    const s = this._sheet;
    const el = this.shadowRoot.getElementById("sheet");
    if (!s || !el) return;
    const e = window._fd.escHtml;
    const d = s.d;
    const def = this._defaultsFor(s.c, d.kind);
    const notice = !NO_NOTICE.has(d.kind);
    const manual = s.c.source === "manual";
    const opt =(grp, val, label, cur) => `<button type="button" role="radio" aria-checked="${cur === val}" data-grp="${grp}" data-val="${e(val)}">${e(label)}</button>`;
    this._putSheet(el, "aria-label", tr("ct.edit"), `
  <h3>${e(s.c.display_name || s.c.creditor)}</h3>
  <p class="muted" style="margin:0">${e(this._catLabel(s.c.category))} · ${e(tr(`ct.interval.${s.c.interval}`))}${manual ? ` · ${e(tr("ct.manual"))}` : ""}</p>
  <div class="l2 sb">${this._badges(s.c).filter((b) => b.prio !== 9).map((b) => b.html).join("")}</div>
  <label for="f-name">${e(tr("ct.f.name"))}</label><input id="f-name" type="text" maxlength="80" autocomplete="off" data-f="display_name" value="${e(d.display_name)}" placeholder="${e(s.c.display_name_detected || s.c.creditor || "")}">
  <label for="f-cat">${e(tr("ct.f.category"))}</label><select id="f-cat" data-f="category">${this._categoryOptions(d.category).map((k) => `<option value="${e(k)}"${k === d.category ? " selected" : ""}>${e(this._catLabel(k))}</option>`).join("")}</select>
  ${this._positionSelect(d.plan_position_id)}
  <div class="lbl" id="ivh">${e(tr("ct.f.interval"))}</div>
  <div class="opts" role="radiogroup" aria-labelledby="ivh">${Object.keys(PER_YEAR).map((iv) => opt("interval", iv, tr(`ct.interval.${iv}`), d.interval)).join("")}</div>
  ${s.c.interval_detected && d.interval !== s.c.interval_detected ? `<div class="hint">${e(tr("ct.interval_detected", { interval: tr(`ct.interval.${s.c.interval_detected}`) }))}</div>` : ""}
  <div class="lbl">${e(tr("ct.f.kind"))}</div>
  <div class="opts" role="radiogroup" aria-label="${e(tr("ct.f.kind"))}">${KINDS.map((k) => opt("kind", k, tr(`ct.kind.${k}`), d.kind)).join("")}</div>
  ${manual ? "" : `<div class="lbl">${e(tr("ct.f.plan_mode"))}</div>
  <div class="opts" role="radiogroup" aria-label="${e(tr("ct.f.plan_mode"))}">${PLAN_MODES.map((m) => opt("plan_mode", m, tr(`ct.mode.${m}`), d.plan_mode)).join("")}</div>`}
  ${d.plan_mode === "fixed" ? `<label for="f-fixed">${e(tr(manual ? "ct.f.amount" : "ct.f.fixed"))}</label><input id="f-fixed" type="number" min="0" step="0.01" data-f="plan_fixed_amount" value="${e(String(d.plan_fixed_amount ?? ""))}">` : ""}
  <div class="hint" id="planprev">${e(this._previewText(s))}</div>
  ${this._advanceNote(s.c) ? `<div class="hint">${e(tr("ct.total_year"))}: ${e(this._m(this._yearly(s.c)))}</div>${this._advanceNote(s.c)}` : ""}
  ${notice ? `<label for="f-start">${e(tr("ct.f.start"))}</label><input id="f-start" type="date" data-f="start" value="${e(d.start)}">
  <label for="f-term">${e(tr("ct.f.min_term"))}</label><input id="f-term" type="number" min="0" max="240" data-f="min_term_months" value="${d.min_term_months ?? ""}">
  <label for="f-ren">${e(tr("ct.f.renewal"))}</label><input id="f-ren" type="number" min="1" max="240" data-f="renewal_months" value="${d.renewal_months ?? ""}">
  <div class="lbl">${e(tr("ct.f.notice"))}</div>
  <div class="nrow"><input type="number" min="0" max="3650" data-f="notice_value" value="${d.notice_value ?? ""}" aria-label="${e(tr("ct.f.notice"))}">
    <div class="opts" role="radiogroup">${["days", "weeks", "months"].map((u) => opt("notice_unit", u, tr("ct.unit." + u), d.notice_unit)).join("")}</div></div>
  <div class="lbl">${e(tr("ct.f.reference"))}</div>
  <div class="opts" role="radiogroup">${["end_of_term", "end_of_month"].map((u) => opt("notice_reference", u, tr("ct.ref." + u), d.notice_reference)).join("")}</div>` : `<div class="hint">${e(tr("ct.kind.no_notice"))}</div>`}
  ${notice ? `<label for="f-cxl">${e(tr("ct.f.cancelled"))}</label><input id="f-cxl" type="date" data-f="cancelled_to" min="2000-01-01" value="${e(d.cancelled_to)}" aria-describedby="f-cxl-h">
  <div class="hint" id="f-cxl-h">${e(tr("ct.f.cancelled_hint"))}</div>` : ""}
  <div class="lbl">${e(tr("ct.f.owner"))}</div>
  <div class="opts" role="radiogroup" aria-label="${e(tr("ct.f.owner"))}">${manual ? "" : opt("owner", "", this._autoOwnerLabel(s.c), d.owner)}${this._owners(s).map((o) => opt("owner", o, this._ownerLabel(o), d.owner)).join("")}</div>
  ${notice ? `<div class="rw" style="margin-top:8px"><span><b>${e(tr("ct.f.special"))}</b>${s.c.contract.special_termination_prefilled ? `<span class="muted">${e(tr("ct.special_prefilled"))}</span>` : ""}</span>
    <span class="hit"><button type="button" class="sw" role="switch" aria-checked="${d.special_termination}" data-grp="special" aria-label="${e(tr("ct.f.special"))}"></button></span></div>
  <div class="hint">${e(tr("ct.defaults", { cat: d.kind === "contract" ? this._catLabel(s.c.category) : tr(`ct.kind.${d.kind}`), term: def.min_term_months, renewal: def.renewal_months, notice: def.notice_value, unit: tr("ct.unit." + def.notice_unit) }))}</div>` : ""}
  ${this._settlementHtml(s)}
  ${this._structureHtml(s)}
  <div class="lbl" id="lbh">${e(tr("lb.title"))}</div>
  <div class="opts" role="group" aria-labelledby="lbh">${(this._labels || []).filter((l) => l.kind !== "auto").map((l) => `<button type="button" role="checkbox" aria-checked="${d.labels.includes(l.id)}" data-lbl="${e(l.id)}">${e(window._fd.labelName(l.id, this._labels))}</button>`).join("") || `<span class="muted">${e(tr("lb.none"))}</span>`}</div>
  <div class="err" id="sheeterr" role="alert">${e(s.error)}</div>
  ${s.confirmDelete ? `<div class="cfm" role="alertdialog" aria-labelledby="cfm-h" aria-describedby="cfm-d"><b id="cfm-h">${e(tr("ct.delete_confirm", { name: s.c.display_name || s.c.creditor }))}</b>
    <span class="muted" id="cfm-d">${e(tr("ct.delete_confirm_hint"))}</span>
    <div class="acts"><button type="button" class="btn ghost" data-act="delete-no">${e(tr("ct.cancel"))}</button><button type="button" class="btn danger" data-act="delete-yes" ${s.saving ? "disabled" : ""}>${e(tr("ct.delete_confirm_yes"))}</button></div></div>` : ""}
  <div class="acts">${manual ? `<button type="button" class="btn ghost" data-act="delete" ${s.saving ? "disabled" : ""}>${e(tr("ct.delete"))}</button>` : ""}<button type="button" class="btn ghost" data-act="reset">${e(tr("ct.reset"))}</button>
    <button type="button" class="btn ghost" data-act="cancel">${e(tr("ct.cancel"))}</button>
    <button type="button" class="btn" data-act="save" ${s.saving ? "disabled" : ""}>${e(tr(s.saving ? "ct.saving" : "ct.save"))}</button></div>`);
  }

  /** Read-only detail for members (#158): what the row shortens, nothing to edit. */
  _openView(id) {
    if (!(this._items || []).some((x) => x.id === id)) return;
    this._sheet = null;
    this._add = null;
    this._fs = null;
    this._view = id;
    this._paintSheet();
    this.shadowRoot.querySelector("#sheet .sheet")?.focus();
  }

  _paintView(host) {
    const c = (this._items || []).find((x) => x.id === this._view);
    if (!c) return;
    const e = window._fd.escHtml;
    const row = (k, v) => (v ? `<div class="rw"><span class="muted">${e(k)}</span><span>${e(v)}</span></div>` : "");
    this._putSheet(host, "aria-labelledby", "vw-h", `
  <h3 id="vw-h">${e(c.display_name || c.creditor)}</h3>
  <p class="muted" style="margin:0">${e(this._catLabel(c.category))} · ${e(tr(`ct.kind.${this._kindOf(c)}`))}</p>
  <div class="l2 sb">${this._badges(c).filter((b) => b.prio !== 9).map((b) => b.html).join("")}</div>
  ${row(tr("ct.total_month"), this._m(this._monthly(c), 2))}
  ${row(tr("ct.total_year"), this._m(this._yearly(c)))}
  ${this._advanceNote(c)}
  ${row(tr("ct.f.interval"), tr(`ct.interval.${c.interval}`))}
  ${c.status === "ended" ? "" : row(tr("ct.next_label"), c.next_expected ? this._date(c.next_expected) : tr("ct.next_open"))}
  ${row(tr("ct.f.owner"), this._ownerLabel(c.owner))}
  <div class="acts"><button type="button" class="btn" data-act="cancel">${e(tr("ct.close"))}</button></div>`);
  }

  _settlementHtml(s) {
    const st = s.c.settlement;
    if (!st) return ""; // aggregate view: no amounts per payment
    const e = window._fd.escHtml;
    const d = s.d;
    const money = (v) => this._m(Math.abs(v), 2);
    let h = `<div class="rw" style="margin-top:8px"><span><b>${e(tr("st.usage"))}</b>${st.usage_based_detected ? `<span class="muted">${e(tr("st.detected"))}</span>` : ""}</span>
    <span class="hit"><button type="button" class="sw" role="switch" aria-checked="${d.usage_based}" data-grp="usage" aria-label="${e(tr("st.usage"))}"></button></span></div>`;
    if (!d.usage_based) return h;
    const manual = new Set(d.settlements);
    const stored = new Set((s.c.contract.stored || {}).settlements || []);
    const dirty = manual.size !== stored.size || [...manual].some((k) => !stored.has(k)) || d.usage_based !== st.usage_based;
    // keyword hits stay; manual ones follow the sheet's current selection
    const pool = [...st.history, ...st.candidates];
    const rows = pool.filter((x) => (x.source === "keyword") || (x.key && manual.has(x.key)))
      .sort((a, b) => (a.date < b.date ? -1 : 1));
    const loose = st.candidates.concat(st.history.filter((x) => x.source === "manual"))
      .filter((x) => x.key && !manual.has(x.key));
    const label = (x) => tr(x.amount < 0 ? "st.back" : "st.refund", { amount: money(x.amount) });
    h += `<div class="lbl" id="sth">${e(tr("st.title"))}</div><div role="group" aria-labelledby="sth">`;
    h += rows.length ? rows.map((x) => `<div class="rw"><span><b>${e(label(x))}</b><span class="muted">${e(this._date(x.date, true))} · ${e(tr(x.source === "keyword" ? "st.src.keyword" : "st.src.manual"))}</span></span>${x.source === "keyword" ? ""
      : `<span class="hit"><button type="button" class="btn ghost" data-stl-rm="${e(x.key)}" aria-label="${e(`${tr("st.remove")}: ${label(x)}, ${this._date(x.date, true)}`)}">✕</button></span>`}</div>`).join("")
      : `<p class="muted" style="margin:4px 0">${e(tr("st.none"))}</p>`;
    h += `</div>`;
    const x = st.expected;
    if (dirty) h += `<div class="hint">${e(tr("st.recalc"))}</div>`;
    else if (x) {
      const key = x.amount > 0 ? "st.expected_back" : x.amount < 0 ? "st.expected_refund" : "st.expected_none";
      h += `<div class="hint">${e(tr(key, { amount: money(x.amount), date: this._date(x.next_due, true), month: this._m(x.monthly_reserve, 2) }))}${x.advance_step ? ` · ${e(tr("st.step", { step: (x.advance_step > 0 ? "+" : "−") + money(x.advance_step) }))}` : ""}</div>`;
    }
    if (loose.length) {
      h += `<div class="lbl" id="stc">${e(tr("st.candidates"))}</div><div role="group" aria-labelledby="stc">`;
      h += loose.map((c) => `<div class="rw"><span><b>${e(label(c))}</b><span class="muted">${e(this._date(c.date, true))}</span></span>
        <span class="hit"><button type="button" class="btn ghost" data-stl-add="${e(c.key)}" aria-label="${e(`${tr("st.assign")}: ${label(c)}, ${this._date(c.date, true)}`)}">${e(tr("st.assign"))}</button></span></div>`).join("");
      h += `</div>`;
    }
    return h;
  }

  // ---- merge / split / booking assignment (#117 E, F) ------------------------
  // These act right away (own endpoint), separate from "Speichern".
  _structureHtml(s) {
    const e = window._fd.escHtml;
    const c = s.c;
    const busy = s.structBusy ? " disabled" : "";
    const money = (v) => this._m(Math.abs(v), 2);
    let h = `<div class="lbl" id="sth2">${e(tr("ct.st.title"))}</div><div role="group" aria-labelledby="sth2"><p class="muted" style="margin:0 0 4px">${e(tr("ct.st.say"))}</p>`;
    if (c.source !== "manual") {
      for (const m of c.merged_from || []) {
        h += `<div class="rw"><span><b>${e(m.name)}</b><span class="muted">${e(tr("ct.st.merged"))}</span></span>
        <span class="hit"><button type="button" class="btn ghost" data-st="unmerge" data-sid="${e(m.id)}"${busy}>${e(tr("ct.st.unmerge"))}</button></span></div>`;
      }
      // only what the server accepts: same direction, same rhythm (merge_*_mismatch otherwise)
      const others = (this._items || []).filter((x) => x.id !== c.id && x.source !== "manual"
        && x.interval === c.interval && (x.direction || "out") === (c.direction || "out"));
      if (others.length) {
        h += `<label for="f-merge">${e(tr("ct.st.merge_with"))}</label><div class="nrow" style="grid-template-columns:1fr auto">
        <select id="f-merge">${others.map((x) => `<option value="${e(x.id)}"${x.id === s.mergeWith ? " selected" : ""}>${e(x.display_name || x.creditor)} · ${e(tr(`ct.interval.${x.interval}`))}</option>`).join("")}</select>
        <button type="button" class="btn ghost" data-st="merge"${busy}>${e(tr("ct.st.merge"))}</button></div>`;
      } else {
        h += `<p class="muted" style="margin:4px 0">${e(tr("ct.st.merge_none", { interval: tr(`ct.interval.${c.interval}`) }))}</p>`;
      }
      h += `<div class="opts" style="margin-top:8px">${c.split_by
        ? `<button type="button" data-st="unsplit"${busy}>${e(tr("ct.st.unsplit"))}</button>`
        : `<button type="button" data-st="split" data-by="reference"${busy}>${e(tr("ct.st.split_ref"))}</button><button type="button" data-st="split" data-by="amount"${busy}>${e(tr("ct.st.split_amount"))}</button>`}</div>`;
    }
    const assigned = c.assigned || [];
    h += `<div class="lbl" id="asg">${e(tr("ct.st.assigned"))}</div>`;
    h += assigned.length ? assigned.map((a) => `<div class="rw"><span><b>${e(a.name || "—")}</b><span class="muted">${e(this._date(a.date, true))} · ${e(money(a.amount))}</span></span>
      <span class="hit"><button type="button" class="btn ghost" data-st="unassign" data-key="${e(a.key)}" aria-label="${e(`${tr("ct.st.unassign")}: ${a.name}, ${this._date(a.date, true)}`)}"${busy}>✕</button></span></div>`).join("")
      : `<p class="muted" style="margin:4px 0">${e(tr("ct.st.none"))}</p>`;
    h += `<label for="f-bq">${e(tr("ct.st.search"))}</label><input id="f-bq" type="search" autocomplete="off" value="${e(s.q || "")}" placeholder="${e(tr("ct.st.search_ph"))}">`;
    h += `<div id="bq-hits">${this._bqHitsHtml(s)}</div>`;
    return `${h}<div class="err" role="alert">${e(s.structError || "")}</div></div>`;
  }

  /** The hits of the booking search; repainted on their own while typing (#150). */
  _bqHitsHtml(s) {
    const e = window._fd.escHtml;
    const c = s.c;
    const busy = s.structBusy ? " disabled" : "";
    const money = (v) => this._m(Math.abs(v), 2);
    let h = "";
    const own = new Set(c.ledger_ids || []);
    const hits = (s.hits || []).filter((x) => x.ledger_id && !own.has(x.ledger_id));
    if (s.hits) {
      h += hits.length ? hits.map((x) => {
        const who = x.creditor || x.debtor || x.description || "";
        return `<div class="rw"><span><b>${e(who)}</b><span class="muted">${e(this._date(x.date, true))} · ${e(money(Number(x.amount)))}${x.contract_name ? ` · ${e(tr("ct.st.now_in", { name: x.contract_name }))}` : ""}</span></span>
        <span class="hit"><button type="button" class="btn ghost" data-st="assign" data-key="${e(x.ledger_id)}" aria-label="${e(`${tr("ct.st.assign")}: ${who}, ${this._date(x.date, true)}`)}"${busy}>${e(tr("ct.st.assign"))}</button></span></div>`;
      }).join("") : `<p class="muted" style="margin:4px 0">${e(tr("ct.st.no_hits"))}</p>`;
    }
    return h;
  }

  /** The booking search has new hits: the field itself keeps its caret and any composition. */
  _paintBqHits(s) {
    const box = this.shadowRoot.getElementById("bq-hits");
    if (box) box.innerHTML = this._bqHitsHtml(s);
    this._keepFocusInSheet();
  }

  _search(q) {
    const s = this._sheet;
    if (!s) return;
    s.q = q;
    clearTimeout(this._qTimer);
    if (q.trim().length < 2) { s.hits = null; return this._paintBqHits(s); }
    this._qTimer = setTimeout(async () => {
      try {
        const r = await this._hass.callApi("GET", `${DOMAIN}/transactions?q=${encodeURIComponent(q.trim())}&limit=8`);
        if (this._sheet !== s || s.q !== q) return;
        s.hits = (r && r.transactions) || (r && r.items) || [];
      } catch (_) {
        if (this._sheet !== s || s.q !== q) return;
        s.hits = [];
      }
      this._paintBqHits(s);
    }, 300);
  }

  /** Repaint the sheet and put the focus (and caret) back where it was. */
  _paintKeep(sel) {
    const sc = this.shadowRoot.querySelector(".sheet");
    const top = sc ? sc.scrollTop : 0;
    this._paintSheet();
    const sc2 = this.shadowRoot.querySelector(".sheet");
    if (sc2) sc2.scrollTop = top;
    const el = sel && this.shadowRoot.querySelector(sel);
    if (el) {
      el.focus();
      if (el.setSelectionRange && el.type === "search") el.setSelectionRange(el.value.length, el.value.length);
    }
    this._keepFocusInSheet();
  }

  /** A disabled or vanished control drops the focus to <body>, where Escape no longer reaches the
   *  sheet: park it on the dialog itself instead. */
  _keepFocusInSheet() {
    if (!this.shadowRoot.activeElement) this.shadowRoot.querySelector("#sheet .sheet")?.focus();
  }

  async _structure(action, data) {
    const s = this._sheet;
    if (!s || s.structBusy) return;
    const from = this._focusSel();
    s.structBusy = true;
    s.structError = "";
    this._paintKeep(from);
    try {
      const r = await this._hass.callApi("POST", `${DOMAIN}/contract_overrides`, { action, ...data });
      const all = (r && r.contracts) || [];
      this._items = all.filter((c) => !c.candidate);
      this._candidates = all.filter((c) => c.candidate && c.status !== "ended");
      this._toast(tr(`ct.st.done.${action}`), "success");
      const still = this._items.find((c) => c.id === s.id);
      if (still) {
        // The sheet shows the new structure, the unsaved edits stay (QA #117).
        const keep = { d: s.d, touched: s.touched, reset: s.reset, q: s.q, hits: s.hits };
        this._openSheet(s.id);
        Object.assign(this._sheet, keep);
        this._paintSheet();
        const next = {
          assign: "#f-bq", unassign: "#f-bq", merge: "#f-merge", unmerge: "#f-merge",
          split: '[data-st="unsplit"]', unsplit: '[data-st="split"]',
        }[action];
        this._focusAfter = next;
        this._render(); // the control may be gone (last merge undone): the sheet keeps the focus
      } else {
        this._closeSheet();
        this._focusAfter = '[data-act="add"]';
        this._render();
      }
      this._reloadReserves(); // re-renders later; _render keeps the focus
    } catch (err) {
      s.structBusy = false;
      const code = err && err.body && err.body.error;
      s.structError = code === READ_ONLY ? tr("ct.err.read_only")
        : code && tr(`ct.st.err.${code}`) !== `ct.st.err.${code}` ? tr(`ct.st.err.${code}`) : tr("ct.save_failed");
      this._paintKeep(from);
    }
  }

  _previewText(s) {
    const plan = contractPlan(s.c, s.d.plan_mode, s.d.plan_fixed_amount);
    const year = plan * (PER_YEAR[s.d.interval || s.c.interval] || 12);
    return tr(s.d.plan_mode === "auto" ? "ct.plan_preview_auto" : "ct.plan_preview",
      { month: this._m(year / 12, 2), year: this._m(year, 2) });
  }

  async _save() {
    const s = this._sheet;
    if (!s || s.saving) return;
    const k = s.c.contract;
    const d = s.d;
    const num = (v) => (v === "" || v == null ? null : Number(v));
    const body = {};
    // Only fields the user edited and that differ from what the contract shows
    // are sent: terms prefilled by a kind switch must not overwrite stored ones.
    const same = (a, b) => (a ?? null) === (b ?? null);
    const next = {
      start: d.start || null,
      min_term_months: num(d.min_term_months), renewal_months: num(d.renewal_months), notice_value: num(d.notice_value),
      notice_unit: d.notice_unit, notice_reference: d.notice_reference, special_termination: !!d.special_termination,
    };
    for (const f of Object.keys(next)) {
      const before = f === "start" ? (k.start || s.c.first_seen || null) : k[f];
      if (s.touched.has(f) && !same(next[f], before)) body[f] = next[f];
    }
    const cxl = d.cancelled_to || null;
    if (cxl !== ((s.c.cancelled && s.c.cancelled.end) || null)) body.cancelled_to = cxl;
    const name = String(d.display_name || "").trim();
    if (name !== ((k.stored || {}).display_name || "")) body.display_name = name || null;
    if (d.category !== (s.c.category || "other")) body.category = d.category;
    if (d.plan_position_id !== ((k.stored || {}).plan_position_id || "")) body.plan_position_id = d.plan_position_id || null;
    // The detected rhythm is stored as null, so a later better detection still applies.
    if (d.interval !== s.c.interval) body.interval = d.interval === s.c.interval_detected ? null : d.interval;
    const prevLabels = s.c.labels || [];
    if (d.labels.length !== prevLabels.length || d.labels.some((id) => !prevLabels.includes(id))) body.labels = d.labels.length ? d.labels : null;
    if (d.owner !== this._setOwner(s.c)) body.owner = d.owner || null; // null = back to automatic
    const st = s.c.settlement;
    if (st) {
      if (d.usage_based !== st.usage_based) body.usage_based = d.usage_based === st.usage_based_detected ? null : d.usage_based;
      const prev = (k.stored || {}).settlements || [];
      if (d.settlements.length !== prev.length || d.settlements.some((x) => !prev.includes(x))) body.settlements = d.settlements.length ? d.settlements : null;
    }
    const mode = d.plan_mode === "auto" ? null : d.plan_mode;
    const fixed = mode === "fixed" ? num(d.plan_fixed_amount) : null;
    if (mode === "fixed" && fixed == null) {
      s.error = tr("ct.fixed_missing");
      this._paintSheet();
      return;
    }
    if ((s.c.plan_mode || "auto") !== d.plan_mode || (mode === "fixed" && fixed !== s.c.plan_fixed_amount)) {
      body.plan_mode = mode;
      body.plan_fixed_amount = fixed;
    }
    // The suggested kind is stored as null, so a better suggestion later still applies.
    if (d.kind !== this._kindOf(s.c)) body.kind = d.kind === s.c.kind_suggested ? null : d.kind;
    if (s.reset) {
      // After "reset": fields still at the kind's default go back to null (= follow the default).
      const def = this._defaultsFor(s.c, d.kind);
      for (const f of Object.keys(def)) body[f] = next[f] === def[f] ? null : next[f];
      if (d.kind === s.c.kind_suggested && (s.c.contract.stored || {}).kind) body.kind = null;
    }
    s.saving = true;
    this._paintSheet();
    try {
      const upd = await this._hass.callApi("PUT", `${DOMAIN}/contracts/${encodeURIComponent(s.id)}`, body);
      this._items = this._items.map((c) => (c.id === s.id ? { ...c, ...upd } : c));
      this._closeSheet();
      this._render();
      this._toast(tr("ct.saved"), "success");
      this._reloadReserves();
    } catch (err) {
      s.saving = false;
      const detail = (err && err.body && (err.body.detail || err.body.error)) || "";
      s.error = err && err.body && err.body.error === READ_ONLY ? tr("ct.err.read_only")
        : detail ? `${tr("ct.save_failed")}: ${detail}` : tr("ct.save_failed");
      this._paintSheet();
    }
  }

  async _toggleSavings(key) {
    const a = this._accounts.find((x) => x.key === key);
    if (!a) return;
    const want = !a.savings;
    a.savings = want;
    this._render();
    try {
      await this._hass.callApi("PUT", `${DOMAIN}/accounts/${encodeURIComponent(key)}/savings`, { savings: want });
    } catch (e) {
      a.savings = !want;
      this._render();
      this._toast(tr("rs.savings_failed"), "error");
    }
  }

  /** Typing filters as you go. The field keeps the raw text (a trailing space survives); only
   *  the spec gets the normalised copy, and the field is never rewritten while typing (#150). */
  _searchTyped(raw) {
    clearTimeout(this._qTimer);
    if (this._aiMsg && (this._aiMsg.need || this._aiMsg.error)) this._aiMsg = null;
    this._qTimer = setTimeout(() => this._setSpec({ q: raw }), 200);
  }

  _toast(message, type) {
    this.dispatchEvent(new CustomEvent("fd-toast", { bubbles: true, composed: true, detail: { message, type } }));
  }

  _wire() {
    const sh = this.shadowRoot;
    sh.addEventListener("click", (ev) => {
      const t = ev.target.closest("button, [data-act]");
      if (!t) return;
      const s = this._sheet;
      if (t.dataset.edit) return this._openSheet(t.dataset.edit);
      if (t.dataset.view) return this._openView(t.dataset.view);
      if (t.dataset.restore) return this._restoreDismissed(t.dataset.restore);
      if (t.dataset.sav) return this._toggleSavings(t.dataset.sav);
      if (t.dataset.review) return this._review(t.dataset.id, t.dataset.review);
      if (t.dataset.kind) return t.dataset.kind === "all" ? this._setSpec({ kinds: [] }) : this._toggleIn("kinds", t.dataset.kind);
      if (t.dataset.status) return t.dataset.status === "all" ? this._setSpec({ statuses: [] }) : this._toggleIn("statuses", t.dataset.status);
      if (t.dataset.rm) {
        // the chip vanishes: keep the keyboard on the filter row (the next chip or the search field)
        this._focusAfter = "#f-q";
        return this._removeFilter(t.dataset.rm);
      }
      if (t.dataset.fcat) return this._toggleIn("categories", t.dataset.fcat);
      if (t.dataset.flbl) return this._toggleIn("labels", t.dataset.flbl);
      if (t.dataset.fown) return this._toggleIn("owners", t.dataset.fown);
      if ((t.dataset.stlAdd || t.dataset.stlRm) && s) {
        const key = t.dataset.stlAdd || t.dataset.stlRm;
        s.d.settlements = s.d.settlements.filter((x) => x !== key);
        if (t.dataset.stlAdd) s.d.settlements.push(key);
        this._paintSheet();
        return this.shadowRoot.querySelector("[data-grp=usage]")?.focus();
      }
      if (t.dataset.lbl && s) {
        const i = s.d.labels.indexOf(t.dataset.lbl);
        if (i >= 0) s.d.labels.splice(i, 1); else s.d.labels.push(t.dataset.lbl);
        this._paintSheet();
        return [...this.shadowRoot.querySelectorAll("[data-lbl]")].find((b) => b.dataset.lbl === t.dataset.lbl)?.focus();
      }
      if (t.dataset.st && s) {
        const st = t.dataset.st;
        if (st === "merge") {
          const src = this.shadowRoot.getElementById("f-merge");
          return src && src.value && this._structure("merge", { target: s.id, source: src.value });
        }
        if (st === "unmerge") return this._structure("unmerge", { target: s.id, source: t.dataset.sid });
        if (st === "split") return this._structure("split", { series_id: s.id, by: t.dataset.by });
        if (st === "unsplit") return this._structure("unsplit", { series_id: s.id });
        if (st === "assign") return this._structure("assign", { booking: t.dataset.key, series_id: s.id });
        if (st === "unassign") return this._structure("unassign", { booking: t.dataset.key });
      }
      if (t.dataset.pick !== undefined && this._add) return this._pickTemplate(Number(t.dataset.pick));
      if (t.dataset.agrp && this._add && this._add.d) {
        const { agrp, val } = t.dataset;
        this._add.d[agrp] = val;
        this._paintSheet();
        return [...this.shadowRoot.querySelectorAll("[data-agrp]")].find((b) => b.dataset.agrp === agrp && b.dataset.val === val)?.focus();
      }
      if (t.dataset.grp && s) {
        const grp = t.dataset.grp;
        if (grp === "special") s.d.special_termination = !s.d.special_termination;
        else if (grp === "usage") s.d.usage_based = !s.d.usage_based;
        else if (grp === "kind" && s.d.kind !== t.dataset.val) {
          // Untouched terms the user never stored follow the new kind's defaults.
          const def = this._defaultsFor(s.c, t.dataset.val);
          const stored = s.c.contract.stored || {};
          for (const f of TERM_FIELDS) if (!s.touched.has(f) && stored[f] == null) s.d[f] = def[f];
          s.d.kind = t.dataset.val;
        } else s.d[grp] = t.dataset.val;
        if (grp !== "kind" && grp !== "owner" && grp !== "plan_mode" && grp !== "usage") s.touched.add(grp === "special" ? "special_termination" : grp);
        return this._paintSheet();
      }
      switch (t.dataset.act) {
        case "retry": this.load(); break;
        case "fsheet": this._openFilterSheet(); break;
        case "undo-review": this._undoReview(); break;
        case "dis-open": this._openDismissed(); break;
        case "goreview": {
          const h = this.shadowRoot.getElementById("rv-h");
          if (h) { h.scrollIntoView({ behavior: "smooth", block: "start" }); h.focus({ preventScroll: true }); }
          break;
        }
        case "freset": {
          const keepSort = this._f.sort;
          this._aiMsg = null;
          if (this._fs) this._fs = { min: "", max: "", rangeErr: false };
          this._f = this._cf().defaultSpec();
          this._f.sort = keepSort;
          this._saveSpec();
          this._syncToolbar(true);
          this._render();
          break;
        }
        case "ai-ask": this._aiAsk(); break;
        case "ai-undo": this._aiUndo(); break;
        case "ai-keep": this._aiMsg = null; this._focusAfter = "#f-q"; this._render(); break;
        case "ai-info": this._aiInfo = !this._aiInfo; this._render(); break;
        case "consent-yes": this._consentGrant(true); break;
        case "cancel": this._closeSheet(); break;
        case "scrim": if (ev.target === t) this._closeSheet(); break;
        case "save": this._save(); break;
        case "add": this._openAdd(); break;
        case "add-save": this._saveAdd(); break;
        case "add-back": if (this._add) { this._add.step = "pick"; this._add.error = ""; this._paintSheet(); this.shadowRoot.querySelector("#sheet button")?.focus(); } break;
        case "delete": if (s) { s.confirmDelete = true; this._paintSheet(); this.shadowRoot.querySelector('[data-act="delete-no"]')?.focus(); } break;
        case "delete-yes": this._deleteManual(); break;
        case "delete-no": if (s) { s.confirmDelete = false; this._paintSheet(); this.shadowRoot.querySelector('[data-act="delete"]')?.focus(); } break;
        case "reset": {
          if (!s) break;
          // null = back to the kind's default; the sheet shows those values right away.
          const kind = s.c.kind_suggested || s.d.kind;
          Object.assign(s.d, this._defaultsFor(s.c, kind), { kind });
          s.reset = true;
          this._paintSheet();
          break;
        }
        default: break;
      }
    });
    sh.addEventListener("input", (ev) => {
      if (ev.target.id === "f-q") {
        // IME / dead keys: compositionend runs the same debounce (#150)
        if (ev.isComposing) return;
        return this._searchTyped(ev.target.value);
      }
      if (ev.target.dataset && ev.target.dataset.fa && this._fs) { this._fs[ev.target.dataset.fa] = ev.target.value; return; }
      const af = ev.target.dataset && ev.target.dataset.af;
      if (af && this._add && this._add.d) { this._add.d[af] = ev.target.value; return; }
      if (ev.target.id === "f-bq" && this._sheet) return this._search(ev.target.value);
      if (ev.target.id === "f-merge" && this._sheet) { this._sheet.mergeWith = ev.target.value; return; }
      const f = ev.target.dataset && ev.target.dataset.f;
      if (f && this._sheet) {
        this._sheet.d[f] = ev.target.value;
        this._sheet.touched.add(f);
        const prev = this.shadowRoot.getElementById("planprev");
        if (prev && f === "plan_fixed_amount") prev.textContent = this._previewText(this._sheet);
      }
    });
    sh.addEventListener("compositionend", (ev) => {
      if (ev.target.id === "f-q") this._searchTyped(ev.target.value);
    });
    sh.addEventListener("change", (ev) => {
      if (ev.target.id === "f-sort") this._setSpec({ sort: ev.target.value });
      else if (ev.target.dataset && ev.target.dataset.fa && this._fs) { this._fs[ev.target.dataset.fa] = ev.target.value; this._focusAfter = `#${ev.target.id}`; this._setRange(); }
    });
    sh.addEventListener("keydown", (ev) => {
      const open = this._sheet || this._add || this._fs || this._consent || this._view || this._dis;
      if (ev.key === "Escape" && open) { ev.stopPropagation(); this._closeSheet(); }
      else if (open) window._fd.trapTab(ev, sh.querySelector("#sheet .sheet"));
      if (ev.key === "Enter" && ev.target.id === "f-bq") ev.preventDefault();
    });
  }
}

window._fd.defineOnce("fd-contracts", FdContracts);
