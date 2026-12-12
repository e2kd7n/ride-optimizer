# Ride Optimizer

A self-hosted web app for cyclists that turns your Strava and Garmin history into daily decisions:
which commute route to take today, when to leave, where to ride long this week, and how to reach
roads you have never ridden.

It started as a Strava commute analyzer. It now covers commute recommendations, a route library,
ride statistics with an AI chat, weather planning, tile-collecting route generation (including
yard and übersquadrat goals), a review queue where you settle uncertain route matches, and
Garmin/Strava data cleanup. It is built for one rider and runs comfortably on a Raspberry Pi 4.

**Quick start:** copy `.env.example` to `.env`, add your Strava API credentials, run
`python launch.py`, and open http://localhost:8083. Details are under [Getting started](#getting-started).

## What it does

| Page | What you get |
|------|--------------|
| **Home** (`/`) | The decision for today: current weather and hourly forecast, today's TrainerRoad workout, the recommended commute route with a map, route status, and the best long-ride days in the 7-day forecast. |
| **Commute** (`/commute.html`) | To-work and to-home recommendations with alternative routes, each scored on time, distance, safety and wind. |
| **Routes** (`/routes.html`) | Every route you ride, grouped automatically from your activities. Filter by type, distance, difficulty and favorites; open a route for its map, performance charts and ride history; compare routes side by side. Move a ride out of a route, or merge two routes. |
| **Reports** (`/reports.html`) | Totals, averages and records for any period and sport, an activity calendar, monthly/speed/elevation trends, and per-bike gear stats. Includes "Ask about your rides", a chat that answers questions from your own data. |
| **Explore** (`/explore.html`) | A coverage map of the map tiles you have ridden, with your yard and übersquadrat outlined, and a route generator that plans rides through tiles you have not or grows those two achievements. |
| **Review** (`/match-review.html`) | Ride pairs the matcher was unsure about, overlaid on one map. Answer Same, Different or Not sure; your answers become rules for the next regroup. The nav shows a badge only when there is something to review. |
| **Weather** (`/weather.html`) | 7-day forecast, today at a glance, comfort-scored morning and evening commute windows, and a nudge to take transit when conditions are poor. |
| **Cleanup** (`/cleanup.html`) | Finds duplicate, fragmented and mis-named activities across Garmin and Strava, lets you review each one, then applies the approved fixes. |
| **Settings** (`/settings.html`) | Day/Night theme, units, home and work pins, gear names, activity sync, analysis runs, integrations, and preference export/import. |

### Commute recommendations

- Detects which rides are commutes from your home and work locations, including rides that start
  or end nearby but follow the usual corridor.
- Groups rides into routes by how closely their GPS tracks overlap, measured in metres (see
  [Route matching](#route-matching)).
- Names routes from the streets they follow, such as "Wells St → Lakefront Trail → North Ave".
- Scores each route on time, distance, safety and current wind, with weights you set in
  `config/config.yaml`.
- Fits the recommendation to the day's planned workout when TrainerRoad is connected.

### Match review

- The analysis queues the ride pairs whose match score falls in an uncertain band, conflicts and
  group-level questions first, then "Is this a commute?" and "Was this a detour?" questions.
- Each answer is stored as a rule (rides that must or cannot share a route, commute and detour
  labels). Grouping obeys the rules, and route IDs still survive the regroup.
- After 50 or more answers you can calibrate the match cut-offs to your own answers. The page
  shows a before/after summary first, and the previous cut-offs are kept for undo.

### Long rides

- Groups repeat long rides into routes, so a loop ridden in reverse or started somewhere else is
  still the same route. Shorter rides that follow part of a longer route are linked to it.
- Recommends a ride for each good-weather day in the forecast, taking wind direction into account.

### Explore: ride new roads

- Shows tile coverage at two grid sizes, the zoom-14 "squadrat" and the zoom-17 "squadratinho",
  with your **yard** (the largest cluster of tiles whose four neighbours are all ridden) shaded and
  your **übersquadrat** (the largest fully ridden square) outlined, each with its size.
- Generates candidate routes in each compass direction toward unridden tiles. You choose a
  distance or duration, a shape (loop, out-and-back or point-to-point), an optional end location,
  and optionally draw a target area (drag on a phone works too).
- Optimizes for most new tiles, new tiles per km, expanding the frontier, filling gaps near home,
  or one of two achievement goals: **Grow übersquadrat** routes through the missing tiles of the
  nearest larger square (step through the candidates), and **Grow yard** favours tiles and
  "bridges" that add the most yard per km.
- Each route card shows what it would earn, such as "Completes 19×19 übersquadrat" or
  "Yard 412 → 469 (+57)".
- Turns a candidate into a real road-following route through OpenRouteService, with a surface
  breakdown and options to avoid highways or unpaved roads.
- Leaves out tiles that are open water or have no roads, using OpenStreetMap data.
- In progress: an own router that plans in the browser on an OpenStreetMap graph instead of
  calling OpenRouteService ([plans/own-router/](plans/own-router/ARCHITECTURE.md)). Graph packages
  are built on a desktop with `tools/router/` and uploaded to the server; today they feed a debug
  layer only. See [tools/router/README.md](tools/router/README.md).

### Reports and ride chat

- Filter by this week, month, year, last year or all time, and by cycling, running, other or all
  sports.
- The chat uses the Anthropic API with read-only tools over your cached activities. It is
  optional: without an `ANTHROPIC_API_KEY` the panel shows as not set up and nothing else changes.

### Data cleanup

- Detects Garmin/Strava duplicates, rides split into fragments, and names that differ between
  platforms.
- You approve or reject each finding. A background runner then applies approved Garmin deletes
  and renames, backs off when rate-limited, can be resumed, and keeps an undo log for renames.

### Integrations

| Service | Used for | Required |
|---------|----------|----------|
| Strava | Activity history (OAuth) | Yes |
| Garmin Connect | Activity sync and the Cleanup page | No |
| TrainerRoad (ICS calendar feed) | Planned workouts for commute fit | No |
| intervals.icu | Account connection in Settings | No |
| OpenRouteService | Road-following routes on Explore | No |
| Anthropic API | Ride chat on Reports | No |
| ntfy | Push notifications from scheduled jobs | No |
| Open-Meteo, Nominatim, Overpass | Weather, geocoding, water and road data | Built in, no key needed |

## Getting started

### Requirements

- Python 3.9 or newer (the container image uses 3.11)
- A Strava account with ride history
- A Strava API application, free at https://www.strava.com/settings/api. Set its
  **Authorization Callback Domain** to `localhost`.

### Install

```bash
git clone https://github.com/e2kd7n/ride-optimizer.git
cd ride-optimizer
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
```

### Configure

```bash
cp .env.example .env
```

Then edit `.env`:

```
STRAVA_CLIENT_ID=your_client_id
STRAVA_CLIENT_SECRET=your_client_secret
HOME_LATITUDE=...
HOME_LONGITUDE=...
WORK_LATITUDE=...
WORK_LONGITUDE=...
```

Optional keys, each of which the app runs fine without:

```
ORS_API_KEY=...          # road-following routes on Explore (free tier at openrouteservice.org)
ANTHROPIC_API_KEY=...    # ride chat on Reports (billed per token)
NTFY_ENABLED=true        # push notifications; see .env.example for the related settings
ROUTER_UPLOAD_TOKEN=...  # 24+ characters; lets tools/router upload own-router graph packages
```

`.env.example` documents every setting, including the container and reverse-proxy options.
Never put real coordinates or keys in `config/config.yaml`. It is tracked in git and reads them
from `.env` through `${VAR_NAME}` substitution.

### Run

```bash
python launch.py
```

This starts Flask on port 8083 and opens your browser. On first run:

1. `/setup.html` walks you through saving your Strava credentials and authorizing the app.
2. In **Settings**, sync your activities from Strava (latest, a year at a time, or all time),
   then run the analysis.
3. Home and work can also be set by placing pins on the map in Settings.

## Deployment

The supported production setup is a Podman container on a Raspberry Pi 4, pulled from GitHub
Container Registry. The image is built for arm64 by GitHub Actions.

```bash
cp .env.example .env && nano .env
./scripts/compose-up.sh
```

Start it with `scripts/compose-up.sh`, not bare `podman-compose up`. The script adds the swap
cap and stop timeout that the compose file cannot express.

- The container publishes on `127.0.0.1:18083` by default, intended to sit behind a reverse
  proxy. Set `HOST_BIND_ADDRESS` and `HOST_PORT` in `.env` to change that.
- Gunicorn runs one worker with four threads to keep memory low. The route analysis runs in its
  own process.
- Scheduled jobs (daily analysis, weather refresh, cache cleanup, health check) run from the
  system crontab through `podman exec`. Install them with `cron/install_cron.sh`.
- `/healthz` is a liveness check that answers as soon as the process is up; services warm up in
  the background after boot.
- There is no login. Keep the app on a trusted network behind the reverse proxy; see
  [Privacy and security](#privacy-and-security).
- For a bare-metal run: `gunicorn --config gunicorn.conf.py wsgi:app`.

See the [Deployment Guide](docs/DEPLOYMENT.md) and the [cron README](cron/README.md).

## Configuration

`config/config.yaml` holds the tunable behaviour. It is checked at startup against a typed schema
(`src/config_schema.py`), which also holds every default: an unknown or mistyped key stops the app
with its dotted path, such as `route_analysis.min_coverage`. Retired keys are logged and ignored,
so an older config still starts. The sections you are most likely to change:

| Section | Controls |
|---------|----------|
| `optimization.weights` | How time, distance, safety and weather count toward a commute route's score |
| `route_analysis` | Commute matching thresholds, in metres |
| `match_review` | The score band that sends a ride pair to the Review page |
| `long_rides` | Minimum distance and matching thresholds for long rides |
| `route_filtering` | Which activity types and distances count as commutes |
| `route_naming` | How street-based route names are built |
| `exploration` | Tile zoom, OpenRouteService timeouts and rate limits |
| `chat` | Model, effort and cost limits for the ride chat |
| `units.system` | `imperial` or `metric` |
| `notifications.ntfy` | Push notification settings |

Day-to-day preferences such as theme, units, gear names and locations are set on the Settings page.

## Architecture

- **Backend:** Flask 3. `launch.py` is a thin CLI entry point; `app/factory.py` builds the app.
  API handlers are Blueprints in `app/api/`, business logic is in `app/services/`, and the
  services are wired together by `app/container.py`. `app/repository.py` (`RideRepository`) is
  the read side: activities, routes, long rides and gear, loaded once from local files and
  reloaded when they change.
- **Frontend:** server-rendered Jinja pages in `templates/`, plus plain JavaScript, Bootstrap 5.3
  and Leaflet 1.9.4 from `static/`. There is no JS framework and no build step. Every map,
  including the dashboard commute map, is Leaflet. Asset URLs carry a content hash and are cached
  for a year.
- **Analysis engine:** `src/` holds route matching, commute detection, long-ride grouping, tile
  coverage, duplicate detection and the Strava fetcher.
- **Storage:** JSON files under `data/`, written through `src/json_storage.py` with file
  locking. There is no database.

```
ride-optimizer/
├── launch.py            # start / stop / status / foreground
├── wsgi.py              # gunicorn entry point
├── app/
│   ├── factory.py       # app factory and page routes
│   ├── container.py     # service container
│   ├── api/             # JSON API Blueprints
│   ├── services/        # business logic
│   └── jobs/            # out-of-process analysis
├── src/                 # analysis engine, storage, privacy helpers
├── templates/           # Jinja pages and shared nav partials
├── static/              # JS, CSS, fonts, standalone commute/setup pages
├── config/config.yaml   # tunable behaviour (secrets stay in .env)
├── cron/                # scheduled jobs
├── scripts/             # deployment, backup, benchmark and maintenance scripts
├── tools/router/        # own-router graph build and upload (run on a desktop, not the server)
├── tests/               # pytest suite, plus JS tests under tests/js/
├── docs/                # guides, deployment, design, analysis
├── plans/               # implementation plans by version
└── legacy/              # deprecated CLI (main.py, optimizer, PDF reports); not used by the web app
```

### API

All endpoints are JSON under `/api`:

| Prefix | Purpose |
|--------|---------|
| `/api/status`, `/api/settings`, `/api/plans`, `/api/location/*`, `/api/user/*` | Health, preferences, saved plans, home/work |
| `/api/commute`, `/api/recommendation`, `/api/workout-options` | Commute recommendations |
| `/api/routes/*` | Route library |
| `/api/weather/*` | Current, hourly, 7-day forecast, commute windows |
| `/api/stats/*`, `/api/activities`, `/api/gear/*` | Reports, calendar, gear |
| `/api/chat` | Ride chat |
| `/api/exploration/*`, `/api/geocode` | Tile coverage, yard/übersquadrat achievements and candidates, route generation |
| `/api/planner/*` | Long-ride recommendations |
| `/api/fetch/*`, `/api/analyze/*` | Strava sync, history backfill, analysis runs |
| `/api/cleanup/*` | Duplicate findings, decisions, cleanup runner |
| `/api/match-review/*` | Review queue, answers, regroup, move-out and merge |
| `/api/router/*` | Own-router areas and graph packages |
| `/api/strava/*`, `/api/setup/*`, `/api/garmin/*`, `/api/trainerroad/*`, `/api/intervals/*`, `/api/ors/*` | Integrations and first-run setup |
| `/api/maps/*` | Map data (centre, routes, markers, layers) for each page |

The route list at the top of each `app/api/*_bp.py` file is the reference.

### Route matching

Rides are compared in metres on tracks resampled by arc length (`src/route_comparison.py`):

- **Coverage:** the share of each ride within 50 m of the other. Two commutes match at ≥ 0.85
  coverage when 95% of each also lies within 100 m of the other. Long rides match on coverage
  and similar length, so a reversed loop, a different start point or a short detour is still the
  same route.
- **Grouping:** order-independent centre (Butina) clustering, so every ride in a group matches
  the group's representative. Group IDs survive a regroup, which keeps favorites and saved plans
  attached.
- **Long-ride names:** a shared Strava name only lowers the coverage bar. It never merges rides
  on its own.
- **Your answers:** rules from the Review page override the metrics. A must-link joins two rides,
  a cannot-link keeps them apart, and a rule that conflicts with another is ignored and shown in
  the queue.

Thresholds are in `config/config.yaml`. See
[the route matching review](docs/analysis/route-matching-review-2026-10.md) for measurements on
real rides, and run the benchmarks in `scripts/matching_benchmark/` before and after changing
any matching logic. Explore routing changes have their own benchmark in
`scripts/explore_benchmark/`, which runs scenarios on real coverage and water data.

## Privacy and security

- Your data stays on your machine, in `data/` and `config/`. Cache files holding GPS data are
  written owner-only (`0600`); they are not encrypted at rest.
- Strava OAuth tokens are encrypted in `config/credentials.json`.
- Logs are sanitized: GPS coordinates, addresses, athlete and activity IDs and tokens are redacted.
- Outbound requests go only to the services in the [Integrations](#integrations) table. The
  optional ride chat sends the question and the ride data needed to answer it to Anthropic.
- Secrets and home/work coordinates belong in `.env`, which is gitignored.
- **There is no login.** Anyone who can reach the app can read your rides, change settings and
  credentials, and run cleanup jobs. That is a deliberate choice for a single-rider home network:
  never expose it to the internet, and put an access rule in the reverse proxy if your network
  has guests.
- Hardening in place: CSRF on every change, a strict Content Security Policy with per-request
  nonces, a Secure session cookie over HTTPS, CI actions pinned to commit SHAs, and Dependabot and
  CodeQL. See the [December 2026 security audit](docs/reviews/SECURITY_AUDIT_2026-12-11.md).

See [docs/PRIVACY.md](docs/PRIVACY.md).

## Development

```bash
pytest                      # all tests
pytest tests/test_file.py   # one file
pytest -m unit              # by marker: unit, integration, slow, e2e, accessibility, mobile, performance
pytest --cov=app            # with coverage
```

The Explore page's JavaScript tests in `tests/js/` run as part of `pytest` when Node.js is
installed, and are skipped otherwise.

Contributors and coding agents should read [AGENTS.md](AGENTS.md) and [CLAUDE.md](CLAUDE.md)
first. They cover where changes belong, the mandatory privacy rules for this public repo, and
the design system. UI work follows the
[Fair Weather brand book](docs/designs/FAIR_WEATHER_BRAND_BOOK.md) and the
[grid contract](docs/guides/GRID_CONTRACT.md).

### Legacy CLI

`legacy/main.py` is the original command-line analyzer (`--auth`, `--fetch`, `--analyze`). It still
works for offline analysis and HTML/PDF reports, but it is deprecated and gets no new features.
Run it from the repository root with `python -m legacy.main --help`.
PDF export needs `weasyprint` and `qrcode` installed by hand.

## Troubleshooting

| Symptom | Try |
|---------|-----|
| Strava authorization fails | Check the Client ID and Secret in `.env` and that the Strava app's callback domain is `localhost`. Disconnect and reconnect Strava in Settings. |
| No commute routes found | Check the home and work pins in Settings, sync more history, then run the analysis again. Commutes need rides between the two locations with GPS data. |
| "Rate limit exceeded" from Strava | The app keeps serving cached data. Wait 15 minutes before syncing again. |
| Explore says routing is not configured | Add `ORS_API_KEY` to `.env`, or connect OpenRouteService in Settings. |
| Chat panel is disabled | Add `ANTHROPIC_API_KEY` to `.env` and restart. |
| Container restarts or runs out of memory on the Pi | Start it with `scripts/compose-up.sh` and see "Sharing the Pi" in the [Deployment Guide](docs/DEPLOYMENT.md). |

## Documentation

- [Documentation index](docs/README.md)
- [Deployment Guide](docs/DEPLOYMENT.md)
- [Technical Specification](docs/TECHNICAL_SPEC.md)
- [Privacy](docs/PRIVACY.md)
- [Security audit, December 2026](docs/reviews/SECURITY_AUDIT_2026-12-11.md)
- [Own router design](plans/own-router/ARCHITECTURE.md)
- Guides: [Authentication](docs/guides/AUTHENTICATION_GUIDE.md),
  [Weather](docs/guides/WEATHER_GUIDE.md),
  [Long Rides](docs/guides/LONG_RIDES_USER_GUIDE.md),
  [Mobile](docs/guides/MOBILE_USAGE_GUIDE.md),
  [Notifications](docs/guides/NOTIFICATIONS_GUIDE.md)
- [Release history](docs/releases/HISTORICAL_RELEASES.md)
- [Current issue priorities](ISSUE_PRIORITIES.md)
- [Implementation plans](plans/)

## License

MIT. See [LICENSE](LICENSE).

## Acknowledgments

Built with [stravalib](https://github.com/stravalib/stravalib), [Flask](https://flask.palletsprojects.com/),
[Leaflet](https://leafletjs.com/), [OpenRouteService](https://openrouteservice.org/),
[Open-Meteo](https://open-meteo.com/) and [OpenStreetMap](https://www.openstreetmap.org/) data.
