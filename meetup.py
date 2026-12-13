#!/usr/bin/env python3
"""Find a fair meeting point for several Singapore postal codes / addresses.

Usage:
    py meetup.py 238801 310123 "Blk 1 Somerset Road"
    py meetup.py -f places.txt
    py meetup.py            # interactive prompt

The meeting point is the geometric median: the spot that minimises the total
walking distance for everyone. It is then snapped to the nearest address so the
friends know where to actually stand.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import sys
import time
from dataclasses import asdict
from pathlib import Path

from geometry import geometric_median, haversine_km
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

POSTAL_RE = re.compile(r"(?<!\d)\d{6}(?!\d)")
EXACT_POSTAL_RE = re.compile(r"\d{6}")


class UnknownPlace(LookupError):
    """Raised when a query matches nothing in OneMap."""


# --------------------------------------------------------------------- input
def parse_queries(lines) -> list[str]:
    """Clean input lines, expand postal-code lists and de-duplicate in order."""
    queries: list[str] = []
    seen: set[str] = set()
    for raw in lines:
        for line in str(raw).splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.split(",") if p.strip()]
            if len(parts) > 1 and all(EXACT_POSTAL_RE.fullmatch(p) for p in parts):
                candidates = parts
            else:
                candidates = [line.strip(", ")]
            for query in candidates:
                key = re.sub(r"\s+", "", query).upper()
                if key and key not in seen:
                    seen.add(key)
                    queries.append(query)
    return queries


def prompt_queries() -> list[str]:
    print("Enter postal codes or addresses, one per line. Blank line to finish.")
    lines = []
    while True:
        try:
            line = input("  > ")
        except EOFError:
            break
        if not line.strip():
            break
        lines.append(line)
    return lines


def interactive_pick(query: str, candidates: list[Place]) -> Place:
    shown = candidates[:10]
    print(f'\n"{query}" matched {len(candidates)} places:')
    for index, place in enumerate(shown, 1):
        print(f"  {index}. {place.address}  ({place.lat:.5f}, {place.lng:.5f})")
    while True:
        try:
            answer = input(f"  Choose 1-{len(shown)} [1]: ").strip() or "1"
        except EOFError:
            return shown[0]
        if answer.isdigit() and 1 <= int(answer) <= len(shown):
            return shown[int(answer) - 1]
        print("  Please enter a number from the list.")


def resolve(client, query: str, choose=None) -> Place:
    candidates = client.search(query)
    if not candidates:
        raise UnknownPlace(f'OneMap found nothing for "{query}".')

    postals = POSTAL_RE.findall(query)
    if postals:
        exact = [c for c in candidates if c.postal in postals]
        candidates = exact or candidates

    if len(candidates) > 1 and choose is not None:
        return choose(query, candidates)
    return candidates[0]


# ------------------------------------------------------------------ meeting
def compute_meeting(
    client,
    locations: list[dict],
    *,
    route_type: str = "walk",
    snap: bool = True,
    snap_radius_m: int = 400,
    routes: bool = True,
) -> dict:
    """Meeting point for already-resolved locations ([{query, name, ..., lat, lng}])."""
    if not locations:
        raise UnknownPlace("No locations given.")

    median = geometric_median([(item["lat"], item["lng"]) for item in locations])

    meeting_place = None
    if snap:
        try:
            found = client.revgeocode(median[0], median[1], buffer_m=snap_radius_m)
        except OneMapError:
            found = None
        if found and haversine_km(median, (found.lat, found.lng)) * 1000 <= snap_radius_m:
            meeting_place = found

    meeting = (meeting_place.lat, meeting_place.lng) if meeting_place else median
    snap_distance_m = haversine_km(median, meeting) * 1000 if meeting_place else None

    legs = []
    for item in locations:
        start = (item["lat"], item["lng"])
        straight_line_m = haversine_km(start, meeting) * 1000
        leg = None
        if routes:
            try:
                leg = client.route(start, meeting, route_type=route_type)
            except OneMapError:
                leg = None
        legs.append(
            {
                "query": item["query"],
                "distance_m": round(leg.distance_m, 1) if leg else None,
                "time_s": round(leg.time_s, 1) if leg else None,
                "straight_line_m": round(straight_line_m, 1),
            }
        )

    return {
        "locations": locations,
        "median": {"lat": median[0], "lng": median[1]},
        "meeting": {"lat": meeting[0], "lng": meeting[1]},
        "meeting_place": asdict(meeting_place) if meeting_place else None,
        "distance_from_median_m": round(snap_distance_m, 1) if snap_distance_m is not None else None,
        "snapped": bool(meeting_place),
        "snap_requested": snap,
        "route_type": route_type,
        "legs": legs,
        "links": {
            "onemap": onemap_link(meeting),
            "google_maps": google_maps_link(meeting),
        },
    }


def find_meeting(
    client,
    queries: list[str],
    *,
    route_type: str = "walk",
    snap: bool = True,
    snap_radius_m: int = 400,
    routes: bool = True,
    choose=None,
) -> dict:
    locations = []
    for query in queries:
        place = resolve(client, query, choose=choose)
        locations.append({"query": query, **asdict(place)})
    return compute_meeting(
        client,
        locations,
        route_type=route_type,
        snap=snap,
        snap_radius_m=snap_radius_m,
        routes=routes,
    )


def onemap_link(point: tuple[float, float]) -> str:
    return f"https://www.onemap.gov.sg/?lat={point[0]:.6f}&lng={point[1]:.6f}"


def google_maps_link(point: tuple[float, float]) -> str:
    return f"https://www.google.com/maps/search/?api=1&query={point[0]:.6f},{point[1]:.6f}"


# ----------------------------------------------------------------- printing
def _clip(text: str, width: int) -> str:
    return text if len(text) <= width else text[: width - 3] + "..."


def _km(metres: float | None) -> str:
    return "n/a" if metres is None else f"{metres / 1000:.2f} km"


def _time(seconds: float | None) -> str:
    return "n/a" if seconds is None else f"{max(1, round(seconds / 60))} min"


def print_report(report: dict, out=print) -> None:
    locations = report["locations"]
    meeting = report["meeting"]
    median = report["median"]
    route_type = report["route_type"]

    out(f"Resolved {len(locations)} location(s)")
    in_width = min(24, max(len("Input"), *(len(i["query"]) for i in locations)))
    out(f"  {'#':<2} {'Input':<{in_width}}  {'Matched place':<52}  Coordinates")
    for index, item in enumerate(locations, 1):
        place = f"{item['name']} - {item['address']}" if item["name"] != item["address"] else item["address"]
        out(
            f"  {index:<2} {_clip(item['query'], in_width):<{in_width}}  "
            f"{_clip(place, 52):<52}  {item['lat']:.6f}, {item['lng']:.6f}"
        )

    out("")
    if len(locations) == 1:
        out("Meeting point (only one location given)")
    elif report["meeting_place"]:
        out(f"Meeting point (geometric median of {len(locations)} locations, nearest address)")
    else:
        out(f"Meeting point (geometric median of {len(locations)} locations)")
    out(f"  Coordinates   : {meeting['lat']:.6f}, {meeting['lng']:.6f}")

    place = report["meeting_place"]
    if place:
        distance = report["distance_from_median_m"] or 0
        label = f"{place['name']} - {place['address']}" if place["name"] != place["address"] else place["address"]
        out(f"  Nearest place : {label} ({distance:.0f} m from the median)")
    elif report.get("snap_requested"):
        out("  Nearest place : none within the snap radius; using the raw median")
    if (median["lat"], median["lng"]) != (meeting["lat"], meeting["lng"]):
        out(f"  Raw median    : {median['lat']:.6f}, {median['lng']:.6f}")
    out(f"  OneMap        : {report['links']['onemap']}")
    out(f"  Google Maps   : {report['links']['google_maps']}")

    legs = report["legs"]
    if legs:
        out("")
        mode_label = {"walk": "Walking", "cycle": "Cycling", "drive": "Driving"}.get(
            route_type, route_type.capitalize()
        )
        out(f"{mode_label} distance to the meeting point")
        in_width = min(24, max(len("From"), *(len(leg["query"]) for leg in legs)))
        out(f"  {'#':<2} {'From':<{in_width}}  {'Route':<10}  {'Est. time':<10}  Straight line")
        for index, leg in enumerate(legs, 1):
            out(
                f"  {index:<2} {_clip(leg['query'], in_width):<{in_width}}  "
                f"{_km(leg['distance_m']):<10}  {_time(leg['time_s']):<10}  "
                f"{_km(leg['straight_line_m'])}"
            )
        routed = [leg for leg in legs if leg["distance_m"] is not None]
        if routed:
            longest = max(routed, key=lambda leg: leg["distance_m"])
            mean_m = sum(leg["distance_m"] for leg in routed) / len(routed)
            out(
                f"  Longest {_km(longest['distance_m'])} / {_time(longest['time_s'])} "
                f"({longest['query']}) | Average {_km(mean_m)}"
            )
        if len(routed) < len(legs):
            out("  (some routes were unavailable; straight-line distance shown instead)")


# -------------------------------------------------------------------- entry
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="meetup.py",
        description="Find the fairest meeting point for several postal codes or addresses.",
    )
    parser.add_argument("queries", nargs="*", help="postal codes and/or addresses")
    parser.add_argument(
        "-f", "--file", help="read one postal code/address per line from a file"
    )
    parser.add_argument(
        "--mode",
        default="walk",
        choices=["walk", "cycle", "drive"],
        help="travel mode used for the per-person distances (default: walk)",
    )
    parser.add_argument(
        "--exact",
        action="store_true",
        help="keep the raw geometric median instead of snapping to the nearest address",
    )
    parser.add_argument(
        "--snap-radius",
        type=int,
        default=400,
        metavar="METRES",
        help="how far the meeting point may shift onto a real address (default: 400)",
    )
    parser.add_argument(
        "--no-routes",
        action="store_true",
        help="skip per-person route lookups (straight-line distances only)",
    )
    parser.add_argument("--json", action="store_true", help="print the result as JSON")
    return parser


def _has_credentials() -> bool:
    token = os.environ.get("ONEMAP_TOKEN", "")
    if clean_token(token) and not is_placeholder(clean_token(token)):
        return True
    email = os.environ.get("ONEMAP_EMAIL", "")
    password = os.environ.get("ONEMAP_PASSWORD", "")
    return bool(
        email.strip()
        and password.strip()
        and not is_placeholder(email)
        and not is_placeholder(password)
    )


def ask_for_token() -> str:
    print("\nPaste your OneMap access token below and press Enter.")
    print("(It is long. To copy it: log in at https://www.onemap.gov.sg/apidocs/,")
    print(" find the Access Token / Token section, and copy the whole value.)")
    while True:
        try:
            token = getpass.getpass("Access token: ")
        except EOFError:
            return ""
        token = clean_token(token)
        if not token:
            print("  Nothing pasted. Press Enter on an empty line only to cancel.")
            continue
        if looks_like_token(token):
            return token
        print("  That does not look like a OneMap token (they are long and contain")
        print("  two dots). Try again, or press Enter on an empty line to cancel.")


def ask_for_login() -> tuple[str, str]:
    print("\nUse your OneMap email and password (the app fetches a token for you).")
    print("The password is only saved on THIS computer, in the file .env")
    while True:
        email = input("OneMap email    : ").strip()
        if "@" in email:
            break
        print("  That does not look like an email address. Try again.")
    password = ""
    while not password:
        password = getpass.getpass("OneMap password : ").strip()
        if not password:
            print("  The password cannot be empty.")
    return email, password


def ensure_credentials() -> None:
    """First-run friendly setup: save an access token (or login) into .env."""
    if _has_credentials():
        return
    if not sys.stdin.isatty():
        return

    print("=" * 62)
    print(" First-time setup: connecting to OneMap")
    print("=" * 62)
    print("OneMap is the map service that finds the postal codes.")
    print("It needs either an access token or a (free) OneMap account.\n")
    print("  1. Paste an access token      <- no password is ever saved")
    print("  2. Email + password           <- the app fetches a token")
    print("Create a free account at https://www.onemap.gov.sg/apidocs/ if needed.\n")

    token = ""
    email = ""
    password = ""
    while True:
        choice = (input("Choose 1 or 2 [1]: ").strip() or "1")
        if choice == "1":
            token = ask_for_token()
            if token:
                break
            print("\nOK, using email + password instead.")
            email, password = ask_for_login()
            break
        if choice == "2":
            email, password = ask_for_login()
            break
        print("  Please type 1 or 2.")

    env_path = Path.cwd() / ".env"
    lines = ["# Created automatically by meetup.py"]
    if token:
        lines.append(f"ONEMAP_TOKEN={token}")
    else:
        lines.extend([f"ONEMAP_EMAIL={email}", f"ONEMAP_PASSWORD={password}"])
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    if token:
        os.environ["ONEMAP_TOKEN"] = token
    else:
        os.environ["ONEMAP_EMAIL"] = email
        os.environ["ONEMAP_PASSWORD"] = password

    print(f"\nSaved to {env_path}")
    print("You will not be asked again on this computer.\n")


def report_token_expiry() -> None:
    token = clean_token(os.environ.get("ONEMAP_TOKEN"))
    if not token or is_placeholder(token):
        return
    expiry = token_expiry(token)
    if expiry is None or expiry - time.time() > 86400:
        return
    print(f"Note: {describe_token_expiry(token)}")


def main(argv=None, *, client=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    load_env()
    if client is None:
        ensure_credentials()
        report_token_expiry()

    try:
        lines = list(args.queries)
        # Dragging a text file onto the app (or passing its path) reads it as a list.
        for positional in list(lines):
            candidate = Path(positional.strip().strip('"'))
            if candidate.is_file():
                lines.remove(positional)
                lines.extend(candidate.read_text(encoding="utf-8-sig").splitlines())
        if args.file:
            lines.extend(Path(args.file).read_text(encoding="utf-8-sig").splitlines())
        queries = parse_queries(lines)
        if not queries and not sys.stdin.isatty():
            queries = parse_queries(sys.stdin.read().splitlines())
        if not queries and sys.stdin.isatty():
            queries = parse_queries(prompt_queries())
    except OSError as exc:
        print(f"Error: could not read input: {exc}", file=sys.stderr)
        return 1

    if not queries:
        build_parser().print_help()
        print("\nError: no postal codes or addresses given.", file=sys.stderr)
        return 1

    try:
        client = client or OneMapClient()
        choose = interactive_pick if sys.stdin.isatty() else None
        report = find_meeting(
            client,
            queries,
            route_type=args.mode,
            snap=not args.exact,
            snap_radius_m=args.snap_radius,
            routes=not args.no_routes,
            choose=choose,
        )
    except UnknownPlace as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except OneMapError as exc:
        print(f"OneMap error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nCancelled.", file=sys.stderr)
        return 130

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print_report(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
