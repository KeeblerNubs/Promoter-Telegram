"""Unit tests for visual progress bar, 100% confirmation message, and failure log compilation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telethon.errors import ChatWriteForbiddenError

from forwarder.db import Database, EndpointRecord
from forwarder.entities import PreparedItem
from forwarder.handlers.admin_bot import AdminBotUI
from forwarder.handlers.forwarder import InstantForwarder
from forwarder.handlers.timed_forwarder import TimedForwarder
from forwarder.progress import DeliveryOutcome, monitor_broadcast_futures, render_progress_bar
from forwarder.rate_limiter import AccountRuntime, AdaptiveRateController, DispatchPriority, ForwardDispatcher


class TestVisualProgressAndLogs(unittest.IsolatedAsyncioTestCase):
    def test_render_progress_bar_percentages(self) -> None:
        self.assertEqual(render_progress_bar(0, 0), ("[░░░░░░░░░░░░] 0%", 0))
        self.assertEqual(render_progress_bar(0, 4), ("[░░░░░░░░░░░░] 0%", 0))
        self.assertEqual(render_progress_bar(2, 4), ("[██████░░░░░░] 50%", 50))
        self.assertEqual(render_progress_bar(3, 4), ("[█████████░░░] 75%", 75))
        self.assertEqual(render_progress_bar(4, 4), ("[████████████] 100%", 100))

    async def test_100_percent_success_sends_confirmation_without_error_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp) / "logs"
            db = Database(Path(tmp) / "p1.db")
            db.connect()
            db.set_bool("master_enabled", True)
            db.set_forwarding_mode("instant")
            db.add_target(-1001, 0, "Group Alpha", account_key="acc_1")
            db.add_target(-1002, 0, "Group Beta", account_key="acc_1")

            userbot = SimpleNamespace(
                send_message=AsyncMock(return_value=SimpleNamespace(id=500)),
                send_file=AsyncMock(return_value=SimpleNamespace(id=501)),
                add_event_handler=lambda *a, **kw: None,
            )
            bot = SimpleNamespace(
                send_message=AsyncMock(return_value=SimpleNamespace(id=99)),
                edit_message=AsyncMock(return_value=True),
                send_file=AsyncMock(return_value=SimpleNamespace(id=100)),
                delete_messages=AsyncMock(return_value=True),
                download_media=AsyncMock(return_value=None),
                add_event_handler=lambda *a, **kw: None,
            )
            rc = AdaptiveRateController(
                global_rate=100.0,
                burst=100,
                per_chat_min_interval=0.0,
                per_chat_jitter=0.0,
                max_sends_per_minute=0,
            )
            disp = ForwardDispatcher(rc, concurrency=2)
            await disp.start()
            try:
                acc = AccountRuntime("acc_1", "Account 1", userbot, rc, disp, user_id=10)
                fwd = InstantForwarder(userbot, db, disp, accounts=[acc])
                timed = TimedForwarder(userbot, db, disp, fwd, logs_dir=logs_dir)
                ui = AdminBotUI(bot, userbot, db, disp, timed, admin_id=12345, accounts=[acc])

                await ui.on_message(
                    SimpleNamespace(
                        sender_id=12345,
                        message=SimpleNamespace(
                            id=1, grouped_id=None, message="Hello all!", entities=[], media=None
                        ),
                    )
                )

                # Confirmation message posted with 100% progress bar; NO log file compiled/uploaded.
                all_rendered = [
                    call.args[1] for call in bot.send_message.await_args_list
                ] + [
                    call.args[2] for call in bot.edit_message.await_args_list
                ]
                self.assertTrue(any("All Targets Confirmed" in txt and "100%" in txt for txt in all_rendered))
                self.assertEqual(bot.send_file.await_count, 0)
                self.assertFalse(logs_dir.exists())
            finally:
                await disp.stop()
                db.close()

    async def test_partial_failure_compiles_detailed_log_file_and_uploads_to_admin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logs_dir = Path(tmp) / "logs"
            db = Database(Path(tmp) / "p2.db")
            db.connect()
            db.set_bool("master_enabled", True)
            db.set_forwarding_mode("instant")

            async def _send_msg(chat_id, **kwargs):
                if chat_id == -1003:
                    raise ChatWriteForbiddenError(request=None)
                return SimpleNamespace(id=700)

            userbot = SimpleNamespace(
                send_message=AsyncMock(side_effect=_send_msg),
                send_file=AsyncMock(return_value=SimpleNamespace(id=701)),
                add_event_handler=lambda *a, **kw: None,
            )
            bot = SimpleNamespace(
                send_message=AsyncMock(return_value=SimpleNamespace(id=99)),
                edit_message=AsyncMock(return_value=True),
                send_file=AsyncMock(return_value=SimpleNamespace(id=101)),
                delete_messages=AsyncMock(return_value=True),
                download_media=AsyncMock(return_value=None),
                add_event_handler=lambda *a, **kw: None,
            )
            rc = AdaptiveRateController(
                global_rate=100.0,
                burst=100,
                per_chat_min_interval=0.0,
                per_chat_jitter=0.0,
                max_sends_per_minute=0,
            )
            disp = ForwardDispatcher(rc, concurrency=2)
            await disp.start()
            try:
                acc = AccountRuntime("acc_1", "Account 1", userbot, rc, disp, user_id=10)
                fwd = InstantForwarder(userbot, db, disp, accounts=[acc])
                timed = TimedForwarder(userbot, db, disp, fwd, logs_dir=logs_dir)
                ui = AdminBotUI(bot, userbot, db, disp, timed, admin_id=12345, accounts=[acc])

                targets = [
                    EndpointRecord(1, -1001, 0, "Alpha", True, account_key="acc_1"),
                    EndpointRecord(2, -1002, 0, "Beta", True, account_key="acc_1"),
                    EndpointRecord(3, -1003, 0, "Locked Chat", True, account_key="acc_1"),
                    EndpointRecord(4, -1004, 0, "Delta", True, account_key="acc_1"),
                ]
                outcomes: list[DeliveryOutcome] = []
                futs = fwd.dispatch_prepared_items(
                    [PreparedItem(text="Promo!", entities=())],
                    targets,
                    priority=DispatchPriority.FORWARD,
                    outcomes=outcomes,
                )
                progress_snapshots: list[str] = []
                report = await monitor_broadcast_futures(
                    futs,
                    outcomes,
                    mode_label="Instant Mode",
                    preview="Promo!",
                    on_progress=lambda txt: _capture(progress_snapshots, txt),
                    logs_dir=logs_dir,
                    min_update_interval=0.0,
                )
                await ui.report_broadcast_completion(report)

                self.assertFalse(report.all_pushed)
                self.assertEqual(report.sent, 3)
                self.assertEqual(report.skipped, 1)
                self.assertEqual(report.success_percent, 75)
                self.assertEqual(report.progress_bar, "[█████████░░░] 75%")
                self.assertTrue(len(progress_snapshots) >= 2)
                self.assertIsNotNone(report.log_file_path)
                self.assertTrue(report.log_file_path.exists())

                log_content = report.log_file_path.read_text(encoding="utf-8")
                self.assertIn("Locked Chat", log_content)
                self.assertIn("ChatWriteForbiddenError", log_content)
                self.assertIn("75%", log_content)

                # Bot uploaded compiled .log file to ADMIN_ID!
                bot.send_file.assert_awaited_once()
                self.assertEqual(bot.send_file.await_args.args[0], 12345)
                self.assertEqual(
                    bot.send_file.await_args.kwargs["file"], str(report.log_file_path)
                )
            finally:
                await disp.stop()
                db.close()


async def _capture(sink: list[str], text: str) -> None:
    sink.append(text)


if __name__ == "__main__":
    unittest.main()
