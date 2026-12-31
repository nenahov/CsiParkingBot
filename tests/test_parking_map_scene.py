import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from PIL import Image, ImageChops

from models.parking_spot import SpotStatus
from services.parking_map_scene import load_parking_car_selection
from utils import map_generator as maps


def scene_data():
    spots = [
        SimpleNamespace(id=1, status=SpotStatus.OCCUPIED, current_driver_id=5,
                        current_driver=SimpleNamespace(attributes={"car_index": 14})),
        SimpleNamespace(id=2, status=SpotStatus.FREE, current_driver_id=None, current_driver=None),
        SimpleNamespace(id=3, status=SpotStatus.OCCUPIED_WITHOUT_DEMAND, current_driver_id=66,
                        current_driver=SimpleNamespace(attributes={})),
    ]
    queue = [SimpleNamespace(driver=SimpleNamespace(id=11, attributes={"car_index": 42})),
             SimpleNamespace(driver=SimpleNamespace(id=67, attributes=None))]
    return spots, queue


class ParkingMapSceneTests(unittest.IsolatedAsyncioTestCase):
    async def test_video_snapshot_and_map_draw_exactly_the_same_cars(self):
        spots, queue = scene_data()
        day = date(2026, 12, 12)
        driver = SimpleNamespace(id=12)
        spots.extend(SimpleNamespace(id=i, status=None, current_driver_id=None) for i in (4, 18, 74))
        # У 1 и 3 уже стоят машины, место 2 водитель освободил, 18 без брони.
        reservations = {i: [SimpleNamespace(driver=driver)] for i in (1, 2, 3, 4)}
        reservations[74] = [SimpleNamespace(driver=SimpleNamespace(id=13))]
        session = AsyncMock()
        with (
            patch("services.parking_map_scene.ParkingService") as parking,
            patch("services.parking_map_scene.QueueService") as waiting,
            patch.object(maps, "_random_car_spots", return_value=[7, 19]),
        ):
            parking.return_value.get_spots_with_reservations = AsyncMock(return_value=(spots, reservations))
            waiting.return_value.get_all = AsyncMock(return_value=queue)
            snapshot = await load_parking_car_selection(session, day)
            parking.return_value.get_spots_with_reservations.assert_awaited_once_with(day)
            self.assertEqual(snapshot, maps.select_map_cars(spots, queue, reservations_data=reservations))
            self.assertEqual(snapshot.reserved_spot_ids, (4, 74))
            self.assertEqual(snapshot.parking[:2], ((1, 14), (3, 6)))
            self.assertEqual(snapshot.queue, (42, 7))
            with (
                patch.object(maps, "_draw_parked_car") as draw,
                patch.object(maps, "draw_reservation_cones") as cones,
            ):
                await maps.generate_parking_map(
                    spots, reservations, driver, queue_entries=queue,
                    weather_override=("+8°", {}, "ясно"), time_of_day="day",
                )
            self.assertEqual(cones.call_args.args[1], snapshot.reserved_spot_ids)
            expected = []
            for spot, car_index in snapshot.parking:
                _, _, x, y, angle = maps.get_spot_layout(spot)
                expected.append((car_index, x, y, angle))
            expected.extend(maps._queue_cars(queue))
            self.assertEqual([call.args[1:5] for call in draw.call_args_list], expected)
        self.assertEqual(session.refresh.await_count, 2)

    def test_cones_stay_inside_bays_and_leave_numbers_readable(self):
        labels = Image.new("RGBA", maps.parking_img.size)
        maps._draw_spot_labels(labels)
        cones = Image.new("RGBA", labels.size)
        maps.draw_reservation_cones(cones, range(1, 75))
        for spot_id in range(1, 75):
            x, y, *_ = maps.get_spot_layout(spot_id)
            w, h = maps._spot_size(spot_id)
            self.assertIsNotNone(cones.crop((x, y, x + w, y + h)).getbbox(), spot_id)
        overlap = ImageChops.multiply(labels.getchannel("A"), cones.getchannel("A"))
        self.assertIsNone(overlap.getbbox())

    def test_empty_parking_still_gets_one_to_three_decorative_cars_if_space_allows(self):
        spots = [SimpleNamespace(id=i, status=None, current_driver_id=None) for i in range(1, 75)]
        for count in range(75):
            with self.subTest(database_spots=count):
                parking = maps.select_map_cars(spots[:count]).parking
                available = 74 - count
                self.assertGreaterEqual(len(parking), min(1, available))
                self.assertLessEqual(len(parking), min(3, available))
                self.assertTrue(all(spot_id > count for spot_id, _ in parking))
        self.assertEqual(maps.select_map_cars([], random_cars=False).parking, ())

    def test_decorative_selection_is_stable_and_excludes_database_spots(self):
        spots, queue = scene_data()
        first = maps.select_map_cars(spots, queue)
        second = maps.select_map_cars(list(reversed(spots)), queue)
        self.assertEqual(first, second)
        self.assertNotIn(2, [spot for spot, _ in first.parking])
        self.assertEqual(len({spot for spot, _ in first.parking}), len(first.parking))
        self.assertLessEqual(len(first.queue), maps.QUEUE_SPOT_COUNT)


if __name__ == "__main__":
    unittest.main()
