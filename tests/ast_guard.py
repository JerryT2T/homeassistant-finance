"""Source-scan helpers for the guard tests (no Home Assistant import)."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

PKG = Path(__file__).resolve().parent.parent / "custom_components" / "finance_dashboard"

Site = tuple[str, str]  # (module path below the package, dotted def/class name)

_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def modules() -> Iterator[tuple[str, ast.Module]]:
    """``(path below the package, parsed module)`` of every Python file."""
    for path in sorted(PKG.rglob("*.py")):
        yield path.relative_to(PKG).as_posix(), ast.parse(path.read_text(encoding="utf-8"))


def scoped(node: ast.AST, scope: tuple[str, ...] = ()) -> Iterator[tuple[str, ast.AST]]:
    """Every node below ``node`` with the dotted name of the def/class around it."""
    for child in ast.iter_child_nodes(node):
        inner = (*scope, child.name) if isinstance(child, _SCOPES) else scope
        yield ".".join(inner), child
        yield from scoped(child, inner)


def used_name(node: ast.AST) -> str | None:
    """``x.name`` or a plain ``name``; also the string of ``getattr(x, "name")``."""
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def name_sites(names: set[str], *, skip: frozenset[str] = frozenset()) -> dict[str, set[Site]]:
    """``{name: functions that use it}``; module-level code (imports, ``__all__``) is left out."""
    found: dict[str, set[Site]] = {n: set() for n in names}
    for rel, tree in modules():
        if rel in skip:
            continue
        for scope, node in scoped(tree):
            name = used_name(node)
            if name in names and scope:
                found[name].add((rel, scope))
    return found


def key_sites(keys: set[str]) -> set[Site]:
    """Functions that name one of these booking fields as a string (read, filter or stamp)."""
    return {
        (rel, scope)
        for rel, tree in modules()
        for scope, node in scoped(tree)
        if scope and isinstance(node, ast.Constant) and node.value in keys
    }
