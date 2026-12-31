"""Unit tests for 4-account Instant (stateless) vs Timed (Last-X in-memory) modes & isolation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telethon.tl import types

from forwarder.config import load_config
from forwarder.db import Database, FolderChatRecord
from forwarder.handlers.admin_bot import AdminBotUI
from forwarder.handlers.forwarder import InstantForwarder
from forwarder.handlers.timed_forwarder import TimedForwarder
from forwarder.rate_limiter import AccountRuntime, AdaptiveRateController, ForwardDispatcher
from forwarder.telegram_sync import sync_all_accounts


def _make_account_runtime(index: int) -> tuple[AccountRuntime, list[tuple[int, str]]]:
    sent_log: list[tuple[int, str]] = []
    saved_log: list[str] = []
    next_id = [index * 1000]

    async def _send_message(target, message="", formatting_entities=None, **kwargs):
        next_id[0] += 1
        if target == "me":
            saved_log.append(str(message))
        else:
            sent_log.append((int(target), str(message)))
        return SimpleNamespace(
            id=next_id[0],
            chat_id=index * 10 if target == "me" else target,
            grouped_id=None,
            message=message,
            entities=formatting_entities or [],
            media=None,
        )

    async def _send_file(target, file, caption="", formatting_entities=None, **kwargs):
        next_id[0] += 1
        if target != "me":
            sent_log.append((int(target), f"MEDIA:{caption}"))
        return SimpleNamespace(id=next_id[0], chat_id=target)

    client = SimpleNamespace(
        send_message=AsyncMock(side_effect=_send_message),
        send_file=AsyncMock(side_effect=_send_file),
        get_messages=AsyncMock(return_value=None),
        get_me=AsyncMock(return_value=SimpleNamespace(id=index * 10, bot=False)),
        add_event_handler=lambda *a, **kw: None,
        saved_log=saved_log,
    )
    rc = AdaptiveRateController(
        global_rate=100.0, burst=100, per_chat_min_interval=0.0, per_chat_jitter=0.0
    )
    disp = ForwardDispatcher(rc, concurrency=2)
    runtime = AccountRuntime(
        key=f"acc_{index}",
        name=f"Account {index}",
        client=client,
        rate_controller=rc,
        dispatcher=disp,
        user_id=index * 10,
    )
    return runtime, sent_log


class TestMultiAccountConfig(unittest.TestCase):
    def test_loads_four_numbered_accounts_from_env(self) -> None:
        env = {
            "BOT_TOKEN": "123456:TOKEN",
            "ADMIN_ID": "999",
            "API_ID": "11111",
            "API_HASH": "shared_hash",
            "ACCOUNT_1_NAME": "Main",
            "ACCOUNT_1_SESSION": "sess_1",
            "ACCOUNT_2_NAME": "Promo2",
            "ACCOUNT_2_SESSION": "sess_2",
            "ACCOUNT_3_NAME": "Promo3",
            "ACCOUNT_3_API_ID": "33333",
            "ACCOUNT_3_API_HASH": "hash_3",
            "ACCOUNT_3_SESSION": "sess_3",
            "ACCOUNT_4_NAME": "Promo4",
            "ACCOUNT_4_SESSION": "sess_4",
        }
        cfg = load_config(env, load_dotenv_file=False)
        self.assertEqual(len(cfg.accounts), 4)
        self.assertEqual([a.name for a in cfg.accounts], ["Main", "Promo2", "Promo3", "Promo4"])
        self.assertEqual(cfg.accounts[2].api_id, 33333)
        self.assertEqual(cfg.accounts[3].api_id, 11111)


class TestFourAccountInstantAndTimedMemoryModes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmpdir.name) / "multi.db")
        self.db.connect()

        self.accounts: list[AccountRuntime] = []
        self.sent_by_acc: dict[str, list[tuple[int, str]]] = {}
        for i in range(1, 5):
            rt, log = _make_account_runtime(i)
            await rt.dispatcher.start()
            self.accounts.append(rt)
            self.sent_by_acc[rt.key] = log

        for i, acc in enumerate(self.accounts, start=1):
            self.db.replace_account_folders(
                acc.key,
                [
                    FolderChatRecord(acc.key, "Promos", -(i * 100 + 1), f"Group {i}A"),
                    FolderChatRecord(acc.key, "Promos", -(i * 100 + 2), f"Group {i}B"),
                ],
            )
        self.db.add_target_folder("Promos")

        self.bot = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(id=50)),
            edit_message=AsyncMock(return_value=True),
            delete_messages=AsyncMock(return_value=True),
            download_media=AsyncMock(return_value=b"fake-image-bytes"),
            add_event_handler=lambda *a, **kw: None,
        )
        self.forwarder = InstantForwarder(
            self.accounts[0].client,
            self.db,
            self.accounts[0].dispatcher,
            accounts=self.accounts,
            album_coalesce_seconds=0.05,
        )
        self.timed = TimedForwarder(
            self.accounts[0].client,
            self.db,
            self.accounts[0].dispatcher,
            self.forwarder,
        )
        self.ui = AdminBotUI(
            self.bot,
            self.accounts[0].client,
            self.db,
            self.accounts[0].dispatcher,
            self.timed,
            admin_id=12345,
            accounts=self.accounts,
            album_coalesce_seconds=0.05,
        )

    async def asyncTearDown(self) -> None:
        self.ui.cancel_pending_albums()
        await self.timed.stop()
        for acc in self.accounts:
            await acc.dispatcher.stop()
        self.db.close()
        self._tmpdir.cleanup()

    async def test_instant_mode_forwards_immediately_without_storing(self) -> None:
        self.db.set_bool("master_enabled", True)
        self.db.set_forwarding_mode("instant")

        await self.ui.on_message(
            SimpleNamespace(
                sender_id=12345,
                message=SimpleNamespace(
                    id=10,
                    grouped_id=None,
                    message="⚡ Instant Flash Offer",
                    entities=[],
                    media=None,
                ),
            )
        )

        # Forwarded immediately across all 4 accounts (8 chats total).
        for i in range(1, 5):
            self.assertEqual(
                self.sent_by_acc[f"acc_{i}"],
                [
                    (-(i * 100 + 1), "⚡ Instant Flash Offer"),
                    (-(i * 100 + 2), "⚡ Instant Flash Offer"),
                ],
            )
            # Nothing saved to Saved Messages ("me")!
            self.assertEqual(self.accounts[i - 1].client.saved_log, [])

        # Nothing stored in timed RAM buffer or SQLite promo_pool!
        self.assertEqual(self.timed.memory_count, 0)
        self.assertEqual(self.db.list_promos(), [])

    async def test_timed_mode_keeps_last_x_in_memory_and_rotates_on_schedule(self) -> None:
        self.db.set_bool("master_enabled", True)
        self.db.set_forwarding_mode("timed")

        # User sets X = 2 via UI prompt.
        cb_x = SimpleNamespace(
            sender_id=12345,
            data=b"timed:prompt_memory_limit",
            message_id=50,
            answer=AsyncMock(),
            edit=AsyncMock(),
        )
        await self.ui.on_callback(cb_x)
        await self.ui.on_message(
            SimpleNamespace(sender_id=12345, message=SimpleNamespace(id=11, message="2"))
        )
        self.assertEqual(self.timed.memory_limit, 2)

        # Send 3 messages to chat box -> only last 2 ("Msg B", "Msg C") stay in RAM!
        for mid, text in ((12, "Msg A"), (13, "Msg B"), (14, "Msg C")):
            await self.ui.on_message(
                SimpleNamespace(
                    sender_id=12345,
                    message=SimpleNamespace(
                        id=mid, grouped_id=None, message=text, entities=[], media=None
                    ),
                )
            )

        # Nothing forwarded yet before timed tick.
        for i in range(1, 5):
            self.assertEqual(self.sent_by_acc[f"acc_{i}"], [])
        self.assertEqual([m.preview for m in self.timed.list_memory_promos()], ["Msg B", "Msg C"])

        # Tick 1 sends Msg B across all 4 accounts; Tick 2 sends Msg C across all 4 accounts.
        r1 = await self.timed.run_now()
        r2 = await self.timed.run_now()
        self.assertEqual(r1.dispatched_jobs, 8)
        self.assertEqual(r2.dispatched_jobs, 8)
        for i in range(1, 5):
            texts = [txt for _, txt in self.sent_by_acc[f"acc_{i}"]]
            self.assertEqual(texts, ["Msg B", "Msg B", "Msg C", "Msg C"])

    async def test_circuit_breaker_on_account_2_does_not_block_accounts_1_3_4(self) -> None:
        self.db.set_bool("master_enabled", True)
        self.db.set_forwarding_mode("timed")

        await self.ui.on_message(
            SimpleNamespace(
                sender_id=12345,
                message=SimpleNamespace(
                    id=20, grouped_id=None, message="Promo Wave", entities=[], media=None
                ),
            )
        )

        self.accounts[1].rate_controller.on_peer_flood()
        res = await self.timed.run_now()
        self.assertEqual(res.dispatched_jobs, 6)
        self.assertEqual(len(self.sent_by_acc["acc_1"]), 2)
        self.assertEqual(len(self.sent_by_acc["acc_2"]), 0)
        self.assertEqual(len(self.sent_by_acc["acc_3"]), 2)
        self.assertEqual(len(self.sent_by_acc["acc_4"]), 2)

    async def test_sync_all_accounts_collects_dialogs_and_folders(self) -> None:
        async def _iter_dialogs_1():
            yield SimpleNamespace(
                id=-901,
                name="Group One",
                is_channel=True,
                is_group=True,
                entity=SimpleNamespace(title="Group One", forum=False, username=None),
            )

        async def _mock_call(request):
            return SimpleNamespace(
                filters=[
                    SimpleNamespace(
                        title=SimpleNamespace(text="VIP"),
                        include_peers=[types.PeerChannel(channel_id=901)],
                    )
                ]
            )

        acc1 = self.accounts[0]
        acc1.client = AsyncMock(side_effect=_mock_call)
        acc1.client.iter_dialogs = _iter_dialogs_1

        summary = await sync_all_accounts([acc1], self.db)
        self.assertEqual(summary.accounts_synced, 1)
        self.assertEqual(summary.total_chats, 1)
        self.assertIn("VIP", self.db.list_synced_folder_names())


if __name__ == "__main__":
    unittest.main()
