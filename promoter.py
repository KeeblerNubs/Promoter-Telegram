import asyncio
import random
import os
from datetime import datetime
from telethon import TelegramClient, events, utils
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession
from telethon.tl.custom import Button
from telethon.tl.functions.messages import (
    GetDialogFiltersRequest, SendMessageRequest, SendMediaRequest,
)
from telethon.tl.types import MessageEntityCustomEmoji, MessageMediaWebPage

# ======================
# CONFIGURATION
# ======================
# ⚠️ INSTRUCTIONS FOR USERS:
# 1. Get API ID and Hash from https://my.telegram.org
# 2. Get Bot Token from @BotFather
# 3. Generate a String Session using a script or tool like 'telethon-session-generator'
# 4. Paste them below inside the quotes.
# ======================

BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_BOT_TOKEN_HERE")
USER_API_ID = int(os.getenv("USER_API_ID", "0"))
USER_API_HASH = os.getenv("USER_API_HASH", "YOUR_API_HASH_HERE")
USER_SESSION_STRING = os.getenv("USER_SESSION_STRING", "YOUR_SESSION_STRING_HERE")

# Validate Config on Start
if "YOUR" in str(BOT_TOKEN) or "YOUR" in str(USER_API_HASH) or USER_API_ID == 0:
    print("❌ ERROR: Please edit the script and fill in your API credentials before running!")
    exit(1)

# ======================
# CLIENTS
# ======================
bot = TelegramClient("bot_session", USER_API_ID, USER_API_HASH)
user = TelegramClient(StringSession(USER_SESSION_STRING), USER_API_ID, USER_API_HASH)

# ======================
# HELPERS
# ======================
def safe_title(title): return getattr(title, "text", str(title))
def rand_id(): return random.getrandbits(63)

def create_spinner_animation(step=0):
    """Returns a cute animated spinner text"""
    spinners = ["⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏"]
    return spinners[step % len(spinners)]

async def get_folder_peer_ids(folder_name):
    result = await user(GetDialogFiltersRequest())
    target = next((f for f in result.filters if hasattr(f, "title") and safe_title(f.title).lower() == folder_name.lower()), None)
    if not target or not hasattr(target, "include_peers"): return set()
    return {utils.get_peer_id(p) for p in target.include_peers if p}

async def get_dialogs_in_folder(folder_name):
    peer_ids = await get_folder_peer_ids(folder_name)
    if not peer_ids: return []
    matched = []
    async for d in user.iter_dialogs():
        try: did = utils.get_peer_id(d.input_entity)
        except: did = d.id
        if did in peer_ids: matched.append(d)
    return matched

async def send_promo_to_chat(chat_id, promo_msg):
    peer = await user.get_input_entity(chat_id)
    text = promo_msg.raw_text or ""
    entities = promo_msg.entities or []
    media = promo_msg.media

    if media and not isinstance(media, MessageMediaWebPage):
        try:
            await user(SendMediaRequest(
                peer=peer,
                media=utils.get_input_media(media),
                message=text,
                entities=entities,
                random_id=rand_id(),
            ))
            return True, None
        except Exception as e:
            print(f"Media send failed for {chat_id} ({type(e).__name__}: {e}), falling back to text-only.")

    # Text-only fallback
    await user(SendMessageRequest(
        peer=peer,
        message=text,
        entities=entities,
        random_id=rand_id(),
        no_webpage=False,
    ))
    return True, None

async def capture_promo_from_saved():
    """Capture the most recent message from Saved Messages"""
    msgs = await user.get_messages("me", limit=1)
    if msgs:
        return msgs[0]
    return None


# ======================
# STATE
# ======================
promo_msg = None
awaiting_promo_input = {}  # user_id -> boolean, for tracking compose flow

# ======================
# KEYBOARDS
# ======================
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
    buttons = [[Button.inline(f"📁 {f}", f"folder_{f}".encode())] for f in folders]
    buttons.append([Button.inline("❌ Cancel", b"cancel")])
    return buttons

# ======================
# COMMANDS
# ======================
@bot.on(events.NewMessage(pattern="/start"))
async def cmd_start(e):
    global promo_msg
    promo_msg = None
    await e.reply(
        "🎬 **PromoCourier operational.**\n"
        "How can I help you?",
        buttons=get_start_keyboard()
    )

@bot.on(events.CallbackQuery)
async def callback_handler(e):
    global promo_msg

    data = e.data.decode() if isinstance(e.data, bytes) else str(e.data)
    
    # Handle cancel — always return to start
    if data == "cancel":
        promo_msg = None
        awaiting_promo_input.pop(e.sender_id, None)
        await e.edit(
            "🎬 **PromoCourier operational.**\nHow can I help you?",
            buttons=get_start_keyboard()
        )
        return
    
    # Handle start over — back to start menu
    if data == "start_over":
        promo_msg = None
        awaiting_promo_input.pop(e.sender_id, None)
        await e.edit(
            "🎬 **PromoCourier operational.**\nHow can I help you?",
            buttons=get_start_keyboard()
        )
        return

    # Handle new promo — ask user to compose or paste, then capture their reply
    if data == "new_promo":
        awaiting_promo_input[e.sender_id] = True
        await e.edit(
            "✨ **New Promo**\n\n"
            "Send your promo message now — type it, paste it, or forward it here.\n"
            "I'll capture it and save it automatically.",
            buttons=[[Button.inline("❌ Cancel", b"cancel")]]
        )
        return
    
    # Handle use last / load from saved
    if data == "use_last":
        promo_msg = await capture_promo_from_saved()
        if not promo_msg:
            await e.edit(
                "❌ **Saved Messages is empty.**\n\nForward a promo there first, then tap the button again.",
                buttons=[[Button.inline("📥 Try Again", b"use_last"), Button.inline("❌ Cancel", b"cancel")]]
            )
            return
        custom = sum(1 for ent in (promo_msg.entities or []) if isinstance(ent, MessageEntityCustomEmoji))
        await e.edit(
            f"✅ **Promo loaded!**\n\n"
            f"🎨 Premium entities: {custom}\n\n"
            "What would you like to do?",
            buttons=get_action_keyboard()
        )
        return
    
    # Handle folder selection choice
    if data == "choose_folder":
        await e.answer("📁 Getting folders...", alert=False)
        
        # Get all folders
        result = await user(GetDialogFiltersRequest())
        folders = [safe_title(f.title) for f in result.filters if hasattr(f, "title")]
        
        if not folders:
            await e.edit("❌ **No folders found.**\n\nPlease create some chat folders first in your Telegram app.")
            return
        
        await e.edit(
            "📁 **Select a Folder**\n\n"
            f"Found {len(folders)} folders:",
            buttons=get_folder_selection_keyboard(folders)
        )
        return
    
    # Handle specific folder selection
    if data.startswith("folder_"):
        folder_name = data[7:]  # Extract folder name after "folder_"
        await e.answer(f"📤 Sending to {folder_name}...", alert=False)
        
        # Get dialogs in this folder
        dialogs = await get_dialogs_in_folder(folder_name)
        
        if not dialogs:
            await e.edit(f"❌ **Folder '{folder_name}' is empty**\n\nNo chats found in this folder.")
            return
        
        # Start the sending process with animation
        status_msg = await e.edit(
            f"🚀 **Starting Broadcast to {folder_name}**\n\n"
            f"📊 Target: {len(dialogs)} chats\n"
            f"⏳ Status: Initializing... ⠋"
        )
        
        # Process each chat with animated progress
        sent = []
        failed = []
        total = len(dialogs)
        
        for idx, d in enumerate(dialogs):
            # Update progress with spinner
            progress = f"[{'█' * (idx * 10 // total)}{'░' * ((10 - idx * 10 // total))}]"
            await status_msg.edit(
                f"🚀 **Broadcasting to {folder_name}**\n\n"
                f"📊 Target: {total} chats\n"
                f"📤 Progress: {idx}/{total} {progress}\n"
                f"⏳ Sending to: {d.name or d.id}... {create_spinner_animation(idx)}"
            )
            
            try:
                await send_promo_to_chat(d.id, promo_msg)
                sent.append(d.name or str(d.id))
                # Progressive delay: starts at 3s, increases slightly every 10 sends to cool down
                base = 3.0 + (len(sent) // 10) * 0.5
                await asyncio.sleep(base + random.uniform(0, 1.0))

                # Update after each success
                await status_msg.edit(
                    f"🚀 **Broadcasting to {folder_name}**\n\n"
                    f"📊 Target: {total} chats\n"
                    f"✅ Sent: {len(sent)} | ❌ Failed: {len(failed)}\n"
                    f"📤 Progress: {idx + 1}/{total} {progress}"
                )
            except FloodWaitError as fw:
                wait = fw.seconds + 5
                await status_msg.edit(
                    f"⏳ **Flood wait — pausing {wait}s**\n\n"
                    f"📊 Target: {total} chats\n"
                    f"✅ Sent: {len(sent)} | ❌ Failed: {len(failed)}\n"
                    f"📤 Progress: {idx + 1}/{total} {progress}"
                )
                await asyncio.sleep(wait)
                try:
                    await send_promo_to_chat(d.id, promo_msg)
                    sent.append(d.name or str(d.id))
                except Exception as retry_err:
                    failed.append((d.name or str(d.id), str(retry_err)))
                    print(f"fail after flood wait: {d.id} - {retry_err}")
            except Exception as err:
                failed.append((d.name or str(d.id), str(err)))
                print(f"fail: {d.id} - {err}")
        
        # Final report with animation
        await status_msg.edit(
            f"✨ **Broadcast Complete!**\n\n"
            f"📁 Folder: {folder_name}\n"
            f"✅ Sent: {len(sent)} | ❌ Failed: {len(failed)}\n\n"
            "Use /start to begin again."
        )
        
        if failed:
            # Show detailed failure report
            failure_text = "\n".join([f"• {name}" for name, _ in failed[:20]])
            if len(failed) > 20:
                failure_text += f"\n...and {len(failed) - 20} more"
            await e.respond(f"❌ **Failed Chats:**\n{failure_text}")
        
        return

# ======================
# PROMO COMPOSE CAPTURE
# ======================
@bot.on(events.NewMessage(func=lambda e: e.is_private and not e.text.startswith("/")))
async def capture_composed_promo(e):
    global promo_msg
    if e.sender_id not in awaiting_promo_input:
        return
    awaiting_promo_input.pop(e.sender_id)

    # Silently forward the message to Saved Messages to preserve media/entities properly
    await user.forward_messages("me", e.message, from_peer=await bot.get_input_entity(e.sender_id))

    # Load it back as a proper message object with entities intact
    msgs = await user.get_messages("me", limit=1)
    promo_msg = msgs[0] if msgs else e.message

    custom = sum(1 for ent in (promo_msg.entities or []) if isinstance(ent, MessageEntityCustomEmoji))
    await e.reply(
        f"✅ **Promo captured!**\n\n"
        f"🎨 Premium entities: {custom}\n\n"
        "What would you like to do?",
        buttons=get_action_keyboard()
    )


@bot.on(events.NewMessage(pattern="/setpromo"))
async def cmd_setpromo(e):
    global promo_msg
    promo_msg = await capture_promo_from_saved()
    if not promo_msg:
        return await e.reply("❌ Saved Messages empty. Please send a promo there first.")
    custom = sum(1 for ent in (promo_msg.entities or []) if isinstance(ent, MessageEntityCustomEmoji))
    await e.reply(
        f"✅ **Promo Captured!**\n\n"
        f"📋 {promo_msg.raw_text[:50] if promo_msg.raw_text else 'Media'}\n"
        f"🎨 Premium entities: {custom}",
        buttons=get_action_keyboard()
    )

@bot.on(events.NewMessage(pattern="/testpromo"))
async def cmd_testpromo(e):
    global promo_msg
    if not promo_msg:
        promo_msg = await capture_promo_from_saved()
    if not promo_msg:
        return await e.reply("❌ No promo. Use /start to set one up.")
    await send_promo_to_chat("me", promo_msg)
    await e.reply("✅ **Sent to Saved Messages!**")

@bot.on(events.NewMessage(pattern=r"/send (.+)"))
async def cmd_send(e):
    global promo_msg
    if not promo_msg:
        promo_msg = await capture_promo_from_saved()
    if not promo_msg:
        return await e.reply("❌ No promo. Use /start to set one up.")
    
    folder = e.pattern_match.group(1).strip()
    dialogs = await get_dialogs_in_folder(folder)
    if not dialogs:
        return await e.reply(f"❌ Folder '{folder}' not found or empty.")
    
    msg = await e.reply(f"🚀 **Sending to {folder}...**")
    sent = failed = 0
    
    for idx, d in enumerate(dialogs):
        try:
            await send_promo_to_chat(d.id, promo_msg)
            sent += 1
            base = 3.0 + (sent // 10) * 0.5
            await asyncio.sleep(base + random.uniform(0, 1.0))
        except FloodWaitError as fw:
            wait = fw.seconds + 5
            await msg.edit(f"⏳ Flood wait {wait}s... | ✅ {sent} | ❌ {failed}")
            await asyncio.sleep(wait)
            try:
                await send_promo_to_chat(d.id, promo_msg)
                sent += 1
            except Exception as retry_err:
                failed += 1
                print("fail after flood wait:", d.id, retry_err)
        except Exception as err:
            failed += 1
            print("fail:", d.id, err)
        await msg.edit(f"📤 Sending... {idx + 1}/{len(dialogs)} | ✅ {sent} | ❌ {failed}")
    
    await msg.edit(f"✅ **Done!**\n\n📤 Sent: {sent} | ❌ Failed: {failed}")
    
    if failed:
        await e.respond(f"⚠️ {failed} chats failed. Check console for details.")

# ======================
# RUN
# ======================
async def main():
    print("Starting user client...")
    await user.start()
    print("Starting bot client...")
    await bot.start(bot_token=BOT_TOKEN)
    print("🎬 PromoCourier is READY!")
    await bot.run_until_disconnected()

if __name__ == "__main__":
    asyncio.run(main())
