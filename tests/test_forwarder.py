"""Unit tests for Instant Live Forwarding, album coalescing, edit/delete sync, loop guards, and auth."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telethon.tl import types

from forwarder.db import Database
from forwarder.handlers.auto_reply import AutoReplyHandler
from forwarder.handlers.forwarder import InstantForwarder
from forwarder.handlers.timed_forwarder import TimedForwarder
from forwarder.main import SessionAuthError, verify_userbot_session
from forwarder.rate_limiter import AdaptiveRateController, ForwardDispatcher


def _make_userbot_mock() -> SimpleNamespace:
    next_id = [1000]

    async def _send_message(chat_id, **kwargs):
        next_id[0] += 1
        return SimpleNamespace(id=next_id[0], chat_id=chat_id, **kwargs)

    async def _send_file(chat_id, file, **kwargs):
        if isinstance(file, list):
            msgs = []
            for _ in file:
                next_id[0] += 1
                msgs.append(SimpleNamespace(id=next_id[0], chat_id=chat_id))
            return msgs
        next_id[0] += 1
        return SimpleNamespace(id=next_id[0], chat_id=chat_id)

    client = SimpleNamespace()
    client.send_message = AsyncMock(side_effect=_send_message)
    client.send_file = AsyncMock(side_effect=_send_file)
    client.edit_message = AsyncMock(return_value=True)
    client.delete_messages = AsyncMock(return_value=True)
    client.get_messages = AsyncMock(return_value=None)
    client.add_event_handler = lambda *a, **kw: None
    return client


class TestInstantForwarder(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmpdir.name) / "fwd.db")
        self.db.connect()
        self.db.set_bool("master_enabled", True)
        self.db.set_bool("live_enabled", True)

        self.userbot = _make_userbot_mock()
        rc = AdaptiveRateController(
            global_rate=100.0, burst=100, per_chat_min_interval=0.0, per_chat_jitter=0.0
        )
        self.dispatcher = ForwardDispatcher(rc, concurrency=3)
        await self.dispatcher.start()

        self.forwarder = InstantForwarder(
            self.userbot,
            self.db,
            self.dispatcher,
            album_coalesce_seconds=0.08,
        )

    async def asyncTearDown(self) -> None:
        self.forwarder.cancel_pending_albums()
        await self.dispatcher.stop()
        self.db.close()
        self._tmpdir.cleanup()

    async def test_single_message_0ms_forward_preserves_raw_message_and_entities(self) -> None:
        self.db.add_source(-100, 0, "Source")
        self.db.add_target(-200, 55, "Forum Topic Target")

        bold = types.MessageEntityBold(offset=0, length=5)
        msg = SimpleNamespace(
            id=10,
            chat_id=-100,
            out=False,
            grouped_id=None,
            message="Hello world",
            text="**Hello** world",  # Must NOT be used!
            entities=[bold],
            media=types.MessageMediaWebPage(webpage=types.WebPageEmpty(id=1)),
            reply_to=None,
        )
        event = SimpleNamespace(chat_id=-100, message=msg, out=False)

        futures = await self.forwarder.on_new_message(event)
        self.assertEqual(len(futures), 1)
        await asyncio.gather(*futures)

        self.userbot.send_message.assert_awaited_once()
        kwargs = self.userbot.send_message.await_args.kwargs
        self.assertEqual(kwargs["message"], "Hello world")
        self.assertEqual(kwargs["formatting_entities"], [bold])
        self.assertFalse(kwargs["link_preview"])
        self.assertEqual(kwargs["reply_to"], 55)
        self.assertIsNone(kwargs["parse_mode"])
        self.assertEqual(self.db.count_message_mappings(), 1)
        self.assertTrue(self.dispatcher.sent_ring.contains(-200, 1001))

    async def test_album_coalescing_dispatches_one_send_file_with_per_item_captions(self) -> None:
        self.db.add_source(-100, 0, "Source")
        self.db.add_target(-200, 0, "Target")

        p1 = types.MessageMediaPhoto(photo=types.PhotoEmpty(id=1))
        p2 = types.MessageMediaPhoto(photo=types.PhotoEmpty(id=2))
        e1 = [types.MessageEntityBold(offset=0, length=4)]

        m1 = SimpleNamespace(
            id=20, chat_id=-100, out=False, grouped_id=777, message="Item1", entities=e1, media=p1, reply_to=None
        )
        m2 = SimpleNamespace(
            id=21, chat_id=-100, out=False, grouped_id=777, message="", entities=[], media=p2, reply_to=None
        )

        await self.forwarder.on_new_message(SimpleNamespace(chat_id=-100, message=m1, out=False))
        await self.forwarder.on_new_message(SimpleNamespace(chat_id=-100, message=m2, out=False))
        # Not sent yet while coalescing window is active.
        self.assertEqual(self.userbot.send_file.await_count, 0)

        await asyncio.sleep(0.15)
        self.userbot.send_file.assert_awaited_once()
        kwargs = self.userbot.send_file.await_args.kwargs
        self.assertEqual(kwargs["file"], [p1, p2])
        self.assertEqual(kwargs["caption"], ["Item1", ""])
        self.assertEqual(kwargs["formatting_entities"], [e1, []])
        self.assertEqual(self.db.count_message_mappings(), 2)

    async def test_edit_and_batched_delete_sync_100_ids_per_rpc(self) -> None:
        self.db.add_source(-100, 0, "Source")
        self.db.add_target(-200, 0, "Target")

        # Save 250 mappings to verify delete batching into 100 + 100 + 50 RPCs.
        for i in range(1, 251):
            self.db.save_message_mapping(-100, i, -200, 5000 + i)

        # Mirror edit on message #1.
        edited = SimpleNamespace(
            id=1, chat_id=-100, message="Edited text", entities=[], media=None
        )
        edit_futs = await self.forwarder.on_message_edited(
            SimpleNamespace(chat_id=-100, message=edited)
        )
        await asyncio.gather(*edit_futs)
        self.userbot.edit_message.assert_awaited_once()
        self.assertEqual(self.userbot.edit_message.await_args.kwargs["text"], "Edited text")

        # Mirror 250 deletes -> 3 batched RPC calls (100, 100, 50) & DB mappings cleaned up.
        del_event = SimpleNamespace(chat_id=-100, deleted_ids=list(range(1, 251)))
        del_futs = await self.forwarder.on_message_deleted(del_event)
        await asyncio.gather(*del_futs)

        self.assertEqual(self.userbot.delete_messages.await_count, 3)
        batch_sizes = [len(call.args[1]) for call in self.userbot.delete_messages.await_args_list]
        self.assertEqual(batch_sizes, [100, 100, 50])
        self.assertEqual(self.db.count_message_mappings(), 0)

    async def test_loop_prevention_ring_buffer_and_outgoing_target_chat(self) -> None:
        # Even if a target chat is also configured as a source, loop guards must stop echo loops.
        self.db.add_source(-200, 0, "Loop Chat")
        self.db.add_target(-200, 0, "Loop Chat")
        self.db.add_target(-300, 0, "Other Target")

        self.dispatcher.sent_ring.add(-200, 88)
        ring_msg = SimpleNamespace(
            id=88, chat_id=-200, out=False, grouped_id=None, message="echo", entities=[], media=None, reply_to=None
        )
        f1 = await self.forwarder.on_new_message(SimpleNamespace(chat_id=-200, message=ring_msg, out=False))
        self.assertEqual(f1, [])

        outgoing_msg = SimpleNamespace(
            id=89, chat_id=-200, out=True, grouped_id=None, message="my send", entities=[], media=None, reply_to=None
        )
        f2 = await self.forwarder.on_new_message(SimpleNamespace(chat_id=-200, message=outgoing_msg, out=True))
        self.assertEqual(f2, [])

    async def test_auto_reply_cooldown_and_keywords(self) -> None:
        self.db.set_bool("auto_promo_enabled", True)
        self.db.set_setting("auto_promo_keywords", "price, promo")
        self.db.add_target(-500, 0, "Community")
        self.db.add_promo(999, 1, preview="Promo 1")

        promo_msg = SimpleNamespace(id=1, chat_id=999, grouped_id=None, message="Special Deal!", entities=[], media=None)
        self.userbot.get_messages = AsyncMock(return_value=promo_msg)

        now = [1000.0]
        timed = TimedForwarder(self.userbot, self.db, self.dispatcher, self.forwarder)
        auto = AutoReplyHandler(
            self.userbot,
            self.db,
            self.dispatcher,
            self.forwarder,
            timed,
            default_cooldown_seconds=300,
            clock=lambda: now[0],
        )

        # Non-matching keyword ignored.
        ev_miss = SimpleNamespace(
            chat_id=-500,
            message=SimpleNamespace(id=1, chat_id=-500, out=False, message="hello there", entities=[], reply_to=None),
        )
        self.assertEqual(await auto.on_incoming_message(ev_miss), [])

        # Matching keyword triggers reply.
        ev_hit = SimpleNamespace(
            chat_id=-500,
            message=SimpleNamespace(id=2, chat_id=-500, out=False, message="what is the price?", entities=[], reply_to=None),
        )
        futs = await auto.on_incoming_message(ev_hit)
        self.assertEqual(len(futs), 1)
        await asyncio.gather(*futs)
        self.assertEqual(self.userbot.send_message.await_count, 1)

        # Second matching message within cooldown is skipped.
        self.assertEqual(await auto.on_incoming_message(ev_hit), [])

        # After cooldown elapses, it fires again.
        now[0] += 301.0
        futs2 = await auto.on_incoming_message(ev_hit)
        self.assertEqual(len(futs2), 1)
        await asyncio.gather(*futs2)
        self.assertEqual(self.userbot.send_message.await_count, 2)


class TestNonInteractiveAuthVerification(unittest.IsolatedAsyncioTestCase):
    async def test_fails_fast_when_unauthorized_or_bot_account(self) -> None:
        unauth_client = SimpleNamespace(
            connect=AsyncMock(),
            is_user_authorized=AsyncMock(return_value=False),
            get_me=AsyncMock(),
        )
        with self.assertRaises(SessionAuthError):
            await verify_userbot_session(unauth_client)

        bot_client = SimpleNamespace(
            connect=AsyncMock(),
            is_user_authorized=AsyncMock(return_value=True),
            get_me=AsyncMock(return_value=SimpleNamespace(id=1, bot=True, username="fakebot")),
        )
        with self.assertRaises(SessionAuthError):
            await verify_userbot_session(bot_client)

        human_client = SimpleNamespace(
            connect=AsyncMock(),
            is_user_authorized=AsyncMock(return_value=True),
            get_me=AsyncMock(return_value=SimpleNamespace(id=42, bot=False, username="alice")),
        )
        me = await verify_userbot_session(human_client)
        self.assertEqual(me.id, 42)

    def test_process_lock_blocks_duplicate_instance_and_reclaims_stale_pid(self) -> None:
        from forwarder.main import InstanceLockError, ProcessLock

        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "forwarder.lock"

            # Stale dead PID gets reclaimed cleanly.
            lock_path.write_text("99999999", encoding="ascii")
            lock1 = ProcessLock(lock_path)
            lock1.acquire()
            try:
                # Re-acquiring from another lock object while active PID holds it raises.
                # Simulate another live PID (parent PID) holding the lockfile.
                import os

                lock_path.write_text(str(os.getppid()), encoding="ascii")
                lock2 = ProcessLock(lock_path)
                with self.assertRaises(InstanceLockError):
                    lock2.acquire()
            finally:
                lock_path.write_text(str(os.getpid()), encoding="ascii")
                lock1.release()
                self.assertFalse(lock_path.exists())


if __name__ == "__main__":
    unittest.main()
