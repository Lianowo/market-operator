"""Credential loader for live exchange and notification channels.

Security invariants:
- Precedence per key: process environment > secrets file > config overrides.
- File selection: explicit ``path`` > ``EDGE_SECRETS_PATH`` env var >
  repository ``config/secrets.env`` overlaid onto ``DEFAULT_SECRETS_PATH``.
- Secret values are never logged, echoed in error messages, or serialized.
- Returned mapping is read-only (``MappingProxyType``) to prevent accidental
  cross-layer mutation.
"""

from __future__ import annotations

from collections.abc import Mapping
import os
from pathlib import Path
import re
from types import MappingProxyType

from .exceptions import CredentialsError

DEFAULT_SECRETS_PATH = Path(r"C:\Users\EDY\.edge-engine\secrets.env")
ENV_OVERRIDE = "EDGE_SECRETS_PATH"
_LOCAL_SECRETS_REL = Path("config") / "secrets.env"

_LINE_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")

# Canonical key -> ordered aliases (first non-empty value wins)
_KEY_ALIASES: Mapping[str, tuple[str, ...]] = MappingProxyType({
    "BITGET_API_KEY": ("BITGET_API_KEY",),
    "BITGET_SECRET_KEY": ("BITGET_SECRET_KEY", "BITGET_API_SECRET"),
    "BITGET_PASSPHRASE": ("BITGET_PASSPHRASE", "BITGET_API_PASSWORD"),
    "TELEGRAM_BOT_TOKEN": ("TELEGRAM_BOT_TOKEN", "TG_BOT_TOKEN"),
    "TELEGRAM_CHAT_ID": ("TELEGRAM_CHAT_ID", "TG_CHAT_ID"),
    "TELEGRAM_TRADE_BOT_TOKEN": ("TELEGRAM_TRADE_BOT_TOKEN", "TG_TRADE_BOT_TOKEN"),
    "TELEGRAM_TRADE_CHAT_ID": ("TELEGRAM_TRADE_CHAT_ID", "TG_TRADE_CHAT_ID"),
    "TELEGRAM_PROXY": ("TELEGRAM_PROXY",),
    "TELEGRAM_OPS_CHAT_IDS": ("TELEGRAM_OPS_CHAT_IDS",),
    "TELEGRAM_PUBLIC_CHAT_IDS": ("TELEGRAM_PUBLIC_CHAT_IDS",),
})

REQUIRED_BITGET = ("BITGET_API_KEY", "BITGET_SECRET_KEY", "BITGET_PASSPHRASE")
REQUIRED_TELEGRAM = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")


class SecretsError(CredentialsError):
    """Missing or leaked credential error (messages contain key names only)."""


def secrets_path(path: os.PathLike[str] | str | None = None) -> Path:
    """Resolve secrets file path: explicit argument > env override > default path."""
    if path is not None:
        return Path(path)
    env = os.environ.get(ENV_OVERRIDE)
    return Path(env) if env else DEFAULT_SECRETS_PATH


def _unquote(raw: str) -> str:
    stripped = raw.strip()
    if len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in ("'", '"'):
        return stripped[1:-1]
    return stripped


def _load_env(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE pairs from a dotenv file without stripping inline ``#``."""
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _LINE_RE.match(line)
        if match is None:
            continue
        out[match.group(1)] = _unquote(match.group(2))
    return out


def _resolve_key(
    aliases: tuple[str, ...],
    sources: tuple[Mapping[str, str], ...],
) -> str | None:
    for name in aliases:
        for src in sources:
            val = src.get(name)
            if val:
                return val
    return None


def load_secrets(
    path: os.PathLike[str] | str | None = None,
    required: tuple[str, ...] = REQUIRED_BITGET + REQUIRED_TELEGRAM,
    environ: Mapping[str, str] | None = None,
    config_overrides: Mapping[str, str] | None = None,
) -> Mapping[str, str]:
    """Load and validate credentials, returning an immutable canonical mapping."""
    target = secrets_path(path)
    file_kv: dict[str, str] = {}
    local_env = Path(__file__).resolve().parents[2] / _LOCAL_SECRETS_REL
    if path is None and not os.environ.get(ENV_OVERRIDE) and local_env.exists():
        file_kv.update(_load_env(local_env))
    if target.exists():
        file_kv = {**_load_env(target), **file_kv} if path is None else _load_env(target)

    env_kv: Mapping[str, str] = os.environ if environ is None else environ
    cfg_kv: Mapping[str, str] = config_overrides or {}
    sources = (env_kv, file_kv, cfg_kv)

    resolved: dict[str, str] = {}
    missing: list[str] = []
    for canon, aliases in _KEY_ALIASES.items():
        val = _resolve_key(aliases, sources)
        if val is not None:
            resolved[canon] = val
        elif canon in required:
            missing.append(f"{canon}({'/'.join(aliases)})")

    if "TELEGRAM_TRADE_BOT_TOKEN" not in resolved and "TELEGRAM_BOT_TOKEN" in resolved:
        resolved["TELEGRAM_TRADE_BOT_TOKEN"] = resolved["TELEGRAM_BOT_TOKEN"]
    if "TELEGRAM_TRADE_CHAT_ID" not in resolved and "TELEGRAM_CHAT_ID" in resolved:
        resolved["TELEGRAM_TRADE_CHAT_ID"] = resolved["TELEGRAM_CHAT_ID"]

    if missing:
        status = "存在" if target.exists() else "不存在"
        raise SecretsError(
            f"凭证缺失:{', '.join(missing)};路径={target}"
            f"({status};可用 {ENV_OVERRIDE} 覆写)— 值绝不回显,请检查键名"
        )
    return MappingProxyType(resolved)


def assert_never_logged(value: str, *texts: str) -> None:
    """Guard against secret leakage: raise if any output text contains ``value``."""
    if not value:
        return
    for text in texts:
        if value in text:
            raise SecretsError("凭证值出现在待输出文本中(拒绝输出)")


__all__ = [
    "DEFAULT_SECRETS_PATH",
    "ENV_OVERRIDE",
    "REQUIRED_BITGET",
    "REQUIRED_TELEGRAM",
    "SecretsError",
    "assert_never_logged",
    "load_secrets",
    "secrets_path",
]
