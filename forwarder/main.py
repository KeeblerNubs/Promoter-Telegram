"""Multi-account + Admin Control Bot supervised asyncio lifecycle with safety guards."""

from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import signal
import sys
from pathlib import Path
from typing import Any

from telethon import TelegramClient
from telethon.sessions import StringSession

from forwarder import __version__
from forwarder.config import AccountConfig, Config
from forwarder.db import Database
from forwarder.handlers.admin_bot import AdminBotUI
from forwarder.handlers.auto_reply import AutoReplyHandler
from forwarder.handlers.forwarder import InstantForwarder
from forwarder.handlers.timed_forwarder import TimedForwarder
from forwarder.rate_limiter import AccountRuntime, AdaptiveRateController, ForwardDispatcher

logger = logging.getLogger(__name__)


class SessionAuthError(RuntimeError):
    """Raised when a userbot session is missing, invalid, expired, or belongs to a bot account."""


class InstanceLockError(RuntimeError):
    """Raised when another instance is already running with the same sessions."""


def _is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        # Windows-native PID check (os.kill(pid, 0) fails with WinError 87 on Windows).
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return False
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class ProcessLock:
    """Cross-platform (Windows & POSIX) single-instance lockfile preventing AuthKeyDuplicatedError."""

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = Path(lock_path)
        self._acquired = False

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(
                    str(self.lock_path),
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                )
                try:
                    os.write(fd, str(os.getpid()).encode("ascii"))
                finally:
                    os.close(fd)
                self._acquired = True
                return
            except FileExistsError:
                existing_pid = self._read_existing_pid()
                if existing_pid and existing_pid != os.getpid() and _is_pid_running(existing_pid):
                    raise InstanceLockError(
                        f"Another instance is already running (PID {existing_pid}, lock: {self.lock_path}).\n"
                        "Running two instances with the same Telegram StringSessions triggers "
                        "AuthKeyDuplicatedError and disconnects your accounts. Close the existing "
                        "PowerShell window first."
                    )
                # Stale lock left after a hard crash — reclaim cleanly.
                try:
                    self.lock_path.unlink(missing_ok=True)
                except OSError:
                    pass

        raise InstanceLockError(f"Could not acquire instance lock at {self.lock_path}.")

    def _read_existing_pid(self) -> int:
        try:
            return int(self.lock_path.read_text(encoding="ascii").strip())
        except Exception:
            return 0

    def release(self) -> None:
        if not self._acquired:
            return
        self._acquired = False
        try:
            if self._read_existing_pid() == os.getpid():
                self.lock_path.unlink(missing_ok=True)
        except OSError:
            pass


async def verify_userbot_session(userbot: Any, *, account_label: str = "USER_SESSION") -> Any:
    """Connect and verify a userbot session non-interactively (never prompts stdin)."""
    await userbot.connect()
    authorized = await userbot.is_user_authorized()
    if not authorized:
        raise SessionAuthError(
            f"{account_label} is invalid or expired. Refusing to prompt interactively.\n"
            "Generate a fresh StringSession locally with:\n"
            "  python scripts/generate_session.py"
        )
    me = await userbot.get_me()
    if me is None:
        raise SessionAuthError(
            f"Unable to resolve profile for {account_label}. Regenerate via:\n"
            "  python scripts/generate_session.py"
        )
    if getattr(me, "bot", False):
        raise SessionAuthError(
            f"{account_label} belongs to a Telegram bot account, not a human user account.\n"
            "Generate a personal user StringSession via:\n"
            "  python scripts/generate_session.py"
        )
    return me


class ForwarderApplication:
    """Supervises 1..N isolated userbot clients + 1 Admin Control Bot in a single asyncio loop."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.db = Database(
            config.db_path,
            default_interval_seconds=config.default_schedule_interval_seconds,
        )
        self.db.connect()
        lock_file = (
            config.db_path.parent / "forwarder.lock"
            if str(config.db_path) != ":memory:"
            else Path("data/forwarder.lock")
        )
        self.process_lock = ProcessLock(lock_file)

        account_configs: list[AccountConfig] = (
            list(config.accounts)
            if config.accounts
            else [
                AccountConfig(
                    key="acc_1_main",
                    name="Main",
                    api_id=config.api_id,
                    api_hash=config.api_hash,
                    session=config.user_session,
                )
            ]
        )

        self.accounts: list[AccountRuntime] = []
        for acc_cfg in account_configs:
            client = TelegramClient(
                StringSession(acc_cfg.session),
                acc_cfg.api_id,
                acc_cfg.api_hash,
                sequential_updates=False,
                auto_reconnect=True,
                connection_retries=None,
                retry_delay=2,
                request_retries=3,
            )
            # Preserve raw formatting entities verbatim and NEVER let Telethon silently
            # sleep on FloodWait/SlowModeWait behind our AdaptiveRateController's back.
            client.parse_mode = None
            client.flood_sleep_threshold = 0

            rc = AdaptiveRateController(
                global_rate=config.global_send_rate,
                burst=config.global_send_burst,
                per_chat_min_interval=config.per_chat_min_interval,
                max_sends_per_minute=config.max_sends_per_minute,
                send_jitter_min=config.send_jitter_min,
                send_jitter_max=config.send_jitter_max,
                peer_flood_pause_seconds=config.peer_flood_pause_seconds,
            )
            disp = ForwardDispatcher(
                rc,
                concurrency=config.dispatch_concurrency,
                max_flood_retry_seconds=config.max_flood_retry_seconds,
                max_flood_retries=config.max_flood_retries,
                max_slowmode_retry_seconds=config.max_slowmode_retry_seconds,
                max_slowmode_retries=config.max_slowmode_retries,
                ring_buffer_size=config.loop_ring_size,
                on_slowmode_learned=self.db.update_chat_slowmode,
            )
            self.accounts.append(
                AccountRuntime(
                    key=acc_cfg.key,
                    name=acc_cfg.name,
                    client=client,
                    rate_controller=rc,
                    dispatcher=disp,
                )
            )

        self.userbot = self.accounts[0].client
        self.rate_controller = self.accounts[0].rate_controller
        self.dispatcher = self.accounts[0].dispatcher

        config.bot_session_path.parent.mkdir(parents=True, exist_ok=True)
        self.bot = TelegramClient(
            str(config.bot_session_path),
            config.api_id,
            config.api_hash,
            sequential_updates=False,
            auto_reconnect=True,
            connection_retries=None,
            retry_delay=2,
            request_retries=3,
        )

        self.instant_forwarder = InstantForwarder(
            self.userbot,
            self.db,
            self.dispatcher,
            accounts=self.accounts,
            album_coalesce_seconds=config.album_coalesce_seconds,
        )
        self.timed_forwarder = TimedForwarder(
            self.userbot,
            self.db,
            self.dispatcher,
            self.instant_forwarder,
        )
        self.auto_reply = AutoReplyHandler(
            self.userbot,
            self.db,
            self.dispatcher,
            self.instant_forwarder,
            self.timed_forwarder,
            default_cooldown_seconds=config.auto_reply_cooldown_seconds,
        )
        self.admin_ui = AdminBotUI(
            self.bot,
            self.userbot,
            self.db,
            self.dispatcher,
            self.timed_forwarder,
            admin_id=config.admin_id,
            accounts=self.accounts,
            album_coalesce_seconds=config.album_coalesce_seconds,
        )
        for acc in self.accounts:
            acc.dispatcher.on_alert = self.admin_ui.send_admin_alert

        self.timed_forwarder.on_progress = self.admin_ui.render_live_progress
        self.timed_forwarder.on_report = self.admin_ui.report_broadcast_completion

        self._stop_event = asyncio.Event()

    def request_shutdown(self) -> None:
        self._stop_event.set()

    async def _warm_entity_caches(self) -> None:
        """Warm StringSession in-memory entity caches concurrently so sends skip cold lookups."""
        async def _warm_one(acc: AccountRuntime) -> None:
            try:
                dialogs = await acc.client.get_dialogs(limit=None)
                logger.info(
                    "Entity cache warmed for [%s]: %d dialog(s) loaded.",
                    acc.name,
                    len(dialogs),
                )
            except Exception as exc:
                logger.warning("Entity cache warmup skipped for [%s]: %s", acc.name, exc)

        await asyncio.gather(*(_warm_one(acc) for acc in self.accounts))

    async def start(self) -> None:
        self.process_lock.acquire()
        try:
            self.db.connect()
            slowmode_map = self.db.get_chat_slowmode_map()
            for acc in self.accounts:
                acc.rate_controller.load_slowmode_map(slowmode_map)

            logger.info(
                "Starting Auto-Forwarder & Promo Bot v%s (%d account(s), rate=%.2f msg/s, cap=%d/min, WAL=%s)",
                __version__,
                len(self.accounts),
                self.config.global_send_rate,
                self.config.max_sends_per_minute,
                self.db.get_journal_mode(),
            )

            for acc in self.accounts:
                me = await verify_userbot_session(
                    acc.client, account_label=f"Account '{acc.name}' ({acc.key})"
                )
                acc.user_id = int(getattr(me, "id", 0))
                logger.info(
                    "Userbot [%s] authenticated as %s (id=%s)",
                    acc.name,
                    getattr(me, "username", None) or getattr(me, "first_name", "user"),
                    acc.user_id,
                )

            # Warm StringSession entity caches in parallel across all accounts.
            await self._warm_entity_caches()

            await self.bot.start(bot_token=self.config.bot_token)
            bot_me = await self.bot.get_me()
            logger.info(
                "Admin Control Bot authenticated as @%s (id=%s, locked to ADMIN_ID=%d)",
                getattr(bot_me, "username", "bot"),
                getattr(bot_me, "id", "?"),
                self.config.admin_id,
            )

            for acc in self.accounts:
                await acc.dispatcher.start()

            self.instant_forwarder.register()
            self.auto_reply.register()
            self.admin_ui.register()
            self.timed_forwarder.start()
            await self.admin_ui.handle_startup_version_bump()
        except Exception:
            self.process_lock.release()
            raise

    async def stop(self) -> None:
        logger.info("Shutting down Auto-Forwarder services...")
        self.instant_forwarder.cancel_pending_albums()
        self.admin_ui.cancel_pending_albums()
        await self.timed_forwarder.stop()

        for acc in self.accounts:
            await acc.dispatcher.stop()

        try:
            if self.bot.is_connected():
                await self.bot.disconnect()
        except Exception as exc:
            logger.warning("Error disconnecting admin bot: %s", exc)

        for acc in self.accounts:
            try:
                if acc.client.is_connected():
                    await acc.client.disconnect()
            except Exception as exc:
                logger.warning("Error disconnecting userbot '%s': %s", acc.name, exc)

        self.db.close()
        self.process_lock.release()
        logger.info("Shutdown complete.")

    async def run_forever(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.request_shutdown)
            except (NotImplementedError, RuntimeError):
                pass

        await self.start()
        client_tasks = [
            asyncio.create_task(
                acc.client.run_until_disconnected(), name=f"userbot-{acc.key}"
            )
            for acc in self.accounts
        ]
        bot_task = asyncio.create_task(
            self.bot.run_until_disconnected(), name="admin-bot-lifecycle"
        )
        stop_task = asyncio.create_task(self._stop_event.wait(), name="shutdown-waiter")

        all_tasks = set(client_tasks) | {bot_task, stop_task}
        try:
            done, pending = await asyncio.wait(
                all_tasks, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                if task is not stop_task:
                    exc = task.exception()
                    if exc is not None:
                        raise exc
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        finally:
            await self.stop()


async def run_app(config: Config) -> None:
    app = ForwarderApplication(config)
    await app.run_forever()
