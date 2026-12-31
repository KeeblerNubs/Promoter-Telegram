"""Unit tests for SQLite WAL database, schema migrations, caching, and routing."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from forwarder.db import ChatRecord, Database, ForumTopicRecord, SCHEMA_VERSION


class TestDatabase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test.db"
        self.db = Database(self.db_path, default_interval_seconds=600)
        self.db.connect()

    def tearDown(self) -> None:
        self.db.close()
        self._tmpdir.cleanup()

    def test_wal_mode_and_schema_version(self) -> None:
        self.assertEqual(self.db.get_journal_mode(), "wal")
        self.assertEqual(self.db.get_schema_version(), SCHEMA_VERSION)
        self.assertEqual(self.db.get_schedule_interval_seconds(), 600)

    def test_migration_from_v1_preserves_existing_rows(self) -> None:
        v1_path = Path(self._tmpdir.name) / "v1.db"
        conn = sqlite3.connect(str(v1_path))
        conn.executescript(
            """
            CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            INSERT INTO settings (key, value) VALUES ('master_enabled', '1');
            PRAGMA user_version = 1;
            """
        )
        conn.commit()
        conn.close()

        migrated = Database(v1_path)
        migrated.connect()
        try:
            self.assertEqual(migrated.get_schema_version(), SCHEMA_VERSION)
            self.assertTrue(migrated.is_master_enabled())
            self.assertTrue(migrated.add_whitelist_pattern("example.com"))
            self.assertEqual(migrated.list_whitelist_patterns(), ["example.com"])
        finally:
            migrated.close()

    def test_shared_routing_and_topic_cache_invalidation(self) -> None:
        src = self.db.add_source(-1001, 0, "Main Source")
        topic_src = self.db.add_source(-1002, 42, "Forum Source")
        dst1 = self.db.add_target(-2001, 0, "Target Channel")
        dst2 = self.db.add_target(-2002, 77, "Target Forum Topic")

        # Initial query populates route cache.
        mapped = self.db.get_mapped_targets(-1001, 0)
        self.assertEqual([t.id for t in mapped], [dst1.id, dst2.id])

        # Forum topic source matches only topic 42 (not topic 99).
        self.assertEqual(len(self.db.get_mapped_targets(-1002, 42)), 2)
        self.assertEqual(len(self.db.get_mapped_targets(-1002, 99)), 0)

        # Mutating targets invalidates both route and target_chat_ids caches.
        self.assertEqual(self.db.get_target_chat_ids(), {-2001, -2002})
        self.db.remove_target(dst1.id)
        self.assertEqual(self.db.get_target_chat_ids(), {-2002})
        self.assertEqual([t.id for t in self.db.get_mapped_targets(-1001, 0)], [dst2.id])
        self.assertEqual(self.db.count_routes(), 2)
        self.db.remove_source(src.id)
        self.db.remove_source(topic_src.id)
        self.assertEqual(self.db.count_routes(), 0)

    def test_message_mappings_and_promo_pool_round_robin(self) -> None:
        self.db.save_message_mapping(-100, 10, -200, 501)
        self.db.save_message_mapping(-100, 10, -201, 601, target_topic_id=12)
        mappings = self.db.get_mappings_for_source_msg(-100, 10)
        self.assertEqual(len(mappings), 2)
        self.assertEqual(mappings[1].target_topic_id, 12)

        removed = self.db.delete_mappings_for_source_msgs([10], source_chat_id=-100)
        self.assertEqual(removed, 2)
        self.assertEqual(self.db.count_message_mappings(), 0)

        p1 = self.db.add_promo(111, 1, preview="First")
        p2 = self.db.add_promo(111, 2, preview="Second")
        self.assertEqual(self.db.next_round_robin_promo().id, p1.id)
        self.assertEqual(self.db.next_round_robin_promo().id, p2.id)
        self.assertEqual(self.db.next_round_robin_promo().id, p1.id)

    def test_dialogs_and_forum_topics_persistence(self) -> None:
        self.db.upsert_chats(
            [
                ChatRecord(-1001, "Alpha", "channel", False, "alpha"),
                ChatRecord(-1002, "Beta Forum", "supergroup", True, None),
            ]
        )
        self.db.replace_forum_topics(
            -1002,
            [ForumTopicRecord(-1002, 1, "General"), ForumTopicRecord(-1002, 5, "Promos")],
        )
        self.assertEqual(len(self.db.list_chats()), 2)
        self.assertEqual([t.topic_id for t in self.db.list_forum_topics(-1002)], [1, 5])


if __name__ == "__main__":
    unittest.main()
