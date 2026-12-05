#!/usr/bin/env python3
"""Lightweight External Supervisor for Market Operator v8.0 Clean-Map PURE5 (`zc_supervisor.py`).

Uses pure `heartbeat.py` primitives (`read_heartbeat`, `beat_age_seconds`, `decide`,
`terminate_pid`, `spawn_detached`, `SingletonLock`) to keep `scripts/zc_runner.py`
alive, recover from crashes or self-fences, and alert Telegram.
"""

from __future__ import annotations

import argparse
from collections import deque
from collections.abc import Callable, Sequence
import json
import logging
from pathlib import Path
import sys
import time
from typing import Any, Protocol

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from market_operator import paths
from market_operator.exceptions import LockAcquisitionError
from market_operator.heartbeat import (
    EXIT_LOCK_BUSY,
    SingletonLock,
    beat_age_seconds,
    decide,
    iso_utc,
    now_ms,
    process_alive,
    read_heartbeat,
    spawn_detached,
    terminate_pid,
)
from market_operator.secrets_loader import load_secrets
from market_operator.tg import TelegramNotifier
from market_operator.timeframes import MS_PER_SECOND
from market_operator.zc_config import DEFAULT_ZC_CONFIG, ZCConfig, load_zc_config

_LOG = logging.getLogger(__name__)

_RESTART_WINDOW_S = 3600.0
_WARN_COOLDOWN_S = 300.0
_GIVE_UP_COOLDOWN_S = 1800.0
_STARTUP_GRACE_S = 180.0
_LOCK_ACQUIRE_GRACE_S = 15.0
_TERMINATE_TIMEOUT_S = 10.0
_MIN_POLL_S = 5.0


class _AlertNotifier(Protocol):
    def send_alert(self, text: str) -> Any: ...


class _Spawner(Protocol):
    def __call__(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        stdout_path: Path,
        stderr_path: Path,
    ) -> int | None: ...


class _Terminator(Protocol):
    def __call__(self, pid: int | None, *, timeout: float = ...) -> bool: ...


def _resolve_runtime_dir(cfg: ZCConfig, mode: str, runtime_dir: Path | None) -> Path:
    if runtime_dir is not None:
        return Path(runtime_dir)
    base = str(cfg.runtime.state_dir).rstrip("/\\")
    return paths.resolve(base if mode == "live" else f"{base}_paper")


class ZCSupervisor:
    """Minimal heartbeat-driven process supervisor for `ZCRunner`."""

    def __init__(
        self,
        cfg: ZCConfig,
        *,
        config_path: Path,
        mode: str = "live",
        runtime_dir: Path | None = None,
        notifier: _AlertNotifier | None = None,
        spawner: _Spawner | None = None,
        terminator: _Terminator | None = None,
        alive_checker: Callable[[int], bool] | None = None,
    ) -> None:
        self.cfg = cfg
        self.config_path = Path(config_path)
        self.mode = mode
        self.runtime_dir = _resolve_runtime_dir(cfg, mode, runtime_dir)
        self.hb_path = self.runtime_dir / "heartbeat.json"
        self.lock_path = self.runtime_dir / "supervisor.lock"
        self.runner_lock_path = self.runtime_dir / "runner.lock"
        self.journal_path = self.runtime_dir / "supervisor.jsonl"
        self._restart_times: deque[float] = deque()
        self._last_warn_ts = 0.0
        self._last_give_up_ts = 0.0
        self._last_spawn_s = 0.0
        self._spawn: _Spawner = spawner or spawn_detached
        self._terminate: _Terminator = terminator or terminate_pid
        self._alive: Callable[[int], bool] = alive_checker or process_alive
        self._custom_alive = alive_checker is not None
        self.tg: _AlertNotifier | None = self._init_notifier(notifier)

    def _init_notifier(self, notifier: _AlertNotifier | None) -> _AlertNotifier | None:
        if notifier is not None:
            return notifier
        if not self.cfg.runtime.notify_telegram:
            return None
        sec_path = paths.resolve(self.cfg.runtime.credentials_source)
        sec = dict(load_secrets(sec_path if sec_path.exists() else None, required=()))
        return TelegramNotifier(sec, async_mode=False) if sec.get("TELEGRAM_BOT_TOKEN") else None

    def _log(self, kind: str, payload: dict[str, Any]) -> None:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        ts = now_ms()
        row = {"ts_ms": ts, "utc": iso_utc(ts), "kind": kind, **payload}
        with self.journal_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    def _alert(self, text: str) -> None:
        if self.tg is None:
            return
        try:
            self.tg.send_alert(text)
        except Exception as exc:  # noqa: BLE001 - notification failure must never crash supervisor
            _LOG.warning("Supervisor Telegram alert failed: %s", exc)

    def _restarts_left(self, now_s: float) -> int:
        while self._restart_times and (now_s - self._restart_times[0]) > _RESTART_WINDOW_S:
            self._restart_times.popleft()
        return max(0, int(self.cfg.runtime.max_restarts_per_hour) - len(self._restart_times))

    def runner_argv(self) -> list[str]:
        py = Path(sys.executable)
        if py.name.lower() == "python.exe" and py.with_name("pythonw.exe").exists():
            py = py.with_name("pythonw.exe")
        return [
            str(py),
            str(ROOT / "scripts" / "zc_runner.py"),
            "--config",
            str(self.config_path),
            "--mode",
            self.mode,
            "--profile",
            self.cfg.profile,
        ]

    def _runner_lock_free(self) -> bool:
        """Return True iff no live `zc_runner.py` currently holds `runner.lock`."""
        lk = SingletonLock(self.runner_lock_path)
        if lk.acquire():
            lk.release()
            return True
        return False

    def _check_startup_grace(self, old_pid: int, since_spawn: float, left: int) -> tuple[bool, dict[str, Any] | None]:
        """Determine liveness via kernel lock and return an optional starting-grace response."""
        if self._custom_alive:
            return (old_pid > 0 and not self._alive(old_pid)), None
        if self._runner_lock_free():
            if since_spawn < _LOCK_ACQUIRE_GRACE_S:
                return False, {
                    "action": "none",
                    "kind": "starting",
                    "reason": f"新进程刚拉起 {since_spawn:.0f}s，等待初始化",
                    "age_s": None,
                    "restarts_left": left,
                }
            return True, None
        if (old_pid <= 0 or not self._alive(old_pid)) and since_spawn < _STARTUP_GRACE_S:
            return False, {
                "action": "none",
                "kind": "starting",
                "reason": f"新进程已持有锁启动中 ({since_spawn:.0f}s/{_STARTUP_GRACE_S:.0f}s)",
                "age_s": None,
                "restarts_left": left,
            }
        return False, None

    def _restart_runner(
        self,
        *,
        old_pid: int,
        pid_dead: bool,
        now_s: float,
        result_reason: str,
        result: dict[str, Any],
    ) -> None:
        if old_pid > 0 and not pid_dead:
            self._terminate(old_pid, timeout=_TERMINATE_TIMEOUT_S)
        out_log = self.runtime_dir / "runner_stdout.log"
        err_log = self.runtime_dir / "runner_stderr.log"
        new_pid = self._spawn(self.runner_argv(), cwd=ROOT, stdout_path=out_log, stderr_path=err_log)
        self._restart_times.append(now_s)
        self._last_spawn_s = now_s
        result["old_pid"] = old_pid
        result["new_pid"] = new_pid
        self._log("restart", result)
        self._alert(
            f"🔄 ZC8 看护已自动拉起实盘 ({self.mode}/{self.cfg.profile})\n"
            f"原因：{result_reason} | 新 PID={new_pid} | 本小时剩余拉起额度={self._restarts_left(now_s)}"
        )

    def check_once(self, *, at_ms: int | None = None) -> dict[str, Any]:
        ts = now_ms() if at_ms is None else int(at_ms)
        now_s = ts / float(MS_PER_SECOND)
        hb = read_heartbeat(self.hb_path)
        old_pid = int(hb.get("pid") or 0) if hb else 0
        left = self._restarts_left(now_s)
        since_spawn = (now_s - self._last_spawn_s) if self._last_spawn_s > 0.0 else float("inf")

        pid_dead, grace_res = self._check_startup_grace(old_pid, since_spawn, left)
        if grace_res is not None:
            return grace_res

        age = None if pid_dead else beat_age_seconds(hb, at_ms=ts)
        status = None if pid_dead else (str(hb.get("status") or "") if hb else None)
        dec = decide(
            age,
            status,
            ok_s=float(self.cfg.runtime.supervisor_ok_seconds),
            stale_s=float(self.cfg.runtime.supervisor_stale_seconds),
            restarts_left=left,
        )
        result_reason = (
            f"进程未运行 (PID={old_pid or 'none'})"
            if pid_dead and dec.action == "restart"
            else dec.reason
        )
        result: dict[str, Any] = {
            "action": dec.action,
            "kind": "dead_pid" if pid_dead else dec.kind,
            "reason": result_reason,
            "age_s": round(age, 1) if age is not None else None,
            "restarts_left": left,
        }

        if dec.action == "none":
            self._last_give_up_ts = 0.0
            return result
        if dec.action == "warn":
            if (now_s - self._last_warn_ts) >= _WARN_COOLDOWN_S:
                self._last_warn_ts = now_s
                self._log("warn", result)
                self._alert(f"⚠️ ZC8 看护告警 ({self.mode}/{self.cfg.profile})：{dec.reason}")
            return result
        if dec.action == "give_up":
            if (now_s - self._last_give_up_ts) >= _GIVE_UP_COOLDOWN_S:
                self._last_give_up_ts = now_s
                self._log("give_up", result)
                self._alert(f"🚨 ZC8 看护停止自动拉起 ({self.mode}/{self.cfg.profile})：{dec.reason}，请人工检查 runner.log")
            return result
        if dec.should_start:
            self._restart_runner(
                old_pid=old_pid,
                pid_dead=pid_dead,
                now_s=now_s,
                result_reason=result_reason,
                result=result,
            )
        return result

    def run_forever(self, *, once: bool = False) -> dict[str, Any]:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        with SingletonLock(self.lock_path):
            last = self.check_once()
            if once:
                return last
            poll_s = max(_MIN_POLL_S, float(self.cfg.runtime.supervisor_poll_seconds))
            while True:
                time.sleep(poll_s)
                last = self.check_once()


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Market Operator v8.0 Clean-Map PURE5 Supervisor")
    ap.add_argument("--config", default=str(DEFAULT_ZC_CONFIG))
    ap.add_argument("--mode", choices=("paper", "live"), default="live")
    ap.add_argument("--profile", default="snowball")
    ap.add_argument("--once", action="store_true", help="Evaluate heartbeat once and exit")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    paths.soften_stdio()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    args = _build_parser().parse_args(argv)

    cfg = load_zc_config(args.config, profile=args.profile)
    sup = ZCSupervisor(cfg, config_path=Path(args.config), mode=args.mode)
    try:
        res = sup.run_forever(once=args.once)
    except LockAcquisitionError as exc:
        print(f"[zc_supervisor] lock busy: {exc}", file=sys.stderr)
        return EXIT_LOCK_BUSY
    if args.once:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
