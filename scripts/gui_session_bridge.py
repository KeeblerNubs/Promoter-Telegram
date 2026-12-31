#!/usr/bin/env python3
"""Non-interactive session generator used by the desktop setup app.

Unlike scripts/generate_session.py (which reads from the console with getpass),
this bridge talks over plain stdin/stdout so a GUI can drive the login:

  stdout lines starting with "@@EVENT " carry JSON events for the GUI:
    {"type": "qr", "url": "..."}        show this login URL as a QR code
    {"type": "need_phone"}              send the phone number on stdin
    {"type": "need_code"}               send the login code on stdin
    {"type": "need_password"}           send the 2FA password on stdin
    {"type": "session", "value": "...", "user": "..."}   login finished
    {"type": "error", "message": "..."} login failed

  Other stdout lines are human-readable progress/log text.

Inputs:
  env  API_ID, API_HASH       Telegram API credentials for this account
  argv --method qr|phone      login method (default qr)

Each stdin input is one line of text. Never pass secrets on the command line.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession


def emit(event: dict) -> None:
    sys.stdout.write("@@EVENT " + json.dumps(event, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def log(message: str) -> None:
    sys.stdout.write(message + "\n")
    sys.stdout.flush()


async def read_line() -> str:
    loop = asyncio.get_running_loop()
    line = await loop.run_in_executor(None, sys.stdin.readline)
    if not line:
        raise RuntimeError("Input closed before login finished.")
    return line.strip()


async def login_qr(client: TelegramClient) -> None:
    qr_login = await client.qr_login()
    while True:
        emit({"type": "qr", "url": qr_login.url})
        log("Waiting up to 60s for the QR scan...")
        try:
            await qr_login.wait(timeout=60)
            return
        except asyncio.TimeoutError:
            log("QR code expired, generating a new one...")
            await qr_login.recreate()
        except SessionPasswordNeededError:
            emit({"type": "need_password"})
            password = await read_line()
            await client.sign_in(password=password)
            return


async def login_phone(client: TelegramClient) -> None:
    emit({"type": "need_phone"})
    phone = await read_line()
    await client.send_code_request(phone)
    emit({"type": "need_code"})
    code = await read_line()
    try:
        await client.sign_in(phone=phone, code=code)
    except SessionPasswordNeededError:
        emit({"type": "need_password"})
        password = await read_line()
        await client.sign_in(password=password)


async def run(method: str) -> int:
    api_id_raw = os.environ.get("API_ID", "").strip()
    api_hash = os.environ.get("API_HASH", "").strip()
    if not api_id_raw.isdigit() or int(api_id_raw) <= 0 or not api_hash:
        emit({"type": "error", "message": "API_ID and API_HASH are required."})
        return 1

    client = TelegramClient(StringSession(), int(api_id_raw), api_hash)
    await client.connect()
    try:
        if method == "phone":
            await login_phone(client)
        else:
            await login_qr(client)

        me = await client.get_me()
        if me is None:
            emit({"type": "error", "message": "Could not read the logged-in profile."})
            return 1
        if getattr(me, "bot", False):
            emit({
                "type": "error",
                "message": "That is a bot account. Log in with a human Telegram account.",
            })
            return 1

        display = getattr(me, "username", None) or getattr(me, "first_name", "user")
        emit({"type": "session", "value": client.session.save(), "user": display})
        return 0
    finally:
        await client.disconnect()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--method", choices=["qr", "phone"], default="qr")
    args = parser.parse_args()
    try:
        return asyncio.run(run(args.method))
    except Exception as exc:  # surface any Telethon error to the GUI as an event
        emit({"type": "error", "message": f"{type(exc).__name__}: {exc}"})
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
