import asyncio
import gzip
import sqlite3
import subprocess
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendDocument

from services import database_backup as backup


class DailyBackupScheduleTests(unittest.IsolatedAsyncioTestCase):
    async def simulate_schedule(self, start, wakeups, *, clock_after_run=None):
        now = start
        wakeups = iter(wakeups)
        stop = asyncio.Event()
        runs = []
        timeouts = []

        async def run():
            nonlocal now
            runs.append(now)
            if clock_after_run is not None:
                now = clock_after_run

        async def wait_for(awaitable, timeout):
            nonlocal now
            awaitable.close()
            timeouts.append(timeout)
            try:
                now = next(wakeups)
            except StopIteration:
                stop.set()
            raise asyncio.TimeoutError

        with patch.object(backup, "datetime", wraps=datetime) as clock:
            clock.now.side_effect = lambda _tz: now
            with patch.object(backup.asyncio, "wait_for", side_effect=wait_for):
                await backup._run_daily(SimpleNamespace(run=run), stop)
        return runs, timeouts

    def at(self, day, hour, minute=0, second=0, microsecond=0):
        return datetime(2026, 12, day, hour, minute, second, microsecond, tzinfo=backup.MOSCOW)

    async def test_early_timeout_waits_until_03_and_sends_once(self):
        runs, timeouts = await self.simulate_schedule(
            self.at(3, 2, 59, 58),
            [self.at(3, 2, 59, 59, 999999), self.at(3, 3), self.at(3, 3, 0, 1)],
        )
        self.assertEqual(runs, [self.at(3, 3)])
        self.assertGreater(timeouts[1], 0)
        self.assertLess(timeouts[1], 1)

    async def test_normal_timer_jitter_within_03_00_is_allowed(self):
        runs, _ = await self.simulate_schedule(
            self.at(3, 2, 59, 59), [self.at(3, 3, 0, 0, 1000)],
        )
        self.assertEqual(runs, [self.at(3, 3, 0, 0, 1000)])

    async def test_missed_slot_is_skipped_until_next_day(self):
        for late in [self.at(3, 3, 1), self.at(3, 10), self.at(5, 10)]:
            with self.subTest(late=late):
                next_slot = self.at(late.day + 1, 3)
                runs, _ = await self.simulate_schedule(
                    self.at(3, 2, 59, 59), [late, next_slot],
                )
                self.assertEqual(runs, [next_slot])

    async def test_start_after_03_does_not_catch_up(self):
        runs, _ = await self.simulate_schedule(
            self.at(3, 3, 0, 1), [self.at(3, 10), self.at(4, 3)],
        )
        self.assertEqual(runs, [self.at(4, 3)])

    async def test_clock_rollback_does_not_repeat_consumed_slot(self):
        runs, _ = await self.simulate_schedule(
            self.at(3, 2, 59, 59), [self.at(3, 3), self.at(3, 3)],
            clock_after_run=self.at(3, 2, 59, 59),
        )
        self.assertEqual(runs, [self.at(3, 3)])

    async def test_wait_rechecks_clock_and_stop_at_least_every_minute(self):
        runs, timeouts = await self.simulate_schedule(self.at(3, 0), [])
        self.assertEqual(runs, [])
        self.assertEqual(timeouts, [60])


class DatabaseBackupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.addCleanup(self._close_files)
        self.temp = TemporaryDirectory()
        self.source = Path(self.temp.name) / "live #1.sqlite3"
        self.connection = sqlite3.connect(self.source)
        self.connection.execute("PRAGMA journal_mode = WAL")
        self.connection.execute("PRAGMA wal_autocheckpoint = 0")
        self.connection.executescript(
            "CREATE TABLE sample (value TEXT); INSERT INTO sample VALUES ('committed');"
        )
        self.bot = SimpleNamespace(send_document=AsyncMock())

    def _close_files(self):
        self.connection.close()
        self.temp.cleanup()

    def job(self, recipient=""):
        return backup.create_database_backup(
            self.bot, "-10012345", self.source, "test-bot", recipient
        )

    def test_schedule_is_03_moscow_regardless_of_server_timezone(self):
        before = datetime(2026, 12, 2, 23, 59, tzinfo=timezone.utc)
        after = datetime(2026, 12, 3, 0, 1, tzinfo=timezone.utc)
        self.assertEqual(backup.next_backup_at(before).isoformat(), "2026-12-03T03:00:00+03:00")
        self.assertEqual(backup.next_backup_at(after).isoformat(), "2026-12-04T03:00:00+03:00")

    async def test_empty_config_does_not_register_or_send(self):
        with patch.object(backup, "_run_daily") as run:
            job = backup.create_database_backup(self.bot, " ", None, "test-bot")
            self.assertIsNone(job)
            async with backup.daily_database_backup(job):
                pass
        run.assert_not_called()
        self.bot.send_document.assert_not_awaited()

    async def test_daily_runner_drains_active_job_on_shutdown(self):
        started = asyncio.Event()
        finished = asyncio.Event()
        release = asyncio.Event()

        async def run():
            started.set()
            await release.wait()
            finished.set()

        with patch.object(backup, "next_backup_at", side_effect=lambda now: now):
            async with backup.daily_database_backup(SimpleNamespace(run=run)):
                await asyncio.wait_for(started.wait(), timeout=2)
                self.assertFalse(finished.is_set())
                asyncio.get_running_loop().call_soon(release.set)
        self.assertTrue(finished.is_set())

    async def test_document_restores_commits_from_wal_and_cleans_up(self):
        self.assertTrue(Path(f"{self.source}-wal").exists())
        self.connection.execute("INSERT INTO sample VALUES ('uncommitted')")
        paths = []

        async def receive(chat_id, document, request_timeout):
            self.assertEqual(chat_id, -10012345)
            path = Path(document.path)
            paths.append(path)
            self.assertTrue(path.name.endswith(".sqlite3.gz"))
            restored = Path(self.temp.name) / "restored.sqlite3"
            restored.write_bytes(gzip.decompress(path.read_bytes()))
            with closing(sqlite3.connect(restored)) as connection:
                self.assertEqual(connection.execute("SELECT value FROM sample").fetchall(), [("committed",)])
            return SimpleNamespace(message_id=7)

        self.bot.send_document.side_effect = receive
        with self.assertLogs(backup.logger, "INFO") as logs:
            await self.job().run()
        self.assertIn("Backup sent:", logs.output[-1])
        self.bot.send_document.assert_awaited_once()
        self.assertFalse(paths[0].parent.exists())

    async def test_network_retry_reuses_file_and_cleans_up_on_final_failure(self):
        paths = []

        async def fail(chat_id, document, request_timeout):
            paths.append(Path(document.path))
            self.assertTrue(paths[-1].is_file())
            raise TelegramNetworkError(method=SendDocument(chat_id=chat_id, document=document), message="offline")

        self.bot.send_document.side_effect = fail
        with patch.object(backup.asyncio, "sleep", new_callable=AsyncMock), self.assertLogs(backup.logger, "ERROR"):
            await self.job().run()
        self.assertEqual(self.bot.send_document.await_count, 3)
        self.assertEqual(len(set(paths)), 1)
        self.assertFalse(paths[0].parent.exists())

    async def test_encryption_failure_never_uploads_plaintext(self):
        with patch.object(backup.subprocess, "run", side_effect=FileNotFoundError("age")) as age:
            with self.assertLogs(backup.logger, "ERROR"):
                await self.job("age1example").run()
        age.assert_called_once()
        self.bot.send_document.assert_not_awaited()

    async def test_encryption_uploads_only_encrypted_artifact(self):
        def fake_age(command, **_kwargs):
            Path(command[command.index("--output") + 1]).write_bytes(b"encrypted")
            return subprocess.CompletedProcess(command, 0)

        self.bot.send_document.return_value = SimpleNamespace(message_id=8)
        with patch.object(backup.subprocess, "run", side_effect=fake_age):
            await self.job("age1example").run()
        self.bot.send_document.assert_awaited_once()
        document = self.bot.send_document.await_args.kwargs["document"]
        self.assertTrue(document.filename.endswith(".sqlite3.gz.age"))

    async def test_oversized_archive_is_not_uploaded(self):
        with patch.object(backup, "TELEGRAM_MAX_BYTES", 1), self.assertLogs(backup.logger, "ERROR"):
            await self.job().run()
        self.bot.send_document.assert_not_awaited()

    def test_wrong_path_does_not_create_new_db(self):
        missing = Path(self.temp.name) / "missing.sqlite3"
        with self.assertRaises(sqlite3.OperationalError):
            backup.prepare_archive(missing, Path(self.temp.name), "test-bot", "")
        self.assertFalse(missing.exists())
