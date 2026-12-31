"""Daily, opt-in SQLite backup to Telegram."""

import asyncio
import gzip
import logging
import shutil
import sqlite3
import subprocess
from contextlib import asynccontextmanager, closing
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from aiogram import Bot
from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramServerError
from aiogram.types import FSInputFile

logger = logging.getLogger(__name__)
MOSCOW = timezone(timedelta(hours=3), "MSK")
TELEGRAM_MAX_BYTES = 50_000_000


def next_backup_at(now: datetime) -> datetime:
    now = now.astimezone(MOSCOW)
    scheduled = datetime.combine(now.date(), time(3), MOSCOW)
    return scheduled if scheduled > now else scheduled + timedelta(days=1)


def prepare_archive(source: Path, folder: Path, name: str, age_recipient: str) -> Path:
    snapshot = folder / "snapshot.sqlite3"
    archive = folder / f"{name}.sqlite3.gz"
    deadline = monotonic() + 60

    def check_deadline(*_args: int) -> None:
        if monotonic() >= deadline:
            raise TimeoutError("SQLite backup timed out")

    # Read-only mode prevents a wrong path from silently creating an empty database.
    with closing(sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True)) as src:
        with closing(sqlite3.connect(snapshot)) as dst:
            src.backup(dst, pages=128, progress=check_deadline)
            dst.set_progress_handler(lambda: int(monotonic() >= deadline), 1000)
            if dst.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise RuntimeError("SQLite backup failed quick_check")

    with snapshot.open("rb") as src_file, gzip.open(archive, "wb", compresslevel=6) as dst_file:
        shutil.copyfileobj(src_file, dst_file)

    if not age_recipient:
        return archive
    encrypted = folder / f"{archive.name}.age"
    subprocess.run(
        ["age", "--recipient", age_recipient, "--output", str(encrypted), str(archive)],
        check=True,
        timeout=30,
        stdin=subprocess.DEVNULL,
        capture_output=True,
    )
    return encrypted


async def send_archive(bot: Bot, chat_id: int, archive: Path) -> int:
    for attempt in range(3):
        try:
            message = await bot.send_document(
                chat_id=chat_id, document=FSInputFile(archive), request_timeout=30
            )
            return message.message_id
        except TelegramRetryAfter as error:
            if attempt == 2 or error.retry_after > 15:
                raise
            await asyncio.sleep(error.retry_after)
        except (TelegramNetworkError, TelegramServerError):
            if attempt == 2:
                raise
            await asyncio.sleep(2**(attempt + 1))
    raise AssertionError("all delivery attempts must return or raise")


class DatabaseBackup:
    def __init__(
        self, bot: Bot, chat_id: int, source: Path, project: str, age_recipient: str
    ) -> None:
        self.bot = bot
        self.chat_id = chat_id
        self.source = source.resolve()
        self.project = project
        self.age_recipient = age_recipient
        self._closed = False
        self._running = asyncio.Lock()

    async def run(self) -> None:
        if self._closed or self._running.locked():
            return
        async with self._running:
            name = f"{self.project}_{datetime.now(MOSCOW):%Y-%m-%d_%H%M%S}_MSK"
            try:
                with TemporaryDirectory(prefix="telegram-db-backup-") as directory:
                    archive = await asyncio.to_thread(
                        prepare_archive, self.source, Path(directory), name, self.age_recipient
                    )
                    size = archive.stat().st_size
                    if size > TELEGRAM_MAX_BYTES:
                        raise ValueError(f"Backup size {size} exceeds Telegram's upload limit")
                    message_id = await send_archive(self.bot, self.chat_id, archive)
                logger.info("Backup sent: %s (%d bytes, message_id=%d)", name, size, message_id)
            except Exception:
                logger.exception("Backup failed: %s", name)

    async def close(self) -> None:
        self._closed = True
        # Drain the current snapshot/upload before the caller closes the bot session.
        async with self._running:
            pass


def create_database_backup(
    bot: Bot, chat_id_setting: str, sqlite_path: str | Path | None, project: str,
    age_recipient: str = "",
) -> DatabaseBackup | None:
    value = chat_id_setting.strip()
    if not value:
        return None
    try:
        chat_id = int(value)
        if chat_id >= 0:
            raise ValueError
    except ValueError:
        logger.error("Backup disabled: BACKUP_CHAT_ID must be a negative Telegram group ID")
        return None
    if not sqlite_path or str(sqlite_path) == ":memory:":
        logger.error("Backup disabled: a file-backed SQLite database is required")
        return None
    return DatabaseBackup(bot, chat_id, Path(sqlite_path), project, age_recipient.strip())


async def _run_daily(job: DatabaseBackup, stop: asyncio.Event) -> None:
    scheduled = next_backup_at(datetime.now(MOSCOW))
    while not stop.is_set():
        now = datetime.now(MOSCOW)
        delay = (scheduled - now).total_seconds()
        if delay > 0:
            try:
                # Recheck wall time after waking: the system clock can change
                # independently of asyncio's monotonic timeout clock.
                await asyncio.wait_for(stop.wait(), timeout=min(delay, 60))
            except asyncio.TimeoutError:
                pass
            continue

        # A late wake-up (e.g. after suspend) must not trigger a catch-up backup.
        if now < scheduled + timedelta(minutes=1):
            await job.run()
        # Consume this slot even if the clock moves backwards during the job.
        scheduled = next_backup_at(max(datetime.now(MOSCOW), scheduled))


@asynccontextmanager
async def daily_database_backup(job: DatabaseBackup | None):
    if job is None:
        yield
        return
    stop = asyncio.Event()
    task = asyncio.create_task(_run_daily(job, stop), name="daily-database-backup")
    try:
        yield
    finally:
        stop.set()
        await task
