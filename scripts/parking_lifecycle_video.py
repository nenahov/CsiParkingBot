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
from utils.cars_generator import cars_count, get_car
from utils.map_generator import (
    GARBAGE_TRUCK_CAR_INDEX, MAP_TIMEZONE,
    QUEUE_SPOT_COUNT, QUEUE_SPOT_X, QUEUE_SPOT_Y, SPOT_HEIGHT, SPOT_WIDTH,
    ParkingWeatherRenderer, draw_parking_vehicle, _interpolate_route,
    _map_time_of_day, _weather_static_seed, _winter_strength,
    draw_headlights, draw_reservation_cones, generate_parking_map, get_spot_layout, make_garbage_truck_frames,
    ParkingCarSelection,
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
    exit_poses: tuple[Pose, ...] = ()
    backing_start: int = 0


@dataclass(frozen=True)
class ParkingVideoFrame:
    phase: str
    parked: tuple[VideoVehicle, ...]
    moving: tuple[tuple[VideoVehicle, Pose], ...] = ()


def _curve_poses(points, step, reverse=False):
    """Кубическая траектория: угол кузова следует касательной, в том числе задом."""
    p0, p1, p2, p3 = points
    count = max(2, math.ceil(sum(math.dist(a, b) for a, b in zip(points, points[1:])) / step))
    poses = []
    for index in range(count + 1):
        t = index / count
        u = 1 - t
        x, y = (u ** 3 * p0[k] + 3 * u * u * t * p1[k] +
                3 * u * t * t * p2[k] + t ** 3 * p3[k] for k in (0, 1))
        vx, vy = (3 * u * u * (p1[k] - p0[k]) + 6 * u * t * (p2[k] - p1[k]) +
                  3 * t * t * (p3[k] - p2[k]) for k in (0, 1))
        angle = math.degrees(math.atan2(-vx, -vy)) + (180 if reverse else 0)
        poses.append((x, y, angle % 360))
    return tuple(poses)


def _overlap(first, second, clearance=0):
    """Пересечение ориентированных кузовов 36×72, без прозрачных полей спрайта."""
    if abs(first[0] - second[0]) >= 81 + 3 * clearance or abs(first[1] - second[1]) >= 81 + 3 * clearance:
        return False
    def axes(pose):
        angle = math.radians(pose[2])
        return (math.cos(angle), -math.sin(angle)), (-math.sin(angle), -math.cos(angle))
    a, b = axes(first), axes(second)
    delta = (first[0] - second[0], first[1] - second[1])
    for axis in (*a, *b):
        projection = abs(sum(x * y for x, y in zip(delta, axis)))
        radius = sum(abs(sum(x * y for x, y in zip(direction, axis))) * extent
                     for directions in (a, b) for direction, extent in
                     zip(directions, (18 + clearance, 36 + clearance)))
        if projection >= radius - 0.01:
            return False
    return True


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

    По умолчанию состав берётся из текущей карты. ``spot_ids`` и
    ``queue_count`` задают демонстрационный состав. ``speed`` — пиксели/с.
    Прогноз и время суток фиксируются в начале; осадки рисуются заново.
    """

    def __init__(self, output_path="pics/temp/parking_lifecycle.mp4", fps=20, *,
                 spot_ids=None, queue_count=None, speed=500,
                 pause_seconds=0.5, seed=42, day: date = None,
                 time_of_day=None, weather_override=None, width=None,
                 max_video_bytes=None, cancel_event=None, car_selection=None,
                 launch_interval=0.9):
        if not math.isfinite(fps) or fps <= 0 or not math.isfinite(speed) or speed <= 0:
            raise ValueError("fps и speed должны быть положительными конечными числами")
        if queue_count is not None and (not isinstance(queue_count, int) or not 0 <= queue_count <= QUEUE_SPOT_COUNT):
            raise ValueError(f"queue_count должен быть от 0 до {QUEUE_SPOT_COUNT}")
        if not math.isfinite(pause_seconds) or pause_seconds < 0:
            raise ValueError("pause_seconds должен быть конечным неотрицательным числом")
        if not math.isfinite(launch_interval) or launch_interval <= 0:
            raise ValueError("launch_interval должен быть положительным конечным числом")
        if time_of_day not in (None, "day", "night"):
            raise ValueError("time_of_day должен быть 'day' или 'night'")
        if width is not None and (not isinstance(width, int) or width < 2):
            raise ValueError("width должен быть целым числом не меньше 2")
        if max_video_bytes is not None and (not isinstance(max_video_bytes, int) or max_video_bytes <= 0):
            raise ValueError("max_video_bytes должен быть положительным целым числом")
        requested = list(() if spot_ids is None else spot_ids)
        if len(set(requested)) != len(requested) or any(
                not isinstance(spot, int) or not 1 <= spot <= 74 for spot in requested):
            raise ValueError("spot_ids должны содержать уникальные номера мест от 1 до 74")
        self.output_path = Path(output_path)
        self.fps, self.speed = fps, speed
        self.pause_seconds, self.seed = pause_seconds, seed
        self.launch_interval = launch_interval
        self.day, self.time_of_day = day, time_of_day
        self.weather_override, self.width = weather_override, width
        self.max_video_bytes, self.cancel_event = max_video_bytes, cancel_event
        self.frame_count = 0
        self._sprite_cache = lru_cache(maxsize=512)(self._make_sprite)
        rng = random.Random(seed)
        indices = [index for index in range(cars_count) if index != GARBAGE_TRUCK_CAR_INDEX]
        self._needs_snapshot = car_selection is None and spot_ids is None and queue_count is None
        selection = car_selection or ParkingCarSelection(
            tuple((spot, rng.choice(indices)) for spot in requested),
            tuple(rng.choice(indices) for _ in range(queue_count or 0)),
        )
        self._set_selection(selection)
        self.truck = VideoVehicle(
            "garbage-truck", GARBAGE_TRUCK_CAR_INDEX,
            tuple(make_garbage_truck_frames(self.fps, self.speed)), 1.0,
        )

    def _set_selection(self, selection):
        self.reserved_spot_ids = selection.reserved_spot_ids
        # 65 ставим первым: для его разворота ещё свободны нижние боковые места.
        order = [65, *range(69, 75), *range(1, 65), 66, 67, 68]
        cars = dict(selection.parking)
        self.parking_cars = tuple(self._parking_vehicle(spot, cars[spot]) for spot in order if spot in cars)
        self.queue_cars = tuple(self._queue_vehicle(index, car) for index, car in
                                enumerate(selection.queue[:QUEUE_SPOT_COUNT]))

    def _road_poses(self, points):
        return tuple((x, y, angle % 360) for x, y, angle in
                     _interpolate_route(points, self.speed / self.fps))

    def _parking_vehicle(self, spot_id, car_index):
        _, _, x, y, angle = get_spot_layout(spot_id)
        # get_spot_layout задаёт левый верхний угол повёрнутого спрайта 80x40/40x80.
        target = (x + (40 if angle in (90, 270) else 20),
                  y + (20 if angle in (90, 270) else 40))
        points = [(1000, 1425), (850, 1425), (150, 1425), (80, 1385),
                  (85, 1140), (135, 1100), (340, 1100)]
        if 1 <= spot_id <= 64:
            aisle = 340 if spot_id <= 34 else 610
            if aisle == 610:
                points.append((610, 1100))
            stage = (aisle, min(1075, target[1] + 65))
            points.append(stage)
            controls = (stage, (aisle, min(1090, stage[1] + 25)),
                        (target[0] + (65 if angle == 270 else -65), target[1]), target)
            exit_end = (aisle, min(1065, target[1] + 70))
            exit_controls = (target, controls[2], (aisle, exit_end[1] - 45), exit_end)
            exit_road = [exit_end, (aisle, 1100)]
            if aisle == 610:
                exit_road.append((340, 1100))
        elif 69 <= spot_id <= 74:
            stage = (target[0] + 65, 280)
            points.extend(((340, 280), stage))
            controls = (stage, (stage[0] - 30, 280), (target[0], target[1] + 65), target)
            exit_end = (target[0] - 65, 280)
            exit_controls = (target, controls[2], (exit_end[0] + 45, 280), exit_end)
            exit_road = [exit_end, (340, 280), (340, 1100)]
        else:
            stage = (835, 1070)
            points.extend(((610, 1100), (780, 1100), (780, 1030), (835, 1030), stage))
            controls = (stage, (835, 1030), (target[0], target[1] + 65), target)
            exit_end = (835, 1070)
            exit_controls = (target, (target[0], target[1] + 65), (835, 1030), exit_end)
            exit_road = [exit_end, (835, 1100), (340, 1100)]
        approach = self._road_poses(points)
        parking = _curve_poses(controls, min(110, self.speed * .25) / self.fps, reverse=True)
        exit_road.extend(((135, 1100), (85, 1140), (80, 1385),
                          (150, 1425), (850, 1425), (1000, 1425)))
        departure = _curve_poses(exit_controls, min(160, self.speed * .4) / self.fps)
        departure += self._road_poses(exit_road)[1:]
        return VideoVehicle(f"spot-{spot_id}", car_index, approach + parking[1:],
                            exit_poses=departure, backing_start=len(approach) - 1)

    def _queue_vehicle(self, index, car_index):
        target = (QUEUE_SPOT_X + index * SPOT_WIDTH + SPOT_WIDTH / 2,
                  QUEUE_SPOT_Y + SPOT_HEIGHT / 2)
        stage = (target[0] - 65, 1425)
        approach = self._road_poses(((1000, 1425), (850, 1425), stage))
        parking = _curve_poses((stage, (stage[0] + 30, 1425),
                                (target[0], target[1] - 100), target),
                               min(110, self.speed * .25) / self.fps, reverse=True)
        exit_end = (target[0] + 65, 1425)
        departure = _curve_poses((target, (target[0], target[1] - 100),
                                  (exit_end[0] - 45, 1425), exit_end),
                                 min(160, self.speed * .4) / self.fps)
        departure += self._road_poses((exit_end, (850, 1425), (1000, 1425)))[1:]
        return VideoVehicle(f"queue-{index}", car_index, approach + parking[1:],
                            exit_poses=departure, backing_start=len(approach) - 1)

    @staticmethod
    def _departure_poses(car):
        """Из места выезжаем передним ходом, сохраняя исходный угол кузова."""
        yield from car.exit_poses

    def _arrivals(self, phase, cars, parked):
        interval = max(1, round(self.launch_interval * self.fps))
        tick = next_car = next_launch = stalled = 0
        active = []
        while next_car < len(cars) or active:
            if self.cancel_event is not None and self.cancel_event.is_set():
                raise InterruptedError("Генерация видео парковки отменена")
            if (next_car < len(cars) and tick >= next_launch and
                    not any(_overlap(cars[next_car].poses[0], other.poses[position], 6)
                            for other, position in active)):
                active.append([cars[next_car], 0])
                next_car += 1
                next_launch = tick + interval
            progressed = False
            for index, (car, cursor) in enumerate(active):
                if cursor == len(car.poses) - 1:
                    continue
                candidate = car.poses[cursor + 1]
                obstacles = [(other.poses[position], 0) for other, position in active if other is not car]
                obstacles.extend((other.poses[-1], 0) for other in parked)
                # Поздние машины оставляют ведущей место для всего манёвра задом.
                for other, position in active[:index]:
                    obstacles.extend((pose, 6) for pose in other.poses[max(position, other.backing_start):])
                current = car.poses[cursor]
                obstacles = [(pose, clearance) for pose, clearance in obstacles
                             if min(current[0], candidate[0]) - 100 < pose[0] < max(current[0], candidate[0]) + 100
                             and min(current[1], candidate[1]) - 100 < pose[1] < max(current[1], candidate[1]) + 100]
                delta = (candidate[2] - current[2] + 180) % 360 - 180
                steps = max(1, math.ceil(math.dist(current[:2], candidate[:2]) / 12),
                            math.ceil(abs(delta) / 8))
                blocked = any(_overlap(
                    (current[0] + (candidate[0] - current[0]) * part / steps,
                     current[1] + (candidate[1] - current[1]) * part / steps,
                     current[2] + delta * part / steps), obstacle, clearance)
                    for part in range(1, steps + 1) for obstacle, clearance in obstacles)
                if not blocked:
                    active[index][1] += 1
                    progressed = True
            moving = tuple((car, car.poses[cursor]) for car, cursor in active)
            yield ParkingVideoFrame(phase, tuple(parked), moving)
            finished = [car for car, cursor in active if cursor == len(car.poses) - 1]
            parked.extend(finished)
            active = [item for item in active if item[0] not in finished]
            stalled = 0 if progressed or not active else stalled + 1
            if stalled > self.fps * 10:
                raise RuntimeError(f"Машины не могут завершить манёвр: {[car.key for car, _ in active]}")
            tick += 1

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
            yield from self._arrivals(phase, cars, parked)
            yield from hold(phase)
        for pose in self.truck.poses:
            yield ParkingVideoFrame("garbage_truck", tuple(parked), ((self.truck, pose),))
        yield from hold("garbage_truck")
        for phase, cars in (("queue_departures", self.queue_cars),
                            ("parking_departures", self.parking_cars)):
            for car in reversed(cars):
                parked.remove(car)
                for pose in self._departure_poses(car):
                    yield ParkingVideoFrame(phase, tuple(parked), ((car, pose),))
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
        draw_parking_vehicle(layer, sprite, (pad, pad), self._winter, self._sun_alpha)
        return layer

    def _draw_vehicle(self, canvas, car, pose):
        x, y, angle = pose
        sprite = self._sprite_cache(car.car_index, round(angle / 5) * 5 % 360, car.scale)
        canvas.alpha_composite(sprite, (round(x - sprite.width / 2), round(y - sprite.height / 2)))

    async def create_mp4(self):
        day = self.day or datetime.now(MAP_TIMEZONE).date()
        if self._needs_snapshot:
            from config.database import db_pool
            from services.parking_map_scene import load_parking_car_selection
            async with db_pool() as session:
                self._set_selection(await load_parking_car_selection(session, day))
            self._needs_snapshot = False
        lighting = self.time_of_day or _map_time_of_day()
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
        draw_reservation_cones(base, self.reserved_spot_ids)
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
                    for car, pose in state.moving:
                        self._draw_vehicle(scene, car, pose)
                        if lighting == "night":
                            draw_headlights(scene, pose, car.scale)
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
    parser.add_argument("--spots", help="Демонстрационные места через запятую; по умолчанию текущая карта")
    parser.add_argument("--queue-count", type=int)
    parser.add_argument("--launch-interval", type=float, default=0.9, help="Интервал запуска машин, секунды")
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
        launch_interval=args.launch_interval,
    )
    path = asyncio.run(preview.create_mp4())
    print(f"Создано видео: {path.resolve()} ({preview.frame_count} кадров)")


if __name__ == "__main__":
    main()
