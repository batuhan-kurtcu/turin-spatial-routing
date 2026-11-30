import json
import logging
import math
from dataclasses import dataclass
from datetime import timedelta
from zoneinfo import ZoneInfo

import networkx as nx
import osmnx as ox
from opening_hours import OpeningHours, ParserError, State

if __package__:
    from .walking_map import MAX_SNAP_DISTANCE_M
else:
    from walking_map import MAX_SNAP_DISTANCE_M

WALKING_SPEED_MPS = 1.25
MAX_WALK_MINUTES = 8
TURIN_TIMEZONE = ZoneInfo("Europe/Rome")
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Cafe:
    name: str
    category: str
    aperitivo: bool
    lat: float
    lon: float
    hours: OpeningHours | None
    snap_distance_m: float


def _parse_hours(expression):
    if not expression:
        return None
    try:
        return OpeningHours(expression, timezone=TURIN_TIMEZONE, country="IT")
    except (ParserError, ValueError):
        return None


def _catalogue_entries(path):
    catalogue = json.loads(path.read_text(encoding="utf-8"))
    if catalogue["type"] != "FeatureCollection" or not isinstance(catalogue["features"], list):
        raise ValueError("expected a GeoJSON FeatureCollection")

    entries = []
    for number, feature in enumerate(catalogue["features"], start=1):
        geometry = feature["geometry"]
        properties = feature["properties"]
        lon, lat = geometry["coordinates"]
        hours = properties.get("opening_hours")
        if (
            feature["type"] != "Feature"
            or geometry["type"] != "Point"
            or type(lon) not in (int, float)
            or type(lat) not in (int, float)
            or not (-180 <= lon <= 180 and -90 <= lat <= 90)
            or not isinstance(properties["name"], str)
            or not isinstance(properties["category"], str)
            or not isinstance(properties["aperitivo"], bool)
            or (hours is not None and not isinstance(hours, str))
        ):
            raise ValueError(f"invalid café entry {number}")
        entries.append(((lon, lat), properties))
    return entries


def load_cafe_index(path, coordinate_graph):
    try:
        entries = _catalogue_entries(path)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        logger.warning("Café catalogue %s is unavailable: %s", path, error)
        return None
    if not entries:
        return {}

    nodes, distances = ox.distance.nearest_nodes(
        coordinate_graph,
        X=[point[0] for point, _ in entries],
        Y=[point[1] for point, _ in entries],
        return_dist=True,
    )
    index = {}
    for ((lon, lat), properties), node, distance in zip(entries, nodes, distances):
        if distance > MAX_SNAP_DISTANCE_M:
            continue
        cafe = Cafe(
            name=properties["name"],
            category=properties["category"],
            aperitivo=properties["aperitivo"],
            lat=lat,
            lon=lon,
            hours=_parse_hours(properties.get("opening_hours")),
            snap_distance_m=float(distance),
        )
        index.setdefault(node, []).append(cafe)
    return index


def find_cafes(graph, coordinate_graph, index, lat, lon, kind, departure):
    start, start_offset = ox.distance.nearest_nodes(coordinate_graph, X=lon, Y=lat, return_dist=True)
    if start_offset > MAX_SNAP_DISTANCE_M:
        return []
    max_distance = MAX_WALK_MINUTES * 60 * WALKING_SPEED_MPS
    reachable = nx.single_source_dijkstra_path_length(
        graph, start, cutoff=max_distance - start_offset, weight="length"
    )

    ranked = []
    for node, distance in reachable.items():
        for cafe in index.get(node, ()):
            if kind == "mixed":
                if cafe.category not in ("cafe", "bar") and not (cafe.category == "restaurant" and cafe.aperitivo):
                    continue
                match_points = 3
            elif kind == "coffee":
                if cafe.category != "cafe":
                    continue
                match_points = 3
            else:
                if cafe.category != "bar" and not cafe.aperitivo:
                    continue
                match_points = 3 if cafe.aperitivo else 1

            walking_seconds = (start_offset + distance + cafe.snap_distance_m) / WALKING_SPEED_MPS
            if walking_seconds > MAX_WALK_MINUTES * 60:
                continue

            arrival = (departure + timedelta(seconds=walking_seconds)).astimezone(TURIN_TIMEZONE)
            hours = cafe.hours.state(arrival)[0] if cafe.hours is not None else State.UNKNOWN
            if hours == State.CLOSED:
                continue

            walking_points = 5 if walking_seconds <= 180 else 3 if walking_seconds <= 300 else 1
            score = walking_points + match_points + (2 if hours == State.OPEN else 0)
            order = (-score, -match_points, walking_seconds, cafe.name.casefold(), cafe.lat, cafe.lon)
            ranked.append((order, {
                "name": cafe.name,
                "category": cafe.category,
                "aperitivo": cafe.aperitivo,
                "coordinates": [cafe.lat, cafe.lon],
                "walking_minutes": max(1, math.ceil(walking_seconds / 60)),
                "hours": "open" if hours == State.OPEN else "unknown",
            }))

    ranked.sort(key=lambda entry: entry[0])
    if kind != "mixed":
        return [result for _, result in ranked[:3]]

    best_by_category = {}
    for position, (_, place) in enumerate(ranked):
        if place["category"] in ("cafe", "bar"):
            best_by_category.setdefault(place["category"], position)
        if len(best_by_category) == 2:
            break

    if len(best_by_category) < 2:
        return [result for _, result in ranked[:3]]

    selected = set(best_by_category.values())
    for position in range(len(ranked)):
        if len(selected) == 3:
            break
        selected.add(position)
    return [ranked[position][1] for position in sorted(selected)]
