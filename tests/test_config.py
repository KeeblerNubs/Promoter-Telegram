"""Unit tests for configuration parsing, validation, and human duration helpers."""

from __future__ import annotations

import unittest
from pathlib import Path

from forwarder.config import ConfigError, format_duration, load_config, parse_duration


class TestDurationParsing(unittest.TestCase):
    def test_valid_human_durations(self) -> None:
        self.assertEqual(parse_duration("30s"), 30)
        self.assertEqual(parse_duration("15m"), 900)
        self.assertEqual(parse_duration("2h"), 7200)
        self.assertEqual(parse_duration("1h30m"), 5400)
        self.assertEqual(parse_duration("1d 2h 30s"), 86400 + 7200 + 30)
        self.assertEqual(parse_duration("120"), 120)
        self.assertEqual(parse_duration(45), 45)

    def test_invalid_durations_raise(self) -> None:
        for bad in ("", "5s", "0m", "abc", "10x", "15m5", "40d"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_duration(bad)

    def test_format_duration(self) -> None:
        self.assertEqual(format_duration(0), "0s")
        self.assertEqual(format_duration(30), "30s")
        self.assertEqual(format_duration(900), "15m")
        self.assertEqual(format_duration(5400), "1h 30m")
        self.assertEqual(format_duration(90061), "1d 1h 1m 1s")


class TestConfigLoading(unittest.TestCase):
    def _base_env(self) -> dict[str, str]:
        return {
            "API_ID": "123456",
            "API_HASH": "abcdef1234567890",
            "BOT_TOKEN": "123456:ABCDEF_token",
            "ADMIN_ID": "999888777",
            "USER_SESSION": "1BVtsOHo...",
        }

    def test_loads_valid_config_with_defaults_and_overrides(self) -> None:
        env = self._base_env()
        env.update(
            {
                "DB_PATH": "/tmp/custom.db",
                "SCHEDULE_INTERVAL": "2h",
                "GLOBAL_SEND_RATE": "3.5",
                "GLOBAL_SEND_BURST": "8",
                "DISPATCH_CONCURRENCY": "4",
                "PER_CHAT_MIN_INTERVAL": "1.5",
                "MAX_FLOOD_RETRY_SECONDS": "45",
                "MAX_FLOOD_RETRIES": "3",
                "PEER_FLOOD_PAUSE_SECONDS": "600",
                "LOOP_RING_SIZE": "4000",
            }
        )
        cfg = load_config(env, load_dotenv_file=False)
        self.assertEqual(cfg.api_id, 123456)
        self.assertEqual(cfg.admin_id, 999888777)
        self.assertEqual(cfg.db_path, Path("/tmp/custom.db"))
        self.assertEqual(cfg.default_schedule_interval_seconds, 7200)
        self.assertAlmostEqual(cfg.global_send_rate, 3.5)
        self.assertEqual(cfg.global_send_burst, 8)
        self.assertEqual(cfg.dispatch_concurrency, 4)
        self.assertAlmostEqual(cfg.per_chat_min_interval, 1.5)
        self.assertEqual(cfg.max_flood_retry_seconds, 45)
        self.assertEqual(cfg.max_flood_retries, 3)
        self.assertEqual(cfg.peer_flood_pause_seconds, 600)
        self.assertEqual(cfg.loop_ring_size, 4000)

    def test_fails_fast_when_required_fields_missing(self) -> None:
        with self.assertRaises(ConfigError) as ctx:
            load_config({}, load_dotenv_file=False)
        msg = str(ctx.exception)
        self.assertIn("USER_SESSION", msg)
        self.assertIn("generate_session.py", msg)
        self.assertIn("BOT_TOKEN", msg)
        self.assertIn("ADMIN_ID", msg)

    def test_rejects_invalid_schedule_interval_and_rate(self) -> None:
        env = self._base_env()
        env["SCHEDULE_INTERVAL"] = "2s"
        env["GLOBAL_SEND_RATE"] = "0.1"
        with self.assertRaises(ConfigError) as ctx:
            load_config(env, load_dotenv_file=False)
        msg = str(ctx.exception)
        self.assertIn("SCHEDULE_INTERVAL", msg)
        self.assertIn("GLOBAL_SEND_RATE", msg)


if __name__ == "__main__":
    unittest.main()
