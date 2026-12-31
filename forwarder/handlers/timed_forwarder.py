"""Timed Scheduled Forwarding service with in-memory Last-X buffer and multi-account propagation."""

from __future__ import annotations

import asyncio
import logging
import random
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, Sequence

from forwarder.db import Database, EndpointRecord, PromoItem
from forwarder.entities import (
    InMemoryPromo,
    PreparedItem,
    extract_forwardable_media,
    extract_topic_id,
    get_raw_text_and_entities,
)
from forwarder.handlers.forwarder import InstantForwarder
from forwarder.progress import (
    BroadcastReport,
    DeliveryOutcome,
    ProgressUpdateCallback,
    monitor_broadcast_futures,
)
from forwarder.rate_limiter import DispatchPriority, ForwardDispatcher

logger = logging.getLogger(__name__)

ReportCallback = Callable[[BroadcastReport], Awaitable[None]]


@dataclass
class ScheduleCycleResult:
    triggered_by: str
    dispatched_jobs: int
    pruned_promos: int
    status_summary: str
    had_error: bool = False
    report: BroadcastReport | None = None


class TimedForwarder:
    """Background scheduled forwarding loop supporting Last-X In-Memory, Stock, Latest, and Both."""

    BASE_BACKOFF_SECONDS = 15.0
    MAX_BACKOFF_SECONDS = 900.0

    def __init__(
        self,
        userbot: Any,
        db: Database,
        dispatcher: ForwardDispatcher,
        forwarder: InstantForwarder,
        *,
        rng: Callable[[Sequence[Any]], Any] = random.choice,
        on_progress: ProgressUpdateCallback | None = None,
        on_report: ReportCallback | None = None,
        logs_dir: Path | str = Path("logs"),
    ) -> None:
        self.userbot = userbot
        self.db = db
        self.dispatcher = dispatcher
        self.forwarder = forwarder
        self._rng = rng
        self.on_progress = on_progress
        self.on_report = on_report
        self.logs_dir = Path(logs_dir)

        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._wakeup_event = asyncio.Event()
        self._cycle_lock = asyncio.Lock()
        self._in_flight_futures: list[asyncio.Future[Any]] = []
        self._consecutive_errors: int = 0

        # Bounded in-memory ring buffer storing the last X messages received in Timed mode.
        self._memory_buffer: deque[InMemoryPromo] = deque(
            maxlen=self.db.get_timed_memory_limit()
        )
        self._memory_seq: int = 0
        self._memory_rr_index: int = 0

    # ------------------------------------------------------------------
    # In-Memory Last-X Buffer API
    # ------------------------------------------------------------------
    @property
    def memory_limit(self) -> int:
        return self.db.get_timed_memory_limit()

    @property
    def memory_count(self) -> int:
        return len(self._memory_buffer)

    def list_memory_promos(self) -> list[InMemoryPromo]:
        return list(self._memory_buffer)

    def remember_message(
        self, items: Sequence[PreparedItem], preview: str
    ) -> InMemoryPromo:
        """Store a message/album in RAM, automatically evicting oldest entries beyond X."""
        limit = self.db.get_timed_memory_limit()
        if self._memory_buffer.maxlen != limit:
            self._memory_buffer = deque(list(self._memory_buffer)[-limit:], maxlen=limit)
        self._memory_seq += 1
        entry = InMemoryPromo(
            seq_id=self._memory_seq,
            items=tuple(items),
            preview=preview,
        )
        self._memory_buffer.append(entry)
        return entry

    def resize_memory_buffer(self, new_limit: int) -> None:
        """Update X in SQLite and immediately trim the in-memory deque to the last X entries."""
        self.db.set_timed_memory_limit(new_limit)
        self._memory_buffer = deque(list(self._memory_buffer)[-new_limit:], maxlen=new_limit)

    def clear_memory_buffer(self) -> int:
        count = len(self._memory_buffer)
        self._memory_buffer.clear()
        self._memory_rr_index = 0
        return count

    # ------------------------------------------------------------------
    # Lifecycle & Loop
    # ------------------------------------------------------------------
    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def consecutive_errors(self) -> int:
        return self._consecutive_errors

    @property
    def has_in_flight(self) -> bool:
        return any(not f.done() for f in self._in_flight_futures)

    def start(self) -> None:
        if self.is_running:
            return
        self._stop_event.clear()
        self._wakeup_event.clear()
        self._task = asyncio.create_task(self._run_loop(), name="timed-forwarder")
        logger.info(
            "TimedForwarder started (interval=%ss, mode=%s, keep_last_x=%d, accounts=%d).",
            self.db.get_schedule_interval_seconds(),
            self.db.get_schedule_source_mode(),
            self.db.get_timed_memory_limit(),
            len(self.forwarder.accounts),
        )

    async def stop(self) -> None:
        if not self.is_running:
            return
        self._stop_event.set()
        self._wakeup_event.set()
        if self._task is not None:
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        logger.info("TimedForwarder stopped.")

    def notify_config_changed(self) -> None:
        self._wakeup_event.set()

    async def run_now(self) -> ScheduleCycleResult:
        """Immediate 'Run Now' trigger; awaits any prior in-flight drain so cycles never overlap."""
        return await self.execute_cycle(triggered_by="manual", ignore_schedule_toggle=True)

    def compute_backoff_seconds(self) -> float:
        if self._consecutive_errors <= 0:
            return 0.0
        delay = self.BASE_BACKOFF_SECONDS * (2 ** (self._consecutive_errors - 1))
        return min(self.MAX_BACKOFF_SECONDS, delay)

    def _all_accounts_circuit_broken(self) -> bool:
        return all(
            acc.rate_controller.is_circuit_breaker_open for acc in self.forwarder.accounts
        )

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            interval = float(self.db.get_schedule_interval_seconds())
            backoff = self.compute_backoff_seconds()
            sleep_seconds = max(interval, backoff) if backoff > 0 else interval

            self._wakeup_event.clear()
            try:
                await asyncio.wait_for(self._wakeup_event.wait(), timeout=sleep_seconds)
            except asyncio.TimeoutError:
                pass

            if self._stop_event.is_set():
                break

            if not self.db.is_schedule_active():
                continue

            await self.execute_cycle(triggered_by="timer", ignore_schedule_toggle=False)

    async def execute_cycle(
        self,
        *,
        triggered_by: str = "timer",
        ignore_schedule_toggle: bool = False,
    ) -> ScheduleCycleResult:
        """Execute one scheduled cycle across all active accounts and await full drain."""
        async with self._cycle_lock:
            if self._in_flight_futures:
                await asyncio.gather(*self._in_flight_futures, return_exceptions=True)
                self._in_flight_futures.clear()

            if not ignore_schedule_toggle and not self.db.is_schedule_active():
                return ScheduleCycleResult(
                    triggered_by=triggered_by,
                    dispatched_jobs=0,
                    pruned_promos=0,
                    status_summary="Skipped (Timed mode inactive)",
                )

            if self._all_accounts_circuit_broken():
                remaining = int(
                    min(
                        acc.rate_controller.pause_remaining_seconds
                        for acc in self.forwarder.accounts
                    )
                )
                summary = f"Paused by PeerFlood circuit breaker ({remaining}s left)"
                self.db.record_schedule_run(summary)
                return ScheduleCycleResult(
                    triggered_by=triggered_by,
                    dispatched_jobs=0,
                    pruned_promos=0,
                    status_summary=summary,
                )

            source_mode = self.db.get_schedule_source_mode()
            futures: list[asyncio.Future[Any]] = []
            outcomes: list[DeliveryOutcome] = []
            pruned_promos = 0
            preview_label = f"Timed ({source_mode})"

            try:
                if source_mode == "memory":
                    mem_futs, mem_preview = self._dispatch_from_memory_buffer(outcomes)
                    futures.extend(mem_futs)
                    if mem_preview:
                        preview_label = mem_preview

                if source_mode in ("stock", "both"):
                    stock_futures, pruned = await self._dispatch_stock_promo(outcomes)
                    futures.extend(stock_futures)
                    pruned_promos += pruned

                if source_mode in ("latest", "both"):
                    latest_futures = await self._dispatch_latest_from_sources(outcomes)
                    futures.extend(latest_futures)

                self._in_flight_futures = list(futures)
                report: BroadcastReport | None = None
                if futures:
                    report = await monitor_broadcast_futures(
                        futures,
                        outcomes,
                        mode_label=f"Timed / {source_mode}",
                        preview=preview_label,
                        on_progress=self.on_progress,
                        logs_dir=self.logs_dir,
                    )
                    if self.on_report is not None:
                        try:
                            await self.on_report(report)
                        except Exception:
                            logger.exception("Error delivering timed broadcast confirmation/log.")
                self._in_flight_futures.clear()

                self._consecutive_errors = 0
                pct_part = f" {report.progress_bar}" if report is not None else ""
                summary = (
                    f"OK ({triggered_by}, mode={source_mode}, "
                    f"sent={report.sent if report else 0}/{len(futures)}{pct_part}, "
                    f"pruned={pruned_promos})"
                )
                self.db.record_schedule_run(summary)
                logger.info("Timed cycle complete: %s", summary)
                return ScheduleCycleResult(
                    triggered_by=triggered_by,
                    dispatched_jobs=len(futures),
                    pruned_promos=pruned_promos,
                    status_summary=summary,
                    had_error=False,
                    report=report,
                )
            except Exception as exc:
                self._consecutive_errors += 1
                backoff = self.compute_backoff_seconds()
                summary = (
                    f"Error ({type(exc).__name__}: {exc}); "
                    f"backoff={int(backoff)}s (#{self._consecutive_errors})"
                )
                self.db.record_schedule_run(summary)
                logger.exception("Timed cycle failed: %s", summary)
                return ScheduleCycleResult(
                    triggered_by=triggered_by,
                    dispatched_jobs=len(futures),
                    pruned_promos=pruned_promos,
                    status_summary=summary,
                    had_error=True,
                )

    async def fetch_promo_messages(self, promo: PromoItem) -> list[Any] | None:
        account = self.forwarder.get_account(promo.account_key)
        return await self.forwarder.fetch_messages_for_account(
            account, promo.chat_id, promo.msg_id
        )

    def _active_targets(self) -> list[EndpointRecord]:
        targets = self.db.resolve_all_propagation_targets()
        filtered: list[EndpointRecord] = []
        for t in targets:
            acc = self.forwarder.get_account(t.account_key)
            if not acc.rate_controller.is_circuit_breaker_open:
                filtered.append(t)
        return filtered

    # ------------------------------------------------------------------
    # Mode 1: In-Memory Last-X Buffer (default for Timed Mode)
    # ------------------------------------------------------------------
    def _dispatch_from_memory_buffer(
        self, outcomes: list[DeliveryOutcome] | None = None
    ) -> tuple[list[asyncio.Future[Any]], str]:
        if not self._memory_buffer:
            return [], ""
        targets = self._active_targets()
        if not targets:
            return [], ""

        items_list = list(self._memory_buffer)
        selection_mode = self.db.get_promo_selection_mode()
        if selection_mode == "random":
            chosen = self._rng(items_list)
        else:
            idx = self._memory_rr_index % len(items_list)
            chosen = items_list[idx]
            self._memory_rr_index = (idx + 1) % len(items_list)

        futures = self.forwarder.dispatch_prepared_items(
            chosen.items,
            targets,
            priority=DispatchPriority.BACKGROUND,
            label=f"timed-mem#{chosen.seq_id}",
            outcomes=outcomes,
        )
        return futures, chosen.preview

    # ------------------------------------------------------------------
    # Mode 2: Stock Promo Pool (round_robin / random)
    # ------------------------------------------------------------------
    async def _dispatch_stock_promo(
        self, outcomes: list[DeliveryOutcome] | None = None
    ) -> tuple[list[asyncio.Future[Any]], int]:
        targets = self._active_targets()
        if not targets:
            return [], 0

        selection_mode = self.db.get_promo_selection_mode()
        pruned = 0
        tried_ids: set[int] = set()

        while True:
            promos = [p for p in self.db.list_promos(enabled_only=True) if p.id not in tried_ids]
            if not promos:
                return [], pruned

            if selection_mode == "random":
                candidate = self._rng(promos)
            else:
                candidate = self.db.next_round_robin_promo()
                if candidate is None or candidate.id in tried_ids:
                    candidate = promos[0]

            tried_ids.add(candidate.id)
            futures, available = await self.forwarder.dispatch_promo_across_accounts(
                candidate, targets, priority=DispatchPriority.BACKGROUND, outcomes=outcomes
            )
            if not available:
                logger.warning(
                    "Auto-removing deleted/unavailable stock promo #%d (%s/%s).",
                    candidate.id,
                    candidate.chat_id,
                    candidate.msg_id,
                )
                self.db.remove_promo(candidate.id)
                pruned += 1
                continue

            self.db.mark_promo_used(candidate.id)
            return futures, pruned

    # ------------------------------------------------------------------
    # Mode 3: Latest Post / Album from Shared Sources
    # ------------------------------------------------------------------
    async def _fetch_latest_from_source(self, source: EndpointRecord) -> list[Any]:
        account = self.forwarder.get_account(source.account_key)
        kwargs: dict[str, Any] = {"limit": 15}
        if source.topic_id > 0:
            kwargs["reply_to"] = source.topic_id

        recent = await account.client.get_messages(source.chat_id, **kwargs)
        if not recent:
            return []

        anchor = None
        for msg in recent:
            if msg is None or getattr(msg, "empty", False):
                continue
            if source.topic_id > 0 and extract_topic_id(msg) != source.topic_id:
                continue
            raw_text, _ = get_raw_text_and_entities(msg)
            media = extract_forwardable_media(msg)
            if raw_text or media is not None:
                anchor = msg
                break

        if anchor is None:
            return []

        grouped_id = getattr(anchor, "grouped_id", None)
        if grouped_id is not None:
            album = [
                m
                for m in recent
                if m is not None and getattr(m, "grouped_id", None) == grouped_id
            ]
            return sorted(album, key=lambda m: getattr(m, "id", 0))
        return [anchor]

    async def _dispatch_latest_from_sources(
        self, outcomes: list[DeliveryOutcome] | None = None
    ) -> list[asyncio.Future[Any]]:
        sources = self.db.list_sources(enabled_only=True)
        if not sources:
            return []

        fallback_targets = self._active_targets()
        futures: list[asyncio.Future[Any]] = []

        for source in sources:
            mapped = self.db.get_mapped_targets(source.chat_id, source.topic_id)
            targets = mapped or fallback_targets
            if not targets:
                continue
            messages = await self._fetch_latest_from_source(source)
            if not messages:
                continue

            if len(messages) > 1:
                futures.extend(
                    self.forwarder.dispatch_album(
                        source.chat_id,
                        messages,
                        targets,
                        source_account_key=source.account_key,
                        priority=DispatchPriority.BACKGROUND,
                        record_mapping=False,
                        outcomes=outcomes,
                    )
                )
            else:
                futures.extend(
                    self.forwarder.dispatch_single(
                        source.chat_id,
                        messages[0],
                        targets,
                        source_account_key=source.account_key,
                        priority=DispatchPriority.BACKGROUND,
                        record_mapping=False,
                        outcomes=outcomes,
                    )
                )

        return futures
