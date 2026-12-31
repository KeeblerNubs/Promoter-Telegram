# Telegram Auto-Forwarder & Scheduled Promo Bot (4-Account Edition)

Modular, production-grade Telegram Auto-Forwarder & Scheduled Promo Bot built with **Telethon (`>=1.40,<2.0`)**, **SQLite (WAL mode)**, and **asyncio** — designed for **Windows PowerShell** local execution as well as Docker/Linux hosts.

Combines the original **4-account + Admin Chat-Box + Telegram Folder** workflow with two selectable forwarding modes (**⚡ Instant Mode** and **⏰ Timed Mode**), **UTF-16 URL whitelist filtering**, and **per-account adaptive AIMD anti-ban rate limiting**.

---

## Forwarding Modes

Select directly from the main Admin Control Panel:

- **⚡ Instant Mode**: Does **not** store chat-box messages. Any message (or coalesced album) you type, paste, or forward to the bot is forwarded immediately across all 4 accounts to every enabled Target Folder and Target chat/topic.
- **⏰ Timed Mode**: Saves the **last `X` messages** received in the chat box in memory (RAM ring buffer, configurable `X` from `1` to `50`) and dispatches them across all 4 accounts on your configured **Time Frequency** (`30s`, `15m`, `2h`, `1h30m`, etc.) or on **▶️ Run Now**.

---

## End-to-End Pipeline

```text
                        ┌──────────────────────────────────────────────┐
                        │   Admin Control Bot (locked to ADMIN_ID)     │
                        │  • Select Mode: ⚡ Instant  |  ⏰ Timed      │
                        │  • Direct Chat-Box input (paste / forward)   │
                        │  • Album coalescing (~0.45s)                 │
                        │  • Button-first single-active-panel UI       │
                        └──────────────────────┬───────────────────────┘
                                               │
                 ┌─────────────────────────────┴─────────────────────────────┐
                 ▼                                                           ▼
   ┌───────────────────────────────┐                           ┌───────────────────────────────┐
   │  ⚡ INSTANT MODE              │                           │  ⏰ TIMED MODE                │
   │  • Does NOT store messages    │                           │  • Saves last X msgs in RAM   │
   │  • Forwards immediately to    │                           │    (user-configurable X 1..50)│
   │    all targets across 4 accts │                           │  • Sends every <Frequency>    │
   │  • Also mirrors Live Sources  │                           │    (30s / 15m / 2h / Run Now) │
   │    (Edit + 100-ID Delete sync)│                           │  • Awaits in-flight futures   │
   └───────────────┬───────────────┘                           └───────────────┬───────────────┘
                   └─────────────────────────────┬─────────────────────────────┘
                                                 ▼
                 ┌─────────────────────────────────────────────────────────────┐
                 │  UTF-16 Entity & Media Filter (forwarder/entities.py)       │
                 │  • Raw message.message + message.entities (parse_mode=None) │
                 │  • URL Whitelist filter (UTF-16 offset safe)                │
                 │  • Omits WebPage / Empty / Unsupported media                │
                 └───────────────────────────────┬─────────────────────────────┘
                                                 │
                 Resolve Targets: Enabled Telegram Folders + Explicit Chats/Topics
                                                 │
          ┌──────────────────┬───────────────────┼───────────────────┬──────────────────┐
          ▼                  ▼                   ▼                   ▼                  │
  ┌───────────────┐  ┌───────────────┐   ┌───────────────┐   ┌───────────────┐          │
  │  Account 1    │  │  Account 2    │   │  Account 3    │   │  Account 4    │          │
  │ Isolated AIMD │  │ Isolated AIMD │   │ Isolated AIMD │   │ Isolated AIMD │          │
  │ Dispatcher    │  │ Dispatcher    │   │ Dispatcher    │   │ Dispatcher    │          │
  └───────┬───────┘  └───────┬───────┘   └───────┬───────┘   └───────┬───────┘          │
          ▼                  ▼                   ▼                   ▼                  │
     Account 1          Account 2           Account 3           Account 4               │
    Folder/Chats       Folder/Chats        Folder/Chats        Folder/Chats             │
```

---

## Project Structure

```text
.
├── advanced_forwarder.py          # Windows & Linux entrypoint (UTF-8 console, fail-fast)
├── forwarder/
│   ├── __init__.py                # Package version (v1.5.1)
│   ├── config.py                  # Multi-account .env loader & human duration parser
│   ├── db.py                      # SQLite WAL persistence, v1->v5 migrations & caches
│   ├── entities.py                # UTF-16 entity rewriting, URL whitelist & media helpers
│   ├── progress.py                # Visual progress bar, confirmation & failure .log compiler
│   ├── rate_limiter.py            # Per-account AccountRuntime, AdaptiveRateController & ForwardDispatcher
│   ├── telegram_sync.py           # Multi-account dialog, forum topic & Telegram folder sync
│   ├── main.py                    # Supervised N-userbot + Admin Bot asyncio lifecycle
│   └── handlers/
│       ├── admin_bot.py           # Button-first Admin UI (Instant vs Timed mode selector)
│       ├── forwarder.py           # Multi-account Instant Forwarder, album & edit/delete sync
│       ├── timed_forwarder.py     # Timed Mode loop with Last-X in-memory buffer
│       └── auto_reply.py          # Cooldown-protected Auto-Promo reply handler
├── start.bat                      # One-click Windows launcher (auto-creates .venv & installs deps)
├── scripts/
│   ├── generate_session.py        # Interactive QR Code + Phone/2FA session generator
│   ├── generate_session.bat       # One-click Windows session generator launcher
│   └── start.ps1                  # Windows PowerShell launcher (auto-bootstraps .venv)
├── tests/                         # Offline unittest suite
├── Dockerfile                     # Python 3.12-slim image with /app/data volume
├── requirements.txt
└── .env.example
```

---

## Windows Quick Start (4 Accounts — No ExecutionPolicy Errors)

> **Important**: On Windows, PowerShell blocks `.ps1` scripts downloaded from GitHub by default (`ExecutionPolicy`). Use **`start.bat`** and **`scripts\generate_session.bat`** — they bypass PowerShell ExecutionPolicy automatically, create `.venv`, and install `requirements.txt` on first run.

1. **Generate a session string for each of your 4 Telegram accounts** (QR Code recommended):
   - Double-click `scripts\generate_session.bat` (or run `.\scripts\generate_session.bat` in PowerShell).
2. **Create `.env` and fill your credentials**:
   ```powershell
   Copy-Item .env.example .env
   notepad .env
   ```
   Fill `BOT_TOKEN`, `ADMIN_ID`, default `API_ID`/`API_HASH`, and `ACCOUNT_1_SESSION` through `ACCOUNT_4_SESSION`.
3. **Start the bot**:
   - Double-click **`start.bat`** or run in PowerShell from the project root folder:
   ```powershell
   .\start.bat
   ```
   *(If you prefer PowerShell `.ps1`, run: `powershell -ExecutionPolicy Bypass -File .\scripts\start.ps1` — it also auto-installs `.venv` and `requirements.txt` on first run.)*
4. **Configure in Telegram**:
   - Send `/start` to your Admin Bot (pins `🏠 Menu`).
   - Tap **🔍 1. Scan Chats & Topics** to scan all forum supergroups (with topics visibly listed), groups, channels, Telegram folders, and group slow-mode cooldowns across all 4 accounts.
   - Tap **✅ Select Targets (Checkmarks)** to toggle `✅`/`⬜` directly on individual forum topics, groups, channels, or folders.
   - Toggle **🟢 Master Switch: ON** and pick **⚡ Instant Mode** (forwards immediately, no storage) or **⏰ Timed Mode** (configure **Frequency** and **Keep Last X** in-memory messages).
   - **Full Media, Special Characters & Animated Emojis**: Photos, videos, GIFs, animated stickers (`.tgs`/`.webm`), voice notes, video notes, documents, polls, contacts, locations, dice, raw special characters, and Telegram Premium animated custom emojis (`MessageEntityCustomEmoji`) are preserved verbatim (`parse_mode = None`).
   - **Owner Slow-Mode Staggered Resends**: Group slow-mode cooldowns (up to `MAX_SLOWMODE_RETRY_SECONDS=3600s`) are detected/learned per chat and staggered asynchronously so slow-mode groups resend automatically without blocking ready groups or slashing global rate.

## Running Tests

```powershell
python -m unittest discover -s tests -v
```
