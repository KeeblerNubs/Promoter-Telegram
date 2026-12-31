"""Multi-account scan for forum supergroups + topics, groups, channels, folders, and slow-mode."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Sequence

from telethon import utils
from telethon.errors import FloodWaitError
from telethon.tl import functions, types

from forwarder.db import (
    ChatRecord,
    Database,
    FolderChatRecord,
    ForumTopicRecord,
    utc_now_iso,
)
from forwarder.rate_limiter import AccountRuntime

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SyncSummary:
    total_chats: int
    forum_chats: int
    total_topics: int
    group_chats: int = 0
    channel_chats: int = 0
    total_folders: int = 0
    slowmode_chats: int = 0
    accounts_synced: int = 1
    forum_topic_previews: tuple[tuple[str, tuple[str, ...]], ...] = ()


def safe_title(title: Any) -> str:
    """Extract plain text from Telethon TextWithEntities or string titles."""
    return str(getattr(title, "text", title))


def _classify_dialog(dialog: Any) -> str:
    entity = getattr(dialog, "entity", None)
    if isinstance(entity, types.Channel):
        return "supergroup" if getattr(entity, "megagroup", False) else "channel"
    if isinstance(entity, types.Chat):
        return "group"
    if getattr(dialog, "is_channel", False):
        return "supergroup" if getattr(dialog, "is_group", False) else "channel"
    if getattr(dialog, "is_group", False):
        return "group"
    return "user"


async def fetch_forum_topics(userbot: Any, chat_id: int, limit: int = 100) -> list[ForumTopicRecord]:
    """Fetch forum topics across Telethon 1.40..1.46+ (messages or channels namespace)."""
    peer = await userbot.get_input_entity(chat_id)

    messages_req = getattr(functions.messages, "GetForumTopicsRequest", None)
    channels_req = getattr(functions.channels, "GetForumTopicsRequest", None)

    if messages_req is not None:
        request = messages_req(
            peer=peer,
            offset_date=None,
            offset_id=0,
            offset_topic=0,
            limit=limit,
        )
    elif channels_req is not None:
        request = channels_req(
            channel=peer,
            offset_date=None,
            offset_id=0,
            offset_topic=0,
            limit=limit,
        )
    else:
        return []

    result = await userbot(request)
    raw_topics = getattr(result, "topics", None) or []
    now = utc_now_iso()
    records: list[ForumTopicRecord] = []
    for topic in raw_topics:
        topic_id = getattr(topic, "id", None)
        title = getattr(topic, "title", None)
        if topic_id is not None and title:
            records.append(
                ForumTopicRecord(
                    chat_id=int(chat_id),
                    topic_id=int(topic_id),
                    title=str(title),
                    updated_at=now,
                )
            )
    return records


async def fetch_chat_slowmode_seconds(userbot: Any, chat_id: int, entity: Any) -> int:
    """Read owner slowmode_seconds directly from dialog entity if present.

    Avoids issuing unpaced GetFullChannelRequest per supergroup during scan (which can
    trigger FloodWaitError on accounts with 100+ groups); live slow-mode timers are
    auto-learned from SlowModeWaitError and persisted in SQLite.
    """
    direct = getattr(entity, "slowmode_seconds", None)
    return int(direct) if isinstance(direct, int) and direct > 0 else 0


async def fetch_account_folders(
    userbot: Any,
    account_key: str,
    dialog_titles: dict[int, str],
) -> tuple[list[FolderChatRecord], set[str]]:
    """Fetch Telegram chat folders (DialogFilters) and map included peer IDs to titles."""
    try:
        result = await userbot(functions.messages.GetDialogFiltersRequest())
    except Exception as exc:
        logger.warning("Failed to fetch Telegram folders for %s: %s", account_key, exc)
        return [], set()

    filters = getattr(result, "filters", None) or []
    now = utc_now_iso()
    records: list[FolderChatRecord] = []
    folder_names: set[str] = set()

    for flt in filters:
        if not hasattr(flt, "title") or not hasattr(flt, "include_peers"):
            continue
        folder_name = safe_title(flt.title).strip()
        if not folder_name:
            continue
        folder_names.add(folder_name)
        for peer in getattr(flt, "include_peers", None) or []:
            if peer is None:
                continue
            try:
                peer_id = int(utils.get_peer_id(peer))
            except Exception:
                continue
            records.append(
                FolderChatRecord(
                    account_key=account_key,
                    folder_name=folder_name,
                    chat_id=peer_id,
                    chat_title=dialog_titles.get(peer_id, str(peer_id)),
                    updated_at=now,
                )
            )

    return records, folder_names


async def sync_dialogs_and_topics(
    userbot: Any,
    db: Database,
    *,
    account_key: str = "",
    include_users: bool = False,
) -> SyncSummary:
    """Scan dialogs (forums+topics, groups, channels), folders, and slowmode for one account."""
    chats: list[ChatRecord] = []
    forum_entries: list[tuple[int, str]] = []
    dialog_titles: dict[int, str] = {}
    group_count = 0
    channel_count = 0
    slowmode_count = 0
    now = utc_now_iso()

    async for dialog in userbot.iter_dialogs():
        chat_type = _classify_dialog(dialog)
        entity = getattr(dialog, "entity", None)
        chat_id = int(getattr(dialog, "id", 0))
        title = str(
            getattr(dialog, "name", None)
            or getattr(entity, "title", None)
            or str(chat_id)
        )
        dialog_titles[chat_id] = title

        if chat_type == "user" and not include_users:
            continue

        is_forum = bool(getattr(entity, "forum", False))
        username = getattr(entity, "username", None)
        slowmode_sec = await fetch_chat_slowmode_seconds(userbot, chat_id, entity)
        if slowmode_sec > 0:
            slowmode_count += 1

        if is_forum:
            forum_entries.append((chat_id, title))
        elif chat_type in ("group", "supergroup"):
            group_count += 1
        elif chat_type == "channel":
            channel_count += 1

        chats.append(
            ChatRecord(
                chat_id=chat_id,
                title=title,
                chat_type=chat_type,
                is_forum=is_forum,
                username=str(username) if username else None,
                updated_at=now,
                account_key=account_key,
                slowmode_seconds=slowmode_sec,
            )
        )

    db.upsert_chats(chats)

    total_topics = 0
    forum_previews: list[tuple[str, tuple[str, ...]]] = []
    for idx, (chat_id, title) in enumerate(forum_entries):
        if idx > 0:
            await asyncio.sleep(0.2)
        try:
            topics = await fetch_forum_topics(userbot, chat_id)
            db.replace_forum_topics(chat_id, topics)
            total_topics += len(topics)
            topic_labels = tuple(f"#{t.topic_id} {t.title}" for t in topics)
            forum_previews.append((title, topic_labels))
        except FloodWaitError as fw:
            logger.warning(
                "FloodWait (%ss) while scanning forum topics for %s; skipping remaining topic fetch.",
                getattr(fw, "seconds", "?"),
                title,
            )
            forum_previews.append((title, ()))
            break
        except Exception as exc:
            logger.warning("Failed to scan forum topics for chat %s: %s", chat_id, exc)
            forum_previews.append((title, ()))

    folder_records, folder_names = await fetch_account_folders(
        userbot, account_key, dialog_titles
    )
    if account_key or folder_records:
        db.replace_account_folders(account_key, folder_records)

    return SyncSummary(
        total_chats=len(chats),
        forum_chats=len(forum_entries),
        total_topics=total_topics,
        group_chats=group_count,
        channel_chats=channel_count,
        total_folders=len(folder_names),
        slowmode_chats=slowmode_count,
        accounts_synced=1,
        forum_topic_previews=tuple(forum_previews),
    )


async def sync_all_accounts(
    accounts: Sequence[AccountRuntime],
    db: Database,
    *,
    include_users: bool = False,
) -> SyncSummary:
    """Scan forums+topics, groups, channels, folders, and slowmode across all accounts."""
    total_chats = 0
    forum_chats = 0
    total_topics = 0
    group_chats = 0
    channel_chats = 0
    slowmode_chats = 0
    synced_accounts = 0
    seen_forums: dict[str, tuple[str, ...]] = {}

    for acc in accounts:
        try:
            part = await sync_dialogs_and_topics(
                acc.client,
                db,
                account_key=acc.key,
                include_users=include_users,
            )
            total_chats += part.total_chats
            forum_chats += part.forum_chats
            total_topics += part.total_topics
            group_chats += part.group_chats
            channel_chats += part.channel_chats
            slowmode_chats += part.slowmode_chats
            synced_accounts += 1
            for fname, tlabels in part.forum_topic_previews:
                if fname not in seen_forums or len(tlabels) > len(seen_forums[fname]):
                    seen_forums[fname] = tlabels
        except Exception as exc:
            logger.warning("Scan failed for account '%s' (%s): %s", acc.name, acc.key, exc)

    # Push newly scanned slowmode intervals into every account's rate controller.
    slowmode_map = db.get_chat_slowmode_map()
    for acc in accounts:
        acc.rate_controller.load_slowmode_map(slowmode_map)

    unique_folders = len(db.list_synced_folder_names())
    logger.info(
        "Scanned %d/%d account(s): %d forums (%d topics), %d groups, %d channels, %d folders, %d slow-mode.",
        synced_accounts,
        len(accounts),
        forum_chats,
        total_topics,
        group_chats,
        channel_chats,
        unique_folders,
        slowmode_chats,
    )
    return SyncSummary(
        total_chats=total_chats,
        forum_chats=forum_chats,
        total_topics=total_topics,
        group_chats=group_chats,
        channel_chats=channel_chats,
        total_folders=unique_folders,
        slowmode_chats=slowmode_chats,
        accounts_synced=synced_accounts,
        forum_topic_previews=tuple(seen_forums.items()),
    )
