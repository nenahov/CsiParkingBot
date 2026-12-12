import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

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
        session = AsyncMock()
        with (
            patch("services.parking_map_scene.ParkingService") as parking,
            patch("services.parking_map_scene.QueueService") as waiting,
            patch.object(maps, "_random_car_spots", return_value=[7, 19]),
        ):
            parking.return_value.get_all_spots = AsyncMock(return_value=spots)
            waiting.return_value.get_all = AsyncMock(return_value=queue)
            snapshot = await load_parking_car_selection(session)
            self.assertEqual(snapshot, maps.select_map_cars(spots, queue))
            self.assertEqual(snapshot.parking[:2], ((1, 14), (3, 6)))
            self.assertEqual(snapshot.queue, (42, 7))
            with patch.object(maps, "_draw_parked_car") as draw:
                await maps.generate_parking_map(
                    spots, {}, None, queue_entries=queue,
                    weather_override=("+8°", {}, "ясно"), time_of_day="day",
                )
            expected = []
            for spot, car_index in snapshot.parking:
                _, _, x, y, angle = maps.get_spot_layout(spot)
                expected.append((car_index, x, y, angle))
            expected.extend(maps._queue_cars(queue))
            self.assertEqual([call.args[1:5] for call in draw.call_args_list], expected)
        self.assertEqual(session.refresh.await_count, 2)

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
