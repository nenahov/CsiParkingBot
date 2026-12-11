import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from PIL import Image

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
                        self.assertEqual(result.tobytes(), source.convert("RGBA").tobytes())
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

    async def test_winter_render_preserves_prepainted_snow(self):
        with (
            patch.object(maps, "_random_car_spots", return_value=[]),
            patch.object(maps, "make_snow_cover_layer", wraps=make_snow_cover_layer) as cover,
        ):
            result = await maps.generate_parking_map(
                [], None, None, weather_override=("-12°", {}, "winter"), time_of_day="night",
            )
        self.assertTrue(cover.call_args.kwargs["precovered"])
        self.assertIs(cover.call_args.args[0], maps.get_map_background("-12°", {}, "night"))
        self.assertEqual(result.size, (941, 1672))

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
