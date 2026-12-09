"""Every API write handler is admin-gated (security rule 5), checked structurally.

A new ``post`` / ``put`` / ``delete`` / ``patch`` without a gate would pass every
behavioural test, so this walks the source: each write handler, the ``self``
helpers it calls (bases in the same module included, the nearest definition
wins) and the module functions it calls must reach ``is_admin`` or
``admin_denied``. A deliberate exception goes into ``ALLOWED_UNGATED`` with a
reason; a stale entry fails as well.
"""

from __future__ import annotations

import ast
from pathlib import Path

API = Path(__file__).resolve().parent.parent / "custom_components" / "finance_dashboard" / "api"
WRITE_METHODS = frozenset({"post", "put", "delete", "patch"})
GATES = frozenset({"is_admin", "admin_denied"})
SKIP_FILES = frozenset({"_helpers.py", "__init__.py"})

# "file:Class.method" -> why this write handler needs no admin gate.
ALLOWED_UNGATED: dict[str, str] = {}

_Func = ast.FunctionDef | ast.AsyncFunctionDef


def _method_map(
    cls: ast.ClassDef, classes: dict[str, ast.ClassDef], seen: frozenset[str] = frozenset()
) -> dict[str, _Func]:
    """Methods of ``cls`` and its same-module bases; the nearest definition wins."""
    out: dict[str, _Func] = {}
    for base in reversed(cls.bases):
        if isinstance(base, ast.Name) and base.id in classes and base.id not in seen:
            out.update(_method_map(classes[base.id], classes, seen | {cls.name}))
    for node in cls.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out[node.name] = node
    return out


def _reached_names(
    fn: _Func, methods: dict[str, _Func], functions: dict[str, _Func]
) -> set[str]:
    """Every Name.id and Attribute.attr in ``fn`` and the helpers it reaches."""
    found: set[str] = set()
    visited: set[int] = set()
    stack: list[_Func] = [fn]
    while stack:
        current = stack.pop()
        if id(current) in visited:
            continue
        visited.add(id(current))
        for node in ast.walk(current):
            if isinstance(node, ast.Name):
                found.add(node.id)
                if node.id in functions:
                    stack.append(functions[node.id])
            elif isinstance(node, ast.Attribute):
                found.add(node.attr)
                if (
                    isinstance(node.value, ast.Name)
                    and node.value.id == "self"
                    and node.attr in methods
                ):
                    stack.append(methods[node.attr])
    return found


def scan(source: str, filename: str) -> tuple[list[str], list[str]]:
    """``(handlers, ungated)`` of one module, each as ``file:Class.method``."""
    tree = ast.parse(source)
    classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
    functions = {
        n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    handlers: list[str] = []
    ungated: list[str] = []
    for cls in classes.values():
        methods = _method_map(cls, classes)
        for name in sorted(WRITE_METHODS & methods.keys()):
            ref = f"{filename}:{cls.name}.{name}"
            handlers.append(ref)
            if not GATES & _reached_names(methods[name], methods, functions):
                ungated.append(ref)
    return handlers, ungated


def _scan_api() -> tuple[list[str], list[str]]:
    handlers: list[str] = []
    ungated: list[str] = []
    for path in sorted(API.glob("*.py")):
        if path.name in SKIP_FILES:
            continue
        found, bad = scan(path.read_text(encoding="utf-8"), path.name)
        handlers += found
        ungated += bad
    return handlers, ungated


def test_every_api_write_handler_is_admin_gated() -> None:
    handlers, ungated = _scan_api()
    assert len(handlers) >= 40, handlers  # the scan really sees the API
    offenders = [ref for ref in ungated if ref not in ALLOWED_UNGATED]
    assert offenders == [], f"write handlers without an admin gate: {offenders}"
    stale = [ref for ref in ALLOWED_UNGATED if ref not in ungated]
    assert stale == [], f"ALLOWED_UNGATED entries that are gated or gone: {stale}"
    assert all(reason.strip() for reason in ALLOWED_UNGATED.values())


def test_scan_flags_an_ungated_handler() -> None:
    src = (
        "class V(HomeAssistantView):\n"
        "    async def post(self, request):\n"
        "        return self.json({'ok': True})\n"
    )
    assert scan(src, "x.py") == (["x.py:V.post"], ["x.py:V.post"])


def test_scan_follows_a_base_helper_and_module_functions() -> None:
    """The review.py pattern: the gate sits in a base ``_setup``, not in ``post``."""
    src = (
        "def _gate(view, request):\n"
        "    return admin_denied(view, request)\n"
        "class Base(HomeAssistantView):\n"
        "    async def _setup(self, request):\n"
        "        return _gate(self, request)\n"
        "class V(Base):\n"
        "    async def post(self, request):\n"
        "        denied = await self._setup(request)\n"
        "        return denied or self.json({})\n"
        "class Overridden(Base):\n"
        "    async def _setup(self, request):\n"
        "        return None\n"
        "    async def delete(self, request):\n"
        "        return await self._setup(request)\n"
    )
    handlers, ungated = scan(src, "x.py")
    assert handlers == ["x.py:V.post", "x.py:Overridden.delete"]
    # the nearest _setup wins: Overridden's own one has no gate
    assert ungated == ["x.py:Overridden.delete"]
