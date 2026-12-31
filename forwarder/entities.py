"""UTF-16 Telegram entity rewriting, URL whitelist, full media & animated emoji preservation."""

from __future__ import annotations

import copy
import io
import logging
import mimetypes
import re
from dataclasses import dataclass
from typing import Any, Sequence
from urllib.parse import urlparse

from telethon import utils
from telethon.errors import (
    FileReferenceExpiredError,
    MediaInvalidError,
    MessageNotModifiedError,
)
from telethon.tl import functions, types

logger = logging.getLogger(__name__)

# Matches explicit http(s) links, t.me links, and bare www URLs.
URL_REGEX = re.compile(
    r"(?:https?://[^\s<>()]+|t\.me/[^\s<>()]+|www\.[^\s<>()]+)",
    re.IGNORECASE,
)

_MIME_DEFAULT_EXT = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "video/mp4": ".mp4",
    "video/webm": ".webm",
    "audio/ogg": ".ogg",
    "audio/mpeg": ".mp3",
    "application/x-tgsticker": ".tgs",
}


@dataclass(frozen=True)
class PreparedItem:
    """In-memory snapshot of a message/album item preserving media metadata, entities & animated emojis."""

    text: str
    entities: tuple[Any, ...]
    media_bytes: bytes | None = None
    file_name: str = ""
    mime_type: str | None = None
    attributes: tuple[Any, ...] = ()
    is_photo: bool = False
    voice_note: bool = False
    video_note: bool = False
    supports_streaming: bool = False
    input_media: Any | None = None

    @property
    def has_media(self) -> bool:
        return self.media_bytes is not None or self.input_media is not None


@dataclass(frozen=True)
class InMemoryPromo:
    """In-memory promo entry (single message or multi-media album) stored for Timed mode."""

    seq_id: int
    items: tuple[PreparedItem, ...]
    preview: str


def _optional_tl_types(*names: str) -> tuple[type, ...]:
    found: list[type] = []
    for name in names:
        tl_type = getattr(types, name, None)
        if isinstance(tl_type, type):
            found.append(tl_type)
    return tuple(found)


# Omitted media wrappers (link preview cards, empty placeholders, unsupported TL types).
OMITTED_MEDIA_TYPES: tuple[type, ...] = _optional_tl_types(
    "MessageMediaEmpty",
    "MessageMediaWebPage",
    "MessageMediaUnsupported",
    "MessageMediaStory",
    "MessageMediaGiveaway",
    "MessageMediaGiveawayResults",
    "MessageMediaPaidMedia",
    "MessageMediaToDo",
)

# Media types Telegram cannot edit in-place.
NON_EDITABLE_MEDIA_TYPES: tuple[type, ...] = _optional_tl_types(
    "MessageMediaPoll",
    "MessageMediaContact",
    "MessageMediaGeo",
    "MessageMediaGeoLive",
    "MessageMediaVenue",
    "MessageMediaDice",
    "MessageMediaGame",
    "MessageMediaInvoice",
)

# Non-downloadable structured media types that convert cleanly to account-independent InputMedia.
STRUCTURED_INPUT_MEDIA_TYPES: tuple[type, ...] = _optional_tl_types(
    "MessageMediaPoll",
    "MessageMediaContact",
    "MessageMediaGeo",
    "MessageMediaGeoLive",
    "MessageMediaVenue",
    "MessageMediaDice",
)

NON_SENDABLE_MEDIA_TYPES: tuple[type, ...] = OMITTED_MEDIA_TYPES + _optional_tl_types(
    "MessageMediaGame",
    "MessageMediaInvoice",
)


# ------------------------------------------------------------------
# UTF-16 Coordinate Conversion & Span Rewriting
# ------------------------------------------------------------------
def utf16_len(text: str) -> int:
    """Return the length of `text` in UTF-16 code units (Telegram entity offset unit)."""
    return len(text.encode("utf-16-le")) // 2


def build_utf16_offset_tables(text: str) -> tuple[list[int], dict[int, int]]:
    """Return (py_to_u16, u16_to_py) lookup maps for `text` (handles astral/ZWJ/custom emojis)."""
    py_to_u16: list[int] = [0] * (len(text) + 1)
    u16_to_py: dict[int, int] = {0: 0}
    u16_pos = 0
    for idx, ch in enumerate(text):
        u16_pos += 2 if ord(ch) > 0xFFFF else 1
        py_to_u16[idx + 1] = u16_pos
        u16_to_py[u16_pos] = idx + 1
    return py_to_u16, u16_to_py


def _clone_entity(entity: Any, *, offset: int, length: int) -> Any:
    cloned = copy.copy(entity)
    cloned.offset = offset
    cloned.length = length
    return cloned


def rewrite_text_with_entities(
    text: str,
    entities: Sequence[Any],
    replacements: Sequence[tuple[int, int, str]],
) -> tuple[str, list[Any]]:
    """Apply non-overlapping Python-index text replacements while adjusting UTF-16 entities.

    Preserves special characters, ZWJ sequences, and MessageEntityCustomEmoji (document_id) verbatim.
    """
    if not replacements:
        return text, [copy.copy(e) for e in entities]

    sorted_ops = sorted(replacements, key=lambda op: (op[0], op[1]))
    clean_ops: list[tuple[int, int, str]] = []
    last_end = 0
    for start, end, repl in sorted_ops:
        if start < last_end or start > end:
            continue
        clean_ops.append((start, end, repl))
        last_end = end

    if not clean_ops:
        return text, [copy.copy(e) for e in entities]

    py_to_u16, _ = build_utf16_offset_tables(text)

    u16_ops: list[tuple[int, int, int]] = []
    out_parts: list[str] = []
    cursor = 0
    for start_py, end_py, repl in clean_ops:
        out_parts.append(text[cursor:start_py])
        out_parts.append(repl)
        cursor = end_py
        u16_ops.append((py_to_u16[start_py], py_to_u16[end_py], utf16_len(repl)))
    out_parts.append(text[cursor:])
    new_text = "".join(out_parts)

    def _map_boundary(pos: int, *, is_end: bool) -> int:
        delta = 0
        for op_start, op_end, repl_u16 in u16_ops:
            if pos <= op_start:
                break
            if op_start < pos < op_end:
                if is_end:
                    return op_start + delta + repl_u16
                return op_start + delta
            delta += repl_u16 - (op_end - op_start)
        return pos + delta

    new_entities: list[Any] = []
    for ent in entities:
        old_start = int(getattr(ent, "offset", 0))
        old_len = int(getattr(ent, "length", 0))
        old_end = old_start + old_len
        if old_len <= 0:
            continue

        new_start = _map_boundary(old_start, is_end=False)
        new_end = _map_boundary(old_end, is_end=True)
        new_len = new_end - new_start
        if new_len <= 0:
            continue
        new_entities.append(_clone_entity(ent, offset=new_start, length=new_len))

    return new_text, new_entities


# ------------------------------------------------------------------
# URL Whitelist Filtering
# ------------------------------------------------------------------
def _normalize_url_host_and_path(raw_url: str) -> tuple[str, str]:
    candidate = raw_url.strip()
    if not candidate:
        return "", ""
    if "://" not in candidate:
        candidate = "https://" + candidate
    parsed = urlparse(candidate)
    host = (parsed.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = (parsed.path or "").lower().rstrip("/")
    return host, path


def is_url_whitelisted(url: str, whitelist: Sequence[str]) -> bool:
    if not whitelist:
        return False
    url_host, url_path = _normalize_url_host_and_path(url)
    if not url_host:
        return False

    for raw_pattern in whitelist:
        pat = raw_pattern.strip().lower()
        if not pat:
            continue
        pat_host, pat_path = _normalize_url_host_and_path(pat)
        if not pat_host:
            continue

        host_matches = url_host == pat_host or url_host.endswith("." + pat_host)
        if not host_matches:
            continue
        if not pat_path:
            return True
        if url_path == pat_path or url_path.startswith(pat_path + "/"):
            return True
    return False


def transform_text_and_entities(
    text: str,
    entities: Sequence[Any],
    *,
    whitelist_enabled: bool = False,
    whitelist: Sequence[str] = (),
) -> tuple[str, list[Any]]:
    """Apply URL Whitelist filtering with exact UTF-16 entity & custom-emoji preservation."""
    working_text = text
    working_entities = [copy.copy(e) for e in entities]

    if whitelist_enabled:
        filtered_entities: list[Any] = []
        for ent in working_entities:
            if isinstance(ent, types.MessageEntityTextUrl):
                ent_url = getattr(ent, "url", "") or ""
                if not is_url_whitelisted(ent_url, whitelist):
                    continue
            filtered_entities.append(ent)
        working_entities = filtered_entities

        _, u16_to_py = build_utf16_offset_tables(working_text)
        removals: list[tuple[int, int, str]] = []
        covered_spans: list[tuple[int, int]] = []

        for ent in working_entities:
            if isinstance(ent, types.MessageEntityUrl):
                u16_start = int(ent.offset)
                u16_end = u16_start + int(ent.length)
                start_py = u16_to_py.get(u16_start)
                end_py = u16_to_py.get(u16_end)
                if start_py is not None and end_py is not None and start_py < end_py:
                    span_url = working_text[start_py:end_py]
                    if not is_url_whitelisted(span_url, whitelist):
                        removals.append((start_py, end_py, ""))
                        covered_spans.append((start_py, end_py))

        for match in URL_REGEX.finditer(working_text):
            s_py, e_py = match.start(), match.end()
            if any(not (e_py <= cs or s_py >= ce) for cs, ce in covered_spans):
                continue
            if not is_url_whitelisted(match.group(0), whitelist):
                removals.append((s_py, e_py, ""))

        if removals:
            working_text, working_entities = rewrite_text_with_entities(
                working_text, working_entities, removals
            )

    return working_text, working_entities


# ------------------------------------------------------------------
# Media Filtering, Metadata Extraction & Rich Cross-Account Sending
# ------------------------------------------------------------------
def extract_forwardable_media(message: Any) -> Any | None:
    """Return message.media if sendable (photos, videos, GIFs, animated stickers, voice, audio,
    video notes, documents, polls, contacts, geo, venues, dice), omitting WebPage/Empty/Unsupported."""
    media = getattr(message, "media", None)
    if media is None:
        return None
    if isinstance(media, NON_SENDABLE_MEDIA_TYPES):
        return None
    return media


def is_editable_media(media: Any) -> bool:
    if media is None:
        return True
    return not isinstance(media, NON_EDITABLE_MEDIA_TYPES)


def get_raw_text_and_entities(message: Any) -> tuple[str, list[Any]]:
    """Extract raw unparsed `message.message` and verbatim `message.entities` (never `message.text`)."""
    raw_text = getattr(message, "message", None)
    if raw_text is None:
        raw_text = ""
    raw_entities = getattr(message, "entities", None)
    entities = list(raw_entities) if raw_entities else []
    return str(raw_text), entities


def extract_topic_id(message: Any) -> int:
    reply_to = getattr(message, "reply_to", None)
    if reply_to is None:
        return 0
    top_id = getattr(reply_to, "reply_to_top_id", None)
    if top_id:
        return int(top_id)
    if getattr(reply_to, "forum_topic", False):
        msg_id = getattr(reply_to, "reply_to_msg_id", None)
        if msg_id:
            return int(msg_id)
    return 0


def build_message_preview(message: Any, max_len: int = 60) -> str:
    raw_text, _ = get_raw_text_and_entities(message)
    cleaned = " ".join(raw_text.split())
    if cleaned:
        return (cleaned[: max_len - 1] + "…") if len(cleaned) > max_len else cleaned
    media = extract_forwardable_media(message)
    if media is not None:
        return f"[{type(media).__name__.replace('MessageMedia', '')}]"
    return "[Empty]"


def _infer_document_metadata(media: Any) -> dict[str, Any]:
    """Extract filename, mime_type, attributes, streaming, voice/video note flags from media."""
    if isinstance(media, types.MessageMediaPhoto):
        return {
            "is_photo": True,
            "file_name": "photo.jpg",
            "mime_type": "image/jpeg",
            "attributes": (),
            "voice_note": False,
            "video_note": False,
            "supports_streaming": False,
        }

    doc = getattr(media, "document", None)
    if doc is None:
        return {
            "is_photo": False,
            "file_name": "media.bin",
            "mime_type": None,
            "attributes": (),
            "voice_note": False,
            "video_note": False,
            "supports_streaming": False,
        }

    mime_type = getattr(doc, "mime_type", None)
    raw_attrs = list(getattr(doc, "attributes", None) or [])
    file_name = ""
    voice_note = False
    video_note = False
    supports_streaming = False

    for attr in raw_attrs:
        if isinstance(attr, types.DocumentAttributeFilename) and getattr(attr, "file_name", None):
            file_name = str(attr.file_name)
        elif isinstance(attr, types.DocumentAttributeAudio) and getattr(attr, "voice", False):
            voice_note = True
        elif isinstance(attr, types.DocumentAttributeVideo):
            if getattr(attr, "round_message", False):
                video_note = True
            if getattr(attr, "supports_streaming", False):
                supports_streaming = True

    if not file_name:
        ext = _MIME_DEFAULT_EXT.get(str(mime_type or "").lower())
        if not ext and mime_type:
            ext = mimetypes.guess_extension(str(mime_type)) or ""
        file_name = f"media{ext or '.bin'}"

    return {
        "is_photo": False,
        "file_name": file_name,
        "mime_type": mime_type,
        "attributes": tuple(copy.copy(a) for a in raw_attrs),
        "voice_note": voice_note,
        "video_note": video_note,
        "supports_streaming": supports_streaming,
    }


async def prepare_item_from_message(downloader_client: Any, message: Any) -> PreparedItem | None:
    """Convert any Telegram message into a self-contained PreparedItem preserving all media & entities."""
    raw_text, entities = get_raw_text_and_entities(message)
    media = extract_forwardable_media(message)

    if media is None:
        if not raw_text:
            return None
        return PreparedItem(text=raw_text, entities=tuple(copy.copy(e) for e in entities))

    # Structured non-file media (Polls, Contacts, Locations, Venues, Animated Dice):
    if isinstance(media, STRUCTURED_INPUT_MEDIA_TYPES):
        try:
            input_media = utils.get_input_media(media)
        except Exception as exc:
            logger.warning("Could not convert structured media %s: %s", type(media).__name__, exc)
            input_media = None
        if input_media is not None or raw_text:
            return PreparedItem(
                text=raw_text,
                entities=tuple(copy.copy(e) for e in entities),
                input_media=input_media,
            )
        return None

    # Binary media (Photos, Videos, GIFs, Animated Stickers, Voice Notes, Video Notes, Audio, Documents):
    meta = _infer_document_metadata(media)
    media_bytes = await downloader_client.download_media(message, file=bytes)
    if media_bytes is None and not raw_text:
        return None

    return PreparedItem(
        text=raw_text,
        entities=tuple(copy.copy(e) for e in entities),
        media_bytes=media_bytes if isinstance(media_bytes, (bytes, bytearray)) else None,
        file_name=meta["file_name"],
        mime_type=meta["mime_type"],
        attributes=meta["attributes"],
        is_photo=meta["is_photo"],
        voice_note=meta["voice_note"],
        video_note=meta["video_note"],
        supports_streaming=meta["supports_streaming"],
    )


def _named_bytes_io(data: bytes, file_name: str) -> io.BytesIO:
    buf = io.BytesIO(data)
    buf.name = file_name or "media.bin"
    return buf


async def resolve_account_media_handles(
    client: Any, items: Sequence[PreparedItem]
) -> list[PreparedItem]:
    """Upload binary media ONCE per account via UploadMediaRequest(InputPeerSelf()).

    Produces reusable server-side InputMedia handles (zero Saved Messages clutter, zero DB writes)
    so broadcasting a video/photo/album to 50+ groups only uploads the file once per account.
    Falls back cleanly to raw bytes if the client doesn't support UploadMediaRequest.
    """
    upload_fn = getattr(client, "upload_file", None)
    if not callable(upload_fn) or not callable(client):
        return list(items)

    resolved: list[PreparedItem] = []
    for item in items:
        if item.media_bytes is None or item.input_media is not None:
            resolved.append(item)
            continue
        try:
            input_file = await upload_fn(_named_bytes_io(item.media_bytes, item.file_name))
            if item.is_photo:
                uploaded_media: Any = types.InputMediaUploadedPhoto(file=input_file)
            else:
                uploaded_media = types.InputMediaUploadedDocument(
                    file=input_file,
                    mime_type=item.mime_type or "application/octet-stream",
                    attributes=list(item.attributes),
                )
            server_media = await client(
                functions.messages.UploadMediaRequest(
                    peer=types.InputPeerSelf(),
                    media=uploaded_media,
                )
            )
            if isinstance(server_media, types.MessageMediaPhoto) and getattr(
                server_media, "photo", None
            ):
                handle = utils.get_input_media(server_media.photo)
            elif isinstance(server_media, types.MessageMediaDocument) and getattr(
                server_media, "document", None
            ):
                handle = utils.get_input_media(
                    server_media.document,
                    supports_streaming=item.supports_streaming,
                )
            else:
                handle = utils.get_input_media(server_media)

            resolved.append(
                PreparedItem(
                    text=item.text,
                    entities=item.entities,
                    media_bytes=None,
                    file_name=item.file_name,
                    mime_type=item.mime_type,
                    attributes=item.attributes,
                    is_photo=item.is_photo,
                    voice_note=item.voice_note,
                    video_note=item.video_note,
                    supports_streaming=item.supports_streaming,
                    input_media=handle,
                )
            )
        except Exception as exc:
            logger.debug(
                "UploadMediaRequest fallback to direct send_file for %s: %s",
                item.file_name,
                exc,
            )
            resolved.append(item)
    return resolved


async def send_prepared_items(
    client: Any,
    target_chat_id: int,
    items: Sequence[PreparedItem],
    *,
    reply_to: int | None = None,
    whitelist_enabled: bool = False,
    whitelist: Sequence[str] = (),
) -> list[Any]:
    """Send PreparedItem(s) cleanly preserving all media types, attributes, special chars & custom emojis."""
    if not items:
        return []

    reply_to_arg = reply_to if reply_to and reply_to > 0 else None
    album_candidates: list[tuple[PreparedItem, str, list[Any]]] = []
    structured_items: list[tuple[PreparedItem, str, list[Any]]] = []
    text_items: list[tuple[str, list[Any]]] = []

    for item in items:
        text, entities = transform_text_and_entities(
            item.text,
            item.entities,
            whitelist_enabled=whitelist_enabled,
            whitelist=whitelist,
        )
        if item.media_bytes is not None:
            album_candidates.append((item, text, entities))
        elif item.input_media is not None:
            # Resolved photo/document InputMedia handles can also be batched as albums!
            if isinstance(item.input_media, (types.InputMediaPhoto, types.InputMediaDocument)):
                album_candidates.append((item, text, entities))
            else:
                structured_items.append((item, text, entities))
        elif text:
            text_items.append((text, entities))

    sent: list[Any] = []

    def _file_payload(it: PreparedItem) -> Any:
        if it.input_media is not None:
            return it.input_media
        return _named_bytes_io(it.media_bytes or b"", it.file_name)

    if len(album_candidates) > 1:
        files = [_file_payload(it) for it, _, _ in album_candidates]
        captions = [text for _, text, _ in album_candidates]
        entities_list = [list(ents) for _, _, ents in album_candidates]
        supports_stream = any(it.supports_streaming for it, _, _ in album_candidates)
        res = await client.send_file(
            target_chat_id,
            file=files,
            caption=captions,
            formatting_entities=entities_list,
            reply_to=reply_to_arg,
            supports_streaming=supports_stream,
            parse_mode=None,
        )
        if isinstance(res, list):
            sent.extend(res)
        elif res is not None:
            sent.append(res)
    elif len(album_candidates) == 1:
        it, text, entities = album_candidates[0]
        file_obj = _file_payload(it)
        kwargs: dict[str, Any] = {
            "caption": text,
            "formatting_entities": entities or None,
            "reply_to": reply_to_arg,
            "parse_mode": None,
        }
        if it.input_media is None and not it.is_photo:
            if it.attributes:
                kwargs["attributes"] = list(it.attributes)
            if it.mime_type:
                kwargs["mime_type"] = it.mime_type
            if it.voice_note:
                kwargs["voice_note"] = True
            if it.video_note:
                kwargs["video_note"] = True
            if it.supports_streaming:
                kwargs["supports_streaming"] = True
        elif it.supports_streaming:
            kwargs["supports_streaming"] = True
        res = await client.send_file(target_chat_id, file=file_obj, **kwargs)
        if res is not None:
            sent.append(res)

    for it, text, entities in structured_items:
        res = await client.send_file(
            target_chat_id,
            file=it.input_media,
            caption=text or None,
            formatting_entities=entities or None,
            reply_to=reply_to_arg,
            parse_mode=None,
        )
        if res is not None:
            sent.append(res)

    for text, entities in text_items:
        res = await client.send_message(
            target_chat_id,
            message=text,
            formatting_entities=entities or None,
            link_preview=False,
            reply_to=reply_to_arg,
            parse_mode=None,
        )
        if res is not None:
            sent.append(res)

    return sent


async def send_single_message(
    client: Any,
    target_chat_id: int,
    source_message: Any,
    *,
    reply_to: int | None = None,
    file_override: Any | None = None,
    whitelist_enabled: bool = False,
    whitelist: Sequence[str] = (),
) -> Any | None:
    """Copy a single message cleanly without 'Forwarded from' header."""
    raw_text, entities = get_raw_text_and_entities(source_message)
    raw_text, entities = transform_text_and_entities(
        raw_text,
        entities,
        whitelist_enabled=whitelist_enabled,
        whitelist=whitelist,
    )
    media = file_override if file_override is not None else extract_forwardable_media(source_message)
    reply_to_arg = reply_to if reply_to and reply_to > 0 else None

    if media is not None:
        return await client.send_file(
            target_chat_id,
            file=media,
            caption=raw_text,
            formatting_entities=entities or None,
            reply_to=reply_to_arg,
            parse_mode=None,
        )

    if not raw_text:
        return None

    return await client.send_message(
        target_chat_id,
        message=raw_text,
        formatting_entities=entities or None,
        link_preview=False,
        reply_to=reply_to_arg,
        parse_mode=None,
    )


async def send_album_messages(
    client: Any,
    target_chat_id: int,
    source_messages: Sequence[Any],
    *,
    reply_to: int | None = None,
    files_override: Sequence[Any] | None = None,
    whitelist_enabled: bool = False,
    whitelist: Sequence[str] = (),
) -> list[Any]:
    """Copy a coalesced album via send_file with per-item captions & formatting_entities."""
    if not source_messages:
        return []

    ordered = sorted(source_messages, key=lambda m: getattr(m, "id", 0))
    media_items: list[Any] = []
    captions: list[str] = []
    entities_per_item: list[list[Any]] = []
    fallback_text_msgs: list[Any] = []

    for idx, msg in enumerate(ordered):
        override_item = (
            files_override[idx]
            if files_override is not None and idx < len(files_override)
            else None
        )
        media = override_item if override_item is not None else extract_forwardable_media(msg)
        if media is not None:
            raw_text, entities = get_raw_text_and_entities(msg)
            raw_text, entities = transform_text_and_entities(
                raw_text,
                entities,
                whitelist_enabled=whitelist_enabled,
                whitelist=whitelist,
            )
            media_items.append(media)
            captions.append(raw_text)
            entities_per_item.append(list(entities))
        else:
            fallback_text_msgs.append(msg)

    reply_to_arg = reply_to if reply_to and reply_to > 0 else None

    if not media_items:
        sent: list[Any] = []
        for msg in fallback_text_msgs:
            res = await send_single_message(
                client,
                target_chat_id,
                msg,
                reply_to=reply_to_arg,
                whitelist_enabled=whitelist_enabled,
                whitelist=whitelist,
            )
            if res is not None:
                sent.append(res)
        return sent

    if len(media_items) == 1:
        sent_msg = await client.send_file(
            target_chat_id,
            file=media_items[0],
            caption=captions[0],
            formatting_entities=entities_per_item[0] or None,
            reply_to=reply_to_arg,
            parse_mode=None,
        )
        return [sent_msg] if sent_msg is not None else []

    result = await client.send_file(
        target_chat_id,
        file=media_items,
        caption=captions,
        formatting_entities=entities_per_item,
        reply_to=reply_to_arg,
        parse_mode=None,
    )
    if isinstance(result, list):
        return result
    return [result] if result is not None else []


async def edit_mirrored_message(
    client: Any,
    target_chat_id: int,
    target_msg_id: int,
    source_message: Any,
    *,
    whitelist_enabled: bool = False,
    whitelist: Sequence[str] = (),
) -> bool:
    """Mirror an edit onto a previously forwarded message."""
    raw_media = getattr(source_message, "media", None)
    if not is_editable_media(raw_media):
        return False

    raw_text, entities = get_raw_text_and_entities(source_message)
    raw_text, entities = transform_text_and_entities(
        raw_text,
        entities,
        whitelist_enabled=whitelist_enabled,
        whitelist=whitelist,
    )
    media = extract_forwardable_media(source_message)

    try:
        if media is not None:
            try:
                await client.edit_message(
                    target_chat_id,
                    target_msg_id,
                    text=raw_text,
                    file=media,
                    formatting_entities=entities or None,
                    link_preview=False,
                    parse_mode=None,
                )
                return True
            except (MediaInvalidError, FileReferenceExpiredError) as exc:
                logger.warning(
                    "Media edit failed (%s) on %s/%s; falling back to text-only edit.",
                    type(exc).__name__,
                    target_chat_id,
                    target_msg_id,
                )

        await client.edit_message(
            target_chat_id,
            target_msg_id,
            text=raw_text,
            formatting_entities=entities or None,
            link_preview=False,
            parse_mode=None,
        )
        return True
    except MessageNotModifiedError:
        return True
