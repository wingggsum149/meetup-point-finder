"""Small OneMap API client used by meetup.py.

Docs: https://www.onemap.gov.sg/apidocs

Every OneMap endpoint now requires an access token. Two ways to supply one:

* ONEMAP_TOKEN      - paste an access token you copied from OneMap (no password
                      is ever stored).
* ONEMAP_EMAIL +
  ONEMAP_PASSWORD   - the client logs in and caches the token in
                      ~/.onemap_token.json.

ONEMAP_TOKEN wins when both are present.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import requests

from geometry import haversine_km

BASE_URL = "https://www.onemap.gov.sg"
DEFAULT_TOKEN_PATH = Path.home() / ".onemap_token.json"
TOKEN_SAFETY_MARGIN_S = 600


class OneMapError(RuntimeError):
    """Raised when OneMap returns something we cannot recover from."""


@dataclass(frozen=True)
class Place:
    name: str
    address: str
    postal: str
    lat: float
    lng: float

    @property
    def coords(self) -> str:
        return f"{self.lat:.6f}, {self.lng:.6f}"


@dataclass(frozen=True)
class Leg:
    distance_m: float
    time_s: float


PLACEHOLDER_VALUES = {
    "you@example.com",
    "your-onemap-password",
    "your-password",
    "changeme",
}


def is_placeholder(value: str | None) -> bool:
    """True for the sample values shipped in .env.example."""
    return (value or "").strip().lower() in PLACEHOLDER_VALUES


def clean_token(value: str | None) -> str:
    """Normalise a pasted token: drop quotes, a Bearer prefix and line breaks."""
    token = (value or "").strip().strip('"').strip("'")
    if token.lower().startswith("bearer "):
        token = token[7:]
    return "".join(token.split())


def looks_like_token(value: str | None) -> bool:
    """OneMap tokens are JWTs: three dot-separated parts starting with eyJ."""
    token = clean_token(value)
    return token.count(".") == 2 and len(token) > 40


def token_expiry(value: str | None) -> int | None:
    """Unix expiry read from the token payload, or None when it has no claim."""
    token = clean_token(value)
    parts = token.split(".")
    if len(parts) < 2:
        return None
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (ValueError, binascii.Error):
        return None
    if not isinstance(claims, dict):
        return None
    try:
        return int(claims["exp"])
    except (KeyError, TypeError, ValueError):
        return None


def describe_token_expiry(value: str | None) -> str | None:
    """Friendly sentence about how long a token still works, or None."""
    expiry = token_expiry(value)
    if expiry is None:
        return None
    remaining = expiry - int(time.time())
    if remaining <= 0:
        return "Your OneMap access token has expired."
    hours = remaining / 3600
    if hours < 1:
        return f"Your OneMap access token expires in about {round(remaining / 60)} minutes."
    if hours < 48:
        return f"Your OneMap access token expires in about {round(hours)} hours."
    return f"Your OneMap access token expires in about {round(hours / 24)} days."


def token_failure_hint(value: str | None) -> str:
    """Why a rejected token might have been rejected."""
    expiry = token_expiry(value)
    if expiry is None:
        return ""
    if expiry <= int(time.time()):
        return " It has expired, so grab a new one."
    return " It has not expired yet, so it was probably copied incompletely."


def load_env(path: str | os.PathLike[str] | None = None) -> None:
    """Load KEY=VALUE pairs from a .env file without overwriting real env vars."""
    env_path = Path(path) if path else Path.cwd() / ".env"
    if not env_path.is_file():
        return
    for raw in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower().startswith("export "):
            line = line[7:].lstrip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ and not is_placeholder(value):
            os.environ[key] = value


def _clean_part(value) -> str:
    """OneMap sometimes sends "NIL" instead of an empty field."""
    text = str(value or "").strip()
    return "" if text.upper() in {"NIL", "NONE", "NULL", "-"} else text


def _json(resp) -> dict:
    try:
        payload = resp.json()
    except ValueError as exc:
        raise OneMapError(f"OneMap returned non-JSON content: {resp.text[:200]}") from exc
    if not isinstance(payload, dict):
        raise OneMapError(f"Unexpected OneMap response: {payload!r:.200}")
    return payload


def _error_text(resp) -> str:
    """Human-readable reason from a OneMap error response."""
    try:
        payload = resp.json()
    except ValueError:
        return resp.text[:200]
    if isinstance(payload, dict):
        reason = payload.get("error") or payload.get("message") or payload.get("status")
        if reason:
            return str(reason)[:300]
    return str(payload)[:300]


class OneMapClient:
    def __init__(
        self,
        email: str | None = None,
        password: str | None = None,
        *,
        token: str | None = None,
        session=None,
        token_path: str | os.PathLike[str] | None = None,
        timeout: float = 25.0,
    ):
        self.email = (email or os.environ.get("ONEMAP_EMAIL") or "").strip()
        self.password = (password or os.environ.get("ONEMAP_PASSWORD") or "").strip()
        if is_placeholder(self.email) or is_placeholder(self.password):
            self.email = self.password = ""
        env_token = clean_token(token if token is not None else os.environ.get("ONEMAP_TOKEN"))
        self.static_token = "" if is_placeholder(env_token) else env_token
        self.session = session or requests.Session()
        self.token_path = Path(token_path) if token_path else DEFAULT_TOKEN_PATH
        self.timeout = timeout
        self._token: str | None = None
        self._auth_lock = threading.Lock()

    # ---------------------------------------------------------------- auth
    def token(self, *, force: bool = False) -> str:
        """Access token, fetched once and reused (safe to call from threads)."""
        if self.static_token:
            return self.static_token
        if not force and self._token:
            return self._token
        with self._auth_lock:
            if self.static_token:
                return self.static_token
            if not force and self._token:
                return self._token
            return self._acquire_token()

    def _acquire_token(self) -> str:
        if not self._token:
            cached = self._read_cached_token()
            if cached:
                self._token = cached
                return cached

        if not self.email or not self.password:
            raise OneMapError(
                "No OneMap access token found. Either paste a token into .env as "
                "ONEMAP_TOKEN=..., or set ONEMAP_EMAIL and ONEMAP_PASSWORD so the app "
                "can fetch one. Register a free account at https://www.onemap.gov.sg/apidocs/"
            )
        try:
            resp = self.session.post(
                f"{BASE_URL}/api/auth/post/getToken",
                json={"email": self.email, "password": self.password},
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise OneMapError(f"Could not reach OneMap to get a token: {exc}") from exc
        if resp.status_code != 200:
            raise OneMapError(
                f"OneMap login failed (HTTP {resp.status_code}): {_error_text(resp)}"
            )
        payload = _json(resp)
        token = payload.get("access_token")
        if not token:
            raise OneMapError(f"OneMap login response had no access_token: {payload!r:.200}")
        try:
            expiry = int(payload.get("expiry_timestamp") or 0)
        except (TypeError, ValueError):
            expiry = 0
        if not expiry:
            expiry = int(time.time()) + 86400
        self._token = str(token)
        self._write_cached_token(str(token), expiry)
        return self._token

    def _read_cached_token(self) -> str | None:
        try:
            data = json.loads(self.token_path.read_text(encoding="utf-8"))
            if int(data.get("expiry", 0)) - TOKEN_SAFETY_MARGIN_S < time.time():
                return None
            token = str(data.get("access_token") or "")
            return token or None
        except (OSError, ValueError, TypeError):
            return None

    def _write_cached_token(self, token: str, expiry: int) -> None:
        try:
            self.token_path.write_text(
                json.dumps({"access_token": token, "expiry": expiry}), encoding="utf-8"
            )
        except OSError:
            pass  # caching is a convenience only

    # ------------------------------------------------------------- transport
    def _raw_get(self, path: str, params: dict, style: str):
        params = dict(params)
        headers = {}
        if style == "header":
            headers["Authorization"] = self.token()
        elif style == "bearer":
            headers["Authorization"] = f"Bearer {self.token()}"
        else:
            params["token"] = self.token()
        try:
            return self.session.get(
                f"{BASE_URL}{path}", params=params, headers=headers, timeout=self.timeout
            )
        except requests.RequestException as exc:
            raise OneMapError(f"Could not reach OneMap ({path}): {exc}") from exc

    def _get(self, path: str, params: dict) -> dict:
        """GET JSON, coping with OneMap's different accepted auth styles."""
        refreshed = False
        detail = ""
        can_relogin = bool(self.email and self.password) and not self.static_token
        for style in ("header", "bearer", "query"):
            resp = self._raw_get(path, params, style)
            if resp.status_code == 200:
                return _json(resp)
            if resp.status_code != 401:
                raise OneMapError(
                    f"OneMap request {path} failed (HTTP {resp.status_code}): {_error_text(resp)}"
                )
            detail = _error_text(resp)
            if not refreshed and can_relogin:
                refreshed = True
                self.token(force=True)  # the cached token may have expired
                resp = self._raw_get(path, params, style)
                if resp.status_code == 200:
                    return _json(resp)
        if self.static_token:
            raise OneMapError(
                "OneMap rejected the access token in ONEMAP_TOKEN (HTTP 401)."
                f"{token_failure_hint(self.static_token)} Log in at "
                "https://www.onemap.gov.sg/apidocs/, copy a fresh token, and replace "
                "the value in .env."
            )
        raise OneMapError(
            "OneMap rejected the access token (HTTP 401). "
            f"Double-check ONEMAP_EMAIL/ONEMAP_PASSWORD in .env. {detail}"
        )

    # --------------------------------------------------------------- queries
    def search(self, query: str) -> list[Place]:
        """Look up a postal code or address. Returns [] when nothing matches."""
        data = self._get(
            "/api/common/elastic/search",
            {
                "searchVal": query,
                "returnGeom": "Y",
                "getAddrDetails": "Y",
                "pageNum": 1,
            },
        )
        results = data.get("results") or []
        if isinstance(results, dict):
            results = [results]

        places: list[Place] = []
        for item in results:
            try:
                lat = float(item["LATITUDE"])
                lng = float(item["LONGITUDE"])
            except (KeyError, TypeError, ValueError):
                continue
            block = _clean_part(item.get("BLK_NO"))
            road = _clean_part(item.get("ROAD_NAME"))
            building = _clean_part(item.get("BUILDING"))
            postal = _clean_part(item.get("POSTAL"))
            fallback = _clean_part(item.get("SEARCHVAL")) or query

            address = " ".join(part for part in (block, road) if part) or building or fallback
            if postal and postal not in address:
                address = f"{address}, Singapore {postal}" if address else f"Singapore {postal}"
            places.append(
                Place(name=building or fallback, address=address, postal=postal, lat=lat, lng=lng)
            )
        return places

    def revgeocode(self, lat: float, lng: float, buffer_m: int = 400) -> Place | None:
        """Nearest address/building to a coordinate, or None if nothing is close."""
        data = self._get(
            "/api/public/revgeocode",
            {
                "location": f"{lat:.6f},{lng:.6f}",
                "buffer": buffer_m,
                "addressType": "All",
            },
        )
        info = data.get("GeocodeInfo")
        if isinstance(info, dict):
            info = [info]
        if not info:
            return None

        best = None
        best_km = float("inf")
        for item in info:
            try:
                plat = float(item["LATITUDE"])
                plng = float(item["LONGITUDE"])
            except (KeyError, TypeError, ValueError):
                continue
            km = haversine_km((lat, lng), (plat, plng))
            if km < best_km:
                block = _clean_part(item.get("BLOCK"))
                road = _clean_part(item.get("ROAD"))
                building = _clean_part(item.get("BUILDINGNAME"))
                postal = _clean_part(item.get("POSTALCODE"))
                address = " ".join(p for p in (block, road) if p) or building
                if postal:
                    address = f"{address}, Singapore {postal}" if address else f"Singapore {postal}"
                best = Place(
                    name=building or address or f"{plat:.5f}, {plng:.5f}",
                    address=address or f"{plat:.5f}, {plng:.5f}",
                    postal=postal,
                    lat=plat,
                    lng=plng,
                )
                best_km = km
        return best

    def route(
        self, start: tuple[float, float], end: tuple[float, float], route_type: str = "walk"
    ) -> Leg:
        """Distance/time of the shortest route between two (lat, lng) points."""
        data = self._get(
            "/api/public/routingsvc/route",
            {
                "start": f"{start[0]:.6f},{start[1]:.6f}",
                "end": f"{end[0]:.6f},{end[1]:.6f}",
                "routeType": route_type,
            },
        )
        summary = data.get("route_summary") or {}
        try:
            return Leg(float(summary["total_distance"]), float(summary["total_time"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise OneMapError(
                f"OneMap could not find a {route_type} route to the meeting point."
            ) from exc
