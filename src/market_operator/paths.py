"""Single source of truth for cross-platform runtime directory layouts.

Supports two explicit deployment layouts:
- ``legacy`` (default): runtime directories live under repository root
  (``data/``, ``logs/``, ``runtime/``, ``reports/``).
- ``portable``: runtime artifacts converge under ``<repo>/var/<category>``
  (or ``MARKET_OPERATOR_DATA_ROOT``), keeping code and ``config/`` anchored
  at the deployment root.

Precedence (high -> low):
1. ``MARKET_OPERATOR_LAYOUT`` env var (``legacy`` | ``portable``)
2. ``MARKET_OPERATOR_DATA_ROOT`` (or ``MO_DATA_ROOT``) env var -> ``portable``
3. ``config/paths.json`` (``layout`` / ``storage_root``)
4. ``var/.mo-layout.json`` marker file
5. Default ``legacy``
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import contextlib
from datetime import UTC, datetime
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

from .exceptions import LayoutError
from .heartbeat import beat_age_seconds

_LOG = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[2]

LAYOUT_ENV = "MARKET_OPERATOR_LAYOUT"
HOME_ENV = "MARKET_OPERATOR_HOME"
DATA_ROOT_ENV = "MARKET_OPERATOR_DATA_ROOT"
LEGACY_LAYOUT = "legacy"
PORTABLE_LAYOUT = "portable"

CONFIG_REL = Path("config") / "paths.json"
MARKER_REL = Path("var") / ".mo-layout.json"
MIGRATION_NAME = "MIGRATION.json"
_HASH_CHUNK_BYTES = 1 << 20
_BYTES_PER_GB = 1 << 30
_HEARTBEAT_FRESH_LIMIT_S = 600.0
_GIT_LS_TIMEOUT_S = 60

CATEGORIES = ("data", "logs", "runtime", "reports", "backups", "exports", "cache", "tmp")
_LEGACY_CATEGORIES = ("data", "logs", "runtime", "reports")
MIGRATE_CATEGORIES = ("logs", "runtime")


def app_home() -> Path:
    """Repository (or deployment) root; overridable via ``MARKET_OPERATOR_HOME``."""
    raw = os.environ.get(HOME_ENV) or os.environ.get("MO_HOME")
    return Path(raw).expanduser().resolve() if raw else ROOT


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as exc:
        if path.exists():
            _LOG.debug("failed to read JSON %s: %s", path, exc)
        return {}


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _normalise_layout(value: object) -> str | None:
    text = str(value or "").strip().lower()
    if text in (LEGACY_LAYOUT, "repo", "old"):
        return LEGACY_LAYOUT
    if text in (PORTABLE_LAYOUT, "var", "packaged"):
        return PORTABLE_LAYOUT
    return None


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def layout_config_path() -> Path:
    return app_home() / CONFIG_REL


def layout_marker_path() -> Path:
    return app_home() / MARKER_REL


def layout_mode() -> str:
    """Return ``legacy`` or ``portable`` (read-only; creates no directories)."""
    env = _normalise_layout(os.environ.get(LAYOUT_ENV))
    if env is not None:
        return env
    if os.environ.get(DATA_ROOT_ENV) or os.environ.get("MO_DATA_ROOT"):
        return PORTABLE_LAYOUT
    cfg = _read_json(layout_config_path())
    mode = _normalise_layout(cfg.get("layout"))
    if mode is not None:
        return mode
    if cfg.get("storage_root"):
        return PORTABLE_LAYOUT
    if layout_marker_path().exists():
        return PORTABLE_LAYOUT
    return LEGACY_LAYOUT


def is_portable() -> bool:
    return layout_mode() == PORTABLE_LAYOUT


def store_root() -> Path:
    """Storage root for ``portable`` layout (and auxiliary categories under ``legacy``)."""
    raw = os.environ.get(DATA_ROOT_ENV) or os.environ.get("MO_DATA_ROOT")
    if raw:
        p = Path(raw).expanduser()
        return (p if p.is_absolute() else app_home() / p).resolve()
    cfg = _read_json(layout_config_path())
    if cfg.get("storage_root"):
        p = Path(str(cfg["storage_root"])).expanduser()
        return (p if p.is_absolute() else app_home() / p).resolve()
    return app_home() / "var"


def category_root(name: str) -> Path:
    if name not in CATEGORIES:
        raise LayoutError(f"未知运行期目录类别:{name!r}(可选 {CATEGORIES})")
    if is_portable() or name not in _LEGACY_CATEGORIES:
        return store_root() / name
    return app_home() / name


def data_dir() -> Path:
    return category_root("data")


def log_dir() -> Path:
    return category_root("logs")


def runtime_dir() -> Path:
    return category_root("runtime")


def report_dir() -> Path:
    return category_root("reports")


def backup_dir() -> Path:
    return category_root("backups")


def export_dir() -> Path:
    return category_root("exports")


def cache_dir() -> Path:
    return category_root("cache")


def tmp_dir() -> Path:
    return category_root("tmp")


def resolve(rel: str | Path) -> Path:
    """Resolve a configured relative path under the active layout (absolute paths pass through)."""
    p = Path(rel)
    if p.is_absolute():
        return p
    parts = p.parts
    if parts and parts[0] in CATEGORIES:
        return category_root(parts[0]).joinpath(*parts[1:])
    return app_home() / p


def resolve_existing(rel: str | Path) -> Path:
    """Read-only path resolution falling back to legacy location when portable target is absent."""
    p = Path(rel)
    if p.is_absolute():
        return p
    target = resolve(p)
    if is_portable() and not target.exists():
        legacy = app_home() / p
        if legacy.exists():
            return legacy
    return target


def ensure_layout() -> dict[str, Path]:
    """Idempotently create all runtime category directories and standard runner subdirs."""
    out: dict[str, Path] = {}
    for name in CATEGORIES:
        p = category_root(name)
        p.mkdir(parents=True, exist_ok=True)
        out[name] = p
    for sub in ("dual", "dual_paper"):
        (runtime_dir() / sub).mkdir(parents=True, exist_ok=True)
    return out


def activate_portable(*, storage_root: str = "var", reason: str = "manual") -> Path:
    """Write portable layout activation files (performs no file migration)."""
    cfg = {
        "layout": PORTABLE_LAYOUT,
        "storage_root": storage_root,
        "activated_at_utc": _now_iso(),
        "reason": reason,
    }
    path = layout_config_path()
    _write_json_atomic(path, cfg)
    _write_json_atomic(layout_marker_path(), cfg)
    return path


def activate_legacy(*, reason: str = "manual") -> None:
    """Explicitly revert to legacy layout without deleting ``var/`` contents."""
    _write_json_atomic(
        layout_config_path(),
        {"layout": LEGACY_LAYOUT, "reason": reason, "activated_at_utc": _now_iso()},
    )
    with contextlib.suppress(FileNotFoundError):
        layout_marker_path().unlink()


def human_bytes(n: float) -> str:
    """Format byte counts into compact human-readable units (B/KB/MB/GB/TB)."""
    val = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(val) < 1024.0 or unit == "TB":
            return f"{val:.1f}{unit}" if unit != "B" else f"{int(val)}B"
        val /= 1024.0
    return f"{val:.1f}TB"


def soften_stdio() -> None:
    """Configure stdout/stderr to replace unencodable characters on Windows consoles."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            reconfigure(errors="replace")
        except (AttributeError, OSError, ValueError) as exc:
            _LOG.debug("stdio reconfigure skipped: %s", exc)


def file_sha256(path: Path, *, chunk: int = _HASH_CHUNK_BYTES) -> str:
    """Compute hex SHA-256 digest of a file in streaming chunks."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while blob := fh.read(chunk):
            digest.update(blob)
    return digest.hexdigest()


def layout_report() -> dict[str, Any]:
    """Return a machine-readable snapshot of the active directory layout."""
    cats = {name: str(category_root(name)) for name in CATEGORIES}
    return {
        "home": str(app_home()),
        "layout": layout_mode(),
        "store_root": str(store_root()),
        "portable": is_portable(),
        "categories": cats,
        "config": str(layout_config_path()),
        "marker": str(layout_marker_path()),
        "config_exists": layout_config_path().exists(),
        "marker_exists": layout_marker_path().exists(),
    }


def dir_size(path: str | Path) -> tuple[int, int]:
    """Return ``(total_bytes, file_count)`` recursively under ``path``."""
    total = 0
    count = 0
    root = Path(path)
    if not root.exists():
        return (0, 0)
    for p in root.rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_size
                count += 1
        except OSError as exc:
            _LOG.debug("dir_size skipped %s: %s", p, exc)
    return (total, count)


def disk_usage(path: str | Path | None = None) -> dict[str, Any]:
    target = Path(path) if path else store_root()
    probe = target
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    usage = shutil.disk_usage(probe)
    return {
        "path": str(target),
        "probe": str(probe),
        "total": usage.total,
        "used": usage.used,
        "free": usage.free,
        "free_gb": round(usage.free / _BYTES_PER_GB, 3),
        "used_pct": round(100.0 * usage.used / usage.total, 1) if usage.total else 0.0,
    }


def category_usage() -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for name in CATEGORIES:
        p = category_root(name)
        size, files = dir_size(p)
        out[name] = {"path": str(p), "bytes": size, "files": files, "exists": p.exists()}
    return out


def legacy_snapshot() -> dict[str, dict[str, Any]]:
    home = app_home()
    out: dict[str, dict[str, Any]] = {}
    for name in _LEGACY_CATEGORIES:
        p = home / name
        size, files = dir_size(p)
        out[name] = {"path": str(p), "exists": p.exists(), "bytes": size, "files": files}
    return out


def _git_tracked(home: Path) -> set[str]:
    """Return git-tracked POSIX relative paths under ``home``, or empty set if unavailable."""
    try:
        out = subprocess.run(
            ["git", "-C", str(home), "ls-files", "-z"],
            capture_output=True,
            timeout=_GIT_LS_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _LOG.debug("git ls-files unavailable under %s: %s", home, exc)
        return set()
    if out.returncode != 0:
        return set()
    return {x for x in out.stdout.decode("utf-8", "replace").split("\0") if x}


def _prune_empty_dirs(root: Path) -> None:
    if not root.exists():
        return
    for p in sorted(root.rglob("*"), key=lambda x: len(x.parts), reverse=True):
        if p.is_dir():
            with contextlib.suppress(OSError):
                p.rmdir()


def _copy_and_verify_file(
    src: Path, dst: Path, *, dry_run: bool
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Copy one file to ``dst`` (unless ``dry_run``) and verify SHA-256 parity."""
    rec: dict[str, Any] = {
        "src": str(src),
        "dst": str(dst),
        "size": src.stat().st_size,
    }
    if dry_run:
        return rec, None
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not (dst.exists() and dst.stat().st_size == rec["size"]):
            shutil.copy2(src, dst)
        digest = file_sha256(dst)
        rec["sha256"] = digest
        if digest != file_sha256(src):
            return None, {**rec, "why": "sha256 不一致"}
        return rec, None
    except OSError as exc:
        return None, {**rec, "why": f"{type(exc).__name__}: {exc}"}


def _remove_migrated_sources(
    entries: list[dict[str, Any]], home: Path, tracked: set[str], cats: tuple[str, ...]
) -> tuple[int, int]:
    """Remove verified untracked source files after migration and prune empty dirs."""
    deleted = 0
    tracked_skipped = 0
    for rec in entries:
        src = Path(rec["src"])
        rel = src.relative_to(home).as_posix()
        if rel in tracked:
            tracked_skipped += 1
            continue
        try:
            src.unlink()
            deleted += 1
        except OSError as exc:
            _LOG.warning("migrate cleanup skipped %s: %s", src, exc)
    for cat in cats:
        _prune_empty_dirs(home / cat)
    return deleted, tracked_skipped


def _guard_fresh_heartbeats(home: Path) -> None:
    for rel in (Path("runtime") / "dual" / "heartbeat.json", Path("runtime") / "live" / "heartbeat.json"):
        hb_doc = _read_json(home / rel)
        if not hb_doc:
            continue
        age = beat_age_seconds(hb_doc)
        if age is not None and age < _HEARTBEAT_FRESH_LIMIT_S:
            raise LayoutError(f"实盘心跳仍新鲜({rel.as_posix()}, age={age:.0f}s);请先停止 runner 或加 --force")


def _rel_to_home(path: Path) -> str:
    try:
        return path.resolve().relative_to(app_home()).as_posix()
    except ValueError:
        return str(path.resolve())


def migrate_legacy(
    *,
    move: bool = False,
    include_data: bool = False,
    force: bool = False,
    dry_run: bool = False,
    categories: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Copy legacy runtime directories to ``var/``, SHA-256 verify, then activate portable layout."""
    home = app_home()
    if is_portable():
        raise LayoutError("当前已是 portable 布局;如需重迁先 activate_legacy()")
    cats = tuple(categories or MIGRATE_CATEGORIES)
    if include_data and "data" not in cats:
        cats = (*cats, "data")
    unknown = [c for c in cats if c not in _LEGACY_CATEGORIES]
    if unknown:
        raise LayoutError(f"不可迁移的类别:{unknown}")
    if not force and not dry_run:
        _guard_fresh_heartbeats(home)

    target_home = store_root()
    tracked = _git_tracked(home) if move else set()
    entries: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for cat in cats:
        src_root = home / cat
        dst_root = target_home / cat
        if not src_root.exists():
            continue
        for src in sorted(src_root.rglob("*")):
            if not src.is_file():
                continue
            dst = dst_root / src.relative_to(src_root)
            rec, err = _copy_and_verify_file(src, dst, dry_run=dry_run)
            if err is not None:
                errors.append(err)
            elif rec is not None:
                entries.append(rec)

    result: dict[str, Any] = {
        "dry_run": dry_run,
        "move": move,
        "categories": list(cats),
        "target": str(target_home),
        "copied": len(entries),
        "errors": errors,
        "tracked_skipped": 0,
    }
    if errors or dry_run:
        return result

    manifest = {
        "schema": 1,
        "migrated_at_utc": _now_iso(),
        "home": str(home),
        "target": str(target_home),
        "categories": list(cats),
        "files": entries,
    }
    _write_json_atomic(target_home / MIGRATION_NAME, manifest)

    deleted = 0
    if move:
        deleted, result["tracked_skipped"] = _remove_migrated_sources(entries, home, tracked, cats)

    activate_portable(storage_root=_rel_to_home(target_home), reason="migrate")
    ensure_layout()
    result["activated"] = True
    result["deleted"] = deleted
    return result


__all__ = [
    "CATEGORIES",
    "CONFIG_REL",
    "DATA_ROOT_ENV",
    "HOME_ENV",
    "LAYOUT_ENV",
    "LEGACY_LAYOUT",
    "MARKER_REL",
    "MIGRATE_CATEGORIES",
    "MIGRATION_NAME",
    "PORTABLE_LAYOUT",
    "ROOT",
    "activate_legacy",
    "activate_portable",
    "app_home",
    "backup_dir",
    "cache_dir",
    "category_root",
    "category_usage",
    "data_dir",
    "dir_size",
    "disk_usage",
    "ensure_layout",
    "export_dir",
    "file_sha256",
    "human_bytes",
    "is_portable",
    "layout_config_path",
    "layout_marker_path",
    "layout_mode",
    "layout_report",
    "legacy_snapshot",
    "log_dir",
    "migrate_legacy",
    "report_dir",
    "resolve",
    "resolve_existing",
    "runtime_dir",
    "soften_stdio",
    "store_root",
    "tmp_dir",
]
