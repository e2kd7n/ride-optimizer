# Own Router: Architecture for Explore's Next Generation

**Status:** Proposed. Unscheduled; it's a multi-release epic: [#643](https://github.com/e2kd7n/ride-optimizer/issues/643) (children #644–#653).
**Scope:** Replace ORS-driven route construction on the Explore page with a planner that runs on our own copy of the street-and-path network.
**Written:** 2026-11-08, after the Explore routing overhaul (#627 → 90a6974 → 9ab942a).
**Updated:** 2026-12-11. The rider's decisions (#653) are folded in: rider-defined routing areas, the walking policy, turn presets, ORS kept indefinitely, and private-only distribution. So are the M0 spike's measurements ([M0_SPIKE_RESULTS.md](M0_SPIKE_RESULTS.md)).

---

## 1. Why

Explore today builds routes in two phases:

1. **Phase 1** ([static/js/exploration-worker.js](../../static/js/exploration-worker.js)) picks *stops* from unclaimed tiles. It uses straight-line geometry and knows nothing about roads.
2. **Phase 2** ([static/js/explore.js](../../static/js/explore.js) `refineRoute()`) asks OpenRouteService (ORS) to connect the stops, then patches the result through several stages: trim, nearby pickups, per-stop check, retrace fix and cluster sweep. Every stage is another ORS round trip.

That design has hit a ceiling we can measure. On the reference scenario (Edgewater start, Skokie/Lincolnwood box, 40 mi Loop, Fill gaps, squadratinhos), the deployed version produces:

| km | new tiles | tiles/km | turns | U-turns | cluster tiles left |
|---|---|---|---|---|---|
| 98.2 | 109 | 1.11 | 278 (2.83/km) | 27 | 11 (all unreachable) |

Three limits can't be fixed from inside the current design:

- **Turns are out of our hands.** ORS has no turn cost. It picks the fastest road between consecutive stops. Lawnmower sweeps, turn-aware stop reordering, and turn penalties on optional detours were all tried on real data, and none reduced turns on the routed result. (They are kept unmerged on branch [`experiments/explore-fewer-turns`](https://github.com/e2kd7n/ride-optimizer/tree/experiments/explore-fewer-turns).) The router decides how a block is threaded, and we only decide where the stops go.
- **Paths and cut-throughs are invisible to the planner.** Neighbourhoods joined only by a footpath, like the dead-end streets along the Lake–Cook county line, are reachable only if ORS chooses to use the path. ORS's bike profile treats walking-only paths conservatively, and the planner can't tell which tiles a path would unlock.
- **Every decision costs a network call.** Each refinement stage is an ORS request: our own limit is 20 a minute, ORS's free tier allows 2,000 a day and 40 a minute, and Pi threads are scarce. The cluster rule (below) needs a verify-and-retry loop because we only learn which tiles a route crosses *after* ORS returns it.

A planner that holds the network itself can price turns directly, include rideable and walkable paths, and know the exact tiles of every candidate route *before* committing to it. That makes the cluster rule something the planner satisfies by construction, not something it patches in afterwards.

## 2. Requirements

### Hard
- **R1. The cluster rule.** A route must not leave an unclaimed tile that is edge-adjacent to it and part of a cluster of unclaimed tiles. Exempt are tiles at the boundary or horizon (outside the drawn area or the loaded coverage), water, or tiles with no reachable way. In practice: once a route touches a cluster, it sweeps the whole cluster. This overrides the distance target. (Stated by the rider 2026-11-08, implemented as `refineRoute` stage 5 and `ExploreRefine.clusterSweepTargets`.)
- **R2. Stay inside a drawn area,** exactly, when start and end are inside it.
- **R3. Legal routing.** Respect bicycle access, one-way rules for bikes (including `oneway:bicycle=no`) and access restrictions. Walking a bike is an explicit, priced, user-controllable mode, never silent.
- **R4. Runs on today's deployment.** A Raspberry Pi 4 (1.8 GB RAM) runs one gunicorn worker with 4 threads ([gunicorn.conf.py](../../gunicorn.conf.py)). The browser does the heavy planning, like Phase 1 does today. No new always-on server processes on the Pi.
- **R5. No hard dependency on flaky third parties at request time.** Overpass already fails from the Pi (the water saga, #598/#603/9ab942a). ORS may stay as a fallback, never a requirement.

### Goals (acceptance targets against the reference scenario)
- At least the current tile count (109) with **at least 30% fewer turns** and **at least 50% fewer U-turns**.
- Cluster tiles left: **0**, other than genuinely unreachable ones.
- Distance no worse than today for the same tiles. The target is to get back under the distance target where R1 allows.
- Plan time under 5 s in the browser on a mid-range phone for a 40 mi loop. This is a **target, not a hard constraint** (#653): a slower plan is acceptable when it's a better route.

### Non-goals
- Turn-by-turn navigation and voice guidance. Riders export GPX.
- Routing outside the rider's defined routing areas. ORS stays as the fallback there, **indefinitely** (#653).
- Elevation-aware planning. It could be added later as an edge cost.

## 3. Overview

```
 ┌──────────── offline (dev box, monthly) ─────────────────┐
 │ Geofabrik OSM extract (.osm.pbf)                         │
 │   → tools/router/lib/pbf.js: one streaming pass per area │
 │   → tools/router/build_graph.js (Node)                   │
 │       • bike-access model (R3)  • edge attributes        │
 │       • tile index per zoom (14, 17)                     │
 │       • roadless tiles = tiles with no usable way        │
 │   → area package: graph.bin + manifest.json              │
 └──────────────────────┬───────────────────────────────────┘
                        │ uploaded privately to the Pi's data
                        │ volume (never a public asset: ODbL)
 ┌──────────── Pi (Flask) ┴─────────────────────────────────┐
 │ GET /api/router/areas            → area defs + manifests │
 │ GET /api/router/area/<id>/<sha>.bin → immutable, gzip    │
 │ (coverage + visited tiles: unchanged)                    │
 └──────────────────────┬───────────────────────────────────┘
                        │ fetched once, HTTP-cached
 ┌──────────── browser ─┴───────────────────────────────────┐
 │ router-worker.js (Web Worker)                            │
 │   GraphStore  — typed arrays from graph.bin              │
 │   TurnAwarePath — A* on (node, incoming edge) states     │
 │   Planner     — select clusters → cover → connect →      │
 │                 improve → verify R1/R2 exactly           │
 │ explore.js    — UI, options, GPX export (unchanged UX)   │
 └──────────────────────────────────────────────────────────┘
```

The key decision is that **planning moves entirely into the browser, on a precompiled graph.** The Pi serves static files, so its CPU and threads stay free and nothing new runs on it. The browser already does Phase 1's heavy lifting in a Web Worker.

### Where the work runs

| Work | Today | With the own router | Why there |
|---|---|---|---|
| Picking stops / planning the route | Browser (Phase 1) + Pi → ORS round trips (Phase 2) | **Browser** (Web Worker) | Per-route, interactive, CPU-heavy: the rider's device has far more spare CPU than the Pi, and planning scales with users for free |
| Turn-by-turn road connections | ORS, via the Pi | **Browser** | No network calls per decision; turn costs become possible |
| Which tiles a route claims | Pi (`/api/exploration/new-tiles`) after ORS returns | **Browser**, exact from the edge→tile index | Known before a route is chosen, not after |
| Water / roadless tiles | Pi: Overpass download + polygon rasterization | **Browser**, from the graph (M2) | Removes the Pi's heaviest request-time computation and the Overpass dependency |
| Visited-tile coverage from your activities | Pi (cached, incremental) | **Pi** (unchanged) | Needs the activity history, which lives on the Pi; computed once per page load, not per route |
| Building the routing graph from OSM | — | **Dev box**, monthly and whenever an area changes | Input is a large OSM extract and the output is identical for every device: build once, serve as a small cached file. The M0 build peaked at 648 MiB RSS for one area, too big for the Pi's 1.8 GB alongside the app, and wasteful to repeat on every phone. Not a public CI runner: its output would have to be stored somewhere public (ODbL, §4.1) |
| Serving the graph | — | **Pi** (static file, HTTP-cached) | Trivial load: one download per device per monthly refresh |
| Defining routing areas | — | **Rider, in the UI**; stored on the Pi | #653: the rider picks the area, with size and performance guidance |

After the migration, the Pi's per-route work drops to **zero**: no ORS proxying, no tile verification, no water lookups.

## 4. Components

### 4.1 Graph build pipeline (`tools/router/`)

**Input.** A Geofabrik extract (`.osm.pbf`), chosen by the area's location (Illinois for everything so far). The M0 spike used one Overpass request instead. Overpass answered "at capacity" for 3.5 minutes first, so a scheduled build shouldn't depend on it; it stays a dev-box convenience for one-off areas.

**Routing areas are rider-defined** (#653), not a fixed region list. The rider draws or names an area in the UI (a box, like Explore's drawn area). The Pi stores the definitions (`data/router/areas.json`, through `router_bp`), and each area becomes one package. While the rider draws, the UI shows **an estimate of package size and load time**, based on the M0 figures for dense urban/suburban areas:

| Area | Example | Download (gzip, format v2) | Phone load (estimate) | Guidance |
|---|---|---|---|---|
| ≤ 400 km² (20 × 20 km) | a few neighbourhoods | ≤ 1.5 MiB | ≤ 0.5 s | instant |
| ~800 km² (31 × 26 km) | `chicago-north`, the M0 area | ~2.1 MiB (4.5 MiB in v1) | ~0.5–1 s | comfortable |
| ~2,500 km² (50 × 50 km) | the whole north side and suburbs | ~7 MiB | ~2–3 s | acceptable on Wi-Fi |
| > 2,500 km² | | grows linearly | | warn; above ~5,000 km² suggest splitting into several areas, or graph tiles (below) |

Rural land is several times sparser than these figures. Lake and other roadless parts of an area cost almost nothing.

**Steps.**
1. **Read the area from the extract** (M1: `tools/router/lib/pbf.js`). The plan was `osmium extract | tags-filter | cat -f opl`, but osmium isn't readily installable on the Windows dev box, so M1 has a small dependency-free `.osm.pbf` reader instead. One streaming pass keeps the nodes inside the area's box plus a 1 km buffer (typed arrays, plus the tags of signals, stops, barriers and crossings) and the `highway=*` ways, cut into runs of in-box nodes, then stops at the first relation block. It needs a sorted file, as Geofabrik's are. `lib/extract.js` picks the smallest Geofabrik extract whose boundary polygon holds the whole buffered box (from Geofabrik's `index-v1.json`), downloads it to `data/router/osm/`, checks its MD5 and reuses it for 7 days. For `chicago-north` (M1, 2026-12-11): reading Illinois (350 MiB, 49M nodes) takes about 17 s, building the graph about 2 s, at a 622 MiB peak RSS, which is about the same as the Overpass JSON path. The memory goes on the in-box node table and the elements, not on parsing.
2. **Bike-access model** (`tools/router/lib/access_model.js`), one table, unit-tested per tag combination:

   | OSM | Mode | Notes |
   |---|---|---|
   | `cycleway`, `path` with `bicycle` in {yes, designated} | ride | preferred |
   | `residential`, `living_street`, `unclassified`, `tertiary`, `service` (not `parking_aisle`/`driveway` unless needed) | ride | |
   | `secondary`, `primary` | ride | `busy` flag for an optional penalty |
   | `trunk`, `motorway` | excluded | unless `bicycle=yes` |
   | `footway`, `pedestrian`, `path` without bike permission, `bridleway` | **walk** | priced and toggleable (R3) |
   | `footway=sidewalk` / `crossing` | excluded | unless bike-legal. M0: they'd double the graph (+246k edges) and run beside a rideable street anyway |
   | `service=parking_aisle`/`driveway` | ride, flagged `minorService` | M0: dropping them saves 15% but loses the only way into 41 z17 tiles; price them instead |
   | `steps` | walk, heavy cost | off by default |
   | `access` or `bicycle` in {no, private} | excluded | |
   | `oneway=yes` | one direction | unless `oneway:bicycle=no` |

   Walk edges are what unlock the rider's Lake–Cook example (dead-end streets joined by a footpath). M0 found 83 walk networks joining dead-end streets in `chicago-north` (9 near the county line), and 49 that connect otherwise separate ride networks.

   The access model is implemented in `tools/router/lib/access_model.js`, with one unit test per row in `tests/js/router-access-model.test.js`.
3. **Topology.** Split ways at shared nodes into edges and keep the full geometry for rendering and GPX. Each edge stores its exact tile list, so it stays tile-accurate without being cut at tile borders. Mark turn-relevant nodes (signals, stop/give-way, barriers, crossings) and edges with a barrier part-way along.
4. **Per-edge attributes:** length (m), mode (ride/walk), class, `busy`, surface (paved/unpaved/unknown), oneway, compressed geometry, and **the tiles the edge crosses at z14 and z17**, computed with the same crossing math as [src/coverage_tracker.py](../../src/coverage_tracker.py) so claims match the backend exactly.
5. **Tile indexes:** tile → edges, at both zooms.
6. **Roadless tiles:** tiles crossed by no usable edge. This **replaces the Overpass water lookup** for Explore: "no way you can use" is the property routing actually needs. Water, rail yards and private campuses all fall out of it, with no Overpass dependency at request time.
7. **Serialization:** `graph.bin` holds little-endian typed-array sections in CSR layout (node coords as int32 microdegrees; edge from/to, length and flags; edge→tiles lists; int16 geometry deltas). The tile→edges index and the roadless set are derived on load: 50–90 ms for both zooms in M0. `manifest.json` holds the area id, bbox, OSM timestamp, section table, tile grids, sizes, a hash and the format version. The encoder and decoder are one shared module, `static/js/router/graph-format.js`, used by the build and the browser. **Format v2** (M1) replaces the `Uint32` offset arrays with per-edge `Uint8` counts, delta-codes nodes, stores lengths as `Uint16` decimetres, and moves OSM way ids to a debug sidecar. That cuts M0's 4.5 MiB gzipped to about 2.1 MiB. **Measured in M1:** `chicago-north` with its 1 km buffer has 155,767 nodes and 208,075 edges (M0 had 140k and 188k without a buffer). Its graph.bin is 6.90 MiB raw and **2.50 MiB gzipped**, plus a 0.79 MiB way-id sidecar, and it is ready to plan 69 ms after decode in node. To fit v2's `Uint16` lengths and `Uint8` counts, the build cuts edges at 5 km or 200 points, at their own OSM nodes.

**Where it runs.** Never on the Pi (R4). The build runs on the dev box, monthly (a scheduled task there) and when the rider adds or changes an area. It reads the area list from the Pi (`GET /api/router/areas`) and uploads each package back through an authenticated endpoint (`PUT /api/router/area/<id>/package`, §4.2), which writes it to the bind-mounted `data/router/` volume. Data packages ship separately from the container image, so a map refresh doesn't need a redeploy. **Not a GitHub Action with release assets:** this repository is public, so a release asset would publish the derived database (see Licensing). The fallback, if the dev-box loop proves a chore, is a private repository's releases pulled by a Pi cron job with a read-only token.

A new or changed area falls back to ORS until its package arrives, so defining an area never blocks Explore.

**Size budget (measured in M0).** `chicago-north` (31 × 26 km, 140k nodes, 188k edges) is 8.9 MiB raw and 4.5 MiB gzipped in format v1, or about 2.1 MiB gzipped in v2. It's ready to plan 77–112 ms after load in node on a desktop, an estimated 0.5–1 s on a phone. That confirms the hypothesis: one HTTP-cached download per device, **no graph tiling needed** at this size. Tiling stays the plan if areas grow large: split into fixed graph tiles (for example 0.1°) with boundary-node stitching, and have the browser load only the tiles the planning area touches. The UI's size guidance (above) steers areas away from that.

**Licensing.** OSM data is ODbL. The map already credits OpenStreetMap. A derived database we distribute publicly would trigger ODbL share-alike for that database. **Decided (#653): the derived graph is never distributed publicly.** Packages live only on the dev box and the Pi, behind the private front door. They are never committed (`/data/router/` and `/static/router-debug/` are gitignored) and never published as release assets of this public repository.

### 4.2 Serving (`app/api/router_bp.py`)

As built in M1 (`app/api/router_bp.py` over `app/services/router_area_service.py`, tested in `tests/test_router_api.py`):

- `GET /api/router/areas` returns the rider's area definitions. Each one comes with its size estimate and guidance (§4.1 table), its `definition_hash` (of the bbox: renaming doesn't change it, moving or resizing does), a package `status` (`missing` / `current` / `stale`), and the installed package's URL and manifest. The response also carries the ODbL `attribution` and whether uploads are configured.
- `POST /api/router/areas` `{id, name, bbox}`, `PUT /api/router/areas/<id>` `{name?, bbox?}` and `DELETE /api/router/areas/<id>` define, rename, resize and remove areas, stored in `data/router/areas.json`. That is a cheap JSON write, with no building on the Pi. Ids are `[a-z0-9-]`, up to 40 characters; areas over 10,000 km² are refused. These writes take the browser's CSRF token or the dev box's bearer token.
- `PUT /api/router/area/<id>/package` takes a multipart upload of `graph` (gzip), `manifest` (JSON) and optionally `ways` (gzip). It needs `Authorization: Bearer $ROUTER_UPLOAD_TOKEN`, a token of at least 24 characters in the Pi's `.env`; without one, uploads answer 503. Uploads are capped at 64 MiB, and decompression at 256 MiB. Nothing is installed unless the manifest is format v2 for this area and for the area's current definition hash (otherwise 409: rebuild), and graph.bin inflates to exactly `manifest.bytes` with a matching `manifest.sha256`. The package is stored gzipped as `data/router/packages/<id>-<sha12>.bin.gz`, and the previous one is kept.
- `GET /api/router/area/<id>/<sha256>.bin` (and `.ways.bin`) serves the stored gzip with `Content-Encoding: gzip` and `Cache-Control: immutable`. `GET /api/router/area/<id>.bin` serves the current package with `no-cache` plus an `ETag` (304 on a match).
- No planning endpoints. The Pi does no routing work.

### 4.3 Browser router (`static/js/router/`)

All of it runs in a dedicated Web Worker (`router-worker.js`), kept separate from `exploration-worker.js` until it replaces it.

**GraphStore.** Zero-copy views over `graph.bin`'s `ArrayBuffer`. Spatial lookup by tile.

**TurnAwarePath.** A* over states `(node, incomingEdge)`, so every transition can be priced:

```
cost(edge e after edge d) = length(e) · modeFactor(e) · surfaceFactor(e) · busyFactor(e)
                          + turnCost(angle(d, e))
turnCost = 0 for < 30°;  T · angle/90° otherwise;  + U for > 150° (U-turns)
```

`T` and `U` are in metre-equivalents and come from the **turn preset** the rider picks (#653): **efficient** (low `T`/`U`: tiles first), **balanced** (default), or **straight** (high `T`/`U`). There are no free-form sliders. Walk edges use `modeFactor` of about 3, roughly walking pace against riding pace. The heuristic is straight-line distance over the minimum factor, so A* stays admissible.

**Walk sections** (#653): on by default. A walk section is a maximal run of consecutive walk edges in a route, and each one is **capped at 300 m** by default. The rider can change the cap, and the search refuses a walk run that would exceed it. M0's walk edges are p50 14 m, p90 74 m and p99 342 m, so the cap bites on park and forest trails, not cut-throughs. Every walk section in a result is reported back to the UI (where, length, OSM ways) so the rider can see it and **exclude it**: the planner re-plans with that section's edges forbidden.

**Planner.** It replaces Phase 1 and Phase 2 inside routing areas with a built package. Its stages:

1. **Targets.** Unclaimed tiles from coverage minus roadless tiles, inside the horizon and drawn area. Group them into 4-connected clusters (the same definition as R1).
2. **Cluster selection** (an orienteering-style choice). Pick clusters by value per estimated cost, reusing today's cluster-value idea (6ddcacb) but with **graph distances**: a multi-source Dijkstra from the start gives the true approach cost per cluster.
3. **Cover each chosen cluster.** Choose a set of *required edges* whose tile sets cover the cluster: weighted set cover, greedy by tiles per (length + turn estimate), preferring long straight edges, followed by redundancy pruning. Because coverage is exact per edge, R1 is satisfied **by construction** for every cluster the route touches, and touching is checked on edges, not after the fact.
4. **Connect.** Order the required-edge groups and connect them with TurnAwarePath. This is a Rural Postman–style problem: required edges plus connecting paths. Heuristic: nearest-group ordering, then within-group sequencing by the cheapest turn-aware traversal (a small Eulerian augmentation over the group's subgraph).
5. **Improve.** Local search on the group order (2-opt, Or-opt) with true graph costs, including turns. This is what the waypoint-level experiments couldn't do, because ORS hid the turns.
6. **Verify exactly.** Recompute R1 from the final edge sequence's tile sets (no geometry guessing), check R2 against the area, then trim or expand clusters to respect the distance target where R1 allows.
7. **Emit.** The full geometry from edge polylines, plus distance, duration, surface mix, a walk-section list (each with its length, so the UI can warn and offer exclusion) and turn and U-turn counts. GPX export uses this geometry. ORS isn't involved.

**Tile claims become exact and local.** The edge→tile index means the UI knows every tile a route claims without calling `/api/exploration/new-tiles`. The backend check can remain as a cross-check.

### 4.4 UI changes ([templates/explore.html](../../templates/explore.html), [static/js/explore.js](../../static/js/explore.js))
- **Route options:**
  - a **turn preset**: Efficient / Balanced / Straight (#653), which sets `T` and `U`;
  - **"Allow walking connections"**, on by default, with a **max walk per section** (default 300 m, adjustable);
  - **"Avoid busy roads"**, which sets `busyFactor`.
- **Route card:** turns, U-turns, walk metres, and the existing tile and sweep badges. Walk sections come with a **warning** listing each section and its length.
- **Map:** walk sections drawn dashed. Each one has an **"Exclude this walk and re-route"** action.
- **Routing areas:** a place to draw, name, list and delete areas, showing each area's package status (built / pending / stale) and the size and load-time estimate from §4.1 while drawing.
- When no routing area covers the plan, the page falls back to the current ORS pipeline, labelled as such.

### 4.5 What stays
- **Coverage and visited tiles:** unchanged ([app/services/exploration_service.py](../../app/services/exploration_service.py), `coverage_tracker.py`).
- **ORS** (`compute_route`, fence, chunking): kept as the fallback outside routing areas, **indefinitely** (#653), and for a new area until its package is built.
- **Phase 1 and Phase 2:** kept as the fallback path until the planner reaches parity. Then the parts used only inside routing areas are retired (M7). The ORS fallback path itself stays.

## 5. Data flow (one plan)

1. The page loads coverage (unchanged). `GET /api/router/areas` reports that the rider's `chicago-north` area covers the plan.
2. The worker loads `chicago-north.<hash>.bin`, from the HTTP cache after the first time.
3. The planner builds targets from coverage plus the graph's roadless set, then runs selection → cover → connect → improve → verify.
4. The result returns to the page, gets rendered, and the claimed tiles are shown exactly. GPX export follows.
5. **Zero Pi CPU** beyond static file serving, and **zero ORS calls.**

## 6. Evaluation

The end-to-end harness built during the turn experiments is checked in as [scripts/explore_benchmark/](../../scripts/explore_benchmark/) (#644): `node scripts/explore_benchmark/run.js`. It runs the real coverage, real water and the fixed scenarios and reports:

> km · new tiles · tiles/km · turns · U-turns · walk metres · cluster tiles left (independent R1 check) · plan time

- It is the same idea as [scripts/matching_benchmark/](../../scripts/matching_benchmark/); its README records the baseline.
- It covers 4–6 fixed scenarios: dense home, frontier, drawn box, point-to-point, and the Lake–Cook path example.
- It runs against both the ORS pipeline and the local planner (`--planner`; add `planners/local.js` at M3). **Merge gate:** the local planner must meet the §2 goals on every scenario before it becomes the default.

## 7. Milestones

| # | Milestone | Deliverable | Exit criteria |
|---|---|---|---|
| M0 · #645 | **Spike** (done 2026-12-11, [results](M0_SPIKE_RESULTS.md)) | A build script for one area, plus a debug map layer drawing the graph (ride/walk colours) | Package size measured; the Lake–Cook footpath connections are present as walk edges; roadless tiles match the lake and rail yards by eye |
| M1 · #646 | **Data pipeline** | `tools/router/` on Geofabrik extracts (streaming PBF reader), format v2, rider-defined areas stored on the Pi, dev-box monthly build with private upload, `router_bp` | A package for a rider-defined area is built, uploaded and served by the Pi, and nothing is published publicly; access-model unit tests pass |
| M2 · #647 | **Roadless from graph** | Explore uses graph roadless tiles where a routing area has a package | No Overpass call for the Chicago area; water warnings gone |
| M3 · #648 | **Turn-aware A→B** | GraphStore + TurnAwarePath in a worker | Point-to-point routes plausible against ORS; turn counts drop from the efficient to the straight preset; plan time under 200 ms for 20 km |
| M4 · #649 | **Cluster cover** | Stages 1, 3 and 6 replace `refineRoute` stage 5 | R1 holds by construction (0 cluster tiles left); a measured turn reduction on cluster sweeps |
| M5 · #650 | **Full planner** | Stages 2–7 replace Phase 1 and 2 inside routing areas | §2 goals met on all benchmark scenarios; ORS fallback is automatic outside routing areas |
| M6 · #651 | **UI and options** | Turn presets, walking toggle with per-section cap, walk warnings with exclude-and-re-route, busy-road toggle, card metrics, dashed walk sections, routing-area management with size guidance | Design-principles review; mobile planning under 5 s as a target |
| M7 · #652 | **Retire** | Remove superseded Phase 1/2 code paths inside routing areas (ORS stays as the fallback) | Benchmark parity kept for two releases |

M2 is worth shipping even if the rest stalls: it removes the Overpass dependency that caused the water outage.

## 8. Risks

| Risk | Mitigation |
|---|---|
| **Package size or mobile memory** too high for big areas | M0: 4.5 MiB gzipped (v1), ~2.1 MiB (v2) for 800 km². The size guidance when drawing an area; graph tiles plus partial loading if areas grow; sidewalks excluded |
| **Overpass unavailable** at build time | Build from Geofabrik extracts (streaming PBF reader); Overpass only for one-off dev areas |
| **A rider-defined area without a package** | ORS fallback until the dev-box build uploads it; the area list shows its status |
| **OSM gaps** (a missing path, wrong access tag) | The walk toggle and the debug layer make problems visible; the rider can fix OSM upstream; the monthly rebuild picks fixes up |
| **Legality of footways** varies locally | Walk mode is priced, visible, toggleable, and never default-preferred over riding (R3) |
| **Planner quality** below ORS on plain A→B | M3 compares directly; ORS stays as the fallback |
| **Combinatorics**: cover plus connect is NP-hard | Greedy plus local search with time budgets; exact R1 verification means quality can degrade but correctness can't |
| **Maintenance**: a second routing stack | Keep it small and typed-array based; one access-model table; the benchmark guards regressions |
| **ODbL** | Decided (#653): never distribute the derived graph publicly. No release assets on this public repo; packages stay on the dev box and the Pi |

## 9. Rider decisions (#653, 2026-12-11)

1. **Areas:** user-specified, with UI guidance on area size against package size and performance (§4.1). This replaces a fixed region list.
2. **Walking:** on by default, a 300 m cap per walk section, adjustable. The rider gets warnings and can exclude a walk section and re-route (§4.3, §4.4).
3. **Turn preference:** presets, efficient / balanced / straight (§4.3).
4. **ORS:** kept as the fallback indefinitely (§4.5). M7 retires the superseded Phase 1/2 paths, not ORS.
5. **Devices:** under 5 s planning is a target, not a hard constraint (§2).
6. **ODbL:** confirmed, the derived graph is never distributed publicly (§4.1). As a consequence, packages are not GitHub release assets, because this repository is public.

## 10. Related
- [#627](https://github.com/e2kd7n/ride-optimizer/pull/627): the first Explore efficiency pass, drawn-area fence and cached-water fallback.
- 4f326e2, 6ddcacb, 90a6974: stop-sized pockets, cluster value, cluster sweep and chunked ORS routing.
- 9ab942a: the background water download (the Overpass dependency that M2 removes).
- #581: the earlier osmnx-based road-segment feature, removed. That was graph work on the server; this design deliberately keeps graph work off the Pi.
- Branch [`experiments/explore-fewer-turns`](https://github.com/e2kd7n/ride-optimizer/tree/experiments/explore-fewer-turns) (unmerged): turn experiments and their measurements.
