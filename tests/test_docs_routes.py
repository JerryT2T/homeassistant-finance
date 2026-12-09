"""The route index in docs/dev/entities-and-services.md matches the registered HTTP routes.

CLAUDE.md sends anyone changing an endpoint to that doc; a route missing there (or a
row for a route that no longer exists) defeats its purpose. Pure file read, no HA.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
API_DIR = ROOT / "custom_components" / "finance_dashboard" / "api"
DOC = ROOT / "docs" / "dev" / "entities-and-services.md"

_URL = re.compile(r'url = f"/api/\{DOMAIN\}(?P<path>[^"]*)"')
_ROW = re.compile(r"^\|\s*[A-Z, ]+\s*\|\s*`(?P<path>/[^`]*)`\s*\|", re.M)


def _registered() -> set[str]:
    paths: set[str] = set()
    for source in API_DIR.glob("*.py"):
        for match in _URL.finditer(source.read_text(encoding="utf-8")):
            # f-string braces: "{{ledger_id}}" is the literal "{ledger_id}".
            paths.add(match.group("path").replace("{{", "{").replace("}}", "}"))
    return paths


def _documented() -> set[str]:
    text = DOC.read_text(encoding="utf-8")
    start = text.index("### Route index")
    return {m.group("path") for m in _ROW.finditer(text[start:])}


def test_route_scan_finds_routes() -> None:
    """Guard the regex: the scan must see the API, or the doc check proves nothing."""
    assert {"/refresh", "/home", "/refunds/{ledger_id}"} <= _registered()


def test_every_registered_route_is_documented() -> None:
    missing = sorted(_registered() - _documented())
    assert not missing, f"Add these routes to the route index in {DOC.name}: {missing}"


def test_every_documented_route_exists() -> None:
    stale = sorted(_documented() - _registered())
    assert not stale, f"Remove these routes from the route index in {DOC.name}: {stale}"
