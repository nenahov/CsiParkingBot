import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from PIL import Image, ImageChops

from utils import map_generator as maps
from utils.weather_generator import generate_weather_samples, make_snow_cover_layer


class MapBackgroundTests(unittest.TestCase):
    def test_day_boundaries_use_moscow_time(self):
        for hour, minute, expected in (
                (0, 0, "night"), (8, 59, "night"), (9, 0, "day"),
                (17, 59, "day"), (18, 0, "night"), (23, 59, "night"),
        ):
            with self.subTest(hour=hour, minute=minute):
                now = datetime(2026, 12, 12, hour, minute, tzinfo=maps.MAP_TIMEZONE)
                self.assertEqual(maps._map_time_of_day(now), expected)
        self.assertEqual(maps._map_time_of_day(
            datetime(2026, 12, 12, 6, tzinfo=timezone.utc)), "day")
        self.assertEqual(maps._map_time_of_day(
            datetime(2026, 12, 12, 15, tzinfo=timezone.utc)), "night")

    def test_weather_and_lighting_choose_matching_assets(self):
        cases = (
            ("+12°", {}, "clear"),
            ("", {}, "clear"),
            ("+12°", {"fog": True}, "clear"),
            ("+12°", {"rain_drop_count": 400}, "rain"),
            ("-4°", {"rain_drop_count": 400}, "winter"),
            ("-12°", {"sun_alpha": 120}, "winter"),
            ("+1°", {"snow_count": 500, "rain_drop_count": 400}, "winter"),
        )
        for temp, weather, condition in cases:
            for lighting in ("day", "night"):
                with self.subTest(temp=temp, weather=weather, lighting=lighting):
                    result = maps.get_map_background(temp, weather, lighting)
                    filename = maps.MAP_BACKGROUND_FILES[condition, lighting]
                    with Image.open(Path("pics") / filename) as source:
                        change = ImageChops.difference(result.convert("RGB"), source.convert("RGB"))
                        # Разрешаем только продолжение дороги через старый бордюр.
                        self.assertIsNotNone(change.crop((798, 1400, 806, 1455)).getbbox())
                        change.paste(0, (750, 1390, 895, 1459))
                        self.assertIsNone(change.getbbox())
                    self.assertEqual(result.size, maps.parking_img.size)
        with patch.object(maps, "_map_time_of_day", return_value="night"):
            self.assertIs(maps.get_map_background("+12°", {}),
                          maps.get_map_background("+12°", {}, "night"))
        with self.assertRaises(ValueError):
            maps.get_map_background("+12°", {}, "invalid")

    def test_snow_on_background_keeps_its_lighting_and_only_adds_ruts(self):
        base = Image.new("RGBA", (100, 100), (100, 110, 150, 255))
        layer = make_snow_cover_layer(
            base, surface_mask=Image.new("L", base.size, 255),
            lanes=(((0, 50), (100, 50)),), seed=1, precovered=True,
        )
        self.assertEqual(layer.getpixel((50, 10))[3], 0)
        self.assertGreater(layer.getpixel((50, 37))[3], 0)
        result = Image.alpha_composite(base, layer)
        self.assertEqual(result.getpixel((50, 10)), base.getpixel((50, 10)))
        self.assertLess(result.getpixel((50, 37))[2], base.getpixel((50, 37))[2])

    def test_headlights_turn_with_the_car_and_do_not_light_rooftops(self):
        for angle, front, back in (
                (0, (328, 520), (328, 680)), (90, (260, 588), (420, 588)),
                (180, (328, 680), (328, 520)), (270, (420, 588), (260, 588)),
        ):
            layer = Image.new("RGBA", maps.parking_img.size)
            maps.draw_headlights(layer, (340, 600, angle), 0.8)
            self.assertGreater(layer.getpixel(front)[3], 40)
            self.assertEqual(layer.getpixel(back)[3], 0)
        layer = Image.new("RGBA", maps.parking_img.size)
        maps.draw_headlights(layer, (340, 1050, 180), 1.0)
        self.assertGreater(layer.getpixel((355, 1110))[3], 0)
        self.assertEqual(layer.getpixel((355, 1180))[3], 0)

    def test_vehicle_shadow_falls_down_right_regardless_of_heading(self):
        for angle in (0, 45, 90, 180, 270):
            sprite = Image.new("RGBA", (40, 80), "white").rotate(angle, expand=True)
            for winter, sun in ((0, 120), (1, 120), (0, 0), (1, 0)):
                with self.subTest(angle=angle, winter=winter, sun=sun):
                    layer = Image.new("RGBA", (140, 140))
                    x = (layer.width - sprite.width) // 2
                    y = (layer.height - sprite.height) // 2
                    maps.draw_parking_vehicle(layer, sprite, (x, y), winter, sun)
                    alpha = layer.getchannel("A")
                    left, top, right, bottom = alpha.getbbox()
                    self.assertGreater(left + right, layer.width)
                    self.assertGreater(top + bottom, layer.height)
                    self.assertEqual(layer.getpixel((70, 70)), (255, 255, 255, 255))


class MapBackgroundRenderingTests(unittest.IsolatedAsyncioTestCase):
    async def test_night_render_uses_selected_background_without_sun_or_mutating_cache(self):
        base = maps.get_map_background("+12°", {}, "night")
        before = base.tobytes()
        with (
            patch.object(maps, "_random_car_spots", return_value=[]),
            patch.object(maps, "make_sun_glare_layer") as glare,
            patch.object(maps, "make_sun_warmth_layer") as warmth,
            patch.object(maps, "_draw_temperature") as temperature,
        ):
            result = await maps.generate_parking_map(
                [], None, None,
                weather_override=("+12°", {"icon": "☀", "sun_alpha": 120}, "clear"),
                time_of_day="night",
            )
        self.assertEqual(result.getpixel((0, 0)), base.getpixel((0, 0)))
        self.assertEqual(before, base.tobytes())
        glare.assert_not_called()
        warmth.assert_not_called()
        self.assertEqual(temperature.call_args.args[2], "🌙")

    async def test_winter_render_only_builds_tracks_once_and_skips_snow_masks(self):
        maps._winter_ruts.cache_clear()
        with (
            patch.object(maps, "_random_car_spots", return_value=[]),
            patch.object(maps, "make_snow_cover_layer", wraps=make_snow_cover_layer) as cover,
            patch("utils.weather_generator._snow_cover_parts") as full_cover,
        ):
            for lighting in ("night", "day"):
                result = await maps.generate_parking_map(
                    [], None, None, weather_override=("-12°", {}, "winter"), time_of_day=lighting,
                )
        full_cover.assert_not_called()
        cover.assert_called_once()
        self.assertTrue(cover.call_args.kwargs["precovered"])
        self.assertEqual(result.size, (941, 1672))

    async def test_sun_and_clouds_keep_the_map_visible(self):
        base = maps.get_map_background("+12°", {}, "day")
        sunny = await maps.generate_parking_map(
            [], {}, None, weather_override=("+12°", {"sun_alpha": 120}, "clear"),
            time_of_day="day", random_cars=False,
        )
        upper = (140, 300)
        lower = (140, 1420)
        brightness = sunny.getpixel(upper)[0] - base.getpixel(upper)[0]
        self.assertLess(brightness, 40)
        self.assertGreater(brightness, sunny.getpixel(lower)[0] - base.getpixel(lower)[0])
        for lighting in ("day", "night"):
            renderer = await maps.ParkingWeatherRenderer.create(
                base.size, "+6°", {"num_clouds": 36, "rain_drop_count": 1000}, "storm", lighting,
            )
            peak = renderer.below_precipitation.getchannel("A").getextrema()[1]
            self.assertGreater(peak, 0)
            self.assertLess(peak, 60)

    async def test_samples_randomize_lighting_for_each_image(self):
        generated = AsyncMock(return_value=Image.new("RGBA", (10, 10)))
        with (
            tempfile.TemporaryDirectory() as output_dir,
            patch.object(maps, "generate_parking_map", generated),
            patch("utils.weather_generator.random.choice", side_effect=["day", "night"] * 7) as choice,
            patch("builtins.print"),
        ):
            await generate_weather_samples(output_dir)
            files = list(Path(output_dir).glob("weather_*.png"))
            self.assertEqual(len(files), 13)
        modes = [call.kwargs["time_of_day"] for call in generated.await_args_list]
        self.assertEqual(modes, (["day", "night"] * 7)[:13])
        self.assertEqual(choice.call_count, 13)


if __name__ == "__main__":
    unittest.main()
