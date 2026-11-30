#import json
import json
import os
import geopandas as gpd
import networkx as nx
import numpy as np
import osmnx as ox
import pandas as pd
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import SQLAlchemyError
from dotenv import load_dotenv

load_dotenv()


def get_default_db_uri() -> str:
    """Builds PostgreSQL connection URI from environment variables."""
    if os.getenv("POSTGIS_URI"):
        return os.getenv("POSTGIS_URI")
    user = os.getenv("POSTGRES_USER", "postgres")
    password = os.getenv("POSTGRES_PASSWORD", "postgres")
    host = os.getenv("POSTGRES_HOST", "127.0.0.1")
    port = os.getenv("POSTGRES_PORT", "5432")
    db = os.getenv("POSTGRES_DB", "postgres")
    return f"postgresql://{user}:{password}@{host}:{port}/{db}"


DEFAULT_DB_URI = get_default_db_uri()

#exponential decay with lambda values for every size category
#it feels good to use things i learned at lectures finally
DECAY_PARAMS = {
    "large":  {"max_dist": 350.0, "lambda": 0.005},  
    "medium": {"max_dist": 200.0, "lambda": 0.010},  
    "small":  {"max_dist": 80.0,  "lambda": 0.020},  
}

MAX_DECAY_RADIUS = 350.0  #upper bound of decays
LANDMARK_IMPORT_COMMAND = "python data-pipeline/load_to_postgis.py --landmarks"

#.-.-.-.-.-.-.-.-.-.-.
#postgis data loading
#.-.-.-.-.-.-.-.-.-.-.

class ScenicDataError(RuntimeError):
    pass


def _empty_table(table_name):
    return ScenicDataError(
        f"PostGIS table {table_name} has no usable rows. "
        f"Load the shared landmark data with {LANDMARK_IMPORT_COMMAND}."
    )


def load_landmarks_from_postgis(
    connection, table_name: str = "monuments", target_crs: str = "EPSG:32632",
) -> gpd.GeoDataFrame:
    """Queries landmark points from PostGIS and reprojects to EPSG:32632."""
    columns = {column["name"] for column in inspect(connection).get_columns(table_name)}
    if not columns.intersection(("geometry", "location")):
        raise ScenicDataError(f"PostGIS table {table_name} needs a geometry or location column.")

    geometry_column = "location" if "location" in columns else "geometry"
    query = (
        f"SELECT id, name, size_category, COALESCE(base_score, 3.0) AS base_score, "
        f"{geometry_column} AS geometry, ST_SRID({geometry_column}) AS srid FROM {table_name} "
        f"WHERE {geometry_column} IS NOT NULL AND NOT ST_IsEmpty({geometry_column})"
    )
    gdf = gpd.read_postgis(sql=query, con=connection, geom_col="geometry", crs="EPSG:4326")
    if gdf.empty:
        raise _empty_table(table_name)
    if gdf["name"].fillna("").str.strip().eq("").any():
        raise ScenicDataError(f"PostGIS table {table_name} contains a landmark without a name.")
    if not gdf["base_score"].between(0, 5).all():
        raise ScenicDataError(f"PostGIS table {table_name} requires landmark scores between 0 and 5.")
    if (
        not gdf["srid"].eq(4326).all() or not gdf.geometry.geom_type.eq("Point").all()
        or not gdf.geometry.x.between(-180, 180).all() or not gdf.geometry.y.between(-90, 90).all()
    ):
        raise ScenicDataError(f"PostGIS table {table_name} requires valid WGS84 point coordinates.")
    return gdf.to_crs(target_crs)


def load_featured_streets_from_postgis(connection, table_name: str = "featured_streets") -> dict:
    """Queries featured streets table and returns lowercased lookup dict: {street_name: score}."""
    df = pd.read_sql_query(f"SELECT name, score FROM {table_name} WHERE score IS NOT NULL", connection)
    streets = {
        name.strip().lower(): float(score) for name, score in zip(df["name"], df["score"])
        if isinstance(name, str) and name.strip()
    }
    if not streets:
        raise _empty_table(table_name)
    if any(not 0 <= score <= 5 for score in streets.values()):
        raise ScenicDataError(f"PostGIS table {table_name} requires street scores between 0 and 5.")
    return streets


def load_featured_piazzas_from_postgis(connection, table_name: str = "featured_piazzas") -> list:
    """Queries featured piazzas table and returns lowercased list of piazza names."""
    df = pd.read_sql_query(f"SELECT name FROM {table_name}", connection)
    piazzas = [name.strip().lower() for name in df["name"] if isinstance(name, str) and name.strip()]
    if not piazzas:
        raise _empty_table(table_name)
    return piazzas

#.-.-.-.-.-.-.-.-.-.-.-.-.-.-.-.
#scenic score calc helper funcs
#.-.-.-.-.-.-.-.-.-.-.-.-.-.-.-.


def clean_street_name(name_attr) -> str:
    """Safely parses OSM street names into a clean, lowercased string."""
    if not name_attr:
        return ""
    if isinstance(name_attr, list):
        #flattening the list into a single string
        return " ".join([str(n).strip().lower() for n in name_attr if n])
    return str(name_attr).strip().lower()


def calculate_landmark_contributions(edge_geom, landmarks_gdf: gpd.GeoDataFrame) -> dict[str, float]:
    if landmarks_gdf.empty or edge_geom is None or edge_geom.is_empty:
        return {}

    #bounding box query using spatial index (O(log L) search)
    minx, miny, maxx, maxy = edge_geom.bounds
    possible_matches_idx = list(
        landmarks_gdf.sindex.intersection(
            (minx - MAX_DECAY_RADIUS, miny - MAX_DECAY_RADIUS, maxx + MAX_DECAY_RADIUS, maxy + MAX_DECAY_RADIUS)
        )
    )

    if not possible_matches_idx:
        return {}

    candidate_landmarks = landmarks_gdf.iloc[possible_matches_idx]

    #computing exponential decay for candidate landmarks inside bounding box
    contributions = {}
    for _, lm in candidate_landmarks.iterrows():
        dist = edge_geom.distance(lm.geometry)  #exact distance in EPSG:32632 coordinate system meters
        size_cat = lm.get("size_category", "medium")
        params = DECAY_PARAMS.get(size_cat, DECAY_PARAMS["medium"])

        if dist <= params["max_dist"]:
            base_s = lm.get("base_score", 3.0)
            contribution = min(1.0, max(0.0, float(base_s) / 5.0)) * np.exp(-params["lambda"] * dist)
            if contribution > 0.0:
                contributions[str(lm["id"])] = float(contribution)

    return contributions


def calculate_landmark_boost_spatial(edge_geom, landmarks_gdf: gpd.GeoDataFrame) -> float:
    """Calculates landmark boost using spatial indexing (sindex) for fast candidate lookup."""
    #capping maximum landmark contribution at 2.5 because why not?
    return min(2.5, sum(calculate_landmark_contributions(edge_geom, landmarks_gdf).values()))


def calculate_final_score_headroom(base_score: float, lm_boost: float, cafe_boost: float) -> float:
    """Additive Headroom strategy: Applies boosts relative to remaining headroom up to 5.0."""
    raw_boost = lm_boost + cafe_boost
    headroom = max(0.0, (5.0 - base_score) / 4.0)
    adjusted_boost = raw_boost * headroom

    final_score = base_score + adjusted_boost
    return round(min(5.0, max(1.0, final_score)), 2)


#.-.-.-.-.-.-.-.-.-.-.
#pipeline entry point
#.-.-.-.-.-.-.-.-.-.-.

def compute_graph_scenic_scores(
    G: nx.MultiDiGraph,
    db_uri: str = DEFAULT_DB_URI,
    cafes_gdf: gpd.GeoDataFrame = None
) -> nx.MultiDiGraph:
    """Queries PostGIS tables and attaches scenic scores & edge costs to graph edges."""
    
    engine = create_engine(db_uri)
    
    try:
        with engine.connect() as connection:
            connection.execution_options(isolation_level="REPEATABLE READ", postgresql_readonly=True)
            landmarks_gdf = load_landmarks_from_postgis(connection)
            featured_streets = load_featured_streets_from_postgis(connection)
            featured_piazzas = load_featured_piazzas_from_postgis(connection)
    except SQLAlchemyError as error:
        raise ScenicDataError(
            f"Could not read the scenic tables in PostGIS. Check the database connection and schema "
            f"before running {LANDMARK_IMPORT_COMMAND}."
        ) from error
    finally:
        engine.dispose()

    print(f" Loaded {len(landmarks_gdf)} monuments, {len(featured_streets)} featured streets, and {len(featured_piazzas)} featured piazzas.")

    #extracting edge geodataframe and project to EPSG:32632 for spatial joins
    edges_gdf = ox.graph_to_gdfs(G, nodes=False)
    if edges_gdf.crs is None or edges_gdf.crs != "EPSG:32632":
        edges_gdf = edges_gdf.to_crs("EPSG:32632")

    #iterate over edges and calculate scenic scores
    for u, v, k, data in G.edges(keys=True, data=True):
        length = float(data.get("length", 1.0))
        raw_name = data.get("name", "")
        street_name = clean_street_name(raw_name)

        #projected geometry from geodataframe
        geom = edges_gdf.loc[(u, v, k), "geometry"] if (u, v, k) in edges_gdf.index else data.get("geometry")

        #scoring system from 1 to 5
        base_score = 1.0
        if street_name in featured_streets:
            base_score = featured_streets[street_name]
        elif any(piazza in street_name for piazza in featured_piazzas if piazza):
            base_score = 4.8
        else:
            #fallback to openstreetmap structural tags
            if data.get("covered") in ["yes", "arcade"]:
                base_score += 0.8
            if data.get("highway") in ["pedestrian", "footway"]:
                base_score += 0.5
            if data.get("surface") in ["cobblestone", "paving_stones"]:
                base_score += 0.3

        #cafe density boost up to .5 
        #this also might backfire as the cafe densed streets are likely to be popular
        #can stay for now tho
        cafe_boost = 0.0
        if cafes_gdf is not None and not cafes_gdf.empty and geom is not None:
            buffer_zone = geom.buffer(25.0)
            nearby_cafes = cafes_gdf[cafes_gdf.geometry.within(buffer_zone)]
            cafe_boost = min(0.5, len(nearby_cafes) * 0.10)

        #spatial indexed landmark proximity boost
        landmark_bonuses = calculate_landmark_contributions(geom, landmarks_gdf)
        lm_boost = min(2.5, sum(landmark_bonuses.values()))

        #additive headroom strat
        final_score = calculate_final_score_headroom(base_score, lm_boost, cafe_boost)

        #attaching graph attributes
        data["scenic_score"] = final_score
        data["street_scenic_score"] = calculate_final_score_headroom(base_score, 0.0, cafe_boost)
        data["landmark_bonuses"] = json.dumps(landmark_bonuses, separators=(",", ":"))
        data["weighted_scenic_len"] = final_score * length
        
        #pathfinder cost: higher score = lower edge weight 
        #0.1 is used just to save us from the 0 case
        data["scenic_cost"] = length / max(0.1, final_score)

    print(" Scenic scoring across PostGIS tables completed successfully.")
    return G


if __name__ == "__main__":
    from extract_osm import extract_turin_graph

    from backend.graph_artifact import SCORED_GRAPH_PATH, publish_routing_graph

    print("📂 Step 1: Extracting graph from local PBF file...")
    G = extract_turin_graph()

    print("⚙️ Step 2: Querying PostGIS and computing spatial scenic scores...")
    try:
        G = compute_graph_scenic_scores(G)
    except ScenicDataError as error:
        raise SystemExit(f"Scenic graph build stopped: {error}") from None

    print(f"📦 Step 3: Validating and publishing the scored graph to {SCORED_GRAPH_PATH}...")
    publish_routing_graph(G)

    print(
        "✅ Local graph pipeline complete! `data/turin_scenic_scored.graphml` generated."
    )
