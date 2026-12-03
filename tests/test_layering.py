"""Strict Architecture Layering Gate for Market Operator v4.0 Penta-Core.

Enforces permanently:
  1. Production closure (`dual_ledger`, `dual_runner`, `cli`, `scripts/dual_*.py`) NEVER imports
     any retired legacy strategy module.
  2. Production module names NEVER carry version suffixes (`_v2`, `_v8`, ...).
  3. Zero retired legacy strategy files exist in `src/market_operator/`.
"""

from __future__ import annotations

import ast
from pathlib import Path
import re

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src" / "market_operator"
PRODUCTION_ENTRY_POINTS = (
    SRC / "dual_ledger.py",
    SRC / "dual_runner.py",
    SRC / "cli.py",
    REPO_ROOT / "scripts" / "dual_runner.py",
    REPO_ROOT / "scripts" / "dual_supervisor.py",
    REPO_ROOT / "scripts" / "dual_status.py",
)

RETIRED = frozenset({
    # Legacy v1/v2/v3 retired strategy & bloated ops modules (permanently deleted)
    "lifecycle", "tiered", "strategy_v8", "zonebio", "quattro", "aggtape",
    "bandside", "balance", "balance_detect", "flow_features", "flow_study",
    "harvest", "quality", "repairs", "research",
    "structure", "level", "events", "hypothesis", "routing", "position",
    "trigger", "scenario", "campaign", "replay", "engine",
    "adopt", "aggregate", "data", "live_support", "ops", "split", "tg_commands",
    "cascade_hunter",
})

_VERSION_IN_NAME = re.compile(r"(^|_)v\d+(_|$)")


def _internal_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level == 1 and node.module:
                out.add(node.module.split(".")[0])
            elif node.level == 0 and node.module == "market_operator":
                out.update(alias.name.split(".")[0] for alias in node.names)
            elif node.level == 0 and node.module and node.module.startswith("market_operator."):
                out.add(node.module.split(".")[1])
            elif node.level == 0 and node.module and node.module.split(".")[0] in RETIRED:
                out.add(node.module.split(".")[0])
        elif isinstance(node, ast.Import):
            for alias in node.names:
                head = alias.name.split(".")[0]
                if alias.name.startswith("market_operator."):
                    out.add(alias.name.split(".")[1])
                elif head in RETIRED:
                    out.add(head)
    return out


def _production_closure() -> set[str]:
    graph = {p.stem: _internal_imports(p) for p in SRC.glob("*.py")}
    seen: set[str] = set()
    stack: list[str] = []
    for entry in PRODUCTION_ENTRY_POINTS:
        if entry.stem in graph:
            stack.append(entry.stem)
        stack.extend(_internal_imports(entry))
    while stack:
        name = stack.pop()
        if name in seen or name not in graph:
            continue
        seen.add(name)
        stack.extend(dep for dep in graph[name] if dep not in seen)
    return seen


def test_production_never_imports_retired_modules() -> None:
    closure = _production_closure()
    offenders = sorted(
        f"{mod} -> {dep}"
        for mod in closure
        for dep in _internal_imports(SRC / f"{mod}.py")
        if dep in RETIRED
    )
    assert not offenders, f"Retired module referenced by production closure: {offenders}"
    assert not (closure & RETIRED), f"Retired module entered production closure: {sorted(closure & RETIRED)}"


def test_no_retired_legacy_files_remain_in_src() -> None:
    present = sorted(p.stem for p in SRC.glob("*.py") if p.stem in RETIRED)
    assert not present, f"Retired legacy modules still exist in src/market_operator: {present}"
    assert not (REPO_ROOT / "src" / "cascade_hunter").exists()


def test_production_module_names_carry_no_version() -> None:
    bad = sorted(m for m in _production_closure() if _VERSION_IN_NAME.search(m))
    assert not bad, f"Production module names must not carry version numbers: {bad}"
