import math
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import Flask, jsonify, request
from werkzeug.exceptions import BadRequest

if __package__:
    from .cafe_finder import find_cafes, load_cafe_index
    from .graph_artifact import GraphArtifactError, load_routing_graph
    from .routing_engine import (
        MAX_ROUTE_MINUTES, build_component_map, generate_random_scenic_walk, generate_scenic_loops,
        get_route_from_coords,
    )
    from .walking_map import TURIN_BOUNDS, OutsideCoverage
else:
    from cafe_finder import find_cafes, load_cafe_index
    from graph_artifact import GraphArtifactError, load_routing_graph
    from routing_engine import (
        MAX_ROUTE_MINUTES, build_component_map, generate_random_scenic_walk, generate_scenic_loops,
        get_route_from_coords,
    )
    from walking_map import TURIN_BOUNDS, OutsideCoverage

ROOT = Path(__file__).resolve().parents[1]
app = Flask(__name__, static_folder=str(ROOT / "frontend"), static_url_path="")

print("📦 Loading pre-scored graph from disk...")
try:
    G, G_DEG = load_routing_graph()
except GraphArtifactError as error:
    if __name__ == "__main__":
        raise SystemExit(str(error)) from None
    raise
component_map = build_component_map(G)
cafe_index = load_cafe_index(ROOT / "data" / "turin_cafes.geojson", G_DEG)
print("🚀 Server ready!")


def _number(name, default=None):
    raw = request.args.get(name, default)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise BadRequest(f"{name} must be a number.") from None
    if not math.isfinite(value):
        raise BadRequest(f"{name} must be a finite number.")
    return value


def _coordinates(lat_arg, lon_arg):
    lat, lon = _number(lat_arg), _number(lon_arg)
    if not -90.0 <= lat <= 90.0:
        raise BadRequest(f"{lat_arg} must be between -90 and 90.")
    if not -180.0 <= lon <= 180.0:
        raise BadRequest(f"{lon_arg} must be between -180 and 180.")
    return lat, lon


def _duration(name, default=None, seconds_per_unit=1):
    if name not in request.args and default is None:
        return None
    value = _number(name, default)
    if value <= 0:
        raise BadRequest(f"{name} must be greater than zero.")
    max_value = MAX_ROUTE_MINUTES * 60 // seconds_per_unit
    if value > max_value:
        unit = "minutes" if seconds_per_unit == 60 else "seconds"
        raise BadRequest(f"{name} must be at most {max_value} {unit}.")
    return value


@app.errorhandler(BadRequest)
def bad_request(error):
    return jsonify({"status": "error", "message": error.description}), 400


@app.errorhandler(OutsideCoverage)
def outside_coverage(error):
    return jsonify({
        "status": "out_of_coverage",
        "reason": error.reason,
        "point": error.point,
        "bounds": TURIN_BOUNDS,
        "message": str(error),
    }), 422


@app.errorhandler(500)
def internal_error(_error):
    return jsonify({"status": "error", "message": "The routing server encountered an error."}), 500


@app.get("/")
def index():
    return app.send_static_file("index.html")


@app.route("/api/route", methods=["GET"])
def compute_route():
    start_lat, start_lon = _coordinates("start_lat", "start_lon")
    end_lat, end_lon = _coordinates("end_lat", "end_lon")
    mode = request.args.get("mode", "scenic")
    if mode not in ("scenic", "shortest"):
        raise BadRequest("mode must be scenic or shortest.")

    result = get_route_from_coords(
        G=G,
        start_lat=start_lat,
        start_lon=start_lon,
        end_lat=end_lat,
        end_lon=end_lon,
        max_time_seconds=_duration("max_time_seconds"),
        mode=mode,
        component_map=component_map,
        coordinate_graph=G_DEG,
        coverage_bounds=TURIN_BOUNDS,
    )
    return jsonify(result)


@app.route("/api/scenic-loop", methods=["GET"])
def get_scenic_loop():
    start_lat, start_lon = _coordinates("lat", "lon")
    result = generate_scenic_loops(
        G=G,
        start_lat=start_lat,
        start_lon=start_lon,
        max_time_minutes=_duration("max_time", 30.0, seconds_per_unit=60),
        component_map=component_map,
        coordinate_graph=G_DEG,
        coverage_bounds=TURIN_BOUNDS,
    )
    return jsonify(result)


@app.route("/api/random-scenic-walk", methods=["GET"])
def get_random_scenic_walk():
    start_lat, start_lon = _coordinates("lat", "lon")
    result = generate_random_scenic_walk(
        G=G,
        start_lat=start_lat,
        start_lon=start_lon,
        max_time_minutes=_duration("max_time", 30.0, seconds_per_unit=60),
        component_map=component_map,
        coordinate_graph=G_DEG,
        coverage_bounds=TURIN_BOUNDS,
    )
    return jsonify(result)


@app.get("/api/cafes")
def get_cafes():
    lat, lon = _coordinates("lat", "lon")
    kind = request.args.get("kind", "mixed")
    if kind not in ("mixed", "coffee", "aperitivo"):
        raise BadRequest("kind must be mixed, coffee or aperitivo.")
    arrival_seconds = _number("arrival_in_seconds", 0)
    if arrival_seconds < 0:
        raise BadRequest("arrival_in_seconds must be at least zero.")
    if cafe_index is None:
        return jsonify({"status": "error", "message": "The café catalogue is unavailable."}), 503
    try:
        departure = datetime.now(timezone.utc) + timedelta(seconds=arrival_seconds)
        places = find_cafes(G, G_DEG, cafe_index, lat, lon, kind, departure)
    except OverflowError:
        raise BadRequest("arrival_in_seconds is too large.") from None
    return jsonify({"status": "success", "places": places})


if __name__ == "__main__":
    from waitress import serve

    serve(app, host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "5000")))
