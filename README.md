# Promoter Telegram Bot

Telegram broadcast bot powered by Telethon. It can send one promo message to all chats inside a Telegram folder, with **multi-account broadcasting** (run as many Telegram user accounts as you like in one process).

## Features

- Capture promo from direct chat with bot (`/start` flow)
- Load promo from Saved Messages
- Send promo to all chats in a selected folder
- Handles flood waits automatically
- Supports text + media
- Supports any number of Telegram user accounts in one run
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

### Option B: multiple accounts (recommended for more than one)

Add one numbered block per account. Each variable sits on its own line, so it works directly in `.env`:

```env
BOT_TOKEN=123456:ABCDEF

ACCOUNT_1_NAME=Main
ACCOUNT_1_API_ID=111111
ACCOUNT_1_API_HASH=hash_main
ACCOUNT_1_SESSION=session_main

ACCOUNT_2_NAME=Backup
ACCOUNT_2_API_ID=222222
ACCOUNT_2_API_HASH=hash_backup
ACCOUNT_2_SESSION=session_backup

ACCOUNT_3_NAME=NewAccount
ACCOUNT_3_API_ID=333333
ACCOUNT_3_API_HASH=hash_new
ACCOUNT_3_SESSION=session_new
```

Numbering must be consecutive (`ACCOUNT_1_`, `ACCOUNT_2_`, ...). `ACCOUNT_n_NAME` is optional.

Alternative: a single-line JSON list in `USER_ACCOUNTS_JSON` (it must stay on one line). If set, it overrides the `ACCOUNT_n_*` blocks.

```env
USER_ACCOUNTS_JSON=[{"name":"Main","api_id":111111,"api_hash":"hash1","session":"session1"},{"name":"Backup","api_id":222222,"api_hash":"hash2","session":"session2"}]
```

### Adding another account

1) Generate a session string for the new account:

```bash
python gen_string.py
```

2) Copy the generated string.

3) Add the next numbered block (e.g. `ACCOUNT_4_*`) to `.env`.

4) Restart the bot (see below). Each account is logged in on startup, and `/send <folder>` broadcasts from all of them.

## Run the bot

```bash
python run.py  # installs requirements.txt, then starts promoter.py
```

Keep it running in the background with your process manager of choice (systemd, screen, tmux, etc.). Startup prints each account name as it connects.

## Bot commands

- `/start` interactive flow
- `/setpromo` load latest Saved Messages promo
- `/testpromo` send current promo to Saved Messages
- `/send <folder>` send promo to the named folder across all configured accounts

## Notes

- Keep session strings private; they grant account access. Never commit `.env`.
- Telegram rate limits still apply; the bot uses delays and flood wait retries.
- Folder names are matched exactly (case-insensitive).
