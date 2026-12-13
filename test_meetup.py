import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from unittest import mock

import meetup
import base64
from pathlib import Path

from geometry import geometric_median, haversine_km
from meetup import find_meeting, main, parse_queries
from onemap_client import (
    Leg,
    OneMapClient,
    OneMapError,
    Place,
    clean_token,
    describe_token_expiry,
    load_env,
    looks_like_token,
    token_expiry,
)


class StubResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload
        self.text = "" if payload is None else json.dumps(payload)

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class StubSession:
    """Mimics requests.Session for the two verbs OneMapClient uses."""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append(("GET", url, dict(params or {}), dict(headers or {})))
        return self.handler("GET", url, dict(params or {}), dict(headers or {}))

    def post(self, url, json=None, timeout=None):
        self.calls.append(("POST", url, dict(json or {}), {}))
        return self.handler("POST", url, dict(json or {}), {})


SEARCH_PAYLOAD = {
    "found": 2,
    "results": [
        {
            "SEARCHVAL": "238801",
            "BLK_NO": "1",
            "ROAD_NAME": "SOMERSET ROAD",
            "BUILDING": "SOMERSET MRT",
            "POSTAL": "238801",
            "LATITUDE": "1.299600",
            "LONGITUDE": "103.838500",
        },
        {
            "SEARCHVAL": "SOMERSET ROAD",
            "BLK_NO": "9",
            "ROAD_NAME": "SOMERSET ROAD",
            "BUILDING": "",
            "POSTAL": "238163",
            "LATITUDE": "1.300100",
            "LONGITUDE": "103.839000",
        },
    ],
}


def make_client(handler, directory):
    return OneMapClient(
        "user@example.com",
        "secret",
        session=StubSession(handler),
        token_path=Path(directory) / "token.json",
    )


class GeometryTests(unittest.TestCase):
    def test_haversine_one_degree_latitude(self):
        self.assertAlmostEqual(haversine_km((1.0, 103.0), (2.0, 103.0)), 111.195, delta=0.5)

    def test_single_point_is_returned(self):
        self.assertEqual(geometric_median([(1.3, 103.8)]), (1.3, 103.8))

    def test_symmetric_points_meet_in_the_middle(self):
        points = [(1.32, 103.84), (1.32, 103.86), (1.34, 103.84), (1.34, 103.86)]
        centre = geometric_median(points)
        self.assertLess(haversine_km(centre, (1.33, 103.85)), 0.05)

    def test_collinear_points_centre_on_the_middle_point(self):
        points = [(1.30, 103.80), (1.30, 103.85), (1.30, 103.90)]
        centre = geometric_median(points)
        self.assertLess(haversine_km(centre, (1.30, 103.85)), 0.05)

    def test_median_beats_centroid_for_uneven_points(self):
        points = [(1.30, 103.80), (1.31, 103.81), (1.45, 103.95)]
        median = geometric_median(points)
        centroid = (
            sum(p[0] for p in points) / len(points),
            sum(p[1] for p in points) / len(points),
        )
        median_total = sum(haversine_km(median, p) for p in points)
        centroid_total = sum(haversine_km(centroid, p) for p in points)
        self.assertLessEqual(median_total, centroid_total + 1e-9)

    def test_duplicate_points_are_handled(self):
        centre = geometric_median([(1.3, 103.8), (1.3, 103.8), (1.3, 103.8)])
        self.assertLess(haversine_km(centre, (1.3, 103.8)), 1e-6)


class QueryParsingTests(unittest.TestCase):
    def test_dedupes_and_skips_comments(self):
        self.assertEqual(
            parse_queries(["238801", "  238801 ", "# note", "", "Orchard Road"]),
            ["238801", "Orchard Road"],
        )

    def test_splits_comma_separated_postal_codes(self):
        self.assertEqual(parse_queries(["238801, 310123"]), ["238801", "310123"])

    def test_keeps_commas_inside_addresses(self):
        self.assertEqual(
            parse_queries(["Blk 1, Somerset Road"]), ["Blk 1, Somerset Road"]
        )

    def test_accepts_multiline_text(self):
        self.assertEqual(parse_queries(["238801\n310123"]), ["238801", "310123"])


class ClientTests(unittest.TestCase):
    def test_search_parses_results_and_sends_token(self):
        session_holder = {}

        def handler(method, url, payload, headers):
            if method == "POST":
                session_holder["login"] = payload
                return StubResponse(200, {"access_token": "T0KEN", "expiry_timestamp": int(time.time()) + 3600})
            session_holder["auth"] = headers.get("Authorization")
            session_holder["params"] = payload
            return StubResponse(200, SEARCH_PAYLOAD)

        with tempfile.TemporaryDirectory() as tmp:
            client = make_client(handler, tmp)
            places = client.search("238801")

        self.assertEqual(len(places), 2)
        self.assertEqual(places[0].address, "1 SOMERSET ROAD, Singapore 238801")
        self.assertAlmostEqual(places[0].lat, 1.2996)
        self.assertAlmostEqual(places[0].lng, 103.8385)
        self.assertEqual(session_holder["login"]["email"], "user@example.com")
        self.assertEqual(session_holder["auth"], "T0KEN")
        self.assertEqual(session_holder["params"]["returnGeom"], "Y")

    def test_falls_back_when_authorization_header_is_rejected(self):
        def handler(method, url, payload, headers):
            if method == "POST":
                return StubResponse(200, {"access_token": "ABC", "expiry_timestamp": int(time.time()) + 3600})
            if headers.get("Authorization") == "Bearer ABC":
                return StubResponse(200, SEARCH_PAYLOAD)
            return StubResponse(401, {"message": "Unauthorized"})

        with tempfile.TemporaryDirectory() as tmp:
            client = make_client(handler, tmp)
            places = client.search("238801")

        self.assertEqual(len(places), 2)

    def test_token_is_cached_between_clients(self):
        def handler(method, url, payload, headers):
            if method == "POST":
                return StubResponse(200, {"access_token": "CACHED", "expiry_timestamp": int(time.time()) + 3600})
            return StubResponse(200, SEARCH_PAYLOAD)

        with tempfile.TemporaryDirectory() as tmp:
            make_client(handler, tmp).search("238801")

            def no_login(method, url, payload, headers):
                if method == "POST":
                    raise AssertionError("should reuse the cached token")
                return StubResponse(200, SEARCH_PAYLOAD)

            client = make_client(no_login, tmp)
            self.assertEqual(len(client.search("238801")), 2)

    def test_search_cleans_nil_placeholders(self):
        payload = {
            "results": [
                {
                    "SEARCHVAL": "TAMPINES MALL",
                    "BLK_NO": "NIL",
                    "ROAD_NAME": "NIL",
                    "BUILDING": "TAMPINES MALL",
                    "POSTAL": "",
                    "LATITUDE": "1.3533",
                    "LONGITUDE": "103.9451",
                }
            ]
        }

        def handler(method, url, payload_in, headers):
            if method == "POST":
                return StubResponse(
                    200, {"access_token": "T", "expiry_timestamp": int(time.time()) + 3600}
                )
            return StubResponse(200, payload)

        with tempfile.TemporaryDirectory() as tmp:
            places = make_client(handler, tmp).search("Tampines Mall")

        self.assertEqual(places[0].name, "TAMPINES MALL")
        self.assertEqual(places[0].address, "TAMPINES MALL")

    def test_route_reads_summary(self):
        def handler(method, url, payload, headers):
            if method == "POST":
                return StubResponse(200, {"access_token": "T", "expiry_timestamp": int(time.time()) + 3600})
            self.assertEqual(payload["routeType"], "walk")
            self.assertEqual(payload["start"], "1.300000,103.800000")
            return StubResponse(200, {"route_summary": {"total_distance": 1250, "total_time": 900}})

        with tempfile.TemporaryDirectory() as tmp:
            leg = make_client(handler, tmp).route((1.3, 103.8), (1.31, 103.81))
        self.assertEqual(leg, Leg(1250.0, 900.0))

    def test_route_error_is_reported(self):
        def handler(method, url, payload, headers):
            if method == "POST":
                return StubResponse(200, {"access_token": "T", "expiry_timestamp": int(time.time()) + 3600})
            return StubResponse(200, {"error": "no route"})

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(OneMapError):
                make_client(handler, tmp).route((1.3, 103.8), (1.31, 103.81))

    def test_revgeocode_returns_the_closest_match(self):
        def handler(method, url, payload, headers):
            if method == "POST":
                return StubResponse(200, {"access_token": "T", "expiry_timestamp": int(time.time()) + 3600})
            return StubResponse(
                200,
                {
                    "GeocodeInfo": [
                        {"BLOCK": "50", "ROAD": "FAR ROAD", "POSTALCODE": "111111",
                         "LATITUDE": "1.3200", "LONGITUDE": "103.8500"},
                        {"BLOCK": "10", "ROAD": "NEAR ROAD", "POSTALCODE": "222222",
                         "LATITUDE": "1.3305", "LONGITUDE": "103.8470"},
                    ]
                },
            )

        with tempfile.TemporaryDirectory() as tmp:
            place = make_client(handler, tmp).revgeocode(1.33, 103.847, buffer_m=300)
        self.assertEqual(place.postal, "222222")
        self.assertEqual(place.address, "10 NEAR ROAD, Singapore 222222")


class FakeClient:
    def __init__(self, places, reverse=None, route_fails=False):
        self.places = places
        self.reverse = reverse
        self.route_fails = route_fails

    def search(self, query):
        return self.places.get(query, [])

    def revgeocode(self, lat, lng, buffer_m=400):
        return self.reverse

    def route(self, start, end, route_type="walk"):
        if self.route_fails:
            raise OneMapError("routing unavailable")
        distance = haversine_km(start, end) * 1000 * 1.15
        return Leg(distance_m=distance, time_s=distance / 1.25)


class TokenTests(unittest.TestCase):
    def make_jwt(self, exp: int | None = None) -> str:
        claims = {} if exp is None else {"exp": exp}
        payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        return f"eyJhbGciOiJIUzI1NiJ9.{payload}.c2lnbmF0dXJlLXNpZ25hdHVyZQ"

    def test_clean_token_strips_wrapping(self):
        self.assertEqual(clean_token('  "Bearer abc.def.ghi"\n'), "abc.def.ghi")
        self.assertEqual(clean_token("abc.\ndef.ghi"), "abc.def.ghi")

    def test_looks_like_token(self):
        self.assertTrue(looks_like_token(self.make_jwt()))
        self.assertFalse(looks_like_token("short"))
        self.assertFalse(looks_like_token("a.b"))

    def test_expiry_is_read_from_the_payload(self):
        future = int(time.time()) + 7200
        self.assertEqual(token_expiry(self.make_jwt(future)), future)
        self.assertIsNone(token_expiry(self.make_jwt()))
        self.assertIsNone(token_expiry("not-a-jwt"))
        self.assertIn("hours", describe_token_expiry(self.make_jwt(future)))
        self.assertIn("expired", describe_token_expiry(self.make_jwt(int(time.time()) - 60)))

    def test_access_token_is_used_without_logging_in(self):
        token = self.make_jwt(int(time.time()) + 3600)

        def handler(method, url, payload, headers):
            if method == "POST":
                raise AssertionError("must not log in when a token is supplied")
            self.assertEqual(headers.get("Authorization"), token)
            return StubResponse(200, SEARCH_PAYLOAD)

        with tempfile.TemporaryDirectory() as tmp:
            client = OneMapClient(
                session=StubSession(handler), token_path=Path(tmp) / "token.json", token=token
            )
            self.assertEqual(len(client.search("238801")), 2)

    def test_expired_token_gives_a_clear_message(self):
        calls = []

        def handler(method, url, payload, headers):
            calls.append(method)
            return StubResponse(401, {"message": "Unauthorized"})

        token = self.make_jwt(int(time.time()) - 60)
        with tempfile.TemporaryDirectory() as tmp:
            client = OneMapClient(
                session=StubSession(handler), token_path=Path(tmp) / "token.json", token=token
            )
            with self.assertRaises(OneMapError) as ctx:
                client.search("238801")

        message = str(ctx.exception)
        self.assertIn("ONEMAP_TOKEN", message)
        self.assertIn("expired", message)
        self.assertNotIn("POST", calls)

    def test_rejected_token_that_is_not_expired_is_not_called_expired(self):
        calls = []

        def handler(method, url, payload, headers):
            calls.append(method)
            return StubResponse(401, {"message": "Unauthorized"})

        future = int(time.time()) + 3 * 86400
        with tempfile.TemporaryDirectory() as tmp:
            client = OneMapClient(
                session=StubSession(handler),
                token_path=Path(tmp) / "token.json",
                token=self.make_jwt(future),
            )
            with self.assertRaises(OneMapError) as ctx:
                client.search("238801")

        message = str(ctx.exception)
        self.assertIn("copied incompletely", message)
        self.assertNotIn("has expired", message)


class EnvTests(unittest.TestCase):
    def setUp(self):
        self._saved = {
            k: os.environ.pop(k, None)
            for k in ("ONEMAP_EMAIL", "ONEMAP_PASSWORD", "ONEMAP_TOKEN")
        }

    def tearDown(self):
        for key, value in self._saved.items():
            os.environ.pop(key, None)
            if value is not None:
                os.environ[key] = value

    def write_env(self, directory, body):
        path = Path(directory) / ".env"
        path.write_text(body, encoding="utf-8")
        return path

    def test_placeholder_values_are_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write_env(
                tmp, "ONEMAP_EMAIL=you@example.com\nONEMAP_PASSWORD=your-onemap-password\n"
            )
            load_env(path)
            self.assertIsNone(os.environ.get("ONEMAP_EMAIL"))
            self.assertIsNone(os.environ.get("ONEMAP_PASSWORD"))
            self.assertFalse(OneMapClient().email)

    def test_real_values_are_loaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write_env(tmp, 'ONEMAP_EMAIL="a@b.com"\nONEMAP_PASSWORD=Secret-1\n')
            load_env(path)
            self.assertEqual(os.environ["ONEMAP_EMAIL"], "a@b.com")
            self.assertEqual(os.environ["ONEMAP_PASSWORD"], "Secret-1")

    def test_access_token_is_loaded_from_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write_env(tmp, 'ONEMAP_TOKEN="abc.def.ghi"\n')
            load_env(path)
            self.assertEqual(os.environ["ONEMAP_TOKEN"], "abc.def.ghi")
            self.assertEqual(OneMapClient().static_token, "abc.def.ghi")


class SetupTests(unittest.TestCase):
    def setUp(self):
        self._saved = {
            k: os.environ.pop(k, None)
            for k in ("ONEMAP_EMAIL", "ONEMAP_PASSWORD", "ONEMAP_TOKEN")
        }
        self._cwd = os.getcwd()

    def tearDown(self):
        os.chdir(self._cwd)
        for key, value in self._saved.items():
            os.environ.pop(key, None)
            if value is not None:
                os.environ[key] = value

    def fake_tty(self):
        stream = io.StringIO()
        stream.isatty = lambda: True
        return stream

    def make_token(self):
        claims = base64.urlsafe_b64encode(json.dumps({"exp": int(time.time()) + 3600}).encode())
        return f"eyJhbGciOiJIUzI1NiJ9.{claims.decode().rstrip('=')}.signature-part-here"

    def test_choosing_a_token_saves_only_the_token(self):
        token = self.make_token()
        with tempfile.TemporaryDirectory() as tmp:
            os.chdir(tmp)
            try:
                with (
                    mock.patch("sys.stdin", self.fake_tty()),
                    mock.patch("builtins.input", lambda prompt="": "1"),
                    mock.patch("meetup.getpass.getpass", lambda prompt="": token),
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    meetup.ensure_credentials()
                written = Path(".env").read_text(encoding="utf-8")
            finally:
                os.chdir(self._cwd)

        self.assertIn(f"ONEMAP_TOKEN={token}", written)
        self.assertNotIn("ONEMAP_PASSWORD", written)
        self.assertEqual(os.environ["ONEMAP_TOKEN"], token)

    def test_nothing_is_asked_when_a_token_is_already_set(self):
        os.environ["ONEMAP_TOKEN"] = self.make_token()
        with (
            mock.patch("sys.stdin", self.fake_tty()),
            mock.patch("builtins.input", side_effect=AssertionError("should not prompt")),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            meetup.ensure_credentials()


class CliTests(unittest.TestCase):
    def setUp(self):
        # Isolate from any real .env and credentials on the machine.
        self._cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)
        self._saved = {
            k: os.environ.pop(k, None)
            for k in ("ONEMAP_EMAIL", "ONEMAP_PASSWORD", "ONEMAP_TOKEN")
        }

    def tearDown(self):
        os.chdir(self._cwd)
        self._tmp.cleanup()
        for key, value in self._saved.items():
            os.environ.pop(key, None)
            if value is not None:
                os.environ[key] = value

    def build_client(self, **kwargs):
        places = {
            "238801": [Place("Somerset MRT", "1 SOMERSET ROAD, Singapore 238801", "238801", 1.2996, 103.8385)],
            "310123": [Place("Toa Payoh", "123 LOR 1 TOA PAYOH, Singapore 310123", "310123", 1.3345, 103.8495)],
            "560123": [Place("AMK", "123 ANG MO KIO AVE 3, Singapore 560123", "560123", 1.3695, 103.8455)],
        }
        if "reverse" not in kwargs:
            kwargs["reverse"] = Place("MRT EXIT B", "77 BRADDELL ROAD, Singapore 359909", "359909", 1.3340, 103.8480)
        return FakeClient(places, **kwargs)

    def test_finds_meeting_point_and_reports_walking(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["238801", "310123", "560123"], client=self.build_client())
        text = out.getvalue()

        self.assertEqual(code, 0)
        self.assertIn("Meeting point", text)
        self.assertIn("MRT EXIT B", text)
        self.assertIn("1.334000, 103.848000", text)
        self.assertIn("Walking distance to the meeting point", text)
        self.assertIn("Longest", text)
        self.assertIn("onemap.gov.sg", text)

    def test_json_output(self):
        near = Place("MIDPOINT CAFE", "5 BRADDELL ROAD, Singapore 359909", "359909", 1.3170, 103.8440)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = main(["--json", "238801", "310123"], client=self.build_client(reverse=near))
        payload = json.loads(out.getvalue())
        self.assertEqual(code, 0)
        self.assertAlmostEqual(payload["median"]["lat"], 1.31705, places=5)
        self.assertAlmostEqual(payload["meeting"]["lat"], 1.317, places=5)
        self.assertTrue(payload["snapped"])
        self.assertEqual(len(payload["legs"]), 2)
        self.assertIn("onemap.gov.sg", payload["links"]["onemap"])

    def test_distant_address_does_not_move_the_meeting_point(self):
        far = Place("FAR AWAY", "99 CHANGI ROAD, Singapore 419999", "419999", 1.40, 103.95)
        report = find_meeting(self.build_client(reverse=far), ["238801", "310123"])
        self.assertIsNone(report["meeting_place"])
        self.assertEqual(report["meeting"], report["median"])
        self.assertTrue(report["snap_requested"])

    def test_a_file_path_on_the_command_line_is_read_as_a_list(self):
        with tempfile.TemporaryDirectory() as tmp:
            places_file = Path(tmp) / "places.txt"
            places_file.write_text("238801\n# comment\n310123\n", encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = main([str(places_file)], client=self.build_client())
        self.assertEqual(code, 0)
        self.assertIn("Resolved 2 location(s)", out.getvalue())

    def test_exact_flag_skips_snapping(self):
        report = find_meeting(self.build_client(), ["238801", "310123"], snap=False)
        self.assertIsNone(report["meeting_place"])
        self.assertEqual(report["meeting"], report["median"])

    def test_route_failures_still_produce_a_meeting_point(self):
        report = find_meeting(self.build_client(route_fails=True), ["238801", "310123"])
        self.assertTrue(all(leg["distance_m"] is None for leg in report["legs"]))
        self.assertTrue(all(leg["straight_line_m"] > 0 for leg in report["legs"]))

    def test_unknown_query_fails_loudly(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = main(["999999"], client=self.build_client())
        self.assertEqual(code, 1)
        self.assertIn("999999", err.getvalue())


if __name__ == "__main__":
    unittest.main()
