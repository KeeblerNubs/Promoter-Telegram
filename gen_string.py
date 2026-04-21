import asyncio
import os
import subprocess
import sys
from pathlib import Path


def install_requirements() -> None:
    requirements = Path(__file__).with_name("requirements.txt")
    if not requirements.exists():
        raise SystemExit("❌ requirements.txt not found.")

    print("📦 Installing dependencies from requirements.txt...")
    subprocess.check_call(
        [sys.executable, "-m", "pip", "install", "--no-cache-dir", "-r", str(requirements)]
    )


def read_api_settings() -> tuple[int, str]:
    api_id = os.getenv("USER_API_ID")
    api_hash = os.getenv("USER_API_HASH")

    if not api_id:
        api_id = input("Enter API ID: ").strip()
    if not api_hash:
        api_hash = input("Enter API Hash: ").strip()

    return int(api_id), api_hash


async def generate_string_session() -> None:
    install_requirements()

    from telethon.sessions import StringSession
    from telethon.sync import TelegramClient

    api_id, api_hash = read_api_settings()
    async with TelegramClient(StringSession(), api_id, api_hash) as client:
        print("Generated string session:")
        print(client.session.save())


if __name__ == "__main__":
    asyncio.run(generate_string_session())
