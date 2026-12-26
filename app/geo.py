"""Cities and delivery-time maths. ETA = prep time + travel time."""

from math import asin, ceil, cos, radians, sin, sqrt

# Used when a user has not shared an exact location.
CITY_CENTRES = {
    "Bengaluru": (12.9716, 77.5946),
    "Mumbai": (19.0760, 72.8777),
    "Delhi": (28.6139, 77.2090),
    "Hyderabad": (17.3850, 78.4867),
    "Chennai": (13.0827, 80.2707),
    "Pune": (18.5204, 73.8567),
}
CITY_ALIASES = {"bangalore": "Bengaluru", "bombay": "Mumbai", "new delhi": "Delhi", "madras": "Chennai", "poona": "Pune"}

ROAD_FACTOR = 1.3  # roads are longer than a straight line
SPEED_KMPH = 25.0  # scooter in city traffic


def normalise_city(value: str) -> str:
    key = (value or "").strip().lower()
    for city in CITY_CENTRES:
        if city.lower() == key:
            return city
    if key in CITY_ALIASES:
        return CITY_ALIASES[key]
    raise ValueError(f"Twiggy delivers only in {', '.join(CITY_CENTRES)}")


def distance_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Haversine: great-circle distance between two points."""
    p1, p2 = radians(lat1), radians(lat2)
    a = sin((p2 - p1) / 2) ** 2 + cos(p1) * cos(p2) * sin(radians(lng2 - lng1) / 2) ** 2
    return 2 * 6371 * asin(sqrt(a))


def travel_minutes(lat1: float, lng1: float, lat2: float, lng2: float) -> int:
    return ceil(distance_km(lat1, lng1, lat2, lng2) * ROAD_FACTOR / SPEED_KMPH * 60)
