import asyncio
import locale
import logging
import os

from aiogram import Bot, Dispatcher
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from config.database import create_database, db_pool, engine
from handlers import main_handlers, reservation_handlers, map_handlers, user_handlers, queue_handlers, admin_handlers, \
    game_tetris_handlers, commands_handlers, settings_handlers, game_parking_handlers, game_race_handlers, \
    achievements_handlers, shop_handlers, game_tic_tac_toe
from middlewares.admin_check import AdminCheckMiddleware
from middlewares.db import DbSessionMiddleware
from middlewares.driver_check import DriverCheckMiddleware
from middlewares.lock_operation import LockOperationMiddleware
from middlewares.logging_middleware import LoggingMiddleware
from middlewares.long_operation import LongOperationMiddleware
from middlewares.my_callback_check import MyCallbackCheckMiddleware
from middlewares.new_day_check import NewDayCheckMiddleware
from services.bot_commands import setup_bot_commands
from services.database_backup import MOSCOW, create_database_backup
from services.param_service import ParamService
from services.queue_service import QueueService
from utils.new_day_checker import check_current_day, check_auto_karma_for_absent


async def main():
    # Устанавливаем локаль для русского языка
    locale.setlocale(locale.LC_ALL, 'ru_RU.UTF-8')

    bot = Bot(token=os.getenv("BOT_TOKEN"))
    await setup_bot_commands(bot)
    # Запускаем бота и пропускаем все накопленные входящие
    # Да, этот метод можно вызвать даже если у вас поллинг
    await bot.delete_webhook(drop_pending_updates=False)

    dp = Dispatcher()

    await create_database()

    scheduler = AsyncIOScheduler()
    scheduler.add_job(send_message_to_queue, "interval", seconds=1 * 60, args=(bot,))
    game_race_handlers.register_race_scheduler(scheduler)
    async with db_pool() as session:
        await game_race_handlers.restore_race_deadlines(bot, session)
    logging.getLogger('apscheduler.executors.default').setLevel(logging.WARNING)

    # await insert_test_data()

    # Register middlewares
    dp.message.middleware(LoggingMiddleware())
    dp.message.middleware(LongOperationMiddleware())
    dp.message.middleware(DbSessionMiddleware(db_pool))
    dp.message.middleware(NewDayCheckMiddleware())
    dp.message.middleware(DriverCheckMiddleware())
    dp.message.middleware(AdminCheckMiddleware())
    dp.message.middleware(LockOperationMiddleware())
    dp.callback_query.middleware(LoggingMiddleware())
    dp.callback_query.middleware(MyCallbackCheckMiddleware())
    dp.callback_query.middleware(DbSessionMiddleware(db_pool))
    dp.callback_query.middleware(NewDayCheckMiddleware())
    dp.callback_query.middleware(DriverCheckMiddleware())
    dp.callback_query.middleware(AdminCheckMiddleware())
    dp.callback_query.middleware(LongOperationMiddleware())
    dp.callback_query.middleware(LockOperationMiddleware())

    dp.include_router(user_handlers.router)
    dp.include_router(map_handlers.router)
    dp.include_router(reservation_handlers.router)
    dp.include_router(queue_handlers.router)
    dp.include_router(admin_handlers.router)
    dp.include_router(main_handlers.router)
    dp.include_router(commands_handlers.router)

    dp.include_router(game_parking_handlers.router)
    dp.include_router(game_tic_tac_toe.router)
    dp.include_router(game_race_handlers.router)
    dp.include_router(game_tetris_handlers.router)

    dp.include_router(settings_handlers.router)
    dp.include_router(achievements_handlers.router)
    dp.include_router(shop_handlers.router)

    # dp.workflow_data.update(
    #     audit_service=audit_service
    # )

    url = engine.url
    sqlite_path = url.database if url.get_backend_name() == "sqlite" and not url.query.get("uri") else None
    backup = create_database_backup(
        bot, os.getenv("BACKUP_CHAT_ID", ""), sqlite_path, "CsiParkingBot",
        os.getenv("BACKUP_AGE_RECIPIENT", ""),
    )
    if backup is not None:
        scheduler.add_job(
            backup.run, "cron", hour=3, minute=0, timezone=MOSCOW,
            id="daily_database_backup", max_instances=1, misfire_grace_time=300,
        )
    scheduler.start()
    try:
        await dp.start_polling(bot, close_bot_session=False)
    finally:
        try:
            if backup is not None:
                await backup.close()
        finally:
            scheduler.shutdown(wait=False)
            await bot.session.close()


async def send_message_to_queue(bot: Bot):
    async with db_pool() as session:
        try:
            param_service = ParamService(session)
            current_day = await check_current_day(bot, session, param_service)
            await check_auto_karma_for_absent(bot, session, param_service, current_day)
            await QueueService(session).check_free_spots(bot, current_day)
            await session.commit()
        except Exception as e:
            await session.rollback()  # Откатываем сессию при ошибке
            raise e  # Поднимаем исключение дальше
        finally:
            await session.close()  # Закрываем сессию


if __name__ == "__main__":
    asyncio.run(main())
