"""quality_scale.yaml stays an honest record: the rules it marks done hold.

Pure file checks (JSON, YAML, AST); no Home Assistant instance needed.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import yaml

PKG = Path(__file__).resolve().parent.parent / "custom_components" / "finance_dashboard"
TRANSLATIONS = ("strings.json", "translations/en.json", "translations/de.json")

# Home Assistant exceptions that are shown to the user and must be translated.
TRANSLATED_EXCEPTIONS = {
    "HomeAssistantError",
    "ServiceValidationError",
    "UpdateFailed",
    "ConfigEntryAuthFailed",
    "ConfigEntryNotReady",
    "ConfigEntryError",
}


def _steps(data: dict):
    """(path, step) for every flow step of the config, options and subentry flows."""
    for name, step in data["config"]["step"].items():
        yield f"config.{name}", step
    for name, step in data["options"]["step"].items():
        yield f"options.{name}", step
    for sub, flow in data.get("config_subentries", {}).items():
        for name, step in flow.get("step", {}).items():
            yield f"config_subentries.{sub}.{name}", step


def test_every_flow_field_has_a_data_description():
    """Bronze config-flow rule: each field explains itself."""
    for rel in TRANSLATIONS:
        data = json.loads((PKG / rel).read_text(encoding="utf-8"))
        for path, step in _steps(data):
            fields = set(step.get("data", {}))
            described = set(step.get("data_description", {}))
            assert fields == described, (rel, path, fields ^ described)
            assert all(text.strip() for text in step.get("data_description", {}).values())


def _raised_name(node: ast.Raise) -> tuple[str | None, ast.Call | None]:
    exc = node.exc
    if isinstance(exc, ast.Call):
        func = exc.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
        return name, exc
    if isinstance(exc, ast.Name):
        return exc.id, None
    return None, None


def test_every_raised_home_assistant_exception_is_translated():
    """exception-translations: no raw message reaches the UI or the log."""
    untranslated = []
    for path in PKG.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Raise):
                continue
            name, call = _raised_name(node)
            if name not in TRANSLATED_EXCEPTIONS:
                continue
            keywords = {k.arg for k in call.keywords} if call else set()
            if not {"translation_domain", "translation_key"} <= keywords:
                untranslated.append(f"{path.relative_to(PKG)}:{node.lineno}")
    assert untranslated == []


def test_every_exemption_has_a_reason():
    rules = yaml.safe_load((PKG / "quality_scale.yaml").read_text(encoding="utf-8"))["rules"]
    missing = [
        name
        for name, rule in rules.items()
        if isinstance(rule, dict)
        and rule.get("status") == "exempt"
        and not str(rule.get("comment") or "").strip()
    ]
    assert missing == []
