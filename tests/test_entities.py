"""Unit tests for UTF-16 entity rewriting, URL whitelist filtering, and media helpers."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telethon.errors import FileReferenceExpiredError, MediaInvalidError
from telethon.tl import types

from forwarder.entities import (
    edit_mirrored_message,
    extract_forwardable_media,
    is_editable_media,
    is_url_whitelisted,
    rewrite_text_with_entities,
    transform_text_and_entities,
    utf16_len,
)


class TestUtf16EntityRewriting(unittest.TestCase):
    def test_utf16_length_handles_astral_emojis(self) -> None:
        self.assertEqual(utf16_len("🚀"), 2)
        self.assertEqual(utf16_len("🚀 hi"), 5)

    def test_rewrite_preserves_utf16_entity_offsets_after_emoji(self) -> None:
        text = "🚀 Visit https://old.example/deal now 🔥 BOLD"
        url_start = utf16_len("🚀 Visit ")
        url_len = utf16_len("https://old.example/deal")
        bold_start = utf16_len("🚀 Visit https://old.example/deal now 🔥 ")
        entities = [
            types.MessageEntityUrl(offset=url_start, length=url_len),
            types.MessageEntityBold(offset=bold_start, length=4),
        ]

        py_start = text.index("https://old.example/deal")
        py_end = py_start + len("https://old.example/deal")
        new_text, new_entities = rewrite_text_with_entities(
            text, entities, [(py_start, py_end, "https://new.io/x")]
        )

        self.assertEqual(new_text, "🚀 Visit https://new.io/x now 🔥 BOLD")
        self.assertEqual(len(new_entities), 2)
        self.assertEqual(new_entities[0].offset, utf16_len("🚀 Visit "))
        self.assertEqual(new_entities[0].length, utf16_len("https://new.io/x"))
        self.assertEqual(new_entities[1].offset, utf16_len("🚀 Visit https://new.io/x now 🔥 "))
        self.assertEqual(new_entities[1].length, 4)

    def test_whitelist_strips_non_whitelisted_urls_and_shifts_utf16_entities(self) -> None:
        text = "🔥 Join Here or visit https://spam.bad/ref and https://ok.mysite.com/go ✨END"
        join_offset = utf16_len("🔥 ")
        spam_offset = utf16_len("🔥 Join Here or visit ")
        spam_len = utf16_len("https://spam.bad/ref")
        ok_offset = utf16_len("🔥 Join Here or visit https://spam.bad/ref and ")
        ok_len = utf16_len("https://ok.mysite.com/go")
        end_offset = utf16_len(
            "🔥 Join Here or visit https://spam.bad/ref and https://ok.mysite.com/go ✨"
        )
        entities = [
            types.MessageEntityTextUrl(
                offset=join_offset, length=9, url="https://blocked.org/invite"
            ),
            types.MessageEntityUrl(offset=spam_offset, length=spam_len),
            types.MessageEntityUrl(offset=ok_offset, length=ok_len),
            types.MessageEntityBold(offset=end_offset, length=3),
        ]

        new_text, new_entities = transform_text_and_entities(
            text,
            entities,
            whitelist_enabled=True,
            whitelist=["mysite.com"],
        )

        self.assertNotIn("spam.bad", new_text)
        self.assertIn("Join Here", new_text)
        self.assertIn("https://ok.mysite.com/go", new_text)
        self.assertFalse(any(isinstance(e, types.MessageEntityTextUrl) for e in new_entities))

        bold_ent = next(e for e in new_entities if isinstance(e, types.MessageEntityBold))
        self.assertEqual(bold_ent.offset, utf16_len(new_text) - 3)
        self.assertEqual(bold_ent.length, 3)

    def test_whitelist_domain_and_path_matching(self) -> None:
        self.assertTrue(is_url_whitelisted("https://sub.example.com/a", ["example.com"]))
        self.assertFalse(is_url_whitelisted("https://notexample.com/a", ["example.com"]))
        self.assertTrue(is_url_whitelisted("https://t.me/mychan/99", ["t.me/mychan"]))
        self.assertFalse(is_url_whitelisted("https://t.me/other/99", ["t.me/mychan"]))


class TestMediaHelpers(unittest.IsolatedAsyncioTestCase):
    def test_media_filtering_and_editability(self) -> None:
        webpage = types.MessageMediaWebPage(webpage=types.WebPageEmpty(id=1))
        empty = types.MessageMediaEmpty()
        unsupported = types.MessageMediaUnsupported()
        poll = types.MessageMediaPoll(
            poll=types.Poll(
                id=1,
                question=types.TextWithEntities(text="Q", entities=[]),
                answers=[],
                hash=0,
            ),
            results=types.PollResults(),
        )
        photo = types.MessageMediaPhoto(photo=types.PhotoEmpty(id=1))

        self.assertIsNone(extract_forwardable_media(SimpleNamespace(media=webpage)))
        self.assertIsNone(extract_forwardable_media(SimpleNamespace(media=empty)))
        self.assertIsNone(extract_forwardable_media(SimpleNamespace(media=unsupported)))
        self.assertIs(extract_forwardable_media(SimpleNamespace(media=photo)), photo)

        self.assertFalse(is_editable_media(poll))
        self.assertTrue(is_editable_media(photo))
        self.assertTrue(is_editable_media(None))

    async def test_edit_falls_back_to_text_only_on_media_invalid_or_expired(self) -> None:
        for exc_cls in (MediaInvalidError, FileReferenceExpiredError):
            with self.subTest(exc_cls=exc_cls.__name__):
                client = SimpleNamespace()
                client.edit_message = AsyncMock(
                    side_effect=[exc_cls(request=None), True]
                )
                photo = types.MessageMediaPhoto(photo=types.PhotoEmpty(id=1))
                src_msg = SimpleNamespace(message="Updated caption", entities=[], media=photo)

                ok = await edit_mirrored_message(client, -200, 99, src_msg)
                self.assertTrue(ok)
                self.assertEqual(client.edit_message.await_count, 2)
                first_kwargs = client.edit_message.await_args_list[0].kwargs
                second_kwargs = client.edit_message.await_args_list[1].kwargs
                self.assertIn("file", first_kwargs)
                self.assertNotIn("file", second_kwargs)
                self.assertEqual(second_kwargs["text"], "Updated caption")
                self.assertIsNone(second_kwargs["parse_mode"])
                self.assertFalse(second_kwargs["link_preview"])

    async def test_all_media_special_chars_and_animated_custom_emojis_preserved(self) -> None:
        from forwarder.entities import prepare_item_from_message, send_prepared_items

        # 1) Special characters + ZWJ emoji + animated Telegram Premium custom emoji entity.
        special_text = "✨ *raw* _chars_ [a](b) ~s~ `c` <tag> & \\ 👨‍👩‍👧‍👦 🔥"
        custom_emoji_offset = utf16_len("✨ *raw* _chars_ [a](b) ~s~ `c` <tag> & \\ 👨‍👩‍👧‍👦 ")
        custom_emoji = types.MessageEntityCustomEmoji(
            offset=custom_emoji_offset, length=2, document_id=543210987654321
        )

        # 2) Animated GIF / streaming video document preserves filename, mime_type & attributes.
        gif_attrs = [
            types.DocumentAttributeAnimated(),
            types.DocumentAttributeVideo(duration=4, w=480, h=480, supports_streaming=True),
            types.DocumentAttributeFilename(file_name="promo_anim.mp4"),
        ]
        gif_doc = SimpleNamespace(mime_type="video/mp4", attributes=gif_attrs)
        gif_media = SimpleNamespace(document=gif_doc)
        gif_msg = SimpleNamespace(
            message=special_text,
            entities=[custom_emoji],
            media=gif_media,
        )

        downloader = SimpleNamespace(download_media=AsyncMock(return_value=b"mp4-binary"))
        item = await prepare_item_from_message(downloader, gif_msg)
        self.assertIsNotNone(item)
        self.assertEqual(item.file_name, "promo_anim.mp4")
        self.assertEqual(item.mime_type, "video/mp4")
        self.assertTrue(item.supports_streaming)
        self.assertEqual(len(item.attributes), 3)
        self.assertEqual(item.entities[0].document_id, 543210987654321)

        sender = SimpleNamespace(send_file=AsyncMock(return_value=SimpleNamespace(id=77)))
        await send_prepared_items(sender, -200, [item])
        sender.send_file.assert_awaited_once()
        kwargs = sender.send_file.await_args.kwargs
        self.assertEqual(kwargs["file"].name, "promo_anim.mp4")
        self.assertEqual(kwargs["caption"], special_text)
        self.assertEqual(kwargs["formatting_entities"][0].document_id, 543210987654321)
        self.assertEqual(kwargs["mime_type"], "video/mp4")
        self.assertTrue(kwargs["supports_streaming"])
        self.assertIsNone(kwargs["parse_mode"])

        # 3) Structured media (Poll / Dice / Contact / Geo) converts without dropping.
        dice_msg = SimpleNamespace(
            message="",
            entities=[],
            media=types.MessageMediaDice(value=6, emoticon="🎲"),
        )
        dice_item = await prepare_item_from_message(downloader, dice_msg)
        self.assertIsNotNone(dice_item)
        self.assertIsInstance(dice_item.input_media, types.InputMediaDice)
        await send_prepared_items(sender, -200, [dice_item])
        self.assertIsInstance(sender.send_file.await_args.kwargs["file"], types.InputMediaDice)

    async def test_upload_once_reuses_input_media_handle_across_all_targets(self) -> None:
        from forwarder.db import Database, EndpointRecord
        from forwarder.entities import PreparedItem
        from forwarder.handlers.forwarder import InstantForwarder
        from forwarder.rate_limiter import AdaptiveRateController, ForwardDispatcher
        import asyncio
        import tempfile
        from pathlib import Path

        doc = types.Document(
            id=999,
            access_hash=12345,
            file_reference=b"ref",
            date=None,
            mime_type="video/mp4",
            size=1024,
            dc_id=1,
            attributes=[],
        )

        async def _call_rpc(req):
            return types.MessageMediaDocument(document=doc)

        client = AsyncMock(side_effect=_call_rpc)
        client.upload_file = AsyncMock(
            return_value=types.InputFile(id=1, parts=1, name="clip.mp4", md5_checksum="")
        )
        client.send_file = AsyncMock(return_value=SimpleNamespace(id=501))

        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "u.db")
            db.connect()
            rc = AdaptiveRateController(
                global_rate=100.0,
                burst=100,
                per_chat_min_interval=0.0,
                per_chat_jitter=0.0,
                max_sends_per_minute=0,
            )
            disp = ForwardDispatcher(rc, concurrency=3)
            await disp.start()
            try:
                fwd = InstantForwarder(client, db, disp)
                item = PreparedItem(
                    text="Promo video",
                    entities=(),
                    media_bytes=b"0123456789",
                    file_name="clip.mp4",
                    mime_type="video/mp4",
                    supports_streaming=True,
                )
                targets = [
                    EndpointRecord(i, -1000 - i, 0, f"G{i}", True) for i in range(1, 6)
                ]
                futs = fwd.dispatch_prepared_items([item], targets)
                await asyncio.gather(*futs)

                # Uploaded ONCE, reused across all 5 target chats!
                self.assertEqual(client.upload_file.await_count, 1)
                self.assertEqual(client.await_count, 1)
                self.assertEqual(client.send_file.await_count, 5)
                for call in client.send_file.await_args_list:
                    self.assertIsInstance(call.kwargs["file"], types.InputMediaDocument)
            finally:
                await disp.stop()
                db.close()


if __name__ == "__main__":
    unittest.main()
