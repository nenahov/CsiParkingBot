import asyncio
import hashlib
import math
import random
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageFilter, ImageOps

from models.driver import Driver
from models.parking_spot import ParkingSpot, SpotStatus
from services.weather_service import WeatherService
from utils.cars_generator import get_car, cars_count
from utils.weather_generator import make_sun_glare_layer, make_rain_layer, get_clouds_layer, add_snow, \
    LIGHTNING_CHANCE, make_snow_cover_layer, make_winter_tint, frost_car, make_sun_warmth_layer, \
    make_fog_layer

SPOT_HEIGHT = 90
SPOT_WIDTH = 46
SPOT_LABEL_FONT_SIZE = 28

# Визуальные места очереди вдоль нижнего края дороги map3.png (не места из БД).
QUEUE_SPOT_COUNT = 13
QUEUE_SPOT_X = 151
QUEUE_SPOT_Y = 1510

# Цвета для разных статусов
COLORS = {
    'free_r': (100, 255, 100, 150),  # Светло-зеленый
    'my_reserved': (255, 250, 0, 150),  # Желтый
    'reserved': (255, 20, 20, 97),  # Красный

    str(SpotStatus.HIDDEN): (0, 0, 0, 30),  # Светло-зеленый
    str(SpotStatus.FREE): (100, 255, 100, 200),  # Светло-зеленый
    str(SpotStatus.OCCUPIED): (255, 20, 20, 20),  # Красный
    str(SpotStatus.OCCUPIED_WITHOUT_DEMAND): (255, 20, 20, 250),  # Красный

    str(SpotStatus.HIDDEN) + "_me": (0, 0, 0, 250),  # Светло-зеленый
    str(SpotStatus.FREE) + "_me": (100, 255, 100, 250),  # Светло-зеленый
    str(SpotStatus.OCCUPIED) + "_me": (255, 250, 0, 25),  # Желтый
    str(SpotStatus.OCCUPIED_WITHOUT_DEMAND) + "_me": (255, 200, 20, 250),  # Красный

    'text': (0, 0, 0)  # Черный
}

GARBAGE_TRUCK_CAR_INDEX = 32
GARBAGE_TRUCK_STEP = 20
GARBAGE_TRUCK_TURN_CUT = 24
GARBAGE_TRUCK_STOP_SECONDS = 2

# Координаты центров машины. Начало и конец — за картой.
_TRUCK_APPROACH = (
    (1000, 1425), (850, 1425), (140, 1425), (75, 1380),
    (85, 1100), (160, 1082), (340, 1060), (336, 833),
    (340, 300), (400, 272), (623, 272),
)
_TRUCK_AFTER_TURN = (642, 365)
_TRUCK_AT_BINS = (642, 298)  # Задний край кузова в двух пикселях от бордюра.
_TRUCK_DEPARTURE = (_TRUCK_AT_BINS, (642, 325), (610, 404), (610, 450))
_TRUCK_EXIT = (
    (607, 1062), (557, 1103), (137, 1100),
    (80, 1138), (80, 1400), (170, 1420), (700, 1425),
    (1000, 1425),
)
GARBAGE_TRUCK_ROUTE = _TRUCK_APPROACH + (_TRUCK_AFTER_TURN,) + _TRUCK_DEPARTURE + _TRUCK_EXIT


def _interpolate_route(points, step):
    """Прямые с квадратичным скруглением углов; направление берётся из траектории."""
    path = [points[0]]

    def line_to(target):
        start = path[-1]
        count = max(1, math.ceil(math.dist(start, target) / step))
        for index in range(1, count + 1):
            t = index / count
            path.append((start[0] + (target[0] - start[0]) * t,
                         start[1] + (target[1] - start[1]) * t))

    for previous, corner, following in zip(points, points[1:], points[2:]):
        incoming_length = math.dist(previous, corner)
        outgoing_length = math.dist(corner, following)
        if not incoming_length or not outgoing_length:
            line_to(corner)
            continue
        incoming = ((corner[0] - previous[0]) / incoming_length,
                    (corner[1] - previous[1]) / incoming_length)
        outgoing = ((following[0] - corner[0]) / outgoing_length,
                    (following[1] - corner[1]) / outgoing_length)
        # Не добавляем лишних кривых на почти прямой дороге.
        if incoming[0] * outgoing[0] + incoming[1] * outgoing[1] > 0.999:
            line_to(corner)
            continue
        cut = min(GARBAGE_TRUCK_TURN_CUT, incoming_length / 3, outgoing_length / 3)
        approach = (corner[0] - incoming[0] * cut, corner[1] - incoming[1] * cut)
        departure = (corner[0] + outgoing[0] * cut, corner[1] + outgoing[1] * cut)
        line_to(approach)
        count = max(2, math.ceil(2 * cut / step))
        for index in range(1, count + 1):
            t = index / count
            path.append(((1 - t) ** 2 * approach[0] + 2 * (1 - t) * t * corner[0] + t ** 2 * departure[0],
                         (1 - t) ** 2 * approach[1] + 2 * (1 - t) * t * corner[1] + t ** 2 * departure[1]))
    line_to(points[-1])

    frames = []
    for index, (x, y) in enumerate(path):
        before = path[max(0, index - 1)]
        after = path[min(len(path) - 1, index + 1)]
        # Исходный вертикальный спрайт смотрит вверх; Pillow поворачивает против часовой стрелки.
        angle = math.degrees(math.atan2(before[0] - after[0], before[1] - after[1]))
        frames.append((round(x), round(y), angle))
    return frames


def make_garbage_truck_frames(fps=20, speed=400):
    """Проезд мимо баков, подача задним ходом, погрузка и продолжение объезда."""
    frames = _interpolate_route(_TRUCK_APPROACH, speed / fps)
    # По дуге идёт задняя ось. При повороте вокруг центра длинный кузов
    # срезал бы угол через контейнеры. Кабина выносится на свободный участок.
    start_x, start_y = _TRUCK_APPROACH[-1]
    turn_x, turn_y = _TRUCK_AFTER_TURN
    radius = ((turn_y - start_y) + (turn_x - start_x)) / 2
    axle_offset = turn_y - start_y - radius
    turn_length = math.pi / 2 * math.hypot(radius, axle_offset)
    steps = max(6, math.ceil(turn_length * fps / min(speed, 130)))
    for i in range(1, steps + 1):
        angle = math.pi / 2 * i / steps
        sin, cos = math.sin(angle), math.cos(angle)
        x = start_x + radius * sin - axle_offset * (1 - cos)
        y = start_y + radius * (1 - cos) + axle_offset * sin
        frames.append((round(x), round(y), 270 - math.degrees(angle)))

    # Меняем направление движения, сохраняя ориентацию кабины.
    x, stop_y = _TRUCK_AT_BINS
    distance = turn_y - stop_y
    steps = max(4, math.ceil(distance * fps / min(speed, 75)))
    for i in range(1, steps + 1):
        frames.append((x, stop_y + round(distance * (1 - i / steps)), 180))
    frames.extend([frames[-1]] * max(0, round(fps * GARBAGE_TRUCK_STOP_SECONDS) - 1))
    frames.extend(_interpolate_route(_TRUCK_DEPARTURE, min(speed, 150) / fps)[1:])
    frames.extend(_interpolate_route((_TRUCK_DEPARTURE[-1],) + _TRUCK_EXIT, speed / fps)[1:])
    return frames


# На статичной карте один шаг соответствует нажатию «Обновить».
garbage_truck_frames = make_garbage_truck_frames(fps=1, speed=GARBAGE_TRUCK_STEP)

SNOWMAN_BOXES = [
    (20, 30, 128, 163),
    (133, 30, 233, 163),
    (236, 30, 346, 163),
    (15, 180, 117, 328),
    (129, 180, 241, 327),
    (241, 180, 337, 325),
]

dx = 0
dy = 0
d_width = -1


def _rotate_point(x, y):
    # map3: повернутая парковка занимает область примерно x=220..790,
    # y=170..1100. Эти коэффициенты привязывают прежнюю схему к асфальту.
    return round(200 + y * .9), round(170 + (1111 - x) * .85)


def _rotate_box(box):
    x1, y1, x2, y2 = box
    a = _rotate_point(x1, y1)
    b = _rotate_point(x2, y2)
    return min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1])


# Зимние колеи идут по фактической траектории движения на map3.png.
# Старые прямоугольные полосы были привязаны к parking_r.png и после замены
# подложки заметно «уезжали» на парковочные места и декоративные объекты.
PARKING_LANES = (GARBAGE_TRUCK_ROUTE,)

# Оставлено для совместимости с внешними импортами. Реальные зоны
# исключения строятся из актуальной раскладки мест в _winter_keep_out_areas().
PARKING_SPOT_AREAS = ()

# Снег должен быть хорошо заметен на большой карте: базовое значение прогноза
# усиливаем отдельно для снегопада и для осадков, замерзающих при минусе.
SNOWFALL_MULTIPLIER = 7.0
FROST_SNOW_MULTIPLIER = 1.8

RANDOM_CARS_EXTRA_MAX = 3
RANDOM_CARS_EXCLUDED = set()


def get_spot_layout(spot_id: int):
    """(x, y, car_x, car_y, car_rotate) по подложке map3.png."""
    if 1 <= spot_id <= 17:
        x, y, angle = 207, 256 + (spot_id - 1) * SPOT_WIDTH, 270
    elif 18 <= spot_id <= 34:
        x, y, angle = 390, 299 + (spot_id - 18) * SPOT_WIDTH, 90
    elif 35 <= spot_id <= 51:
        x, y, angle = 390 + SPOT_HEIGHT, 299 + (spot_id - 35) * SPOT_WIDTH, 270
    elif 52 <= spot_id <= 64:
        x, y, angle = 667, 415 + (spot_id - 52) * SPOT_WIDTH, 90
    elif spot_id == 65:
        # Длинное место примыкает сбоку к обычным местам 53–55.
        return 759, 545, 763, 562, 180
    elif 66 <= spot_id <= 68:
        first_y = 686
        step = 126
        y = round(first_y + (spot_id - 66) * step)
        return 810, y, 815, y + 16, 180
    elif 69 <= spot_id <= 74:
        # Верхний ряд
        first_x = 321
        last_x = 545
        step = (last_x - first_x) / 5
        x = round(first_x + (spot_id - 69) * step)
        # Верхний ряд мест находится над основными рядами парковки.
        y, angle = 160, 180
    else:
        return None
    return x, y, x + 5, y + 4, angle


def _winter_keep_out_areas():
    """Прямоугольники парковочных мест в координатах map3.png.

    Колеи могут проходить рядом с рядами мест, но не должны затемнять
    разметку/номера и рисовать две дополнительные полосы поверх машин.
    Раскладка берётся из get_spot_layout(), поэтому больше не дублирует
    старую геометрию парковки.
    """
    areas = []
    for spot_id in range(1, 75):
        layout = get_spot_layout(spot_id)
        if layout is None:
            continue
        x, y, *_ = layout
        width, height = _spot_size(spot_id)
        padding = 3
        areas.append((
            max(0, x - padding),
            max(0, y - padding),
            min(parking_img.width, x + width + padding),
            min(parking_img.height, y + height + padding),
        ))
    return areas


@lru_cache(maxsize=1)
def _road_surface_mask():
    """Весь асфальт map3/map_gta2, независимо от мест и маршрутов машин."""
    mask = Image.new("L", parking_img.size, 0)
    draw = ImageDraw.Draw(mask)
    # Контур идёт внутри бордюра, огибает мусорную площадку, ступеньки
    # справа и нижнее здание. Проезды соединены с парковкой, без швов.
    draw.polygon((
        (204, 194), (316, 194), (316, 158), (594, 158),
        (594, 246), (684, 246), (684, 272), (712, 272),
        (712, 410), (759, 410), (759, 540), (808, 540),
        (808, 684), (856, 684), (856, 1118), (186, 1118),
        (120, 1180), (120, 1368), (799, 1368),
        (799, 1398), (941, 1398), (941, 1456),
        (800, 1456), (790, 1470), (790, 1615),
        (31, 1615), (45, 1034), (199, 1034),
    ), fill=255)
    # Только сглаживаем кромку; широкое размытие залезает на крыши.
    return mask.filter(ImageFilter.GaussianBlur(0.7))


def _weather_static_seed(temp, weather, desc):
    """Stable seed for surface snow and frost.

    A new map request must not reshuffle the snow texture or the frost on
    cars. Falling snow gets a separate frame-dependent seed below.
    """
    weather_values = sorted(
        (key, value)
        for key, value in weather.items()
        if not key.startswith("debug_")
    )
    payload = f"{temp}|{desc}|{weather_values}".encode("utf-8")
    return int.from_bytes(hashlib.sha256(payload).digest()[:8], "big")


def _draw_queue_spot_markings(overlay, winter_strength=0):
    """Восемь смежных мест без номеров, открытых со стороны дороги сверху."""
    markings = Image.new("RGBA", overlay.size) if winter_strength > 0 else overlay
    draw = ImageDraw.Draw(markings)
    left = dx + QUEUE_SPOT_X
    top = dy + QUEUE_SPOT_Y
    right = left + QUEUE_SPOT_COUNT * SPOT_WIDTH
    strokes = [((245, 245, 245, 190), 2)]
    if winter_strength > 0:
        strokes.insert(0, ((85, 111, 139, round(110 * winter_strength)), 4))
    for color, width in strokes:
        draw.line((left, top + SPOT_HEIGHT, right, top + SPOT_HEIGHT), fill=color, width=width)
        for index in range(QUEUE_SPOT_COUNT + 1):
            x = left + index * SPOT_WIDTH
            draw.line((x, top, x, top + SPOT_HEIGHT), fill=color, width=width)
    if winter_strength > 0:
        overlay.alpha_composite(markings)


def _queue_cars(queue_entries):
    """Координаты и машины первых водителей очереди слева направо."""
    for index, entry in enumerate(queue_entries[:QUEUE_SPOT_COUNT]):
        driver = entry.driver
        car_index = (driver.attributes or {}).get("car_index", driver.id % cars_count)
        x = QUEUE_SPOT_X + index * SPOT_WIDTH
        yield car_index, x + (SPOT_WIDTH - 40) // 2, QUEUE_SPOT_Y + (SPOT_HEIGHT - 80) // 2, 0


def _shows_driver_car(spot, use_spot_status):
    return (use_spot_status
            and spot.current_driver_id is not None
            and spot.status in (SpotStatus.OCCUPIED, SpotStatus.OCCUPIED_WITHOUT_DEMAND))


def _random_car_spots(parking_spots, use_spot_status, rng=None):
    rng = rng or random
    shown = sum(1 for spot in parking_spots
                if _shows_driver_car(spot, use_spot_status) and get_spot_layout(spot.id) is not None)
    db_ids = {spot.id for spot in parking_spots}
    free = [spot_id for spot_id in range(1, 75)
            if spot_id not in db_ids
            and spot_id not in RANDOM_CARS_EXCLUDED
            and get_spot_layout(spot_id) is not None]
    count = min(shown + rng.randint(1, RANDOM_CARS_EXTRA_MAX), len(free))
    return rng.sample(free, count)


@dataclass(frozen=True)
class ParkingCarSelection:
    parking: tuple[tuple[int, int], ...] = ()  # (номер места, спрайт)
    queue: tuple[int, ...] = ()
    reserved_spot_ids: tuple[int, ...] = ()


def select_map_cars(parking_spots, queue_entries=(), use_spot_status=True, random_cars=True,
                    reservations_data=None):
    """Одинаковые данные дают одинаковые декоративные машины на карте и в видео."""
    parking_spots = list(parking_spots)
    occupied = []
    reserved = []
    for spot in parking_spots:
        if get_spot_layout(spot.id) is None:
            continue
        if _shows_driver_car(spot, use_spot_status):
            attributes = (spot.current_driver.attributes or {}) if spot.current_driver else {}
            occupied.append((spot.id, attributes.get("car_index", spot.current_driver_id % cars_count)))
        elif get_status(None, reservations_data, spot, use_spot_status) == "reserved":
            reserved.append(spot.id)
    occupied.sort()
    queue = tuple(car[0] for car in _queue_cars(list(queue_entries or ())))
    payload = repr((occupied, sorted(spot.id for spot in parking_spots), queue)).encode()
    rng = random.Random(int.from_bytes(hashlib.sha256(payload).digest()[:8], "big"))
    extra = [(spot_id, rng.randrange(cars_count)) for spot_id in
             (_random_car_spots(parking_spots, use_spot_status, rng=rng) if random_cars else ())]
    return ParkingCarSelection(tuple(occupied + extra), queue, tuple(sorted(reserved)))


def _parse_temp(temp):
    if not temp:
        return None
    sign = -1 if "-" in str(temp) else 1
    digits = "".join(ch for ch in str(temp) if ch.isdigit())
    if not digits:
        return None
    return sign * int(digits)


def _winter_strength(temp, weather):
    snow_count = weather.get("snow_count", 0)
    rain_drop_count = weather.get("rain_drop_count", 0)
    if snow_count > 0:
        return 1.0
    temp_value = _parse_temp(temp)
    if temp_value is not None and temp_value < 0 and rain_drop_count > 0:
        return 0.8
    if temp_value is not None and temp_value < 0:
        return 0.6
    return 0

snowman_img = Image.open("./pics/snowman.png").convert("RGBA")
parking_img = Image.open("./pics/map_gta2.png").convert("RGBA")

MAP_TIMEZONE = timezone(timedelta(hours=3), "MSK")
MAP_DAY_START_HOUR = 9
MAP_DAY_END_HOUR = 18
MAP_BACKGROUND_FILES = {
    ("clear", "day"): "map_gta2.png",
    ("clear", "night"): "map_gta2_clear_twilight.png",
    ("winter", "day"): "map_gta2_winter_day.png",
    ("winter", "night"): "map_gta2_winter_twilight.png",
    ("rain", "day"): "map_gta2_rain_day.png",
    ("rain", "night"): "map_gta2_rain_twilight.png",
}


def _map_time_of_day(now=None):
    """Вне дневного интервала используем подложку с включённым освещением."""
    now = now or datetime.now(MAP_TIMEZONE)
    if now.tzinfo is not None:
        now = now.astimezone(MAP_TIMEZONE)
    return "day" if MAP_DAY_START_HOUR <= now.hour < MAP_DAY_END_HOUR else "night"


def _draw_entrance(background):
    """Продлеваем проезд до правого края парковки на уровне маршрута y=1425."""
    # Берём текстуру с той же полосы движения, сохраняя цвет, снег и мокрый
    # асфальт конкретной подложки. Мягкие края стыкуются с дорогой с обеих сторон.
    road = background.crop((510, 1393, 646, 1458))
    mask = Image.new("L", road.size)
    draw = ImageDraw.Draw(mask)
    draw.rectangle((17, 0, 111, 64), fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(6))
    # У верхнего тротуара продолжаем бордюр вдоль проезда.
    curb = background.crop((712, 1362, 778, 1370))
    background.paste(road, (754, 1393), mask)
    background.paste(curb, (798, 1392))


@lru_cache(maxsize=6)
def _load_map_background(condition, time_of_day):
    path = Path(__file__).resolve().parent.parent / "pics" / MAP_BACKGROUND_FILES[condition, time_of_day]
    with Image.open(path) as source:
        background = source.convert("RGBA")
    if background.size != parking_img.size:
        raise ValueError(f"Размер подложки {path.name}: {background.size}, ожидался {parking_img.size}")
    _draw_entrance(background)
    return background


def get_map_background(temp, weather, time_of_day=None):
    """Выбирает одну из шести подложек; кэшированные изображения не изменяем."""
    time_of_day = _map_time_of_day() if time_of_day is None else time_of_day
    if time_of_day not in ("day", "night"):
        raise ValueError("time_of_day должен быть 'day' или 'night'")
    if _winter_strength(temp, weather) > 0:
        condition = "winter"
    elif weather.get("rain_drop_count", 0) > 0:
        condition = "rain"
    else:
        condition = "clear"
    return _load_map_background(condition, time_of_day)


@lru_cache(maxsize=3)
def _winter_ruts(strength):
    # На готовом снегу геометрия колей одинакова днём и ночью.
    return make_snow_cover_layer(
        parking_img, strength, PARKING_LANES, _winter_keep_out_areas(),
        surface_mask=_road_surface_mask(), precovered=True,
    )


class ParkingWeatherRenderer:
    """Неподвижные погодные слои и свежие осадки поверх произвольного кадра."""

    @classmethod
    async def create(cls, size, temp, weather, desc, time_of_day):
        self = cls()
        self.weather = dict(weather)
        self.static_seed = _weather_static_seed(temp, weather, desc)
        self.rain_count = weather.get("rain_drop_count", 0)
        self.snow_count = weather.get("snow_count", 0)
        self.frozen = (_parse_temp(temp) or 0) < 0
        is_night = time_of_day == "night"
        self.below_precipitation = Image.new("RGBA", size)
        self.above_precipitation = Image.new("RGBA", size)
        if self.snow_count > 0:
            await add_snowman(self.below_precipitation, seed=self.static_seed)
        is_fog = bool(weather.get("fog") or (
            weather.get("num_clouds", 0) >= 40 and self.rain_count == 0 and self.snow_count == 0
        ))
        if weather.get("num_clouds", 0) > 0 and not is_fog:
            # Для мягких облаков достаточно трети разрешения карты.
            cloud_size = tuple(max(1, side // 3) for side in size)
            cloud_range = weather.get("cloud_size_range", (100, 200))
            clouds = get_clouds_layer(
                Image.new("RGBA", cloud_size),
                num_clouds=weather["num_clouds"],
                cloud_size_range=tuple(max(2, round(side / 3)) for side in cloud_range),
                opacity=round(weather.get("cloud_opacity", 100) * (0.28 if is_night else 0.35)),
                blur_radius=7, shadow_offset=(5, 6), shadow_opacity=22, shadow_blur_radius=9,
                cloud_color=(100, 117, 148) if is_night else weather.get("cloud_color", (255, 255, 255)),
                shadow_color=(24, 33, 53) if is_night else weather.get("shadow_color", (72, 88, 112)),
                seed=self.static_seed + 7001,
            )
            self.below_precipitation.alpha_composite(clouds.resize(size, Image.Resampling.BILINEAR))
        winter_strength = _winter_strength(temp, weather)
        if winter_strength > 0:
            sunny = not is_night and weather.get("sun_alpha", 0) > 0
            self.above_precipitation = Image.alpha_composite(
                self.above_precipitation,
                make_winter_tint(size, winter_strength * (0.5 if sunny else 1.0)),
            )
        if is_fog:
            self.above_precipitation = Image.alpha_composite(
                self.above_precipitation, make_fog_layer(size, seed=self.static_seed + 5003),
            )
        icon = weather.get("icon", "")
        if is_night:
            icon = {"☀": "🌙", "⛅️": "☁️", "🌥️": "☁️", "🌦️": "🌧️"}.get(icon, icon)
        _draw_temperature(self.above_precipitation, temp, icon)
        return self

    def render(self, scene, frame_index=None, lightning_chance=None):
        """Не меняет исходный кадр; снег воспроизводим по номеру кадра."""
        frame = Image.alpha_composite(scene, self.below_precipitation)
        seed = None if frame_index is None else self.static_seed + frame_index * 1009
        if self.rain_count > 0 and self.frozen:
            frame = add_snow(
                frame, snow_count=int(self.rain_count * FROST_SNOW_MULTIPLIER),
                snow_size_range=(2, 3), seed=seed,
            )
        if self.snow_count > 0:
            frame = add_snow(
                frame, snow_count=int(self.snow_count * SNOWFALL_MULTIPLIER),
                seed=None if seed is None else seed + 1,
            )
        if self.rain_count > 0 and not self.frozen:
            chance = self.weather.get("lightning_chance", LIGHTNING_CHANCE)
            frame = make_rain_layer(
                frame, drop_count=self.rain_count,
                lightning_chance=chance if lightning_chance is None else lightning_chance,
            )
        return Image.alpha_composite(frame, self.above_precipitation)

try:
    temperature_font = ImageFont.truetype("arialbd.ttf", 68)
except OSError:
    try:
        temperature_font = ImageFont.truetype("DejaVuSans-Bold.ttf", 68)
    except OSError:
        temperature_font = ImageFont.load_default(68)
try:
    emoji_font = ImageFont.truetype("./pics/NotoColorEmoji.ttf", 109)
except Exception as e:
    emoji_font = ImageFont.load_default()
    print("Ошибка загрузки шрифта NotoColorEmoji.ttf", e)


async def generate_parking_map(parking_spots,
                               reservations_data,
                               driver: Driver,
                               use_spot_status: bool = True,
                               frame_index: int = None,
                               day: date = None,
                               is_test: bool = False,
                               weather_override: tuple = None,
                               labels_above_cars: bool = False,
                               queue_entries=None,
                               time_of_day: str = None,
                               random_cars: bool = True,
                               render_weather: bool = True):
    """Карта с погодной подложкой; time_of_day='day'/'night' переопределяет часы МСК."""
    parking_spots = list(parking_spots)
    queue_entries = list(queue_entries or ())
    overlay = Image.new("RGBA", parking_img.size, (0, 0, 0, 0))
    if weather_override is not None:
        temp, weather, desc = weather_override
    elif not is_test:
        temp, weather, desc = await WeatherService().get_weather_string(day)
    else:
        temp, weather, desc = await WeatherService().get_weather_test(day)
    time_of_day = _map_time_of_day() if time_of_day is None else time_of_day
    background = get_map_background(temp, weather, time_of_day)
    is_night = time_of_day == "night"
    sun_alpha = 0 if is_night else weather.get("sun_alpha", 0)
    winter_strength = _winter_strength(temp, weather)
    static_seed = _weather_static_seed(temp, weather, desc)
    # Солнце рисуем вначале, дождь, снег и туман — в конце
    if sun_alpha > 0:
        sun_layer = make_sun_glare_layer(
            (overlay.width, overlay.height),
            center=(overlay.width * .15, overlay.height * .18),
            max_alpha=round(sun_alpha * 0.26),
            radius=round(overlay.height * 0.72),
        )
        overlay = Image.alpha_composite(overlay, sun_layer)
        if winter_strength == 0:
            overlay.alpha_composite(make_sun_warmth_layer(background, max_alpha=round(sun_alpha * 0.06)))

    if winter_strength > 0:
        debug_dir = weather.get("debug_winter_masks_dir") or (
            "pics/temp" if weather.get("debug_winter_masks") else None)
        if debug_dir:
            tracks = make_snow_cover_layer(
                background, winter_strength, PARKING_LANES, _winter_keep_out_areas(),
                seed=static_seed, surface_mask=_road_surface_mask(), precovered=True, debug_dir=debug_dir,
            )
        else:
            tracks = _winter_ruts(winter_strength)
        overlay.alpha_composite(tracks)

    selection = select_map_cars(parking_spots, queue_entries, use_spot_status, random_cars, reservations_data)
    parked_cars = []
    for spot_id, car_index in selection.parking:
        _, _, car_x, car_y, car_rotate = get_spot_layout(spot_id)
        parked_cars.append((car_index, car_x, car_y, car_rotate))

    # Отрисовка всех мест с учетом статусов
    for spot in parking_spots:
        status = get_status(driver, reservations_data, spot, use_spot_status)

        layout = get_spot_layout(spot.id)
        if layout is not None:
            x, y, car_x, car_y, car_rotate = layout
        else:
            x, y, car_x, car_y, car_rotate = spot.x, spot.y, -1000, -1000, 0

        if not _shows_driver_car(spot, use_spot_status):
            # Создаем паттерн с диагональными полосами
            w, h = _spot_size(spot.id) if layout is not None else (spot.width + d_width, spot.height)
            pattern = create_diagonal_pattern(w, h,
                                              stripe_width=4,
                                              color2=COLORS[status],
                                              color1=(0, 0, 0, 0))
            # Вставляем паттерн в прямоугольник
            overlay.paste(pattern, (dx + x, dy + y), pattern)

    if not labels_above_cars:
        _draw_spot_labels(overlay)
    _draw_spot_markings(overlay, winter_strength)
    _draw_queue_spot_markings(overlay, winter_strength)
    draw_reservation_cones(overlay, selection.reserved_spot_ids)
    parked_cars.extend(_queue_cars(list(queue_entries or ())))
    for car_index, car_x, car_y, car_rotate in parked_cars:
        _draw_parked_car(
            overlay,
            car_index,
            car_x,
            car_y,
            car_rotate,
            winter_strength,
            sun_alpha,
            frost_seed=static_seed + car_index * 1000003 + car_x * 101 + car_y,
        )

    if labels_above_cars:
        _draw_spot_labels(overlay)

    if frame_index is not None:
        await add_garbage_truck(
            frame_index,
            overlay,
            winter_strength,
            sun_alpha,
            frost_seed=static_seed + GARBAGE_TRUCK_CAR_INDEX,
            headlights=is_night,
        )

    if render_weather:
        weather_renderer = await ParkingWeatherRenderer.create(
            overlay.size, temp, weather, desc, time_of_day,
        )
        overlay = weather_renderer.render(overlay, frame_index)

    result = Image.alpha_composite(background, overlay)

    return result


def _draw_temperature(overlay, temp, icon):
    draw = ImageDraw.Draw(overlay)
    text = str(temp or "").strip()
    icon_x = 125
    if text:
        text_x, text_y = 28, 35
        draw.text(
            (text_x, text_y), text, font=temperature_font,
            fill=(255, 255, 255, 255),
            stroke_width=3, stroke_fill=(24, 28, 32, 255),
        )
        bbox = draw.textbbox((text_x, text_y), text, font=temperature_font, stroke_width=3)
        icon_x = max(icon_x, bbox[2] + 16)
    if icon:
        draw.text((icon_x, 25), text=icon, font=emoji_font, embedded_color=True)


def _draw_spot_markings(overlay, winter_strength=0):
    """Рисует светлую разметку всех 74 мест."""
    markings = Image.new("RGBA", overlay.size) if winter_strength > 0 else overlay
    draw = ImageDraw.Draw(markings)
    strokes = [((245, 245, 245, 190), 2)]
    if winter_strength > 0:
        # Белая краска на снегу читается благодаря тонкой холодной кромке.
        strokes.insert(0, ((85, 111, 139, round(110 * winter_strength)), 4))
    for color, width in strokes:
        for spot_id in range(1, 75):
            layout = get_spot_layout(spot_id)
            if layout is None:
                continue
            x, y, car_x, car_y, car_rotate = layout
            w, h = _spot_size(spot_id)
            _draw_spot_edges(draw, spot_id, x, y, w, h, color=color, width=width)
    if winter_strength > 0:
        overlay.alpha_composite(markings)


def _draw_spot_labels(overlay):
    draw = ImageDraw.Draw(overlay)
    for font_name in ("arialbd.ttf", "DejaVuSans-Bold.ttf"):
        try:
            font = ImageFont.truetype(font_name, SPOT_LABEL_FONT_SIZE)
            break
        except OSError:
            font = ImageFont.load_default(SPOT_LABEL_FONT_SIZE)

    for spot_id in range(1, 75):
        layout = get_spot_layout(spot_id)
        if layout is None:
            continue
        x, y, *_ = layout
        w, h = _spot_size(spot_id)
        text = str(spot_id)
        bbox = draw.textbbox((0, 0), text, font=font)
        text_width = bbox[2] - bbox[0]
        text_height = bbox[3] - bbox[1]
        text_x = x + (w - text_width) / 2
        text_y = y + (h - text_height) / 2 - 1

        # Контрастная обводка сохраняет читаемость номера и на машине, и на фоне.
        for offset_x, offset_y in ((-1, 0), (1, 0), (0, -1), (0, 1)):
            draw.text(
                (text_x + offset_x, text_y + offset_y),
                text,
                font=font,
                fill=(24, 28, 32, 255),
            )
        draw.text((text_x, text_y), text, font=font, fill=(255, 255, 255, 255))


def _spot_size(spot_id):
    if spot_id == 65:
        return SPOT_WIDTH, 129
    if 66 <= spot_id <= 68:
        return SPOT_WIDTH, 129
    if 69 <= spot_id < 74:
        return get_spot_layout(spot_id + 1)[0] - get_spot_layout(spot_id)[0], 83
    return (SPOT_WIDTH, 83) if spot_id == 74 else (SPOT_HEIGHT, SPOT_WIDTH)


def _spot_opening(spot_id):
    """Сторона, с которой машина заезжает в карман."""
    if spot_id == 65:
        return "bottom"
    if 1 <= spot_id <= 17 or 35 <= spot_id <= 51:
        return "right"
    if 18 <= spot_id <= 34 or 52 <= spot_id <= 68:
        return "left"
    return "bottom"


def _draw_spot_edges(draw, spot_id, x, y, w, h, color=(245, 245, 245, 190), width=2):
    """Рисует грани серии смежных мест один раз, без щелей и двойных швов."""
    if 65 <= spot_id <= 68:
        draw.line((x, y, x + w, y), fill=color, width=width)
        # draw.line((x, y, x, y + h), fill=color, width=width)
        draw.line((x + w, y, x + w, y + h), fill=color, width=width)
        if spot_id == 68:
            draw.line((x + w, y + h, x, y + h), fill=color, width=width)
        return

    if 69 <= spot_id <= 74:
        index = spot_id - 69
        # Верхний ряд открыт снизу; внутренние грани рисуются по одному разу.
        if index == 0:
            draw.line((x, y + h, x, y), fill=color, width=width)
        draw.line((x + w, y, x + w, y + h), fill=color, width=width)
        draw.line((x, y, x + w, y), fill=color, width=width)
        return

    # Вертикальные места объединены в колонны: горизонтальную общую грань
    # каждого соседнего места рисуем только со стороны нижнего места.
    if _spot_opening(spot_id) != "left":
        draw.line((x, y + h, x, y), fill=color, width=width)
    if _spot_opening(spot_id) != "right":
        draw.line((x + w, y, x + w, y + h), fill=color, width=width)
    draw.line((x, y, x + w, y), fill=color, width=width)
    if spot_id in (17, 34, 51, 64):
        draw.line((x + w, y + h, x, y + h), fill=color, width=width)


@lru_cache(maxsize=1)
def _traffic_cone():
    """Маленький спрайт с резиновым основанием и светоотражающей полосой."""
    cone = Image.new("RGBA", (24, 24))
    draw = ImageDraw.Draw(cone)
    draw.polygon([(3, 15), (16, 14), (23, 18), (23, 23), (7, 23)], fill=(12, 14, 20, 110))
    draw.rounded_rectangle((1, 14, 20, 22), radius=2, fill="#241f22")
    draw.rounded_rectangle((2, 14, 19, 20), radius=2, fill="#ed5413")
    draw.line((3, 20, 18, 20), fill="#ffab49")
    draw.polygon([(8, 2), (13, 2), (19, 18), (2, 18)], fill="#732514")
    draw.polygon([(9, 3), (12, 3), (17, 17), (4, 17)], fill="#ff620e")
    draw.polygon([(12, 4), (17, 17), (13, 17)], fill="#c2390d")
    draw.polygon([(7, 8), (14, 8), (15, 12), (6, 12)], fill="#fffdf3")
    draw.line((14, 8, 15, 12), fill="#b5c4d4")
    draw.line((9, 3, 12, 3), fill="#ffbc59")
    return cone


def draw_reservation_cones(overlay, spot_ids):
    for spot_id in spot_ids:
        x, y, *_ = get_spot_layout(spot_id)
        w, h = _spot_size(spot_id)
        # Оставляем середину места под номер, в том числе в верхнем ряду.
        if h > w:
            pos = x + w // 2 - 11, y + h - 24
        else:
            pos = x + (w - 24 if _spot_opening(spot_id) == "right" else 2), y + h // 2 - 12
        overlay.alpha_composite(_traffic_cone(), pos)


def _draw_parked_car(
        overlay,
        car_index,
        car_x,
        car_y,
        car_rotate,
        winter_strength,
        sun_alpha,
        frost_seed=None,
):
    car_image = get_car(car_index)

    scale = 0.8
    if scale != 1:
        new_size = (int(car_image.width * scale), int(car_image.height * scale))
        car_image = car_image.resize(new_size)
    car_image = car_image.rotate(car_rotate, expand=True)
    if winter_strength > 0:
        car_image = frost_car(car_image, winter_strength, seed=frost_seed)
    draw_parking_vehicle(overlay, car_image, (dx + car_x, dy + car_y), winter_strength, sun_alpha)


def draw_parking_vehicle(overlay, sprite, position, winter_strength, sun_alpha):
    """Свет падает сверху слева. Смещаем тень уже повёрнутого спрайта в координатах карты."""
    if sun_alpha > 0:
        sx, sy, blur = 5, 6, 2
        opacity = 0.75
    else:
        # Ночью и при рассеянном свете тень короче и мягче.
        sx, sy, blur = 3, 4, 4
        opacity = 0.55
    opacity *= 1 - 0.4 * winter_strength
    pad = 3 * blur
    alpha = ImageOps.expand(sprite.getchannel("A"), border=pad)
    alpha = alpha.filter(ImageFilter.GaussianBlur(blur))
    shadow = Image.new("RGBA", alpha.size, (3, 6, 12, 0))
    shadow.putalpha(alpha.point(lambda value: round(value * opacity)))
    x, y = position
    overlay.alpha_composite(shadow, (x + sx - pad, y + sy - pad))
    overlay.alpha_composite(sprite, position)


async def add_snowman(overlay, seed=None):
    # Рисуем снеговика
    index = random.Random(seed).randint(0, 5)
    box = SNOWMAN_BOXES[index]
    snowman = snowman_img.crop(box)
    scale = 0.8
    if scale != 1:
        new_size = (int(snowman.width * scale), int(snowman.height * scale))
        snowman = snowman.resize(new_size)

    snow_w, snow_h = snowman.size

    target_center_x, target_bottom_y = (130, 830)

    paste_x = int(target_center_x - snow_w / 2)
    paste_y = int(target_bottom_y - snow_h)

    # Вставляем с учётом альфа‑канала (третий аргумент — маска)
    overlay.paste(snowman, (paste_x, paste_y), snowman)

    return overlay


@lru_cache(maxsize=2)
def _headlight_mask(scale):
    """Два расходящихся пучка света. Машина в локальных координатах смотрит вверх."""
    y, x = np.mgrid[:160, :160]
    distance = 144 - y
    spread = 4 + 0.21 * np.maximum(distance, 0)
    falloff = np.clip(1 - distance / 140, 0, 1) ** 1.6
    intensity = np.zeros_like(x, dtype=float)
    for side in (-1, 1):
        offset = x - 80 - side * 15 * scale
        beam = np.exp(-0.5 * ((offset - side * distance * 0.08) / spread) ** 2)
        intensity += np.where(distance >= 0, 130 * beam * falloff, 0)
        # Яркая линза фары и короткий ореол у бампера.
        intensity += 165 * np.exp(-((offset / 4) ** 2 + (distance / 2) ** 2))
        intensity += 65 * np.exp(-(offset ** 2 + distance ** 2) / 75)
    return Image.fromarray(np.minimum(intensity, 255).astype(np.uint8))


@lru_cache(maxsize=144)
def _rotated_headlights(scale, angle):
    return _headlight_mask(scale).rotate(angle, expand=True, resample=Image.Resampling.BILINEAR)


def draw_headlights(canvas, pose, scale):
    """Свет направлен по капоту и при езде задним ходом. За пределами дороги его нет."""
    cx, cy, angle = pose
    angle = round(angle / 5) * 5 % 360
    mask = _rotated_headlights(scale, angle)
    # Линзы находятся на 64 пикселя ниже центра маски и у переднего края спрайта.
    offset = 64 + 44 * scale
    x = round(cx - math.sin(math.radians(angle)) * offset - mask.width / 2)
    y = round(cy - math.cos(math.radians(angle)) * offset - mask.height / 2)
    road = _road_surface_mask().crop((x, y, x + mask.width, y + mask.height))
    light = Image.new("RGBA", mask.size, (255, 244, 200, 0))
    light.putalpha(ImageChops.multiply(mask, road))
    canvas.alpha_composite(light, (x, y))


async def add_garbage_truck(
        frame_index,
        overlay,
        winter_strength=0,
        sun_alpha=0,
        frost_seed=None,
        frames=garbage_truck_frames,
        headlights=False,
):
    garbage_truck = get_car(GARBAGE_TRUCK_CAR_INDEX)
    frame = frames[frame_index % len(frames)]
    garbage_truck = garbage_truck.rotate(frame[2], expand=True)
    if winter_strength > 0:
        garbage_truck = frost_car(garbage_truck, winter_strength, seed=frost_seed)
    pos = (round(dx + frame[0] - garbage_truck.width / 2),
           round(dy + frame[1] - garbage_truck.height / 2))
    draw_parking_vehicle(overlay, garbage_truck, pos, winter_strength, sun_alpha)
    if headlights:
        draw_headlights(overlay, frame, 1.0)


def get_status(driver: Driver, reservations_data, spot: ParkingSpot, use_spot_status: bool):
    if use_spot_status and spot.status is not None:
        return str(spot.status) + ("_me" if driver is not None and spot.current_driver_id == driver.id else "")

    # Проверка резерваций для текущего места
    reservations = (reservations_data or {}).get(spot.id)
    if not reservations:
        return 'free_r'
    if driver is not None and any(res.driver == driver for res in reservations):
        return 'my_reserved'
    return 'reserved'


def create_diagonal_pattern(width, height, stripe_width=10, color1="red", color2="yellow"):
    """Создает изображение с диагональными полосами"""
    # Создаем временное изображение для паттерна
    pattern_size = max(width, height) * 2
    pattern = Image.new("RGBA", (pattern_size, pattern_size), color1)
    draw = ImageDraw.Draw(pattern)

    # Рисуем диагональные полосы
    for i in range(-pattern_size, pattern_size, stripe_width * 2):
        draw.line([(i, 0), (i + pattern_size, pattern_size)],
                  fill=color2, width=stripe_width)

    # Обрезаем до нужного размера
    return pattern.crop((width / 2, height / 2, width + width / 2, height + height / 2))


async def main() -> None:
    img = await generate_parking_map([], None, None, frame_index=12, is_test=True)
    img.save("c:\\\\Temp\\temp.png")


if __name__ == "__main__":
    asyncio.run(main())
