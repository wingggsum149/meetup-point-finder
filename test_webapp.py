import json
import os
import tempfile
import time
import unittest
from pathlib import Path

import center_api
from geometry import haversine_km
from onemap_client import Leg, OneMapError, Place
from webapp import create_app

PLACES = {
    "238801": [
        Place("Somerset MRT", "1 SOMERSET ROAD, Singapore 238801", "238801", 1.3007, 103.83905)
    ],
    "310123": [
        Place("Toa Payoh", "123 LOR 1 TOA PAYOH, Singapore 310123", "310123", 1.33455, 103.85082)
    ],
    "560123": [
        Place("Ang Mo Kio", "123 ANG MO KIO AVE 3, Singapore 560123", "560123", 1.36986, 103.84552)
    ],
}

AMBIGUOUS = [
    Place("A PLAZA", "1 A ROAD, Singapore 111111", "111111", 1.3, 103.8),
    Place("B PLAZA", "2 B ROAD, Singapore 222222", "222222", 1.31, 103.81),
]


class FakeClient:
    def __init__(self, places=None, reverse=None, fail_route=False, fail_search=None):
        self.places = PLACES if places is None else places
        self.reverse = (
            Place("MIDPOINT CAFE", "5 BRADDELL ROAD, Singapore 359909", "359909", 1.3176, 103.8449)
            if reverse is None
            else reverse
        )
        self.fail_route = fail_route
        self.fail_search = fail_search
        self.calls = []

    def search(self, query):
        self.calls.append(("search", query))
        if self.fail_search:
            raise OneMapError(self.fail_search)
        return self.places.get(query, [])

    def revgeocode(self, lat, lng, buffer_m=400):
        return self.reverse

    def route(self, start, end, route_type="walk"):
        self.calls.append(("route", route_type))
        if self.fail_route:
            raise OneMapError("no route")
        distance = haversine_km(start, end) * 1000 * 1.15
        return Leg(distance_m=distance, time_s=distance / 1.25)


class AppTestCase(unittest.TestCase):
    def setUp(self):
        self._saved = {
            k: os.environ.pop(k, None)
            for k in ("ONEMAP_EMAIL", "ONEMAP_PASSWORD", "ONEMAP_TOKEN")
        }
        self.tmp = tempfile.TemporaryDirectory()
        self.env_path = Path(self.tmp.name) / ".env"
        self.client = FakeClient()
        self.app = create_app(lambda: self.client, env_path=self.env_path)
        self.app.testing = True
        self.http = self.app.test_client()

    def tearDown(self):
        self.tmp.cleanup()
        for key, value in self._saved.items():
            os.environ.pop(key, None)
            if value is not None:
                os.environ[key] = value

    def post(self, path, payload):
        return self.http.post(path, json=payload)

    def pins(self):
        return [
            {"query": "238801", **self._pin("238801")},
            {"query": "310123", **self._pin("310123")},
        ]

    def _pin(self, query):
        place = PLACES[query][0]
        return {
            "name": place.name,
            "address": place.address,
            "postal": place.postal,
            "lat": place.lat,
            "lng": place.lng,
        }


class PageTests(AppTestCase):
    def test_home_page_is_served(self):
        response = self.http.get("/")
        try:
            self.assertEqual(response.status_code, 200)
            body = response.get_data(as_text=True)
            self.assertIn("Meetup Point Finder", body)
            self.assertIn("/static/app.js", body)
        finally:
            response.close()

    def test_stylesheet_is_served(self):
        response = self.http.get("/static/app.css")
        try:
            self.assertEqual(response.status_code, 200)
            self.assertIn("--accent", response.get_data(as_text=True))
        finally:
            response.close()

    def test_unknown_path_returns_json_error(self):
        response = self.http.get("/nope")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json()["error"], "Not found")


class StatusTests(AppTestCase):
    def test_not_configured(self):
        data = self.http.get("/api/status").get_json()
        self.assertFalse(data["configured"])
        self.assertFalse(data["token_set"])

    def test_token_from_env_file_counts_as_configured(self):
        claims = __import__("base64").urlsafe_b64encode(
            json.dumps({"exp": int(time.time()) + 7200}).encode()
        ).decode().rstrip("=")
        token = f"eyJhbGciOiJIUzI1NiJ9.{claims}.signature"
        self.env_path.write_text(f"ONEMAP_TOKEN={token}\n", encoding="utf-8")

        data = self.http.get("/api/status").get_json()
        self.assertTrue(data["configured"])
        self.assertTrue(data["token_set"])
        self.assertGreater(data["expires_in_seconds"], 0)
        self.assertIn("hours", data["expiry_note"])


class SetupTests(AppTestCase):
    def test_saving_a_token_writes_env(self):
        claims = __import__("base64").urlsafe_b64encode(
            json.dumps({"exp": int(time.time()) + 7200}).encode()
        ).decode().rstrip("=")
        token = f"eyJhbGciOiJIUzI1NiJ9.{claims}.signature"

        response = self.post("/api/setup", {"token": f"  {token}\n"})
        self.assertEqual(response.status_code, 200)
        written = self.env_path.read_text(encoding="utf-8")
        self.assertIn(f"ONEMAP_TOKEN={token}", written)
        self.assertNotIn("ONEMAP_PASSWORD", written)

    def test_garbage_token_is_rejected(self):
        response = self.post("/api/setup", {"token": "hello"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("does not look like", response.get_json()["error"])
        self.assertFalse(self.env_path.exists())

    def test_bad_email_is_rejected(self):
        response = self.post("/api/setup", {"email": "nope", "password": "Secret-1"})
        self.assertEqual(response.status_code, 400)

    def test_email_and_password_are_saved(self):
        response = self.post("/api/setup", {"email": "a@b.com", "password": "Secret-1"})
        self.assertEqual(response.status_code, 200)
        written = self.env_path.read_text(encoding="utf-8")
        self.assertIn("ONEMAP_EMAIL=a@b.com", written)
        self.assertIn("ONEMAP_PASSWORD=Secret-1", written)

    def test_empty_payload_is_rejected(self):
        self.assertEqual(self.post("/api/setup", {}).status_code, 400)


class ResolveTests(AppTestCase):
    def test_single_match_is_returned(self):
        data = self.post("/api/resolve", {"queries": ["238801"]}).get_json()
        self.assertEqual(len(data["results"]), 1)
        self.assertEqual(data["results"][0]["query"], "238801")
        candidates = data["results"][0]["candidates"]
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["postal"], "238801")

    def test_multiple_matches_are_returned_for_the_user_to_pick(self):
        self.client.places = {"Ambiguous Road": AMBIGUOUS}
        data = self.post("/api/resolve", {"queries": ["Ambiguous Road"]}).get_json()
        self.assertEqual(len(data["results"][0]["candidates"]), 2)

    def test_unknown_place_returns_no_candidates(self):
        data = self.post("/api/resolve", {"queries": ["999999"]}).get_json()
        self.assertEqual(data["results"][0]["candidates"], [])

    def test_identical_results_for_one_postal_collapse_to_one(self):
        self.client.places = {
            "238801": [
                Place("ION ORCHARD", "2 ORCHARD TURN, Singapore 238801", "238801", 1.3039, 103.8319),
                Place("ORCHARD ROAD", "2 ORCHARD TURN, Singapore 238801", "238801", 1.3039, 103.8319),
            ]
        }
        data = self.post("/api/resolve", {"queries": ["238801"]}).get_json()
        self.assertEqual(len(data["results"][0]["candidates"]), 1)

    def test_best_name_match_is_listed_first(self):
        self.client.places = {
            "Ang Mo Kio Hub": [
                Place("COOLKIDZ LEARNING HUB", "446 ANG MO KIO AVE 10, Singapore 560446", "560446", 1.36, 103.86),
                Place("AMK HUB", "53 ANG MO KIO AVE 3, Singapore 569933", "569933", 1.3694, 103.8476),
            ]
        }
        data = self.post("/api/resolve", {"queries": ["Ang Mo Kio Hub"]}).get_json()
        names = [candidate["name"] for candidate in data["results"][0]["candidates"]]
        self.assertEqual(names, ["AMK HUB", "COOLKIDZ LEARNING HUB"])

    def test_placeholder_names_are_blanked(self):
        self.client.places = {
            "123456": [Place("NIL", "1 SOME ROAD, Singapore 123456", "123456", 1.31, 103.81)]
        }
        data = self.post("/api/resolve", {"queries": ["123456"]}).get_json()
        self.assertEqual(data["results"][0]["candidates"][0]["name"], "")

    def test_empty_query_list_is_rejected(self):
        response = self.post("/api/resolve", {"queries": []})
        self.assertEqual(response.status_code, 400)

    def test_too_many_places_is_rejected(self):
        response = self.post("/api/resolve", {"queries": [str(i) for i in range(30)]})
        self.assertEqual(response.status_code, 400)

    def test_onemap_failure_is_reported(self):
        self.client.fail_search = "OneMap is down"
        response = self.post("/api/resolve", {"queries": ["238801"]})
        self.assertEqual(response.status_code, 502)
        self.assertIn("OneMap is down", response.get_json()["error"])


class MeetupTests(AppTestCase):
    def test_meeting_point_and_summary(self):
        data = self.post("/api/meetup", {"pins": self.pins(), "mode": "walk"}).get_json()

        self.assertIn("meeting", data)
        self.assertEqual(data["meeting_place"]["name"], "MIDPOINT CAFE")
        self.assertLess(data["distance_from_median_m"], 400)
        self.assertEqual(len(data["legs"]), 2)
        self.assertEqual(data["route_type"], "walk")
        self.assertEqual(data["summary"]["routed_count"], 2)
        self.assertIsNotNone(data["summary"]["longest"])
        self.assertGreater(data["summary"]["average_m"], 0)
        self.assertIn("onemap.gov.sg", data["links"]["onemap"])

    def test_mode_is_passed_to_routing(self):
        self.post("/api/meetup", {"pins": self.pins(), "mode": "drive"})
        self.assertIn(("route", "drive"), self.client.calls)

    def test_unknown_mode_falls_back_to_walking(self):
        data = self.post("/api/meetup", {"pins": self.pins(), "mode": "rocket"}).get_json()
        self.assertEqual(data["route_type"], "walk")

    def test_route_failure_still_returns_a_point(self):
        self.client.fail_route = True
        data = self.post("/api/meetup", {"pins": self.pins()}).get_json()
        self.assertTrue(all(leg["distance_m"] is None for leg in data["legs"]))
        self.assertEqual(data["summary"]["routed_count"], 0)
        self.assertIsNone(data["summary"]["longest"])

    def test_bad_coordinates_are_rejected(self):
        pins = [{"query": "x", "lat": 99, "lng": 0}]
        response = self.post("/api/meetup", {"pins": pins})
        self.assertEqual(response.status_code, 400)

    def test_empty_pins_are_rejected(self):
        self.assertEqual(self.post("/api/meetup", {"pins": []}).status_code, 400)

    def test_single_person_still_produces_a_result(self):
        data = self.post("/api/meetup", {"pins": [self.pins()[0]]}).get_json()
        self.assertEqual(len(data["legs"]), 1)


class CenterApiTests(AppTestCase):
    def center(self, payload=None, query_string=None):
        if query_string is not None:
            return self.http.get(f"/api/center?{query_string}")
        return self.post("/api/center", payload or {})

    def test_center_of_two_postal_codes(self):
        response = self.center({"postcodes": ["238801", "310123"]})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()

        self.assertTrue(data["ok"])
        self.assertEqual(data["count"], 2)
        self.assertEqual(len(data["points"]), 2)
        self.assertEqual(data["points"][0]["postal"], "238801")
        self.assertIn("lat_lng", data["center"])

        # Sits between the two points, closer to the median than the average of ends.
        self.assertGreater(data["center"]["lat"], 1.3007)
        self.assertLess(data["center"]["lat"], 1.33455)
        self.assertIn("elapsed_ms", data)

    def test_single_postal_code_returns_that_point(self):
        data = self.center({"postcodes": ["310123"]}).get_json()
        self.assertEqual(data["count"], 1)
        self.assertAlmostEqual(data["center"]["lat"], 1.33455, places=5)
        self.assertAlmostEqual(data["center"]["lng"], 103.85082, places=5)

    def test_unknown_postal_codes_are_reported_not_fatal(self):
        data = self.center({"postcodes": ["238801", "999999"]}).get_json()
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["not_found"], ["999999"])
        self.assertTrue(data["ok"])

    def test_all_unknown_gives_null_center(self):
        response = self.center({"postcodes": ["999999", "888888"]})
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertFalse(data["ok"])
        self.assertIsNone(data["center"])
        self.assertEqual(len(data["not_found"]), 2)

    def test_empty_request_is_rejected(self):
        self.assertEqual(self.center({}).status_code, 400)
        self.assertEqual(self.center({"postcodes": []}).status_code, 400)

    def test_too_many_postal_codes_is_rejected(self):
        many = [str(100000 + i) for i in range(center_api.MAX_LOOKUPS + 1)]
        self.assertEqual(self.center({"postcodes": many}).status_code, 400)

    def test_accepts_aliases_and_comma_strings(self):
        for key in ("postal_codes", "queries", "codes"):
            data = self.center({key: ["238801", "310123"]}).get_json()
            self.assertEqual(data["count"], 2, key)

        data = self.center({"postcodes": "238801, 310123"}).get_json()
        self.assertEqual(data["count"], 2)

    def test_numbers_are_accepted(self):
        data = self.center({"postcodes": [238801, 310123]}).get_json()
        self.assertEqual(data["count"], 2)

    def test_get_variant_with_repeated_parameters(self):
        data = self.center(query_string="postcode=238801&postcode=310123").get_json()
        self.assertEqual(data["count"], 2)

    def test_get_variant_with_comma_list(self):
        data = self.center(query_string="postcodes=238801,310123").get_json()
        self.assertEqual(data["count"], 2)

    def test_repeated_lookups_are_served_from_cache(self):
        first = self.center({"postcodes": ["238801", "310123"]}).get_json()
        searches_after_first = len([c for c in self.client.calls if c[0] == "search"])
        second = self.center({"postcodes": ["238801", "310123"]}).get_json()

        searches_after_second = len([c for c in self.client.calls if c[0] == "search"])
        self.assertEqual(searches_after_first, searches_after_second)
        self.assertEqual(second["cache_hits"], 2)
        self.assertEqual(first["center"], second["center"])

    def test_postal_codes_sharing_one_spot_are_not_called_ambiguous(self):
        self.client.places = {
            "238801": [
                Place("ION ORCHARD", "2 ORCHARD TURN, Singapore 238801", "238801", 1.3039, 103.8319),
                Place("ORCHARD ROAD POST OFFICE", "2 ORCHARD TURN, Singapore 238801", "238801", 1.3040, 103.8320),
            ]
        }
        data = self.center({"postcodes": ["238801"]}).get_json()
        self.assertEqual(data["ambiguous"], [])
        self.assertEqual(data["count"], 1)

    def test_invalid_json_is_explained(self):
        response = self.http.post(
            "/api/center", data="{postcodes: broken", content_type="application/json"
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("not valid JSON", response.get_json()["error"])

    def test_non_object_json_is_rejected(self):
        response = self.http.post("/api/center", json=["238801"])
        self.assertEqual(response.status_code, 400)
        self.assertIn("JSON object", response.get_json()["error"])

    def test_ambiguous_address_is_flagged(self):
        self.client.places = {"Ambiguous Road": AMBIGUOUS}
        data = self.center({"postcodes": ["Ambiguous Road"]}).get_json()
        self.assertEqual(data["ambiguous"], ["Ambiguous Road"])
        self.assertIsNotNone(data["center"])

    def test_bad_postal_code_is_not_used(self):
        data = self.center({"postcodes": ["hello"]}).get_json()
        self.assertIsNone(data["center"])
        self.assertEqual(data["not_found"], ["hello"])

    def test_onemap_failure_returns_502(self):
        self.client.fail_search = "OneMap is down"
        response = self.center({"postcodes": ["238801"]})
        self.assertEqual(response.status_code, 502)
        self.assertIn("OneMap is down", response.get_json()["error"])

    def test_center_matches_the_meetup_endpoint(self):
        center = self.center({"postcodes": ["238801", "310123"]}).get_json()
        report = self.post(
            "/api/meetup", {"pins": self.pins(), "mode": "walk", "snap": False}
        ).get_json()
        self.assertAlmostEqual(center["center"]["lat"], report["meeting"]["lat"], places=6)
        self.assertAlmostEqual(center["center"]["lng"], report["meeting"]["lng"], places=6)


class HealthTests(AppTestCase):
    def test_health_endpoint(self):
        response = self.http.get("/healthz")
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data["ok"])
        self.assertFalse(data["onemap_configured"])

    def test_health_reports_a_configured_token(self):
        os.environ["ONEMAP_TOKEN"] = "eyJhbGciOiJIUzI1NiJ9.eyJleHAiOjE5MDAwMDAwMDB9.sig"
        self.assertTrue(self.http.get("/healthz").get_json()["onemap_configured"])


class PasswordGateTests(AppTestCase):
    def setUp(self):
        super().setUp()
        self._password = os.environ.get("APP_PASSWORD")
        os.environ["APP_PASSWORD"] = "let-me-in"

    def tearDown(self):
        if self._password is None:
            os.environ.pop("APP_PASSWORD", None)
        else:
            os.environ["APP_PASSWORD"] = self._password
        super().tearDown()

    def test_page_requires_login_when_password_is_set(self):
        response = self.http.get("/")
        try:
            self.assertEqual(response.status_code, 401)
            self.assertIn("Basic", response.headers["WWW-Authenticate"])
        finally:
            response.close()

    def test_correct_password_is_allowed(self):
        import base64 as b64

        header = {"Authorization": "Basic " + b64.b64encode(b"me:let-me-in").decode()}
        response = self.http.get("/api/status", headers=header)
        self.assertEqual(response.status_code, 200)

    def test_wrong_password_is_blocked(self):
        import base64 as b64

        header = {"Authorization": "Basic " + b64.b64encode(b"me:nope").decode()}
        self.assertEqual(self.http.get("/api/status", headers=header).status_code, 401)

    def test_health_check_needs_no_password(self):
        self.assertEqual(self.http.get("/healthz").status_code, 200)


class DeploymentTests(AppTestCase):
    def test_status_reports_whether_env_is_editable(self):
        data = self.http.get("/api/status").get_json()
        self.assertIn("editable", data)

    def test_read_only_env_folder_is_reported_and_setup_explains(self):
        locked = Path(self.tmp.name) / "readonly" / ".env"
        self.assertFalse(webapp_env_writable(locked))

        app = create_app(lambda: self.client, env_path=locked, cache=center_api.PostalCache())
        app.testing = True
        client = app.test_client()
        data = client.get("/api/status").get_json()
        self.assertFalse(data["editable"])

        claims = __import__("base64").urlsafe_b64encode(
            json.dumps({"exp": int(time.time()) + 3600}).encode()
        ).decode().rstrip("=")
        response = client.post("/api/setup", json={"token": f"eyJhbGciOiJIUzI1NiJ9.{claims}.sig"})
        self.assertEqual(response.status_code, 409)
        self.assertIn("Coolify", response.get_json()["error"])


def webapp_env_writable(path: Path) -> bool:
    from webapp import _env_writable

    return _env_writable(path)


if __name__ == "__main__":
    unittest.main()
