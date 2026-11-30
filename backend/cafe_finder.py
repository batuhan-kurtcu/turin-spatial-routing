import json
import math
from dataclasses import dataclass
from datetime import timedelta
from zoneinfo import ZoneInfo

import networkx as nx
import osmnx as ox
from opening_hours import OpeningHours, ParserError, State

WALKING_SPEED_MPS = 1.25
MAX_WALK_MINUTES = 8
MAX_SNAP_DISTANCE_M = 100.0
TURIN_TIMEZONE = ZoneInfo("Europe/Rome")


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


def load_cafe_index(path, coordinate_graph):
    try:
        features = json.loads(path.read_text(encoding="utf-8"))["features"]
    except FileNotFoundError:
        return None
    if not features:
        return {}

    points = [feature["geometry"]["coordinates"] for feature in features]
    nodes, distances = ox.distance.nearest_nodes(
        coordinate_graph,
        X=[point[0] for point in points],
        Y=[point[1] for point in points],
        return_dist=True,
    )
    index = {}
    for feature, (lon, lat), node, distance in zip(features, points, nodes, distances):
        if distance > MAX_SNAP_DISTANCE_M:
            continue
        properties = feature["properties"]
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
            if kind == "coffee":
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
    return [result for _, result in ranked[:3]]
