"""Instant Live Forwarding handler supporting 1..N user accounts, album coalescing, and edit/delete sync."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Sequence

from telethon import events

from forwarder.db import Database, EndpointRecord, PromoItem
from forwarder.entities import (
    PreparedItem,
    edit_mirrored_message,
    extract_forwardable_media,
    extract_topic_id,
    get_raw_text_and_entities,
    resolve_account_media_handles,
    send_album_messages,
    send_prepared_items,
    send_single_message,
)
from forwarder.progress import DeliveryOutcome
from forwarder.rate_limiter import AccountRuntime, DispatchPriority, ForwardDispatcher

logger = logging.getLogger(__name__)

DELETE_BATCH_SIZE = 100


@dataclass
class _AlbumBuffer:
    source_account_key: str
    source_chat_id: int
    source_topic_id: int
    grouped_id: int
    messages: list[Any] = field(default_factory=list)
    timer: asyncio.TimerHandle | None = None


class InstantForwarder:
    """Listens to NewMessage, MessageEdited, and MessageDeleted across 1..N userbot accounts."""

    def __init__(
        self,
        userbot: Any,
        db: Database,
        dispatcher: ForwardDispatcher,
        *,
        accounts: Sequence[AccountRuntime] | None = None,
        album_coalesce_seconds: float = 0.45,
    ) -> None:
        self.userbot = userbot
        self.db = db
        self.dispatcher = dispatcher
        self.album_coalesce_seconds = max(0.05, float(album_coalesce_seconds))

        if accounts:
            self.accounts: list[AccountRuntime] = list(accounts)
        else:
            self.accounts = [
                AccountRuntime(
                    key="",
                    name="Primary",
                    client=userbot,
                    rate_controller=dispatcher.rate_controller,
                    dispatcher=dispatcher,
                )
            ]
        self._accounts_by_key: dict[str, AccountRuntime] = {
            acc.key: acc for acc in self.accounts
        }
        self._primary = self.accounts[0]

        self._album_buffers: dict[tuple[str, int, int], _AlbumBuffer] = {}
        self._registered = False

    def get_account(self, account_key: str = "") -> AccountRuntime:
        if account_key and account_key in self._accounts_by_key:
            return self._accounts_by_key[account_key]
        return self._primary

    def register(self) -> None:
        if self._registered:
            return
        for acc in self.accounts:
            key = acc.key

            async def _on_new(ev: Any, k: str = key) -> None:
                await self.on_new_message(ev, account_key=k)

            async def _on_edit(ev: Any, k: str = key) -> None:
                await self.on_message_edited(ev, account_key=k)

            async def _on_del(ev: Any, k: str = key) -> None:
                await self.on_message_deleted(ev, account_key=k)

            acc.client.add_event_handler(_on_new, events.NewMessage())
            acc.client.add_event_handler(_on_edit, events.MessageEdited())
            acc.client.add_event_handler(_on_del, events.MessageDeleted())
        self._registered = True
        logger.info(
            "InstantForwarder registered on %d account(s) (album coalesce=%.2fs).",
            len(self.accounts),
            self.album_coalesce_seconds,
        )

    def cancel_pending_albums(self) -> None:
        for buf in list(self._album_buffers.values()):
            if buf.timer is not None:
                buf.timer.cancel()
        self._album_buffers.clear()

    def _is_loop_message(
        self, account: AccountRuntime, chat_id: int, msg_id: int, is_outgoing: bool
    ) -> bool:
        if account.dispatcher.sent_ring.contains(chat_id, msg_id):
            return True
        if is_outgoing and chat_id in self.db.get_target_chat_ids(enabled_only=False):
            return True
        return False

    def _has_forwardable_content(self, message: Any) -> bool:
        raw_text, _ = get_raw_text_and_entities(message)
        media = extract_forwardable_media(message)
        return bool(raw_text) or (media is not None)

    def _rewrite_options(self) -> dict[str, Any]:
        return {
            "whitelist_enabled": self.db.is_url_whitelist_enabled(),
            "whitelist": self.db.list_whitelist_patterns(),
        }

    # ------------------------------------------------------------------
    # NewMessage -> 0ms Single Forward or ~0.45s Album Coalescing
    # ------------------------------------------------------------------
    async def on_new_message(
        self, event: Any, *, account_key: str = ""
    ) -> list[asyncio.Future[Any]]:
        if not self.db.is_live_active():
            return []

        account = self.get_account(account_key)
        message = getattr(event, "message", event)
        chat_id = getattr(event, "chat_id", None)
        if chat_id is None:
            chat_id = getattr(message, "chat_id", None)
        msg_id = getattr(message, "id", None)
        if chat_id is None or msg_id is None:
            return []

        chat_id = int(chat_id)
        msg_id = int(msg_id)
        is_outgoing = bool(getattr(message, "out", getattr(event, "out", False)))

        if self._is_loop_message(account, chat_id, msg_id, is_outgoing):
            logger.debug("Loop guard ignored %s/%s (out=%s)", chat_id, msg_id, is_outgoing)
            return []

        source_topic_id = extract_topic_id(message)
        targets = self.db.get_mapped_targets(chat_id, source_topic_id)
        if not targets:
            return []

        grouped_id = getattr(message, "grouped_id", None)
        if grouped_id is not None:
            self._buffer_album_message(
                account.key, chat_id, source_topic_id, int(grouped_id), message
            )
            return []

        if not self._has_forwardable_content(message):
            return []

        return self.dispatch_single(
            chat_id, message, targets, source_account_key=account.key
        )

    def _buffer_album_message(
        self,
        source_account_key: str,
        source_chat_id: int,
        source_topic_id: int,
        grouped_id: int,
        message: Any,
    ) -> None:
        key = (source_account_key, source_chat_id, grouped_id)
        buf = self._album_buffers.get(key)
        if buf is None:
            buf = _AlbumBuffer(
                source_account_key=source_account_key,
                source_chat_id=source_chat_id,
                source_topic_id=source_topic_id,
                grouped_id=grouped_id,
            )
            self._album_buffers[key] = buf
        buf.messages.append(message)

        if buf.timer is not None:
            buf.timer.cancel()

        loop = asyncio.get_running_loop()
        buf.timer = loop.call_later(
            self.album_coalesce_seconds,
            lambda k=key: asyncio.create_task(self._flush_album(k)),
        )

    async def _flush_album(self, key: tuple[str, int, int]) -> list[asyncio.Future[Any]]:
        buf = self._album_buffers.pop(key, None)
        if buf is None or not buf.messages:
            return []
        if not self.db.is_live_active():
            return []

        targets = self.db.get_mapped_targets(buf.source_chat_id, buf.source_topic_id)
        if not targets:
            return []

        return self.dispatch_album(
            buf.source_chat_id,
            buf.messages,
            targets,
            source_account_key=buf.source_account_key,
        )

    # ------------------------------------------------------------------
    # Multi-Account Dispatch Primitives (cross-account media safe)
    # ------------------------------------------------------------------
    def _resolve_target_account(
        self, target: EndpointRecord, fallback_key: str
    ) -> AccountRuntime:
        if target.account_key and target.account_key in self._accounts_by_key:
            return self._accounts_by_key[target.account_key]
        if fallback_key and fallback_key in self._accounts_by_key:
            return self._accounts_by_key[fallback_key]
        return self._primary

    def _order_and_stagger_targets(
        self, targets: Sequence[EndpointRecord], fallback_key: str
    ) -> list[tuple[EndpointRecord, AccountRuntime, float]]:
        """Order targets so ready low-cooldown chats go first and cooldown-bound chats stagger smoothly."""
        enriched: list[tuple[float, int, int, EndpointRecord, AccountRuntime]] = []
        for idx, target in enumerate(targets):
            dest = self._resolve_target_account(target, fallback_key)
            remaining = dest.rate_controller.get_chat_cooldown_remaining(target.chat_id)
            slowmode = dest.rate_controller.get_chat_slowmode(target.chat_id)
            enriched.append((remaining, slowmode, idx, target, dest))

        enriched.sort(key=lambda row: (row[0], row[1], row[2]))

        # Assign small stagger offsets for chats that are currently under slow-mode cooldown
        # so resends spread smoothly instead of clumping on the same second.
        per_account_delayed: dict[str, int] = defaultdict(int)
        ordered: list[tuple[EndpointRecord, AccountRuntime, float]] = []
        for remaining, _slowmode, _idx, target, dest in enriched:
            stagger_offset = 0.0
            if remaining >= dest.dispatcher.STAGGER_DEFER_THRESHOLD_SECONDS:
                slot = per_account_delayed[dest.key]
                per_account_delayed[dest.key] += 1
                stagger_offset = slot * 0.75
            ordered.append((target, dest, stagger_offset))
        return ordered

    def dispatch_single(
        self,
        source_chat_id: int,
        message: Any,
        targets: Sequence[EndpointRecord],
        *,
        source_account_key: str = "",
        priority: DispatchPriority = DispatchPriority.FORWARD,
        record_mapping: bool = True,
        outcomes: list[DeliveryOutcome] | None = None,
    ) -> list[asyncio.Future[Any]]:
        source_msg_id = int(getattr(message, "id", 0))
        source_topic_id = extract_topic_id(message)
        source_account = self.get_account(source_account_key)
        rewrite_opts = self._rewrite_options()
        futures: list[asyncio.Future[Any]] = []
        downloaded_cache: dict[str, Any] = {}
        download_lock = asyncio.Lock()

        async def _get_cross_account_bytes() -> Any | None:
            if extract_forwardable_media(message) is None:
                return None
            async with download_lock:
                if "bytes" not in downloaded_cache:
                    downloaded_cache["bytes"] = await source_account.client.download_media(
                        message, file=bytes
                    )
                return downloaded_cache["bytes"]

        for target, dest_account, stagger_offset in self._order_and_stagger_targets(
            targets, source_account.key
        ):
            if (
                dest_account.key == source_account.key
                and target.chat_id == source_chat_id
                and target.topic_id == source_topic_id
            ):
                continue

            cross_account = dest_account.key != source_account.key

            async def _send_one(
                t: EndpointRecord = target,
                dest: AccountRuntime = dest_account,
                is_cross: bool = cross_account,
                opts: dict[str, Any] = rewrite_opts,
            ) -> Any:
                file_override = await _get_cross_account_bytes() if is_cross else None
                sent = await send_single_message(
                    dest.client,
                    t.chat_id,
                    message,
                    reply_to=t.topic_id or None,
                    file_override=file_override,
                    **opts,
                )
                if sent is not None and getattr(sent, "id", None) is not None:
                    sent_id = int(sent.id)
                    dest.dispatcher.sent_ring.add(t.chat_id, sent_id)
                    if record_mapping and source_msg_id:
                        self.db.save_message_mapping(
                            source_chat_id=source_chat_id,
                            source_msg_id=source_msg_id,
                            target_chat_id=t.chat_id,
                            target_msg_id=sent_id,
                            target_topic_id=t.topic_id,
                            account_key=dest.key,
                        )
                return sent

            outcome = (
                DeliveryOutcome(
                    account_name=dest_account.name,
                    chat_id=target.chat_id,
                    topic_id=target.topic_id,
                    target_title=target.display_name,
                )
                if outcomes is not None
                else None
            )
            if outcome is not None and outcomes is not None:
                outcomes.append(outcome)

            fut = dest_account.dispatcher.enqueue(
                priority=priority,
                chat_id=target.chat_id,
                action=_send_one,
                description=f"[{dest_account.name}] forward {source_chat_id}/{source_msg_id} -> {target.chat_id}",
                stagger_offset=stagger_offset,
                defer_on_cooldown=True,
                outcome=outcome,
            )
            futures.append(fut)

        return futures

    def dispatch_album(
        self,
        source_chat_id: int,
        messages: Sequence[Any],
        targets: Sequence[EndpointRecord],
        *,
        source_account_key: str = "",
        priority: DispatchPriority = DispatchPriority.FORWARD,
        record_mapping: bool = True,
        outcomes: list[DeliveryOutcome] | None = None,
    ) -> list[asyncio.Future[Any]]:
        ordered = sorted(messages, key=lambda m: getattr(m, "id", 0))
        if not ordered:
            return []

        first_topic = extract_topic_id(ordered[0])
        source_account = self.get_account(source_account_key)
        rewrite_opts = self._rewrite_options()
        futures: list[asyncio.Future[Any]] = []
        downloaded_cache: dict[str, list[Any]] = {}
        download_lock = asyncio.Lock()

        async def _get_cross_account_files() -> list[Any]:
            async with download_lock:
                if "files" not in downloaded_cache:
                    blobs: list[Any] = []
                    for msg in ordered:
                        if extract_forwardable_media(msg) is not None:
                            blobs.append(
                                await source_account.client.download_media(msg, file=bytes)
                            )
                        else:
                            blobs.append(None)
                    downloaded_cache["files"] = blobs
                return downloaded_cache["files"]

        for target, dest_account, stagger_offset in self._order_and_stagger_targets(
            targets, source_account.key
        ):
            if dest_account.rate_controller.is_circuit_breaker_open:
                continue
            if (
                dest_account.key == source_account.key
                and target.chat_id == source_chat_id
                and target.topic_id == first_topic
            ):
                continue

            cross_account = dest_account.key != source_account.key

            async def _send_group(
                t: EndpointRecord = target,
                dest: AccountRuntime = dest_account,
                is_cross: bool = cross_account,
                opts: dict[str, Any] = rewrite_opts,
            ) -> list[Any]:
                files_override = await _get_cross_account_files() if is_cross else None
                sent_list = await send_album_messages(
                    dest.client,
                    t.chat_id,
                    ordered,
                    reply_to=t.topic_id or None,
                    files_override=files_override,
                    **opts,
                )
                sent_ids = [int(m.id) for m in sent_list if getattr(m, "id", None) is not None]
                dest.dispatcher.sent_ring.add_many(t.chat_id, sent_ids)
                if record_mapping:
                    for src_msg, dst_msg in zip(ordered, sent_list):
                        src_id = getattr(src_msg, "id", None)
                        dst_id = getattr(dst_msg, "id", None)
                        if src_id is not None and dst_id is not None:
                            self.db.save_message_mapping(
                                source_chat_id=source_chat_id,
                                source_msg_id=int(src_id),
                                target_chat_id=t.chat_id,
                                target_msg_id=int(dst_id),
                                target_topic_id=t.topic_id,
                                account_key=dest.key,
                            )
                return sent_list

            outcome = (
                DeliveryOutcome(
                    account_name=dest_account.name,
                    chat_id=target.chat_id,
                    topic_id=target.topic_id,
                    target_title=target.display_name,
                )
                if outcomes is not None
                else None
            )
            if outcome is not None and outcomes is not None:
                outcomes.append(outcome)

            fut = dest_account.dispatcher.enqueue(
                priority=priority,
                chat_id=target.chat_id,
                action=_send_group,
                description=f"[{dest_account.name}] album {source_chat_id} ({len(ordered)} items) -> {target.chat_id}",
                stagger_offset=stagger_offset,
                defer_on_cooldown=True,
                outcome=outcome,
            )
            futures.append(fut)

        return futures

    def dispatch_prepared_items(
        self,
        items: Sequence[PreparedItem],
        targets: Sequence[EndpointRecord],
        *,
        priority: DispatchPriority = DispatchPriority.FORWARD,
        label: str = "chatbox",
        outcomes: list[DeliveryOutcome] | None = None,
    ) -> list[asyncio.Future[Any]]:
        """Dispatch PreparedItem(s) across 1..N accounts using upload-once InputMedia reuse."""
        if not items or not targets:
            return []

        rewrite_opts = self._rewrite_options()
        futures: list[asyncio.Future[Any]] = []
        # Per-account media upload cache: uploads binary media ONCE per account for the whole wave.
        account_media_locks: dict[str, asyncio.Lock] = {}
        account_resolved_items: dict[str, list[PreparedItem]] = {}

        async def _get_items_for_account(dest: AccountRuntime) -> list[PreparedItem]:
            cached = account_resolved_items.get(dest.key)
            if cached is not None:
                return cached
            lock = account_media_locks.setdefault(dest.key, asyncio.Lock())
            async with lock:
                cached = account_resolved_items.get(dest.key)
                if cached is not None:
                    return cached
                resolved = await resolve_account_media_handles(dest.client, items)
                account_resolved_items[dest.key] = resolved
                return resolved

        for target, dest_account, stagger_offset in self._order_and_stagger_targets(
            targets, self._primary.key
        ):
            if dest_account.rate_controller.is_circuit_breaker_open:
                if outcomes is not None:
                    rem = int(dest_account.rate_controller.pause_remaining_seconds)
                    outcomes.append(
                        DeliveryOutcome(
                            account_name=dest_account.name,
                            chat_id=target.chat_id,
                            topic_id=target.topic_id,
                            target_title=target.display_name,
                            status="skipped",
                            reason=f"Account paused by PeerFlood circuit breaker ({rem}s remaining)",
                        )
                    )
                    done_fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
                    done_fut.set_result(None)
                    futures.append(done_fut)
                continue

            async def _send_prepared(
                t: EndpointRecord = target,
                dest: AccountRuntime = dest_account,
                opts: dict[str, Any] = rewrite_opts,
            ) -> list[Any]:
                ready_items = await _get_items_for_account(dest)
                sent_list = await send_prepared_items(
                    dest.client,
                    t.chat_id,
                    ready_items,
                    reply_to=t.topic_id or None,
                    **opts,
                )
                sent_ids = [int(m.id) for m in sent_list if getattr(m, "id", None) is not None]
                dest.dispatcher.sent_ring.add_many(t.chat_id, sent_ids)
                return sent_list

            outcome = (
                DeliveryOutcome(
                    account_name=dest_account.name,
                    chat_id=target.chat_id,
                    topic_id=target.topic_id,
                    target_title=target.display_name,
                )
                if outcomes is not None
                else None
            )
            if outcome is not None and outcomes is not None:
                outcomes.append(outcome)

            fut = dest_account.dispatcher.enqueue(
                priority=priority,
                chat_id=target.chat_id,
                action=_send_prepared,
                description=f"[{dest_account.name}] {label} -> {target.chat_id}",
                stagger_offset=stagger_offset,
                defer_on_cooldown=True,
                outcome=outcome,
            )
            futures.append(fut)

        return futures

    async def fetch_messages_for_account(
        self, account: AccountRuntime, chat_id: int, msg_id: int
    ) -> list[Any] | None:
        """Fetch a single message or full grouped album from an account's chat."""
        try:
            msg = await account.client.get_messages(chat_id, ids=msg_id)
        except Exception as exc:
            logger.warning(
                "Unable to fetch %s/%s on %s: %s", chat_id, msg_id, account.name, exc
            )
            return None

        if isinstance(msg, list):
            msg = msg[0] if msg else None
        if msg is None or getattr(msg, "empty", False):
            return None

        raw_text, _ = get_raw_text_and_entities(msg)
        media = extract_forwardable_media(msg)
        grouped_id = getattr(msg, "grouped_id", None)
        if not raw_text and media is None and grouped_id is None:
            return None

        if grouped_id is None:
            return [msg]

        anchor_id = int(getattr(msg, "id", msg_id))
        window_ids = list(range(max(1, anchor_id - 10), anchor_id + 11))
        fetched = await account.client.get_messages(chat_id, ids=window_ids)
        if not isinstance(fetched, list):
            fetched = [fetched] if fetched is not None else []
        album = [
            m for m in fetched if m is not None and getattr(m, "grouped_id", None) == grouped_id
        ]
        return sorted(album, key=lambda m: getattr(m, "id", 0)) if album else [msg]

    async def dispatch_promo_across_accounts(
        self,
        promo: PromoItem,
        targets: Sequence[EndpointRecord],
        *,
        priority: DispatchPriority = DispatchPriority.BACKGROUND,
        outcomes: list[DeliveryOutcome] | None = None,
    ) -> tuple[list[asyncio.Future[Any]], bool]:
        """Propagate a promo across 1..N accounts using each account's native Saved Messages copy.

        Returns `(futures, promo_available)`. If `promo_available` is False, the promo is
        deleted/unavailable everywhere and should be auto-pruned from the pool.
        """
        if not targets:
            return [], True

        copies = self.db.get_promo_copies(promo.id)
        primary_account = self.get_account(promo.account_key)
        primary_msgs: list[Any] | None = None

        # Group targets by destination account key so each account sends via its own copy & dispatcher.
        by_account: dict[str, list[EndpointRecord]] = defaultdict(list)
        for target in targets:
            dest_acc = self._resolve_target_account(target, primary_account.key)
            by_account[dest_acc.key].append(target)

        futures: list[asyncio.Future[Any]] = []
        any_valid_copy = False

        for acc_key, acc_targets in by_account.items():
            dest_acc = self.get_account(acc_key)
            copy_rec = copies.get(acc_key)

            msgs: list[Any] | None = None
            source_chat_id = promo.chat_id
            source_acc_key = primary_account.key

            if copy_rec is not None:
                msgs = await self.fetch_messages_for_account(
                    dest_acc, copy_rec.chat_id, copy_rec.msg_id
                )
                if msgs:
                    source_chat_id = copy_rec.chat_id
                    source_acc_key = dest_acc.key

            if not msgs:
                if primary_msgs is None:
                    primary_msgs = await self.fetch_messages_for_account(
                        primary_account, promo.chat_id, promo.msg_id
                    )
                if primary_msgs:
                    msgs = primary_msgs
                    source_chat_id = promo.chat_id
                    source_acc_key = primary_account.key

            if not msgs:
                continue

            any_valid_copy = True
            if len(msgs) > 1:
                futures.extend(
                    self.dispatch_album(
                        source_chat_id,
                        msgs,
                        acc_targets,
                        source_account_key=source_acc_key,
                        priority=priority,
                        record_mapping=False,
                        outcomes=outcomes,
                    )
                )
            else:
                futures.extend(
                    self.dispatch_single(
                        source_chat_id,
                        msgs[0],
                        acc_targets,
                        source_account_key=source_acc_key,
                        priority=priority,
                        record_mapping=False,
                        outcomes=outcomes,
                    )
                )

        return futures, any_valid_copy

    # ------------------------------------------------------------------
    # MessageEdited Sync
    # ------------------------------------------------------------------
    async def on_message_edited(
        self, event: Any, *, account_key: str = ""
    ) -> list[asyncio.Future[Any]]:
        if not self.db.is_live_active() or not self.db.get_bool("edit_sync_enabled", True):
            return []

        message = getattr(event, "message", event)
        chat_id = getattr(event, "chat_id", None)
        if chat_id is None:
            chat_id = getattr(message, "chat_id", None)
        msg_id = getattr(message, "id", None)
        if chat_id is None or msg_id is None:
            return []

        mappings = self.db.get_mappings_for_source_msg(int(chat_id), int(msg_id))
        if not mappings:
            return []

        rewrite_opts = self._rewrite_options()
        futures: list[asyncio.Future[Any]] = []
        for mapping in mappings:
            dest_acc = self.get_account(mapping.account_key or account_key)

            async def _edit_one(
                m=mapping, dest: AccountRuntime = dest_acc, opts: dict[str, Any] = rewrite_opts
            ) -> bool:
                return await edit_mirrored_message(
                    dest.client,
                    m.target_chat_id,
                    m.target_msg_id,
                    message,
                    **opts,
                )

            fut = dest_acc.dispatcher.enqueue(
                priority=DispatchPriority.EDIT,
                chat_id=mapping.target_chat_id,
                action=_edit_one,
                description=f"[{dest_acc.name}] edit {mapping.target_chat_id}/{mapping.target_msg_id}",
            )
            futures.append(fut)
        return futures

    # ------------------------------------------------------------------
    # Batched MessageDeleted Sync (up to 100 IDs per RPC per account/chat)
    # ------------------------------------------------------------------
    async def on_message_deleted(
        self, event: Any, *, account_key: str = ""
    ) -> list[asyncio.Future[Any]]:
        if not self.db.is_live_active() or not self.db.get_bool("delete_sync_enabled", True):
            return []

        deleted_ids = [int(mid) for mid in (getattr(event, "deleted_ids", None) or [])]
        if not deleted_ids:
            return []

        raw_chat_id = getattr(event, "chat_id", None)
        source_chat_id = int(raw_chat_id) if raw_chat_id is not None else None

        mappings = self.db.get_mappings_for_source_msgs(
            deleted_ids, source_chat_id=source_chat_id
        )
        if not mappings:
            return []

        by_dest: dict[tuple[str, int], list[int]] = defaultdict(list)
        for m in mappings:
            by_dest[(m.account_key or account_key, m.target_chat_id)].append(m.target_msg_id)

        self.db.delete_mappings_for_source_msgs(deleted_ids, source_chat_id=source_chat_id)

        futures: list[asyncio.Future[Any]] = []
        for (dest_key, target_chat_id), target_msg_ids in by_dest.items():
            dest_acc = self.get_account(dest_key)
            unique_ids = list(dict.fromkeys(target_msg_ids))
            for idx in range(0, len(unique_ids), DELETE_BATCH_SIZE):
                chunk = unique_ids[idx : idx + DELETE_BATCH_SIZE]

                async def _delete_chunk(
                    dest: AccountRuntime = dest_acc,
                    cid: int = target_chat_id,
                    ids: list[int] = chunk,
                ) -> Any:
                    return await dest.client.delete_messages(cid, ids, revoke=True)

                fut = dest_acc.dispatcher.enqueue(
                    priority=DispatchPriority.DELETE,
                    chat_id=target_chat_id,
                    action=_delete_chunk,
                    description=f"[{dest_acc.name}] delete {len(chunk)} msg(s) in {target_chat_id}",
                )
                futures.append(fut)

        return futures
