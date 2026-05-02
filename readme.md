# Promoter Telegram Bot

Telegram broadcast bot powered by Telethon. It can send one promo message to all chats inside a Telegram folder, now with **Docker support** and **multi-account broadcasting**.

## Features

- Capture promo from direct chat with bot (`/start` flow)
- Load promo from Saved Messages
- Send promo to all chats in a selected folder
- Handles flood waits automatically
- Supports text + media
- Supports multiple Telegram user accounts in one run
- Auto-installs Python dependencies on startup via `run.py`

## Prerequisites

- Telegram API ID + API Hash from https://my.telegram.org
- Bot token from @BotFather
- Session string(s) for user account(s)

## Generate a Session String

```bash
python gen_string.py
```

`gen_string.py` auto-installs dependencies from `requirements.txt` before starting.

You can also prefill credentials with env vars:

```bash
export USER_API_ID="123456"
export USER_API_HASH="your_hash"
python gen_string.py
```

## Configuration

Copy `.env.example` to `.env` and fill values:

```bash
cp .env.example .env
```

### Option A: single account

Set:
- `BOT_TOKEN`
- `USER_API_ID`
- `USER_API_HASH`
- `USER_SESSION_STRING`

### Option B: multiple accounts

Set:
- `BOT_TOKEN`
- `USER_ACCOUNTS_JSON` as JSON array

Example:

```env
USER_ACCOUNTS_JSON=[{"name":"Main","api_id":111111,"api_hash":"hash1","session":"session1"},{"name":"Backup","api_id":222222,"api_hash":"hash2","session":"session2"}]
```

If `USER_ACCOUNTS_JSON` is present, single-account variables are ignored.

### Detailed example: adding more accounts

Use this workflow each time you add a new Telegram account.

1) Generate a session string for the new account:

```bash
python gen_string.py
```

2) Copy the generated string.

3) Add a new object to `USER_ACCOUNTS_JSON` in `.env`.

Example with 3 accounts:

```env
BOT_TOKEN=123456:ABCDEF
USER_ACCOUNTS_JSON=[
  {"name":"Main","api_id":111111,"api_hash":"hash_main","session":"session_main"},
  {"name":"Backup","api_id":222222,"api_hash":"hash_backup","session":"session_backup"},
  {"name":"NewAccount","api_id":333333,"api_hash":"hash_new","session":"session_new"}
]
```

4) Restart the bot so it reloads the updated account list:

```bash
docker compose down && docker compose up -d
```

5) Verify accounts loaded in logs:

```bash
docker compose logs -f
```

You should see each account initialize and connect. After that, `/send <folder>` will broadcast from all configured accounts.

## Run with Docker

```bash
docker compose up --build -d
```

> `run.py` performs a config preflight before booting. If required variables are missing, the container exits with a clear error and points to `.env.example`.

View logs:

```bash
docker compose logs -f
```

Stop:

```bash
docker compose down
```

## Run locally (without Docker)

```bash
python run.py  # auto-installs dependencies first
```

## Bot commands

- `/start` interactive flow
- `/setpromo` load latest Saved Messages promo
- `/testpromo` send current promo to Saved Messages
- `/send <folder>` send promo to the named folder across all configured accounts

## Notes

- Keep session strings private; they grant account access.
- Telegram rate limits still apply; the bot uses delays and flood wait retries.
- Folder names are matched exactly (case-insensitive).
