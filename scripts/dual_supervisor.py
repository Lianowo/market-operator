#!/usr/bin/env python3
"""Lightweight External Supervisor for Market Operator v4.0 Penta-Core (`dual_supervisor.py`).

Uses pure `heartbeat.py` primitives (`read_heartbeat`, `beat_age_seconds`, `decide`,
`terminate_pid`, `spawn_detached`, `SingletonLock`) to keep `scripts/dual_runner.py`
alive, recover from crashes or self-fences, and alert Telegram — in ~145 lines of code.
"""

from __future__ import annotations

import argparse
from collections import deque
from collections.abc import Sequence
from contextlib import suppress
import json
import logging
from pathlib import Path
import sys
import time
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from market_operator import paths
from market_operator.dual_config import DEFAULT_DUAL_CONFIG, DualCoreConfig, load_dual_config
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

_LOG = logging.getLogger(__name__)


class DualSupervisor:
    """Minimal heartbeat-driven process supervisor for `DualCoreRunner`."""

    def __init__(
        self,
        cfg: DualCoreConfig,
        *,
        config_path: Path,
        mode: str = "live",
        runtime_dir: Path | None = None,
        notifier: Any = None,
        spawner: Any = None,
        terminator: Any = None,
        alive_checker: Any = None,
    ) -> None:
        self.cfg = cfg
        self.config_path = Path(config_path)
        self.mode = mode
        self.runtime_dir = Path(runtime_dir) if runtime_dir is not None else paths.resolve(
            cfg.runtime.live_dir if mode == "live" else cfg.runtime.paper_dir
        )
        self.hb_path = self.runtime_dir / "heartbeat.json"
        self.lock_path = self.runtime_dir / "supervisor.lock"
        self.runner_lock_path = self.runtime_dir / "runner.lock"
        self.journal_path = self.runtime_dir / "supervisor.jsonl"
        self._restart_times: deque[float] = deque()
        self._last_warn_ts = 0.0
        self._spawn = spawner or spawn_detached
        self._terminate = terminator or terminate_pid
        self._alive = alive_checker or process_alive
        self._custom_alive = alive_checker is not None

        if notifier is not None:
            self.tg = notifier
        elif cfg.runtime.notify_telegram:
            sec_path = paths.resolve(cfg.runtime.credentials_source)
            sec = dict(load_secrets(sec_path if sec_path.exists() else None, required=()))
            self.tg = TelegramNotifier(sec, async_mode=False) if sec.get("TELEGRAM_BOT_TOKEN") else None
        else:
            self.tg = None

    def _log(self, kind: str, payload: dict[str, Any]) -> None:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        row = {"ts_ms": now_ms(), "utc": iso_utc(now_ms()), "kind": kind, **payload}
        with self.journal_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    def _alert(self, text: str) -> None:
        if self.tg is None:
            return
        with suppress(Exception):
            self.tg.send_alert(text)

    def _restarts_left(self, now_s: float) -> int:
        while self._restart_times and (now_s - self._restart_times[0]) > 3600.0:
            self._restart_times.popleft()
        return max(0, int(self.cfg.runtime.max_restarts_per_hour) - len(self._restart_times))

    def runner_argv(self) -> list[str]:
        py = Path(sys.executable)
        if py.name.lower() == "python.exe" and (py.with_name("pythonw.exe")).exists():
            py = py.with_name("pythonw.exe")
        return [
            str(py),
            str(ROOT / "scripts" / "dual_runner.py"),
            "--config", str(self.config_path),
            "--mode", self.mode,
            "--profile", self.cfg.profile,
        ]

    def _runner_lock_free(self) -> bool:
        """Return True iff no live `dual_runner.py` currently holds `runner.lock`."""
        lk = SingletonLock(self.runner_lock_path)
        if lk.acquire():
            lk.release()
            return True
        return False

    def check_once(self, *, at_ms: int | None = None) -> dict[str, Any]:
        ts = now_ms() if at_ms is None else int(at_ms)
        now_s = ts / 1000.0
        hb = read_heartbeat(self.hb_path)
        old_pid = int(hb.get("pid") or 0) if hb else 0
        if self._custom_alive:
            pid_dead = old_pid > 0 and not self._alive(old_pid)
        else:
            pid_dead = (old_pid > 0 and not self._alive(old_pid)) or self._runner_lock_free()
        age = None if pid_dead else beat_age_seconds(hb, at_ms=ts)
        status = None if pid_dead else (str(hb.get("status") or "") if hb else None)
        left = self._restarts_left(now_s)
        dec = decide(
            age,
            status,
            ok_s=float(self.cfg.runtime.supervisor_ok_seconds),
            stale_s=float(self.cfg.runtime.supervisor_stale_seconds),
            restarts_left=left,
        )
        if pid_dead and dec.action == "restart":
            result_reason = f"进程未运行 (PID={old_pid or 'none'})"
        else:
            result_reason = dec.reason
        result: dict[str, Any] = {
            "action": dec.action,
            "kind": "dead_pid" if pid_dead else dec.kind,
            "reason": result_reason,
            "age_s": round(age, 1) if age is not None else None,
            "restarts_left": left,
        }

        if dec.action == "warn":
            if (now_s - self._last_warn_ts) >= 300.0:
                self._last_warn_ts = now_s
                self._log("warn", result)
                self._alert(f"⚠️ 五核看护告警 ({self.cfg.profile})：{dec.reason}")
            return result

        if dec.action == "give_up":
            self._log("give_up", result)
            self._alert(f"🚨 五核看护停止自动拉起 ({self.cfg.profile})：{dec.reason}，请人工检查 runner.log")
            return result

        if dec.should_start:
            if old_pid > 0 and not pid_dead:
                self._terminate(old_pid, timeout=10.0)
            out_log = self.runtime_dir / "runner_stdout.log"
            err_log = self.runtime_dir / "runner_stderr.log"
            new_pid = self._spawn(self.runner_argv(), cwd=ROOT, stdout_path=out_log, stderr_path=err_log)
            self._restart_times.append(now_s)
            result["old_pid"] = old_pid
            result["new_pid"] = new_pid
            self._log("restart", result)
            self._alert(
                f"🔄 五核看护已自动拉起实盘 ({self.cfg.profile})\n"
                f"原因：{result_reason} | 新 PID={new_pid} | 本小时剩余拉起额度={self._restarts_left(now_s)}"
            )
        return result

    def run_forever(self, *, once: bool = False) -> dict[str, Any]:
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        with SingletonLock(self.lock_path):
            last = self.check_once()
            if once:
                return last
            poll_s = max(5.0, float(self.cfg.runtime.supervisor_poll_seconds))
            while True:
                time.sleep(poll_s)
                last = self.check_once()


def main(argv: Sequence[str] | None = None) -> int:
    paths.soften_stdio()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    ap = argparse.ArgumentParser(description="Market Operator v4.0 Lightweight Supervisor")
    ap.add_argument("--config", default=str(DEFAULT_DUAL_CONFIG))
    ap.add_argument("--mode", choices=("paper", "live"), default="live")
    ap.add_argument("--profile", default="small_account")
    ap.add_argument("--once", action="store_true", help="Evaluate heartbeat once and exit")
    args = ap.parse_args(argv)

    cfg = load_dual_config(args.config, profile=args.profile)
    sup = DualSupervisor(cfg, config_path=Path(args.config), mode=args.mode)
    try:
        res = sup.run_forever(once=args.once)
    except LockAcquisitionError as exc:
        print(f"[dual_supervisor] lock busy: {exc}", file=sys.stderr)
        return EXIT_LOCK_BUSY
    if args.once:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
