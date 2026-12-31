import asyncio
import json
import os
import random
from dataclasses import dataclass
from typing import Dict, List, Optional

from telethon import TelegramClient, events, utils
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession
from telethon.tl.custom import Button
from telethon.tl.functions.messages import (
    GetDialogFiltersRequest,
    SendMediaRequest,
    SendMessageRequest,
)
from telethon.tl.types import MessageEntityCustomEmoji, MessageMediaWebPage


@dataclass
class AccountClient:
    name: str
    client: TelegramClient


def safe_title(title):
    return getattr(title, "text", str(title))


def rand_id():
    return random.getrandbits(63)


def create_spinner_animation(step=0):
    spinners = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
    return spinners[step % len(spinners)]


def parse_int(value, field_name: str) -> int:
    raw = str(value).strip() if value is not None else ""
    if not raw:
        return 0
    try:
        return int(raw)
    except ValueError as exc:
        raise SystemExit(f"❌ {field_name} must be an integer, got: {value!r}") from exc


def load_numbered_accounts() -> List[dict]:
    """Read ACCOUNT_1_*, ACCOUNT_2_*, ... one variable per line (works in .env)."""
    accounts: List[dict] = []
    idx = 1
    while any(os.getenv(f"ACCOUNT_{idx}_{field}", "").strip() for field in ("API_ID", "API_HASH", "SESSION")):
        name = os.getenv(f"ACCOUNT_{idx}_NAME", "").strip() or f"Account {idx}"
        api_id = parse_int(os.getenv(f"ACCOUNT_{idx}_API_ID", "0"), f"ACCOUNT_{idx}_API_ID")
        api_hash = os.getenv(f"ACCOUNT_{idx}_API_HASH", "").strip()
        session = os.getenv(f"ACCOUNT_{idx}_SESSION", "").strip()
        if not api_id or not api_hash or not session:
            raise SystemExit(
                f"❌ Account '{name}' (ACCOUNT_{idx}_*) must set API_ID, API_HASH, and SESSION."
            )
        accounts.append({"name": name, "api_id": api_id, "api_hash": api_hash, "session": session})
        idx += 1
    return accounts


def load_accounts() -> List[dict]:
    accounts_json = os.getenv("USER_ACCOUNTS_JSON", "").strip()

    numbered = load_numbered_accounts()
    if numbered and not accounts_json:
        return numbered

    if accounts_json:
        try:
            parsed = json.loads(accounts_json)
        except json.JSONDecodeError as exc:
            raise SystemExit(f"❌ USER_ACCOUNTS_JSON is invalid JSON: {exc}")
        if not isinstance(parsed, list) or not parsed:
            raise SystemExit("❌ USER_ACCOUNTS_JSON must be a non-empty list.")

        normalized = []
        for idx, acc in enumerate(parsed, start=1):
            name = acc.get("name") or f"Account {idx}"
            api_id = parse_int(acc.get("api_id", 0), f"USER_ACCOUNTS_JSON[{idx - 1}].api_id")
            api_hash = acc.get("api_hash", "")
            session = acc.get("session", "")
            if not api_id or not api_hash or not session:
                raise SystemExit(
                    f"❌ Account '{name}' must include api_id, api_hash, and session."
                )
            normalized.append(
                {
                    "name": name,
                    "api_id": api_id,
                    "api_hash": api_hash,
                    "session": session,
                }
            )
        return normalized

    user_api_id = parse_int(os.getenv("USER_API_ID", "0"), "USER_API_ID")
    user_api_hash = os.getenv("USER_API_HASH", "")
    user_session_string = os.getenv("USER_SESSION_STRING", "")
    if user_api_id and user_api_hash and user_session_string:
        return [
            {
                "name": os.getenv("USER_ACCOUNT_NAME", "Default Account"),
                "api_id": user_api_id,
                "api_hash": user_api_hash,
                "session": user_session_string,
            }
        ]

    raise SystemExit(
        "❌ Missing account config. Set USER_ACCOUNTS_JSON or USER_API_ID/USER_API_HASH/USER_SESSION_STRING."
    )


def build_user_clients(configs: List[dict]) -> List[AccountClient]:
    clients: List[AccountClient] = []
    for index, cfg in enumerate(configs, start=1):
        session = StringSession(cfg["session"])
        client = TelegramClient(session, cfg["api_id"], cfg["api_hash"])
        clients.append(AccountClient(name=cfg.get("name", f"Account {index}"), client=client))
    return clients


ACCOUNT_CONFIGS = load_accounts()
USER_ACCOUNTS = build_user_clients(ACCOUNT_CONFIGS)
PRIMARY_USER = USER_ACCOUNTS[0].client

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
if not BOT_TOKEN:
    raise SystemExit("❌ Missing BOT_TOKEN.")

bot_api_id_raw = os.getenv("BOT_API_ID")
BOT_API_ID = parse_int(
    bot_api_id_raw if bot_api_id_raw and bot_api_id_raw.strip() else ACCOUNT_CONFIGS[0]["api_id"],
    "BOT_API_ID",
)
bot_api_hash_raw = os.getenv("BOT_API_HASH")
BOT_API_HASH = (
    bot_api_hash_raw.strip()
    if bot_api_hash_raw and bot_api_hash_raw.strip()
    else ACCOUNT_CONFIGS[0]["api_hash"]
)
if not BOT_API_ID or not BOT_API_HASH:
    raise SystemExit("❌ Missing BOT_API_ID/BOT_API_HASH.")

bot = TelegramClient("bot_session", BOT_API_ID, BOT_API_HASH)

promo_msg = None
awaiting_promo_input: Dict[int, bool] = {}


async def get_folder_peer_ids(user_client: TelegramClient, folder_name: str):
    result = await user_client(GetDialogFiltersRequest())
    target = next(
        (
            f
            for f in result.filters
            if hasattr(f, "title") and safe_title(f.title).lower() == folder_name.lower()
        ),
        None,
    )
    if not target or not hasattr(target, "include_peers"):
        return set()
    return {utils.get_peer_id(p) for p in target.include_peers if p}


async def get_dialogs_in_folder(user_client: TelegramClient, folder_name: str):
    peer_ids = await get_folder_peer_ids(user_client, folder_name)
    if not peer_ids:
        return []
    matched = []
    async for dialog in user_client.iter_dialogs():
        try:
            dialog_id = utils.get_peer_id(dialog.input_entity)
        except Exception:
            dialog_id = dialog.id
        if dialog_id in peer_ids:
            matched.append(dialog)
    return matched


async def send_promo_to_chat(user_client: TelegramClient, chat_id, source_msg):
    peer = await user_client.get_input_entity(chat_id)
    text = source_msg.raw_text or ""
    entities = source_msg.entities or []
    media = source_msg.media

    if media and not isinstance(media, MessageMediaWebPage):
        try:
            await user_client(
                SendMediaRequest(
                    peer=peer,
                    media=utils.get_input_media(media),
                    message=text,
                    entities=entities,
                    random_id=rand_id(),
                )
            )
            return True, None
        except Exception as exc:
            print(
                f"Media send failed for {chat_id} ({type(exc).__name__}: {exc}), falling back to text-only."
            )

    await user_client(
        SendMessageRequest(
            peer=peer,
            message=text,
            entities=entities,
            random_id=rand_id(),
            no_webpage=False,
        )
    )
    return True, None


async def capture_promo_from_saved():
    msgs = await PRIMARY_USER.get_messages("me", limit=1)
    return msgs[0] if msgs else None


async def save_incoming_promo_to_primary(incoming_msg):
    text = incoming_msg.raw_text or ""
    entities = incoming_msg.entities or []
    media = incoming_msg.media

    if media and not isinstance(media, MessageMediaWebPage):
        file_bytes = await bot.download_media(incoming_msg, file=bytes)
        if file_bytes:
            await PRIMARY_USER.send_file(
                "me",
                file=file_bytes,
                caption=text,
                formatting_entities=entities,
            )
            return

    await PRIMARY_USER.send_message("me", text, formatting_entities=entities, link_preview=True)


def get_start_keyboard():
    return [
        [Button.inline("✨ New Promo", b"new_promo")],
        [Button.inline("🔄 Use Last Saved Promo", b"use_last")],
    ]


def get_action_keyboard():
    return [
        [Button.inline("📤 Choose Folder and Send", b"choose_folder")],
        [Button.inline("🔄 Start Over", b"start_over")],
    ]


def get_folder_selection_keyboard(folders):
    buttons = [[Button.inline(f"📁 {folder}", f"folder_{folder}".encode())] for folder in folders]
    buttons.append([Button.inline("❌ Cancel", b"cancel")])
    return buttons


@bot.on(events.NewMessage(pattern="/start"))
async def cmd_start(e):
    global promo_msg
    promo_msg = None
    await e.reply(
        "🎬 **PromoCourier operational.**\nHow can I help you?",
        buttons=get_start_keyboard(),
    )


@bot.on(events.CallbackQuery)
async def callback_handler(e):
    global promo_msg

    data = e.data.decode() if isinstance(e.data, bytes) else str(e.data)

    if data in {"cancel", "start_over"}:
        promo_msg = None
        awaiting_promo_input.pop(e.sender_id, None)
        await e.edit(
            "🎬 **PromoCourier operational.**\nHow can I help you?",
            buttons=get_start_keyboard(),
        )
        return

    if data == "new_promo":
        awaiting_promo_input[e.sender_id] = True
        await e.edit(
            "✨ **New Promo**\n\n"
            "Send your promo message now — type it, paste it, or forward it here.\n"
            "I'll capture it and save it automatically.",
            buttons=[[Button.inline("❌ Cancel", b"cancel")]],
        )
        return

    if data == "use_last":
        promo_msg = await capture_promo_from_saved()
        if not promo_msg:
            await e.edit(
                "❌ **Saved Messages is empty.**\n\nForward a promo there first, then tap the button again.",
                buttons=[
                    [
                        Button.inline("📥 Try Again", b"use_last"),
                        Button.inline("❌ Cancel", b"cancel"),
                    ]
                ],
            )
            return
        custom = sum(
            1 for ent in (promo_msg.entities or []) if isinstance(ent, MessageEntityCustomEmoji)
        )
        await e.edit(
            f"✅ **Promo loaded!**\n\n🎨 Premium entities: {custom}\n\nWhat would you like to do?",
            buttons=get_action_keyboard(),
        )
        return

    if data == "choose_folder":
        await e.answer("📁 Getting folders...", alert=False)
        result = await PRIMARY_USER(GetDialogFiltersRequest())
        folders = [safe_title(folder.title) for folder in result.filters if hasattr(folder, "title")]
        if not folders:
            await e.edit("❌ **No folders found.**\n\nPlease create some chat folders first in your Telegram app.")
            return
        await e.edit(
            f"📁 **Select a Folder**\n\nFound {len(folders)} folders:",
            buttons=get_folder_selection_keyboard(folders),
        )
        return

    if data.startswith("folder_"):
        folder_name = data[7:]
        await e.answer(f"📤 Sending to {folder_name} across {len(USER_ACCOUNTS)} account(s)...", alert=False)

        all_targets = []
        for account in USER_ACCOUNTS:
            dialogs = await get_dialogs_in_folder(account.client, folder_name)
            for dialog in dialogs:
                all_targets.append((account, dialog))

        if not all_targets:
            await e.edit(
                f"❌ **Folder '{folder_name}' is empty**\n\nNo chats found in this folder across configured accounts."
            )
            return

        status_msg = await e.edit(
            f"🚀 **Starting Broadcast to {folder_name}**\n\n"
            f"👥 Accounts: {len(USER_ACCOUNTS)}\n"
            f"📊 Target: {len(all_targets)} chats\n"
            "⏳ Status: Initializing... ⠋"
        )

        sent = []
        failed = []
        total = len(all_targets)

        for idx, (account, dialog) in enumerate(all_targets):
            progress = f"[{'█' * (idx * 10 // total)}{'░' * (10 - idx * 10 // total)}]"
            name = dialog.name or str(dialog.id)
            await status_msg.edit(
                f"🚀 **Broadcasting to {folder_name}**\n\n"
                f"👤 Account: {account.name}\n"
                f"📊 Target: {total} chats\n"
                f"📤 Progress: {idx}/{total} {progress}\n"
                f"⏳ Sending to: {name}... {create_spinner_animation(idx)}"
            )

            try:
                await send_promo_to_chat(account.client, dialog.id, promo_msg)
                sent.append((account.name, name))
                base = 3.0 + (len(sent) // 10) * 0.5
                await asyncio.sleep(base + random.uniform(0, 1.0))
                await status_msg.edit(
                    f"🚀 **Broadcasting to {folder_name}**\n\n"
                    f"📊 Target: {total} chats\n"
                    f"✅ Sent: {len(sent)} | ❌ Failed: {len(failed)}\n"
                    f"📤 Progress: {idx + 1}/{total} {progress}"
                )
            except FloodWaitError as fw:
                wait = fw.seconds + 5
                await status_msg.edit(
                    f"⏳ **Flood wait on {account.name} — pausing {wait}s**\n\n"
                    f"📊 Target: {total} chats\n"
                    f"✅ Sent: {len(sent)} | ❌ Failed: {len(failed)}\n"
                    f"📤 Progress: {idx + 1}/{total} {progress}"
                )
                await asyncio.sleep(wait)
                try:
                    await send_promo_to_chat(account.client, dialog.id, promo_msg)
                    sent.append((account.name, name))
                except Exception as retry_err:
                    failed.append((account.name, name, str(retry_err)))
                    print(f"fail after flood wait: {account.name}:{dialog.id} - {retry_err}")
            except Exception as err:
                failed.append((account.name, name, str(err)))
                print(f"fail: {account.name}:{dialog.id} - {err}")

        await status_msg.edit(
            f"✨ **Broadcast Complete!**\n\n"
            f"📁 Folder: {folder_name}\n"
            f"👥 Accounts: {len(USER_ACCOUNTS)}\n"
            f"✅ Sent: {len(sent)} | ❌ Failed: {len(failed)}\n\n"
            "Use /start to begin again."
        )

        if failed:
            failure_text = "\n".join([f"• [{account}] {name}" for account, name, _ in failed[:20]])
            if len(failed) > 20:
                failure_text += f"\n...and {len(failed) - 20} more"
            await e.respond(f"❌ **Failed Chats:**\n{failure_text}")


@bot.on(events.NewMessage(func=lambda e: e.is_private and not e.text.startswith("/")))
async def capture_composed_promo(e):
    global promo_msg
    if e.sender_id not in awaiting_promo_input:
        return

    awaiting_promo_input.pop(e.sender_id)
    await save_incoming_promo_to_primary(e.message)

    msgs = await PRIMARY_USER.get_messages("me", limit=1)
    promo_msg = msgs[0] if msgs else e.message

    custom = sum(1 for ent in (promo_msg.entities or []) if isinstance(ent, MessageEntityCustomEmoji))
    await e.reply(
        f"✅ **Promo captured!**\n\n🎨 Premium entities: {custom}\n\nWhat would you like to do?",
        buttons=get_action_keyboard(),
    )


@bot.on(events.NewMessage(pattern="/setpromo"))
async def cmd_setpromo(e):
    global promo_msg
    promo_msg = await capture_promo_from_saved()
    if not promo_msg:
        return await e.reply("❌ Saved Messages empty. Please send a promo there first.")
    custom = sum(1 for ent in (promo_msg.entities or []) if isinstance(ent, MessageEntityCustomEmoji))
    preview = promo_msg.raw_text[:50] if promo_msg.raw_text else "Media"
    await e.reply(
        f"✅ **Promo Captured!**\n\n📋 {preview}\n🎨 Premium entities: {custom}",
        buttons=get_action_keyboard(),
    )


@bot.on(events.NewMessage(pattern="/testpromo"))
async def cmd_testpromo(e):
    global promo_msg
    if not promo_msg:
        promo_msg = await capture_promo_from_saved()
    if not promo_msg:
        return await e.reply("❌ No promo. Use /start to set one up.")
    await send_promo_to_chat(PRIMARY_USER, "me", promo_msg)
    await e.reply("✅ **Sent to Saved Messages!**")


@bot.on(events.NewMessage(pattern=r"/send (.+)"))
async def cmd_send(e):
    global promo_msg
    if not promo_msg:
        promo_msg = await capture_promo_from_saved()
    if not promo_msg:
        return await e.reply("❌ No promo. Use /start to set one up.")

    folder = e.pattern_match.group(1).strip()
    all_targets = []
    for account in USER_ACCOUNTS:
        dialogs = await get_dialogs_in_folder(account.client, folder)
        for dialog in dialogs:
            all_targets.append((account, dialog))

    if not all_targets:
        return await e.reply(f"❌ Folder '{folder}' not found or empty across configured accounts.")

    msg = await e.reply(
        f"🚀 **Sending to {folder}...**\n👥 Accounts: {len(USER_ACCOUNTS)}\n📊 Targets: {len(all_targets)}"
    )
    sent = 0
    failed = 0

    for idx, (account, dialog) in enumerate(all_targets):
        try:
            await send_promo_to_chat(account.client, dialog.id, promo_msg)
            sent += 1
            base = 3.0 + (sent // 10) * 0.5
            await asyncio.sleep(base + random.uniform(0, 1.0))
        except FloodWaitError as fw:
            wait = fw.seconds + 5
            await msg.edit(f"⏳ Flood wait {wait}s on {account.name}... | ✅ {sent} | ❌ {failed}")
            await asyncio.sleep(wait)
            try:
                await send_promo_to_chat(account.client, dialog.id, promo_msg)
                sent += 1
            except Exception as retry_err:
                failed += 1
                print("fail after flood wait:", account.name, dialog.id, retry_err)
        except Exception as err:
            failed += 1
            print("fail:", account.name, dialog.id, err)
        await msg.edit(
            f"📤 Sending... {idx + 1}/{len(all_targets)} | ✅ {sent} | ❌ {failed}"
        )

    await msg.edit(f"✅ **Done!**\n\n📤 Sent: {sent} | ❌ Failed: {failed}")
    if failed:
        await e.respond(f"⚠️ {failed} chats failed. Check console for details.")


async def main():
    print("Starting user clients...")
    for account in USER_ACCOUNTS:
        print(f"- {account.name}")
        await account.client.start()

    print("Starting bot client...")
    await bot.start(bot_token=BOT_TOKEN)
    print("🎬 PromoCourier is READY!")
    await bot.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
