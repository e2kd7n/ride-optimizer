# Own Router M0 Spike: Results

**Issue:** [#645](https://github.com/e2kd7n/ride-optimizer/issues/645), part of epic [#643](https://github.com/e2kd7n/ride-optimizer/issues/643). Design: [ARCHITECTURE.md](ARCHITECTURE.md).
**Run:** 2026-12-11 on a Windows dev box, Node 24. OSM data as of 2026-12-11T13:33Z.
**Recommendation:** **Go for M1**, with the changes in §6.

---

## 1. What was built

| Piece | Where | Notes |
|---|---|---|
| Build script | [tools/router/build_graph.js](../../tools/router/build_graph.js) | One Overpass request per area, cached in `data/router/osm/` (gitignored). Writes `graph.bin` + `manifest.json` to `static/router-debug/<area>/` (gitignored). Dev box only, never the Pi. |
| Bike-access model | [tools/router/lib/access_model.js](../../tools/router/lib/access_model.js) | The §4.1 table: ride / walk / excluded, oneway incl. `oneway:bicycle` and contraflow, busy flag, surface, sidewalks, minor service roads. |
| Graph build | [tools/router/lib/build.js](../../tools/router/lib/build.js) | Cuts ways into edges at shared nodes, keeps full geometry, flags walk edges, mid-edge barriers and turn-relevant nodes (signals, stops, crossings, barriers). |
| Package format | [static/js/router/graph-format.js](../../static/js/router/graph-format.js) | One file used by both the build (encode) and the browser (decode), so the writer and reader can't drift. CSR typed-array sections, per-edge tiles at z14 and z17 using a port of `coverage_tracker._segment_tiles`. The tile→edges index and the roadless set are derived on load. |
| Debug layer | [static/js/router/router-debug-layer.js](../../static/js/router/router-debug-layer.js), hook in `explore.js` | Only with `/explore.html?router_debug=<area>`; nothing is loaded otherwise. Ride edges are blue (busy roads thicker), walk edges dashed orange (click one for its OSM way and length), roadless z14/z17 tiles grey, and the package bbox. |
| Measurements | [tools/router/spike_report.js](../../tools/router/spike_report.js) | Size, load and parse timing, Lake–Cook cut-throughs, roadless tiles against the shoreline. |
| Tests | `tests/js/router-access-model.test.js`, `tests/js/router-build.test.js`, fixture `tests/js/fixtures/router/mini-overpass.json` | 23 tests: one per access-model row, topology, oneway reversal, the encode/decode round trip, int16 geometry overflow, tile index and roadless runs. |

To reproduce:

```bash
node tools/router/build_graph.js                 # chicago-north; add --keep-sidewalks / --drop-minor-service for variants
node tools/router/spike_report.js                # static/router-debug/chicago-north
python launch.py   # then open /explore.html?router_debug=chicago-north
```

**Spike area `chicago-north`:** bbox `41.92,-87.93,42.20,-87.62`, about 31 × 26 km (800 km², roughly 23% of it lake). It runs from Lincoln Square/Edgewater up past Lake–Cook Road to Highland Park, and west to O'Hare's edge. It contains every `scripts/explore_benchmark` scenario.

## 2. Package size and counts

The default build drops sidewalks and keeps parking aisles and driveways, flagged.

| Variant | Nodes | Edges (ride / walk) | Raw | gzip -9 | brotli 11 |
|---|---|---|---|---|---|
| **Default** | 140,375 | 187,743 (166,331 / 21,412) | 8.92 MiB | **4.54 MiB** | 2.87 MiB |
| With sidewalks and crossings (`--keep-sidewalks`) | 297,396 | 434,331 (223,747 / 210,584) | 18.79 MiB | 8.63 MiB | 5.22 MiB |
| Without parking aisles/driveways (`--drop-minor-service`) | 116,351 | 152,990 (131,771 / 21,219) | 7.44 MiB | 3.85 MiB | 2.47 MiB |
| Default, compact encoding (estimate, see below) | 140,375 | 187,743 | 6.23 MiB | **2.08 MiB** | 1.74 MiB |

- **Network:** 10,819 km rideable and 734 km walk-only. Of 176,238 highway ways, 88,678 were kept; 76,622 sidewalk/crossing ways were dropped.
- **Where the bytes go (v1 format):** the three `Uint32` CSR offset arrays (`geomOff`, `t14Off`, `t17Off`) take 2.2 MiB of the 8.9, and `edgeWay` (OSM way ids, debug only) takes 0.7 MiB. The compact estimate swaps the offsets for per-edge `Uint8` counts, drops way ids, delta-encodes node coordinates and `edgeFrom`, and stores lengths as `Uint16` decimetres (no edge here is longer than 6.5 km). That halves the gzipped size.
- **Sidewalks:** keeping them more than doubles the graph (+246k edges) and unlocks almost nothing: they run beside a rideable street. Leave them out. A sidewalk tagged as bike-legal is kept as a ride edge regardless.
- **Parking aisles and driveways:** dropping them saves 15%, but they are the only way into 41 z17 tiles on land. Keep them, flagged (`EDGE_MINOR_SERVICE`), so the planner can price them.

**Does it fit a one-time phone download?** Yes. 4.5 MiB gzipped today, or about 2 MiB with the compact encoding, downloaded once per device per monthly refresh and HTTP-cached. That is smaller than many single web pages' images. **Graph-tile splitting is not needed at this size.** Keep it as the plan if an area grows past about 3× this one (see the size guidance in ARCHITECTURE.md §4.1).

## 3. Build cost

| Step | Time | Notes |
|---|---|---|
| Overpass download (one request) | 290 s wall | Mostly the 30 + 60 + 120 s backoff while overpass-api.de answered 502 "at capacity". The transfer was 110.6 MB of JSON. |
| Parse OSM JSON | 1.9–4.8 s | |
| Build graph | 4.4 s | |
| Encode | 1.0–1.4 s | |
| gzip + brotli for the report | ~30 s | brotli at quality 11 is slow. It isn't needed for serving: the front door can gzip. |
| **Peak memory** | **648 MiB RSS** | Dominated by the parsed OSM JSON. This confirms R4: it must not run on the Pi's 1.8 GB next to the app. |

Overpass was at capacity for 3.5 minutes before it accepted one polite request. That makes it unsuitable as the build input for a scheduled pipeline (see §6).

## 4. Load and parse time (node as the browser proxy)

These times come from `spike_report.js` with the default package. They cover reading `graph.bin`, building zero-copy typed-array views, deriving the z14 and z17 tile→edges indexes, and computing the roadless sets at both zooms.

| Step | First load | Median of 7 |
|---|---|---|
| read file | 14.6 ms | 17.2 ms |
| decode (typed-array views) | 10.0 ms | 8.2 ms |
| tile→edges indexes (z14 + z17) | 56.3 ms | 35.8 ms |
| roadless runs (z14 + z17) | 30.8 ms | 15.9 ms |
| **ready to plan** | **112 ms** | **77 ms** |
| decode every edge's geometry (drawing everything) | 117 ms | 117 ms |

Memory: the package is 9 MiB of `ArrayBuffer`, plus about 3 MiB of derived indexes.

**Phone estimate:** a mid-range phone runs JS about 4–8× slower than this desktop, so a phone should be **ready in roughly 0.5–1 s** after the download. That's well inside the <5 s planning target, which is a target and not a hard limit (#653). **Not measured on a real phone.** The package lives only on the dev box (it's gitignored and never copied to the Pi), so a phone test needs a dev server on the LAN with `?router_debug=chicago-north` open on the phone. The debug layer logs `fetch` and `decode+index+roadless` times to the console. M1's Pi-served package makes this a one-tap check; do it then.

## 5. Exit criteria

### Package size, raw and gzipped, plus edge and node counts
See §2: **8.92 MiB raw, 4.54 MiB gzipped (about 2.1 MiB with compact encoding), 140,375 nodes, 187,743 edges.** It fits a one-time phone download, so graph-tile splitting isn't needed.

### Paths: the Lake–Cook cut-throughs appear as walk edges
The automated check finds **83 walk networks in the area that join two or more dead-end streets.** 42 of them need ≤ 300 m of walking. **9 are near the Lake–Cook county line** (lat 42.140–42.165):

| Where | Walk | Dead ends joined | OSM ways |
|---|---|---|---|
| 42.16112,-87.92993 | 8 m | 2 | way/670355256 |
| 42.16222,-87.93213 | 423 m | 2 | way/517638539, way/628192188 |
| 42.15441,-87.81393 | 14 m | 2 | way/1186590422 |
| 42.15364,-87.81394 | 367 m | 3 | way/1193872933 … |
| 42.15178,-87.76728 | 40 m | 2 | way/1054551383 |
| 42.15114,-87.76719 | 31 m | 2 | way/1054551382 |
| 42.16301,-87.82413 | 4.4 km (a park path network) | 3 | way/1118203437 … |
| 42.14516,-87.81421 | 8.8 km (a park/forest path network) | 3 | way/842481700 … |
| 42.15210,-87.79374 | 21.7 km (path network, likely around the Chicago Botanic Garden) | 5 | way/116986446 … |

In addition, **49 walk networks join ride networks that are otherwise disconnected.** Without walking, those areas can't be reached by bike at all. 238 z17 tiles are reachable only on foot (ride-only roadless 4,515 against 4,277 with walking).

**Verdict:** the footpath-joins-dead-ends pattern is present and flagged as walk edges, and the short ones (8–40 m) look like exactly the screenshot's kind. **Rider's example, identified 2026-12-11:** [OSM way 276426445](https://www.openstreetmap.org/way/276426445), a `highway=footway` (no bicycle tag) from Marion Ave (~42.1543) north to Hastings Ave below Stonegate Dr (~42.1552). It links two through streets rather than dead ends, so the dead-end check above doesn't list it. M1+ must keep it as a walk edge and must exclude the private path and steps beside it (ways 1187674063, 1187674059). The `lake-cook` benchmark scenario is now centred on it. **Still to confirm in the debug layer:** that this way is built as a walk edge. Open the debug layer at Lake–Cook Road and click the dashed orange edges. Each one links to its OSM way.

**Walk-edge lengths** (for the 300 m cap): p50 14 m, p90 74 m, p99 342 m. 273 of 21,412 single edges are longer than 300 m. The cap therefore bites only on park and forest trails, not on cut-throughs, which is the intended effect.

### Roadless tiles from "no usable edge" match Lake Michigan and the rail yards
The check uses an approximate shoreline: the `explore_benchmark` SHORE polyline, extended north to Highland Park. Tiles more than 0.3 km (z14) or 0.15 km (z17) from it count as clearly lake or clearly land:

| Zoom | Tiles in bbox | Roadless | Clearly lake: roadless | Clearly land: roadless |
|---|---|---|---|---|
| z14 | 270 | 64 | **57 / 57 (100%)** | **0 / 180** |
| z17 | 15,732 | 4,277 | **3,420 / 3,465 (98.7%)** | 659 / 11,895 (5.5%) |

- **Lake:** at z14 the graph's roadless set is exactly the lake. At z17, 45 "lake" tiles carry an edge. These are piers, breakwaters and beach paths, or tiles where the hand-drawn shoreline is off.
- **Land at z17:** 659 tiles have no usable way. They are where rail yards, cemeteries, golf courses, the O'Hare edge and park interiors would be, which is the property routing needs: you can't claim a tile no legal way crosses. **The by-eye check against the rail yards is pending**, using the debug layer's "roadless z17" overlay.
- **Against today's Overpass-based roadless runs:** not compared numerically in this spike. That needs the Pi's water cache or a live `/api/exploration/roadless-tiles` call, and this run stayed on the dev box. The graph's set is a superset by design: water plus every other place with no way through. M2 (#647) should run both on the benchmark scenarios and diff them.

### Browser load and parse time on a phone
See §4: **77–112 ms in node on a desktop, an estimated 0.5–1 s on a mid-range phone.** A real phone measurement is deferred to M1, when the Pi serves the package.

## 6. Recommendation for M1: go, with these changes

1. **Use the compact encoding (format v2)** before anything depends on v1. Per-edge `Uint8` counts instead of `Uint32` offsets, delta-coded nodes, `Uint16` decimetre lengths, and way ids moved to an optional debug sidecar. That's about 2.1 MiB gzipped for this area. Keep the single shared `graph-format.js`.
2. **Build input: Geofabrik extract + `osmium`, not Overpass.** Overpass took 3.5 minutes of backoff to accept one request today, and the parsed JSON drives the 648 MiB peak. Use `osmium extract --bbox` and `osmium tags-filter`, then `osmium cat -f opl` piped to the Node builder, which streams and stays low-memory. Pick the extract by the area's location (Illinois for now). Overpass stays as a dev-box convenience for one-off areas.
3. **Stay in Node for M1** (the issue said `build_graph.py`). The browser needs the decoder in JS anyway, and one module for encode and decode removed a whole class of drift bugs. The access model is already a tested JS table.
4. **Areas, not regions** (#653): see ARCHITECTURE.md §4.1. A package is built per rider-defined area, and the UI shows a size estimate while drawing. The spike gives the guidance figure: dense urban/suburban costs **about 0.6–0.75 MiB gzipped per 100 km² (v1) or about 0.3–0.35 MiB (v2)**, the higher figure per km² of land, plus about 10–15 ms of desktop parse time per 100 km².
5. **Distribution must stay private (ODbL, #653): no GitHub release assets.** The repository is public, so a release asset would publish the derived database. The build runs on the dev box and uploads to the Pi (see ARCHITECTURE.md §4.1–4.2). This changes #646's "GitHub Action → release asset" plan, so the rider should confirm that change.
6. **Keep sidewalks out and minor service roads in (flagged).** Keep steps as walk edges; the planner leaves them off by default.
7. **Nothing on the Pi beyond storing and serving the file.** The 648 MiB build peak rules the Pi out even for small areas.

**No-go triggers that didn't fire:** a package over about 15 MiB gzipped, parse time over 1 s on the desktop, or cut-throughs missing from OSM. None happened.
