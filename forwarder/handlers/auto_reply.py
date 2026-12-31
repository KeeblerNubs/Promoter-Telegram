"""Auto-Promo reply handler across 1..N user accounts at AUTO_REPLY priority."""

from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Any, Callable, Sequence

from telethon import events

from forwarder.db import Database, EndpointRecord
from forwarder.entities import extract_topic_id, get_raw_text_and_entities
from forwarder.handlers.forwarder import InstantForwarder
from forwarder.handlers.timed_forwarder import TimedForwarder
from forwarder.rate_limiter import DispatchPriority, ForwardDispatcher

logger = logging.getLogger(__name__)


class AutoReplyHandler:
    """Replies with a stock promo on eligible incoming messages across configured accounts."""

    def __init__(
        self,
        userbot: Any,
        db: Database,
        dispatcher: ForwardDispatcher,
        forwarder: InstantForwarder,
        timed_forwarder: TimedForwarder,
        *,
        default_cooldown_seconds: int = 300,
        clock: Callable[[], float] = time.monotonic,
        rng: Callable[[Sequence[Any]], Any] = random.choice,
    ) -> None:
        self.userbot = userbot
        self.db = db
        self.dispatcher = dispatcher
        self.forwarder = forwarder
        self.timed_forwarder = timed_forwarder
        self.default_cooldown_seconds = max(0, int(default_cooldown_seconds))
        self._clock = clock
        self._rng = rng
        self._last_replied: dict[tuple[str, int, int], float] = {}
        self._registered = False

    def register(self) -> None:
        if self._registered:
            return
        for acc in self.forwarder.accounts:
            key = acc.key

            async def _on_incoming(ev: Any, k: str = key) -> None:
                await self.on_incoming_message(ev, account_key=k)

            acc.client.add_event_handler(_on_incoming, events.NewMessage(incoming=True))
        self._registered = True
        logger.info(
            "AutoReplyHandler (Auto-Promo) registered on %d account(s).",
            len(self.forwarder.accounts),
        )

    def _matches_keywords(self, raw_text: str) -> bool:
        raw_kw = self.db.get_setting("auto_promo_keywords", "").strip()
        if not raw_kw:
            return True
        keywords = [kw.strip().lower() for kw in raw_kw.split(",") if kw.strip()]
        if not keywords:
            return True
        lowered = raw_text.lower()
        return any(kw in lowered for kw in keywords)

    async def on_incoming_message(
        self, event: Any, *, account_key: str = ""
    ) -> list[asyncio.Future[Any]]:
        if not self.db.is_auto_promo_active():
            return []

        account = self.forwarder.get_account(account_key)
        message = getattr(event, "message", event)
        if getattr(message, "out", False):
            return []

        chat_id = getattr(event, "chat_id", None)
        if chat_id is None:
            chat_id = getattr(message, "chat_id", None)
        msg_id = getattr(message, "id", None)
        if chat_id is None or msg_id is None:
            return []

        chat_id = int(chat_id)
        msg_id = int(msg_id)
        if account.dispatcher.sent_ring.contains(chat_id, msg_id):
            return []

        topic_id = extract_topic_id(message)
        enabled_targets = [
            t
            for t in self.db.resolve_all_propagation_targets()
            if t.chat_id == chat_id
            and (t.topic_id == 0 or t.topic_id == topic_id)
            and (not t.account_key or t.account_key == account.key)
        ]
        if not enabled_targets:
            return []

        raw_text, _ = get_raw_text_and_entities(message)
        if not self._matches_keywords(raw_text):
            return []

        cooldown = max(
            0, self.db.get_int("auto_promo_cooldown_seconds", self.default_cooldown_seconds)
        )
        key = (account.key, chat_id, topic_id)
        now = self._clock()
        if now - self._last_replied.get(key, -1e9) < cooldown:
            return []

        selection_mode = self.db.get_promo_selection_mode()
        tried_ids: set[int] = set()
        while True:
            promos = [p for p in self.db.list_promos(enabled_only=True) if p.id not in tried_ids]
            if not promos:
                return []

            if selection_mode == "random":
                candidate = self._rng(promos)
            else:
                candidate = self.db.next_round_robin_promo()
                if candidate is None or candidate.id in tried_ids:
                    candidate = promos[0]

            tried_ids.add(candidate.id)
            reply_target = EndpointRecord(
                id=enabled_targets[0].id,
                chat_id=chat_id,
                topic_id=topic_id or enabled_targets[0].topic_id,
                title=enabled_targets[0].title,
                enabled=True,
                account_key=account.key,
            )
            futures, available = await self.forwarder.dispatch_promo_across_accounts(
                candidate, [reply_target], priority=DispatchPriority.AUTO_REPLY
            )
            if not available:
                self.db.remove_promo(candidate.id)
                continue

            self._last_replied[key] = now
            self.db.mark_promo_used(candidate.id)
            return futures
