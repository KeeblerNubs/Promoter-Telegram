"""Configuration loading, multi-account parsing, strict validation, and duration helpers."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

try:
    from dotenv import load_dotenv
except ImportError:
    def load_dotenv(dotenv_path: Path | str | None = None, override: bool = False) -> bool:
        """Stdlib fallback .env loader when python-dotenv is not installed."""
        target = Path(dotenv_path) if dotenv_path else Path.cwd() / ".env"
        if not target.exists():
            return False
        for raw_line in target.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if not key:
                continue
            value = value.strip().strip('"').strip("'")
            if override or key not in os.environ:
                os.environ[key] = value
        return True

MIN_INTERVAL_SECONDS = 10
MAX_INTERVAL_SECONDS = 30 * 24 * 3600  # 30 days

_DURATION_TOKEN_RE = re.compile(r"(\d+)\s*([smhd])", re.IGNORECASE)
_UNIT_SECONDS = {
    "s": 1,
    "m": 60,
    "h": 3600,
    "d": 86400,
}


class ConfigError(ValueError):
    """Raised when required environment configuration is missing or invalid."""


def parse_duration(raw: str | int) -> int:
    """Parse human durations such as '30s', '15m', '2h', '1h30m', or bare seconds."""
    if isinstance(raw, int) and not isinstance(raw, bool):
        seconds = raw
    else:
        text = str(raw).strip()
        if not text:
            raise ValueError("Duration cannot be empty.")

        if text.isdigit():
            seconds = int(text)
        else:
            compact = re.sub(r"\s+", "", text)
            pos = 0
            total = 0
            for match in _DURATION_TOKEN_RE.finditer(compact):
                if match.start() != pos:
                    raise ValueError(
                        f"Invalid duration '{raw}'. Use formats like 30s, 15m, 2h, 1h30m."
                    )
                amount = int(match.group(1))
                unit = match.group(2).lower()
                total += amount * _UNIT_SECONDS[unit]
                pos = match.end()
            if pos != len(compact) or total <= 0:
                raise ValueError(
                    f"Invalid duration '{raw}'. Use formats like 30s, 15m, 2h, 1h30m."
                )
            seconds = total

    if seconds < MIN_INTERVAL_SECONDS:
        raise ValueError(
            f"Duration must be at least {MIN_INTERVAL_SECONDS}s (got {seconds}s)."
        )
    if seconds > MAX_INTERVAL_SECONDS:
        raise ValueError(
            f"Duration cannot exceed {MAX_INTERVAL_SECONDS}s (30d) (got {seconds}s)."
        )
    return seconds


def format_duration(seconds: int) -> str:
    """Render a non-negative duration in seconds into a concise human string."""
    remaining = max(0, int(seconds))
    if remaining == 0:
        return "0s"

    parts: list[str] = []
    for unit, unit_seconds in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        if remaining >= unit_seconds:
            count, remaining = divmod(remaining, unit_seconds)
            parts.append(f"{count}{unit}")
    return " ".join(parts)


@dataclass(frozen=True)
class AccountConfig:
    """Configuration for a single personal Telegram userbot account."""

    key: str
    name: str
    api_id: int
    api_hash: str
    session: str


@dataclass(frozen=True)
class Config:
    """Immutable runtime configuration for the Admin Bot + 1..N Userbot accounts."""

    api_id: int
    api_hash: str
    user_session: str
    bot_token: str
    admin_id: int
    accounts: tuple[AccountConfig, ...] = ()
    db_path: Path = Path("data/forwarder.db")
    bot_session_path: Path = Path("data/bot_session")
    album_coalesce_seconds: float = 0.45
    loop_ring_size: int = 5000
    global_send_rate: float = 1.0
    global_send_burst: int = 2
    dispatch_concurrency: int = 3
    per_chat_min_interval: float = 1.5
    max_sends_per_minute: int = 30
    send_jitter_min: float = 0.15
    send_jitter_max: float = 0.45
    max_flood_retry_seconds: int = 60
    max_flood_retries: int = 2
    max_slowmode_retry_seconds: int = 3600
    max_slowmode_retries: int = 3
    peer_flood_pause_seconds: int = 900
    default_schedule_interval_seconds: int = 900
    auto_reply_cooldown_seconds: int = 300
    log_level: str = "INFO"


def _get_first(env: Mapping[str, str], *keys: str, default: str = "") -> str:
    for key in keys:
        value = env.get(key)
        if value is not None and value.strip():
            return value.strip()
    return default


def _parse_int_field(
    raw: str, name: str, errors: list[str], *, positive: bool = True
) -> int:
    if not raw:
        errors.append(f"- {name} is required.")
        return 0
    try:
        value = int(raw)
    except ValueError:
        errors.append(f"- {name} must be an integer (got {raw!r}).")
        return 0
    if positive and value <= 0:
        errors.append(f"- {name} must be a positive integer (got {value}).")
        return 0
    if not positive and value < 0:
        errors.append(f"- {name} must be >= 0 (got {value}).")
        return 0
    return value


def _parse_float_field(
    raw: str, name: str, default: float, errors: list[str], *, minimum: float = 0.0
) -> float:
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        errors.append(f"- {name} must be a number (got {raw!r}).")
        return default
    if value < minimum:
        errors.append(f"- {name} must be >= {minimum} (got {value}).")
        return default
    return value


def _slugify_account_key(name: str, index: int) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
    return f"acc_{index}_{cleaned}" if cleaned else f"acc_{index}"


def _load_accounts(source_env: Mapping[str, str], errors: list[str]) -> list[AccountConfig]:
    """Load 1..N user accounts from USER_ACCOUNTS_JSON, ACCOUNT_n_*, or single-account vars."""
    default_api_id_raw = _get_first(source_env, "API_ID", "USER_API_ID")
    default_api_hash = _get_first(source_env, "API_HASH", "USER_API_HASH")

    accounts_json = _get_first(source_env, "USER_ACCOUNTS_JSON")
    if accounts_json:
        try:
            parsed = json.loads(accounts_json)
        except json.JSONDecodeError as exc:
            errors.append(f"- USER_ACCOUNTS_JSON is invalid JSON: {exc}")
            return []
        if not isinstance(parsed, list) or not parsed:
            errors.append("- USER_ACCOUNTS_JSON must be a non-empty JSON list.")
            return []

        accounts: list[AccountConfig] = []
        for idx, entry in enumerate(parsed, start=1):
            if not isinstance(entry, dict):
                errors.append(f"- USER_ACCOUNTS_JSON[{idx - 1}] must be an object.")
                continue
            name = str(entry.get("name") or f"Account {idx}").strip()
            raw_id = str(entry.get("api_id") or default_api_id_raw).strip()
            api_id = _parse_int_field(raw_id, f"USER_ACCOUNTS_JSON[{idx - 1}].api_id", errors)
            api_hash = str(entry.get("api_hash") or default_api_hash).strip()
            session = str(entry.get("session") or "").strip()
            if not api_hash:
                errors.append(f"- USER_ACCOUNTS_JSON[{idx - 1}].api_hash is required.")
            if not session:
                errors.append(
                    f"- USER_ACCOUNTS_JSON[{idx - 1}].session is required "
                    "(generate with: python scripts/generate_session.py)."
                )
            if api_id and api_hash and session:
                accounts.append(
                    AccountConfig(
                        key=str(entry.get("key") or _slugify_account_key(name, idx)),
                        name=name,
                        api_id=api_id,
                        api_hash=api_hash,
                        session=session,
                    )
                )
        return accounts

    # Numbered ACCOUNT_1_*, ACCOUNT_2_*, ... (supports 4+ accounts cleanly in .env).
    numbered: list[AccountConfig] = []
    idx = 1
    while any(
        _get_first(source_env, f"ACCOUNT_{idx}_{field}")
        for field in ("NAME", "API_ID", "API_HASH", "SESSION")
    ):
        name = _get_first(source_env, f"ACCOUNT_{idx}_NAME", default=f"Account {idx}")
        api_id_raw = _get_first(source_env, f"ACCOUNT_{idx}_API_ID", default=default_api_id_raw)
        api_id = _parse_int_field(api_id_raw, f"ACCOUNT_{idx}_API_ID", errors)
        api_hash = _get_first(source_env, f"ACCOUNT_{idx}_API_HASH", default=default_api_hash)
        session = _get_first(source_env, f"ACCOUNT_{idx}_SESSION")
        if not api_hash:
            errors.append(f"- ACCOUNT_{idx}_API_HASH (or API_HASH) is required.")
        if not session:
            errors.append(
                f"- ACCOUNT_{idx}_SESSION is required "
                "(generate with: python scripts/generate_session.py)."
            )
        if api_id and api_hash and session:
            numbered.append(
                AccountConfig(
                    key=_slugify_account_key(name, idx),
                    name=name,
                    api_id=api_id,
                    api_hash=api_hash,
                    session=session,
                )
            )
        idx += 1

    if numbered:
        return numbered

    # Single-account fallback (API_ID / API_HASH / USER_SESSION or legacy USER_* names).
    api_id = _parse_int_field(default_api_id_raw, "API_ID", errors)
    if not default_api_hash:
        errors.append("- API_HASH is required (from https://my.telegram.org).")
    user_session = _get_first(source_env, "USER_SESSION", "USER_SESSION_STRING")
    if not user_session:
        errors.append(
            "- USER_SESSION (or ACCOUNT_1_SESSION..ACCOUNT_4_SESSION) is required. "
            "Generate locally with:\n    python scripts/generate_session.py"
        )
    if api_id and default_api_hash and user_session:
        acc_name = _get_first(source_env, "USER_ACCOUNT_NAME", default="Main")
        return [
            AccountConfig(
                key="acc_1_main",
                name=acc_name,
                api_id=api_id,
                api_hash=default_api_hash,
                session=user_session,
            )
        ]
    return []


def load_config(
    env: Mapping[str, str] | None = None,
    *,
    load_dotenv_file: bool = True,
    dotenv_path: Path | None = None,
) -> Config:
    """Load and strictly validate environment configuration (fail-fast, never interactive)."""
    if env is None:
        if load_dotenv_file:
            load_dotenv(dotenv_path=dotenv_path, override=False)
        source_env: Mapping[str, str] = os.environ
    else:
        source_env = env

    errors: list[str] = []

    accounts = _load_accounts(source_env, errors)

    bot_token = _get_first(source_env, "BOT_TOKEN")
    if not bot_token or ":" not in bot_token:
        errors.append("- BOT_TOKEN is required (format: <bot_id>:<secret> from @BotFather).")

    admin_id = _parse_int_field(
        _get_first(source_env, "ADMIN_ID"),
        "ADMIN_ID",
        errors,
    )

    # Bot API credentials default to explicit BOT_API_*, then API_*, then Account 1.
    bot_api_id_raw = _get_first(source_env, "BOT_API_ID", "API_ID", "USER_API_ID")
    if bot_api_id_raw:
        bot_api_id = _parse_int_field(bot_api_id_raw, "BOT_API_ID", errors)
    elif accounts:
        bot_api_id = accounts[0].api_id
    else:
        bot_api_id = 0

    bot_api_hash = _get_first(source_env, "BOT_API_HASH", "API_HASH", "USER_API_HASH")
    if not bot_api_hash and accounts:
        bot_api_hash = accounts[0].api_hash

    db_path = Path(_get_first(source_env, "DB_PATH", default="data/forwarder.db"))
    bot_session_path = Path(
        _get_first(source_env, "BOT_SESSION_PATH", default="data/bot_session")
    )

    album_coalesce_seconds = _parse_float_field(
        _get_first(source_env, "ALBUM_COALESCE_SECONDS"),
        "ALBUM_COALESCE_SECONDS",
        0.45,
        errors,
        minimum=0.05,
    )
    global_send_rate = _parse_float_field(
        _get_first(source_env, "GLOBAL_SEND_RATE"),
        "GLOBAL_SEND_RATE",
        1.0,
        errors,
        minimum=0.25,
    )
    per_chat_min_interval = _parse_float_field(
        _get_first(source_env, "PER_CHAT_MIN_INTERVAL"),
        "PER_CHAT_MIN_INTERVAL",
        1.5,
        errors,
        minimum=0.0,
    )
    send_jitter_min = _parse_float_field(
        _get_first(source_env, "SEND_JITTER_MIN"),
        "SEND_JITTER_MIN",
        0.15,
        errors,
        minimum=0.0,
    )
    send_jitter_max = _parse_float_field(
        _get_first(source_env, "SEND_JITTER_MAX"),
        "SEND_JITTER_MAX",
        0.45,
        errors,
        minimum=0.0,
    )
    if send_jitter_max < send_jitter_min:
        errors.append("- SEND_JITTER_MAX must be >= SEND_JITTER_MIN.")

    loop_ring_size = _parse_int_field(
        _get_first(source_env, "LOOP_RING_SIZE", default="5000"),
        "LOOP_RING_SIZE",
        errors,
    )
    global_send_burst = _parse_int_field(
        _get_first(source_env, "GLOBAL_SEND_BURST", default="2"),
        "GLOBAL_SEND_BURST",
        errors,
    )
    dispatch_concurrency = _parse_int_field(
        _get_first(source_env, "DISPATCH_CONCURRENCY", default="3"),
        "DISPATCH_CONCURRENCY",
        errors,
    )
    max_sends_per_minute = _parse_int_field(
        _get_first(source_env, "MAX_SENDS_PER_MINUTE", default="30"),
        "MAX_SENDS_PER_MINUTE",
        errors,
        positive=False,
    )
    max_flood_retry_seconds = _parse_int_field(
        _get_first(source_env, "MAX_FLOOD_RETRY_SECONDS", default="60"),
        "MAX_FLOOD_RETRY_SECONDS",
        errors,
        positive=False,
    )
    max_flood_retries = _parse_int_field(
        _get_first(source_env, "MAX_FLOOD_RETRIES", default="2"),
        "MAX_FLOOD_RETRIES",
        errors,
        positive=False,
    )
    max_slowmode_retry_seconds = _parse_int_field(
        _get_first(source_env, "MAX_SLOWMODE_RETRY_SECONDS", default="3600"),
        "MAX_SLOWMODE_RETRY_SECONDS",
        errors,
        positive=False,
    )
    max_slowmode_retries = _parse_int_field(
        _get_first(source_env, "MAX_SLOWMODE_RETRIES", default="3"),
        "MAX_SLOWMODE_RETRIES",
        errors,
        positive=False,
    )
    peer_flood_pause_seconds = _parse_int_field(
        _get_first(source_env, "PEER_FLOOD_PAUSE_SECONDS", default="900"),
        "PEER_FLOOD_PAUSE_SECONDS",
        errors,
    )
    auto_reply_cooldown_seconds = _parse_int_field(
        _get_first(source_env, "AUTO_REPLY_COOLDOWN_SECONDS", default="300"),
        "AUTO_REPLY_COOLDOWN_SECONDS",
        errors,
        positive=False,
    )

    interval_raw = _get_first(source_env, "SCHEDULE_INTERVAL", default="15m")
    try:
        default_schedule_interval_seconds = parse_duration(interval_raw)
    except ValueError as exc:
        errors.append(f"- SCHEDULE_INTERVAL: {exc}")
        default_schedule_interval_seconds = 900

    log_level = _get_first(source_env, "LOG_LEVEL", default="INFO").upper()

    if errors:
        raise ConfigError(
            "Invalid or incomplete configuration (non-interactive fail-fast):\n"
            + "\n".join(errors)
        )

    return Config(
        api_id=bot_api_id,
        api_hash=bot_api_hash,
        user_session=accounts[0].session,
        bot_token=bot_token,
        admin_id=admin_id,
        accounts=tuple(accounts),
        db_path=db_path,
        bot_session_path=bot_session_path,
        album_coalesce_seconds=album_coalesce_seconds,
        loop_ring_size=loop_ring_size,
        global_send_rate=global_send_rate,
        global_send_burst=global_send_burst,
        dispatch_concurrency=dispatch_concurrency,
        per_chat_min_interval=per_chat_min_interval,
        max_sends_per_minute=max_sends_per_minute,
        send_jitter_min=send_jitter_min,
        send_jitter_max=send_jitter_max,
        max_flood_retry_seconds=max_flood_retry_seconds,
        max_flood_retries=max_flood_retries,
        max_slowmode_retry_seconds=max_slowmode_retry_seconds,
        max_slowmode_retries=max_slowmode_retries,
        peer_flood_pause_seconds=peer_flood_pause_seconds,
        default_schedule_interval_seconds=default_schedule_interval_seconds,
        auto_reply_cooldown_seconds=auto_reply_cooldown_seconds,
        log_level=log_level,
    )
