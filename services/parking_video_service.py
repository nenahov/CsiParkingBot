"""Генерация видео в рабочем потоке с собственными временными файлами."""

import asyncio
import math
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from scripts.parking_lifecycle_video import ParkingLifecycleVideoPreview

PARKING_VIDEO_MAX_BYTES = 45_000_000


@dataclass(frozen=True)
class ParkingVideo:
    data: bytes
    duration: int


def render_parking_video(cancel_event: Event, car_selection, day: date) -> ParkingVideo:
    """Весь тяжёлый рендер, запрос погоды и чтение файла выполняются вне бота."""
    with TemporaryDirectory(prefix="parking-video-") as directory:
        preview = ParkingLifecycleVideoPreview(
            Path(directory) / "parking.mp4", fps=20, width=470, speed=700,
            max_video_bytes=PARKING_VIDEO_MAX_BYTES, cancel_event=cancel_event,
            car_selection=car_selection, day=day,
        )
        path = asyncio.run(preview.create_mp4())
        return ParkingVideo(path.read_bytes(), math.ceil(preview.frame_count / preview.fps))
