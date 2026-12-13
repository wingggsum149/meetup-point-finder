"""Fast postal-code -> coordinates lookup and centre point.

This powers ``POST /api/center``. It deliberately does *only* two things:

1. turn each postal code / address into (lat, lng) using OneMap's search API;
2. return the exact middle point of those coordinates.

No routing and no address snapping are involved, so a handful of postal codes
answers in well under a second. Results are cached in memory because the same
postal codes are looked up repeatedly while someone is typing.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from geometry import geometric_median
from onemap_client import OneMapError, Place

MAX_LOOKUPS = 20
MAX_WORKERS = 6
CACHE_TTL_S = 6 * 60 * 60
CACHE_MAX_ITEMS = 4000


class PostalCache:
    """Thread-safe in-memory cache of OneMap search results."""

    def __init__(self, ttl_s: float = CACHE_TTL_S, max_items: int = CACHE_MAX_ITEMS):
        self.ttl_s = ttl_s
        self.max_items = max_items
        self._store: dict[str, tuple[float, list[Place]]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> list[Place] | None:
        with self._lock:
            entry = self._store.get(key)
            if not entry:
                return None
            expires, value = entry
            if expires < time.time():
                self._store.pop(key, None)
                return None
            return value

    def put(self, key: str, value: list[Place]) -> None:
        with self._lock:
            if len(self._store) >= self.max_items:
                now = time.time()
                for stale in [k for k, (exp, _) in self._store.items() if exp < now]:
                    self._store.pop(stale, None)
                if len(self._store) >= self.max_items:
                    # Drop the entry that expires soonest; good enough here.
                    oldest = min(self._store, key=lambda k: self._store[k][0])
                    self._store.pop(oldest, None)
            self._store[key] = (time.time() + self.ttl_s, value)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()


@dataclass
class Resolved:
    """One postal code / address and where it landed."""

    query: str
    place: Place | None
    alternatives: int = 0
    from_cache: bool = False

    @property
    def ambiguous(self) -> bool:
        return self.alternatives > 1


def clean_candidates(candidates: list[Place]) -> list[Place]:
    """Drop duplicates that sit on the same spot."""
    seen = set()
    unique = []
    for place in candidates:
        key = (place.postal, round(place.lat, 4), round(place.lng, 4))
        if key in seen:
            continue
        seen.add(key)
        unique.append(place)
    return unique


def collapse_same_postal(candidates: list[Place]) -> list[Place]:
    """One postal code means one location, even if several buildings sit there."""
    postals = {place.postal for place in candidates if place.postal}
    if len(candidates) > 1 and len(postals) == 1:
        return candidates[:1]
    return candidates


def resolve_queries(client, queries: list[str], cache: PostalCache | None = None) -> list[Resolved]:
    """Look several queries up at once, reusing cached results when possible."""
    cache = cache or PostalCache()
    unique: list[str] = []
    seen = set()
    for query in queries:
        key = query.strip().lower()
        if key and key not in seen:
            seen.add(key)
            unique.append(query.strip())

    pending: list[str] = []
    resolved: dict[str, Resolved] = {}
    for query in unique:
        cached = cache.get(query.lower())
        if cached is not None:
            resolved[query] = _pick(query, cached, from_cache=True)
        else:
            pending.append(query)

    if pending and client is not None:
        # Warm the token once so parallel workers do not all log in.
        token = getattr(client, "token", None)
        if callable(token):
            try:
                token()
            except OneMapError:
                pass  # the search call below will report the real problem
        workers = min(MAX_WORKERS, len(pending))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            outcomes = list(pool.map(lambda q: _search(client, q), pending))
        for query, (places, error) in zip(pending, outcomes):
            if error is not None:
                raise error
            cache.put(query.lower(), places)
            resolved[query] = _pick(query, places)

    return [resolved[query] for query in unique]


def _search(client, query: str):
    try:
        return collapse_same_postal(clean_candidates(client.search(query))), None
    except OneMapError as exc:  # reported by the caller
        return [], exc


def _pick(query: str, candidates: list[Place], *, from_cache: bool = False) -> Resolved:
    if not candidates:
        return Resolved(query=query, place=None, from_cache=from_cache)
    best = _best_match(query, candidates)
    return Resolved(
        query=query,
        place=best,
        alternatives=len(candidates),
        from_cache=from_cache,
    )


def _best_match(query: str, candidates: list[Place]) -> Place:
    """Prefer a result whose name matches the search text, then the first one."""
    tokens = [token for token in query.lower().split() if token]
    if not tokens or len(candidates) == 1:
        return candidates[0]

    def matches(place: Place) -> int:
        name = (place.name or "").lower()
        return sum(1 for token in tokens if token in name)

    if not any(matches(place) for place in candidates):
        return candidates[0]
    return min(candidates, key=lambda place: (-matches(place), len(place.name or "")))


def center_of(points: list[tuple[float, float]]) -> tuple[float, float]:
    """Exact middle point: the geometric median (minimises total distance)."""
    return geometric_median(points)


def centroid_of(points: list[tuple[float, float]]) -> tuple[float, float]:
    """Plain average of the coordinates, for reference."""
    return (
        sum(p[0] for p in points) / len(points),
        sum(p[1] for p in points) / len(points),
    )
