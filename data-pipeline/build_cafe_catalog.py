import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from osm_simplify import GeoFinder
from pyrosm import OSM

from extract_osm import BASE_DIR, BBOX_PYROSM, PBF_PATH

CATALOG_PATH = Path(BASE_DIR) / "data" / "turin_cafes.geojson"


def build_catalog(city_pbf, output):
    bounds = tuple(BBOX_PYROSM)
    west, south, east, north = bounds
    finder = GeoFinder((south + north) / 2, (west + east) / 2, local_file=str(city_pbf))
    features = {}
    for category in ("cafe", "bar"):
        for place in finder.places_in_bbox(bounds, tags={"amenity": category}):
            tags = place.raw_tags
            if tags.get("access") in ("no", "private") or not (tags.get("name") or tags.get("brand") or tags.get("operator")):
                continue
            feature = place.to_geojson_feature()
            feature["properties"] = {
                "name": place.name,
                "category": category,
                "aperitivo": tags.get("aperitivo") == "yes",
                "opening_hours": tags.get("opening_hours"),
                "osm_type": place.osm_type,
                "osm_id": place.osm_id,
            }
            features[(place.osm_type, place.osm_id)] = feature
    ordered_features = [features[key] for key in sorted(features)]
    output.write_text(
        json.dumps({"type": "FeatureCollection", "features": ordered_features}, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    return len(ordered_features)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--city-pbf", type=Path, help="Use an existing clipped Turin PBF.")
    args = parser.parse_args()

    CATALOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=CATALOG_PATH.parent) as temp_directory:
        temporary = Path(temp_directory)
        city_pbf = args.city_pbf
        if city_pbf is None:
            city_pbf = temporary / "turin-centro.osm.pbf"
            OSM(PBF_PATH, bounding_box=BBOX_PYROSM).to_pbf(str(city_pbf), compact=True)

        output = temporary / CATALOG_PATH.name
        count = build_catalog(city_pbf, output)
        output.replace(CATALOG_PATH)
    print(f"Saved {count} cafés and bars to {CATALOG_PATH}.")


if __name__ == "__main__":
    main()
