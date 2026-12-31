#!/usr/bin/env python3
"""Entrypoint for the Telegram Auto-Forwarder & Scheduled Promo Bot (Windows & Linux safe)."""

from __future__ import annotations

import asyncio
import logging
import sys

from forwarder import __version__
from forwarder.config import ConfigError, load_config

try:
    from forwarder.main import InstanceLockError, SessionAuthError, run_app
except ModuleNotFoundError as exc:
    print(
        f"Missing dependency: {exc.name}\n"
        "Install dependencies with:\n"
        "  pip install -r requirements.txt\n"
        "Or on Windows simply run:\n"
        "  .\\start.bat",
        file=sys.stderr,
    )
    raise SystemExit(1) from exc


def _configure_utf8_console() -> None:
    """Prevent UnicodeEncodeError in Windows PowerShell cp1252 consoles."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _configure_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    logging.getLogger("telethon").setLevel(logging.WARNING)


def main() -> int:
    _configure_utf8_console()
    try:
        config = load_config()
    except ConfigError as exc:
        print(f"Configuration error:\n{exc}", file=sys.stderr)
        return 2

    _configure_logging(config.log_level)
    logging.getLogger(__name__).info(
        "Booting advanced_forwarder v%s (%d account(s) configured)",
        __version__,
        len(config.accounts),
    )

    try:
        asyncio.run(run_app(config))
    except InstanceLockError as exc:
        print(f"\nInstance lock error:\n{exc}", file=sys.stderr)
        return 4
    except SessionAuthError as exc:
        print(f"\nAuthentication error:\n{exc}", file=sys.stderr)
        return 3
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
