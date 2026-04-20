#gen_string.py

from telethon.sync import TelegramClient
from telethon.sessions import StringSession
import asyncio

# Replace with your own API ID and API Hash
api_id = 9882137 
api_hash = 'b7f5dc165954a8419bc346a42e4997cf'

async def generate_string_session():
    # The first parameter to TelegramClient is the session.
    # Passing StringSession() (without an argument) will prompt for login details.
    async with TelegramClient(StringSession(), api_id, api_hash) as client:
        print("Generated string session:")
        # Save the session to a string and print it
        print(client.session.save())

if __name__ == '__main__':
    # Telethon requires an asyncio loop to run
    asyncio.run(generate_string_session())
