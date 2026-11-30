import json
import logging
import math
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from xml.etree.ElementTree import ParseError

import networkx as nx
import osmnx as ox
from pyproj import CRS
from pyproj.exceptions import CRSError
from shapely.errors import ShapelyError

if __package__:
    from .walking_map import WALKING_ACCESS_VERSION, is_public_walkway
else:
    from walking_map import WALKING_ACCESS_VERSION, is_public_walkway

SCORED_GRAPH_PATH = Path(__file__).resolve().parents[1] / "data" / "turin_scenic_scored.graphml"
logger = logging.getLogger(__name__)


class GraphArtifactError(RuntimeError):
    pass


def _previous_path(path):
    return path.with_suffix(".previous.graphml")


def _read_graph(path):
    try:
        graph = ox.load_graphml(path)
        if graph.graph.get("walking_access_version") != WALKING_ACCESS_VERSION:
            # Filter artifacts built before access checks without changing the file on disk.
            restricted = [
                (u, v, key) for u, v, key, edge in graph.edges(keys=True, data=True)
                if not is_public_walkway(edge.get("access"), edge.get("foot"))
            ]
            graph.remove_edges_from(restricted)
        graph.remove_nodes_from(list(nx.isolates(graph)))
        if not graph.number_of_edges():
            raise ValueError("the public walking graph has no edges")

        for _, _, edge in graph.edges(data=True):
            length = float(edge["length"])
            scenic = float(edge["scenic_score"])
            street = float(edge.get("street_scenic_score", scenic))
            if length < 0 or not all(math.isfinite(value) for value in (length, scenic, street)):
                raise ValueError("an edge has an invalid length or scenic score")
            bonuses = edge.get("landmark_bonuses")
            if isinstance(bonuses, str):
                bonuses = json.loads(bonuses)
            if bonuses is not None and (
                not isinstance(bonuses, dict)
                or any(not isinstance(value, (int, float)) or not math.isfinite(value) for value in bonuses.values())
            ):
                raise ValueError("an edge has invalid landmark bonuses")

        crs = CRS.from_user_input(graph.graph["crs"])
        coordinate_graph = graph if crs.to_epsg() == 4326 else ox.project_graph(graph, to_crs="EPSG:4326")
        for _, node in coordinate_graph.nodes(data=True):
            if not (-90 <= node["y"] <= 90 and -180 <= node["x"] <= 180):
                raise ValueError("a node has invalid geographic coordinates")
        return graph, coordinate_graph
    except (
        OSError, ValueError, TypeError, KeyError, OverflowError,
        nx.NetworkXException, ParseError, CRSError, ShapelyError,
    ) as error:
        raise GraphArtifactError(f"{path}: {error}") from error


def load_routing_graph(path=SCORED_GRAPH_PATH):
    try:
        return _read_graph(path)
    except GraphArtifactError as active_error:
        previous = _previous_path(path)
        try:
            result = _read_graph(previous)
        except GraphArtifactError as previous_error:
            raise GraphArtifactError(
                f"No usable walking graph. Rebuild it with python data-pipeline/compute_scenic_scores.py "
                f"or restore a verified copy. Active graph: {active_error}. Previous graph: {previous_error}."
            ) from None
        logger.warning("Using previous walking graph %s because %s", previous, active_error)
        return result


def publish_routing_graph(graph, path=SCORED_GRAPH_PATH):
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as directory:
        temporary = Path(directory)
        candidate = temporary / path.name
        ox.save_graphml(graph, candidate)
        _read_graph(candidate)

        previous = _previous_path(path)
        backup = temporary / previous.name
        try:
            copyfile(path, backup)
        except FileNotFoundError:
            pass
        else:
            try:
                _read_graph(backup)
            except GraphArtifactError as error:
                logger.warning("Keeping the previous backup because the active graph is unusable: %s", error)
            else:
                backup.replace(previous)
        candidate.replace(path)
