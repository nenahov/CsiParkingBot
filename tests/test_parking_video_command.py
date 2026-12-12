import asyncio
import unittest
from datetime import date, datetime
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.types import Chat, Message, User

from handlers import parking_video_handlers as handlers
from services.bot_commands import GROUP_COMMANDS, PRIVATE_COMMANDS
from services.parking_video_service import PARKING_VIDEO_MAX_BYTES, ParkingVideo, render_parking_video
from utils.map_generator import ParkingCarSelection


def fake_message():
    return SimpleNamespace(
        chat=SimpleNamespace(id=42), bot=AsyncMock(),
        answer=AsyncMock(), answer_animation=AsyncMock(), answer_video=AsyncMock(),
    )


class ParkingVideoCommandTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.day = date(2026, 12, 12)
        self.selection = ParkingCarSelection(((1, 9), (28, 15)), (42,), (18,))
        self.scene_patch = patch.object(handlers, "load_parking_car_selection", new_callable=AsyncMock,
                                       return_value=self.selection)
        self.load_scene = self.scene_patch.start()

    async def asyncTearDown(self):
        await handlers.stop_parking_video()
        await asyncio.sleep(0)
        handlers._video_task = None
        self.scene_patch.stop()

    async def test_text_and_slash_command_filters(self):
        handler = handlers.router.message.handlers[0]
        for text, expected in (("Видео парковки", True), ("  видео ПАРКОВКИ! ", True),
                               ("/parking_video", True), ("Карта парковки", False),
                               ("другое видео парковки", False)):
            message = Message(
                message_id=1, date=datetime.now(), text=text,
                chat=Chat(id=42, type="private"),
                from_user=User(id=42, is_bot=False, first_name="Driver"),
            )
            with self.subTest(text=text):
                matched, _ = await handler.check(message, bot=AsyncMock())
                self.assertEqual(matched, expected)
        self.assertTrue(handler.flags["check_driver"])
        for commands in (PRIVATE_COMMANDS, GROUP_COMMANDS):
            self.assertTrue(any(command.command == "parking_video" for command in commands))

    async def test_sends_generated_video_as_animation_in_background(self):
        message = fake_message()
        with (
            patch.object(handlers, "ChatActionSender"),
            patch.object(handlers.asyncio, "to_thread", new_callable=AsyncMock,
                         return_value=ParkingVideo(b"encoded-mp4", 123)) as worker,
        ):
            session = AsyncMock()
            await handlers.parking_video_command(message, session, self.day)
            task = handlers._video_task
            self.assertIsNotNone(task)
            await task
            await asyncio.sleep(0)
        worker.assert_awaited_once()
        self.assertIs(worker.call_args.args[0], render_parking_video)
        self.assertEqual(worker.call_args.args[2], self.selection)
        self.assertEqual(worker.call_args.args[3], self.day)
        self.load_scene.assert_awaited_once_with(session, self.day)
        message.answer.assert_awaited_once()
        message.answer_animation.assert_awaited_once()
        message.answer_video.assert_not_awaited()
        call = message.answer_animation.call_args
        self.assertEqual(call.args[0].data, b"encoded-mp4")
        self.assertEqual(call.args[0].filename, "parking.mp4")
        self.assertNotIn("supports_streaming", call.kwargs)
        self.assertEqual(call.kwargs["duration"], 123)
        self.assertIsNone(handlers._video_task)

    async def test_repeated_request_does_not_start_second_render(self):
        message, second = fake_message(), fake_message()
        started, release = asyncio.Event(), asyncio.Event()

        async def render(*_):
            started.set()
            await release.wait()
            return ParkingVideo(b"video", 1)

        with (
            patch.object(handlers, "ChatActionSender"),
            patch.object(handlers.asyncio, "to_thread", side_effect=render) as worker,
        ):
            await handlers.parking_video_command(message, AsyncMock(), self.day)
            await started.wait()
            # Первый рендер ещё работает, обработчик уже вернул управление.
            await handlers.parking_video_command(second, AsyncMock(), self.day)
            worker.assert_awaited_once()
            self.assertIn("уже готовится", second.answer.call_args.args[0])
            second.answer_animation.assert_not_awaited()
            task = handlers._video_task
            release.set()
            await task

    async def test_render_and_upload_errors_are_reported_and_allow_retry(self):
        for fail_upload in (False, True):
            message = fake_message()
            if fail_upload:
                message.answer_animation.side_effect = OSError("upload failed")
            with (
                self.subTest(fail_upload=fail_upload),
                patch.object(handlers, "ChatActionSender"),
                patch.object(handlers.asyncio, "to_thread", new_callable=AsyncMock,
                             return_value=ParkingVideo(b"video", 1),
                             side_effect=None if fail_upload else OSError("render failed")),
                self.assertLogs(handlers.logger, level="ERROR"),
            ):
                await handlers.parking_video_command(message, AsyncMock(), self.day)
                await handlers._video_task
                await asyncio.sleep(0)
            self.assertEqual(message.answer.await_count, 2)
            self.assertIn("Не удалось", message.answer.call_args.args[0])
            self.assertIsNone(handlers._video_task)

    async def test_shutdown_signals_cancellation_to_worker(self):
        message = fake_message()
        started = asyncio.Event()
        cancel_events = []

        async def render(_, cancel_event, selection, day):
            cancel_events.append(cancel_event)
            started.set()
            await asyncio.Future()

        with (
            patch.object(handlers, "ChatActionSender"),
            patch.object(handlers.asyncio, "to_thread", side_effect=render),
        ):
            await handlers.parking_video_command(message, AsyncMock(), self.day)
            await started.wait()
            await handlers.stop_parking_video()
        self.assertTrue(cancel_events[0].is_set())
        message.answer_animation.assert_not_awaited()


class ParkingVideoWorkerTests(unittest.TestCase):
    def test_worker_returns_bytes_and_removes_temporary_file(self):
        paths = []
        instance = SimpleNamespace(frame_count=25, fps=20)
        day = date(2026, 12, 13)

        def constructor(path, **kwargs):
            paths.append(path)
            self.assertEqual(kwargs["max_video_bytes"], PARKING_VIDEO_MAX_BYTES)
            self.assertEqual(kwargs["width"], 470)
            self.assertEqual(kwargs["day"], day)

            async def create():
                path.write_bytes(b"video-bytes")
                return path

            instance.create_mp4 = create
            return instance

        with patch("services.parking_video_service.ParkingLifecycleVideoPreview", side_effect=constructor):
            result = render_parking_video(Event(), ParkingCarSelection(), day)
        self.assertEqual(result.data, b"video-bytes")
        self.assertEqual(result.duration, 2)
        self.assertFalse(Path(paths[0]).exists())
        self.assertFalse(Path(paths[0]).parent.exists())

    def test_worker_removes_temporary_directory_on_failure(self):
        paths = []

        def constructor(path, **kwargs):
            paths.append(path)
            return SimpleNamespace(create_mp4=AsyncMock(side_effect=OSError("encoding failed")))

        with (
            patch("services.parking_video_service.ParkingLifecycleVideoPreview", side_effect=constructor),
            self.assertRaises(OSError),
        ):
            render_parking_video(Event(), ParkingCarSelection(), date(2026, 12, 13))
        self.assertFalse(Path(paths[0]).parent.exists())


if __name__ == "__main__":
    unittest.main()
