"""Unit tests for Timed Scheduled Forwarding: source modes, no-overlap drain, backoff, and pruning."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telethon.tl import types

from forwarder.db import Database
from forwarder.handlers.forwarder import InstantForwarder
from forwarder.handlers.timed_forwarder import TimedForwarder
from forwarder.rate_limiter import AdaptiveRateController, ForwardDispatcher


class TestTimedForwarder(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db = Database(Path(self._tmpdir.name) / "sched.db")
        self.db.connect()
        self.db.set_bool("master_enabled", True)
        self.db.set_bool("schedule_enabled", True)

        self.sent_texts: list[str] = []
        self.sent_albums: list[list[str]] = []
        next_id = [500]

        async def _send_message(chat_id, message="", **kwargs):
            next_id[0] += 1
            self.sent_texts.append(f"{chat_id}:{message}")
            return SimpleNamespace(id=next_id[0], chat_id=chat_id)

        async def _send_file(chat_id, file, caption="", **kwargs):
            if isinstance(file, list):
                self.sent_albums.append(list(caption))
                res = []
                for _ in file:
                    next_id[0] += 1
                    res.append(SimpleNamespace(id=next_id[0], chat_id=chat_id))
                return res
            next_id[0] += 1
            self.sent_texts.append(f"{chat_id}:{caption}")
            return SimpleNamespace(id=next_id[0], chat_id=chat_id)

        self.userbot = SimpleNamespace(
            send_message=AsyncMock(side_effect=_send_message),
            send_file=AsyncMock(side_effect=_send_file),
            get_messages=AsyncMock(return_value=None),
        )
        rc = AdaptiveRateController(
            global_rate=100.0, burst=100, per_chat_min_interval=0.0, per_chat_jitter=0.0
        )
        self.dispatcher = ForwardDispatcher(rc, concurrency=2)
        await self.dispatcher.start()

        self.forwarder = InstantForwarder(self.userbot, self.db, self.dispatcher)
        self.timed = TimedForwarder(self.userbot, self.db, self.dispatcher, self.forwarder)

    async def asyncTearDown(self) -> None:
        await self.timed.stop()
        await self.dispatcher.stop()
        self.db.close()
        self._tmpdir.cleanup()

    async def test_stock_mode_round_robin_auto_prunes_deleted_promos_and_persists_last_run(self) -> None:
        self.db.set_schedule_source_mode("stock")
        self.db.add_target(-200, 0, "Target")
        p_dead = self.db.add_promo(999, 1, preview="Deleted Promo")
        p_live = self.db.add_promo(999, 2, preview="Live Promo")

        async def _get_messages(chat_id, ids=None, **kwargs):
            if ids == 1:
                return None  # Simulates deleted promo in Telegram
            if ids == 2:
                return SimpleNamespace(id=2, chat_id=999, grouped_id=None, message="Buy Now!", entities=[], media=None)
            return None

        self.userbot.get_messages = AsyncMock(side_effect=_get_messages)

        res = await self.timed.run_now()
        self.assertFalse(res.had_error)
        self.assertEqual(res.pruned_promos, 1)
        self.assertEqual(res.dispatched_jobs, 1)
        self.assertEqual(self.sent_texts, ["-200:Buy Now!"])
        # Dead promo was auto-removed; live promo remains.
        remaining_ids = [p.id for p in self.db.list_promos()]
        self.assertNotIn(p_dead.id, remaining_ids)
        self.assertIn(p_live.id, remaining_ids)
        self.assertTrue(bool(self.db.get_schedule_last_run_at()))

    async def test_latest_and_both_modes_forward_latest_album_and_stock_promo(self) -> None:
        self.db.add_source(-100, 0, "News Channel")
        self.db.add_target(-200, 0, "Target")
        self.db.add_promo(999, 5, preview="Stock Promo")
        self.db.set_schedule_source_mode("both")

        p1 = types.MessageMediaPhoto(photo=types.PhotoEmpty(id=1))
        p2 = types.MessageMediaPhoto(photo=types.PhotoEmpty(id=2))

        async def _get_messages(chat_id, ids=None, limit=None, **kwargs):
            if chat_id == 999 and ids == 5:
                return SimpleNamespace(id=5, chat_id=999, grouped_id=None, message="Stock #5", entities=[], media=None)
            if chat_id == -100:
                return [
                    SimpleNamespace(id=31, chat_id=-100, grouped_id=888, message="", entities=[], media=p2, reply_to=None),
                    SimpleNamespace(id=30, chat_id=-100, grouped_id=888, message="Latest Album", entities=[], media=p1, reply_to=None),
                ]
            return []

        self.userbot.get_messages = AsyncMock(side_effect=_get_messages)

        res = await self.timed.run_now()
        self.assertEqual(res.dispatched_jobs, 2)
        self.assertEqual(self.sent_texts, ["-200:Stock #5"])
        self.assertEqual(self.sent_albums, [["Latest Album", ""]])

    async def test_cycles_never_overlap_in_flight_queue_drain(self) -> None:
        self.db.set_schedule_source_mode("stock")
        self.db.add_target(-200, 0, "Target")
        self.db.add_promo(999, 10, preview="Slow Promo")

        active_sends = [0]
        max_concurrent = [0]

        async def _slow_send(chat_id, message="", **kwargs):
            active_sends[0] += 1
            max_concurrent[0] = max(max_concurrent[0], active_sends[0])
            await asyncio.sleep(0.06)
            active_sends[0] -= 1
            return SimpleNamespace(id=1, chat_id=chat_id)

        self.userbot.send_message = AsyncMock(side_effect=_slow_send)
        self.userbot.get_messages = AsyncMock(
            return_value=SimpleNamespace(id=10, chat_id=999, grouped_id=None, message="Slow", entities=[], media=None)
        )

        # Launch two run_now calls simultaneously; second must wait until first drains completely.
        r1, r2 = await asyncio.gather(self.timed.run_now(), self.timed.run_now())
        self.assertEqual(r1.dispatched_jobs, 1)
        self.assertEqual(r2.dispatched_jobs, 1)
        self.assertEqual(max_concurrent[0], 1)

    async def test_exponential_backoff_on_failures_resets_on_recovery(self) -> None:
        self.db.add_source(-100, 0, "Broken Source")
        self.db.add_target(-200, 0, "Target")
        self.db.set_schedule_source_mode("latest")

        self.userbot.get_messages = AsyncMock(side_effect=RuntimeError("RPC timeout"))
        r1 = await self.timed.run_now()
        self.assertTrue(r1.had_error)
        self.assertEqual(self.timed.consecutive_errors, 1)
        b1 = self.timed.compute_backoff_seconds()

        r2 = await self.timed.run_now()
        self.assertTrue(r2.had_error)
        self.assertEqual(self.timed.consecutive_errors, 2)
        b2 = self.timed.compute_backoff_seconds()
        self.assertEqual(b2, b1 * 2)

        # Recovery resets consecutive_errors & backoff to 0.
        self.userbot.get_messages = AsyncMock(return_value=[])
        r3 = await self.timed.run_now()
        self.assertFalse(r3.had_error)
        self.assertEqual(self.timed.consecutive_errors, 0)
        self.assertEqual(self.timed.compute_backoff_seconds(), 0.0)


if __name__ == "__main__":
    unittest.main()
