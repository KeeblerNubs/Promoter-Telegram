import asyncio
import os

from telethon.sessions import StringSession
from telethon.sync import TelegramClient


def read_api_settings():
    api_id = os.getenv("USER_API_ID")
    api_hash = os.getenv("USER_API_HASH")

    if not api_id:
        api_id = input("Enter API ID: ").strip()
    if not api_hash:
        api_hash = input("Enter API Hash: ").strip()

    return int(api_id), api_hash


async def generate_string_session():
    api_id, api_hash = read_api_settings()
    async with TelegramClient(StringSession(), api_id, api_hash) as client:
        print("Generated string session:")
        print(client.session.save())


if __name__ == "__main__":
    asyncio.run(generate_string_session())
