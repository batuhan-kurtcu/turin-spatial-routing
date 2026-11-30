import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import networkx as nx

from backend.cafe_finder import Cafe, _parse_hours, find_cafes, load_cafe_index
from backend.graph_artifact import GraphArtifactError, load_routing_graph, publish_routing_graph
from backend.routing_engine import generate_scenic_loops
from backend.walking_map import OutsideCoverage, TURIN_BOUNDS, is_public_walkway, snap_route_nodes


def walking_graph(score=2):
    graph = nx.MultiDiGraph(crs="EPSG:4326")
    graph.add_node(1, x=7.680, y=45.068)
    graph.add_node(2, x=7.681, y=45.068)
    graph.add_edge(1, 2, length=80, scenic_score=score)
    return graph


class WalkingCoverageTests(unittest.TestCase):
    def test_outside_boundary_names_the_offending_point(self):
        points = (("start", 45.068, 7.680), ("destination", 45.068, 7.720))
        with self.assertRaises(OutsideCoverage) as error:
            snap_route_nodes(walking_graph(), points, TURIN_BOUNDS)
        self.assertEqual(error.exception.point, "destination")
        self.assertEqual(error.exception.reason, "out_of_bounds")

    def test_inside_boundary_still_requires_a_nearby_walking_node(self):
        with self.assertRaises(OutsideCoverage) as error:
            snap_route_nodes(walking_graph(), (("start", 45.078, 7.680),), TURIN_BOUNDS)
        self.assertEqual(error.exception.reason, "too_far_from_network")

    def test_pedestrian_tags_override_general_access(self):
        self.assertTrue(is_public_walkway("private", "yes"))
        self.assertFalse(is_public_walkway("yes", "no"))
        self.assertFalse(is_public_walkway("permit", None))
        self.assertFalse(is_public_walkway("permit", "['yes', nan]"))


class ScenicLoopTests(unittest.TestCase):
    def setUp(self):
        self.graph = nx.MultiDiGraph(crs="EPSG:4326")
        for node, (lon, lat) in enumerate(
            [(7.680, 45.068), (7.681, 45.068), (7.681, 45.069), (7.680, 45.069)]
        ):
            self.graph.add_node(node, x=lon, y=lat)
        for node in self.graph:
            neighbor = (node + 1) % len(self.graph)
            self.graph.add_edge(node, neighbor, length=100, scenic_score=2)
            self.graph.add_edge(neighbor, node, length=100, scenic_score=2)

    def test_shorter_pivots_find_loop_when_all_nodes_are_within_250_meters(self):
        result = generate_scenic_loops(self.graph, 45.068, 7.680, 15)
        self.assertEqual(result["status"], "success")
        loop = result["loops"][0]
        self.assertEqual(loop["distance_km"], 0.4)
        self.assertEqual(loop["coordinates"][0], loop["coordinates"][-1])
        self.assertLess(loop["time_seconds"], 15 * 60)

    def test_loop_does_not_treat_retracing_one_edge_as_a_fallback(self):
        graph = self.graph.subgraph([0, 1])
        result = generate_scenic_loops(graph, 45.068, 7.680, 15)
        self.assertEqual(result["status"], "no_path_found")

    def test_outbound_and_return_share_one_search_allowance(self):
        with patch("backend.routing_engine._MAX_SEARCH_STATES_PER_REQUEST", 1):
            result = generate_scenic_loops(self.graph, 45.068, 7.680, 15)
        self.assertEqual(result["status"], "search_limit_reached")


class MixedCafeTests(unittest.TestCase):
    def setUp(self):
        self.graph = walking_graph()
        self.graph.add_node(3, x=7.686, y=45.068)
        self.graph.add_edge(1, 3, length=590, scenic_score=2)
        always_open = _parse_hours("24/7")
        self.index = {
            1: [
                Cafe("Closest café", "cafe", False, 45.068, 7.680, always_open, 20),
                Cafe("Second café", "cafe", False, 45.068, 7.680, always_open, 40),
                Cafe("Third café", "cafe", False, 45.068, 7.680, always_open, 60),
                Cafe("Closed bar", "bar", True, 45.068, 7.680, _parse_hours("off"), 10),
            ],
            3: [
                Cafe("Within range", "bar", False, 45.068, 7.686, None, 10),
                Cafe("Beyond range", "bar", True, 45.068, 7.686, always_open, 20),
            ],
        }

    def find_places(self, kind):
        departure = datetime(2026, 11, 30, 11, tzinfo=timezone.utc)
        return find_cafes(self.graph, self.graph, self.index, 45.068, 7.680, kind, departure)

    def test_best_bar_earns_a_slot_and_keeps_its_rank(self):
        places = self.find_places("mixed")
        self.assertEqual([place["name"] for place in places], ["Closest café", "Second café", "Within range"])
        self.assertEqual(places[-1]["walking_minutes"], 8)
        self.assertEqual(places[-1]["hours"], "unknown")
        self.assertNotIn("score", places[-1])

    def test_three_cafes_can_fill_the_list_when_no_bar_qualifies(self):
        self.index[3].pop(0)
        places = self.find_places("mixed")
        self.assertEqual([place["category"] for place in places], ["cafe", "cafe", "cafe"])

    def test_explicit_coffee_filter_still_works(self):
        places = self.find_places("coffee")
        self.assertEqual([place["category"] for place in places], ["cafe", "cafe", "cafe"])


class DataRecoveryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data_dir = Path(directory.name)

    def test_legacy_graph_drops_restricted_edges_and_isolated_nodes(self):
        path = self.data_dir / "walking.graphml"
        graph = walking_graph()
        graph.add_node(3, x=7.682, y=45.068)
        graph.add_edge(2, 3, access="permit", length=80, scenic_score=4)
        publish_routing_graph(graph, path)

        loaded, coordinates = load_routing_graph(path)
        self.assertEqual(list(loaded.edges()), [(1, 2)])
        self.assertEqual(set(coordinates.nodes), {1, 2})

    def test_bad_build_leaves_active_graph_and_corruption_uses_previous(self):
        path = self.data_dir / "walking.graphml"
        publish_routing_graph(walking_graph(2), path)
        publish_routing_graph(walking_graph(4), path)

        with self.assertRaises(GraphArtifactError):
            publish_routing_graph(walking_graph("broken"), path)
        active, _ = load_routing_graph(path)
        self.assertEqual(float(active[1][2][0]["scenic_score"]), 4)

        path.write_text("malformed GraphML", encoding="utf-8")
        with self.assertLogs("backend.graph_artifact", level="WARNING"):
            previous, _ = load_routing_graph(path)
        self.assertEqual(float(previous[1][2][0]["scenic_score"]), 2)

    def test_missing_graph_explains_how_to_rebuild(self):
        with self.assertRaisesRegex(GraphArtifactError, r"compute_scenic_scores\.py"):
            load_routing_graph(self.data_dir / "missing.graphml")

    def test_invalid_cafe_catalogue_is_unavailable_and_empty_catalogue_is_valid(self):
        path = self.data_dir / "cafes.geojson"
        with self.assertLogs("backend.cafe_finder", level="WARNING"):
            self.assertIsNone(load_cafe_index(path, walking_graph()))
            for contents in ("{invalid", '{"type":"FeatureCollection","features":[{}]}'):
                path.write_text(contents, encoding="utf-8")
                self.assertIsNone(load_cafe_index(path, walking_graph()))

        path.write_text(json.dumps({"type": "FeatureCollection", "features": []}), encoding="utf-8")
        self.assertEqual(load_cafe_index(path, walking_graph()), {})
