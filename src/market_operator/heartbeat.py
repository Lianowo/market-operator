"""Cross-platform heartbeat, singleton lock, and process-liveness primitives.

Defines liveness as an explicit UTC timestamp fact written atomically to
``heartbeat.json``, decoupled from OS-specific process tables:
- ``SingletonLock`` uses kernel-managed file locks (``msvcrt`` on Windows,
  ``fcntl`` on POSIX) that release automatically on process crash.
- ``HeartbeatGuard`` runs inside the runner process on a daemon thread,
  writing periodic heartbeat snapshots and delegating stall protection cleanly
  through the runner's public ``ensure_stop_protection`` hook (zero exchange
  client dependency in this infrastructure layer).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
import gzip
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any, Protocol, Self

from .exceptions import LockAcquisitionError
from .timeframes import MS_PER_SECOND

_LOG = logging.getLogger(__name__)

SCHEMA = 1
EXIT_SELF_FENCE = 3
EXIT_LOCK_BUSY = 4

# Canonical heartbeat health states shared by supervisor and status dashboards
MISSING = "missing"
OK = "ok"
LATE = "late"
RECOVERING = "recovering"
STALLED = "stalled"

_WIN_PROCESS_QUERY_LIMITED = 0x1000
_WIN_STILL_ACTIVE = 259
_POLL_SLEEP_S = 0.2
_MIN_TERMINATE_TIMEOUT_S = 10.0
_DEFAULT_ALERT_GAP_S = 600.0
_FENCE_FLUSH_SLEEP_S = 1.0
_MAX_ERR_MSG_LEN = 160
_MAX_WRITE_ERR_LEN = 120


class _AlertSink(Protocol):
    def send_alert(self, text: str) -> Any: ...


class GuardableRunner(Protocol):
    """Minimal public runner interface observed by :class:`HeartbeatGuard`."""

    started_ms: int
    loop_ts_ms: int
    step_started_ms: int

    def heartbeat_doc(
        self,
        ts_ms: int | None = None,
        *,
        status: str | None = None,
        guard: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    def active_position_count(self) -> int: ...

    def ensure_stop_protection(self, *, alert_prefix: str = ...) -> Mapping[str, int]: ...

    def record_guard_event(self, kind: str, payload: Mapping[str, Any]) -> None: ...


# ---------------------------------------------------------------------------
# Time & Atomic File Persistence
# ---------------------------------------------------------------------------


def now_ms() -> int:
    """Return current UTC epoch time in milliseconds."""
    return int(time.time() * MS_PER_SECOND)


def iso_utc(ms: int) -> str:
    """Format UTC epoch milliseconds as an ISO-8601 string (second precision)."""
    return datetime.fromtimestamp(int(ms) / MS_PER_SECOND, tz=UTC).isoformat(timespec="seconds")


def parse_iso(text: str | None) -> int | None:
    """Parse ISO-8601 text into UTC epoch milliseconds; return None if invalid."""
    if not text:
        return None
    try:
        return int(datetime.fromisoformat(str(text)).timestamp() * MS_PER_SECOND)
    except (TypeError, ValueError):
        return None


def _write_text_file(path: Path, text: str) -> None:
    if path.suffix == ".gz":
        with gzip.open(path, "wt", encoding="utf-8") as fh:
            fh.write(text)
        return
    path.write_text(text, encoding="utf-8")


def write_atomic(path: Path, text: str) -> None:
    """Atomically write ``text`` via a per-thread temp file and ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    _write_text_file(tmp, text)
    try:
        os.replace(tmp, path)
    except OSError as exc:
        # On Windows an external reader holding a handle may block replace;
        # fall back to direct overwrite so heartbeat/state updates are not lost.
        _LOG.debug("atomic replace failed for %s (%s); falling back to direct write", path, exc)
        _write_text_file(path, text)
        with suppress(OSError):
            tmp.unlink()


def read_json(path: Path) -> dict[str, Any]:
    """Read a JSON (or ``.gz`` JSON) object; return empty dict on read/parse failure."""
    try:
        raw = path.read_bytes()
        if path.suffix == ".gz":
            raw = gzip.decompress(raw)
        doc = json.loads(raw.decode("utf-8"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError, EOFError) as exc:
        if path.exists():
            _LOG.debug("read_json failed for %s: %s", path, exc)
        return {}


def read_heartbeat(path: Path) -> dict[str, Any]:
    """Read a heartbeat document, returning empty dict if absent or malformed."""
    doc = read_json(path)
    return doc if doc.get("schema") or doc.get("ts_ms") else {}


def beat_age_seconds(doc: Mapping[str, Any], at_ms: int | None = None) -> float | None:
    """Return elapsed seconds since the latest main-loop progress timestamp."""
    if not doc:
        return None
    base: int | None = max(int(doc.get("loop_ts_ms") or 0), int(doc.get("started_ms") or 0))
    if not base:
        raw_ts = doc.get("ts_ms")
        base = int(raw_ts) if raw_ts is not None else parse_iso(doc.get("saved_at_utc"))
    if not base:
        return None
    now = at_ms if at_ms is not None else now_ms()
    return max(0.0, (now - base) / float(MS_PER_SECOND))


def classify(
    age_s: float | None,
    status: str | None,
    *,
    ok_s: float,
    stale_s: float,
    recover_max_s: float = 0.0,
) -> str:
    """Map ``(age_s, status)`` into one of the five canonical health states."""
    if age_s is None:
        return MISSING
    if status == "recovering" and age_s <= max(0.0, recover_max_s):
        return RECOVERING
    if age_s <= max(0.0, ok_s):
        return OK
    if age_s <= max(0.0, stale_s):
        return LATE
    return STALLED


@dataclass(frozen=True, slots=True)
class Decision:
    """Supervisor decision: ``none`` | ``warn`` | ``restart`` | ``give_up``."""

    action: str
    kind: str
    reason: str

    @property
    def should_start(self) -> bool:
        return self.action == "restart"


def decide(
    age_s: float | None,
    status: str | None,
    *,
    ok_s: float,
    stale_s: float,
    recover_max_s: float = 0.0,
    restarts_left: int = 1,
) -> Decision:
    """Pure supervisor decision table mapping heartbeat state to an action."""
    kind = classify(age_s, status, ok_s=ok_s, stale_s=stale_s, recover_max_s=recover_max_s)
    if kind == MISSING:
        if restarts_left <= 0:
            return Decision("give_up", kind, "心跳缺失且重启预算耗尽(启动即崩?)")
        return Decision("restart", kind, "心跳缺失(未在运行)")
    if kind == OK:
        return Decision("none", kind, f"心跳 {age_s:.0f}s")
    if kind == LATE:
        return Decision("warn", kind, f"心跳迟到 {age_s:.0f}s(阈值 {ok_s:.0f}s)")
    if kind == RECOVERING:
        return Decision("none", kind, f"掉线补做中 {age_s:.0f}s")
    if restarts_left <= 0:
        return Decision("give_up", kind, f"心跳停摆 {age_s:.0f}s 且重启预算耗尽")
    return Decision("restart", kind, f"心跳停摆 {age_s:.0f}s")


# ---------------------------------------------------------------------------
# Kernel-Managed Single-Instance File Lock
# ---------------------------------------------------------------------------


def _lock_handle(fh: Any) -> None:
    if sys.platform == "win32":
        import msvcrt

        fh.seek(0)
        if fh.read(1) == b"":
            fh.write(b"0")
            fh.flush()
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_handle(fh: Any) -> None:
    if sys.platform == "win32":
        import msvcrt

        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


class SingletonLock:
    """Exclusive per-path process lock released automatically by the OS on exit."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._fh: Any = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = self.path.open("a+b")
        try:
            _lock_handle(fh)
        except OSError:
            fh.close()
            return False
        self._fh = fh
        return True

    def release(self) -> None:
        fh, self._fh = self._fh, None
        if fh is None:
            return
        try:
            with suppress(OSError):
                _unlock_handle(fh)
        finally:
            with suppress(OSError):
                fh.close()

    def __enter__(self) -> Self:
        if not self.acquire():
            raise LockAcquisitionError(f"单实例锁被占用:{self.path}")
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


# ---------------------------------------------------------------------------
# Minimal OS Process Primitives
# ---------------------------------------------------------------------------


def process_alive(pid: int) -> bool:
    """Return True if ``pid`` currently corresponds to a live process."""
    if not pid or int(pid) <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(_WIN_PROCESS_QUERY_LIMITED, False, int(pid))
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return bool(code.value == _WIN_STILL_ACTIVE)
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_for_exit(pid: int, timeout: float) -> bool:
    deadline = time.time() + max(1.0, timeout)
    while time.time() < deadline:
        if not process_alive(pid):
            return True
        time.sleep(_POLL_SLEEP_S)
    return not process_alive(pid)


def terminate_pid(pid: int | None, *, timeout: float = _MIN_TERMINATE_TIMEOUT_S) -> bool:
    """Terminate ``pid`` cleanly (``taskkill /T /F`` on Windows; ``SIGTERM`` then ``SIGKILL`` on POSIX)."""
    if not pid or int(pid) <= 0:
        return True
    target_pid = int(pid)
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/PID", str(target_pid), "/T", "/F"],
            capture_output=True,
            timeout=max(_MIN_TERMINATE_TIMEOUT_S, timeout),
            check=False,
        )
        return _wait_for_exit(target_pid, timeout)

    import signal

    try:
        os.kill(target_pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    if _wait_for_exit(target_pid, timeout):
        return True
    with suppress(ProcessLookupError):
        os.kill(target_pid, signal.SIGKILL)
    return _wait_for_exit(target_pid, timeout)


def spawn_detached(
    argv: Sequence[str],
    *,
    cwd: Path,
    stdout_path: Path,
    stderr_path: Path,
) -> int | None:
    """Spawn a detached background process surviving supervisor exit."""
    cwd_path = Path(cwd)
    out_path, err_path = Path(stdout_path), Path(stderr_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    err_path.parent.mkdir(parents=True, exist_ok=True)
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = (
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        kwargs["start_new_session"] = True
    with out_path.open("ab") as out_fh, err_path.open("ab") as err_fh:
        proc = subprocess.Popen(
            [str(arg) for arg in argv],
            cwd=str(cwd_path),
            stdin=subprocess.DEVNULL,
            stdout=out_fh,
            stderr=err_fh,
            close_fds=True,
            **kwargs,
        )
    return proc.pid


# ---------------------------------------------------------------------------
# In-Process Heartbeat Watchdog Thread
# ---------------------------------------------------------------------------


class HeartbeatGuard(threading.Thread):
    """Background watchdog writing heartbeat snapshots and handling stall protection."""

    def __init__(
        self,
        runner: GuardableRunner,
        *,
        path: Path,
        poll_s: float = 15.0,
        stall_s: float = 180.0,
        self_fence_s: float = 900.0,
        notifier: _AlertSink | None = None,
        fence: Callable[[int], None] | None = None,
        protect_on_stall: bool = True,
    ) -> None:
        super().__init__(name="heartbeat-guard", daemon=True)
        self.runner = runner
        self.path = Path(path)
        self.poll_s = max(1.0, float(poll_s))
        self.stall_s = max(self.poll_s, float(stall_s))
        self.self_fence_s = max(0.0, float(self_fence_s))
        self.protect_on_stall = bool(protect_on_stall)
        self._notifier = notifier
        self._fence = fence or os._exit
        self._stop = threading.Event()
        self._stall_since: float | None = None
        self._last_alert = 0.0
        self._last_result: dict[str, int] = {}
        self._fenced = False

    def _journal(self, kind: str, rec: Mapping[str, Any]) -> None:
        try:
            self.runner.record_guard_event(kind, rec)
        except (OSError, RuntimeError, ValueError) as exc:
            _LOG.warning("heartbeat journal failed (%s): %s", kind, exc)

    def _alert(self, msg: str, *, gap_s: float = _DEFAULT_ALERT_GAP_S) -> None:
        now = time.time()
        if now - self._last_alert < gap_s:
            return
        self._last_alert = now
        if self._notifier is None:
            return
        try:
            self._notifier.send_alert(msg)
        except Exception as exc:  # noqa: BLE001 - custom notifier boundary must not crash guard
            _LOG.warning("heartbeat alert failed: %s", exc)

    def ensure_protection(self) -> dict[str, int]:
        """Delegate native stop-loss audit to the runner's public protection hook."""
        try:
            result = self.runner.ensure_stop_protection(alert_prefix="心跳看护")
            return {str(k): int(v) for k, v in result.items()}
        except Exception as exc:  # noqa: BLE001 - stall guard must isolate audit errors
            _LOG.warning("heartbeat protection check failed: %s", exc)
            self._journal("hb_protect_error", {"why": str(exc)[:_MAX_ERR_MSG_LEN]})
            return {"checked": 0, "placed": 0, "exited": 0, "errors": 1}

    def tick(self) -> dict[str, Any]:
        """Execute one guard tick: persist heartbeat, check stall, protect/fence if needed."""
        ts = now_ms()
        base = max(int(self.runner.loop_ts_ms), int(self.runner.started_ms))
        age = (ts - base) / float(MS_PER_SECOND) if base else None
        stalled = age is not None and age > self.stall_s

        doc = self.runner.heartbeat_doc(
            ts,
            status=STALLED if stalled else None,
            guard={
                "ts_ms": ts,
                "loop_age_s": round(age, 1) if age is not None else None,
                "stall_seconds": self.stall_s,
                "last": dict(self._last_result),
            },
        )
        try:
            write_atomic(self.path, json.dumps(doc, ensure_ascii=False))
        except OSError as exc:
            _LOG.warning("heartbeat write failed: %s", exc)
            self._journal("hb_write_error", {"why": str(exc)[:_MAX_WRITE_ERR_LEN]})

        if stalled and age is not None:
            self._handle_stall(age)
        else:
            self._handle_recovery()
        return doc

    def _handle_stall(self, age_s: float) -> None:
        if self._stall_since is None:
            self._stall_since = time.time()
            pos_count = self.runner.active_position_count()
            self._journal(
                "hb_stall",
                {
                    "loop_age_s": round(age_s, 1),
                    "step_started_ms": self.runner.step_started_ms,
                    "positions": pos_count,
                },
            )
            self._alert(
                f"主循环已 {age_s / 60.0:.1f} 分钟无进展(进程仍在);"
                f"持仓 {pos_count} 个,开始核对交易所保护单"
            )
        if self.protect_on_stall:
            self._last_result = self.ensure_protection()
        self._maybe_fence(time.time() - (self._stall_since or 0.0))

    def _handle_recovery(self) -> None:
        if self._stall_since is not None:
            self._journal("hb_recovered", {"stalled_s": round(time.time() - self._stall_since, 1)})
            self._alert("主循环恢复推进(心跳看护解除)", gap_s=0.0)
        self._stall_since = None
        self._last_result = {}

    def _maybe_fence(self, stalled_s: float) -> None:
        """Self-fence with ``EXIT_SELF_FENCE`` when stalled beyond threshold with open positions."""
        if self._fenced or self.self_fence_s <= 0.0 or stalled_s < self.self_fence_s:
            return
        if self.runner.active_position_count() <= 0:
            return
        self._fenced = True
        self._journal("hb_self_fence", {"stalled_s": round(stalled_s, 1)})
        self._alert(
            f"主循环停摆 {stalled_s / 60.0:.0f} 分钟且仍有持仓:"
            f"自我熔断退出({EXIT_SELF_FENCE}),由看护拉起并恢复"
        )
        time.sleep(_FENCE_FLUSH_SLEEP_S)
        self._fence(EXIT_SELF_FENCE)

    def run(self) -> None:  # pragma: no cover - daemon loop
        while not self._stop.wait(self.poll_s):
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 - watchdog loop must not die silently
                _LOG.exception("heartbeat tick error: %s", exc)
                self._journal("hb_tick_error", {"why": str(exc)[:_MAX_ERR_MSG_LEN]})

    def stop(self) -> None:
        self._stop.set()


__all__ = [
    "EXIT_LOCK_BUSY",
    "EXIT_SELF_FENCE",
    "LATE",
    "MISSING",
    "OK",
    "RECOVERING",
    "SCHEMA",
    "STALLED",
    "Decision",
    "GuardableRunner",
    "HeartbeatGuard",
    "SingletonLock",
    "beat_age_seconds",
    "classify",
    "decide",
    "iso_utc",
    "now_ms",
    "parse_iso",
    "process_alive",
    "read_heartbeat",
    "read_json",
    "spawn_detached",
    "terminate_pid",
    "write_atomic",
]
