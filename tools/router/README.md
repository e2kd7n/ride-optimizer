# Own router: graph build and publish (dev box only)

The tools that build the own router's graph packages (#643; design in
[plans/own-router/ARCHITECTURE.md](../../plans/own-router/ARCHITECTURE.md) §4.1–4.2).
They run on the dev box (Windows, Node 24, no npm dependencies) and **never on
the Pi**: one build reads a 350 MiB extract and peaks at about 620 MiB of RAM.

The packages are derived from OpenStreetMap (© OpenStreetMap contributors,
ODbL 1.0). They are **never published publicly** (#653): never committed
(`/data/router/` and `/static/router-debug/` are gitignored) and never
uploaded as release assets of this public repository. They go only to the
Pi, which serves them to the app behind the front door.

| File | What it does |
|---|---|
| `publish.js` | The loop: reads the rider's areas from the Pi, builds what's missing, moved or old, and uploads it |
| `build_graph.js` | Builds one area locally into `static/router-debug/<area>/` for the Explore debug layer |
| `spike_report.js` | Size, load-time, cut-through and roadless measurements of a local build (M0) |
| `lib/pbf.js` | Streaming `.osm.pbf` reader: one area's highway ways and nodes |
| `lib/extract.js` | Picks, downloads (to `data/router/osm/`) and MD5-checks the smallest Geofabrik extract covering an area |
| `lib/access_model.js` | The bike-access table: ride / walk / excluded, oneway, busy, surface |
| `lib/build.js` | OSM elements → graph (edges cut at shared nodes, and to fit format v2) |
| `lib/area_build.js` | Input → graph → format v2 bytes plus manifest; shared by the two CLIs |
| `../../static/js/router/graph-format.js` | The package format: one encoder/decoder for the build and the browser |

## Setup (once)

1. Pick an upload token and put the same line in the Pi's `.env` (then
   recreate the container) and in this checkout's `.env`:
   ```
   ROUTER_UPLOAD_TOKEN=<at least 24 random characters>
   ```
   For example, generate one with
   `node -e "console.log(require('crypto').randomBytes(24).toString('base64url'))"`.
2. Node must trust the front door's Caddy CA, which is in the Windows store:
   run with `node --use-system-ca` (Node 24), as below.
   `ROUTER_SERVER` overrides the default `https://ride.local`.

## Use

```bash
node --use-system-ca tools/router/publish.js list
node --use-system-ca tools/router/publish.js add chicago-north --bbox 41.92,-87.93,42.20,-87.62 --name "North side + North Shore"
node --use-system-ca tools/router/publish.js build              # everything missing, moved or older than 28 days
node --use-system-ca tools/router/publish.js build chicago-north --force
node --use-system-ca tools/router/publish.js remove chicago-north
```

`build` options: `--dry-run`, `--max-age-days N`, `--source geofabrik|overpass|<file.osm.pbf>`,
`--refresh` (download the extract again even if it is less than 7 days old).

Check the result on the Pi at `https://ride.local/explore.html?router_debug=chicago-north`.
The debug layer loads the served package; the console logs its fetch and decode times.

## Monthly schedule (Windows Task Scheduler)

Geofabrik refreshes its extracts daily, and `build` rebuilds an area once its
OSM data is 28 days old. A weekly run therefore rebuilds each area about
monthly, and also picks up new or changed areas within a week:

```powershell
schtasks /Create /TN "ride-optimizer router publish" /SC WEEKLY /D SUN /ST 04:00 `
  /TR "cmd /c cd /d C:\Users\admin\dev\ride-optimizer && (if not exist data\router mkdir data\router) && node --use-system-ca tools\router\publish.js build >> data\router\publish.log 2>&1"
```

A failed area makes the run exit 1; `data/router/publish.log` has the reason.
