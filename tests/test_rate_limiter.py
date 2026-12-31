"""Unit tests for AdaptiveRateController, SentRingBuffer, and ForwardDispatcher."""

from __future__ import annotations

import asyncio
import unittest

from telethon.errors import (
    ChannelPrivateError,
    ChatAdminRequiredError,
    ChatRestrictedError,
    ChatWriteForbiddenError,
    FloodWaitError,
    PeerFloodError,
    SlowModeWaitError,
    UserBannedInChannelError,
)

from forwarder.rate_limiter import (
    AdaptiveRateController,
    DispatchPriority,
    ForwardDispatcher,
    SentRingBuffer,
)


def _make_wait_error(cls: type, seconds: int) -> Exception:
    err = cls(request=None, capture=seconds)
    err.seconds = seconds
    return err


class TestSentRingBuffer(unittest.TestCase):
    def test_evicts_oldest_entries_at_capacity(self) -> None:
        buf = SentRingBuffer(max_size=3)
        buf.add(-100, 1)
        buf.add(-100, 2)
        buf.add(-100, 3)
        self.assertTrue(buf.contains(-100, 1))
        buf.add(-100, 4)
        self.assertFalse(buf.contains(-100, 1))
        self.assertTrue(buf.contains(-100, 4))
        self.assertEqual(len(buf), 3)


class TestAdaptiveRateControllerAndDispatcher(unittest.IsolatedAsyncioTestCase):
    def test_aimd_flood_wait_halving_slow_mode_and_recovery(self) -> None:
        now = [100.0]
        rc = AdaptiveRateController(
            global_rate=4.0,
            burst=6,
            per_chat_min_interval=1.2,
            per_chat_jitter=0.0,
            peer_flood_pause_seconds=900,
            clock=lambda: now[0],
        )

        # SlowModeWait applies per-chat cooldown WITHOUT slashing global rate.
        rc.on_slow_mode_wait(-100, 12)
        self.assertAlmostEqual(rc.current_rate, 4.0)

        # FloodWait halves global rate down to floor 0.5.
        rc.on_flood_wait(-100, 5)
        self.assertAlmostEqual(rc.current_rate, 2.0)
        rc.on_flood_wait(-100, 5)
        self.assertAlmostEqual(rc.current_rate, 1.0)
        rc.on_flood_wait(-100, 5)
        self.assertAlmostEqual(rc.current_rate, 0.5)
        rc.on_flood_wait(-100, 5)
        self.assertAlmostEqual(rc.current_rate, 0.5)

        # 10 consecutive clean sends recover +0.25 msg/s.
        for _ in range(9):
            rc.on_success(-100)
        self.assertAlmostEqual(rc.current_rate, 0.5)
        rc.on_success(-100)
        self.assertAlmostEqual(rc.current_rate, 0.75)

    async def test_priority_ordering_forward_over_edit_delete_auto_background(self) -> None:
        rc = AdaptiveRateController(
            global_rate=100.0,
            burst=100,
            per_chat_min_interval=0.0,
            per_chat_jitter=0.0,
        )
        dispatcher = ForwardDispatcher(rc, concurrency=1)
        order: list[str] = []
        gate = asyncio.Event()

        await dispatcher.start()
        try:
            # Block the single worker briefly so all priorities queue up before draining.
            blocker = dispatcher.enqueue(
                priority=DispatchPriority.FORWARD,
                chat_id=1,
                action=gate.wait,
                description="blocker",
            )
            await asyncio.sleep(0.02)

            async def _record(label: str) -> str:
                order.append(label)
                return label

            f_bg = dispatcher.enqueue(
                priority=DispatchPriority.BACKGROUND,
                chat_id=2,
                action=lambda: _record("BACKGROUND"),
            )
            f_auto = dispatcher.enqueue(
                priority=DispatchPriority.AUTO_REPLY,
                chat_id=3,
                action=lambda: _record("AUTO_REPLY"),
            )
            f_del = dispatcher.enqueue(
                priority=DispatchPriority.DELETE,
                chat_id=4,
                action=lambda: _record("DELETE"),
            )
            f_edit = dispatcher.enqueue(
                priority=DispatchPriority.EDIT,
                chat_id=5,
                action=lambda: _record("EDIT"),
            )
            f_fwd = dispatcher.enqueue(
                priority=DispatchPriority.FORWARD,
                chat_id=6,
                action=lambda: _record("FORWARD"),
            )

            gate.set()
            await asyncio.gather(blocker, f_bg, f_auto, f_del, f_edit, f_fwd)
            self.assertEqual(order, ["FORWARD", "EDIT", "DELETE", "AUTO_REPLY", "BACKGROUND"])
        finally:
            await dispatcher.stop()

    async def test_flood_wait_requeue_and_peer_flood_circuit_breaker_alert(self) -> None:
        alerts: list[str] = []

        async def _on_alert(msg: str) -> None:
            alerts.append(msg)

        async def _fast_sleep(_seconds: float) -> None:
            await asyncio.sleep(0)

        rc = AdaptiveRateController(
            global_rate=4.0,
            burst=10,
            per_chat_min_interval=0.0,
            per_chat_jitter=0.0,
            peer_flood_pause_seconds=900,
            sleep=_fast_sleep,
        )
        dispatcher = ForwardDispatcher(
            rc,
            concurrency=2,
            max_flood_retry_seconds=60,
            max_flood_retries=2,
            on_alert=_on_alert,
        )
        # Override _schedule_requeue to run immediately on next tick for fast deterministic test.
        orig_requeue = dispatcher._schedule_requeue
        dispatcher._schedule_requeue = lambda job, _delay: orig_requeue(job, 0.01)  # type: ignore[method-assign]

        await dispatcher.start()
        try:
            attempts = [0]

            async def _flaky_action() -> str:
                attempts[0] += 1
                if attempts[0] == 1:
                    raise _make_wait_error(FloodWaitError, 5)
                return "recovered"

            res = await dispatcher.enqueue(
                priority=DispatchPriority.FORWARD,
                chat_id=-100,
                action=_flaky_action,
                description="flaky-send",
            )
            self.assertEqual(res, "recovered")
            self.assertEqual(attempts[0], 2)
            self.assertAlmostEqual(rc.current_rate, 2.0)

            # PeerFloodError trips circuit breaker & notifies ADMIN_ID via on_alert.
            async def _peer_flood_action() -> None:
                raise PeerFloodError(request=None)

            await dispatcher.enqueue(
                priority=DispatchPriority.FORWARD,
                chat_id=-200,
                action=_peer_flood_action,
                description="peer-flood-test",
            )
            await asyncio.sleep(0.02)
            self.assertTrue(rc.is_circuit_breaker_open)
            self.assertGreater(rc.pause_remaining_seconds, 800)
            self.assertEqual(len(alerts), 1)
            self.assertIn("PeerFloodError", alerts[0])
        finally:
            await dispatcher.stop()

    async def test_permanent_send_errors_skipped_gracefully(self) -> None:
        rc = AdaptiveRateController(
            global_rate=4.0, burst=10, per_chat_min_interval=0.0, per_chat_jitter=0.0
        )
        dispatcher = ForwardDispatcher(rc, concurrency=2)
        await dispatcher.start()
        try:
            for idx, err_cls in enumerate(
                (
                    ChatWriteForbiddenError,
                    ChannelPrivateError,
                    UserBannedInChannelError,
                    ChatAdminRequiredError,
                    ChatRestrictedError,
                )
            ):
                async def _raise_perm(cls: type = err_cls) -> None:
                    raise cls(request=None)

                res = await dispatcher.enqueue(
                    priority=DispatchPriority.FORWARD,
                    chat_id=-300 - idx,
                    action=_raise_perm,
                    description=err_cls.__name__,
                )
                self.assertIsNone(res)

            self.assertEqual(dispatcher.stats.skipped_permanent, 5)
            # Permanent errors must NOT slash the global rate.
            self.assertAlmostEqual(rc.current_rate, 4.0)
        finally:
            await dispatcher.stop()

    async def test_long_owner_slowmode_wait_staggers_resend_without_slashing_global_rate(self) -> None:
        learned: list[tuple[int, int]] = []
        rc = AdaptiveRateController(
            global_rate=4.0,
            burst=10,
            per_chat_min_interval=0.0,
            per_chat_jitter=0.0,
            sleep=lambda _s: asyncio.sleep(0),
        )
        dispatcher = ForwardDispatcher(
            rc,
            concurrency=2,
            max_flood_retry_seconds=60,
            max_slowmode_retry_seconds=3600,
            max_slowmode_retries=3,
            on_slowmode_learned=lambda cid, sec: learned.append((cid, sec)),
        )
        # Speed up timer firing for deterministic test execution.
        orig_stagger = dispatcher._schedule_staggered_for_chat
        dispatcher._schedule_staggered_for_chat = (
            lambda job, _delay: orig_stagger(job, 0.01)
        )  # type: ignore[method-assign]

        await dispatcher.start()
        try:
            attempts = [0]

            async def _slowmode_group_send() -> str:
                attempts[0] += 1
                if attempts[0] == 1:
                    # 5-minute owner slow-mode (> 60s flood limit, must still stagger & resend!).
                    raise _make_wait_error(SlowModeWaitError, 300)
                return "resent-after-slowmode"

            res = await dispatcher.enqueue(
                priority=DispatchPriority.FORWARD,
                chat_id=-777,
                action=_slowmode_group_send,
                description="slowmode-300s",
            )
            self.assertEqual(res, "resent-after-slowmode")
            self.assertEqual(attempts[0], 2)
            # Global rate NOT slashed on SlowModeWaitError, and 300s learned for chat -777.
            self.assertAlmostEqual(rc.current_rate, 4.0)
            self.assertEqual(rc.get_chat_slowmode(-777), 300)
            self.assertEqual(learned, [(-777, 300)])
            self.assertGreaterEqual(dispatcher.stats.staggered_resends, 1)
        finally:
            await dispatcher.stop()

    async def test_rolling_per_minute_cap_and_inter_send_jitter(self) -> None:
        now = [1000.0]
        sleeps: list[float] = []

        async def _fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            now[0] += seconds

        rc = AdaptiveRateController(
            global_rate=10.0,
            burst=10,
            per_chat_min_interval=0.0,
            per_chat_jitter=0.0,
            max_sends_per_minute=2,
            send_jitter_min=0.2,
            send_jitter_max=0.2,
            clock=lambda: now[0],
            sleep=_fake_sleep,
            rng=lambda a, _b: a,
        )

        # First two sends succeed immediately with 0.2s jitter each.
        await rc._acquire_global_token()
        await rc._acquire_global_token()
        self.assertEqual(sleeps, [0.2, 0.2])

        # Third send hits the rolling 60s cap (2/min) and sleeps until the oldest ages out.
        await rc._acquire_global_token()
        self.assertTrue(any(s >= 59.0 for s in sleeps))


if __name__ == "__main__":
    unittest.main()
