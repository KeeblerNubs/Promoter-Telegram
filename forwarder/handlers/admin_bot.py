"""Button-first Admin Control Bot with Forum/Topic Scan, Checkmark Target Selection & Staggered Cooldowns."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Sequence

from telethon import Button, TelegramClient, events
from telethon.errors import MessageNotModifiedError
from telethon.tl.types import ReplyKeyboardMarkup

from forwarder import __version__
from forwarder.config import format_duration, parse_duration
from forwarder.db import Database, PromoItem
from forwarder.entities import (
    PreparedItem,
    build_message_preview,
    prepare_item_from_message,
    send_prepared_items,
)
from forwarder.handlers.timed_forwarder import TimedForwarder
from forwarder.progress import (
    BroadcastReport,
    DeliveryOutcome,
    monitor_broadcast_futures,
)
from forwarder.rate_limiter import AccountRuntime, DispatchPriority, ForwardDispatcher
from forwarder.telegram_sync import SyncSummary, sync_all_accounts

logger = logging.getLogger(__name__)

MENU_BUTTON_TEXT = "🏠 Menu"
PAGE_SIZE = 6

SOURCE_MODE_LABELS = {
    "memory": "Last X In-Memory",
    "stock": "Stock Promo Pool",
    "latest": "Latest from Sources",
    "both": "Stock + Latest Sources",
}

CATEGORY_LABELS = {
    "all": "All",
    "forums": "🧵 Topics",
    "groups": "👥 Groups",
    "channels": "📢 Channels",
}


def _esc_md(text: str) -> str:
    """Escape characters that break Telethon Markdown spans in dynamic titles/previews."""
    return (
        str(text)
        .replace("\\", "\\\\")
        .replace("*", "\\*")
        .replace("_", "\\_")
        .replace("`", "'")
        .replace("[", "(")
        .replace("]", ")")
    )


def _esc_code(text: str) -> str:
    """Sanitize dynamic text inside Markdown inline `code` spans."""
    return str(text).replace("`", "'")


def build_persistent_menu_keyboard() -> ReplyKeyboardMarkup:
    """Build a version-safe persistent ReplyKeyboardMarkup across Telethon 1.40..1.46+."""
    btn = Button.text(MENU_BUTTON_TEXT, resize=True, persistent=True)
    markup = TelegramClient.build_reply_markup([[btn]])
    markup.resize = True
    markup.persistent = True
    return markup


class AdminBotUI:
    """Single-active-panel interactive Telegram admin bot locked strictly to ADMIN_ID."""

    def __init__(
        self,
        bot: Any,
        userbot: Any,
        db: Database,
        dispatcher: ForwardDispatcher,
        timed_forwarder: TimedForwarder,
        *,
        admin_id: int,
        accounts: Sequence[AccountRuntime] | None = None,
        album_coalesce_seconds: float = 0.45,
    ) -> None:
        self.bot = bot
        self.userbot = userbot
        self.db = db
        self.dispatcher = dispatcher
        self.timed_forwarder = timed_forwarder
        self.admin_id = int(admin_id)
        self.album_coalesce_seconds = max(0.05, float(album_coalesce_seconds))

        if accounts:
            self.accounts: list[AccountRuntime] = list(accounts)
        else:
            self.accounts = list(timed_forwarder.forwarder.accounts)

        self._pending_input: str | None = None
        self._active_panel_msg_id: int | None = None
        self._chatbox_albums: dict[int, list[Any]] = {}
        self._chatbox_album_timers: dict[int, asyncio.TimerHandle] = {}
        self._registered = False

    def is_authorized(self, sender_id: int | None) -> bool:
        return sender_id is not None and int(sender_id) == self.admin_id

    def register(self) -> None:
        if self._registered:
            return
        self.bot.add_event_handler(self.on_message, events.NewMessage(incoming=True))
        self.bot.add_event_handler(self.on_callback, events.CallbackQuery())
        self._registered = True
        logger.info(
            "AdminBotUI registered (locked to ADMIN_ID=%d, accounts=%d).",
            self.admin_id,
            len(self.accounts),
        )

    def cancel_pending_albums(self) -> None:
        for timer in list(self._chatbox_album_timers.values()):
            timer.cancel()
        self._chatbox_album_timers.clear()
        self._chatbox_albums.clear()

    # ------------------------------------------------------------------
    # Startup Version-Bump Cleanup & Alert Delivery
    # ------------------------------------------------------------------
    async def handle_startup_version_bump(self) -> bool:
        previous_version = self.db.get_setting("deployed_version", "")
        if previous_version == __version__:
            tracked = self.db.list_ui_messages(self.admin_id, kind="panel")
            if tracked:
                self._active_panel_msg_id = tracked[-1][1]
            return False

        await self._delete_all_tracked_messages()
        self.db.set_setting("deployed_version", __version__)
        try:
            await self._send_pinned_keyboard()
            await self._send_fresh_main_panel()
        except Exception as exc:
            logger.warning(
                "Could not post startup panel to ADMIN_ID=%d (send /start once if new): %s",
                self.admin_id,
                exc,
            )
        return True

    async def send_admin_alert(self, text: str) -> None:
        try:
            msg = await self.bot.send_message(self.admin_id, text)
            if msg is not None and getattr(msg, "id", None):
                self.db.track_ui_message(self.admin_id, int(msg.id), kind="alert")
        except Exception as exc:
            logger.warning("Failed to send admin alert: %s", exc)

    async def _delete_all_tracked_messages(self) -> None:
        tracked = self.db.list_ui_messages(self.admin_id)
        if not tracked:
            return
        msg_ids = [mid for _, mid, _ in tracked]
        try:
            await self.bot.delete_messages(self.admin_id, msg_ids)
        except Exception:
            pass
        self.db.untrack_ui_messages(self.admin_id)
        self._active_panel_msg_id = None

    async def _delete_superseded_panels(self, keep_msg_id: int | None = None) -> None:
        tracked = self.db.list_ui_messages(self.admin_id, kind="panel")
        to_delete = [mid for _, mid, _ in tracked if keep_msg_id is None or mid != keep_msg_id]
        if to_delete:
            try:
                await self.bot.delete_messages(self.admin_id, to_delete)
            except Exception:
                pass
            self.db.untrack_ui_messages(self.admin_id, to_delete)

    async def _try_delete_messages(self, msg_ids: Sequence[int | None]) -> None:
        clean = [int(mid) for mid in msg_ids if mid]
        if not clean:
            return
        try:
            await self.bot.delete_messages(self.admin_id, clean)
        except Exception:
            pass

    async def _send_pinned_keyboard(self) -> None:
        prev_kb = [mid for _, mid, _ in self.db.list_ui_messages(self.admin_id, kind="keyboard")]
        if prev_kb:
            try:
                await self.bot.delete_messages(self.admin_id, prev_kb)
            except Exception:
                pass
            self.db.untrack_ui_messages(self.admin_id, prev_kb)

        kb_msg = await self.bot.send_message(
            self.admin_id,
            f"📌 Control menu pinned (`{MENU_BUTTON_TEXT}`). Send or forward messages here anytime.",
            buttons=build_persistent_menu_keyboard(),
        )
        if kb_msg is not None and getattr(kb_msg, "id", None):
            self.db.track_ui_message(self.admin_id, int(kb_msg.id), kind="keyboard")

    async def _send_fresh_main_panel(self) -> None:
        text, buttons = self.render_main_menu()
        await self._delete_superseded_panels()
        msg = await self.bot.send_message(self.admin_id, text, buttons=buttons)
        if msg is not None and getattr(msg, "id", None):
            self._active_panel_msg_id = int(msg.id)
            self.db.track_ui_message(self.admin_id, self._active_panel_msg_id, kind="panel")

    async def _render_to_panel(
        self,
        text: str,
        buttons: list[list[Any]],
        *,
        event: Any | None = None,
    ) -> None:
        if event is not None and hasattr(event, "edit"):
            try:
                await event.edit(text, buttons=buttons)
                msg_id = getattr(event, "message_id", None)
                if msg_id:
                    self._active_panel_msg_id = int(msg_id)
                    self.db.track_ui_message(self.admin_id, int(msg_id), kind="panel")
                    await self._delete_superseded_panels(keep_msg_id=int(msg_id))
                return
            except MessageNotModifiedError:
                return
            except Exception:
                pass

        if self._active_panel_msg_id is not None:
            try:
                await self.bot.edit_message(
                    self.admin_id, self._active_panel_msg_id, text, buttons=buttons
                )
                return
            except MessageNotModifiedError:
                return
            except Exception:
                pass

        await self._delete_superseded_panels()
        msg = await self.bot.send_message(self.admin_id, text, buttons=buttons)
        if msg is not None and getattr(msg, "id", None):
            self._active_panel_msg_id = int(msg.id)
            self.db.track_ui_message(self.admin_id, self._active_panel_msg_id, kind="panel")

    # ------------------------------------------------------------------
    # Incoming Messages (Instant Stateless vs Timed Last-X In-Memory)
    # ------------------------------------------------------------------
    async def on_message(self, event: Any) -> None:
        sender_id = getattr(event, "sender_id", None)
        if not self.is_authorized(sender_id):
            return

        message = getattr(event, "message", event)
        raw_text = (getattr(message, "message", None) or "").strip()
        msg_id = getattr(message, "id", None)

        if raw_text == "/start":
            self._pending_input = None
            await self._try_delete_messages([msg_id])
            await self._send_pinned_keyboard()
            await self._send_fresh_main_panel()
            return

        if raw_text == MENU_BUTTON_TEXT:
            self._pending_input = None
            await self._try_delete_messages([msg_id])
            await self._send_fresh_main_panel()
            return

        if self._pending_input is not None and self._pending_input != "add_promo":
            mode = self._pending_input
            self._pending_input = None
            await self._handle_prompt_input(mode, message)
            await self._try_delete_messages([msg_id])
            return

        from_stock_prompt = self._pending_input == "add_promo"
        if from_stock_prompt:
            self._pending_input = None

        grouped_id = getattr(message, "grouped_id", None)
        if grouped_id is not None:
            gid = int(grouped_id)
            self._chatbox_albums.setdefault(gid, []).append(message)
            existing_timer = self._chatbox_album_timers.get(gid)
            if existing_timer is not None:
                existing_timer.cancel()
            loop = asyncio.get_running_loop()
            self._chatbox_album_timers[gid] = loop.call_later(
                self.album_coalesce_seconds,
                lambda g=gid, sp=from_stock_prompt: asyncio.create_task(
                    self._flush_chatbox_album(g, from_stock_prompt=sp)
                ),
            )
            return

        await self._process_chatbox_input([message], from_stock_prompt=from_stock_prompt)

    async def _flush_chatbox_album(
        self, grouped_id: int, *, from_stock_prompt: bool = False
    ) -> None:
        self._chatbox_album_timers.pop(grouped_id, None)
        messages = self._chatbox_albums.pop(grouped_id, None)
        if not messages:
            return
        await self._process_chatbox_input(messages, from_stock_prompt=from_stock_prompt)

    async def _prepare_items(self, incoming_msgs: Sequence[Any]) -> tuple[list[PreparedItem], str]:
        prepared: list[PreparedItem] = []
        for msg in incoming_msgs:
            item = await prepare_item_from_message(self.bot, msg)
            if item is not None:
                prepared.append(item)
        preview = build_message_preview(incoming_msgs[0]) if incoming_msgs else "[Empty]"
        return prepared, preview

    async def render_live_progress(self, progress_text: str) -> None:
        """Render throttled live visual progress bar onto the active panel."""
        buttons = [[Button.inline("⬅️ Back", b"menu:main")]]
        await self._render_to_panel(progress_text, buttons)

    async def report_broadcast_completion(self, report: BroadcastReport) -> None:
        """Always render a confirmation message when 100% pushed out, or send compiled .log file."""
        if report.all_pushed:
            text = (
                f"✅ **Forward Complete — All Targets Confirmed**\n"
                f"Every target forward was pushed out successfully across **{len(self.accounts)}** account(s).\n\n"
                f"`{report.progress_bar}` Successful (**{report.sent}/{report.total}**)\n"
                f"• Mode: **{_esc_md(report.mode_label)}** | Duration: `{report.elapsed_seconds:.1f}s`\n"
                f"• Preview: `{_esc_code(report.preview)}`"
            )
            buttons = [[Button.inline("⬅️ Back", b"menu:main")]]
            await self._render_to_panel(text, buttons)
            return

        # Partial / failed / staggered delivery -> report summary + attach compiled .log file!
        log_display = _esc_code(str(report.log_file_path)) if report.log_file_path else "logs/"
        text = (
            f"⚠️ **Forward Finished with Exceptions — Log Compiled**\n"
            f"Not all targets completed immediately; a detailed `.log` report was compiled.\n\n"
            f"`{report.progress_bar}` Successful (**{report.sent}/{report.total}**)\n"
            f"• ✅ Sent: **{report.sent}** | ⏳ Staggered: **{report.staggered}** | "
            f"❌ Failed/Skipped: **{report.failed + report.skipped}**\n"
            f"• Mode: **{_esc_md(report.mode_label)}** | Duration: `{report.elapsed_seconds:.1f}s`\n"
            f"• 📄 Log file: `{log_display}`"
        )
        buttons = [[Button.inline("⬅️ Back", b"menu:main")]]
        await self._render_to_panel(text, buttons)

        if report.log_file_path is not None and report.log_file_path.exists():
            try:
                log_msg = await self.bot.send_file(
                    self.admin_id,
                    file=str(report.log_file_path),
                    caption=(
                        f"📄 Forward Log ({report.mode_label}) — "
                        f"{report.progress_bar} ({report.sent}/{report.total})"
                    ),
                )
                if log_msg is not None and getattr(log_msg, "id", None):
                    self.db.track_ui_message(self.admin_id, int(log_msg.id), kind="log")
            except Exception as exc:
                logger.warning("Failed to upload compiled log file to ADMIN_ID: %s", exc)

    async def _process_chatbox_input(
        self, messages: Sequence[Any], *, from_stock_prompt: bool = False
    ) -> None:
        ordered = sorted(messages, key=lambda m: getattr(m, "id", 0))
        prepared, preview = await self._prepare_items(ordered)
        await self._try_delete_messages([getattr(m, "id", None) for m in ordered])

        if not prepared:
            if from_stock_prompt:
                text, buttons = self.render_stock_promos(
                    notice="❌ Message was empty or had unsupported media."
                )
            else:
                text, buttons = self.render_main_menu(
                    notice="❌ Ignored empty/unsupported message."
                )
            await self._render_to_panel(text, buttons)
            return

        if from_stock_prompt:
            promo, synced_count = await self._replicate_prepared_to_all_accounts(prepared, preview)
            if promo is None:
                text, buttons = self.render_stock_promos(notice="❌ Failed to save stock promo.")
            else:
                text, buttons = self.render_stock_promos(
                    notice=(
                        f"✅ Added stock promo **#{promo.id}** (`{promo.preview}`) — "
                        f"synced to **{synced_count}/{len(self.accounts)}** account(s)."
                    )
                )
            await self._render_to_panel(text, buttons)
            return

        mode = self.db.get_forwarding_mode()

        # INSTANT MODE: Stateless — does NOT store; forwards immediately & staggers cooldown chats.
        if mode == "instant":
            if not self.db.is_master_enabled():
                text, buttons = self.render_main_menu(
                    notice="⚠️ **Master Switch is OFF** — turn it ON to forward instantly (nothing stored)."
                )
                await self._render_to_panel(text, buttons)
                return

            targets = self.db.resolve_all_propagation_targets()
            if not targets:
                text, buttons = self.render_routing_menu(
                    notice="⚠️ No targets selected yet. Use Checkmarks below (nothing stored)."
                )
                await self._render_to_panel(text, buttons)
                return

            outcomes: list[DeliveryOutcome] = []
            futures = self.timed_forwarder.forwarder.dispatch_prepared_items(
                prepared,
                targets,
                priority=DispatchPriority.FORWARD,
                label="instant-chatbox",
                outcomes=outcomes,
            )
            report = await monitor_broadcast_futures(
                futures,
                outcomes,
                mode_label="Instant Mode",
                preview=preview,
                on_progress=self.render_live_progress,
                logs_dir=self.timed_forwarder.logs_dir,
            )
            await self.report_broadcast_completion(report)
            return

        # TIMED MODE: Keep only last X messages in RAM.
        entry = self.timed_forwarder.remember_message(prepared, preview)
        limit = self.timed_forwarder.memory_limit
        count = self.timed_forwarder.memory_count
        freq = format_duration(self.db.get_schedule_interval_seconds())
        text = (
            f"⏰ **Saved to Timed Memory ({count}/{limit})**\n"
            f"Stored in RAM (keeps last **{limit}** messages) and sends every **{freq}**.\n\n"
            f"• Entry `#{entry.seq_id}`: `{entry.preview}`"
        )
        buttons = [
            [
                Button.inline("▶️ Run Now", b"timed:run_now"),
                Button.inline("⏱️ Timed Settings", b"menu:timed"),
            ],
            [Button.inline("⬅️ Back", b"menu:main")],
        ]
        await self._render_to_panel(text, buttons)

    async def _replicate_prepared_to_all_accounts(
        self, prepared: Sequence[PreparedItem], preview: str
    ) -> tuple[PromoItem | None, int]:
        promo: PromoItem | None = None
        synced_accounts = 0

        for acc in self.accounts:
            try:
                saved_chat_id = acc.user_id
                if not saved_chat_id:
                    me = await acc.client.get_me()
                    saved_chat_id = int(getattr(me, "id", 0))
                    acc.user_id = saved_chat_id

                stored_msg = await self._save_prepared_to_account_saved(acc, prepared)
                if stored_msg is None:
                    continue

                synced_accounts += 1
                stored_id = int(stored_msg.id)
                stored_gid = getattr(stored_msg, "grouped_id", None)

                if promo is None:
                    promo = self.db.add_promo(
                        chat_id=saved_chat_id,
                        msg_id=stored_id,
                        grouped_id=stored_gid,
                        preview=preview,
                        account_key=acc.key,
                    )
                self.db.save_promo_copy(
                    promo_id=promo.id,
                    account_key=acc.key,
                    chat_id=saved_chat_id,
                    msg_id=stored_id,
                    grouped_id=stored_gid,
                )
            except Exception as exc:
                logger.warning("Failed to save stock promo on account '%s': %s", acc.name, exc)

        return promo, synced_accounts

    async def _save_prepared_to_account_saved(
        self, account: AccountRuntime, prepared: Sequence[PreparedItem]
    ) -> Any | None:
        sent = await send_prepared_items(account.client, "me", prepared)
        return sent[0] if sent else None

    async def _handle_prompt_input(self, mode: str, message: Any) -> None:
        raw_text = (getattr(message, "message", None) or "").strip()

        if mode == "set_interval":
            try:
                seconds = parse_duration(raw_text)
                self.db.set_schedule_interval_seconds(seconds)
                self.timed_forwarder.notify_config_changed()
                text, buttons = self.render_timed_settings(
                    notice=f"✅ Frequency updated to **{format_duration(seconds)}**."
                )
            except ValueError as exc:
                text, buttons = self.render_timed_settings(notice=f"❌ {exc}")
            await self._render_to_panel(text, buttons)
            return

        if mode == "set_memory_limit":
            try:
                limit = int(raw_text)
                self.timed_forwarder.resize_memory_buffer(limit)
                text, buttons = self.render_timed_settings(
                    notice=f"✅ Timed in-memory buffer set to keep last **{limit}** message(s)."
                )
            except ValueError:
                text, buttons = self.render_timed_settings(
                    notice="❌ Enter a whole number between **1** and **50**."
                )
            await self._render_to_panel(text, buttons)
            return

        if mode == "add_whitelist":
            added = 0
            for token in raw_text.replace(",", "\n").splitlines():
                if self.db.add_whitelist_pattern(token):
                    added += 1
            text, buttons = self.render_url_whitelist(
                notice=f"✅ Added **{added}** whitelist pattern(s)."
            )
            await self._render_to_panel(text, buttons)
            return

    # ------------------------------------------------------------------
    # Inline Callback Router
    # ------------------------------------------------------------------
    async def on_callback(self, event: Any) -> None:
        sender_id = getattr(event, "sender_id", None)
        if not self.is_authorized(sender_id):
            try:
                await event.answer("Unauthorized.", alert=True)
            except Exception:
                pass
            return

        raw_data = getattr(event, "data", b"")
        data = (
            raw_data.decode("utf-8", errors="ignore")
            if isinstance(raw_data, bytes)
            else str(raw_data)
        )

        if data == "menu:main":
            self._pending_input = None
            text, buttons = self.render_main_menu()
            await self._render_to_panel(text, buttons, event=event)
            return

        if data == "toggle:master":
            state = self.db.toggle_bool("master_enabled")
            self.timed_forwarder.notify_config_changed()
            await self._safe_answer(event, f"Master Switch {'ON' if state else 'OFF'}")
            text, buttons = self.render_main_menu()
            await self._render_to_panel(text, buttons, event=event)
            return

        if data == "mode:instant":
            self.db.set_forwarding_mode("instant")
            self.timed_forwarder.notify_config_changed()
            await self._safe_answer(event, "Switched to Instant Mode (no storage)")
            text, buttons = self.render_main_menu(
                notice="⚡ **Instant Mode selected** — forwards immediately without storing."
            )
            await self._render_to_panel(text, buttons, event=event)
            return

        if data == "mode:timed":
            self.db.set_forwarding_mode("timed")
            self.timed_forwarder.notify_config_changed()
            await self._safe_answer(event, "Switched to Timed Mode (Last-X in memory)")
            text, buttons = self.render_timed_settings(
                notice="⏰ **Timed Mode selected** — configure Frequency and Keep Last X below."
            )
            await self._render_to_panel(text, buttons, event=event)
            return

        if data == "toggle:auto":
            state = self.db.toggle_bool("auto_promo_enabled")
            await self._safe_answer(event, f"Auto-Promo {'ON' if state else 'OFF'}")
            text, buttons = self.render_main_menu()
            await self._render_to_panel(text, buttons, event=event)
            return

        # Timed Settings
        if data == "menu:timed":
            self._pending_input = None
            text, buttons = self.render_timed_settings()
            await self._render_to_panel(text, buttons, event=event)
            return

        if data == "timed:prompt_interval":
            self._pending_input = "set_interval"
            text = (
                "⏱️ **Set Timed Frequency**\n"
                "Send a human duration (e.g. `30s`, `15m`, `2h`, `1h30m`)."
            )
            buttons = [[Button.inline("⬅️ Back", b"menu:timed")]]
            await self._render_to_panel(text, buttons, event=event)
            return

        if data == "timed:prompt_memory_limit":
            self._pending_input = "set_memory_limit"
            text = (
                "🧠 **Set Timed Memory Size (Last X Messages)**\n"
                "Send a number from `1` to `50` for how many recent messages to keep in memory."
            )
            buttons = [[Button.inline("⬅️ Back", b"menu:timed")]]
            await self._render_to_panel(text, buttons, event=event)
            return

        if data == "timed:clear_memory":
            cleared = self.timed_forwarder.clear_memory_buffer()
            text, buttons = self.render_timed_settings(
                notice=f"🧹 Cleared **{cleared}** message(s) from timed memory."
            )
            await self._render_to_panel(text, buttons, event=event)
            return

        if data == "timed:cycle_source_mode":
            order = ("memory", "stock", "latest", "both")
            curr = self.db.get_schedule_source_mode()
            nxt = order[(order.index(curr) + 1) % len(order)]
            self.db.set_schedule_source_mode(nxt)
            text, buttons = self.render_timed_settings(
                notice=f"Timed source set to **{SOURCE_MODE_LABELS[nxt]}** (`{nxt}`)."
            )
            await self._render_to_panel(text, buttons, event=event)
            return

        if data == "timed:cycle_pool_order":
            curr = self.db.get_promo_selection_mode()
            nxt = "random" if curr == "round_robin" else "round_robin"
            self.db.set_promo_selection_mode(nxt)
            text, buttons = self.render_timed_settings(
                notice=f"Rotation order set to **{nxt}**."
            )
            await self._render_to_panel(text, buttons, event=event)
            return

        if data == "timed:run_now":
            await self._safe_answer(event, "Running timed cycle...")
            res = await self.timed_forwarder.run_now()
            # If on_report already rendered the confirmation / failure log panel, keep it visible!
            if res.report is None or self.timed_forwarder.on_report is None:
                text, buttons = self.render_timed_settings(notice=f"▶️ {_esc_md(res.status_summary)}")
                await self._render_to_panel(text, buttons, event=event)
            return

        if data == "timed:toggle_edit_sync":
            self.db.toggle_bool("edit_sync_enabled")
            text, buttons = self.render_timed_settings()
            await self._render_to_panel(text, buttons, event=event)
            return

        if data == "timed:toggle_delete_sync":
            self.db.toggle_bool("delete_sync_enabled")
            text, buttons = self.render_timed_settings()
            await self._render_to_panel(text, buttons, event=event)
            return

        if data == "timed:reset_breaker":
            for acc in self.accounts:
                acc.rate_controller.reset_circuit_breaker()
            text, buttons = self.render_timed_settings(
                notice="✅ Cleared PeerFlood circuit breaker across all accounts."
            )
            await self._render_to_panel(text, buttons, event=event)
            return

        # 1. Scan Chats & Topics (Forums+Topics, Groups, Channels, Folders, Slow-Mode)
        if data == "menu:sync":
            await self._safe_answer(
                event,
                f"Scanning forums, topics, groups & channels across {len(self.accounts)} account(s)...",
            )
            summary = await sync_all_accounts(self.accounts, self.db)
            text, buttons = self.render_scan_results(summary)
            await self._render_to_panel(text, buttons, event=event)
            return

        # 2. Targets & Sources (Checkmark Selection System)
        if data == "menu:routing":
            text, buttons = self.render_routing_menu()
            await self._render_to_panel(text, buttons, event=event)
            return

        if data.startswith("chk:list:"):
            # chk:list:<category>:<page>
            _, _, category, page_str = data.split(":")
            text, buttons = self.render_checkmark_target_picker(category, int(page_str))
            await self._render_to_panel(text, buttons, event=event)
            return

        if data.startswith("chk:tog:"):
            # chk:tog:<category>:<page>:<chat_id>:<topic_id>
            _, _, category, page_str, chat_id_str, topic_id_str = data.split(":")
            chat_id = int(chat_id_str)
            topic_id = int(topic_id_str)
            chat = self.db.get_chat(chat_id)
            title = chat.title if chat else str(chat_id)
            acc_key = chat.account_key if chat else ""
            if topic_id > 0:
                for t in self.db.list_forum_topics(chat_id):
                    if t.topic_id == topic_id:
                        title = f"{title} ▸ #{t.topic_id} {t.title}"
                        break
            selected = self.db.toggle_target(chat_id, topic_id, title, account_key=acc_key)
            await self._safe_answer(event, f"{'✅ Selected' if selected else '⬜ Unselected'}: {title[:32]}")
            text, buttons = self.render_checkmark_target_picker(category, int(page_str))
            await self._render_to_panel(text, buttons, event=event)
            return

        if data.startswith("chk:allpage:") or data.startswith("chk:clrpage:"):
            parts = data.split(":")
            action, category, page = parts[1], parts[2], int(parts[3])
            items = self.db.list_selectable_target_items(category=category)
            page_items = items[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]
            for item in page_items:
                if action == "allpage" and not item.selected:
                    self.db.add_target(
                        item.chat_id, item.topic_id, item.title, account_key=item.account_key
                    )
                elif action == "clrpage" and item.selected:
                    self.db.toggle_target(
                        item.chat_id, item.topic_id, item.title, account_key=item.account_key
                    )
            text, buttons = self.render_checkmark_target_picker(category, page)
            await self._render_to_panel(text, buttons, event=event)
            return

        if data == "routing:folders":
            text, buttons = self.render_folder_picker()
            await self._render_to_panel(text, buttons, event=event)
            return

        if data.startswith("toggle_folder:"):
            raw_key = data[len("toggle_folder:") :]
            synced_folders = self.db.list_synced_folder_names()
            if raw_key.isdigit() and int(raw_key) < len(synced_folders):
                folder_name = synced_folders[int(raw_key)]
            else:
                folder_name = raw_key
            active = {f.lower() for f in self.db.list_target_folders(enabled_only=True)}
            if folder_name.lower() in active:
                self.db.remove_target_folder(folder_name)
                notice = f"⬜ Unselected Target Folder `{_esc_code(folder_name)}`."
            else:
                self.db.add_target_folder(folder_name)
                notice = f"✅ Selected Target Folder `{_esc_code(folder_name)}` across all accounts."
            text, buttons = self.render_folder_picker(notice=notice)
            await self._render_to_panel(text, buttons, event=event)
            return

        if data == "routing:cooldowns":
            text, buttons = self.render_cooldown_status()
            await self._render_to_panel(text, buttons, event=event)
            return

        if data.startswith("pick:"):
            _, role, page_str = data.split(":")
            text, buttons = self.render_chat_picker(role, int(page_str))
            await self._render_to_panel(text, buttons, event=event)
            return

        if data.startswith("pick_chat:"):
            _, role, chat_id_str = data.split(":")
            chat_id = int(chat_id_str)
            chat = self.db.get_chat(chat_id)
            topics = self.db.list_forum_topics(chat_id)
            if chat and chat.is_forum and topics:
                text, buttons = self.render_topic_picker(role, chat_id, 0)
                await self._render_to_panel(text, buttons, event=event)
                return
            title = chat.title if chat else str(chat_id)
            acc_key = chat.account_key if chat else ""
            if role == "src":
                self.db.add_source(chat_id, 0, title, account_key=acc_key)
            else:
                self.db.add_target(chat_id, 0, title, account_key=acc_key)
            text, buttons = self.render_routing_menu(
                notice=f"✅ Added {'Source' if role == 'src' else 'Target'}: **{title}**"
            )
            await self._render_to_panel(text, buttons, event=event)
            return

        if data.startswith("pick_topic_page:"):
            _, role, chat_id_str, page_str = data.split(":")
            text, buttons = self.render_topic_picker(role, int(chat_id_str), int(page_str))
            await self._render_to_panel(text, buttons, event=event)
            return

        if data.startswith("pick_topic:"):
            _, role, chat_id_str, topic_id_str = data.split(":")
            chat_id = int(chat_id_str)
            topic_id = int(topic_id_str)
            chat = self.db.get_chat(chat_id)
            base_title = chat.title if chat else str(chat_id)
            acc_key = chat.account_key if chat else ""
            topic_title = ""
            if topic_id > 0:
                for t in self.db.list_forum_topics(chat_id):
                    if t.topic_id == topic_id:
                        topic_title = f" ▸ #{t.topic_id} {t.title}"
                        break
            full_title = f"{base_title}{topic_title}"
            if role == "src":
                self.db.add_source(chat_id, topic_id, full_title, account_key=acc_key)
            else:
                self.db.add_target(chat_id, topic_id, full_title, account_key=acc_key)
            text, buttons = self.render_routing_menu(
                notice=f"✅ Added {'Source' if role == 'src' else 'Target'}: **{full_title}**"
            )
            await self._render_to_panel(text, buttons, event=event)
            return

        if data == "routing:links":
            text, buttons = self.render_active_links()
            await self._render_to_panel(text, buttons, event=event)
            return

        if data.startswith("del_src:"):
            self.db.remove_source(int(data.split(":")[1]))
            text, buttons = self.render_active_links(notice="🗑️ Source removed.")
            await self._render_to_panel(text, buttons, event=event)
            return

        if data.startswith("del_dst:"):
            self.db.remove_target(int(data.split(":")[1]))
            text, buttons = self.render_active_links(notice="🗑️ Target removed.")
            await self._render_to_panel(text, buttons, event=event)
            return

        # 3. Stock Promos
        if data == "menu:promos":
            self._pending_input = None
            text, buttons = self.render_stock_promos()
            await self._render_to_panel(text, buttons, event=event)
            return

        if data == "promos:add":
            self._pending_input = "add_promo"
            text = (
                "📦 **Add Stock Promo**\n"
                "Send or forward a message/album here to save it permanently across all accounts."
            )
            buttons = [[Button.inline("⬅️ Back", b"menu:promos")]]
            await self._render_to_panel(text, buttons, event=event)
            return

        if data.startswith("promos:del:"):
            self.db.remove_promo(int(data.split(":")[2]))
            text, buttons = self.render_stock_promos(notice="🗑️ Stock promo removed.")
            await self._render_to_panel(text, buttons, event=event)
            return

        # 4. URL Whitelist
        if data == "menu:whitelist":
            self._pending_input = None
            text, buttons = self.render_url_whitelist()
            await self._render_to_panel(text, buttons, event=event)
            return

        if data == "whitelist:toggle":
            self.db.toggle_bool("url_whitelist_enabled")
            text, buttons = self.render_url_whitelist()
            await self._render_to_panel(text, buttons, event=event)
            return

        if data == "whitelist:add":
            self._pending_input = "add_whitelist"
            text = (
                "🛡️ **Add Whitelisted Domains**\n"
                "Send one or more domains/prefixes (e.g. `t.me/mychannel, example.com`)."
            )
            buttons = [[Button.inline("⬅️ Back", b"menu:whitelist")]]
            await self._render_to_panel(text, buttons, event=event)
            return

        if data.startswith("whitelist:del:"):
            raw_ref = data[len("whitelist:del:") :]
            removed_pat = (
                self.db.remove_whitelist_by_id(int(raw_ref))
                if raw_ref.isdigit()
                else (raw_ref if self.db.remove_whitelist_pattern(raw_ref) else None)
            )
            notice = f"🗑️ Removed `{_esc_code(removed_pat or raw_ref)}`."
            text, buttons = self.render_url_whitelist(notice=notice)
            await self._render_to_panel(text, buttons, event=event)
            return

    async def _safe_answer(self, event: Any, text: str) -> None:
        try:
            await event.answer(text, alert=False)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Panel Renderers (One-line description + Back button on every subpanel)
    # ------------------------------------------------------------------
    def render_main_menu(self, *, notice: str = "") -> tuple[str, list[list[Any]]]:
        master = self.db.is_master_enabled()
        fwd_mode = self.db.get_forwarding_mode()
        auto = self.db.get_bool("auto_promo_enabled", False)
        interval_str = format_duration(self.db.get_schedule_interval_seconds())
        mem_count = self.timed_forwarder.memory_count
        mem_limit = self.timed_forwarder.memory_limit
        targets_n = len(self.db.resolve_all_propagation_targets())
        folders = self.db.list_target_folders(enabled_only=True)
        staggered_total = sum(acc.dispatcher.pending_staggered_count for acc in self.accounts)

        paused_accts = [
            acc.name for acc in self.accounts if acc.rate_controller.is_circuit_breaker_open
        ]
        acct_status = (
            f"{len(self.accounts)} total (🛑 paused: {', '.join(paused_accts)})"
            if paused_accts
            else f"{len(self.accounts)} active"
        )

        mode_summary = (
            "⚡ **Instant** (forwards immediately, does not store)"
            if fwd_mode == "instant"
            else f"⏰ **Timed** (every `{interval_str}` | RAM buffer: `{mem_count}/{mem_limit}`)"
        )

        lines = [
            f"🤖 **Auto-Forwarder Control Panel v{__version__}**",
            "Scan forums/topics/groups/channels, check your targets, pick Instant or Timed mode, and post here.",
            "",
            f"• Status: **{'ACTIVE' if master else 'PAUSED'}** | Accounts: **{acct_status}**",
            f"• Mode: {mode_summary}",
            f"• Targets: **{targets_n}** chat(s)/topic(s) ({len(folders)} folder(s))"
            + (f" | ⏳ Staggered: **{staggered_total}**" if staggered_total else ""),
        ]
        if notice:
            lines.extend(["", notice])

        buttons = [
            [
                Button.inline(
                    f"{'🟢' if master else '🔴'} Master Switch: {'ON' if master else 'OFF'}",
                    b"toggle:master",
                )
            ],
            [
                Button.inline(
                    f"{'✅' if fwd_mode == 'instant' else '⬜'} ⚡ Instant Mode",
                    b"mode:instant",
                ),
                Button.inline(
                    f"{'✅' if fwd_mode == 'timed' else '⬜'} ⏰ Timed Mode",
                    b"mode:timed",
                ),
            ],
            [
                Button.inline(
                    f"💬 Auto-Promo: {'ON' if auto else 'OFF'}", b"toggle:auto"
                ),
                Button.inline("⏱️ Timed Settings (Freq & Last X)", b"menu:timed"),
            ],
            [Button.inline("🔍 1. Scan Chats & Topics", b"menu:sync")],
            [Button.inline("✅ 2. Select Targets & Sources", b"menu:routing")],
            [Button.inline("📦 3. Stock Promos", b"menu:promos")],
            [Button.inline("🛡️ 4. URL Whitelist", b"menu:whitelist")],
        ]
        return "\n".join(lines), buttons

    def render_scan_results(self, summary: SyncSummary) -> tuple[str, list[list[Any]]]:
        """Render initial scan summary with Forum Supergroup Topics visibly listed."""
        lines = [
            "🔍 **1. Scan Complete (Forums, Topics, Groups & Channels)**",
            "All accessible chats and forum topics are stored and ready for checkmark target selection.",
            "",
            f"• Accounts scanned: **{summary.accounts_synced}/{len(self.accounts)}**",
            f"• 🧵 Forum Supergroups: **{summary.forum_chats}** (**{summary.total_topics}** topics)",
            f"• 👥 Groups & Supergroups: **{summary.group_chats}**",
            f"• 📢 Channels: **{summary.channel_chats}**",
            f"• 📁 Telegram Folders: **{summary.total_folders}**",
            f"• ⏱️ Slow-Mode Groups Detected: **{summary.slowmode_chats}**",
        ]

        if summary.forum_topic_previews:
            lines.append("")
            lines.append("**Discovered Forum Topics:**")
            for forum_title, topic_labels in summary.forum_topic_previews[:8]:
                safe_forum = _esc_md(forum_title)
                if topic_labels:
                    preview_topics = ", ".join(_esc_md(lbl) for lbl in topic_labels[:6])
                    if len(topic_labels) > 6:
                        preview_topics += f" (+{len(topic_labels) - 6} more)"
                    lines.append(f"• 🧵 **{safe_forum}**: {preview_topics}")
                else:
                    lines.append(f"• 🧵 **{safe_forum}**: _(no topics returned)_")
            if len(summary.forum_topic_previews) > 8:
                lines.append(f"… and {len(summary.forum_topic_previews) - 8} more forum(s)")

        buttons = [
            [Button.inline("✅ Select Targets (Checkmarks)", b"chk:list:all:0")],
            [
                Button.inline("🧵 Browse Topics Only", b"chk:list:forums:0"),
                Button.inline("📁 Target Folders", b"routing:folders"),
            ],
            [Button.inline("🔄 Scan Again", b"menu:sync")],
            [Button.inline("⬅️ Back", b"menu:main")],
        ]
        return "\n".join(lines), buttons

    def render_checkmark_target_picker(
        self, category: str = "all", page: int = 0
    ) -> tuple[str, list[list[Any]]]:
        """Paginated ✅/⬜ checkmark target selector with forum topics visible inline."""
        items = self.db.list_selectable_target_items(category=category)
        total_pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(0, min(page, total_pages - 1))
        page_items = items[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]
        selected_count = len(self.db.list_targets(enabled_only=True))

        cat_label = CATEGORY_LABELS.get(category, "All")
        lines = [
            f"✅ **Select Targets — {cat_label}** (Page {page + 1}/{total_pages})",
            "Tap any forum topic, group, or channel below to toggle ✅/⬜ target storage.",
            "",
            f"• Selected Targets: **{selected_count}** | Showing **{len(items)}** scanned item(s)",
        ]
        if not items:
            lines.append("\n_Nothing scanned in this category yet. Run **1. Scan Chats & Topics** first._")

        buttons: list[list[Any]] = [
            [
                Button.inline(
                    f"{'• ' if category == 'all' else ''}All", b"chk:list:all:0"
                ),
                Button.inline(
                    f"{'• ' if category == 'forums' else ''}🧵 Topics", b"chk:list:forums:0"
                ),
                Button.inline(
                    f"{'• ' if category == 'groups' else ''}👥 Groups", b"chk:list:groups:0"
                ),
                Button.inline(
                    f"{'• ' if category == 'channels' else ''}📢 Channels",
                    b"chk:list:channels:0",
                ),
            ]
        ]

        acc_names = {acc.key: acc.name for acc in self.accounts}
        show_acc = len(self.accounts) > 1
        for item in page_items:
            mark = "✅" if item.selected else "⬜"
            if item.chat_type in ("forum_topic", "forum"):
                icon = "🧵"
            elif item.chat_type == "channel":
                icon = "📢"
            else:
                icon = "👥"
            cd_badge = f" [⏱️{format_duration(item.slowmode_seconds)}]" if item.slowmode_seconds > 0 else ""
            acc_badge = (
                f" ({acc_names[item.account_key][:8]})"
                if show_acc and item.account_key in acc_names
                else ""
            )
            label = f"{mark} {icon} {item.title[:26]}{acc_badge}{cd_badge}"
            cb = f"chk:tog:{category}:{page}:{item.chat_id}:{item.topic_id}".encode()
            buttons.append([Button.inline(label, cb)])

        nav: list[Any] = []
        if page > 0:
            nav.append(Button.inline("◀️ Prev", f"chk:list:{category}:{page - 1}".encode()))
        if page + 1 < total_pages:
            nav.append(Button.inline("Next ▶️", f"chk:list:{category}:{page + 1}".encode()))
        if nav:
            buttons.append(nav)

        if page_items:
            buttons.append(
                [
                    Button.inline("✅ Select Page", f"chk:allpage:{category}:{page}".encode()),
                    Button.inline("⬜ Clear Page", f"chk:clrpage:{category}:{page}".encode()),
                ]
            )

        buttons.append([Button.inline("⬅️ Back", b"menu:routing")])
        return "\n".join(lines), buttons

    def render_cooldown_status(self) -> tuple[str, list[list[Any]]]:
        """Show owner-configured slow-mode cooldowns and active staggered resends."""
        slowmode_map = self.db.get_chat_slowmode_map()
        lines = [
            "⏱️ **Group Cooldowns & Staggered Resends**",
            "Owner slow-mode cooldowns are tracked per chat; resends stagger automatically without blocking.",
            "",
        ]

        active_staggers: list[str] = []
        for acc in self.accounts:
            for cid, secs_left in acc.dispatcher.get_staggered_schedule().items():
                chat = self.db.get_chat(cid)
                title = chat.title if chat else str(cid)
                active_staggers.append(
                    f"• [{acc.name}] {title}: resending in **{format_duration(int(secs_left))}**"
                )

        if active_staggers:
            lines.append("**Pending Staggered Resends:**")
            lines.extend(active_staggers[:10])
            lines.append("")
        else:
            lines.append("• Pending Staggered Resends: **None**")

        if slowmode_map:
            lines.append("")
            lines.append("**Known Group Slow-Mode Cooldowns:**")
            for cid, sec in list(slowmode_map.items())[:12]:
                chat = self.db.get_chat(cid)
                title = chat.title if chat else str(cid)
                lines.append(f"• {title}: `{format_duration(sec)}`")
        else:
            lines.append("• Known Slow-Mode Groups: **None detected yet** (auto-learned on send)")

        buttons = [
            [Button.inline("🔄 Refresh", b"routing:cooldowns")],
            [Button.inline("⬅️ Back", b"menu:routing")],
        ]
        return "\n".join(lines), buttons

    def render_timed_settings(self, *, notice: str = "") -> tuple[str, list[list[Any]]]:
        interval_str = format_duration(self.db.get_schedule_interval_seconds())
        src_mode = self.db.get_schedule_source_mode()
        pool_order = self.db.get_promo_selection_mode()
        mem_limit = self.timed_forwarder.memory_limit
        mem_items = self.timed_forwarder.list_memory_promos()
        edit_sync = self.db.get_bool("edit_sync_enabled", True)
        del_sync = self.db.get_bool("delete_sync_enabled", True)
        last_run = self.db.get_schedule_last_run_at() or "Never"
        last_status = self.db.get_schedule_last_status()
        any_broken = any(acc.rate_controller.is_circuit_breaker_open for acc in self.accounts)

        lines = [
            "⏱️ **Timed Mode Settings (Frequency & Last-X Memory)**",
            "Configure how many recent messages to hold in memory (X) and how often to send them.",
            "",
            f"• Time Frequency: **{interval_str}**",
            f"• In-Memory Buffer (Last X): **{len(mem_items)}/{mem_limit}** _(clears on restart)_",
            f"• Source Mode: **{SOURCE_MODE_LABELS.get(src_mode, src_mode)}** | Order: **{pool_order}**",
            f"• Last Run: `{last_run}` — {last_status}",
        ]
        if mem_items:
            lines.append("")
            lines.append("**Buffered Messages:**")
            for item in mem_items[-5:]:
                lines.append(f"• `#{item.seq_id}` {item.preview}")
        if notice:
            lines.extend(["", notice])

        buttons = [
            [
                Button.inline(f"⏱️ Frequency: {interval_str}", b"timed:prompt_interval"),
                Button.inline(f"🧠 Keep Last X: {mem_limit}", b"timed:prompt_memory_limit"),
            ],
            [
                Button.inline("▶️ Run Now", b"timed:run_now"),
                Button.inline(f"🧹 Clear Memory ({len(mem_items)})", b"timed:clear_memory"),
            ],
            [
                Button.inline(
                    f"📡 Source: {SOURCE_MODE_LABELS.get(src_mode, src_mode)}",
                    b"timed:cycle_source_mode",
                ),
                Button.inline(f"🎲 Order: {pool_order}", b"timed:cycle_pool_order"),
            ],
            [
                Button.inline(
                    f"✏️ Edit Sync: {'ON' if edit_sync else 'OFF'}", b"timed:toggle_edit_sync"
                ),
                Button.inline(
                    f"🗑️ Delete Sync: {'ON' if del_sync else 'OFF'}", b"timed:toggle_delete_sync"
                ),
            ],
        ]
        if any_broken:
            buttons.append(
                [Button.inline("🔓 Reset PeerFlood Circuit Breaker", b"timed:reset_breaker")]
            )
        buttons.append([Button.inline("⬅️ Back", b"menu:main")])
        return "\n".join(lines), buttons

    def render_routing_menu(self, *, notice: str = "") -> tuple[str, list[list[Any]]]:
        sources = self.db.list_sources()
        targets = self.db.list_targets()
        folders = self.db.list_target_folders(enabled_only=True)
        resolved_n = len(self.db.resolve_all_propagation_targets())
        chats_n = len(self.db.list_chats())
        staggered_n = sum(acc.dispatcher.pending_staggered_count for acc in self.accounts)

        lines = [
            "✅ **2. Select Targets & Sources**",
            "Toggle targets with checkmarks (topics visible inline), pick folders, or inspect cooldowns.",
            "",
            f"• Scanned Chats: **{chats_n}** | Checked Targets: **{len(targets)}** | Target Folders: **{len(folders)}**",
            f"• Channel Sources: **{len(sources)}** | Total Active Destinations: **{resolved_n}**",
            f"• Pending Staggered Resends: **{staggered_n}**",
        ]
        if folders:
            lines.append(f"• Enabled Folders: `{', '.join(folders)}`")
        if notice:
            lines.extend(["", notice])

        buttons = [
            [Button.inline("✅ Select Targets (Checkmarks & Topics)", b"chk:list:all:0")],
            [
                Button.inline("📁 Target Folders", b"routing:folders"),
                Button.inline("⏱️ Cooldowns & Stagger", b"routing:cooldowns"),
            ],
            [
                Button.inline("➕ Add Channel Source", b"pick:src:0"),
                Button.inline("📋 Active Links", b"routing:links"),
            ],
            [Button.inline("⬅️ Back", b"menu:main")],
        ]
        return "\n".join(lines), buttons

    def render_folder_picker(self, *, notice: str = "") -> tuple[str, list[list[Any]]]:
        synced_folders = self.db.list_synced_folder_names()
        enabled_set = {f.lower() for f in self.db.list_target_folders(enabled_only=True)}

        lines = [
            "📁 **Multi-Account Target Folders**",
            "Toggle ✅/⬜ on Telegram folders to broadcast across every account containing that folder.",
            "",
        ]
        if not synced_folders:
            lines.append("_No folders scanned yet. Run **1. Scan Chats & Topics** first._")
        if notice:
            lines.extend(["", notice])

        buttons: list[list[Any]] = []
        for idx, fname in enumerate(synced_folders[:12]):
            entries = self.db.list_folder_chats(fname)
            acct_count = len({e.account_key for e in entries})
            mark = "✅" if fname.lower() in enabled_set else "⬜"
            buttons.append(
                [
                    Button.inline(
                        f"{mark} 📁 {fname[:24]} ({len(entries)} chats / {acct_count} accts)",
                        f"toggle_folder:{idx}".encode(),
                    )
                ]
            )
        buttons.append([Button.inline("⬅️ Back", b"menu:routing")])
        return "\n".join(lines), buttons

    def render_chat_picker(self, role: str, page: int) -> tuple[str, list[list[Any]]]:
        chats = self.db.list_chats()
        role_label = "Source" if role == "src" else "Target"
        total_pages = max(1, (len(chats) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(0, min(page, total_pages - 1))
        slice_chats = chats[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]

        text = (
            f"📂 **Select {role_label} Chat** (Page {page + 1}/{total_pages})\n"
            f"Choose a scanned chat to add as a {role_label.lower()}; forum groups open topic selection."
        )
        buttons: list[list[Any]] = []
        for c in slice_chats:
            icon = "🧵" if c.is_forum else ("📢" if c.chat_type == "channel" else "👥")
            buttons.append(
                [Button.inline(f"{icon} {c.title[:36]}", f"pick_chat:{role}:{c.chat_id}".encode())]
            )

        nav: list[Any] = []
        if page > 0:
            nav.append(Button.inline("◀️ Prev", f"pick:{role}:{page - 1}".encode()))
        if page + 1 < total_pages:
            nav.append(Button.inline("Next ▶️", f"pick:{role}:{page + 1}".encode()))
        if nav:
            buttons.append(nav)
        buttons.append([Button.inline("⬅️ Back", b"menu:routing")])
        return text, buttons

    def render_topic_picker(
        self, role: str, chat_id: int, page: int
    ) -> tuple[str, list[list[Any]]]:
        chat = self.db.get_chat(chat_id)
        title = chat.title if chat else str(chat_id)
        topics = self.db.list_forum_topics(chat_id)
        total_pages = max(1, (len(topics) + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(0, min(page, total_pages - 1))
        slice_topics = topics[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]

        text = (
            f"🧵 **Select Topic in {title}** (Page {page + 1}/{total_pages})\n"
            "Pick a specific forum topic or select the whole forum chat."
        )
        buttons: list[list[Any]] = [
            [Button.inline("🌐 Whole Forum (All Topics)", f"pick_topic:{role}:{chat_id}:0".encode())]
        ]
        for t in slice_topics:
            buttons.append(
                [
                    Button.inline(
                        f"#{t.topic_id} {t.title[:32]}",
                        f"pick_topic:{role}:{chat_id}:{t.topic_id}".encode(),
                    )
                ]
            )
        nav: list[Any] = []
        if page > 0:
            nav.append(
                Button.inline("◀️ Prev", f"pick_topic_page:{role}:{chat_id}:{page - 1}".encode())
            )
        if page + 1 < total_pages:
            nav.append(
                Button.inline("Next ▶️", f"pick_topic_page:{role}:{chat_id}:{page + 1}".encode())
            )
        if nav:
            buttons.append(nav)
        buttons.append([Button.inline("⬅️ Back", f"pick:{role}:0".encode())])
        return text, buttons

    def render_active_links(self, *, notice: str = "") -> tuple[str, list[list[Any]]]:
        sources = self.db.list_sources()
        targets = self.db.list_targets()
        routes = self.db.list_routes()
        folders = self.db.list_target_folders(enabled_only=True)

        lines = [
            "📋 **Active Targets & Sources**",
            "Review stored targets, folders, and routes, or tap an entry to remove it.",
            "",
        ]
        if folders:
            lines.append(f"• Target Folders: `{', '.join(folders)}`")
        if targets:
            lines.append(f"• Checked Targets ({len(targets)}):")
            for dst in targets[:10]:
                lines.append(f"  ✅ {dst.display_name}")
        if routes:
            lines.append("• Channel Routes:")
            for src, dst in routes[:10]:
                lines.append(f"  • {src.display_name} → {dst.display_name}")
        if not folders and not targets and not routes:
            lines.append("_No targets or routes configured yet._")

        if notice:
            lines.extend(["", notice])

        buttons: list[list[Any]] = []
        for s in sources[:5]:
            buttons.append(
                [Button.inline(f"🗑️ Src: {s.display_name[:30]}", f"del_src:{s.id}".encode())]
            )
        for t in targets[:5]:
            buttons.append(
                [Button.inline(f"🗑️ Dst: {t.display_name[:30]}", f"del_dst:{t.id}".encode())]
            )
        buttons.append([Button.inline("⬅️ Back", b"menu:routing")])
        return "\n".join(lines), buttons

    def render_stock_promos(self, *, notice: str = "") -> tuple[str, list[list[Any]]]:
        promos = self.db.list_promos()
        lines = [
            "📦 **3. Stock Promos**",
            "Optionally save permanent stock promos across all accounts (persists across restarts).",
            "",
            f"• Total Stock Promos: **{len(promos)}**",
        ]
        for p in promos[:10]:
            lines.append(f"• `#{p.id}` {p.preview or '[Media]'}")
        if notice:
            lines.extend(["", notice])

        buttons: list[list[Any]] = [[Button.inline("➕ Add Stock Promo", b"promos:add")]]
        for p in promos[:6]:
            buttons.append(
                [Button.inline(f"🗑️ Remove #{p.id}", f"promos:del:{p.id}".encode())]
            )
        buttons.append([Button.inline("⬅️ Back", b"menu:main")])
        return "\n".join(lines), buttons

    def render_url_whitelist(self, *, notice: str = "") -> tuple[str, list[list[Any]]]:
        enabled = self.db.is_url_whitelist_enabled()
        entries = self.db.list_whitelist_entries()
        lines = [
            "🛡️ **4. URL Whitelist**",
            "Strip non-whitelisted links while preserving UTF-16 message formatting entities.",
            "",
            f"• Filter: **{'ON' if enabled else 'OFF'}** | Allowed Patterns: **{len(entries)}**",
        ]
        for _, pat in entries[:12]:
            lines.append(f"• `{_esc_code(pat)}`")
        if notice:
            lines.extend(["", notice])

        buttons: list[list[Any]] = [
            [
                Button.inline(
                    f"🛡️ Whitelist: {'ON' if enabled else 'OFF'}", b"whitelist:toggle"
                ),
                Button.inline("➕ Add Pattern", b"whitelist:add"),
            ]
        ]
        for entry_id, pat in entries[:6]:
            buttons.append(
                [Button.inline(f"🗑️ {pat[:28]}", f"whitelist:del:{entry_id}".encode())]
            )
        buttons.append([Button.inline("⬅️ Back", b"menu:main")])
        return "\n".join(lines), buttons
