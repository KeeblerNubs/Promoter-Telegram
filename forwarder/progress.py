"""Visual progress bar, per-target delivery outcome tracking, and failure log compilation."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Sequence

logger = logging.getLogger(__name__)


@dataclass
class DeliveryOutcome:
    """Outcome record for a single target chat/topic forward attempt."""

    account_name: str
    chat_id: int
    topic_id: int
    target_title: str
    status: str = "pending"  # pending | sent | staggered | failed | skipped
    reason: str = ""
    completed_at: str = ""


@dataclass
class BroadcastReport:
    """Final aggregated report for a completed forwarding wave."""

    mode_label: str
    preview: str
    total: int
    sent: int
    staggered: int
    failed: int
    skipped: int
    success_percent: int
    progress_bar: str
    all_pushed: bool
    elapsed_seconds: float
    outcomes: list[DeliveryOutcome] = field(default_factory=list)
    log_file_path: Path | None = None


def render_progress_bar(succeeded: int, total: int, *, width: int = 12) -> tuple[str, int]:
    """Render an ASCII/Unicode visual progress bar and integer success percentage."""
    if total <= 0:
        return f"[{'░' * width}] 0%", 0
    pct = max(0, min(100, int(round((succeeded / total) * 100))))
    filled = max(0, min(width, int(round((succeeded / total) * width))))
    bar = f"[{'█' * filled}{'░' * (width - filled)}] {pct}%"
    return bar, pct


def compile_failure_log(
    report: BroadcastReport,
    *,
    logs_dir: Path | str = Path("logs"),
) -> Path:
    """Compile a detailed timestamped .log report file when a broadcast is incomplete or has errors."""
    out_dir = Path(logs_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ts_slug = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")[:20]
    log_path = out_dir / f"forward_report_{ts_slug}.log"

    lines = [
        "=" * 72,
        "TELEGRAM AUTO-FORWARDER DELIVERY REPORT",
        "=" * 72,
        f"Timestamp (UTC): {datetime.now(timezone.utc).replace(microsecond=0).isoformat()}",
        f"Mode           : {report.mode_label}",
        f"Preview        : {report.preview}",
        f"Success Rate   : {report.progress_bar} ({report.sent}/{report.total})",
        f"Breakdown      : sent={report.sent}, staggered={report.staggered}, "
        f"failed={report.failed}, skipped={report.skipped}",
        f"Duration       : {report.elapsed_seconds:.2f}s",
        "",
        "--- FAILED / SKIPPED TARGETS ---",
    ]

    problem_rows = [o for o in report.outcomes if o.status in ("failed", "skipped")]
    if problem_rows:
        for o in problem_rows:
            topic_part = f" topic=#{o.topic_id}" if o.topic_id else ""
            lines.append(
                f"[{o.status.upper()}] [{o.account_name}] {o.target_title} "
                f"(chat_id={o.chat_id}{topic_part}) :: {o.reason or 'Unknown error'}"
            )
    else:
        lines.append("(None)")

    staggered_rows = [o for o in report.outcomes if o.status == "staggered"]
    if staggered_rows:
        lines.extend(["", "--- STAGGERED ON GROUP SLOW-MODE COOLDOWN ---"])
        for o in staggered_rows:
            topic_part = f" topic=#{o.topic_id}" if o.topic_id else ""
            lines.append(
                f"[STAGGERED] [{o.account_name}] {o.target_title} "
                f"(chat_id={o.chat_id}{topic_part}) :: {o.reason or 'Deferred until cooldown expires'}"
            )

    sent_rows = [o for o in report.outcomes if o.status == "sent"]
    lines.extend(["", f"--- SUCCEEDED TARGETS ({len(sent_rows)}) ---"])
    for o in sent_rows:
        topic_part = f" topic=#{o.topic_id}" if o.topic_id else ""
        lines.append(
            f"[SENT] [{o.account_name}] {o.target_title} (chat_id={o.chat_id}{topic_part})"
        )

    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    report.log_file_path = log_path
    return log_path


ProgressUpdateCallback = Callable[[str], Awaitable[None]]


async def monitor_broadcast_futures(
    futures: Sequence[asyncio.Future[Any]],
    outcomes: Sequence[DeliveryOutcome],
    *,
    mode_label: str,
    preview: str,
    on_progress: ProgressUpdateCallback | None = None,
    logs_dir: Path | str = Path("logs"),
    min_update_interval: float = 1.0,
) -> BroadcastReport:
    """Await delivery futures, emit throttled visual progress bars, and compile a log file if incomplete."""
    total = len(futures)
    started = time.monotonic()
    last_emit = 0.0

    def _counts() -> tuple[int, int, int, int, int]:
        sent = sum(1 for o in outcomes if o.status == "sent")
        staggered = sum(1 for o in outcomes if o.status == "staggered")
        failed = sum(1 for o in outcomes if o.status == "failed")
        skipped = sum(1 for o in outcomes if o.status == "skipped")
        done = sent + staggered + failed + skipped
        return sent, staggered, failed, skipped, done

    async def _emit_progress(force: bool = False) -> None:
        nonlocal last_emit
        if on_progress is None:
            return
        now = time.monotonic()
        if not force and (now - last_emit) < min_update_interval:
            return
        last_emit = now
        sent, staggered, failed, skipped, done = _counts()
        bar, _ = render_progress_bar(sent, total)
        text = (
            f"🚀 **Forwarding ({mode_label})**\n"
            f"Pushing message to **{total}** target(s) — live progress updates automatically.\n\n"
            f"`{bar}` Successful\n"
            f"• Processed: **{done}/{total}**\n"
            f"• ✅ Sent: **{sent}** | ⏳ Staggered: **{staggered}** | ❌ Failed/Skipped: **{failed + skipped}**"
        )
        try:
            await on_progress(text)
        except Exception:
            pass

    if total > 0:
        await _emit_progress(force=True)

        # Wrap each future with its index so we know the exact outcome on completion.
        async def _track(idx: int, fut: asyncio.Future[Any]) -> int:
            outcome = outcomes[idx]
            try:
                res = await fut
                if outcome.status == "pending":
                    if res == "staggered":
                        outcome.status = "staggered"
                        if not outcome.reason:
                            outcome.reason = "Deferred on group slow-mode cooldown"
                    elif res is not None:
                        outcome.status = "sent"
                    else:
                        outcome.status = "failed"
                        if not outcome.reason:
                            outcome.reason = "Delivery returned empty/unsuccessful result"
            except Exception as exc:
                outcome.status = "failed"
                outcome.reason = f"{type(exc).__name__}: {exc}"
            outcome.completed_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
            return idx

        tracked = [asyncio.create_task(_track(i, f)) for i, f in enumerate(futures)]
        for done_task in asyncio.as_completed(tracked):
            await done_task
            await _emit_progress(force=False)

    elapsed = max(0.0, time.monotonic() - started)
    sent, staggered, failed, skipped, _ = _counts()
    bar, pct = render_progress_bar(sent, total)
    all_pushed = total > 0 and sent == total and failed == 0 and skipped == 0 and staggered == 0

    report = BroadcastReport(
        mode_label=mode_label,
        preview=preview,
        total=total,
        sent=sent,
        staggered=staggered,
        failed=failed,
        skipped=skipped,
        success_percent=pct,
        progress_bar=bar,
        all_pushed=all_pushed,
        elapsed_seconds=elapsed,
        outcomes=list(outcomes),
    )

    if total > 0 and not all_pushed:
        compile_failure_log(report, logs_dir=logs_dir)
        logger.info(
            "Compiled forward report log at %s (%s, sent=%d/%d, staggered=%d, failed=%d, skipped=%d)",
            report.log_file_path,
            mode_label,
            sent,
            total,
            staggered,
            failed,
            skipped,
        )

    return report
