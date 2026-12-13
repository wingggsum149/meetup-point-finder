"""Great-circle helpers and the geometric median solver."""

from __future__ import annotations

import math

EARTH_RADIUS_KM = 6371.0088


def haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Great-circle distance in kilometres between two (lat, lng) points."""
    lat1, lng1 = math.radians(a[0]), math.radians(a[1])
    lat2, lng2 = math.radians(b[0]), math.radians(b[1])
    dlat = lat2 - lat1
    dlng = lng2 - lng1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlng / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(h)))


def geometric_median(
    points: list[tuple[float, float]],
    tolerance: float = 1e-9,
    max_iterations: int = 1000,
) -> tuple[float, float]:
    """Point that minimises the sum of distances to all ``points``.

    Weiszfeld's algorithm run in a local equirectangular projection, which is
    accurate to well under a metre across a city.
    """
    pts = [(float(lat), float(lng)) for lat, lng in points]
    if not pts:
        raise ValueError("geometric_median needs at least one point")
    if len(pts) == 1:
        return pts[0]

    ref_lat = sum(p[0] for p in pts) / len(pts)
    km_per_deg_lat = 110.574
    km_per_deg_lng = 111.320 * math.cos(math.radians(ref_lat))

    xs = [lng * km_per_deg_lng for _, lng in pts]
    ys = [lat * km_per_deg_lat for lat, _ in pts]

    x = sum(xs) / len(xs)
    y = sum(ys) / len(ys)
    for _ in range(max_iterations):
        num_x = num_y = den = 0.0
        coincident: tuple[float, float] | None = None
        for px, py in zip(xs, ys):
            d = math.hypot(x - px, y - py)
            if d < 1e-12:
                coincident = (px, py)
                break
            weight = 1.0 / d
            num_x += px * weight
            num_y += py * weight
            den += weight
        if coincident is not None:
            # The iterate sits on a sample point, which is then the optimum.
            x, y = coincident
            break
        new_x = num_x / den
        new_y = num_y / den
        shift = math.hypot(new_x - x, new_y - y)
        x, y = new_x, new_y
        if shift < tolerance:
            break

    return (y / km_per_deg_lat, x / km_per_deg_lng)
