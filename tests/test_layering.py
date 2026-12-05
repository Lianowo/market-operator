"""Strict Architecture Layering & Clean-Code Gates for Market Operator v8.0 Clean-Map PURE5.

Enforces permanently across `src/market_operator/` and `scripts/`:
  1. Production closure NEVER imports any retired legacy strategy module.
  2. Production module names NEVER carry version suffixes (`_v2`, `_v8`, ...).
  3. Zero retired legacy strategy files exist in `src/market_operator/`.
  4. Strict unidirectional layer DAG (`LAYER_RANK[src] > LAYER_RANK[dep]`) with zero
     cross-layer/cyclic imports and zero inter-script imports.
  5. Zero `from module import *` and zero dynamic `setattr(...)` calls in business code.
  6. Zero bare `except:`, zero `except ...: pass`, and zero broad `suppress(Exception)`.
  7. 100% explicit parameter and return type annotations on all functions/methods.
  8. Bounded control-flow nesting depth (`<= 4`) across all functions/methods.
"""

from __future__ import annotations

import ast
from pathlib import Path
import re
from types import MappingProxyType

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC = REPO_ROOT / "src" / "market_operator"
SCRIPTS = REPO_ROOT / "scripts"

PRODUCTION_ENTRY_POINTS = (
    SRC / "zc_ledger.py",
    SRC / "zc_runner.py",
    SRC / "cli.py",
    SCRIPTS / "zc_runner.py",
    SCRIPTS / "zc_supervisor.py",
    SCRIPTS / "zc_status.py",
)

RETIRED = frozenset({
    # Legacy v1–v6 retired strategy & ops modules (permanently deleted)
    "lifecycle", "tiered", "strategy_v8", "zonebio", "quattro", "aggtape",
    "bandside", "balance", "balance_detect", "flow_features", "flow_study",
    "harvest", "quality", "repairs", "research",
    "structure", "level", "events", "hypothesis", "routing", "position",
    "trigger", "scenario", "campaign", "replay", "engine",
    "adopt", "aggregate", "data", "live_support", "ops", "split", "tg_commands",
    "cascade_hunter",
    "dual_config", "dual_signals", "dual_ledger", "dual_runner", "status",
})

# Strict unidirectional topological layers: every internal import must satisfy
# LAYER_RANK[importer] > LAYER_RANK[dependency].
LAYER_RANK = MappingProxyType({
    # Layer 0: Kernel primitives (zero internal dependencies)
    "exceptions": 0,
    "timeframes": 0,
    "capacity": 0,
    # Layer 1: Foundation infrastructure & domain configuration
    "secrets_loader": 1,
    "heartbeat": 1,
    "sessions": 1,
    "charts": 1,
    "zc_config": 1,
    # Layer 2: Storage paths, exchange client, broker, signal engine, notifications
    "paths": 2,
    "bitget_live": 2,
    "broker": 2,
    "tg": 2,
    "zc_signals": 2,
    # Layer 3: Application engines & runtime orchestration
    "zc_ledger": 3,
    "zc_runner": 3,
    # Layer 4: CLI & package facade
    "cli": 4,
    "__init__": 4,
    # Layer 5: Module execution entrypoint
    "__main__": 5,
})

_VERSION_IN_NAME = re.compile(r"(^|_)v\d+(_|$)")
_FORBIDDEN_SUPPRESS = frozenset({"Exception", "BaseException", "BitgetError", "ExchangeError"})
_MAX_ALLOWED_NESTING = 4
_CONTROL_NODES = (
    ast.If,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.Try,
    ast.With,
    ast.AsyncWith,
    ast.Match,
)


def _production_files() -> list[Path]:
    return sorted([*SRC.glob("*.py"), *SCRIPTS.glob("*.py")])


def _internal_imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level == 1 and node.module:
                out.add(node.module.split(".")[0])
            elif (node.level == 1 and not node.module) or (
                node.level == 0 and node.module == "market_operator"
            ):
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


def _max_nesting_depth(node: ast.AST, depth: int = 0) -> int:
    best = depth
    for child in ast.iter_child_nodes(node):
        if isinstance(child, _CONTROL_NODES):
            best = max(best, _max_nesting_depth(child, depth + 1))
        elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        else:
            best = max(best, _max_nesting_depth(child, depth))
    return best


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


def test_strict_unidirectional_layer_dag() -> None:
    src_modules = sorted(p.stem for p in SRC.glob("*.py"))
    unregistered = [m for m in src_modules if m not in LAYER_RANK]
    assert not unregistered, f"Register new src modules in LAYER_RANK: {unregistered}"

    violations: list[str] = []
    for mod in src_modules:
        mod_rank = LAYER_RANK[mod]
        for dep in sorted(_internal_imports(SRC / f"{mod}.py")):
            if dep not in LAYER_RANK:
                violations.append(f"{mod} imports unknown internal module {dep}")
            elif LAYER_RANK[dep] >= mod_rank:
                violations.append(f"{mod}(L{mod_rank}) -> {dep}(L{LAYER_RANK[dep]}) violates strict downward DAG")
    assert not violations, f"Layering violations detected: {violations}"

    script_stems = {p.stem for p in SCRIPTS.glob("*.py")}
    script_cross: list[str] = []
    for sp in sorted(SCRIPTS.glob("*.py")):
        tree = ast.parse(sp.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    head = alias.name.split(".")[0]
                    if head in script_stems and head != sp.stem:
                        script_cross.append(f"{sp.name} -> {head}")
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                head = node.module.split(".")[0]
                if head in script_stems and head != sp.stem:
                    script_cross.append(f"{sp.name} -> {head}")
    assert not script_cross, f"Scripts must not import each other: {script_cross}"


def test_no_star_imports_or_dynamic_setattr() -> None:
    star_imports: list[str] = []
    dyn_setattrs: list[str] = []
    for path in _production_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        rel = path.relative_to(REPO_ROOT).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and any(a.name == "*" for a in node.names):
                star_imports.append(f"{rel}:{node.lineno}")
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "setattr"
            ):
                dyn_setattrs.append(f"{rel}:{node.lineno}")
    assert not star_imports, f"Wildcard imports forbidden: {star_imports}"
    assert not dyn_setattrs, f"Dynamic setattr() forbidden in production code: {dyn_setattrs}"


def test_no_silent_exception_swallowing() -> None:
    offenders: list[str] = []
    for path in _production_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        rel = path.relative_to(REPO_ROOT).as_posix()
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler):
                if node.type is None:
                    offenders.append(f"{rel}:{node.lineno} bare except")
                elif len(node.body) == 1 and isinstance(node.body[0], ast.Pass):
                    offenders.append(f"{rel}:{node.lineno} silent except: pass")
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "suppress"
            ):
                offenders.extend(
                    f"{rel}:{node.lineno} broad suppress({arg.id})"
                    for arg in node.args
                    if isinstance(arg, ast.Name) and arg.id in _FORBIDDEN_SUPPRESS
                )
    assert not offenders, f"Silent exception swallowing detected: {offenders}"


def test_all_production_functions_are_fully_typed() -> None:
    untyped: list[str] = []
    for path in _production_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        rel = path.relative_to(REPO_ROOT).as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if node.returns is None:
                untyped.append(f"{rel}:{node.lineno} {node.name} missing return annotation")
            params = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
            untyped.extend(
                f"{rel}:{node.lineno} {node.name}({param.arg}) missing type"
                for param in params
                if param.arg not in ("self", "cls") and param.annotation is None
            )
            if node.args.vararg and node.args.vararg.annotation is None:
                untyped.append(f"{rel}:{node.lineno} {node.name}(*{node.args.vararg.arg}) missing type")
            if node.args.kwarg and node.args.kwarg.annotation is None:
                untyped.append(f"{rel}:{node.lineno} {node.name}(**{node.args.kwarg.arg}) missing type")
    assert not untyped, f"Untyped production functions found: {untyped}"


def test_max_control_flow_nesting_depth_bounded() -> None:
    too_deep: list[str] = []
    for path in _production_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        rel = path.relative_to(REPO_ROOT).as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            depth = _max_nesting_depth(node)
            if depth > _MAX_ALLOWED_NESTING:
                too_deep.append(f"{rel}:{node.lineno} {node.name} depth={depth}")
    assert not too_deep, f"Functions exceeding nesting depth {_MAX_ALLOWED_NESTING}: {too_deep}"
