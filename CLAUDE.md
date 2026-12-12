# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Please also refer to AGENTS.md for direction. In the event of a conflict - explain the conundrum and ask the user how to proceed. 

## Commands

**Development server:**
```bash
python launch.py          # Starts Flask on port 8083, auto-opens browser
python wsgi.py            # Alternative entry point
```

**Tests:**
```bash
pytest                    # Run all tests
pytest tests/test_file.py # Run a single test file
pytest -m unit            # Run by marker (unit, integration, slow, e2e, accessibility, mobile, performance)
pytest --cov=app          # Run with coverage report
```

**Production:**
```bash
gunicorn --config gunicorn.conf.py wsgi:app
./scripts/compose-up.sh   # podman-compose up -d, plus the swap cap/stop timeout compose can't express
```
`gunicorn.conf.py` runs a single worker process with `worker_class = 'gthread'` (4 threads) rather than multiple sync workers — a slow/blocked request (e.g. a hanging Strava call) no longer serializes every other request behind it, without doubling the Pi's per-process memory footprint. The worker is recycled about once a day (`max_requests` 3000, deferred by a `pre_request` hook while a fetch/sync/backfill thread runs) and `graceful_timeout` is 20 s, under the container's 30 s stop timeout (#690). The container shares the Pi with other apps: `cpu_shares: 512`, a 256 MB swap cap, gunicorn under `ionice`, and every cron job under `nice`/`ionice` — see "Sharing the Pi" in `docs/DEPLOYMENT.md` (#691). The GHCR image is built **arm64-only** (`.github/workflows/docker-publish.yml`, #516) since only the Pi4 deploys the container; amd64 is commented out, not gone — re-enable it if an x86 deployment target shows up.

## Environment Setup

The local server where this is deployed can be accessed via ssh admin@pi4 . On the Pi the app is served at **`https://ride.local`** by the shared pi4 front door (a Caddy in the separate `pi-scripts` repo, `pi4/front-door/`), which proxies to the container's loopback-only publish `127.0.0.1:18083`. `http://pi4/` is the Pi's home dashboard; old `https://pi4.local/<page>` and `http://pi4:8083/<page>` links redirect to `ride.local`. Routing, TLS, mDNS names and the host firewall are all in pi-scripts, not this repo. 

Create a `.env` file with Strava API credentials (required — app exits at startup if missing):
```
STRAVA_CLIENT_ID=your_client_id
STRAVA_CLIENT_SECRET=your_client_secret
```

Optionally add an OpenRouteService API key to enable real road-following routes on the Explore page.
The app starts and degrades gracefully without it — the `/api/exploration/route` endpoint returns a
clear "not configured" error instead of crashing:
```
ORS_API_KEY=your_ors_api_key
```
Get a free key at https://openrouteservice.org/dev/#/signup (free tier: 2000 req/day, 40 req/min).

Optionally add an Anthropic API key to enable the "Ask about your rides" chat on the Reports page (#608).
Also optional: without it the app starts normally, `/api/chat` returns a "not configured" error, and the
panel shows a disabled state. Model and limits live under `chat:` in `config/config.yaml`; usage is billed
per token:
```
ANTHROPIC_API_KEY=your_anthropic_api_key
```

Optionally set `ROUTER_UPLOAD_TOKEN` (≥ 24 characters, the same value on the Pi and the dev box) so the dev box can
upload own-router graph packages (#646). The packages are built on the dev box with `tools/router/publish.js`, never on
the Pi, and served by `app/api/router_bp.py` from `data/router/`. They are OSM-derived (ODbL) and must never be
committed or published publicly (#653). See `tools/router/README.md`.

Flask dev config lives in `.flaskenv`. Encrypted OAuth tokens are auto-generated to `config/credentials.json`.

## Architecture

**Stack:** Flask 3 backend + vanilla JS/HTML frontend. Ten pages (`cleanup`, `index`, `compare`, `explore`, `match-review`, `reports`, `route-detail`, `routes`, `settings`, `weather`) are Jinja-rendered from `templates/` so the navbar/bottom-nav/theme-init markup lives once in `templates/partials/` instead of being copy-pasted per page (#470); `commute.html`, `setup.html`, and the `test-error-handling.html` dev harness remain plain static files in `static/` since they don't use the shared nav. There is still no client-side JS framework or build step — Jinja only assembles the shared chrome at request time; the app remains a classic server-rendered multi-page app, not an SPA.

**Frontend** (`templates/` + `static/`): `app/factory.py` registers an explicit route per templated page (`render_template(..., active_page=...)`); everything else (JS/CSS/images and the three standalone static pages above) falls through to a catch-all `send_from_directory`. Each page has a corresponding JS module in `static/js/`. Leaflet 1.9.4 handles maps; Bootstrap 5.3 handles UI. `static/js/api-client.js` wraps all `fetch` calls to the Flask API.

**Backend** (`launch.py` + `app/`): `launch.py` is a thin CLI entry point (start/stop/status/foreground) — all route handlers live in `app/api/*_bp.py` Blueprints, registered from `app/factory.py::create_app()` (the single app factory; the older `app/__init__.py`/`app/config.py` factory pair was deleted in #460). Business logic lives in `app/services/` — thirteen service classes: `AnalysisService`, `CommuteService`, `PlannerService`, `RouteLibraryService`, `WeatherService`, `TrainerRoadService`, `GarminService`, `ExplorationService` (ORS route/tile-coverage computation, cheapest-insertion route construction with overlap/out-and-back/wind-orientation and frontier/infill tile-collection strategies), `GeocodingService` (forward geocoding via Nominatim), `SettingsService` (user preference persistence), `ChatService` (the Reports-page ride chat: a stateless Anthropic Messages API tool-use loop over the read-only data tools in `app/services/chat_tools.py`, #608), `CleanupService` (the Data Cleanup tab, epic #628: Garmin/Strava duplicate, fragment and name-sync detection via the pure `src/duplicate_audit.py`, a resumable background runner for approved Garmin deletes/renames with 429 backoff and an undo log, and reconciliation of `data/cache/activities.json` afterwards; state in `data/cleanup/`, decisions and runner results kept in separate files), `MatchReviewService` (the Match review page, #617: a queue of uncertain commute matches built by the pure `src/match_review.py` from `data/match_review.json`, which the analysis writes. The rider's answers are must-/cannot-links, commute and detour answers, and calibrated cut-offs in `data/match_feedback.json` (`src/match_feedback.py`). `cluster_by_centres` obeys them, and they are part of the groups cache key. Applying answers spawns the analysis process; nothing regroups in a request). The full analysis never runs in the web worker: `app/jobs/analysis_process.py` (#657) runs `AnalysisService.run_full_analysis()` in its own process (the nightly cron job runs it directly; `/api/analyze`, the post-fetch/sync incremental analysis and the post-cleanup regroup `spawn()` it), guarded by a cross-process lock, with progress in `data/analysis_job.json`; the worker's `ResultsReloader` reloads the results from disk when a run finishes. Services use a two-step init pattern: constructor then `.initialize()`. `app/container.py::ServiceContainer` inits them in parallel waves and exposes `refresh_services(*names)` (#461) to re-init just the service(s) affected by a settings change instead of resetting the whole container. The `maps_api` Blueprint (`app/api/maps_api.py`) serves page-level map JSON under `/api/maps` (the dashboard commute map is Leaflet drawn from `/api/maps/commute`; the Folium iframe and `src/visualizer.py` are gone from the web app, #678 — Folium survives only in `legacy/visualizer.py` as a manual install); `app/repository.py::RideRepository` (`container.repository`, #686) is the data layer: activities (the worker's one single-flight parsed copy of `activities.json`, kept in `app/api/activity_cache.py`, #655), route groups, long rides, locations, analysis status and gear, all read from local files and reloaded when they change; it never touches Strava. Anything that only needs data reads it there, not through `AnalysisService`, which now just runs analyses and Strava fetches.

**Core analysis** (`src/`): The heavy lifting for route analysis. `src/route_analyzer.py` (~73KB) is the central commute-grouping engine. Since #613 it matches two rides when the p95 point-to-track deviation is ≤ `route_analysis.max_p95_deviation_m` and mutual 50 m coverage is ≥ `min_coverage`, measured in metres on arc-length-resampled tracks. Since #614 rides are grouped by order-independent centre (Butina) clustering with group IDs that survive a regroup. A ride is a commute when both ends are within 500 m of home/work, or within 2 km and ≥ `min_coverage` of it follows the corridor those commutes ride (#618). Since #615 long rides (`src/long_ride_analyzer.py`) use the same coverage metric and clustering, with the Strava name only as a prior and sub-segments linked (`part_of`/`contains`) rather than merged. Run `scripts/matching_benchmark/` (`run_benchmark.py` for commutes, `run_long_ride_benchmark.py` for long rides) before and after any matching change. It and `src/long_ride_analyzer.py` both delegate the actual comparison math to `src/route_comparison.py` (#507) — change similarity logic there, not in either caller. `src/data_fetcher.py` handles Strava API calls with rate-limit retry, including a full-history backfill mode (`backfill_full_history()`, `POST /api/fetch/backfill-history`, #486) that pages backward past the normal activity cap. `src/json_storage.py` is the current persistence layer (SQLite migration planned — Issue #131), with cross-process write locking on both POSIX (`fcntl.flock`) and Windows (`msvcrt.locking`, plus a rename retry for transient antivirus/indexer `PermissionError`s, #504). Activity data is cached under `data/cache/`. `legacy/report_generator.py` (moved out of `src/`, #467/#508) generates PDF/QR reports off the deprecated `legacy/main.py` CLI path only — its `weasyprint`/`qrcode` dependencies were dropped from `requirements.txt` and are manual-install extras.

**Privacy:** `src/pii_sanitizer.py` redacts GPS coordinates, addresses, user IDs, and tokens from all logs. Cached GPS/location data (activity, weather, and route-similarity caches) is protected via OS file permissions rather than at-rest encryption — every cache writer must set 0o600 (owner read/write only), either automatically via `JSONStorage` or explicitly via `json_storage.secure_chmod()` for the few callers that still bypass it with a bare `json.dump()`. This was a deliberate choice over encrypting caches (`src/secure_cache.py`, removed as dead code) — see `GHSA-ffw6-3927-gq93`.

**Config:** `config/config.yaml` controls optimization weights, feature flags, and location detection thresholds. It is validated at load against the typed marshmallow schema in `src/config_schema.py` (#687), which is also the one home of every default: an unknown or mistyped key stops startup with its dotted path, and code reads a value with `setting(config, 'section.key')` rather than `config.get(key, <inline default>)`. A new key goes in the schema first; a key nothing reads any more goes in `RETIRED_KEYS` (logged and dropped) so a deployed config that still has it keeps starting.

## Unexposed Backend Capabilities

### PlannerService — mostly unused by the UI

`PlannerService` (`app/services/planner_service.py`) is wired to `/api/planner/recommendations`, `/api/planner/rides/nearby`, `/api/planner/rides/<id>`, and `/api/planner/analyze` (`app/api/planner_bp.py`), and `static/js/api-client.js` has matching client methods (`getLongRideRecommendations`, `getRidesNearLocation`, `getLongRideDetails`, `analyzeLongRide`). Only `getLongRideRecommendations` has a caller (the dashboard's long-ride planner card, `dashboard.js`); the other three are unused — build on them before adding a competing feature.

### `/api/routes/search` endpoint (`launch.py`)

A server-side route search endpoint exists but the frontend ignores it — the routes page fetches all routes via `/api/routes` and filters client-side in `routes.js`. The endpoint works and is rate-limited, but is redundant unless the route count grows large enough to justify server-side filtering.

## Visual Design

**Brand identity:** `docs/designs/FAIR_WEATHER_BRAND_BOOK.md` (adopted 2026-07-05) — logo mark, Day/Night color tokens, type, and reference screens for the current "Fair Weather" identity. `docs/designs/BRAND_CONCEPTS_COMPARISON.html` holds the two alternate directions that were reviewed and not chosen. **Design rules:** `plans/v0.6.0/DESIGN_PRINCIPLES.md` is the living guideline doc — mobile-first, visual hierarchy, color usage, map/controls layout, etc. (see its own Version History for the current revision; don't pin a version number here, it drifts).

`static/css/main.css` and all `static/*.html` pages have been migrated to the Fair Weather Day/Night tokens (colors, navbar, cards, buttons, focus rings) — no pre-rebrand indigo gradient (`#667eea`/`#764ba2`) remains. When touching UI, check the brand book before introducing a new color, icon, or shape rather than reaching for a one-off hardcoded value.

## Key Patterns

- When editing UI: touch `templates/*.html` (or `static/commute.html`/`static/setup.html` for the two standalone pages), `static/js/*.js`, `static/css/main.css`, and the matching `app/api/*_bp.py` Blueprint for any API change.
- When adding business logic: add to or extend an `app/services/` class; keep heavy data processing in `src/`.
- Run `node scripts/explore_benchmark/run.js` before and after any Explore routing change (`static/js/explore.js` refineRoute, `explore-refine.js`, `exploration-worker.js`, or the `/api/exploration/route` backend) and put both tables in the commit/PR, like the matching benchmark — e.g. `--before-ref origin/main` does both sides in one run. It needs an ssh tunnel to the Pi app (`ssh -N -L 18083:127.0.0.1:18083 admin@pi4`) and spends ~70 ORS calls per side (paced under the route limit); see `scripts/explore_benchmark/README.md` (#644).
- `legacy/main.py` (with `legacy/optimizer.py`) is a deprecated CLI tool, run as `python -m legacy.main` — do not extend it for web features.
- Persistence goes through `src/json_storage.py`; there is no database. `app/models/` and the `apscheduler` dependency were removed (no source files, no scheduler wiring) — don't assume either is active.
- Scheduled jobs (`cron/daily_analysis.py`, `cache_cleanup.py`, `weather_refresh.py`, `system_health.py`) run via the system crontab, installed with `cron/install_cron.sh` — not via an in-process scheduler. Cron entries invoke each script with `podman exec <container> nice -n 10 ionice -t -c3 python cron/<script>.py`, not the host's own Python — `data/`/`config/` are bind-mounted and owned by the container's rootless-Podman subuid, so running on bare host Python hits `PermissionError` on nearly every job (#543). Nothing runs 01:00–03:00 (the Pi's backups); re-run `install_cron.sh` after editing `cron/crontab.template` — it replaces its own marked block. Log rotation is host logrotate (`sudo scripts/install-log-rotation.sh`), not cron (#691).
