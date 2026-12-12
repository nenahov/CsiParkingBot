"""Полный цикл парковки. Запуск: python -m scripts.parking_lifecycle_video --help."""

import argparse
import asyncio
import logging
import math
import random
from dataclasses import dataclass
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path

if __name__ == "__main__":
    # WeatherService читает ключ при импорте: для CLI сначала загружаем .env.
    from dotenv import load_dotenv
    load_dotenv()

import numpy as np
from PIL import Image, ImageOps

from utils.video_writer import VideoWriter as FFMPEG_VideoWriter

from services.weather_service import WeatherService
from utils.cars_generator import cars_count, draw_car_with_shadow, get_car
from utils.map_generator import (
    GARBAGE_TRUCK_CAR_INDEX, GARBAGE_TRUCK_ROUTE, MAP_TIMEZONE,
    QUEUE_SPOT_COUNT, QUEUE_SPOT_X, QUEUE_SPOT_Y, SPOT_HEIGHT, SPOT_WIDTH,
    ParkingWeatherRenderer, _car_shadow_settings, _interpolate_route,
    _map_time_of_day, _weather_static_seed, _winter_strength,
    generate_parking_map, get_spot_layout,
)
from utils.weather_generator import LIGHTNING_CHANCE, frost_car

logger = logging.getLogger(__name__)
Pose = tuple[float, float, float]


@dataclass(frozen=True)
class VideoVehicle:
    key: str
    car_index: int
    poses: tuple[Pose, ...]
    scale: float = 0.8


@dataclass(frozen=True)
class ParkingVideoFrame:
    phase: str
    parked: tuple[VideoVehicle, ...]
    moving: VideoVehicle | None = None
    pose: Pose | None = None


class LightningSchedule:
    """Вероятность за секунду, а не за кадр; между вспышками минимум 4 с."""

    def __init__(self, fps, chance, seed):
        self.fps = fps
        self.chance = max(0.0, min(1.0, chance))
        self.rng = random.Random(seed)
        self.next_allowed = round(2 * fps)

    def flash(self, frame_index):
        if frame_index < self.next_allowed or self.chance == 0:
            return False
        per_frame = 1 - (1 - self.chance) ** (1 / self.fps)
        if self.rng.random() >= per_frame:
            return False
        self.next_allowed = frame_index + math.ceil(4 * self.fps)
        return True


class ParkingLifecycleVideoPreview:
    """Заезд машин, заполнение очереди, мусоровоз и выезд в обратном порядке.

    По умолчанию участвуют все 74 места и 13 мест очереди. ``spot_ids`` и
    ``queue_count`` позволяют сделать короткое видео. ``speed`` — пиксели/с.
    Прогноз и время суток фиксируются в начале; осадки рисуются заново.
    """

    def __init__(self, output_path="pics/temp/parking_lifecycle.mp4", fps=20, *,
                 spot_ids=None, queue_count=QUEUE_SPOT_COUNT, speed=500,
                 pause_seconds=0.5, seed=42, day: date = None,
                 time_of_day=None, weather_override=None, width=None,
                 max_video_bytes=None, cancel_event=None):
        if not math.isfinite(fps) or fps <= 0 or not math.isfinite(speed) or speed <= 0:
            raise ValueError("fps и speed должны быть положительными конечными числами")
        if not isinstance(queue_count, int) or not 0 <= queue_count <= QUEUE_SPOT_COUNT:
            raise ValueError(f"queue_count должен быть от 0 до {QUEUE_SPOT_COUNT}")
        if not math.isfinite(pause_seconds) or pause_seconds < 0:
            raise ValueError("pause_seconds должен быть конечным неотрицательным числом")
        if time_of_day not in (None, "day", "night"):
            raise ValueError("time_of_day должен быть 'day' или 'night'")
        if width is not None and (not isinstance(width, int) or width < 2):
            raise ValueError("width должен быть целым числом не меньше 2")
        if max_video_bytes is not None and (not isinstance(max_video_bytes, int) or max_video_bytes <= 0):
            raise ValueError("max_video_bytes должен быть положительным целым числом")
        requested = list(range(1, 75) if spot_ids is None else spot_ids)
        if len(set(requested)) != len(requested) or any(
                not isinstance(spot, int) or not 1 <= spot <= 74 for spot in requested):
            raise ValueError("spot_ids должны содержать уникальные номера мест от 1 до 74")
        self.output_path = Path(output_path)
        self.fps, self.speed = fps, speed
        self.pause_seconds, self.seed = pause_seconds, seed
        self.day, self.time_of_day = day, time_of_day
        self.weather_override, self.width = weather_override, width
        self.max_video_bytes, self.cancel_event = max_video_bytes, cancel_event
        self.frame_count = 0
        self._sprite_cache = lru_cache(maxsize=512)(self._make_sprite)
        # Дальние места заполняются раньше ближних. Боковое место 65 —
        # последним, чтобы оно не мешало манёврам вдоль правого бордюра.
        order = [*range(69, 75), *range(1, 65), 66, 67, 68, 65]
        rng = random.Random(seed)
        indices = [index for index in range(cars_count) if index != GARBAGE_TRUCK_CAR_INDEX]
        self.parking_cars = tuple(
            self._parking_vehicle(spot, rng.choice(indices)) for spot in order if spot in requested
        )
        self.queue_cars = tuple(
            self._queue_vehicle(index, rng.choice(indices)) for index in range(queue_count)
        )
        self.truck = VideoVehicle(
            "garbage-truck", GARBAGE_TRUCK_CAR_INDEX,
            tuple(_interpolate_route(GARBAGE_TRUCK_ROUTE, self.speed / self.fps)), 1.0,
        )

    def _parking_vehicle(self, spot_id, car_index):
        _, _, x, y, angle = get_spot_layout(spot_id)
        # get_spot_layout задаёт левый верхний угол повёрнутого спрайта 80x40/40x80.
        target = (x + (40 if angle in (90, 270) else 20),
                  y + (20 if angle in (90, 270) else 40))
        points = [(1000, 1425), (850, 1425), (150, 1425), (80, 1385),
                  (85, 1140), (135, 1100), (340, 1100)]
        if 1 <= spot_id <= 34:
            points.extend(((340, target[1]), target))
        elif 35 <= spot_id <= 64:
            points.extend(((610, 1100), (610, target[1]), target))
        elif 69 <= spot_id <= 74:
            points.extend(((340, 270), (target[0], 270), target))
        elif spot_id == 65:
            points.extend(((780, 1100), (780, 700), target))
        else:
            # Параллельная постановка в длинные места 66–68 через боковой проезд.
            points.extend(((780, 1100), (780, target[1] + 90),
                           (target[0], target[1] + 55), target))
        return VideoVehicle(f"spot-{spot_id}", car_index,
                            tuple(_interpolate_route(points, self.speed / self.fps)))

    def _queue_vehicle(self, index, car_index):
        target = (QUEUE_SPOT_X + index * SPOT_WIDTH + SPOT_WIDTH / 2,
                  QUEUE_SPOT_Y + SPOT_HEIGHT / 2)
        points = ((1000, 1425), (850, 1425), (target[0], 1425), target)
        return VideoVehicle(f"queue-{index}", car_index,
                            tuple(_interpolate_route(points, self.speed / self.fps)))

    @staticmethod
    def _departure_poses(car):
        """Сначала сдаём назад из места, затем поворачиваем и едем к выезду."""
        parked_angle = car.poses[-1][2]
        distance = 0.0
        previous = car.poses[-1]
        for x, y, entry_angle in reversed(car.poses):
            distance += math.dist(previous[:2], (x, y))
            desired = (entry_angle + 180) % 360
            turn = max(0, min(1, (distance - 80) / 55))
            turn = turn * turn * (3 - 2 * turn)
            delta = (desired - parked_angle + 180) % 360 - 180
            yield x, y, parked_angle + delta * turn
            previous = (x, y)

    def iter_frames(self):
        """Поток состояний без хранения растровых кадров видео в памяти."""
        parked = []

        def hold(phase):
            frame = ParkingVideoFrame(phase, tuple(parked))
            for _ in range(max(1, round(self.pause_seconds * self.fps))):
                yield frame

        yield from hold("empty")
        for phase, cars in (("parking_arrivals", self.parking_cars),
                            ("queue_arrivals", self.queue_cars)):
            for car in cars:
                for pose in car.poses:
                    yield ParkingVideoFrame(phase, tuple(parked), car, pose)
                parked.append(car)
            yield from hold(phase)
        for pose in self.truck.poses:
            yield ParkingVideoFrame("garbage_truck", tuple(parked), self.truck, pose)
        yield from hold("garbage_truck")
        for phase, cars in (("queue_departures", self.queue_cars),
                            ("parking_departures", self.parking_cars)):
            for car in reversed(cars):
                parked.remove(car)
                for pose in self._departure_poses(car):
                    yield ParkingVideoFrame(phase, tuple(parked), car, pose)
            yield from hold(phase)
        yield from hold("empty_end")

    def _make_sprite(self, car_index, angle, scale):
        sprite = get_car(car_index)
        sprite = sprite.resize((round(sprite.width * scale), round(sprite.height * scale)),
                               Image.Resampling.LANCZOS)
        if self._winter > 0:
            sprite = frost_car(sprite, self._winter, seed=self._frost_seed + car_index)
        sprite = sprite.rotate(angle, expand=True, resample=Image.Resampling.BICUBIC)
        # Тень и обледенение кэшируются вместе со спрайтом каждого направления.
        pad = 24
        layer = Image.new("RGBA", (sprite.width + pad * 2, sprite.height + pad * 2))
        sx, sy, blur = _car_shadow_settings(self._winter, self._sun_alpha)
        draw_car_with_shadow(sprite, layer, pad, pad, shadow_dx=sx, shadow_dy=sy, blur_radius=blur)
        return layer

    def _draw_vehicle(self, canvas, car, pose):
        x, y, angle = pose
        sprite = self._sprite_cache(car.car_index, round(angle / 5) * 5 % 360, car.scale)
        canvas.alpha_composite(sprite, (round(x - sprite.width / 2), round(y - sprite.height / 2)))

    async def create_mp4(self):
        lighting = self.time_of_day or _map_time_of_day()
        day = self.day or datetime.now(MAP_TIMEZONE).date()
        # Единственный запрос прогноза на весь ролик, включая его паузы.
        forecast = self.weather_override
        if forecast is None:
            forecast = await WeatherService().get_weather_string(day)
        temp, weather, desc = forecast
        weather = dict(weather)
        self._winter = _winter_strength(temp, weather)
        self._sun_alpha = weather.get("sun_alpha", 0) if lighting == "day" else 0
        self._frost_seed = _weather_static_seed(temp, weather, desc)
        self._sprite_cache.cache_clear()
        base = await generate_parking_map(
            [], {}, None, weather_override=(temp, weather, desc), time_of_day=lighting,
            queue_entries=[], random_cars=False, render_weather=False,
        )
        weather_renderer = await ParkingWeatherRenderer.create(base.size, temp, weather, desc, lighting)
        lightning = LightningSchedule(self.fps, weather.get("lightning_chance", LIGHTNING_CHANCE),
                                      self.seed + 1009)
        width = self.width or base.width
        height = round(base.height * width / base.width)
        video_size = (width + width % 2, height + height % 2)
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        parked_key = None
        parked_scene = None
        self.frame_count = 0
        ffmpeg_params = ["-movflags", "faststart"]
        encoding_options = {}
        if self.max_video_bytes is not None:
            duration = sum(1 for _ in self.iter_frames()) / self.fps
            # Запас 10% для MP4-контейнера и колебаний размера при кодировании.
            bitrate = max(1, int(self.max_video_bytes * 0.9 * 8 / duration))
            encoding_options["bitrate"] = str(bitrate)
            ffmpeg_params.extend(("-maxrate", str(bitrate), "-bufsize", str(bitrate * 2)))
        try:
            with FFMPEG_VideoWriter(
                    str(self.output_path), video_size, self.fps, codec="libx264",
                    pixel_format="yuv420p", ffmpeg_params=ffmpeg_params, **encoding_options,
            ) as writer:
                for index, state in enumerate(self.iter_frames()):
                    if self.cancel_event is not None and self.cancel_event.is_set():
                        raise InterruptedError("Генерация видео парковки отменена")
                    keys = tuple(car.key for car in state.parked)
                    if keys != parked_key:
                        parked_scene = base.copy()
                        for car in state.parked:
                            self._draw_vehicle(parked_scene, car, car.poses[-1])
                        parked_key = keys
                    scene = parked_scene.copy()
                    if state.moving is not None:
                        self._draw_vehicle(scene, state.moving, state.pose)
                    frame = weather_renderer.render(
                        scene, index, lightning_chance=1.0 if lightning.flash(index) else 0.0,
                    ).convert("RGB")
                    if frame.size != (width, height):
                        frame = frame.resize((width, height), Image.Resampling.LANCZOS)
                    if frame.size != video_size:
                        frame = ImageOps.expand(frame, border=(0, 0, width % 2, height % 2))
                    writer.write_frame(np.asarray(frame))
                    self.frame_count += 1
                    if index % max(1, round(self.fps * 10)) == 0:
                        logger.info("Кадр %s, %s", index, state.phase)
        finally:
            self._sprite_cache.cache_clear()
        if self.max_video_bytes is not None and self.output_path.stat().st_size > self.max_video_bytes:
            raise ValueError("Сгенерированное видео превысило заданный размер файла")
        return self.output_path


def main():
    parser = argparse.ArgumentParser(description=ParkingLifecycleVideoPreview.__doc__)
    parser.add_argument("--output", default="pics/temp/parking_lifecycle.mp4")
    parser.add_argument("--spots", help="Номера мест через запятую; по умолчанию все 74")
    parser.add_argument("--queue-count", type=int, default=QUEUE_SPOT_COUNT)
    parser.add_argument("--fps", type=int, default=20)
    parser.add_argument("--speed", type=float, default=500, help="Скорость, пикселей/с")
    parser.add_argument("--width", type=int, help="Ширина видео; по умолчанию исходный размер карты")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--time-of-day", choices=("day", "night"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    preview = ParkingLifecycleVideoPreview(
        args.output, args.fps,
        spot_ids=None if args.spots is None else [int(spot) for spot in args.spots.split(",")],
        queue_count=args.queue_count, speed=args.speed, width=args.width, seed=args.seed,
        time_of_day=args.time_of_day,
    )
    path = asyncio.run(preview.create_mp4())
    print(f"Создано видео: {path.resolve()} ({preview.frame_count} кадров)")


if __name__ == "__main__":
    main()
