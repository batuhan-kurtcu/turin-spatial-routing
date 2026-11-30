import heapq
import json
import math
import random
from functools import lru_cache
from time import monotonic
from typing import Dict, Any, Tuple, Optional

import networkx as nx

if __package__:
    from .walking_map import snap_route_nodes
else:
    from walking_map import snap_route_nodes

MAX_ROUTE_MINUTES = 60
_MAX_SEARCH_STATES_PER_ATTEMPT = 25_000
_MAX_SEARCH_STATES_PER_REQUEST = 50_000
_MAX_SEARCH_SECONDS = 3.0


class _SearchBudget:
    def __init__(self):
        self.deadline = monotonic() + _MAX_SEARCH_SECONDS
        self.remaining_states = _MAX_SEARCH_STATES_PER_REQUEST

    def exhausted(self):
        return self.remaining_states <= 0 or monotonic() >= self.deadline

#------------------------------

# Helper and geometry functions

#------------------------------


def _normalize_landmark_id(landmark_attr: Any) -> Optional[str]:
    """Normalizes landmark IDs to string format to prevent type mismatch in frozenset operations."""
    if landmark_attr is None:
        return None
    val_str = str(landmark_attr).strip()
    return val_str if val_str and val_str.lower() != "none" else None


def get_node_coords(node_data: Dict[str, Any]) -> Tuple[float, float]:
    """Extracts (x, y) / (lon, lat) coordinates reliably from node attribute dicts."""
    x = node_data.get("x", node_data.get("lon"))
    y = node_data.get("y", node_data.get("lat"))

    if (x is None or y is None) and "geometry" in node_data:
        geom = node_data["geometry"]
        x, y = geom.x, geom.y

    if x is None or y is None:
        raise KeyError(f"[CRITICAL] Node missing spatial coordinates: {node_data}")

    return float(x), float(y)


def haversine_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculates exact great-circle distance between two points on earth in meters."""
    R = 6371000.0  # Earth radius in meters
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)

    a = (math.sin(delta_phi / 2.0) ** 2 +
         math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2.0) ** 2)
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return R * c


def calculate_heading(node_a_data: Dict[str, Any], node_b_data: Dict[str, Any]) -> float:
    """Calculates compass heading angle (0-360 deg) from Node A to Node B."""
    ax, ay = get_node_coords(node_a_data)
    bx, by = get_node_coords(node_b_data)
    return math.degrees(math.atan2(bx - ax, by - ay)) % 360


def calculate_turn_angle(heading1: float, heading2: float) -> float:
    """Calculates absolute turn angle change (0 to 180 degrees) between two headings."""
    diff = abs(heading1 - heading2) % 360
    return diff if diff <= 180 else 360 - diff


def network_bounded_heuristic(u: Any, v: Any, G: nx.Graph, walking_speed: float) -> float:
    ux, uy = get_node_coords(G.nodes[u])
    vx, vy = get_node_coords(G.nodes[v])
    if -180.0 <= ux <= 180.0 and -90.0 <= uy <= 90.0:
        distance = haversine_distance(uy, ux, vy, vx)
    else:
        distance = math.hypot(ux - vx, uy - vy)
    return distance / walking_speed


def build_component_map(G: nx.Graph) -> Dict[Any, int]:
    """Builds an O(1) node-to-component mapping for fast reachability checks."""
    components = nx.strongly_connected_components(G) if G.is_directed() else nx.connected_components(G)
    return {node: comp_id for comp_id, nodes in enumerate(components) for node in nodes}


def _parallel_edges(G, u, v):
    data = G[u][v]
    return data.items() if G.is_multigraph() else ((None, data),)


def _shortest_edges(G, start, target):
    nodes = nx.shortest_path(G, start, target, weight="length")
    return [
        (u, v, min(_parallel_edges(G, u, v), key=lambda edge: float(edge[1].get("length", 1.0)))[0])
        for u, v in zip(nodes, nodes[1:])
    ]


def _edge_data(G, edge):
    u, v, key = edge
    return G[u][v][key] if G.is_multigraph() else G[u][v]


def _turn_seconds(G, previous, current, neighbor):
    if previous is None:
        return 0.0
    incoming = calculate_heading(G.nodes[previous], G.nodes[current])
    outgoing = calculate_heading(G.nodes[current], G.nodes[neighbor])
    angle = calculate_turn_angle(incoming, outgoing)
    return angle * (10.0 / 180.0) if angle > 80 else 0.0


def _route_metrics(G, edges, walking_speed, previous_node=None):
    distance_m = 0.0
    time_seconds = 0.0
    for u, v, key in edges:
        length = float(_edge_data(G, (u, v, key)).get("length", 1.0))
        distance_m += length
        time_seconds += length / walking_speed + _turn_seconds(G, previous_node, u, v)
        previous_node = u
    return distance_m, time_seconds


@lru_cache(maxsize=16384)
def _decode_landmark_bonuses(raw):
    return json.loads(raw)


def _add_edge_score(edge_data, length, landmarks):
    street_score = float(edge_data.get("street_scenic_score", edge_data.get("scenic_score", 0.0)))
    score = max(0.0, street_score - 1.0) * length / 100.0
    bonuses = edge_data.get("landmark_bonuses")
    if isinstance(bonuses, str):
        bonuses = _decode_landmark_bonuses(bonuses)
    if bonuses is None:
        legacy_id = _normalize_landmark_id(edge_data.get("landmark_id"))
        bonuses = {legacy_id: min(1.0, street_score / 5.0)} if legacy_id is not None else {}

    updated = landmarks
    for landmark_id, bonus in bonuses.items():
        best_bonus = landmarks.get(landmark_id, 0.0)
        if bonus > best_bonus:
            if updated is landmarks:
                updated = landmarks.copy()
            updated[landmark_id] = bonus
            score += bonus - best_bonus
    return score, updated


def _score_route(G, edges, landmarks):
    total_score = 0.0
    for edge in edges:
        data = _edge_data(G, edge)
        score, landmarks = _add_edge_score(data, float(data.get("length", 1.0)), landmarks)
        total_score += score
    return total_score, landmarks


def _no_path(max_time_seconds):
    return {
        "status": "no_path_found",
        "message": f"No path found within the {round(max_time_seconds / 60.0, 2)} minute time limit.",
    }


def _search_limit_reached():
    return {
        "status": "search_limit_reached",
        "message": "The route search reached its limit. Try a shorter walk or a different start.",
    }


#--------------------

# Core routing engine

#--------------------

def find_max_scenic_path_constrained_v4(
    G: nx.Graph,
    start_node: Any,
    target_node: Any,
    max_time_seconds: float,
    walking_speed: float = 1.25,
    component_map: Optional[Dict[Any, int]] = None,
    verbose: bool = True,
    previous_node: Any = None,
    initial_landmarks: Optional[Dict[str, float]] = None,
    search_budget: Optional[_SearchBudget] = None,
) -> Dict[str, Any]:
    """Searches for a high-scoring simple path within the walking time limit."""
    search_budget = search_budget if search_budget is not None else _SearchBudget()
    if search_budget.exhausted():
        return _search_limit_reached()

    for node, label in ((start_node, "Start"), (target_node, "Target")):
        if node not in G:
            return {"status": "error", "message": f"{label} node {node} missing from graph."}

    if component_map is not None and not G.is_directed():
        if component_map.get(start_node) != component_map.get(target_node):
            return {"status": "unreachable_target", "message": "Start and target are disconnected."}

    reverse_graph = G.reverse(copy=False) if G.is_directed() else G
    remaining_distances = nx.single_source_dijkstra_path_length(
        reverse_graph, target_node, cutoff=max_time_seconds * walking_speed, weight="length"
    )
    if start_node not in remaining_distances:
        return _no_path(max_time_seconds)

    starting_landmarks = initial_landmarks if initial_landmarks is not None else {}
    best_edges = _shortest_edges(G, start_node, target_node)
    _, best_time = _route_metrics(G, best_edges, walking_speed, previous_node)
    best_score, best_landmarks = _score_route(G, best_edges, starting_landmarks)
    if best_time > max_time_seconds:
        best_edges = None
        best_score = -math.inf
    best_state_id = None

    adaptive_bucket_size = max(2.0, min(10.0, max_time_seconds / 120.0))
    state_counter = 0
    predecessors = {0: (None, None)}
    pq = [(0.0, 0.0, 0, start_node, previous_node, starting_landmarks, frozenset({start_node}))]
    labels = {}
    iterations = 0

    while pq and iterations < _MAX_SEARCH_STATES_PER_ATTEMPT and not search_budget.exhausted():
        iterations += 1
        search_budget.remaining_states -= 1
        neg_score, elapsed, state_id, current, previous, landmarks, visited = heapq.heappop(pq)
        score = -neg_score
        if current == target_node:
            if score > best_score or (score == best_score and elapsed < best_time):
                best_state_id = state_id
                best_score, best_time, best_landmarks = score, elapsed, landmarks
            continue

        bucket = (current, previous, int(elapsed // adaptive_bucket_size))
        existing = labels.setdefault(bucket, [])
        if any(time <= elapsed and value >= score for time, value in existing):
            continue
        labels[bucket] = [
            (time, value) for time, value in existing if time < elapsed or value > score
        ] + [(elapsed, score)]

        for neighbor in G.neighbors(current):
            if neighbor in visited or neighbor not in remaining_distances:
                continue
            turn_time = _turn_seconds(G, previous, current, neighbor)
            remaining_time = remaining_distances[neighbor] / walking_speed
            for key, data in _parallel_edges(G, current, neighbor):
                length = float(data.get("length", 1.0))
                new_elapsed = elapsed + (length / walking_speed + turn_time)
                if new_elapsed > max_time_seconds or new_elapsed + remaining_time > max_time_seconds + 1e-9:
                    continue

                added_score, next_landmarks = _add_edge_score(data, length, landmarks)
                state_counter += 1
                predecessors[state_counter] = (state_id, (current, neighbor, key))
                heapq.heappush(pq, (
                    -(score + added_score), new_elapsed, state_counter, neighbor,
                    current, next_landmarks, visited | {neighbor},
                ))

    if best_state_id is not None:
        best_edges = []
        while best_state_id:
            best_state_id, edge = predecessors[best_state_id]
            best_edges.append(edge)
        best_edges.reverse()

    if best_edges is None:
        if pq:
            return _search_limit_reached()
        return _no_path(max_time_seconds)

    path = [start_node, *(edge[1] for edge in best_edges)]
    if verbose:
        print(f"Scenic search evaluated {iterations:,} states. Score: {best_score:.2f}.")
    return {
        "status": "success",
        "total_time_min": round(best_time / 60.0, 2),
        "total_scenic_score": round(best_score, 2),
        "total_nodes_visited": len(path),
        "time_seconds": best_time,
        "path": path,
        "edges": best_edges,
        "landmark_bonuses": best_landmarks,
    }


def _coordinate_graph(G, coordinate_graph):
    if coordinate_graph is not None:
        return coordinate_graph
    if G.graph.get("crs") == "EPSG:4326":
        return G
    import osmnx as ox

    return ox.project_graph(G, to_crs="EPSG:4326")


def _route_summary(G, G_deg, start_node, edges, walking_speed):
    distance_m, time_seconds = _route_metrics(G, edges, walking_speed)
    x, y = get_node_coords(G_deg.nodes[start_node])
    coordinates = [(y, x)]
    for u, v, key in edges:
        geometry = _edge_data(G_deg, (u, v, key)).get("geometry")
        if getattr(geometry, "geom_type", None) == "LineString" and not geometry.is_empty:
            points = list(geometry.coords)
            x, y = get_node_coords(G_deg.nodes[u])
            start_distance = math.hypot(points[0][0] - x, points[0][1] - y)
            end_distance = math.hypot(points[-1][0] - x, points[-1][1] - y)
            if end_distance < start_distance:
                points.reverse()
            for lon, lat, *_ in points:
                if coordinates[-1] != (lat, lon):
                    coordinates.append((lat, lon))
        x, y = get_node_coords(G_deg.nodes[v])
        if coordinates[-1] != (y, x):
            coordinates.append((y, x))

    return {
        "coordinates": coordinates,
        "total_nodes": len(edges) + 1,
        "distance_km": round(distance_m / 1000.0, 2),
        "time_min": round(time_seconds / 60.0, 2),
        "time_seconds": time_seconds,
    }


def get_route_from_coords(
    G: nx.Graph,
    start_lat: float,
    start_lon: float,
    end_lat: float,
    end_lon: float,
    max_time_seconds: Optional[float] = None,
    mode: str = "scenic",
    component_map: Optional[Dict[Any, int]] = None,
    coordinate_graph: Optional[nx.Graph] = None,
    coverage_bounds=None,
) -> Dict[str, Any]:
    G_deg = _coordinate_graph(G, coordinate_graph)
    start_node, target_node = snap_route_nodes(
        G_deg, (("start", start_lat, start_lon), ("destination", end_lat, end_lon)), coverage_bounds,
    )
    if start_node == target_node:
        return {
            "status": "error",
            "message": "Start and destination are on the same walking node. Pick points further apart.",
        }

    walking_speed = 1.25
    try:
        edges = _shortest_edges(G, start_node, target_node)
    except nx.NetworkXNoPath:
        return {"status": "no_path_found", "message": "No walking path exists."}

    if mode == "scenic":
        _, shortest_time = _route_metrics(G, edges, walking_speed)
        dynamic_budget = min(max(shortest_time * 1.30, 300.0), MAX_ROUTE_MINUTES * 60)
        if max_time_seconds is not None:
            dynamic_budget = min(dynamic_budget, max_time_seconds)
        result = find_max_scenic_path_constrained_v4(
            G, start_node, target_node, dynamic_budget, walking_speed, component_map, verbose=False
        )
        if result["status"] != "success":
            return result
        edges = result["edges"]

    summary = _route_summary(G, G_deg, start_node, edges, walking_speed)
    if max_time_seconds is not None and summary["time_seconds"] > max_time_seconds:
        return _no_path(max_time_seconds)
    return {"status": "success", "mode": mode, "walking_speed_kmh": 4.5, **summary}


def _candidate_score(G, node):
    return sum(
        max(float(data.get("scenic_score", 0.0)) for _, data in _parallel_edges(G, node, neighbor))
        for neighbor in G.neighbors(node)
    )


def generate_scenic_loops(
    G: nx.Graph,
    start_lat: float,
    start_lon: float,
    max_time_minutes: float,
    walking_speed_mps: float = 1.25,
    component_map: Optional[Dict[Any, int]] = None,
    coordinate_graph: Optional[nx.Graph] = None,
    coverage_bounds=None,
) -> Dict[str, Any]:
    search_budget = _SearchBudget()
    G_deg = _coordinate_graph(G, coordinate_graph)
    (start_node,) = snap_route_nodes(G_deg, (("start", start_lat, start_lon),), coverage_bounds)
    max_time_seconds = max_time_minutes * 60.0
    outbound_budget = max_time_seconds * 0.45

    # 1. Dijkstra radius search up to outbound budget
    distances = nx.single_source_dijkstra_path_length(
        G, start_node, cutoff=outbound_budget * walking_speed_mps, weight="length"
    )

    # Try the usual pivots first, then closer ones if no full loop was found.
    candidates = [
        node for node in distances
        if node != start_node and (
            component_map is None or component_map.get(node) == component_map.get(start_node)
        )
    ]
    primary = heapq.nlargest(
        5, (node for node in candidates if distances[node] >= 250), key=lambda node: _candidate_score(G, node),
    )
    nearby = heapq.nlargest(
        5, (node for node in candidates if distances[node] < 250),
        key=lambda node: (distances[node], _candidate_score(G, node)),
    )
    limited = False
    for pivot in primary + nearby:
        if search_budget.exhausted():
            return _search_limit_reached()
        # 3. Outbound search
        outbound = find_max_scenic_path_constrained_v4(
            G, start_node, pivot, outbound_budget, walking_speed_mps, component_map, verbose=False,
            search_budget=search_budget,
        )
        if outbound["status"] != "success":
            limited |= outbound["status"] == "search_limit_reached"
            continue

        # 4. Exclude outbound edges to prevent overlap
        outbound_edges = {(u, v) for u, v, _ in outbound["edges"]}
        outbound_edges |= {(v, u) for u, v in outbound_edges}
        return_graph = nx.subgraph_view(G, filter_edge=lambda u, v, *key: (u, v) not in outbound_edges)

        # 5. Return search on modified graph
        inbound = find_max_scenic_path_constrained_v4(
            return_graph, pivot, start_node, max_time_seconds - outbound["time_seconds"],
            walking_speed_mps, verbose=False, previous_node=outbound["path"][-2],
            initial_landmarks=outbound["landmark_bonuses"],
            search_budget=search_budget,
        )
        limited |= inbound["status"] == "search_limit_reached"
        if inbound["status"] == "success":
            edges = outbound["edges"] + inbound["edges"]
            summary = _route_summary(G, G_deg, start_node, edges, walking_speed_mps)
            if summary["time_seconds"] <= max_time_seconds:
                return {"status": "success", "mode": "scenic_loop", "loops": [summary]}

    if limited:
        return _search_limit_reached()
    return {
        "status": "no_path_found",
        "message": "We couldn't find a loop for those settings. Try a different start or duration.",
    }


def generate_random_scenic_walk(
    G: nx.Graph,
    start_lat: float,
    start_lon: float,
    max_time_minutes: float,
    walking_speed_mps: float = 1.25,
    component_map: Optional[Dict[Any, int]] = None,
    coordinate_graph: Optional[nx.Graph] = None,
    coverage_bounds=None,
) -> Dict[str, Any]:
    """Generates a random one-way scenic walk terminating at a scenic target node."""
    search_budget = _SearchBudget()
    G_deg = _coordinate_graph(G, coordinate_graph)
    (start_node,) = snap_route_nodes(G_deg, (("start", start_lat, start_lon),), coverage_bounds)
    max_time_seconds = max_time_minutes * 60.0

    # 1. Find nodes reachable near target walk duration (between 70% and 100% of max time)
    max_distance = max_time_seconds * walking_speed_mps
    distances = nx.single_source_dijkstra_path_length(G, start_node, cutoff=max_distance, weight="length")
    distances.pop(start_node)
    candidates = [node for node, distance in distances.items() if distance >= 0.70 * max_distance]
    if not candidates:
        # Fallback to furthest reachable node
        candidates = sorted(distances, key=distances.get, reverse=True)[:10]

    # 2. Select a random target node from the top 10 scenic candidates in range
    candidates.sort(key=lambda node: _candidate_score(G, node), reverse=True)
    targets = candidates[:10]
    random.shuffle(targets)

    # 3. Compute scenic path to selected random target
    limited = False
    for target in targets:
        if search_budget.exhausted():
            return _search_limit_reached()
        result = find_max_scenic_path_constrained_v4(
            G, start_node, target, max_time_seconds, walking_speed_mps, component_map, verbose=False,
            search_budget=search_budget,
        )
        if result["status"] == "success":
            summary = _route_summary(G, G_deg, start_node, result["edges"], walking_speed_mps)
            return {"status": "success", "mode": "random_scenic_walk", **summary}
        limited |= result["status"] == "search_limit_reached"
    if limited:
        return _search_limit_reached()
    return _no_path(max_time_seconds)


# Dummy graph for testing purposes

if __name__ == "__main__":
    import networkx as nx

    
    G_test = nx.DiGraph()
    G_test.add_node(1, x=7.6857, y=45.0709)  # Palazzo Madama
    G_test.add_node(2, x=7.6860, y=45.0694)  # Galleria Subalpina
    G_test.add_node(3, x=7.6931, y=45.0689)  # Mole Antonelliana

    G_test.add_edge(1, 2, length=200.0, scenic_score=4.8, landmark_id="1")
    G_test.add_edge(2, 3, length=500.0, scenic_score=5.0, landmark_id="2")

    result = find_max_scenic_path_constrained_v4(
        G=G_test,
        start_node=1,
        target_node=3,
        max_time_seconds=1500,  # slightly large time budget
        verbose=True
    )

    print("\nRESULT:", result)
