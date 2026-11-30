import json
import tempfile
import unittest
from pathlib import Path

import networkx as nx

from backend.cafe_finder import load_cafe_index
from backend.graph_artifact import GraphArtifactError, load_routing_graph, publish_routing_graph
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
