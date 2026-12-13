"""Local web app for the Meetup Point Finder.

Run it with ``py webapp.py`` (or double-click "Run Meetup.bat"). It serves a
single page and opens your browser.

It also exposes a small JSON API for other programs:

    POST /api/center   {"postcodes": ["238801", "310123"]}
    GET  /api/center?postcodes=238801,310123
        -> the exact middle point of those coordinates

Deploying behind a reverse proxy (Coolify) works too: set ``ONEMAP_TOKEN`` (and
optionally ``APP_PASSWORD``) as environment variables, and ``PORT`` is honoured.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hmac
import os
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path

from flask import Flask, Response, jsonify, request, send_from_directory

import center_api
import meetup
from onemap_client import (
    OneMapClient,
    OneMapError,
    Place,
    clean_token,
    describe_token_expiry,
    is_placeholder,
    load_env,
    looks_like_token,
    token_expiry,
)

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DEFAULT_PORT = 8765
ROUTE_MODES = {"walk", "cycle", "drive"}
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
QUERY_KEYS = ("postcodes", "postal_codes", "postcode", "postal_code", "queries", "codes", "q")


def _place_dict(place: Place) -> dict:
    name = (place.name or "").strip()
    if name.upper() in {"NIL", "NONE", "NULL", "-"}:
        name = ""
    return {
        "name": name,
        "address": place.address,
        "postal": place.postal,
        "lat": place.lat,
        "lng": place.lng,
    }


def _rank(query: str, places: list[Place]) -> list[Place]:
    """Put results whose name best matches the search text first."""
    tokens = [token for token in query.lower().split() if token]
    if not tokens or not places:
        return list(places)

    def matches(place: Place) -> int:
        name = (place.name or "").lower()
        return sum(1 for token in tokens if token in name)

    hits = [matches(place) for place in places]
    if not any(hits):
        return list(places)
    # More matched words first; among ties prefer the shorter (less noisy) name,
    # which tends to be the actual place rather than a business inside it.
    return sorted(places, key=lambda place: (-matches(place), len(place.name or "")))


def _dedupe(places: list[Place]) -> list[Place]:
    """Drop results that sit on the same spot (same postal and coordinates)."""
    seen = set()
    unique = []
    for place in places:
        key = (place.postal, round(place.lat, 4), round(place.lng, 4))
        if key in seen:
            continue
        seen.add(key)
        unique.append(place)
    return unique


def _valid_point(lat, lng) -> bool:
    try:
        lat = float(lat)
        lng = float(lng)
    except (TypeError, ValueError):
        return False
    return 1.1 < lat < 1.6 and 103.5 < lng < 104.1


def _env_writable(env_file: Path) -> bool:
    """Can the app save credentials here? (False on a read-only container.)"""
    try:
        if env_file.exists():
            return os.access(env_file, os.W_OK)
        return os.access(env_file.parent, os.W_OK)
    except OSError:
        return False


def _collect_queries(payload: dict) -> list[str]:
    """Accept `postcodes`, `postal_codes`, `queries`... as list or string."""
    raw = None
    for key in QUERY_KEYS:
        if key in payload:
            raw = payload[key]
            break
    if raw is None:
        return []
    items = [raw] if isinstance(raw, (str, int, float)) else list(raw)
    lines = []
    for item in items:
        if isinstance(item, bool):
            continue
        if isinstance(item, (int, float)):
            lines.append(str(int(item)) if float(item).is_integer() else str(item))
        elif isinstance(item, str):
            lines.append(item)
        elif item is not None:
            lines.append(str(item))
    return meetup.parse_queries(lines)


def _center_payload(resolved: list[center_api.Resolved]) -> dict:
    points = []
    not_found = []
    ambiguous = []
    for item in resolved:
        place = item.place
        if place is None:
            not_found.append(item.query)
            continue
        if item.ambiguous:
            ambiguous.append(item.query)
        points.append(
            {
                "input": item.query,
                "postal": place.postal,
                "name": _place_dict(place)["name"],
                "address": place.address,
                "lat": round(place.lat, 6),
                "lng": round(place.lng, 6),
            }
        )

    center = centroid = None
    if points:
        coords = [(point["lat"], point["lng"]) for point in points]
        lat, lng = center_api.center_of(coords)
        center = {
            "lat": round(lat, 6),
            "lng": round(lng, 6),
            "lat_lng": f"{lat:.6f},{lng:.6f}",
        }
        c_lat, c_lng = center_api.centroid_of(coords)
        centroid = {"lat": round(c_lat, 6), "lng": round(c_lng, 6)}

    return {
        "ok": bool(points),
        "center": center,
        "centroid": centroid,
        "count": len(points),
        "points": points,
        "not_found": not_found,
        "ambiguous": ambiguous,
        "cache_hits": sum(1 for item in resolved if item.from_cache),
    }


def create_app(
    client_factory=OneMapClient,
    env_path: str | Path | None = None,
    cache: center_api.PostalCache | None = None,
) -> Flask:
    app = Flask(__name__, static_folder=None)
    app.json.sort_keys = False
    env_file = Path(env_path) if env_path else BASE_DIR / ".env"
    postal_cache = cache or center_api.PostalCache()

    def client() -> OneMapClient:
        return client_factory()

    # ----------------------------------------------------------------- access
    @app.before_request
    def require_password():
        """Optional gate for public deployments (APP_PASSWORD)."""
        expected = (os.environ.get("APP_PASSWORD") or "").strip()
        if not expected or request.path == "/healthz":
            return None
        header = request.headers.get("Authorization", "")
        if header.startswith("Basic "):
            try:
                decoded = base64.b64decode(header[6:]).decode("utf-8")
            except (binascii.Error, UnicodeDecodeError, ValueError):
                decoded = ""
            supplied = decoded.partition(":")[2]
            if supplied and hmac.compare_digest(supplied, expected):
                return None
        return Response(
            "Login required",
            401,
            {"WWW-Authenticate": 'Basic realm="Meetup Point Finder", charset="UTF-8"'},
        )

    # ------------------------------------------------------------------ pages
    @app.get("/")
    def index():
        return send_from_directory(STATIC_DIR, "index.html")

    @app.get("/static/<path:filename>")
    def static_file(filename: str):
        return send_from_directory(STATIC_DIR, filename)

    @app.get("/healthz")
    def healthz():
        """Health probe for hosting platforms (always 200 if the app runs)."""
        load_env(env_file)
        token = clean_token(os.environ.get("ONEMAP_TOKEN"))
        return jsonify(
            {
                "ok": True,
                "service": "meetup-point-finder",
                "onemap_configured": bool(token) or meetup._has_credentials(),
            }
        )

    @app.after_request
    def no_store(response):
        if request.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    # ------------------------------------------------------------------- api
    @app.get("/api/status")
    def api_status():
        load_env(env_file)
        token = clean_token(os.environ.get("ONEMAP_TOKEN"))
        has_token = bool(token) and not is_placeholder(token)
        expiry = token_expiry(token) if has_token else None
        return jsonify(
            {
                "configured": has_token or meetup._has_credentials(),
                "token_set": has_token,
                "expiry_note": describe_token_expiry(token) if has_token else None,
                "expires_in_seconds": (
                    max(0, expiry - int(time.time())) if expiry else None
                ),
                "editable": _env_writable(env_file),
            }
        )

    @app.post("/api/setup")
    def api_setup():
        data = request.get_json(silent=True) or {}
        token = clean_token(data.get("token"))
        email = str(data.get("email") or "").strip()
        password = str(data.get("password") or "").strip()

        if token:
            if not looks_like_token(token):
                return (
                    jsonify({"error": "That does not look like a OneMap token. Copy the whole value."}),
                    400,
                )
            body = f"# Created by the Meetup Point Finder\nONEMAP_TOKEN={token}\n"
            os.environ["ONEMAP_TOKEN"] = token
            os.environ.pop("ONEMAP_EMAIL", None)
            os.environ.pop("ONEMAP_PASSWORD", None)
        elif email and password:
            if "@" not in email:
                return jsonify({"error": "That does not look like an email address."}), 400
            body = (
                "# Created by the Meetup Point Finder\n"
                f"ONEMAP_EMAIL={email}\n"
                f"ONEMAP_PASSWORD={password}\n"
            )
            os.environ["ONEMAP_EMAIL"] = email
            os.environ["ONEMAP_PASSWORD"] = password
            os.environ.pop("ONEMAP_TOKEN", None)
        else:
            return jsonify({"error": "Enter a token, or an email and password."}), 400

        try:
            env_file.write_text(body, encoding="utf-8")
        except OSError:
            return (
                jsonify(
                    {
                        "error": "This server is configured by its hosting platform, so the "
                        "token cannot be saved from the browser. Add ONEMAP_TOKEN as an "
                        "environment variable (for example in Coolify) and redeploy."
                    }
                ),
                409,
            )
        return jsonify({"ok": True})

    @app.route("/api/center", methods=["POST", "GET"])
    def api_center():
        """Postal codes in, exact middle point out. No routing, so it is fast."""
        started = time.perf_counter()
        if request.method == "GET":
            payload = {key: (values if len(values) > 1 else values[0]) for key, values in request.args.lists()}
        else:
            payload = request.get_json(silent=True)
            if payload is None:
                if request.get_data(cache=True).strip():
                    return (
                        jsonify(
                            {
                                "ok": False,
                                "error": "The request body is not valid JSON. "
                                'Send {"postcodes": ["238801", "310123"]}.',
                            }
                        ),
                        400,
                    )
                payload = {}
            if not isinstance(payload, dict):
                return (
                    jsonify(
                        {
                            "ok": False,
                            "error": 'Send a JSON object such as {"postcodes": ["238801"]}.',
                        }
                    ),
                    400,
                )

        queries = _collect_queries(payload)
        if not queries:
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": 'Give at least one postal code, for example {"postcodes": ["238801"]}.',
                    }
                ),
                400,
            )
        if len(queries) > center_api.MAX_LOOKUPS:
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": f"Please send at most {center_api.MAX_LOOKUPS} postal codes per request.",
                    }
                ),
                400,
            )

        load_env(env_file)
        try:
            api = client()
        except OneMapError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 502

        try:
            resolved = center_api.resolve_queries(api, queries, postal_cache)
        except OneMapError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 502

        body = _center_payload(resolved)
        body["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
        return jsonify(body)

    @app.post("/api/resolve")
    def api_resolve():
        data = request.get_json(silent=True) or {}
        queries = [str(q).strip() for q in (data.get("queries") or []) if str(q).strip()]
        if not queries:
            return jsonify({"error": "Add at least one postal code or address."}), 400
        if len(queries) > 20:
            return jsonify({"error": "That is a lot of friends. Keep it to 20 places."}), 400

        load_env(env_file)
        try:
            api = client()
        except OneMapError as exc:
            return jsonify({"error": str(exc)}), 502

        results = []
        for query in queries:
            cached = postal_cache.get(query.lower())
            if cached is not None:
                candidates = cached
            else:
                try:
                    candidates = center_api.collapse_same_postal(
                        center_api.clean_candidates(api.search(query))
                    )
                except OneMapError as exc:
                    return jsonify({"error": str(exc)}), 502
                postal_cache.put(query.lower(), candidates)

            candidates = _rank(query, candidates)
            postals = meetup.POSTAL_RE.findall(query)
            if postals:
                exact = [c for c in candidates if c.postal in postals]
                candidates = exact or candidates
            candidates = _dedupe(candidates)
            # Several buildings can share one postal code and the same spot;
            # asking the user to choose between them is pointless.
            if len(candidates) > 1 and postals and len({c.postal for c in candidates}) == 1:
                candidates = candidates[:1]

            results.append(
                {"query": query, "candidates": [_place_dict(c) for c in candidates[:8]]}
            )
        return jsonify({"results": results})

    @app.post("/api/meetup")
    def api_meetup():
        data = request.get_json(silent=True) or {}
        pins = data.get("pins") or []
        mode = str(data.get("mode") or "walk").lower()
        if mode not in ROUTE_MODES:
            mode = "walk"
        if not pins:
            return jsonify({"error": "No places to meet at yet."}), 400

        locations = []
        for pin in pins:
            if not _valid_point(pin.get("lat"), pin.get("lng")):
                return jsonify({"error": "A place was missing its coordinates."}), 400
            locations.append(
                {
                    "query": str(pin.get("query") or "friend"),
                    "name": str(pin.get("name") or ""),
                    "address": str(pin.get("address") or ""),
                    "postal": str(pin.get("postal") or ""),
                    "lat": float(pin["lat"]),
                    "lng": float(pin["lng"]),
                }
            )

        load_env(env_file)
        try:
            report = meetup.compute_meeting(
                client(),
                locations,
                route_type=mode,
                snap=bool(data.get("snap", True)),
            )
        except OneMapError as exc:
            return jsonify({"error": str(exc)}), 502
        except meetup.UnknownPlace as exc:
            return jsonify({"error": str(exc)}), 400

        routed = [leg for leg in report["legs"] if leg["distance_m"] is not None]
        report["summary"] = {
            "longest": max(routed, key=lambda leg: leg["distance_m"]) if routed else None,
            "average_m": (
                round(sum(leg["distance_m"] for leg in routed) / len(routed), 1)
                if routed
                else None
            ),
            "routed_count": len(routed),
        }
        return jsonify(report)

    @app.errorhandler(404)
    def not_found(_):
        return jsonify({"error": "Not found"}), 404

    @app.errorhandler(405)
    def bad_method(_):
        return jsonify({"error": "Method not allowed"}), 405

    return app


def find_free_port(start: int = DEFAULT_PORT, attempts: int = 25) -> int:
    for port in range(start, start + attempts):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    return 0  # let the OS pick


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Run the Meetup Point Finder app.")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT") or DEFAULT_PORT))
    parser.add_argument(
        "--host",
        default=os.environ.get("HOST", "127.0.0.1"),
        help="use 0.0.0.0 when running inside a container",
    )
    parser.add_argument("--no-browser", action="store_true", help="do not open a browser")
    args = parser.parse_args(argv)

    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    load_env(BASE_DIR / ".env")
    local = args.host in LOCAL_HOSTS
    port = find_free_port(args.port) if local else args.port
    shown_host = "127.0.0.1" if local else args.host
    url = f"http://{shown_host}:{port}/"

    print("=" * 60)
    print(" Meetup Point Finder")
    print("=" * 60)
    print(f" Open this address in your browser: {url}")
    if local:
        print(" Keep this window open while you use the app.")
        print(" Close this window to stop the app.")
    else:
        print(f" Listening on {args.host}:{port} (proxy mode).")
    print("=" * 60)

    if local and not args.no_browser:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()

    create_app().run(host=args.host, port=port, debug=False, use_reloader=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
