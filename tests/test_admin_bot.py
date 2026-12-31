"""Unit tests for the button-first Admin Control Bot UI locked to ADMIN_ID."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from forwarder import __version__
from forwarder.db import ChatRecord, Database, ForumTopicRecord
from forwarder.handlers.admin_bot import AdminBotUI, MENU_BUTTON_TEXT
from forwarder.handlers.forwarder import InstantForwarder
from forwarder.handlers.timed_forwarder import TimedForwarder
from forwarder.rate_limiter import AdaptiveRateController, ForwardDispatcher


class TestAdminBotUI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmpdir.name) / "ui.db")
        self.db.connect()

        msg_counter = [100]

        async def _bot_send(chat_id, text, buttons=None, **kwargs):
            msg_counter[0] += 1
            return SimpleNamespace(id=msg_counter[0], chat_id=chat_id, text=text, buttons=buttons)

        self.bot = SimpleNamespace(
            send_message=AsyncMock(side_effect=_bot_send),
            edit_message=AsyncMock(return_value=True),
            delete_messages=AsyncMock(return_value=True),
            download_media=AsyncMock(return_value=None),
            add_event_handler=lambda *a, **kw: None,
        )
        self.userbot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(id=701, grouped_id=None)),
            send_file=AsyncMock(return_value=SimpleNamespace(id=702, grouped_id=None)),
            get_me=AsyncMock(return_value=SimpleNamespace(id=42, bot=False)),
            get_messages=AsyncMock(return_value=None),
        )
        rc = AdaptiveRateController(
            global_rate=4.0, burst=6, per_chat_min_interval=0.0, per_chat_jitter=0.0
        )
        self.dispatcher = ForwardDispatcher(rc, concurrency=1)
        await self.dispatcher.start()
        self.forwarder = InstantForwarder(self.userbot, self.db, self.dispatcher)
        self.timed = TimedForwarder(self.userbot, self.db, self.dispatcher, self.forwarder)
        self.ui = AdminBotUI(
            self.bot,
            self.userbot,
            self.db,
            self.dispatcher,
            self.timed,
            admin_id=12345,
        )

    async def asyncTearDown(self) -> None:
        await self.dispatcher.stop()
        self.db.close()
        self._tmpdir.cleanup()

    async def test_strict_admin_lock_blocks_unauthorized_users(self) -> None:
        unauth_msg = SimpleNamespace(
            sender_id=99999,
            message=SimpleNamespace(id=1, message="/start"),
        )
        await self.ui.on_message(unauth_msg)
        self.assertEqual(self.bot.send_message.await_count, 0)

        unauth_cb = SimpleNamespace(
            sender_id=99999,
            data=b"toggle:master",
            answer=AsyncMock(),
            edit=AsyncMock(),
        )
        await self.ui.on_callback(unauth_cb)
        unauth_cb.answer.assert_awaited_once()
        self.assertFalse(self.db.is_master_enabled())

    async def test_startup_version_bump_deletes_tracked_messages_and_posts_fresh_panel(self) -> None:
        self.db.set_setting("deployed_version", "0.9.0")
        self.db.track_ui_message(12345, 50, kind="panel")
        self.db.track_ui_message(12345, 49, kind="keyboard")

        bumped = await self.ui.handle_startup_version_bump()
        self.assertTrue(bumped)
        self.assertEqual(self.db.get_setting("deployed_version"), __version__)
        # Previous tracked messages deleted.
        self.bot.delete_messages.assert_any_await(12345, [49, 50])
        # Pinned keyboard + fresh main panel posted.
        self.assertEqual(self.bot.send_message.await_count, 2)
        panel_text = self.bot.send_message.await_args_list[1].args[1]
        self.assertIn(f"v{__version__}", panel_text)

    async def test_main_menu_pipeline_order_and_back_buttons(self) -> None:
        text, buttons = self.ui.render_main_menu()
        self.assertIn(f"v{__version__}", text)
        labels = [btn.text for row in buttons for btn in row]
        self.assertTrue(any("Master Switch" in lbl for lbl in labels))
        self.assertTrue(any("Instant Mode" in lbl for lbl in labels))
        self.assertTrue(any("Timed Mode" in lbl for lbl in labels))
        self.assertTrue(any("Auto-Promo" in lbl for lbl in labels))
        self.assertTrue(any("Timed Settings" in lbl for lbl in labels))
        # Bulk Link Updater must be completely removed.
        self.assertFalse(any("Link Updater" in lbl for lbl in labels))

        idx_1 = next(i for i, lbl in enumerate(labels) if "1. Scan Chats & Topics" in lbl)
        idx_2 = next(i for i, lbl in enumerate(labels) if "2. Select Targets & Sources" in lbl)
        idx_3 = next(i for i, lbl in enumerate(labels) if "3. Stock Promos" in lbl)
        idx_4 = next(i for i, lbl in enumerate(labels) if "4. URL Whitelist" in lbl)
        self.assertTrue(idx_1 < idx_2 < idx_3 < idx_4)

        # Verify every subpanel has a Back button.
        for renderer in (
            self.ui.render_timed_settings,
            self.ui.render_routing_menu,
            self.ui.render_checkmark_target_picker,
            self.ui.render_cooldown_status,
            self.ui.render_folder_picker,
            self.ui.render_active_links,
            self.ui.render_stock_promos,
            self.ui.render_url_whitelist,
        ):
            _, sub_buttons = renderer()
            sub_labels = [btn.text for row in sub_buttons for btn in row]
            self.assertIn("⬅️ Back", sub_labels)

    async def test_scan_displays_visible_topics_and_checkmark_picker_toggles_targets(self) -> None:
        from forwarder.telegram_sync import SyncSummary

        self.db.upsert_chats(
            [
                ChatRecord(-1001, "Crypto Hub", "supergroup", True, slowmode_seconds=60),
                ChatRecord(-1002, "VIP Lounge", "group", False, slowmode_seconds=300),
                ChatRecord(-1003, "Announcements", "channel", False),
            ]
        )
        self.db.replace_forum_topics(
            -1001,
            [ForumTopicRecord(-1001, 1, "General"), ForumTopicRecord(-1001, 12, "Promos")],
        )

        # Scan results panel visibly lists forum topics right away.
        summary = SyncSummary(
            total_chats=3,
            forum_chats=1,
            total_topics=2,
            group_chats=1,
            channel_chats=1,
            total_folders=1,
            slowmode_chats=2,
            accounts_synced=4,
            forum_topic_previews=(("Crypto Hub", ("#1 General", "#12 Promos")),),
        )
        scan_text, scan_btns = self.ui.render_scan_results(summary)
        self.assertIn("Crypto Hub", scan_text)
        self.assertIn("#1 General", scan_text)
        self.assertIn("#12 Promos", scan_text)
        self.assertTrue(any("Select Targets" in b.text for row in scan_btns for b in row))

        # Checkmark picker shows topics inline AND slowmode badges, and toggles cleanly.
        picker_text, picker_btns = self.ui.render_checkmark_target_picker("all", 0)
        btn_texts = [b.text for row in picker_btns for b in row]
        self.assertTrue(any("#12 Promos" in t and "⬜" in t for t in btn_texts))
        self.assertTrue(any("VIP Lounge" in t and "5m" in t for t in btn_texts))

        cb_toggle = SimpleNamespace(
            sender_id=12345,
            data=b"chk:tog:all:0:-1001:12",
            message_id=102,
            answer=AsyncMock(),
            edit=AsyncMock(),
        )
        await self.ui.on_callback(cb_toggle)
        targets = self.db.list_targets(enabled_only=True)
        self.assertEqual([(t.chat_id, t.topic_id) for t in targets], [(-1001, 12)])

        # Toggle again unselects it.
        await self.ui.on_callback(cb_toggle)
        self.assertEqual(self.db.list_targets(enabled_only=True), [])

    async def test_callback_data_under_64_bytes_for_emoji_folders_and_long_whitelist_urls(self) -> None:
        from forwarder.db import FolderChatRecord

        def _btn_data(btn):
            d = getattr(btn, "data", None)
            if d is not None:
                return d
            return getattr(getattr(btn, "type", None), "data", b"")

        emoji_folder = "🔥🚀💎 VIP Crypto Promo Channels Ultra Long Folder Name 2026 🎯"
        long_url = "https://sub.very-long-domain-name-for-promos.example.com/promo/campaign/1234567890"

        self.db.replace_account_folders(
            "acc_1", [FolderChatRecord("acc_1", emoji_folder, -1001, "Alpha_Group_*1*")]
        )
        self.db.add_whitelist_pattern(long_url)

        _, folder_btns = self.ui.render_folder_picker()
        for row in folder_btns:
            for btn in row:
                self.assertLessEqual(len(_btn_data(btn)), 64)

        # Toggle emoji folder via index callback -> enabled cleanly in SQLite!
        folder_cb_data = _btn_data(folder_btns[0][0])
        cb_f = SimpleNamespace(
            sender_id=12345,
            data=folder_cb_data,
            message_id=102,
            answer=AsyncMock(),
            edit=AsyncMock(),
        )
        await self.ui.on_callback(cb_f)
        self.assertEqual(self.db.list_target_folders(enabled_only=True), [emoji_folder])

        _, wl_btns = self.ui.render_url_whitelist()
        for row in wl_btns:
            for btn in row:
                self.assertLessEqual(len(_btn_data(btn)), 64)

        # Delete long whitelist entry via row ID callback -> removed cleanly!
        del_cb_data = next(
            _btn_data(btn)
            for row in wl_btns
            for btn in row
            if _btn_data(btn).startswith(b"whitelist:del:")
        )
        cb_w = SimpleNamespace(
            sender_id=12345,
            data=del_cb_data,
            message_id=102,
            answer=AsyncMock(),
            edit=AsyncMock(),
        )
        await self.ui.on_callback(cb_w)
        self.assertEqual(self.db.list_whitelist_patterns(), [])

    async def test_run_now_preserves_confirmation_panel_without_overwriting(self) -> None:
        from forwarder.entities import PreparedItem

        self.db.set_bool("master_enabled", True)
        self.db.set_forwarding_mode("timed")
        self.db.add_target(-200, 0, "Target")
        self.timed.remember_message([PreparedItem(text="Scheduled Promo", entities=())], "Scheduled Promo")
        self.timed.on_report = self.ui.report_broadcast_completion
        self.userbot.send_message = AsyncMock(return_value=SimpleNamespace(id=777))

        cb_run = SimpleNamespace(
            sender_id=12345,
            data=b"timed:run_now",
            message_id=102,
            answer=AsyncMock(),
            edit=AsyncMock(),
        )
        await self.ui.on_callback(cb_run)

        # Confirmation panel rendered by on_report must NOT be overwritten by timed settings!
        cb_run.edit.assert_not_awaited()
        sent_texts = [call.args[1] for call in self.bot.send_message.await_args_list]
        self.assertTrue(any("All Targets Confirmed" in t for t in sent_texts))

    async def test_start_pins_menu_and_prompt_flows_clean_transient_messages(self) -> None:
        # /start pins persistent keyboard and deletes /start message.
        await self.ui.on_message(
            SimpleNamespace(sender_id=12345, message=SimpleNamespace(id=5, message="/start"))
        )
        self.bot.delete_messages.assert_any_await(12345, [5])
        kb_markup = self.bot.send_message.await_args_list[0].kwargs["buttons"]
        self.assertTrue(kb_markup.persistent)
        self.assertTrue(kb_markup.resize)
        self.assertEqual(kb_markup.rows[0].buttons[0].text, MENU_BUTTON_TEXT)

        # Trigger interval prompt -> submit "30m" -> transient user input deleted.
        cb_prompt = SimpleNamespace(
            sender_id=12345,
            data=b"timed:prompt_interval",
            message_id=102,
            answer=AsyncMock(),
            edit=AsyncMock(),
        )
        await self.ui.on_callback(cb_prompt)
        await self.ui.on_message(
            SimpleNamespace(sender_id=12345, message=SimpleNamespace(id=6, message="30m"))
        )
        self.assertEqual(self.db.get_schedule_interval_seconds(), 1800)
        self.bot.delete_messages.assert_any_await(12345, [6])

        # Forum topic picker flow.
        self.db.upsert_chats([ChatRecord(-1009, "VIP Forum", "supergroup", True)])
        self.db.replace_forum_topics(-1009, [ForumTopicRecord(-1009, 12, "Signals")])
        cb_forum = SimpleNamespace(
            sender_id=12345,
            data=b"pick_chat:dst:-1009",
            message_id=102,
            answer=AsyncMock(),
            edit=AsyncMock(),
        )
        await self.ui.on_callback(cb_forum)
        self.assertIn("Select Topic", cb_forum.edit.await_args.args[0])

        cb_topic = SimpleNamespace(
            sender_id=12345,
            data=b"pick_topic:dst:-1009:12",
            message_id=102,
            answer=AsyncMock(),
            edit=AsyncMock(),
        )
        await self.ui.on_callback(cb_topic)
        targets = self.db.list_targets()
        self.assertEqual(len(targets), 1)
        self.assertEqual((targets[0].chat_id, targets[0].topic_id), (-1009, 12))


if __name__ == "__main__":
    unittest.main()
