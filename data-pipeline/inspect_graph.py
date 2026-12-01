import sys
import webbrowser
from html import escape
from pathlib import Path

import folium
import osmnx as ox

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.graph_artifact import SCORED_GRAPH_PATH, load_routing_graph

INSPECTION_MAP_PATH = ROOT / "data" / "turin_edges_inspector.html"


def get_score_color(score: float) -> str:
    """Maps a 1.0 - 5.0 scenic score to a color hex code."""
    if score >= 4.5:
        return "#FFD700"
    if score >= 3.5:
        return "#2ECC71"
    if score >= 2.5:
        return "#3498DB"
    return "#BDC3C7"


def _display_tag(value, default):
    if isinstance(value, list):
        value = next((item for item in value if isinstance(item, str) and item.strip()), None)
    return escape(value) if isinstance(value, str) and value.strip() else default


def generate_inspection_map(output_path=INSPECTION_MAP_PATH, *, graph_path=SCORED_GRAPH_PATH):
    """Render the same published walking graph and fallback used by Flask."""
    graph, geographic_graph = load_routing_graph(graph_path)
    nodes, edges = ox.graph_to_gdfs(geographic_graph)
    print(f"Inspecting {graph.number_of_nodes():,} nodes and {graph.number_of_edges():,} edges.")

    edges = edges.reindex(columns=["name", "highway", "scenic_score", "geometry"]).reset_index()
    edges["name"] = edges["name"].map(lambda value: _display_tag(value, "Unnamed Street"))
    edges["highway"] = edges["highway"].map(lambda value: _display_tag(value, "N/A"))
    edges["scenic_score"] = edges["scenic_score"].astype(float)
    edges["edge"] = [f"{u} → {v} (key {key})" for u, v, key in zip(edges["u"], edges["v"], edges["key"])]

    inspection_map = folium.Map(location=[45.0690, 7.6815], zoom_start=15, tiles="OpenStreetMap")
    folium.GeoJson(
        edges[["name", "highway", "scenic_score", "edge", "geometry"]],
        tooltip=folium.GeoJsonTooltip(
            fields=["name", "highway", "scenic_score", "edge"],
            aliases=["Street:", "Type:", "Scenic Score:", "Edge:"],
            style="white-space: nowrap;",
        ),
        style_function=lambda feature: {
            "color": get_score_color(feature["properties"]["scenic_score"]),
            "weight": 3.5 if feature["properties"]["scenic_score"] >= 3.5 else 2.0,
            "opacity": 0.85,
        },
    ).add_to(inspection_map)

    for node_id, node in nodes.iterrows():
        folium.CircleMarker(
            location=[node.geometry.y, node.geometry.x],
            radius=1.5,
            color="#e74c3c",
            fill=True,
            fill_color="#e74c3c",
            fill_opacity=0.6,
            tooltip=f"Node ID: {node_id}",
        ).add_to(inspection_map)

    legend_html = """
     <div style="position: fixed; bottom: 30px; left: 30px; width: 190px; height: 135px;
                 border:2px solid grey; z-index:9999; font-size:13px; background-color:white;
                 padding: 10px; border-radius: 5px; opacity: 0.9;">
     <b>Scenic Score Ratings</b><br>
     <i style="background:#FFD700; width:12px; height:12px; float:left; margin-right:8px; margin-top:3px;"></i> 4.5 - 5.0 (Iconic)<br>
     <i style="background:#2ECC71; width:12px; height:12px; float:left; margin-right:8px; margin-top:3px;"></i> 3.5 - 4.4 (Very Scenic)<br>
     <i style="background:#3498DB; width:12px; height:12px; float:left; margin-right:8px; margin-top:3px;"></i> 2.5 - 3.4 (Pleasant)<br>
     <i style="background:#BDC3C7; width:12px; height:12px; float:left; margin-right:8px; margin-top:3px;"></i> 1.0 - 2.4 (Standard)<br>
     </div>
     """
    inspection_map.get_root().html.add_child(folium.Element(legend_html))
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    inspection_map.save(output_path)
    print(f"Inspection map saved to {output_path}")
    return output_path


if __name__ == "__main__":
    webbrowser.open(generate_inspection_map().resolve().as_uri())
