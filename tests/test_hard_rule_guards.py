"""Guards for two hard rules: no unknown outbound call, one owner and counting rule.

Every allowlist is exact: a new site fails until it is listed here with a
reason, and an entry whose code is gone fails too. The bank calls themselves
are guarded in ``test_fetch_triggers.py``, raw dates in
``test_numbers_overhaul.py``.
"""

from __future__ import annotations

import ast
import re

from custom_components.finance_dashboard.ai_provider import PROVIDERS
from custom_components.finance_dashboard.const import ENABLEBANKING_BASE_URL
from custom_components.finance_dashboard.sheet_source import _GOOGLE_HOST
from tests.ast_guard import PKG, Site, key_sites, modules, name_sites, scoped

FRONTEND = PKG / "frontend"

# ---------------------------------------------------------------------------
# No external calls except ... (CLAUDE.md, security rule 6)
# ---------------------------------------------------------------------------

# Who may hold an HTTP session at all.
SESSION_MODULES = {
    "ai_provider.py",  # the user's own AI key, per purpose consent
    "api/_helpers.py",  # Enable Banking client
    "api/plan.py",  # hands the session to sheet_source
    "api/plan_ideas.py",  # hands the session to sheet_source
    "config_flow.py",  # Enable Banking client
    "connect.py",  # Enable Banking client
    "enablebanking_client.py",
    "manager/_refresh.py",  # Enable Banking client
}
# Who may send a request with one.
REQUEST_SITES: set[Site] = {
    ("ai_provider.py", "_call_http"),
    ("enablebanking_client.py", "EnableBankingClient._async_request_once"),
    ("sheet_source.py", "fetch_google_sheet"),
    ("connect.py", "async_complete_session"),  # a dict: the bank session, not an HTTP one
}
# The ways to a session, and the libraries that would bypass it.
SESSION_NAMES = {
    "async_get_clientsession", "async_create_clientsession", "ClientSession",
    "get_async_client", "create_async_httpx_client",
}
HTTP_LIBRARIES = {
    "requests", "httpx", "urllib3", "urllib.request", "http.client", "socket", "smtplib",
    "ftplib", "websockets", "websocket",
}
HTTP_VERBS = {"get", "post", "put", "patch", "delete", "head", "request", "ws_connect"}

PYTHON_HOSTS = {
    "api.enablebanking.com",
    "enablebanking.com",  # shown as a link in the config flow
    "my.home-assistant.io",  # the redirect address the user's browser opens
    "api.x.ai",
    "api.anthropic.com",
    "api.openai.com",
    "docs.google.com",
}
FRONTEND_HOSTS = {"docs.google.com"}  # the placeholder of the sheet-link field

_URL = re.compile(r"(?:https?|wss?)://([A-Za-z0-9.-]+)")


def _imports(tree: ast.Module) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            out |= {node.module, *(f"{node.module}.{a.name}" for a in node.names)}
    return out


def test_only_listed_modules_hold_an_http_session() -> None:
    found = {rel for sites in name_sites(SESSION_NAMES).values() for rel, _scope in sites}
    assert found == SESSION_MODULES


def test_only_listed_functions_send_a_request() -> None:
    found = {
        (rel, scope)
        for rel, tree in modules()
        for scope, node in scoped(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in HTTP_VERBS
        and ast.unparse(node.func.value).split(".")[-1] in ("session", "_session")
    }
    assert found == REQUEST_SITES


def test_no_other_http_library() -> None:
    offenders = {rel: _imports(tree) & HTTP_LIBRARIES for rel, tree in modules()}
    assert {rel: libs for rel, libs in offenders.items() if libs} == {}


def test_python_names_no_other_host() -> None:
    found = set()
    for path in PKG.rglob("*.py"):
        found |= set(_URL.findall(path.read_text(encoding="utf-8")))
    assert found == PYTHON_HOSTS
    # the hosts that are built from a constant
    assert _GOOGLE_HOST == "docs.google.com"
    assert ENABLEBANKING_BASE_URL == "https://api.enablebanking.com"
    assert {u.split("/")[2] for u, _model in PROVIDERS.values() if u} <= PYTHON_HOSTS


def test_frontend_calls_home_assistant_only() -> None:
    """No host, no other transport; the one fetch() reads the panel's own locale files."""
    hosts: set[str] = set()
    fetches: list[str] = []
    for path in sorted(FRONTEND.rglob("*")):
        if path.suffix not in (".js", ".json", ".css", ".html", ".svg"):
            continue
        src = path.read_text(encoding="utf-8")
        hosts |= set(_URL.findall(src))
        fetches += [f"{path.name}: {m}" for m in re.findall(r"(?<![\w.])fetch\(([^)]*)\)", src)]
        for transport in (
            "XMLHttpRequest", "sendBeacon", "new WebSocket", "EventSource", "importScripts",
            "fetchWithAuth(\"http", "window.fetch", "globalThis.fetch",
        ):
            assert transport not in src, f"{path.name}: {transport}"
        # protocol-relative addresses of scripts, styles and images
        assert not re.search(r"""(?:src|href)\s*=\s*["']//|url\(["']?//""", src), path.name
    assert hosts == FRONTEND_HOSTS
    assert fetches == ["fd-shared-styles.js: `${STATIC_BASE}/locales/${lang}.json${query}`"]


# ---------------------------------------------------------------------------
# One ownership rule: plan_match.resolve_owner / household_summary.owner_fields
# ---------------------------------------------------------------------------

# The account's own owner is only the chain's default. Reading it as a booking's
# owner is what announced private purchases to the household.
RAW_OWNER_KEYS = {"_account_person", "_account_type", "_account_household_use", "account_person"}
RAW_OWNER_SITES: dict[str, set[Site]] = {
    "the resolution chain itself": {
        ("ownership.py", "tx_kind"),
        ("ownership.py", "resolve_owner_detail"),
    },
    "stamps the account's owner onto its bookings": {
        ("manager/_banks.py", "BankMixin._derive_from_ledger"),
    },
    "builds or splits the invented demo bookings": {
        ("demo.py", "_build_household"),
        ("demo.py", "_build_transactions"),
        ("demo.py", "demo_world._tx"),
    },
    "income belongs to the account holder; the chain is for expenses": {
        ("household_summary.py", "owner_of"),
        ("setup_wizard.py", "tx_owner"),
        ("setup_wizard.py", "suggest_paydays"),
        ("plan_wizard.py", "suggest_income"),
        ("notify.py", "_salary_payer"),
    },
    "who paid, not whose cost: the cost's owner comes from the classifier": {
        ("household_settle.py", "settlement_balances"),
    },
    "a series carries its account's owner for contracts._owner_of": {
        ("recurring.py", "_build_series"),
        ("contracts.py", "_manual_series"),
    },
    "known gap: a contract's owner ignores the chain (package contract-dates-and-figures)": {
        ("contracts.py", "_owner_of"),
    },
}


def test_raw_account_owner_is_read_only_where_listed() -> None:
    found = key_sites(RAW_OWNER_KEYS) | name_sites({"tx_owner"})["tx_owner"]
    assert found == set().union(*RAW_OWNER_SITES.values())


# ---------------------------------------------------------------------------
# One counting rule: counted.counted_transactions + counted.net_counted
# ---------------------------------------------------------------------------

COUNT_KEYS = {"_status", "_transfer_chain_id"}
COUNT_SITES: dict[str, set[Site]] = {
    "the rule itself": {
        ("counted.py", "_is_booked"),
        ("counted.py", "counted_transactions"),
        ("counted.py", "movement_reasons"),
    },
    "ledger, archive and import: before anything is counted": {
        ("data_store.py", "Ledger._bank_dates"),
        ("data_store.py", "Ledger.import_legacy"),
        ("data_store.py", "Ledger.ingest"),
        ("data_store.py", "Ledger.ingest.prepare"),
        ("data_store.py", "_covered_imports"),
        ("history_import.py", "_ledger_pool"),
        ("history_import.py", "to_ledger_transactions"),
        ("manager/_persistence.py", "_dropped_bank_rows"),
        ("manager/_refresh.py", "RefreshMixin._do_refresh"),
        ("reprocess.py", "_keep_lost_months"),
        ("reprocess.py", "merge_uncovered"),
    },
    "checks the ledger's coverage and derivation, no total": {
        ("freshness.py", "derivation_check.booked"),
        ("freshness.py", "monthly_validity"),
        ("freshness.py", "undated_accounts"),
    },
    "finds the chains and refunds the rule is built on": {
        ("transfer_detector.py", "apply_overrides"),
        ("transfer_detector.py", "detect_transfer_chains"),
        ("transfer_detector.py", "enrich_transactions"),
        ("transfer_detector.py", "renamed_decisions"),
        ("transfer_detector.py", "transfer_questions"),
        ("refund_matcher.py", "analyse"),
        ("refund_matcher.py", "candidates_for"),
        ("refund_matcher.py", "open_claims"),
        ("recurring.py", "detect_recurring"),
        ("recurring.py", "detect_series"),
    },
    "lists or explains single bookings, pending and moved ones included": {
        ("api/data.py", "FinanceDashboardTransactionsView.get"),
        ("api/data.py", "_filter_rows"),
        ("export.py", "build_rows"),
        ("export.py", "counted_marks"),
        ("home.py", "_booking"),
        ("manager/__init__.py", "FinanceDashboardManager.async_get_monthly_summary"),
        ("manager/__init__.py", "FinanceDashboardManager.get_transfer_chains"),
        ("review.py", "_split_mirrors"),
        ("review.py", "final_check"),
        ("review.py", "link_groups"),
    },
    "one answer or AI question about a booking, no total": {
        ("ai_provider.py", "select_candidates"),
        ("manager/_questions.py", "QuestionsMixin.async_answer_question"),
        ("manager/_review.py", "ReviewMixin.async_review_link"),
    },
    "splits pending from booked in rows the rule already counted": {
        ("contracts.py", "build_contracts"),
        ("home.py", "_goal_rows"),
        ("home.py", "_insight"),
        ("home.py", "build_home"),
        ("household_summary.py", "pending_debits"),
        ("household_summary.py", "person_incomes"),
        ("notify.py", "_debits"),
        ("notify.py", "_pot_shortfalls"),
        ("plan_ideas.py", "category_monthly"),
        ("plan_wizard.py", "suggest_income"),
        ("review.py", "build_report"),
        ("setup_wizard.py", "suggest_paydays"),
        ("year_view.py", "actual_year"),
        ("year_view.py", "year_basis"),
        ("year_view.py", "year_span"),
    },
    "invented demo bookings": {
        ("demo.py", "_build_transactions"),
        ("demo.py", "demo_world"),
        ("demo.py", "demo_world._tx"),
    },
}


def test_bookings_are_filtered_only_where_listed() -> None:
    """A view that decides by itself which bookings count needs an entry and a reason."""
    assert key_sites(COUNT_KEYS) == set().union(*COUNT_SITES.values())
