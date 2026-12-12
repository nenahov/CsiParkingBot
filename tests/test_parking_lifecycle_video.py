import tempfile
import unittest
from datetime import date
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from PIL import Image

from scripts.parking_lifecycle_video import (
    LightningSchedule, ParkingLifecycleVideoPreview, ParkingVideoFrame,
)
from services.weather_service import WeatherService
from utils import map_generator as maps
from utils.map_generator import ParkingWeatherRenderer, ParkingCarSelection, get_spot_layout


class ParkingLifecycleTests(unittest.TestCase):
    def test_default_vehicles_and_complete_phase_order(self):
        full = ParkingLifecycleVideoPreview()
        self.assertEqual(len(full.parking_cars), 0)
        self.assertEqual(len(full.queue_cars), 0)
        actual = ParkingLifecycleVideoPreview(car_selection=ParkingCarSelection(((1, 9), (28, 15)), (42,)))
        self.assertEqual([(car.key, car.car_index) for car in actual.parking_cars], [("spot-1", 9), ("spot-28", 15)])
        self.assertEqual([car.car_index for car in actual.queue_cars], [42])

        preview = ParkingLifecycleVideoPreview(
            spot_ids=(1, 18, 35, 52, 65, 66, 67, 68, 69, 74),
            queue_count=3, fps=4, speed=1600, pause_seconds=0,
        )
        states = list(preview.iter_frames())
        phases = list(dict.fromkeys(frame.phase for frame in states))
        self.assertEqual(phases, [
            "empty", "parking_arrivals", "queue_arrivals", "garbage_truck",
            "queue_departures", "parking_departures", "empty_end",
        ])
        self.assertEqual(states[0].parked, ())
        self.assertEqual(states[-1].parked, ())
        for state in states:
            keys = {car.key for car in state.parked}
            self.assertEqual(len(keys), len(state.parked))
            for car, pose in state.moving:
                self.assertNotIn(car.key, keys)
            if state.phase == "garbage_truck":
                self.assertEqual(len(keys), 13)
            if state.phase == "queue_departures":
                self.assertTrue({car.key for car in preview.parking_cars} <= keys)
            if state.phase == "parking_departures":
                self.assertFalse(any(key.startswith("queue-") for key in keys))

    def test_truck_passes_bins_reverses_waits_and_drives_on(self):
        for fps in (10, 20, 60):
            with self.subTest(fps=fps):
                preview = ParkingLifecycleVideoPreview(spot_ids=(), fps=fps, speed=700)
                poses = preview.truck.poses
                stop = poses.index((642, 298, 180))
                passed = poses.index((642, 365, 180))
                self.assertLess(passed, stop - 1)
                for first, second in zip(poses[passed:stop], poses[passed + 1:stop + 1]):
                    self.assertEqual((second[0], second[2]), (642, 180))
                    self.assertLess(second[1], first[1])
                departure = stop + 2 * fps
                self.assertEqual(poses[stop:departure], (poses[stop],) * (2 * fps))
                self.assertGreater(poses[departure][1], poses[stop][1])
                self.assertEqual(poses[departure][2], 180)
                self.assertEqual(poses[-1][:2], (1000, 1425))

    def test_arrival_and_departure_meet_parked_position_without_teleporting(self):
        preview = ParkingLifecycleVideoPreview(spot_ids=(1, 18, 35, 52, 65, 66, 69), queue_count=2)
        for car in (*preview.parking_cars, *preview.queue_cars):
            departure = list(preview._departure_poses(car))
            self.assertEqual(car.poses[0][:2], (1000, 1425))
            self.assertEqual(departure[0], car.poses[-1])
            self.assertEqual(departure[-1][:2], (1000, 1425))
            for left, right in zip(car.poses, car.poses[1:]):
                self.assertLessEqual(((left[0] - right[0]) ** 2 + (left[1] - right[1]) ** 2) ** .5,
                                     preview.speed / preview.fps + 2)

    def test_reverse_parking_keeps_front_toward_road(self):
        import math
        preview = ParkingLifecycleVideoPreview(spot_ids=(1, 18, 35, 52, 65, 66, 67, 68, 69, 74), queue_count=3)
        for car in (*preview.parking_cars, *preview.queue_cars):
            expected = get_spot_layout(int(car.key.split("-")[1]))[-1] if car.key.startswith("spot-") else 0
            self.assertAlmostEqual(car.poses[-1][2], expected)
            self.assertAlmostEqual(car.exit_poses[0][2], expected)
            # После разворота движение направлено назад относительно капота.
            for first, second in zip(car.poses[car.backing_start:], car.poses[car.backing_start + 1:]):
                angle = math.radians(second[2])
                dot = ((second[0] - first[0]) * -math.sin(angle) +
                       (second[1] - first[1]) * -math.cos(angle))
                self.assertLessEqual(dot, 0.1)

    def test_arrivals_overlap_and_keep_launch_interval(self):
        preview = ParkingLifecycleVideoPreview(spot_ids=(1, 7, 18), queue_count=2, fps=10, speed=700)
        first_seen = {}
        peak = 0
        for index, state in enumerate(preview.iter_frames()):
            if state.phase != "parking_arrivals":
                continue
            peak = max(peak, len(state.moving))
            for car, pose in state.moving:
                first_seen.setdefault(car.key, index)
        times = list(first_seen.values())
        self.assertGreater(peak, 1)
        self.assertEqual([right - left for left, right in zip(times, times[1:])],
                         [round(preview.fps * preview.launch_interval)] * 2)

    def test_dense_traffic_finishes_without_blocking_entrance_or_parking_manoeuvres(self):
        preview = ParkingLifecycleVideoPreview(spot_ids=range(1, 75), queue_count=13,
                                               fps=10, speed=700)
        maximum = 0
        for state in preview.iter_frames():
            maximum = max(maximum, len(state.moving))
        self.assertEqual(state.phase, "empty_end")
        self.assertEqual(state.parked, ())
        self.assertGreater(maximum, 1)

    def test_lightning_cooldown_even_with_forced_thunderstorm(self):
        for fps in (10, 20, 60):
            schedule = LightningSchedule(fps, chance=1.0, seed=3)
            flashes = [frame for frame in range(fps * 20) if schedule.flash(frame)]
            self.assertGreater(len(flashes), 1)
            self.assertGreaterEqual(flashes[0], fps * 2)
            self.assertTrue(all(b - a >= fps * 4 for a, b in zip(flashes, flashes[1:])))
        disabled = LightningSchedule(20, chance=0, seed=3)
        self.assertFalse(any(disabled.flash(frame) for frame in range(500)))

    def test_invalid_inputs(self):
        for kwargs in ({"fps": 0}, {"speed": 0}, {"speed": float("inf")},
                       {"queue_count": 14}, {"spot_ids": [1, 1]}, {"spot_ids": [75]},
                       {"pause_seconds": -1}, {"time_of_day": "invalid"}, {"width": 1}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                ParkingLifecycleVideoPreview(**kwargs)


class ParkingLifecycleRenderingTests(unittest.IsolatedAsyncioTestCase):
    async def test_evening_forecast_changes_both_video_background_and_temperature(self):
        forecasts = [
            {"dt_txt": "2026-12-13 00:00:00", "main": {"temp": 4}, "weather": [{"icon": "01n"}]},
            {"dt_txt": "2026-12-13 12:00:00", "main": {"temp": -3}, "weather": [{"icon": "01d"}]},
        ]
        with (
            tempfile.TemporaryDirectory() as output_dir,
            patch("services.weather_service.requests.get") as request,
            patch.object(maps, "get_map_background", wraps=maps.get_map_background) as background,
            patch.object(maps, "_draw_temperature", wraps=maps._draw_temperature) as temperature,
            patch("scripts.parking_lifecycle_video.FFMPEG_VideoWriter"),
        ):
            request.return_value.json.return_value = {"list": forecasts}
            preview = ParkingLifecycleVideoPreview(
                Path(output_dir) / "preview.mp4", car_selection=ParkingCarSelection(),
                day=date(2026, 12, 13), time_of_day="night",
            )
            with patch.object(preview, "iter_frames", return_value=[ParkingVideoFrame("empty", ())]):
                await preview.create_mp4()
        request.assert_called_once()
        self.assertEqual(background.call_args.args[0].strip(), "-3°")
        self.assertEqual(temperature.call_args.args[1].strip(), "-3°")
        self.assertGreater(preview._winter, 0)

    async def test_late_evening_uses_first_available_forecast_if_today_is_over(self):
        with patch("services.weather_service.requests.get") as request:
            request.return_value.json.return_value = {"list": [
                {"dt_txt": "2026-12-13 00:00:00", "main": {"temp": -3}, "weather": [{"icon": "13n"}]},
                {"dt_txt": "2026-12-13 12:00:00", "main": {"temp": 4}, "weather": [{"icon": "01d"}]},
            ]}
            temp, weather, _ = await WeatherService().get_weather_string(date(2026, 12, 12))
        request.assert_called_once()
        self.assertEqual(temp.strip(), "-3°")
        self.assertGreater(weather["snow_count"], 0)

    async def test_cancelled_render_stops_before_writing_and_closes_encoder(self):
        cancel_event = Event()
        cancel_event.set()
        preview = ParkingLifecycleVideoPreview(
            spot_ids=(), queue_count=0, cancel_event=cancel_event,
            weather_override=("+8°", {}, "ясно"),
        )
        with (
            patch("scripts.parking_lifecycle_video.generate_parking_map", new_callable=AsyncMock,
                  return_value=Image.new("RGBA", (6, 4))),
            patch("scripts.parking_lifecycle_video.ParkingWeatherRenderer.create", new_callable=AsyncMock),
            patch("scripts.parking_lifecycle_video.FFMPEG_VideoWriter") as writer,
            self.assertRaises(InterruptedError),
        ):
            await preview.create_mp4()
        writer.return_value.__enter__.return_value.write_frame.assert_not_called()
        writer.return_value.__exit__.assert_called_once()

    async def test_weather_changes_between_frames_without_rebuilding_clouds(self):
        scene = Image.new("RGBA", (160, 240), (30, 40, 50, 255))
        before = scene.tobytes()
        with patch("utils.map_generator.get_clouds_layer",
                   return_value=Image.new("RGBA", scene.size)) as clouds:
            renderer = await ParkingWeatherRenderer.create(
                scene.size, "-8°", {"snow_count": 20, "num_clouds": 1}, "снег", "night",
            )
            first = renderer.render(scene, 0)
            repeated = renderer.render(scene, 0)
            next_frame = renderer.render(scene, 1)
        clouds.assert_called_once()
        self.assertEqual(first.tobytes(), repeated.tobytes())
        self.assertNotEqual(first.tobytes(), next_frame.tobytes())
        self.assertEqual(scene.tobytes(), before)

    async def test_rain_renderer_respects_lightning_schedule_override(self):
        scene = Image.new("RGBA", (100, 160), (30, 40, 50, 255))
        renderer = await ParkingWeatherRenderer.create(
            scene.size, "+8°", {"rain_drop_count": 10, "lightning_chance": 1}, "гроза", "day",
        )
        with patch("utils.weather_generator.make_lightning_layer",
                   return_value=Image.new("RGBA", scene.size)) as lightning:
            renderer.render(scene, 0, lightning_chance=0)
            lightning.assert_not_called()
            renderer.render(scene, 1, lightning_chance=1)
            lightning.assert_called_once()
            renderer.render(scene, 2, lightning_chance=0)
            lightning.assert_called_once()

    async def test_weather_fetched_once_and_rendered_on_every_frame(self):
        with tempfile.TemporaryDirectory() as output_dir:
            preview = ParkingLifecycleVideoPreview(
                Path(output_dir) / "preview.mp4", fps=2, speed=5000,
                car_selection=ParkingCarSelection(((1, 9),), (42,), (4, 74)),
                pause_seconds=0, day=date(2026, 12, 12),
            )
            rendered_indices = []
            lightning_chances = []

            def weather_frame(scene, index, lightning_chance):
                rendered_indices.append(index)
                lightning_chances.append(lightning_chance)
                scene.putpixel((0, 0), (index % 256, 20, 30, 255))
                return scene

            renderer = SimpleNamespace(render=weather_frame)
            with (
                patch("scripts.parking_lifecycle_video.WeatherService") as service,
                patch("scripts.parking_lifecycle_video._map_time_of_day", return_value="night") as lighting,
                patch("scripts.parking_lifecycle_video.generate_parking_map", new_callable=AsyncMock,
                      return_value=Image.new("RGBA", (5, 4), (0, 0, 0, 255))) as base,
                patch("scripts.parking_lifecycle_video.ParkingWeatherRenderer.create",
                      new_callable=AsyncMock, return_value=renderer),
                patch.object(preview, "_draw_vehicle"),
                patch("scripts.parking_lifecycle_video.draw_headlights") as lights,
                patch("scripts.parking_lifecycle_video.draw_reservation_cones") as cones,
                patch("scripts.parking_lifecycle_video.FFMPEG_VideoWriter") as writer,
            ):
                service.return_value.get_weather_string = AsyncMock(
                    return_value=("+8°", {"rain_drop_count": 400, "lightning_chance": 1}, "гроза"))
                result = await preview.create_mp4()
            self.assertEqual(result, preview.output_path)
            service.return_value.get_weather_string.assert_awaited_once_with(date(2026, 12, 12))
            lighting.assert_called_once()
            base.assert_awaited_once()
            cones.assert_called_once_with(base.return_value, (4, 74))
            expected_lights = [(pose, car.scale) for state in preview.iter_frames() for car, pose in state.moving]
            self.assertEqual([call.args[1:] for call in lights.call_args_list], expected_lights)
            self.assertFalse(base.call_args.kwargs["random_cars"])
            self.assertFalse(base.call_args.kwargs["render_weather"])
            self.assertEqual(base.call_args.kwargs["time_of_day"], "night")
            self.assertEqual(rendered_indices, list(range(preview.frame_count)))
            writes = writer.return_value.__enter__.return_value.write_frame.call_args_list
            self.assertEqual(len(writes), preview.frame_count)
            self.assertEqual(writer.call_args.args[1], (6, 4))
            self.assertTrue(all(call.args[0].shape == (4, 6, 3) for call in writes))
            self.assertEqual([int(call.args[0][0, 0, 0]) for call in writes],
                             [index % 256 for index in rendered_indices])
            flash_frames = [i for i, chance in enumerate(lightning_chances) if chance]
            self.assertTrue(all(b - a >= 8 for a, b in zip(flash_frames, flash_frames[1:])))


if __name__ == "__main__":
    unittest.main()
