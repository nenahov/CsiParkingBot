import logging
import os
from datetime import date, timedelta

import requests
from aiogram.utils.formatting import Bold, Italic, Code

logger = logging.getLogger(__name__)

API_KEY = os.getenv("OPENWEATHERMAP_API_KEY")
CITY = "Saint Petersburg,RU"
BASE_URL = "https://api.openweathermap.org/data/2.5/forecast"
params = {
    "q": CITY,
    "appid": API_KEY,
    "units": "metric",
    "lang": "ru"
}
weather_map = {
    "01": {"icon": "☀", "sun_alpha": 120},
    "02": {
        "icon": "⛅️", "sun_alpha": 110, "num_clouds": 5,
        "cloud_size_range": (150, 250),
        "cloud_color": (255, 255, 255),
        "shadow_color": (195, 205, 220),
    },
    "03": {
        "icon": "⛅️", "sun_alpha": 100, "num_clouds": 10,
        "cloud_size_range": (100, 230),
        "cloud_color": (248, 250, 255),
        "shadow_color": (178, 190, 210),
    },
    "04": {
        "icon": "🌥️", "sun_alpha": 80, "num_clouds": 16,
        "cloud_size_range": (170, 300),
        "cloud_color": (232, 238, 247),
        "shadow_color": (155, 170, 194),
    },
    "09": {
        "icon": "🌦️", "sun_alpha": 70, "rain_drop_count": 400,
        "lightning_chance": 0.02,
        "num_clouds": 20, "cloud_size_range": (130, 260),
        "cloud_color": (218, 228, 241),
        "shadow_color": (125, 145, 174),
    },
    "10": {
        "icon": "🌧️", "rain_drop_count": 600, "lightning_chance": 0.02,
        "num_clouds": 26,
        "cloud_size_range": (160, 300),
        "cloud_color": (190, 207, 226),
        "shadow_color": (94, 116, 148),
    },
    "11": {
        "icon": "⛈️", "rain_drop_count": 1000, "lightning_chance": 0.21,
        "num_clouds": 36,
        "cloud_size_range": (190, 340),
        "cloud_color": (158, 175, 202),
        "shadow_color": (65, 82, 112),
    },
    "13": {
        "icon": "🌨️", "num_clouds": 8, "snow_count": 500,
        "cloud_size_range": (120, 240),
        "cloud_color": (230, 242, 255),
        "shadow_color": (170, 190, 220),
    },
    "50": {"icon": "🌫️", "fog": True}
}


class WeatherService:
    def __init__(self):
        pass

    async def get_weather_test(self, day: date) -> (str, dict, str):
        return "-25°", {"icon": "🌨️", "rain_drop_count": 600, "num_clouds": 20, "snow_count": 500}, "тест"

    async def get_weather_string(self, day: date) -> tuple[str, dict, str]:
        day = day or date.today()
        try:
            response = requests.get(BASE_URL, params=params, timeout=10)
            response.raise_for_status()
            forecasts = response.json()["list"]
            matching = [item for item in forecasts if item["dt_txt"][:10] == day.isoformat()]
            if matching:
                # Для карты и ролика выбираем полдень или первый доступный час.
                forecast = next((item for item in matching if item["dt_txt"][11:16] == "12:00"), matching[0])
            elif forecasts and forecasts[0]["dt_txt"][:10] == (day + timedelta(days=1)).isoformat():
                # Поздно вечером прогноз может начинаться уже со следующих суток.
                forecast = forecasts[0]
            else:
                logger.warning("В ответе сервиса погоды нет прогноза на %s", day)
                return "", {}, ""

            temp = f"{int(forecast['main']['temp']):+3d}°"
            conditions = forecast["weather"][0]
            weather = weather_map.get(conditions["icon"][:2], {})
            logger.info("Погода парковки на %s, прогноз %s, температура %s", day, forecast["dt_txt"], temp)
            return temp, weather, conditions.get("description", "")
        except (requests.RequestException, ValueError, TypeError, KeyError, IndexError) as error:
            # В URL запроса есть ключ сервиса, поэтому не логируем текст исключения.
            logger.warning("Не удалось получить погоду на %s (%s)", day, type(error).__name__)
            return "", dict(), ""

    async def get_weather_content(self, day: date):
        is_ok = False
        content = Bold(f"Погода на {day.strftime('%a %d.%m.%Y')}:")
        try:
            response = requests.get(BASE_URL, params=params)
            data = response.json()
            logger.debug(f"{data}")
            day_request = day.strftime("%Y-%m-%d")

            for forecast in data["list"]:
                date = forecast["dt_txt"].split()[0]
                if date == day_request:
                    is_ok = True
                    time = forecast["dt_txt"].split()[1][:5]
                    temp = f"{int(forecast["main"]["temp"]):+3d}"
                    desc = forecast["weather"][0]["description"]
                    icon = forecast["weather"][0]["icon"][:2]
                    content += Code(f"\n{time} {temp}°C {weather_map.get(icon, dict()).get("icon", '')} {desc}")
        except:
            pass
        if not is_ok:
            content += Italic("\nСервис погоды временно недоступен 🤷")
        return content

    async def get_weekly_weather_content(self):
        is_ok = False
        content = Bold("Погода на неделю:\n\n")
        try:
            response = requests.get(BASE_URL, params=params)
            data = response.json()
            logger.debug(f"Weekly data: {data}")

            # Группируем прогнозы по датам
            forecast_by_date = {}
            for forecast in data["list"]:
                day_str = forecast["dt_txt"].split()[0]
                if day_str not in forecast_by_date:
                    forecast_by_date[day_str] = []
                forecast_by_date[day_str].append(forecast)

            # Обрабатываем дни в хронологическом порядке
            for day_str in sorted(forecast_by_date.keys()):
                # Преобразование строки в объект date для форматирования заголовка
                current_day = date.fromisoformat(day_str)
                day_header = Bold(f"Погода на {current_day.strftime('%a %d.%m.%Y')}:")
                day_content = day_header

                for forecast in forecast_by_date[day_str]:
                    time_str = forecast["dt_txt"].split()[1][:5]
                    temp = f"{int(forecast["main"]["temp"]):+3d}"
                    desc = forecast["weather"][0]["description"]
                    icon = forecast["weather"][0]["icon"][:2]
                    day_content += Code(f"\n{time_str} {temp}°C {weather_map.get(icon, dict()).get("icon", '')} {desc}")
                    is_ok = True

                content += day_content + "\n\n"
        except:
            pass

        # Если сервис не вернул прогнозы - уведомляем пользователя
        if not is_ok:
            content = Italic("Сервис погоды временно недоступен 🤷")
        return content
