import os
import sys

import osmnx as ox
from pyrosm import OSM

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from backend.walking_map import TURIN_BOUNDS, WALKING_ACCESS_VERSION, is_public_walkway

PBF_PATH = os.path.join(BASE_DIR, "nord-ovest-latest.osm.pbf")
LOCAL_CRS = "EPSG:32632"
BBOX_PYROSM = list(TURIN_BOUNDS)


def extract_turin_graph():
    """Extracts and projects walking network graph from local .pbf file."""
    if not os.path.exists(PBF_PATH):
        raise FileNotFoundError(
            f"[CRITICAL] {PBF_PATH} not found in root directory!"
        )

    print("Reading local nord-ovest-latest.osm.pbf and clipping to Turin Centro...")
    osm = OSM(PBF_PATH, bounding_box=BBOX_PYROSM)

    nodes_gdf, edges_gdf = osm.get_network(network_type="walking", nodes=True)

    # Filter individual ways before Pyrosm combines them into longer edges.
    access_tags = edges_gdf.reindex(columns=["access", "foot"])
    public_edges = edges_gdf.loc[
        [is_public_walkway(access, foot) for access, foot in access_tags.itertuples(index=False, name=None)]
    ]
    if public_edges.empty:
        raise ValueError("No public walking paths were found in the Turin Centro extract.")
    G = osm.to_graph(nodes_gdf, public_edges, graph_type="networkx", network_type="walking")

    # Set WGS84 CRS so OSMnx knows how to project it
    G.graph["crs"] = "EPSG:4326"
    G.graph["walking_access_version"] = WALKING_ACCESS_VERSION

    # Project to local metric system EPSG:32632
    G_projected = ox.project_graph(G, to_crs=LOCAL_CRS)

    # Add default walking speeds and travel times
    G_projected = ox.add_edge_speeds(G_projected, fallback=4.5)
    G_projected = ox.add_edge_travel_times(G_projected)

    print(
        f" Loaded {len(G_projected.nodes):,} nodes and {len(G_projected.edges):,} edges from local .pbf."
    )
    return G_projected


if __name__ == "__main__":
    extract_turin_graph()
