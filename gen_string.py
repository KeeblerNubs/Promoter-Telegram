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


def get_env_or_input(key: str, prompt: str) -> str:
    """Get value from env or prompt user. Reject empty input."""
    value = os.getenv(key)

    if value and value.strip():
        return value.strip()

    while True:
        value = input(prompt).strip()
        if value:
            return value
        print("⚠️ Value cannot be empty. Try again.")


def get_api_id() -> int:
    """Safely get API ID as int."""
    while True:
        raw = get_env_or_input("USER_API_ID", "Enter API ID: ")
        try:
            return int(raw)
        except ValueError:
            print(f"⚠️ '{raw}' is not a valid number. Try again.")


def get_api_hash() -> str:
    """Safely get API hash."""
    return get_env_or_input("USER_API_HASH", "Enter API Hash: ")


async def generate_string_session() -> None:
    install_requirements()

    from telethon.sessions import StringSession
    from telethon.sync import TelegramClient

    api_id = get_api_id()
    api_hash = get_api_hash()

    print("\n🔐 Starting Telegram login...")
    print("You may be asked for your phone number and a code.\n")

    async with TelegramClient(StringSession(), api_id, api_hash) as client:
        session_string = client.session.save()

        print("\n✅ Generated string session:\n")
        print(session_string)

        # Optional: auto-save to file
        with open("session.txt", "w") as f:
            f.write(session_string)

        print("\n💾 Saved to session.txt")


if __name__ == "__main__":
    try:
        asyncio.run(generate_string_session())
    except KeyboardInterrupt:
        print("\n❌ Cancelled by user.")