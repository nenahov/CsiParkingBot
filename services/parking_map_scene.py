"""Снимок машин карты без передачи ORM-объектов в поток генерации видео."""

from services.parking_service import ParkingService
from services.queue_service import QueueService
from utils.map_generator import select_map_cars


async def load_parking_car_selection(session, day):
    spots, reservations = await ParkingService(session).get_spots_with_reservations(day)
    for spot in spots:
        if spot.current_driver_id is not None:
            await session.refresh(spot, ["current_driver"])
    queue = list(await QueueService(session).get_all())
    return select_map_cars(spots, queue, reservations_data=reservations)
