#!/usr/bin/env python3
"""Interactive local Telethon StringSession generator (QR Code + Phone/Code/2FA).

Windows PowerShell & macOS/Linux compatible. Verifies the resulting session belongs
to a human user account (not a bot). Run once per account (e.g. Account 1..4).
"""

from __future__ import annotations

import asyncio
import getpass
import os
import sys

try:
    from dotenv import load_dotenv
except ImportError:
    def load_dotenv(*_args: object, **_kwargs: object) -> bool:
        return False

try:
    from telethon import TelegramClient
    from telethon.errors import SessionPasswordNeededError
    from telethon.sessions import StringSession
except ModuleNotFoundError as exc:
    print(
        f"Missing dependency: {exc.name}\n"
        "Install dependencies first with:\n"
        "  pip install -r requirements.txt\n"
        "Or on Windows run:\n"
        "  scripts\\generate_session.bat",
        file=sys.stderr,
    )
    raise SystemExit(1) from exc


def _configure_utf8_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _prompt_non_empty(label: str, env_keys: tuple[str, ...] = ()) -> str:
    for key in env_keys:
        val = os.getenv(key, "").strip()
        if val:
            return val
    while True:
        val = input(label).strip()
        if val:
            return val
        print("Value cannot be empty. Please try again.")


def _prompt_api_id() -> int:
    while True:
        raw = _prompt_non_empty("Enter Telegram API_ID: ", ("API_ID", "USER_API_ID"))
        try:
            api_id = int(raw)
            if api_id > 0:
                return api_id
        except ValueError:
            pass
        print(f"Invalid API_ID {raw!r}. Must be a positive integer.")


def _render_qr_terminal(url: str) -> None:
    try:
        import qrcode  # type: ignore[import-untyped]

        qr = qrcode.QRCode(border=1)
        qr.add_data(url)
        qr.make(fit=True)
        print("\nScan this QR code in Telegram (Settings -> Devices -> Link Desktop Device):\n")
        qr.print_ascii(invert=True)
        print(f"\nFallback login URL: {url}\n")
    except ImportError:
        print(
            "\nInstall 'qrcode' (`pip install qrcode`) to render an ASCII QR code in terminal.\n"
            f"Or open this Telegram login URL:\n  {url}\n"
        )


async def _login_via_qr(client: TelegramClient) -> None:
    qr_login = await client.qr_login()
    while True:
        _render_qr_terminal(qr_login.url)
        print("Waiting up to 60s for QR scan...")
        try:
            await qr_login.wait(timeout=60)
            return
        except asyncio.TimeoutError:
            print("QR token expired. Generating a fresh QR code...")
            await qr_login.recreate()
        except SessionPasswordNeededError:
            password = getpass.getpass("2FA Cloud Password: ")
            await client.sign_in(password=password)
            return


async def _login_via_phone(client: TelegramClient) -> None:
    phone = _prompt_non_empty("Enter phone number (international format, e.g. +15551234567): ")
    await client.send_code_request(phone)
    code = _prompt_non_empty("Enter login code received in Telegram/SMS: ")
    try:
        await client.sign_in(phone=phone, code=code)
    except SessionPasswordNeededError:
        password = getpass.getpass("2FA Cloud Password: ")
        await client.sign_in(password=password)


async def generate_session() -> int:
    _configure_utf8_console()
    load_dotenv(override=False)
    api_id = _prompt_api_id()
    api_hash = _prompt_non_empty("Enter Telegram API_HASH: ", ("API_HASH", "USER_API_HASH"))

    print("\nChoose login method:")
    print("  1) QR Code login (recommended — bypasses SMS delivery issues)")
    print("  2) Phone number + verification code + 2FA")
    choice = input("Select [1/2] (default 1): ").strip() or "1"

    client = TelegramClient(StringSession(), api_id, api_hash)
    await client.connect()
    try:
        if choice == "2":
            await _login_via_phone(client)
        else:
            await _login_via_qr(client)

        me = await client.get_me()
        if me is None:
            print("ERROR: Could not fetch authenticated profile.", file=sys.stderr)
            return 1
        if getattr(me, "bot", False):
            print(
                "ERROR: Authenticated session belongs to a bot account. "
                "Session must belong to a human Telegram user account.",
                file=sys.stderr,
            )
            return 1

        session_str = client.session.save()
        display = getattr(me, "username", None) or getattr(me, "first_name", "user")
        print(f"\nVerified human user account: {display} (id={me.id})")
        print("\nPaste into your .env (as ACCOUNT_n_SESSION or USER_SESSION):\n")
        print(session_str)
        print()
        return 0
    finally:
        await client.disconnect()


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(generate_session()))
    except KeyboardInterrupt:
        print("\nCancelled.")
        raise SystemExit(130)
