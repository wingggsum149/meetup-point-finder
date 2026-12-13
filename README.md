# Meetup Point Finder (OneMap)

Find the fairest place for a group to meet in Singapore. Add any number of postal
codes or addresses, and the app computes the **geometric median** - the point that
minimises everyone's total travel - snaps it to a real address, and shows each
friend's route on a map.

Data comes from [OneMap](https://www.onemap.gov.sg/apidocs/), Singapore's
official map service.

## Open the app

Double-click **`Run Meetup.bat`**. A small window starts the app and your browser
opens it. Keep that window open while you use it; close it to stop.

The first time, the app asks how to connect to OneMap:

- **Access token** (recommended) - log in at
  <https://www.onemap.gov.sg/apidocs/>, copy your access token, paste it in.
  No password is stored.
- **Email & password** - the app logs in once and reuses the token it gets.

Your choice is saved in `.env` on this computer only, and the example values in
`.env.example` are ignored, so placeholder credentials can never be used by
accident.

## Using it

1. Type a postal code or address and press **Add** for each friend.
   You can paste a list at once - commas or new lines separate the entries.
2. As soon as the first place is added, the **centre of the group** appears
   under the list (updated live with every add or remove), and the map shows the
   pins and the centre straight away.
3. Pick **Walk**, **Cycle** or **Drive**.
4. Press **Find the spot** for the full picture.

You get the meeting point with its address and coordinates, a map with numbered
pins for each friend and a star for the spot, the travel distance and time for
each person, the longest and average trip, and buttons to open OneMap or Google
Maps or copy a ready-to-paste message for the group.

If a search matches several different buildings, the app lists them and asks
which one you meant. Several buildings that share one postal code are treated as
the same spot, so you are not asked to choose between identical locations.

## The API

The app also answers plain web requests, so other programs can ask for the
coordinates of a centre point. This is the "fast" endpoint: it only looks postal
codes up and calculates the middle point - no routing - so it answers in about
0.3 seconds, and repeat questions are instant because answers are cached for 6
hours.

Send one or more postal codes (or addresses):

```powershell
curl "http://127.0.0.1:8765/api/center?postcodes=238801,310123"
```

```powershell
curl -X POST http://127.0.0.1:8765/api/center `
  -H "Content-Type: application/json" `
  -d '{\"postcodes\": [\"238801\", \"310123\", \"560123\"]}'
```

`postal_codes`, `postcode`, `queries` and `codes` all work as the field name.
A list, a comma-separated string, or numbers are all accepted.

The reply:

```json
{
  "ok": true,
  "center":   { "lat": 1.338649, "lng": 103.845704, "lat_lng": "1.338649,103.845704" },
  "centroid": { "lat": 1.338649, "lng": 103.845704 },
  "count": 2,
  "points": [
    { "input": "238801", "postal": "238801", "name": "ION ORCHARD",
      "address": "2 ORCHARD TURN, Singapore 238801", "lat": 1.30398, "lng": 103.832032 }
  ],
  "not_found": [],
  "ambiguous": [],
  "cache_hits": 0,
  "elapsed_ms": 272.8
}
```

- `center` is the point to meet at: the **geometric median**, which minimises the
  total distance everyone travels.
- `centroid` is the plain average of the coordinates, included for reference.
- `not_found` lists inputs OneMap did not recognise (the rest still work).
- `ambiguous` lists free-text searches that matched several different buildings;
  the best match is used.

Errors are JSON too: `400` for a bad request, `502` when OneMap cannot be
reached or the token has expired.

Other endpoints: `GET /healthz` (health check for hosting), `POST /api/resolve`
(search suggestions), `POST /api/meetup` (the full walking/cycling/driving
report).

## Deploying on Coolify

The project ships a `Dockerfile`, so Coolify can build it directly:

1. Push this folder to a Git repository and add it in Coolify as a new resource
   (it detects the `Dockerfile`).
2. In **Environment Variables** add:
   - `ONEMAP_TOKEN` - your OneMap access token (required).
   - `APP_PASSWORD` - optional but recommended: a password that visitors must
     type before using the app. **Set this**, otherwise anyone with your web
     address can use your OneMap quota through your server.
   - `PORT` is already 8080 in the image; leave it unless your platform insists.
3. Set the exposed port to **8080**.
4. Deploy. Coolify's health check should point at `/healthz`.

On a hosted server the token cannot be typed into the app (the container's files
are read-only); the Connection dialog will say so and tell you to use
environment variables instead - which is what step 2 does.

To get a fresh token later, log in at <https://www.onemap.gov.sg/apidocs/>,
update `ONEMAP_TOKEN` in Coolify and redeploy.

## How the meeting point is chosen

1. Each postal code / address is resolved to coordinates with OneMap's search.
2. The geometric median is computed with Weiszfeld's algorithm. Unlike a simple
   average, one friend living far away cannot drag the spot into the sea.
3. The point is snapped to the nearest address within 400 m, so it is a place
   people can name and stand at.
4. OneMap's routing service returns the distance and time from every friend.

## Troubleshooting

| What you see | What to do |
| --- | --- |
| "OneMap not connected" | Click **Connection** and add a token. |
| "Token expired" | Get a fresh token at <https://www.onemap.gov.sg/apidocs/> and paste it in **Connection**. Tokens last about 3 days. |
| "Your request has timed out" | OneMap throttles bursts. Wait a few seconds and press **Find the spot** again. |
| Nothing found for a place | Check the spelling, or use the 6-digit postal code instead. |
| "Could not reach the app" | The black window was closed. Start `Run Meetup.bat` again. |

The app listens only on `127.0.0.1` (this computer) and is never exposed to the
network. Port 8765 is used if free, otherwise the next free port; the address is
printed in the black window.

## Command line (optional)

The original terminal version still works and shares the same code:

```powershell
py meetup.py 238801 310123 560123
py meetup.py -f places.txt --json
```

`python` is not always on PATH on Windows - use `py` as shown.

## Tests

```powershell
py -m unittest -v test_meetup test_webapp
```

The tests stub OneMap's HTTP responses, so they need no account and no network.

## Files

| File | Purpose |
| --- | --- |
| `Run Meetup.bat` | Double-click launcher for the app |
| `webapp.py` | Web server and JSON API |
| `center_api.py` | Fast postal-code lookup, cache and centre-point maths |
| `static/index.html`, `static/app.css`, `static/app.js` | The interface |
| `meetup.py` | Full meeting-point report and the command line tool |
| `geometry.py` | Haversine distance and geometric median solver |
| `onemap_client.py` | OneMap auth, search, reverse geocode, routing |
| `Dockerfile`, `wsgi.py`, `.dockerignore` | Container build for Coolify |
| `test_meetup.py`, `test_webapp.py` | Tests |
