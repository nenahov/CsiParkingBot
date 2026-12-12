import asyncio
import logging
from threading import Event

from aiogram import F, Router
from aiogram.filters import Command, or_f
from aiogram.types import BufferedInputFile, Message
from aiogram.utils.chat_action import ChatActionSender

from services.parking_map_scene import load_parking_car_selection
from services.parking_video_service import render_parking_video

router = Router()
logger = logging.getLogger(__name__)
_video_task: asyncio.Task | None = None


def _video_finished(task):
    global _video_task
    if _video_task is task:
        _video_task = None
    if not task.cancelled() and (error := task.exception()) is not None:
        logger.error("Ошибка фоновой задачи видео парковки", exc_info=(type(error), error, error.__traceback__))


async def _generate_and_send_video(message: Message, car_selection, current_day):
    cancel_event = Event()
    try:
        await message.answer("Генерирую видео парковки. Это займёт некоторое время; пришлю его сюда, когда будет готово.")
        async with ChatActionSender(action="upload_video", chat_id=message.chat.id, bot=message.bot):
            video = await asyncio.to_thread(render_parking_video, cancel_event, car_selection, current_day)
            await message.answer_animation(
                BufferedInputFile(video.data, filename="parking.mp4"),
                caption="Видео парковки: заезд машин, очередь, мусоровоз и выезд.",
                duration=video.duration, request_timeout=180,
            )
    except asyncio.CancelledError:
        cancel_event.set()
        raise
    except Exception:
        logger.exception("Не удалось сгенерировать или отправить видео парковки")
        await message.answer("Не удалось подготовить или отправить видео парковки. Попробуйте ещё раз позже.")
    finally:
        cancel_event.set()


@router.message(
    or_f(Command("parking_video"), F.text.regexp(r"(?i)^\s*видео\s+парковки\s*[.!]?\s*$")),
    flags={"check_driver": True},
)
async def parking_video_command(message: Message, session, current_day):
    global _video_task
    if _video_task is not None and not _video_task.done():
        await message.answer("Видео парковки уже готовится. Новую генерацию можно запустить после завершения.")
        return
    car_selection = await load_parking_car_selection(session, current_day)
    # Пока читали БД, другой запрос мог уже запустить генерацию.
    if _video_task is not None and not _video_task.done():
        await message.answer("Видео парковки уже готовится. Новую генерацию можно запустить после завершения.")
        return
    # Задача не держит сессию БД обработчика и не блокирует обработку команд.
    _video_task = asyncio.create_task(
        _generate_and_send_video(message, car_selection, current_day), name="parking-video",
    )
    _video_task.add_done_callback(_video_finished)


async def stop_parking_video():
    """При выключении бота прекращаем отправку и останавливаем рендер."""
    task = _video_task
    if task is not None and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
