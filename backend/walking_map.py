import re

import osmnx as ox

TURIN_BOUNDS = (7.6650, 45.0580, 7.6980, 45.0800)  # west, south, east, north
MAX_SNAP_DISTANCE_M = 100.0
WALKING_ACCESS_VERSION = "1"

_PUBLIC_ACCESS = {"yes", "designated", "permissive", "official"}
_RESTRICTED_ACCESS = {
    "no", "private", "permit", "customers", "delivery", "destination",
    "agricultural", "forestry", "emergency", "use_sidepath",
}


def _access_values(value):
    # Older simplified graphs can store several tags on a single edge.
    return {tag.strip(" []'\"").lower() for tag in re.split(r"[;,]", str(value))} - {"", "none"}


def is_public_walkway(access, foot):
    foot_values = _access_values(foot)
    if foot_values & _RESTRICTED_ACCESS:
        return False
    if foot_values and foot_values <= _PUBLIC_ACCESS:
        return True
    return not (_access_values(access) & _RESTRICTED_ACCESS)


class OutsideCoverage(Exception):
    def __init__(self, point, reason):
        self.point = point
        self.reason = reason
        if reason == "out_of_bounds":
            message = f"Your {point} is outside our Turin Centro walking area."
        else:
            message = f"Choose a {point} closer to a walkable street in Turin Centro."
        super().__init__(message)


def snap_route_nodes(graph, points, bounds=None):
    """Snap labeled latitude and longitude points, with optional coverage checks."""
    if bounds is not None:
        west, south, east, north = bounds
        for label, lat, lon in points:
            if not (south <= lat <= north and west <= lon <= east):
                raise OutsideCoverage(label, "out_of_bounds")

    nodes, distances = ox.distance.nearest_nodes(
        graph, X=[lon for _, _, lon in points], Y=[lat for _, lat, _ in points], return_dist=True,
    )
    if bounds is not None:
        for (label, _, _), distance in zip(points, distances):
            if distance > MAX_SNAP_DISTANCE_M:
                raise OutsideCoverage(label, "too_far_from_network")
    return nodes
