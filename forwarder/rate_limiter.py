"""Adaptive AIMD rate controller, cooldown-staggered resend scheduler, and prioritized ForwardDispatcher."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import deque
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Awaitable, Callable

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

logger = logging.getLogger(__name__)

PERMANENT_SEND_ERRORS = (
    ChatWriteForbiddenError,
    ChannelPrivateError,
    UserBannedInChannelError,
    ChatAdminRequiredError,
    ChatRestrictedError,
)

AlertCallback = Callable[[str], Awaitable[None]]
SlowModeLearnedCallback = Callable[[int, int], None]


class DispatchPriority(IntEnum):
    """Outbound task priority levels: FORWARD > EDIT > DELETE > AUTO_REPLY > BACKGROUND."""

    FORWARD = 1
    EDIT = 2
    DELETE = 3
    AUTO_REPLY = 4
    BACKGROUND = 5


class SentRingBuffer:
    """Bounded O(1) ring buffer tracking recently sent (chat_id, msg_id) pairs."""

    def __init__(self, max_size: int = 5000) -> None:
        self._max_size = max(1, int(max_size))
        self._queue: deque[tuple[int, int]] = deque()
        self._items: set[tuple[int, int]] = set()

    def add(self, chat_id: int, msg_id: int) -> None:
        key = (int(chat_id), int(msg_id))
        if key in self._items:
            return
        if len(self._queue) >= self._max_size:
            evicted = self._queue.popleft()
            self._items.discard(evicted)
        self._queue.append(key)
        self._items.add(key)

    def add_many(self, chat_id: int, msg_ids: list[int]) -> None:
        for msg_id in msg_ids:
            self.add(chat_id, msg_id)

    def contains(self, chat_id: int, msg_id: int) -> bool:
        return (int(chat_id), int(msg_id)) in self._items

    def __len__(self) -> int:
        return len(self._items)


@dataclass
class DispatcherStats:
    dispatched: int = 0
    succeeded: int = 0
    skipped_permanent: int = 0
    flood_waits: int = 0
    slow_mode_waits: int = 0
    staggered_resends: int = 0
    peer_floods: int = 0
    failed: int = 0


@dataclass
class AccountRuntime:
    """Isolated runtime bundle for a single Telegram userbot account."""

    key: str
    name: str
    client: Any
    rate_controller: AdaptiveRateController
    dispatcher: ForwardDispatcher
    user_id: int = 0


class AdaptiveRateController:
    """Adaptive AIMD token bucket with per-chat owner slow-mode tracking and PeerFlood circuit breaker."""

    MIN_GLOBAL_RATE = 0.5
    RECOVERY_STEP = 0.25
    RECOVERY_WINDOW = 10

    def __init__(
        self,
        *,
        global_rate: float = 1.0,
        burst: int = 2,
        per_chat_min_interval: float = 1.5,
        per_chat_jitter: float = 0.25,
        max_sends_per_minute: int = 30,
        send_jitter_min: float = 0.0,
        send_jitter_max: float = 0.0,
        peer_flood_pause_seconds: int = 900,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self.max_global_rate = max(self.MIN_GLOBAL_RATE, float(global_rate))
        self.current_rate = self.max_global_rate
        self.burst = max(1, int(burst))
        self.per_chat_min_interval = max(0.0, float(per_chat_min_interval))
        self.per_chat_jitter = max(0.0, float(per_chat_jitter))
        self.max_sends_per_minute = max(0, int(max_sends_per_minute))
        self.send_jitter_min = max(0.0, float(send_jitter_min))
        self.send_jitter_max = max(self.send_jitter_min, float(send_jitter_max))
        self.peer_flood_pause_seconds = max(1, int(peer_flood_pause_seconds))

        self._clock = clock
        self._sleep = sleep
        self._rng = rng

        self._tokens: float = float(self.burst)
        self._last_refill: float = self._clock()
        self._consecutive_clean: int = 0
        self._paused_until: float = 0.0
        # Rolling 60s window enforcing human-safe per-account sends/minute ceiling.
        self._minute_window: deque[float] = deque()

        self._bucket_lock = asyncio.Lock()
        self._chat_locks: dict[int, asyncio.Lock] = {}
        self._chat_next_allowed: dict[int, float] = {}
        # Learned/scanned group owner slow-mode intervals per chat (seconds).
        self._chat_slowmode_seconds: dict[int, int] = {}

    def get_chat_lock(self, chat_id: int) -> asyncio.Lock:
        lock = self._chat_locks.get(chat_id)
        if lock is None:
            lock = asyncio.Lock()
            self._chat_locks[chat_id] = lock
        return lock

    def set_chat_slowmode(self, chat_id: int, seconds: int) -> None:
        """Record an owner-configured slow-mode cooldown for a group/supergroup."""
        sec = max(0, int(seconds))
        if sec > 0:
            self._chat_slowmode_seconds[int(chat_id)] = sec
        else:
            self._chat_slowmode_seconds.pop(int(chat_id), None)

    def get_chat_slowmode(self, chat_id: int) -> int:
        return self._chat_slowmode_seconds.get(int(chat_id), 0)

    def load_slowmode_map(self, mapping: dict[int, int]) -> None:
        for cid, sec in mapping.items():
            if sec > 0:
                self._chat_slowmode_seconds[int(cid)] = int(sec)

    def get_chat_cooldown_remaining(self, chat_id: int) -> float:
        """Seconds remaining until `chat_id` is eligible for its next send."""
        next_allowed = self._chat_next_allowed.get(int(chat_id), 0.0)
        return max(0.0, next_allowed - self._clock())

    @property
    def is_circuit_breaker_open(self) -> bool:
        return self._paused_until > self._clock()

    @property
    def pause_remaining_seconds(self) -> float:
        return max(0.0, self._paused_until - self._clock())

    def reset_circuit_breaker(self) -> None:
        self._paused_until = 0.0

    def _refill_locked(self, now: float) -> None:
        elapsed = max(0.0, now - self._last_refill)
        self._last_refill = now
        self._tokens = min(float(self.burst), self._tokens + elapsed * self.current_rate)

    async def wait_if_paused(self) -> None:
        while True:
            remaining = self.pause_remaining_seconds
            if remaining <= 0:
                return
            await self._sleep(min(remaining, 1.0))

    async def _acquire_global_token(self) -> None:
        while True:
            await self.wait_if_paused()
            wait_seconds = 0.0
            jitter_seconds = 0.0
            async with self._bucket_lock:
                now = self._clock()
                # Prune expired timestamps outside the rolling 60-second window.
                if self.max_sends_per_minute > 0:
                    cutoff = now - 60.0
                    while self._minute_window and self._minute_window[0] <= cutoff:
                        self._minute_window.popleft()
                    if len(self._minute_window) >= self.max_sends_per_minute:
                        wait_seconds = max(0.05, 60.0 - (now - self._minute_window[0]))

                if wait_seconds <= 0.0:
                    self._refill_locked(now)
                    if self._tokens >= 1.0:
                        self._tokens -= 1.0
                        if self.max_sends_per_minute > 0:
                            self._minute_window.append(now)
                        if self.send_jitter_max > 0.0:
                            jitter_seconds = self._rng(self.send_jitter_min, self.send_jitter_max)
                        break
                    needed = 1.0 - self._tokens
                    wait_seconds = needed / max(self.MIN_GLOBAL_RATE, self.current_rate)
            await self._sleep(wait_seconds)

        if jitter_seconds > 0.0:
            await self._sleep(jitter_seconds)

    async def wait_chat_slot(self, chat_id: int) -> None:
        """Wait for per-chat cooldown / minimum interval and a global AIMD token."""
        await self.wait_if_paused()
        now = self._clock()
        next_allowed = self._chat_next_allowed.get(chat_id, 0.0)
        if next_allowed > now:
            await self._sleep(next_allowed - now)
        await self._acquire_global_token()

    def mark_chat_sent(self, chat_id: int) -> None:
        """Enforce max(per_chat_min_interval, owner_slowmode_seconds) + jitter after a send."""
        jitter = self._rng(0.0, self.per_chat_jitter) if self.per_chat_jitter > 0 else 0.0
        owner_cooldown = float(self._chat_slowmode_seconds.get(int(chat_id), 0))
        spacing = max(self.per_chat_min_interval, owner_cooldown)
        now = self._clock()
        self._chat_next_allowed[chat_id] = max(
            self._chat_next_allowed.get(chat_id, 0.0),
            now + spacing + jitter,
        )

    def on_success(self, chat_id: int) -> None:
        """Record a clean send and recover +0.25 msg/s after every 10 consecutive clean sends."""
        self.mark_chat_sent(chat_id)
        self._consecutive_clean += 1
        if self._consecutive_clean >= self.RECOVERY_WINDOW:
            self._consecutive_clean = 0
            if self.current_rate < self.max_global_rate:
                self.current_rate = min(
                    self.max_global_rate,
                    round(self.current_rate + self.RECOVERY_STEP, 4),
                )
                logger.info(
                    "Adaptive rate recovered to %.2f msg/s (max %.2f)",
                    self.current_rate,
                    self.max_global_rate,
                )

    def on_flood_wait(self, chat_id: int, seconds: int) -> float:
        """Halve global rate (down to 0.5 msg/s) and apply per-chat cooldown."""
        self._consecutive_clean = 0
        self.current_rate = max(self.MIN_GLOBAL_RATE, round(self.current_rate / 2.0, 4))
        jitter = self._rng(0.25, 1.0) if self.per_chat_jitter > 0 else 0.0
        delay = float(max(1, seconds)) + jitter
        now = self._clock()
        self._chat_next_allowed[chat_id] = max(
            self._chat_next_allowed.get(chat_id, 0.0),
            now + delay,
        )
        logger.warning(
            "FloodWait (%ss) on chat %s: global rate halved to %.2f msg/s, cooldown %.1fs",
            seconds,
            chat_id,
            self.current_rate,
            delay,
        )
        return delay

    def on_slow_mode_wait(self, chat_id: int, seconds: int) -> float:
        """Apply per-chat cooldown and learn group slow-mode WITHOUT slashing global send rate."""
        wait_s = max(1, int(seconds))
        # Learn/expand known slow-mode interval for this chat so future waves stagger automatically.
        prev = self._chat_slowmode_seconds.get(int(chat_id), 0)
        if wait_s > prev:
            self._chat_slowmode_seconds[int(chat_id)] = wait_s

        jitter = self._rng(0.5, 2.0) if self.per_chat_jitter > 0 else 0.0
        delay = float(wait_s) + jitter
        now = self._clock()
        self._chat_next_allowed[chat_id] = max(
            self._chat_next_allowed.get(chat_id, 0.0),
            now + delay,
        )
        logger.warning(
            "SlowModeWait (%ss) on chat %s: staggered resend in %.1fs (global rate kept at %.2f msg/s)",
            seconds,
            chat_id,
            delay,
            self.current_rate,
        )
        return delay

    def on_peer_flood(self) -> float:
        """Trip Account Safety Circuit Breaker and pause all outbound dispatch."""
        self._consecutive_clean = 0
        self.current_rate = self.MIN_GLOBAL_RATE
        pause = float(self.peer_flood_pause_seconds)
        self._paused_until = max(self._paused_until, self._clock() + pause)
        logger.error(
            "PeerFloodError circuit breaker tripped: pausing all outbound dispatch for %.0fs",
            pause,
        )
        return pause


@dataclass(order=True)
class _DispatchJob:
    priority: int
    seq: int
    chat_id: int = field(compare=False)
    action: Callable[[], Awaitable[Any]] | None = field(compare=False)
    description: str = field(compare=False)
    future: asyncio.Future[Any] | None = field(compare=False)
    flood_retries: int = field(default=0, compare=False)
    slowmode_retries: int = field(default=0, compare=False)
    defer_on_cooldown: bool = field(default=False, compare=False)
    outcome: Any | None = field(default=None, compare=False)
    is_sentinel: bool = field(default=False, compare=False)


class ForwardDispatcher:
    """Prioritized async worker pool with non-blocking cooldown-staggered resends."""

    # Cooldowns longer than this threshold are staggered asynchronously so workers never block.
    STAGGER_DEFER_THRESHOLD_SECONDS = 3.0

    def __init__(
        self,
        rate_controller: AdaptiveRateController,
        *,
        concurrency: int = 5,
        max_flood_retry_seconds: int = 60,
        max_flood_retries: int = 2,
        max_slowmode_retry_seconds: int = 3600,
        max_slowmode_retries: int = 3,
        ring_buffer_size: int = 5000,
        on_alert: AlertCallback | None = None,
        on_slowmode_learned: SlowModeLearnedCallback | None = None,
    ) -> None:
        self.rate_controller = rate_controller
        self.concurrency = max(1, int(concurrency))
        self.max_flood_retry_seconds = max(0, int(max_flood_retry_seconds))
        self.max_flood_retries = max(0, int(max_flood_retries))
        self.max_slowmode_retry_seconds = max(0, int(max_slowmode_retry_seconds))
        self.max_slowmode_retries = max(0, int(max_slowmode_retries))
        self.sent_ring = SentRingBuffer(max_size=ring_buffer_size)
        self.on_alert = on_alert
        self.on_slowmode_learned = on_slowmode_learned
        self.stats = DispatcherStats()

        self._queue: asyncio.PriorityQueue[_DispatchJob] = asyncio.PriorityQueue()
        self._seq: int = 0
        self._workers: list[asyncio.Task[None]] = []
        self._pending_timers: set[asyncio.TimerHandle] = set()
        # Tracks latest staggered resend per chat_id so resends never pile up for the same group.
        self._staggered_by_chat: dict[int, tuple[asyncio.TimerHandle, float]] = {}
        self._running = False
        self._in_flight: int = 0

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def queue_size(self) -> int:
        return self._queue.qsize()

    @property
    def in_flight_count(self) -> int:
        return self._in_flight

    @property
    def pending_staggered_count(self) -> int:
        return len(self._staggered_by_chat)

    def get_staggered_schedule(self) -> dict[int, float]:
        """Return {chat_id: seconds_until_resend} for currently staggered chats."""
        now = self.rate_controller._clock()
        return {
            cid: max(0.0, fire_at - now)
            for cid, (_, fire_at) in self._staggered_by_chat.items()
        }

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._workers = [
            asyncio.create_task(self._worker_loop(idx), name=f"dispatcher-worker-{idx}")
            for idx in range(self.concurrency)
        ]
        logger.info(
            "ForwardDispatcher started (%d workers, rate=%.2f msg/s, burst=%d, max_slowmode=%ds)",
            self.concurrency,
            self.rate_controller.current_rate,
            self.rate_controller.burst,
            self.max_slowmode_retry_seconds,
        )

    async def stop(self) -> None:
        if not self._running:
            return
        self._running = False

        for handle in list(self._pending_timers):
            handle.cancel()
        self._pending_timers.clear()
        for handle, _ in list(self._staggered_by_chat.values()):
            handle.cancel()
        self._staggered_by_chat.clear()

        for _ in self._workers:
            self._seq += 1
            await self._queue.put(
                _DispatchJob(
                    priority=999,
                    seq=self._seq,
                    chat_id=0,
                    action=None,
                    description="shutdown",
                    future=None,
                    is_sentinel=True,
                )
            )

        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
            self._workers.clear()

        while not self._queue.empty():
            item = self._queue.get_nowait()
            if not item.is_sentinel and item.future is not None and not item.future.done():
                item.future.cancel()
            self._queue.task_done()

        logger.info("ForwardDispatcher stopped.")

    def enqueue(
        self,
        *,
        priority: DispatchPriority,
        chat_id: int,
        action: Callable[[], Awaitable[Any]],
        description: str = "",
        stagger_offset: float = 0.0,
        defer_on_cooldown: bool = False,
        outcome: Any | None = None,
    ) -> asyncio.Future[Any]:
        """Enqueue an outbound job; automatically staggers onto a timer if chat is in cooldown."""
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        if not self._running:
            future.set_exception(RuntimeError("ForwardDispatcher is not running."))
            return future

        cid = int(chat_id)
        self._seq += 1
        job = _DispatchJob(
            priority=int(priority),
            seq=self._seq,
            chat_id=cid,
            action=action,
            description=description,
            future=future,
            defer_on_cooldown=defer_on_cooldown,
            outcome=outcome,
        )

        # If this chat is already under an owner slow-mode cooldown, stagger cleanly without blocking workers.
        cooldown_left = self.rate_controller.get_chat_cooldown_remaining(cid)
        total_delay = cooldown_left + max(0.0, float(stagger_offset))
        if cooldown_left >= self.STAGGER_DEFER_THRESHOLD_SECONDS or stagger_offset > 0.0:
            self.stats.staggered_resends += 1
            if defer_on_cooldown and total_delay >= self.STAGGER_DEFER_THRESHOLD_SECONDS:
                if outcome is not None:
                    outcome.status = "staggered"
                    outcome.reason = f"Deferred {int(round(total_delay))}s on group cooldown"
                bg_future: asyncio.Future[Any] = loop.create_future()
                job.future = bg_future
                self._schedule_staggered_for_chat(job, total_delay)
                future.set_result("staggered")
                return future
            self._schedule_staggered_for_chat(job, total_delay)
            return future

        self._queue.put_nowait(job)
        return future

    def _schedule_requeue(self, job: _DispatchJob, delay: float) -> None:
        loop = asyncio.get_running_loop()
        holder: list[asyncio.TimerHandle] = []

        def _requeue() -> None:
            if holder:
                self._pending_timers.discard(holder[0])
            if not self._running:
                if job.future is not None and not job.future.done():
                    job.future.cancel()
                return
            self._seq += 1
            job.seq = self._seq
            self._queue.put_nowait(job)

        handle = loop.call_later(max(0.0, delay), _requeue)
        holder.append(handle)
        self._pending_timers.add(handle)

    def _schedule_staggered_for_chat(self, job: _DispatchJob, delay: float) -> None:
        """Schedule a staggered resend for `job.chat_id`, superseding any older pending resend."""
        loop = asyncio.get_running_loop()
        cid = job.chat_id

        prev = self._staggered_by_chat.pop(cid, None)
        if prev is not None:
            prev_handle, _ = prev
            prev_handle.cancel()
            self._pending_timers.discard(prev_handle)

        fire_at = self.rate_controller._clock() + max(0.0, delay)
        holder: list[asyncio.TimerHandle] = []

        def _fire() -> None:
            if holder:
                self._pending_timers.discard(holder[0])
                existing = self._staggered_by_chat.get(cid)
                if existing and existing[0] is holder[0]:
                    self._staggered_by_chat.pop(cid, None)
            if not self._running:
                if job.future is not None and not job.future.done():
                    job.future.cancel()
                return
            self._seq += 1
            job.seq = self._seq
            self._queue.put_nowait(job)

        handle = loop.call_later(max(0.0, delay), _fire)
        holder.append(handle)
        self._pending_timers.add(handle)
        self._staggered_by_chat[cid] = (handle, fire_at)
        logger.info(
            "Staggered '%s' for chat %s in %.1fs.", job.description, cid, max(0.0, delay)
        )

    async def _send_alert(self, message: str) -> None:
        if self.on_alert is None:
            return
        try:
            await self.on_alert(message)
        except Exception:
            logger.exception("Failed to send admin alert from dispatcher.")

    async def _worker_loop(self, worker_idx: int) -> None:
        while True:
            job = await self._queue.get()
            if job.is_sentinel or job.action is None or job.future is None:
                self._queue.task_done()
                return

            if job.future.cancelled():
                self._queue.task_done()
                continue

            self._in_flight += 1
            try:
                await self._execute_job(job)
            except asyncio.CancelledError:
                if not job.future.done():
                    job.future.cancel()
                raise
            except Exception as exc:
                logger.exception(
                    "Unexpected worker-%d error during '%s'", worker_idx, job.description
                )
                if not job.future.done():
                    job.future.set_exception(exc)
            finally:
                self._in_flight -= 1
                self._queue.task_done()

    async def _execute_job(self, job: _DispatchJob) -> None:
        chat_lock = self.rate_controller.get_chat_lock(job.chat_id)
        async with chat_lock:
            await self.rate_controller.wait_chat_slot(job.chat_id)
            self.stats.dispatched += 1
            try:
                result = await job.action()
            except FloodWaitError as fw:
                self.stats.flood_waits += 1
                wait_s = int(getattr(fw, "seconds", 0) or 0)
                delay = self.rate_controller.on_flood_wait(job.chat_id, wait_s)
                if (
                    wait_s <= self.max_flood_retry_seconds
                    and job.flood_retries < self.max_flood_retries
                ):
                    job.flood_retries += 1
                    logger.info(
                        "Re-queuing '%s' after FloodWait (%ss, retry %d/%d)",
                        job.description,
                        wait_s,
                        job.flood_retries,
                        self.max_flood_retries,
                    )
                    self._schedule_requeue(job, delay)
                    return
                self.stats.failed += 1
                if job.outcome is not None:
                    job.outcome.status = "failed"
                    job.outcome.reason = f"FloodWaitError ({wait_s}s) exceeded retry budget"
                if not job.future.done():
                    job.future.set_result(None)
                return

            except SlowModeWaitError as sm:
                self.stats.slow_mode_waits += 1
                wait_s = int(getattr(sm, "seconds", 0) or 0)
                delay = self.rate_controller.on_slow_mode_wait(job.chat_id, wait_s)
                if self.on_slowmode_learned is not None and wait_s > 0:
                    try:
                        self.on_slowmode_learned(job.chat_id, wait_s)
                    except Exception:
                        pass

                if (
                    wait_s <= self.max_slowmode_retry_seconds
                    and job.slowmode_retries < self.max_slowmode_retries
                ):
                    job.slowmode_retries += 1
                    self.stats.staggered_resends += 1
                    spread = self.pending_staggered_count * 0.75
                    if (
                        job.defer_on_cooldown
                        and delay >= self.STAGGER_DEFER_THRESHOLD_SECONDS
                    ):
                        if job.outcome is not None:
                            job.outcome.status = "staggered"
                            job.outcome.reason = f"SlowModeWaitError ({wait_s}s) — staggered resend"
                        orig_future = job.future
                        job.future = asyncio.get_running_loop().create_future()
                        self._schedule_staggered_for_chat(job, delay + spread)
                        if orig_future is not None and not orig_future.done():
                            orig_future.set_result("staggered")
                        return
                    self._schedule_staggered_for_chat(job, delay + spread)
                    return
                self.stats.failed += 1
                if job.outcome is not None:
                    job.outcome.status = "failed"
                    job.outcome.reason = f"SlowModeWaitError ({wait_s}s) exceeded retry budget"
                if not job.future.done():
                    job.future.set_result(None)
                return

            except PeerFloodError:
                self.stats.peer_floods += 1
                self.stats.failed += 1
                pause_s = self.rate_controller.on_peer_flood()
                if job.outcome is not None:
                    job.outcome.status = "failed"
                    job.outcome.reason = f"PeerFloodError (account paused {int(pause_s)}s)"
                alert_text = (
                    "⚠️ **Account Safety Circuit Breaker Triggered**\n\n"
                    f"Telegram returned `PeerFloodError` while running `{job.description}` "
                    f"(chat `{job.chat_id}`).\n"
                    f"All outbound dispatch is paused for **{int(pause_s)}s**."
                )
                asyncio.create_task(self._send_alert(alert_text))
                if not job.future.done():
                    job.future.set_result(None)
                return

            except PERMANENT_SEND_ERRORS as exc:
                self.stats.skipped_permanent += 1
                if job.outcome is not None:
                    job.outcome.status = "skipped"
                    job.outcome.reason = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    "Skipping permanent send error (%s) on chat %s for '%s'",
                    type(exc).__name__,
                    job.chat_id,
                    job.description,
                )
                if not job.future.done():
                    job.future.set_result(None)
                return

            except Exception as exc:
                self.stats.failed += 1
                if job.outcome is not None:
                    job.outcome.status = "failed"
                    job.outcome.reason = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    "Dispatch job '%s' on chat %s failed: %s: %s",
                    job.description,
                    job.chat_id,
                    type(exc).__name__,
                    exc,
                )
                if not job.future.done():
                    job.future.set_result(None)
                return

            self.rate_controller.on_success(job.chat_id)
            self.stats.succeeded += 1
            if job.outcome is not None:
                job.outcome.status = "sent"
            if not job.future.done():
                job.future.set_result(result)
