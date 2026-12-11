"""
Coverage tracking for exploration route generation.

Computes which map tiles have been ridden based on cached Strava activity
GPS tracks. (An earlier osmnx-based road-segment coverage feature was
removed in #581 — it required osmnx/shapely, which were never added to
requirements.txt, so it could only ever 500 in production; superseded by
the tile-coverage/squadrat approach below.)
"""

import json
import hashlib
import os
from src.secure_logger import SecureLogger
import math
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

import numpy as np
import polyline as polyline_codec
import requests

from src.json_storage import secure_chmod
from src.config_schema import setting

logger = SecureLogger(__name__)

TILE_ZOOM = 14              # "squadrat" granularity (squadrat.at / squadrat.com default)
SQUADRATINHO_ZOOM = 17      # "squadratinho" granularity — each squadrat = 8x8 squadratinhos
MAX_WATER_POLYGON_CACHES = 32  # cap on retained water_<hash>.json files
# Parsed water polygons kept in memory (LRU), as compact numpy ring arrays.
# Each water_*.json can be several MB on disk, so only the most recently
# explored areas stay resident -- sized for one loop/out-and-back area grid
# (up to 3x3 boxes, each with its own snapped fetch, #604) so a reload of
# the same area stops re-reading and re-parsing every file.
_WATER_POLYGON_MEMO_SIZE = 9
# On-disk format of water_<key>.json / coast_<key>.json (#603). Water files
# hold stitched multipolygon groups (inner rings included). A pre-#603 water
# file is a bare list of unstitched member pieces with inner rings dropped —
# lossy in a way that can't be repaired at load time (verified on the Pi:
# Lake Michigan's cached pieces don't close into a ring, so open lake came
# back as land) — and any other version is refetched too. 3 added the
# _MIN_WATER_WAY_PERIMETER_M filter. Coastline (sea coasts) lives in its
# own, much smaller coast_<key>.json.
_WATER_CACHE_VERSION = 3
# Standalone natural=water ways with a shorter perimeter than this are left
# out of the Overpass query. Most water ways in a metro area are retention
# ponds; a tile whose center sits in one is still rideable, so excluding it
# was wrong anyway — and they made up most of the payload: for the Chicago
# cell, 8,428 groups / 27.9 MB / ~180 MB parse peak unfiltered vs 516 /
# 11.9 MB / ~80 MB filtered, with identical lake coverage. Relations
# (multipolygon lakes such as Lake Michigan) aren't filtered.
_MIN_WATER_WAY_PERIMETER_M = 1500
# Wall-clock budget for the Overpass fetches behind one multi-box roadless
# request (#604). Each Overpass call's own timeout is capped at whatever is
# left of it, and boxes whose fetch would start after it runs out are
# reported as failed, so one request can't hold a worker thread for
# N x _OVERPASS_REQUEST_TIMEOUT_S. explore.js's 60 s timeout sits above it.
_ROADLESS_FETCH_BUDGET_S = 50
_OVERPASS_URL = "https://overpass-api.de/api/interpreter"
# Overpass's own internal query budget ([out:json][timeout:N]) and the
# client-side requests.post timeout. #562 lowered these from 25/30 s to
# 10/12 s, but a cold water fetch for a dense metro cell legitimately takes
# longer — measured from the Pi on 2026-09-30: 14.7 s and 28 MB for the
# 1x1 degree Chicago cell — so 12 s made it fail on every attempt. Raised
# back now that the cost of a slow endpoint is bounded elsewhere: the
# negative cache (#562), the concurrency cap (#598), the per-request budget
# above, and explore.js no longer retrying (#604). The client timeout stays
# a few seconds above the query timeout so we don't abort a query Overpass
# would've legitimately finished.
_OVERPASS_QUERY_TIMEOUT_S = 25
_OVERPASS_REQUEST_TIMEOUT_S = 30
# Short-lived "this endpoint just failed" marker (#562), keyed by endpoint
# rather than by bbox: an outage is global to the endpoint, but the query
# bbox changes on nearly every pin placement, so a bbox-keyed marker would
# almost always miss and every request would still pay the full timeout.
_OVERPASS_NEGATIVE_CACHE_TTL_S = 60
# Caps how many threads can be blocked inside an Overpass call at once
# (#598). The app runs a single gunicorn worker with only 4 threads total
# (gunicorn.conf.py), shared across every endpoint — page loads included.
# Without a cap, a handful of concurrent water-polygon cache misses (a
# user panning across several new areas, or Overpass itself running slow)
# can occupy every thread for up to _OVERPASS_REQUEST_TIMEOUT_S each,
# leaving nothing to serve unrelated requests — confirmed live: two test
# requests against a cold bbox queued 13.5 minutes before being serviced
# at all. Kept well under the thread count so fast, local-only endpoints
# (tile coverage from the warm index, page loads) always have headroom.
_MAX_CONCURRENT_OVERPASS_CALLS = 2
# How long a request waits for a free Overpass slot before giving up.
# Bounds the worst case to roughly this plus one request's own timeout,
# instead of queueing behind however many callers are already waiting.
_OVERPASS_SEMAPHORE_WAIT_S = 5
# Background water download. A dense metro cell's water query can take far
# longer than any request can wait — the 0.5° Chicago cell measured 48 s /
# 10 MB on 2026-11-08 — so with the 25/30 s limits above it failed on every
# attempt, forever, and Explore showed "Water exclusion unavailable" (with
# Phase-1 stops landing in Lake Michigan). A request that misses or times
# out now kicks off one background download with these much longer limits;
# once it lands, the cache serves every later request instantly.
_OVERPASS_BACKGROUND_QUERY_TIMEOUT_S = 240
_OVERPASS_BACKGROUND_REQUEST_TIMEOUT_S = 260
# After a failed background download, wait this long before trying that
# cell again, so a struggling Overpass isn't hammered by page loads.
_WATER_BACKGROUND_RETRY_S = 300
# How long a background download waits for one of the shared Overpass slots.
_WATER_BACKGROUND_SLOT_WAIT_S = 120


#: Placeholder value for a visited tile in a TileCoverage response (#579).
#: Every consumer (exploration-worker.js, explore.js's drawTileGrid) only
#: ever reads Object.keys(coverageData.visited) — the per-tile
#: per-tile detail the tile index used to keep was being shipped over the
#: wire and silently discarded on every request. The index itself no longer
#: keeps any per-tile detail (#659) — just the set of tiles.
_TRIMMED_TILE_VALUE = 1

#: Tile index buckets (#659): tiles are grouped by (tx >> _BUCKET_SHIFT,
#: ty >> _BUCKET_SHIFT), i.e. 64x64-tile blocks, so a viewport query only
#: visits the blocks it overlaps instead of every tile ever ridden.
_BUCKET_SHIFT = 6

#: On-disk tile index format. 1 = {"x,y": {"first_ridden", "activity_ids"}}
#: (converted on load, no rebuild needed); 2 = [[tx, ty], ...].
_TILE_INDEX_VERSION = 2


def _make_tile_index(indexed_ids, tiles) -> dict:
    """An immutable-by-convention tile index: the indexed activity ids, the
    set of (tx, ty) tiles, and the tiles grouped into buckets."""
    tiles = frozenset(tiles)
    buckets: Dict[Tuple[int, int], list] = {}
    for tx, ty in tiles:
        buckets.setdefault((tx >> _BUCKET_SHIFT, ty >> _BUCKET_SHIFT), []).append((tx, ty))
    return {
        "indexed_activity_ids": frozenset(indexed_ids),
        "tiles": tiles,
        "buckets": {b: tuple(v) for b, v in buckets.items()},
    }


def _tiles_in_range(index: dict, min_tx: int, min_ty: int, max_tx: int, max_ty: int):
    """Yield the index's tiles inside the inclusive tile range."""
    buckets = index["buckets"]
    for bx in range(min_tx >> _BUCKET_SHIFT, (max_tx >> _BUCKET_SHIFT) + 1):
        for by in range(min_ty >> _BUCKET_SHIFT, (max_ty >> _BUCKET_SHIFT) + 1):
            for tx, ty in buckets.get((bx, by), ()):
                if min_tx <= tx <= max_tx and min_ty <= ty <= max_ty:
                    yield tx, ty


def find_yard(tile_keys) -> List[str]:
    """Squadrats "yard": the largest 4-connected group of collected tiles in
    which every tile has all four N/E/S/W neighbours collected (diagonals
    don't matter). `tile_keys` is any container of "x,y" keys or (x, y)
    int tuples. Returns the yard's "x,y" keys sorted, or [] when no tile
    qualifies.

    Must run over the *full* ridden-tile set, not a bbox slice of it: a
    neighbour outside the bbox would look uncollected, so the yard would
    shrink or vanish depending on the map view. Mirrors
    ExploreRefine.findYard in static/js/explore-refine.js.
    """
    tiles = set()
    for key in tile_keys:
        if isinstance(key, str):
            x, y = key.split(",")
            tiles.add((int(x), int(y)))
        else:
            tiles.add((int(key[0]), int(key[1])))
    return sorted(f"{x},{y}" for x, y in _largest_group(_interior_tiles(tiles)))


def _interior_tiles(tiles) -> Set[Tuple[int, int]]:
    """The tiles of the (x, y) set `tiles` whose four N/E/S/W neighbours
    are all in it too: the tiles a yard is made of."""
    return {
        (x, y) for (x, y) in tiles
        if (x + 1, y) in tiles and (x - 1, y) in tiles
        and (x, y + 1) in tiles and (x, y - 1) in tiles
    }


def _largest_group(interior) -> List[Tuple[int, int]]:
    """The largest 4-connected group of `interior` tiles."""
    seen: Set[Tuple[int, int]] = set()
    best: List[Tuple[int, int]] = []
    # Sorted so a tie between equal-sized groups always picks the same one.
    for start in sorted(interior):
        if start in seen:
            continue
        seen.add(start)
        group = [start]
        i = 0
        while i < len(group):
            x, y = group[i]
            i += 1
            for nb in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                if nb in interior and nb not in seen:
                    seen.add(nb)
                    group.append(nb)
        if len(group) > len(best):
            best = group
    return best


#: Packs a tile (x, y) into one int64 for find_ubersquadrat: x * 2**20 + y.
#: Zoom-17 coordinates are < 2**17, so x and y never collide.
_UBER_KEY_SHIFT = 1 << 20


def _sorted_contains(keys: np.ndarray, queries: np.ndarray) -> np.ndarray:
    """Element-wise "is queries[i] in keys" for a sorted, non-empty `keys`."""
    idx = np.searchsorted(keys, queries)
    np.minimum(idx, len(keys) - 1, out=idx)
    return keys[idx] == queries


def _grow_squares(corners: np.ndarray, b: int) -> np.ndarray:
    """Given the top-left corners of every a×a fully collected square, the
    corners of every (a+b)×(a+b) one, for b <= a: the four a-squares at
    offsets (0,0), (b,0), (0,b), (b,b) overlap to cover it exactly."""
    if not len(corners):
        return corners
    s = _UBER_KEY_SHIFT
    keep = (_sorted_contains(corners, corners + b * s)
            & _sorted_contains(corners, corners + b)
            & _sorted_contains(corners, corners + b * s + b))
    return corners[keep]


def find_ubersquadrat(tile_keys) -> Tuple[int, List[Tuple[int, int]]]:
    """Squadrats "übersquadrat": the largest n×n square of collected tiles.

    Returns (n, top-left corners of every n×n square), corners sorted by
    (y, x). There are often several tied positions, e.g. an 18×20 block
    holds three 18×18 squares. (0, []) when no tile is collected.

    Binary lifting over sorted int64 tile keys rather than the textbook
    maximal-square DP: at zoom 17 a rider has ~1M tiles spread over a
    bounding box far too large for a dense bitmap on the Pi, and a
    dict-based DP took ~3 s on a desktop. Corners of 2k-squares come from
    corners of k-squares (doubling until none are left), then the exact n
    is found by adding descending powers of two. Measured at ~0.7 s for
    1M tiles on a desktop.
    """
    s = _UBER_KEY_SHIFT
    pairs = []
    for key in tile_keys:
        if isinstance(key, str):
            x, y = key.split(",")
            pairs.append(int(x) * s + int(y))
        else:
            pairs.append(int(key[0]) * s + int(key[1]))
    if not pairs:
        return 0, []
    corners = np.unique(np.asarray(pairs, dtype=np.int64))

    n = 1
    while True:
        doubled = _grow_squares(corners, n)
        if not len(doubled):
            break
        corners, n = doubled, n * 2
    step = n // 2
    while step >= 1:
        grown = _grow_squares(corners, step)
        if len(grown):
            corners, n = grown, n + step
        step //= 2

    positions = sorted(((int(k // s), int(k % s)) for k in corners), key=lambda p: (p[1], p[0]))
    return n, positions


def _tile_runs(tiles) -> List[List[int]]:
    """(x, y) tiles as run-length rows [[y, x_start, x_end], ...] (inclusive),
    sorted by y then x — the same shape /roadless-tiles uses."""
    runs: List[List[int]] = []
    for x, y in sorted(tiles, key=lambda t: (t[1], t[0])):
        if runs and runs[-1][0] == y and runs[-1][2] == x - 1:
            runs[-1][2] = x
        else:
            runs.append([y, x, x])
    return runs


def achievement_delta(index: dict, interior, yard_size: int, uber_n: int, claimed) -> dict:
    """The yard size and übersquadrat side before and after a route claims
    `claimed` (#640), without recomputing either over the full history.

    `index` is a tile index (see _make_tile_index), `interior` its
    _interior_tiles(), and `yard_size` / `uber_n` its current yard size and
    übersquadrat side. `claimed` is any iterable of (x, y) tiles the route
    crosses; tiles already collected are ignored.

    Collecting tiles never takes a tile out of the interior or breaks a
    square, so both values can only grow, and only next to the new tiles:
    - Yard: the only new interior tiles are claimed tiles and their
      neighbours. The new yard is the larger of the old one and the biggest
      interior group holding a new interior tile (such a group may merge
      old groups, the old yard included).
    - Übersquadrat: a bigger square must hold a claimed tile, so when its
      side is at most m + 1 it lies within m tiles of the claimed tiles'
      bbox. Search that window; if the best square in it is wider than m a
      bigger one may be clipped, so double m and search again.
    """
    tiles = index["tiles"]
    added = {(int(x), int(y)) for x, y in claimed} - tiles
    result = {
        "yard": {"before": yard_size, "after": yard_size},
        "ubersquadrat": {"before": uber_n, "after": uber_n},
    }
    if not added:
        return result

    def has(t):
        return t in tiles or t in added

    candidates = set(added)
    for x, y in added:
        candidates.update(((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)))
    new_interior = {
        (x, y) for (x, y) in candidates
        if (x, y) not in interior and has((x, y))
        and has((x + 1, y)) and has((x - 1, y)) and has((x, y + 1)) and has((x, y - 1))
    }
    seen: Set[Tuple[int, int]] = set()
    biggest = 0
    for start in new_interior:
        if start in seen:
            continue
        seen.add(start)
        stack, size = [start], 0
        while stack:
            x, y = stack.pop()
            size += 1
            for nb in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                if nb not in seen and (nb in interior or nb in new_interior):
                    seen.add(nb)
                    stack.append(nb)
        biggest = max(biggest, size)
    result["yard"]["after"] = max(yard_size, biggest)

    xs = [x for x, _ in added]
    ys = [y for _, y in added]
    m = uber_n + 8
    while True:
        window = set(_tiles_in_range(index, min(xs) - m, min(ys) - m, max(xs) + m, max(ys) + m))
        n, _ = find_ubersquadrat(window | added)
        if n <= m:
            break
        m *= 2
    result["ubersquadrat"]["after"] = max(uber_n, n)
    return result


#: Most next-size squares one /ubersquadrat-candidates response lists (#638),
#: and how many of those may be the n+2 lookahead size.
_MAX_SQUARE_CANDIDATES = 40
_MAX_LOOKAHEAD_CANDIDATES = 10
#: Largest tile window (cells) the objective endpoints build a dense grid
#: for. A 2° box at zoom 17 is about 750 x 1000 tiles.
_MAX_OBJECTIVE_WINDOW_CELLS = 4_000_000


def square_candidates(tiles, window, side: int, max_missing: int,
                      limit: int = _MAX_SQUARE_CANDIDATES, centre=None) -> List[dict]:
    """Every side×side square inside `window` that is missing at least one
    and at most `max_missing` collected tiles (#638): the squares a ride
    could complete to grow the übersquadrat to `side`.

    `tiles` is an iterable of collected (x, y) tiles (anything outside the
    window is ignored), `window` the inclusive tile range (min_x, min_y,
    max_x, max_y). Counts come from a 2-D prefix sum over a dense bitmap of
    the window, so this is O(window cells) and only ever runs on a bounded
    window, never the whole history. The `limit` squares with the fewest
    missing tiles are returned, ties broken by distance from `centre` (a
    tile-space (x, y); the window's centre when None), as
    {"side", "x", "y", "missing": [[x, y], ...], "missing_count"} with
    (x, y) the top-left tile.

    Water is not checked here: the client drops a square whose missing
    tiles include open water, using the roadless runs it already has.
    Mirrors ExploreObjectives.enumerateSquares in
    static/js/explore-objectives.js.
    """
    min_x, min_y, max_x, max_y = window
    w, h = max_x - min_x + 1, max_y - min_y + 1
    if side < 1 or side > w or side > h or limit <= 0:
        return []
    grid = np.zeros((h, w), dtype=np.int32)
    for x, y in tiles:
        if min_x <= x <= max_x and min_y <= y <= max_y:
            grid[y - min_y, x - min_x] = 1
    prefix = np.zeros((h + 1, w + 1), dtype=np.int32)
    prefix[1:, 1:] = grid.cumsum(axis=0).cumsum(axis=1)
    m = side
    counts = prefix[m:, m:] - prefix[:-m, m:] - prefix[m:, :-m] + prefix[:-m, :-m]
    missing = m * m - counts
    rows, cols = np.nonzero((missing > 0) & (missing <= max_missing))
    if not len(rows):
        return []
    if centre is None:
        centre = ((min_x + max_x + 1) / 2, (min_y + max_y + 1) / 2)
    dist = np.hypot(cols + min_x + m / 2 - centre[0], rows + min_y + m / 2 - centre[1])
    order = np.lexsort((dist, missing[rows, cols]))[:limit]
    out = []
    for i in order:
        r, c = int(rows[i]), int(cols[i])
        holes = np.argwhere(grid[r:r + m, c:c + m] == 0)
        out.append({
            "side": m,
            "x": c + min_x,
            "y": r + min_y,
            "missing": [[int(dc) + c + min_x, int(dr) + r + min_y] for dr, dc in holes],
            "missing_count": int(len(holes)),
        })
    return out


def yard_components(index: dict, interior, yard, window) -> dict:
    """The interior tiles (#639) inside `window` (inclusive tile range
    (min_x, min_y, max_x, max_y)), labelled by their 4-connected interior
    component, with every component's size over the *full* history.

    That is everything a client needs to score yard growth exactly inside
    the window: collecting tiles can only add interior tiles next to them,
    and the new yard is the largest group those join, sized by the global
    sizes reported here (a component that runs past the window edge still
    counts whole). `yard` is the current yard's tile set, so the (largest)
    yard component is never re-walked.

    Returns {"yard_component": id or None, "components": [size of id 0,
    size of id 1, ...], "interior_runs": [[y, x_start, x_end, id], ...]}
    (rows sorted by y, x).
    """
    min_x, min_y, max_x, max_y = window
    inside = sorted((t for t in _tiles_in_range(index, min_x, min_y, max_x, max_y) if t in interior),
                    key=lambda t: (t[1], t[0]))
    labels: Dict[Tuple[int, int], int] = {}
    sizes: Dict[int, int] = {}
    yard_id = None
    for start in inside:
        if start in labels:
            continue
        cid = len(sizes)
        if start in yard:
            yard_id = cid
            sizes[cid] = len(yard)
            for t in inside:
                if t in yard:
                    labels[t] = cid
            continue
        seen = {start}
        stack = [start]
        while stack:
            x, y = stack.pop()
            for nb in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                if nb not in seen and nb in interior:
                    seen.add(nb)
                    stack.append(nb)
        sizes[cid] = len(seen)
        for t in inside:
            if t in seen:
                labels[t] = cid
    runs: List[List[int]] = []
    for (x, y) in inside:
        cid = labels[(x, y)]
        if runs and runs[-1][0] == y and runs[-1][2] == x - 1 and runs[-1][3] == cid:
            runs[-1][2] = x
        else:
            runs.append([y, x, x, cid])
    return {"yard_component": yard_id, "components": [sizes[i] for i in range(len(sizes))],
            "interior_runs": runs}


#: Most tied übersquadrat corners an achievements response lists; the
#: count of all of them is reported separately.
_MAX_UBERSQUADRAT_POSITIONS = 50


@dataclass
class TileCoverage:
    """Result of tile coverage computation.

    `visited` maps tile key ("x,y") to a trimmed placeholder value (#579),
    not the tile index's full per-tile detail — see _TRIMMED_TILE_VALUE.
    """
    visited: Dict[str, int] = field(default_factory=dict)
    total_in_bounds: int = 0
    bounds: Optional[Tuple[float, float, float, float]] = None
    computed_at: str = ""
    zoom: int = TILE_ZOOM
    # True when this snapshot was served from the last-published tile index
    # instead of waiting on an in-progress rebuild for this zoom (#563) — a
    # cold rebuild (or a #560 startup pre-warm) can take multiple seconds,
    # and a caller on a short client-side timeout would rather get an
    # immediate, possibly-slightly-stale answer than block for the full
    # rebuild. False for every normal (fresh-or-freshly-built) response.
    stale: bool = False
    # Identifies the full-history tile set this response was cut from. The
    # yard and übersquadrat live at /api/exploration/achievements (#637);
    # the client refetches them only when this changes, instead of every
    # coverage response carrying the whole yard (thousands of keys at
    # zoom 17, on every map pan).
    achievements_version: str = ""

    @property
    def visited_count(self) -> int:
        return len(self.visited)

    @property
    def coverage_pct(self) -> float:
        if self.total_in_bounds == 0:
            return 0.0
        # get_tile_coverage_all() (#556) trims outlier tiles out of `bounds`/
        # `total_in_bounds` while keeping the full ridden-tile set in `visited`
        # (so a genuinely-ridden far-away tile still shows up on the map) — so
        # visited_count can, in principle, include a handful of tiles outside
        # the reported bounds. Cap at 100% rather than surface a nonsensical
        # >100% "coverage" figure; the trimmed denominator is deliberately a
        # "core riding area" estimate, not a strict superset guarantee.
        return round(min(100.0, self.visited_count / self.total_in_bounds * 100), 1)

    def to_dict(self) -> dict:
        return {
            "visited": self.visited,
            "total_in_bounds": self.total_in_bounds,
            "visited_count": self.visited_count,
            "coverage_pct": self.coverage_pct,
            "bounds": self.bounds,
            "computed_at": self.computed_at,
            "zoom": self.zoom,
            "stale": self.stale,
            "achievements_version": self.achievements_version,
        }


def _bbox_cache_key(bounds: Tuple[float, float, float, float]) -> str:
    """Stable short hash for a (rounded) bbox, used to key per-bbox caches."""
    rounded = tuple(round(v, 5) for v in bounds)
    raw = ",".join(str(v) for v in rounded)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


# Grid size (degrees) that a water-polygon fetch's bounds get snapped to
# before keying/querying its on-disk cache (see _snap_bbox_to_grid). #562
# and #574 sped up what happens on a water-polygon cache miss (tighter
# Overpass timeouts, a bbox-prefilter ahead of the ray-cast) but neither
# touched _get_or_fetch_water_polygons's cache key itself, which is still
# the exact, pixel-precise viewport bbox explore.js sends on every
# pan/zoom — the same almost-always-miss pattern get_tile_coverage()'s
# docstring describes, just in the one cache that pattern wasn't fixed in.
# 0.5 is a bit larger than explore.js's COVERAGE_MAX_BBOX_DEGREES (0.45)
# so a typical single-viewport request lands inside one grid cell.
_WATER_POLYGON_GRID_DEGREES = 0.5


def _snap_bbox_to_grid(
    bounds: Tuple[float, float, float, float], grid_degrees: float
) -> Tuple[float, float, float, float]:
    """Expand `bounds` outward to the nearest enclosing multiple of
    `grid_degrees`, so nearby requests (a pan/zoom that only shifts the
    viewport slightly) resolve to the same snapped bbox and reuse the same
    cache entry instead of each keying its own."""
    south, west, north, east = bounds
    return (
        math.floor(south / grid_degrees) * grid_degrees,
        math.floor(west / grid_degrees) * grid_degrees,
        math.ceil(north / grid_degrees) * grid_degrees,
        math.ceil(east / grid_degrees) * grid_degrees,
    )


# Tukey's-fences trimming for _robust_tile_range (#556): a single activity
# geographically far from a rider's normal riding area (a trip, or a
# corrupted/erroneous GPS point) otherwise balloons get_tile_coverage_all()'s
# reported bounds to span the outlier, driving total_in_bounds into the tens
# of millions and coverage_pct to a permanent ~0% — verified on production
# data (5,849 visited tiles, but a bbox spanning nearly the whole globe).
_OUTLIER_IQR_MULTIPLIER = 3
# Below this many points, percentile statistics are too noisy to trust —
# just use the raw range (matches pre-fix behavior for small datasets).
_OUTLIER_MIN_SAMPLES = 20


def _robust_tile_range(coords: List[int]) -> Tuple[int, int]:
    """(min, max) of `coords`, excluding extreme outliers via Tukey's fences.

    Applied independently per axis (x, then y) since the bounding box this
    feeds is inherently an axis-aligned rectangle — an outlier tile's x and y
    don't need to be jointly extreme to distort that rectangle on one side.
    Falls back to the raw min/max when there are too few points to trust
    percentile statistics, or when the interquartile range is zero (a tight,
    degenerate cluster with no meaningful spread to trim).
    """
    if len(coords) < _OUTLIER_MIN_SAMPLES:
        return min(coords), max(coords)

    arr = np.asarray(coords)
    q1, q3 = np.percentile(arr, [25, 75])
    iqr = q3 - q1
    if iqr == 0:
        return int(arr.min()), int(arr.max())

    lower = q1 - _OUTLIER_IQR_MULTIPLIER * iqr
    upper = q3 + _OUTLIER_IQR_MULTIPLIER * iqr
    filtered = arr[(arr >= lower) & (arr <= upper)]
    if filtered.size == 0:
        return int(arr.min()), int(arr.max())
    return int(filtered.min()), int(filtered.max())


def lat_lon_to_tile(lat: float, lon: float, zoom: int = TILE_ZOOM) -> Tuple[int, int]:
    """Convert latitude/longitude to slippy-map tile indices."""
    n = 2 ** zoom
    x = int((lon + 180.0) / 360.0 * n)
    lat_rad = math.radians(lat)
    y = int((1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n)
    return x, y


def tile_to_bounds(x: int, y: int, zoom: int = TILE_ZOOM) -> Tuple[float, float, float, float]:
    """Convert tile indices to (south, west, north, east) bounds in degrees."""
    n = 2 ** zoom
    west = x / n * 360.0 - 180.0
    east = (x + 1) / n * 360.0 - 180.0
    north_rad = math.atan(math.sinh(math.pi * (1 - 2 * y / n)))
    south_rad = math.atan(math.sinh(math.pi * (1 - 2 * (y + 1) / n)))
    north = math.degrees(north_rad)
    south = math.degrees(south_rad)
    return south, west, north, east


def _segment_tiles(lat1: float, lon1: float, lat2: float, lon2: float, zoom: int) -> List[Tuple[int, int]]:
    """
    Exact set of tiles a GPS segment passes through, via grid traversal
    (2D DDA / "supercover line", per Amanatides & Woo) in continuous
    tile-space rather than sampling points at a fixed interval.

    This replaces distance-based interpolation for tile coverage: instead
    of guessing how finely to resample a segment so no tile gets skipped
    (and re-tuning that guess per zoom level), it walks the exact set of
    grid cells the line crosses — O(tiles crossed) instead of O(samples),
    and correct at any zoom without a tunable interval. This is what makes
    squadratinho (zoom 17) coverage tractable: a sparse, simplified summary
    polyline with long segments no longer needs thousands of interpolated
    samples per segment, just the handful of tiles it actually crosses.
    """
    n = 2 ** zoom
    fx1 = (lon1 + 180.0) / 360.0 * n
    fx2 = (lon2 + 180.0) / 360.0 * n
    fy1 = (1.0 - math.asinh(math.tan(math.radians(lat1))) / math.pi) / 2.0 * n
    fy2 = (1.0 - math.asinh(math.tan(math.radians(lat2))) / math.pi) / 2.0 * n

    x0, y0 = int(fx1), int(fy1)
    x1, y1 = int(fx2), int(fy2)

    if x0 == x1 and y0 == y1:
        return [(x0, y0)]

    dx, dy = fx2 - fx1, fy2 - fy1
    step_x = 1 if dx > 0 else -1
    step_y = 1 if dy > 0 else -1

    if dx != 0:
        t_delta_x = abs(1.0 / dx)
        t_max_x = ((x0 + (1 if step_x > 0 else 0)) - fx1) / dx
    else:
        t_delta_x = t_max_x = float("inf")

    if dy != 0:
        t_delta_y = abs(1.0 / dy)
        t_max_y = ((y0 + (1 if step_y > 0 else 0)) - fy1) / dy
    else:
        t_delta_y = t_max_y = float("inf")

    x, y = x0, y0
    tiles = [(x, y)]
    # Safety cap: a single segment shouldn't legitimately cross more tiles
    # than this even at squadratinho zoom; guards against pathological
    # data (e.g. a corrupted point pair spanning half the globe).
    for _ in range(20_000):
        if (x, y) == (x1, y1):
            break
        if t_max_x < t_max_y:
            x += step_x
            t_max_x += t_delta_x
        else:
            y += step_y
            t_max_y += t_delta_y
        tiles.append((x, y))

    return tiles


def _activity_tiles(coords: List[Tuple[float, float]], zoom: int) -> Set[Tuple[int, int]]:
    """All tiles an activity's decoded GPS track passes through, exactly."""
    if not coords:
        return set()
    if len(coords) == 1:
        lat, lon = coords[0]
        return {lat_lon_to_tile(lat, lon, zoom)}

    tiles: Set[Tuple[int, int]] = set()
    for i in range(1, len(coords)):
        lat1, lon1 = coords[i - 1]
        lat2, lon2 = coords[i]
        tiles.update(_segment_tiles(lat1, lon1, lat2, lon2, zoom))
    return tiles


# ── Water geometry (#525, #603, #604) ─────────────────────────────
#
# Pure-Python/numpy helpers that turn an Overpass water/coastline response
# into "water groups" — lists of rings combined under the even-odd rule —
# and rasterize those groups onto a slippy-map tile grid.


def _normalize_boxes(bounds) -> List[Tuple[float, float, float, float]]:
    """Accept one (south, west, north, east) box or a list of them."""
    if not bounds:
        return []
    if isinstance(bounds[0], (int, float)):
        return [tuple(bounds)]
    return [tuple(b) for b in bounds]


def _pt_key(pt) -> Tuple[float, float]:
    """Endpoint identity for stitching ways — OSM coordinates are stored at
    1e-7 degree precision, so two ways sharing a node round to the same key."""
    return (round(pt[0], 7), round(pt[1], 7))


def _join_ways(lines: List[list], directed: bool) -> List[list]:
    """Stitch ways that share endpoints into longer chains/rings.

    `directed` keeps every way's own direction (coastline ways, whose
    direction encodes which side is water); otherwise a way may be reversed
    to fit (multipolygon member ways, which OSM doesn't orient consistently).
    """
    chains = {i: list(line) for i, line in enumerate(lines) if len(line) >= 2}
    starts: Dict[Tuple[float, float], Set[int]] = {}
    ends: Dict[Tuple[float, float], Set[int]] = {}
    for i, c in chains.items():
        starts.setdefault(_pt_key(c[0]), set()).add(i)
        ends.setdefault(_pt_key(c[-1]), set()).add(i)

    def detach(i: int) -> list:
        c = chains.pop(i)
        starts[_pt_key(c[0])].discard(i)
        ends[_pt_key(c[-1])].discard(i)
        return c

    out = []
    while chains:
        chain = detach(next(iter(chains)))
        # Extend the tail, then the head, until closed or nothing fits.
        while _pt_key(chain[0]) != _pt_key(chain[-1]):
            k = _pt_key(chain[-1])
            if starts.get(k):
                chain.extend(detach(next(iter(starts[k])))[1:])
            elif not directed and ends.get(k):
                chain.extend(detach(next(iter(ends[k])))[::-1][1:])
            else:
                break
        while _pt_key(chain[0]) != _pt_key(chain[-1]):
            k = _pt_key(chain[0])
            if ends.get(k):
                chain[:0] = detach(next(iter(ends[k])))[:-1]
            elif not directed and starts.get(k):
                chain[:0] = detach(next(iter(starts[k])))[::-1][:-1]
            else:
                break
        out.append(chain)
    return out


def _parse_overpass_water(elements: list) -> Tuple[List[list], List[list]]:
    """Overpass `out geom` elements -> (water groups, coastline chains).

    A water group is a list of [lat, lon] rings (one for a `natural=water`
    way; a multipolygon relation's stitched outer and inner rings); a
    coastline chain is a directed polyline with land on the left and water
    on the right. Coordinates are rounded to 1e-6 degrees (~10 cm) to keep
    the cache files small.
    """
    def pts_of(geometry):
        return [[round(pt["lat"], 6), round(pt["lon"], 6)] for pt in geometry]

    water: List[list] = []
    coastline: List[list] = []
    for element in elements:
        etype = element.get("type")
        tags = element.get("tags") or {}
        if etype == "way" and element.get("geometry"):
            pts = pts_of(element["geometry"])
            if tags.get("natural") == "coastline":
                if len(pts) >= 2:
                    coastline.append(pts)
            elif len(pts) >= 3:
                water.append([pts])
        elif etype == "relation":
            members = [
                pts_of(m["geometry"])
                for m in element.get("members", [])
                if m.get("role") in ("outer", "inner") and m.get("geometry")
            ]
            rings = [r for r in _join_ways(members, directed=False) if len(r) >= 3]
            if rings:
                water.append(rings)
    return water, _join_ways(coastline, directed=True)


def _water_query_parts(bounds: Tuple[float, float, float, float], need_water: bool, need_coast: bool) -> List[str]:
    """Overpass query statements for a snapped cell's missing water and/or
    coastline (shared by the in-request and background paths)."""
    south, west, north, east = bounds
    bbox = f"({south},{west},{north},{east})"
    parts = []
    if need_water:
        parts += [
            f'way["natural"="water"]{bbox}(if: length() > {_MIN_WATER_WAY_PERIMETER_M});',
            f'relation["natural"="water"]{bbox};',
        ]
    if need_coast:
        parts.append(f'way["natural"="coastline"]{bbox};')
    return parts


def _water_groups_from_cache(raw) -> Optional[List[list]]:
    """Water groups from a current-version water_<key>.json body; None (a
    cache miss) for a legacy or older-version file, or anything unreadable —
    see _WATER_CACHE_VERSION."""
    if isinstance(raw, dict) and raw.get("version") == _WATER_CACHE_VERSION:
        return raw.get("water", [])
    return None


def _coastline_from_cache(raw) -> Optional[List[list]]:
    if isinstance(raw, dict) and raw.get("version") == _WATER_CACHE_VERSION:
        return raw.get("coastline", [])
    return None


def _ring_bbox(rings: List[np.ndarray]) -> Tuple[float, float, float, float]:
    """(south, west, north, east) of a group of rings."""
    lats = np.concatenate([r[:, 0] for r in rings])
    lons = np.concatenate([r[:, 1] for r in rings])
    return float(lats.min()), float(lons.min()), float(lats.max()), float(lons.max())


def _build_water_groups(
    water: List[list], coastline: List[list], rect: Tuple[float, float, float, float],
) -> list:
    """Water groups + coastline chains -> [(bbox, [ring arrays]), ...] ready
    to rasterize. Coastline chains become one extra group, clipped to `rect`
    (the snapped fetch rectangle)."""
    groups = []
    for group in water:
        rings = [np.asarray(r, dtype=float) for r in group if len(r) >= 3]
        if rings:
            groups.append((_ring_bbox(rings), rings))
    coast_rings = _coastline_water_rings(coastline, rect)
    if coast_rings:
        rings = [np.asarray(r, dtype=float) for r in coast_rings]
        groups.append((_ring_bbox(rings), rings))
    return groups


def _signed_area(ring: list) -> float:
    """Shoelace area in (lon, lat) space: > 0 counter-clockwise."""
    area = 0.0
    n = len(ring)
    for i in range(n):
        y1, x1 = ring[i]
        y2, x2 = ring[(i + 1) % n]
        area += x1 * y2 - x2 * y1
    return area / 2.0


def _clip_segment(p, q, rect) -> Optional[Tuple[float, float]]:
    """Liang-Barsky: the [t0, t1] parameter range of segment p->q inside
    `rect`, or None if it misses entirely."""
    south, west, north, east = rect
    y0, x0 = p
    y1, x1 = q
    dx, dy = x1 - x0, y1 - y0
    t0, t1 = 0.0, 1.0
    for pk, qk in ((-dx, x0 - west), (dx, east - x0), (-dy, y0 - south), (dy, north - y0)):
        if pk == 0:
            if qk < 0:
                return None
            continue
        r = qk / pk
        if pk < 0:
            t0 = max(t0, r)
        else:
            t1 = min(t1, r)
        if t0 > t1:
            return None
    return t0, t1


def _clip_polyline(points: list, rect) -> List[list]:
    """Split a polyline into its pieces inside `rect`."""
    pieces: List[list] = []
    cur: Optional[list] = None
    for p, q in zip(points, points[1:]):
        res = _clip_segment(p, q, rect)
        if res is None:
            if cur is not None:
                pieces.append(cur)
                cur = None
            continue
        t0, t1 = res
        a = (p[0] + (q[0] - p[0]) * t0, p[1] + (q[1] - p[1]) * t0)
        b = (p[0] + (q[0] - p[0]) * t1, p[1] + (q[1] - p[1]) * t1)
        if cur is None:
            cur = [a]
        cur.append(b)
        if t1 < 1.0:
            pieces.append(cur)
            cur = None
    if cur is not None:
        pieces.append(cur)
    return pieces


def _coastline_water_rings(chains: List[list], rect) -> List[list]:
    """Close directed coastline chains (water on the right) into water-side
    rings within `rect` (#603).

    Chains are clipped to the rectangle; each clipped piece enters and exits
    through the rectangle boundary. Starting from a piece's exit, walking
    the boundary clockwise keeps the water on the right, so the ring runs
    along the boundary (picking up any corners on the way) to the next
    piece's entry, follows that piece, and so on until it closes. Chains
    that close inside the rectangle are kept as-is: clockwise is enclosed
    water, counter-clockwise an island. With no chain crossing the boundary
    the rectangle is all water if its outermost closed ring is an island,
    and otherwise has no coastline water beyond those closed rings.

    Pieces that start or end inside the rectangle are broken data (a
    coastline gap) and are dropped; all returned rings form one even-odd
    group. A rectangle with no coastline at all — say, a snapped cell
    entirely in the middle of Lake Michigan — can't be told apart from
    inland and yields nothing.
    """
    south, west, north, east = rect
    width, height = east - west, north - south
    perimeter = 2 * (width + height)
    eps = 1e-9 * max(1.0, width, height)

    def on_boundary(pt) -> bool:
        lat, lon = pt
        return min(abs(lat - north), abs(lat - south), abs(lon - east), abs(lon - west)) <= eps

    def inside(pt) -> bool:
        return south <= pt[0] <= north and west <= pt[1] <= east

    def perimeter_pos(pt) -> float:
        # Clockwise from the NW corner: top edge east, right edge south,
        # bottom edge west, left edge north.
        lat, lon = pt
        d = [abs(lat - north), abs(lon - east), abs(lat - south), abs(lon - west)]
        edge = d.index(min(d))
        if edge == 0:
            return lon - west
        if edge == 1:
            return width + (north - lat)
        if edge == 2:
            return width + height + (east - lon)
        return 2 * width + height + (lat - south)

    corners = [
        (0.0, (north, west)),
        (width, (north, east)),
        (width + height, (south, east)),
        (2 * width + height, (south, west)),
    ]

    closed_rings: List[list] = []
    pieces: List[list] = []
    for chain in chains:
        if len(chain) < 2:
            continue
        pts = [tuple(p) for p in chain]
        if _pt_key(pts[0]) == _pt_key(pts[-1]) and len(pts) >= 4:
            ring = pts[:-1]
            outside_idx = next((i for i, p in enumerate(ring) if not inside(p)), None)
            if outside_idx is None:
                closed_rings.append(ring)
                continue
            # Rotate so the ring starts (and ends) outside the rectangle —
            # then every clipped piece enters and exits via the boundary.
            pts = ring[outside_idx:] + ring[:outside_idx] + [ring[outside_idx]]
        for piece in _clip_polyline(pts, rect):
            if len(piece) < 2 or all(_pt_key(p) == _pt_key(piece[0]) for p in piece):
                continue
            if not (on_boundary(piece[0]) and on_boundary(piece[-1])):
                logger.debug("Dropping coastline piece with an end inside the clip rectangle")
                continue
            pieces.append(piece)

    rings: List[list] = []
    if pieces:
        t_in = [perimeter_pos(p[0]) for p in pieces]
        t_out = [perimeter_pos(p[-1]) for p in pieces]
        used = [False] * len(pieces)
        for start in range(len(pieces)):
            if used[start]:
                continue
            ring: List[tuple] = []
            cur = start
            for _ in range(len(pieces) + 1):
                used[cur] = True
                ring.extend(pieces[cur])
                best, best_d = start, (t_in[start] - t_out[cur]) % perimeter
                for j in range(len(pieces)):
                    if used[j]:
                        continue
                    d = (t_in[j] - t_out[cur]) % perimeter
                    if d < best_d:
                        best, best_d = j, d
                for d_corner, corner in sorted(
                    ((ct - t_out[cur]) % perimeter, cpt) for ct, cpt in corners
                ):
                    if 0 < d_corner < best_d:
                        ring.append(corner)
                if best == start:
                    break
                cur = best
            if len(ring) >= 3:
                rings.append(ring)
        rings.extend(closed_rings)
    elif closed_rings:
        rings.extend(closed_rings)
        outermost = max(closed_rings, key=lambda r: abs(_signed_area(r)))
        if _signed_area(outermost) > 0:  # an island: the sea surrounds it
            rings.append([(north, west), (north, east), (south, east), (south, west)])
    return rings


def _rasterize_water_groups(
    groups: List[List[np.ndarray]], zoom: int,
    min_tx: int, max_tx: int, min_ty: int, max_ty: int,
) -> np.ndarray:
    """Boolean [ty, tx] mask of tiles whose center falls inside water.

    Each group is a list of rings combined under the even-odd rule (so an
    island ring punches a hole); groups are unioned. Same half-open
    crossing rule as a classic ray-cast point-in-polygon test, but done as
    a numpy scanline — every ring edge is intersected with each tile row it
    spans once, instead of every tile being tested against every edge
    (#604). Each row's crossings, sorted by longitude and paired up, give
    the water intervals; a per-row difference array unions them.
    """
    n_rows, n_cols = max_ty - min_ty + 1, max_tx - min_tx + 1
    mask = np.zeros((max(n_rows, 0), max(n_cols, 0)), dtype=bool)
    if n_rows <= 0 or n_cols <= 0 or not groups:
        return mask

    row_lats = np.array([
        (b[0] + b[2]) / 2 for b in (tile_to_bounds(min_tx, ty, zoom) for ty in range(min_ty, max_ty + 1))
    ])
    col_lons = np.array([
        (b[1] + b[3]) / 2 for b in (tile_to_bounds(tx, min_ty, zoom) for tx in range(min_tx, max_tx + 1))
    ])
    asc_lats = row_lats[::-1]  # rows run north -> south; searchsorted needs ascending

    a_parts, b_parts, g_parts = [], [], []
    for gid, rings in enumerate(groups):
        for ring in rings:
            if len(ring) < 3:
                continue
            a_parts.append(ring)
            b_parts.append(np.roll(ring, -1, axis=0))
            g_parts.append(np.full(len(ring), gid))
    if not a_parts:
        return mask
    a = np.concatenate(a_parts)
    b = np.concatenate(b_parts)
    gid = np.concatenate(g_parts)
    ya, xa, yb, xb = a[:, 0], a[:, 1], b[:, 0], b[:, 1]

    # An edge crosses a row's center latitude when min(ya, yb) <= lat < max(ya, yb).
    i0 = np.searchsorted(asc_lats, np.minimum(ya, yb), side="left")
    i1 = np.searchsorted(asc_lats, np.maximum(ya, yb), side="left")
    counts = i1 - i0
    total = int(counts.sum())
    if total == 0:
        return mask
    edge = np.repeat(np.arange(len(counts)), counts)
    asc_idx = np.repeat(i0, counts) + (np.arange(total) - np.repeat(np.cumsum(counts) - counts, counts))
    lat = asc_lats[asc_idx]
    x = xa[edge] + (xb[edge] - xa[edge]) * (lat - ya[edge]) / (yb[edge] - ya[edge])
    row = n_rows - 1 - asc_idx

    # Every (group, row) has an even number of crossings, so after sorting
    # consecutive pairs never straddle two groups or rows.
    order = np.lexsort((x, row, gid[edge]))
    x, row = x[order], row[order]
    x0, x1, r = x[0::2], x[1::2], row[0::2]
    # Tile centers c with x0 <= c < x1 are inside.
    c0 = np.searchsorted(col_lons, x0, side="left")
    c1 = np.searchsorted(col_lons, x1, side="left")
    keep = c1 > c0
    diff = np.zeros((n_rows, n_cols + 1), dtype=np.int32)
    np.add.at(diff, (r[keep], c0[keep]), 1)
    np.add.at(diff, (r[keep], c1[keep]), -1)
    return np.cumsum(diff, axis=1)[:, :n_cols] > 0


def _mask_to_runs(mask: np.ndarray, min_tx: int, min_ty: int) -> List[List[int]]:
    """[[y, x_start, x_end], ...] (x inclusive) for each horizontal run of
    True cells in a [ty, tx] mask."""
    if mask.size == 0 or not mask.any():
        return []
    padded = np.zeros((mask.shape[0], mask.shape[1] + 2), dtype=np.int8)
    padded[:, 1:-1] = mask
    d = np.diff(padded, axis=1)
    run_starts = np.argwhere(d == 1)
    run_ends = np.argwhere(d == -1)
    return [
        [int(min_ty + r), int(min_tx + c0), int(min_tx + c1 - 1)]
        for (r, c0), (_, c1) in zip(run_starts, run_ends)
    ]



_RIDE_TYPES = frozenset({"Ride", "EBikeRide", "GravelRide", "MountainBikeRide"})


def _field(activity, name):
    """An activity field from either a cached dict or an Activity object."""
    if isinstance(activity, dict):
        return activity.get(name)
    return getattr(activity, name, None)


class CoverageTracker:
    """Compute tile coverage from Strava activity GPS data."""

    def __init__(self, config, activities_source: Optional[Callable[[], list]] = None):
        """activities_source: optional callable returning the activity list
        (Activity objects or dicts). The web app passes the worker's shared
        parsed copy (#655), which follows activities.json by mtime; without
        it the tracker parses the file itself and keeps the rides."""
        self.config = config
        self._activities_source = activities_source
        # (source list, its rides) — the source list is replaced, not
        # mutated, when the file changes, so identity says it's current.
        self._rides_memo: Optional[Tuple[list, list]] = None
        self.zoom = setting(config, 'exploration.tile_zoom_level')
        self.cache_dir = Path("data/cache")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        removed = self._sweep_legacy_coverage_tile_files()
        if removed:
            logger.info("Removed %d legacy coverage_tiles_*.json cache file(s) (#555)", removed)
        self._activities_cache: Optional[List[dict]] = None
        # In-memory copy of each zoom's tile index (see _build_or_update_tile_index),
        # keyed by zoom. Avoids re-reading/re-parsing the on-disk index on every
        # request once a worker thread has built it once.
        self._tile_index_cache: Dict[int, dict] = {}
        # zoom -> (tiles set the achievements were computed from, result,
        # interior tiles, index).
        # The index is copy-on-write (see _build_or_update_tile_index), so
        # an identity check on its tiles set says whether they're current.
        # The per-zoom locks keep the prewarm thread and a first request
        # from both computing them (seconds at zoom 17 on the Pi).
        self._achievements_cache: Dict[int, Tuple[frozenset, dict]] = {}
        self._achievements_locks: Dict[int, threading.Lock] = {
            TILE_ZOOM: threading.Lock(), SQUADRATINHO_ZOOM: threading.Lock(),
        }
        # Per-zoom locks (#558) rather than one lock shared across every
        # zoom — a cold rebuild at one zoom (e.g. squadratinho, zoom 17)
        # would otherwise serialize reads/writes at an already-warm zoom
        # (squadrat, zoom 14) behind it. Lazily created per zoom by
        # _get_zoom_lock(); _tile_index_locks_lock guards only that
        # lazy-creation step, never held across a build/read.
        self._tile_index_locks: Dict[int, threading.Lock] = {}
        self._tile_index_locks_lock = threading.Lock()
        # Negative cache for Overpass failures (#562): endpoint -> wall-clock
        # timestamp until which fresh requests fail fast instead of retrying.
        self._overpass_failure_until: Dict[str, float] = {}
        self._overpass_failure_lock = threading.Lock()
        # Per-(snapped-bbox) locks so concurrent requests for the same water-
        # polygon cache key (e.g. explore.js "both" mode's zoom=14 and
        # zoom=17 roadless-tile calls, which share identical bounds) share
        # one Overpass fetch instead of each firing its own redundant query
        # and racing to write the same cache file. Same lazy-creation
        # pattern as _get_zoom_lock/_tile_index_locks_lock above.
        self._water_polygon_locks: Dict[str, threading.Lock] = {}
        self._water_polygon_locks_lock = threading.Lock()
        # key -> ((mtime_ns, size), water groups); see _WATER_POLYGON_MEMO_SIZE.
        self._water_polygon_memo: "OrderedDict[str, Tuple[Tuple[int, int], list]]" = OrderedDict()
        self._water_polygon_memo_lock = threading.Lock()
        # Caps concurrent Overpass calls across *all* bboxes (#598) — the
        # per-key lock above only de-dups requests for the *same* bbox;
        # this bounds how many different-bbox calls can block a thread at
        # once, so the app's small shared thread pool always keeps headroom
        # for fast, local-only endpoints even when several new areas are
        # queried in quick succession or Overpass itself is slow.
        self._overpass_semaphore = threading.BoundedSemaphore(_MAX_CONCURRENT_OVERPASS_CALLS)
        # Background water downloads (see _OVERPASS_BACKGROUND_*): at most
        # one in flight; per-cell retry-after after a failure; and cells whose
        # in-request query already timed out, so later requests go straight
        # to the background download instead of each paying another timeout.
        self._water_bg_lock = threading.Lock()
        self._water_bg_running: Optional[str] = None
        self._water_bg_retry_after: Dict[str, float] = {}
        self._slow_water_cells: set = set()

    # ------------------------------------------------------------------
    # Activity loading
    # ------------------------------------------------------------------

    def _load_activities(self) -> list:
        """Ride activities for coverage (Activity objects or dicts)."""
        if self._activities_cache is not None:
            return self._activities_cache
        if self._activities_source is not None:
            source = self._activities_source() or []
            memo = self._rides_memo
            if memo is not None and memo[0] is source:
                return memo[1]
            rides = [a for a in source
                     if _field(a, "type") in _RIDE_TYPES or _field(a, "sport_type") in _RIDE_TYPES]
            self._rides_memo = (source, rides)
            return rides

        path = Path("data/cache/activities.json")
        if not path.exists():
            logger.warning("No activities cache found at %s", path)
            self._activities_cache = []
            return self._activities_cache

        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)

            activities = data if isinstance(data, list) else data.get("activities", [])
            activities = [
                a for a in activities
                if a.get("type") in _RIDE_TYPES or a.get("sport_type") in _RIDE_TYPES
            ]
            logger.info("Loaded %d ride activities for coverage analysis", len(activities))
            self._activities_cache = activities
        except (json.JSONDecodeError, OSError) as exc:
            logger.error("Failed to load activities: %s", exc)
            self._activities_cache = []

        return self._activities_cache

    def _decode_activity_coords(self, activity) -> List[Tuple[float, float]]:
        """Decode an activity's polyline to a list of (lat, lon) tuples."""
        encoded = _field(activity, "polyline")
        if not encoded:
            return []
        try:
            return polyline_codec.decode(encoded)
        except Exception:
            return []

    def tiles_crossed_by_path(
        self, coords: List[Tuple[float, float]], zoom: int
    ) -> Set[Tuple[int, int]]:
        """All tiles an arbitrary lat/lon path crosses, exactly.

        Same exact grid-traversal ground truth used for scoring recorded
        activities (`_activity_tiles`), exposed so a *planned* route (e.g. an
        ORS road-route polyline that hasn't been ridden yet) can be checked
        against it before claiming tile coverage in the UI.
        """
        return _activity_tiles(coords, zoom)

    # ------------------------------------------------------------------
    # Tile coverage
    # ------------------------------------------------------------------

    def _tile_index_path(self, zoom: int) -> Path:
        return self.cache_dir / f"tile_index_{zoom}.json"

    def _load_tile_index_from_disk(self, zoom: int) -> Optional[dict]:
        path = self._tile_index_path(zoom)
        if not path.exists():
            return None
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            raw_tiles = data["tiles"]
            if isinstance(raw_tiles, dict):
                # Version 1: {"x,y": {...}} — convert instead of rebuilding.
                tiles = []
                for key in raw_tiles:
                    x, y = key.split(",")
                    tiles.append((int(x), int(y)))
            else:
                tiles = [(int(x), int(y)) for x, y in raw_tiles]
            return _make_tile_index(data["indexed_activity_ids"], tiles)
        except (json.JSONDecodeError, OSError, KeyError, ValueError, TypeError):
            logger.warning("Tile index cache at %s is missing/corrupt — will rebuild", path)
            return None

    def _write_tile_index_atomic(self, zoom: int, index: dict) -> None:
        """Atomic write (temp file + os.replace) so a mid-write crash or a
        concurrent reader never observes a torn/partial JSON file."""
        path = self._tile_index_path(zoom)
        payload = {
            "version": _TILE_INDEX_VERSION,
            "indexed_activity_ids": sorted(index["indexed_activity_ids"], key=str),
            "tiles": sorted(index["tiles"]),
            "computed_at": datetime.now(timezone.utc).isoformat(),
        }
        tmp_path = path.with_name(f"{path.name}.tmp{os.getpid()}")
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            secure_chmod(tmp_path)
            os.replace(tmp_path, path)
            secure_chmod(path)
        except OSError as exc:
            logger.warning("Failed to write tile index cache: %s", exc)
            try:
                tmp_path.unlink()
            except OSError:
                pass

    def _get_zoom_lock(self, zoom: int) -> threading.Lock:
        """Return the lock guarding zoom `zoom`'s tile index, creating it on
        first use (#558). Per-zoom rather than one global lock so a cold
        rebuild at one zoom doesn't block reads/writes at an already-warm
        zoom. The outer unlocked check avoids taking
        _tile_index_locks_lock on every call once a zoom's lock exists.
        """
        lock = self._tile_index_locks.get(zoom)
        if lock is not None:
            return lock
        with self._tile_index_locks_lock:
            lock = self._tile_index_locks.get(zoom)
            if lock is None:
                lock = threading.Lock()
                self._tile_index_locks[zoom] = lock
            return lock

    def _get_water_polygon_lock(self, key: str) -> threading.Lock:
        """Return the lock guarding water-polygon cache key `key` (a snapped
        bbox's cache key), creating it on first use. Per-key rather than one
        global lock so concurrent requests for different areas stay
        independent; only requests for the same snapped bbox serialize
        behind one Overpass fetch."""
        lock = self._water_polygon_locks.get(key)
        if lock is not None:
            return lock
        with self._water_polygon_locks_lock:
            lock = self._water_polygon_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._water_polygon_locks[key] = lock
            return lock

    def _build_or_update_tile_index(self, zoom: int) -> dict:
        """Return the tile index for `zoom` (see _make_tile_index): the set
        of (tx, ty) tiles ridden by the activities currently in the cache.

        Replaces the old per-bbox rescan-from-scratch cache: every activity's
        polyline is decoded and folded into this index at most once (tracked
        by activity id, not a "last id" watermark — data_fetcher.py rewrites
        activities.json as a merged-and-resorted whole on every fetch, so a
        watermark would miss activities inserted anywhere but the tail).
        Bbox queries (get_tile_coverage) then just filter this flat dict by
        tile range — no polyline decoding on the request path at all once the
        index is warm.

        invalidate_caches() now runs automatically after every activity
        fetch/analyze/backfill (see the three call sites in
        app/api/data_bp.py) and clears the in-memory index/activities cache
        so this call reloads from disk and diffs against fresh data (#571).
        This also self-heals independent of that, on *every* call, by
        diffing the currently-loaded activity ids against what's indexed
        rather than assuming the index is fresh just because it exists on
        disk — that still matters for e.g. a long-running dev process, or
        any other path that touches activities.json without going through
        invalidate_caches().

        Activities that have left the cache (deduplicated, deleted by Data
        Cleanup) trigger a rebuild of this zoom, so they stop contributing
        tiles (#659); the index keeps no per-tile activity list to subtract
        from, and removals are rare.

        Guarded by a per-zoom lock (#558), not one lock shared across every
        zoom, so a cold rebuild at one zoom doesn't serialize reads/writes
        at an already-warm zoom behind it. Updates are copy-on-write: a new
        index (frozensets and a fresh bucket dict) is built and published
        with a single `self._tile_index_cache[zoom] = index` assignment —
        atomic under the GIL. A caller that grabbed a
        reference to the old `index` before this ran (e.g. get_tile_coverage(),
        which iterates index["tiles"] *after* this lock is released) keeps
        iterating a snapshot that's never mutated out from under it, no
        matter what runs next. This is what fixes the dict-mutated-during-
        iteration race from #559 (merged into #558): under the old design,
        a concurrent rebuild mutated the exact same dict object a reader
        elsewhere was iterating.
        """
        with self._get_zoom_lock(zoom):
            return self._build_or_update_tile_index_locked(zoom)

    def _build_or_update_tile_index_locked(self, zoom: int) -> dict:
        """Body of _build_or_update_tile_index(), assuming the caller
        already holds self._get_zoom_lock(zoom). Split out so
        _get_tile_index_or_stale() (#563) can do its own non-blocking
        `acquire` and then run the exact same build logic, instead of
        duplicating it."""
        index = self._tile_index_cache.get(zoom)
        if index is None:
            index = self._load_tile_index_from_disk(zoom)
        if index is None:
            index = _make_tile_index((), ())

        activities = self._load_activities()
        current_ids = {i for i in (_field(a, "id") for a in activities) if i is not None}
        # An empty load (missing/unreadable activities.json — _load_activities
        # returns [] for both) is not "every activity was deleted": keep the
        # index rather than wiping it.
        removed_ids = index["indexed_activity_ids"] - current_ids if current_ids else frozenset()
        if removed_ids:
            logger.info(
                "Tile index (zoom=%d): %d indexed activities left the cache — rebuilding",
                zoom, len(removed_ids),
            )
            index = _make_tile_index((), ())
        new_ids = current_ids - index["indexed_activity_ids"]

        if new_ids:
            start = time.monotonic()
            decoded_count = 0
            new_tiles = set(index["tiles"])
            for act in activities:
                if _field(act, "id") not in new_ids:
                    continue
                coords = self._decode_activity_coords(act)
                decoded_count += 1
                if coords:
                    new_tiles.update(_activity_tiles(coords, zoom))

            index = _make_tile_index(index["indexed_activity_ids"] | new_ids, new_tiles)

            logger.info(
                "Tile index (zoom=%d) updated: %d new activities decoded in %.2fs (total indexed=%d, tiles=%d)",
                zoom, decoded_count, time.monotonic() - start,
                len(index["indexed_activity_ids"]), len(index["tiles"]),
            )
        if new_ids or removed_ids:
            self._write_tile_index_atomic(zoom, index)

        self._tile_index_cache[zoom] = index
        return index

    def _get_tile_index_or_stale(self, zoom: int) -> Tuple[dict, bool]:
        """Non-blocking tile-index fetch for the request path (#563).

        Returns (index, stale). If zoom's lock is free, this acquires it
        and runs the normal build/update in-line (stale=False) — identical
        to calling _build_or_update_tile_index(zoom) directly. If the lock
        is already held (a rebuild — cold start, #560 pre-warm, or another
        request — is in progress for this zoom), this does NOT block:
        it immediately returns the last-published in-memory snapshot
        (stale=True) so the caller can respond right away instead of
        waiting out the full rebuild. The rebuild already in progress
        continues in the background under the lock as before and will
        publish a fresh snapshot for the next request.

        Falls back to the normal blocking build only when there is no
        snapshot at all yet to serve as "stale" — a genuinely cold zoom
        with two first-requests racing each other, where returning nothing
        would be worse than a brief wait.
        """
        lock = self._get_zoom_lock(zoom)
        if lock.acquire(blocking=False):
            try:
                return self._build_or_update_tile_index_locked(zoom), False
            finally:
                lock.release()

        cached = self._tile_index_cache.get(zoom)
        if cached is not None:
            logger.info(
                "get_tile_coverage(zoom=%d): rebuild already in progress — serving stale snapshot (%d tiles)",
                zoom, len(cached["tiles"]),
            )
            return cached, True

        logger.info(
            "get_tile_coverage(zoom=%d): rebuild in progress and no snapshot published yet — blocking",
            zoom,
        )
        return self._build_or_update_tile_index(zoom), False

    @staticmethod
    def _achievements_version(index: dict) -> str:
        """Short id of the index's tile set. A frozenset of int tuples
        hashes the same in every process and caches its hash, so this is
        O(tiles) once per index, then free."""
        return format(hash(index["tiles"]) & 0xFFFFFFFFFFFF, "x")

    def get_achievements(self, zoom: Optional[int] = None) -> dict:
        """Yard and übersquadrat over the full ride history at `zoom` (#637).

        Computed once per tile-index version (the prewarm thread does it
        after each build) and then served from memory. Squadrats has no
        water exception, so neither is clipped to rideable tiles.
        """
        zoom = zoom or self.zoom
        _, result, _, stale, _ = self._achievements_state(zoom)
        return {**result, "stale": stale}

    def get_achievement_delta(self, zoom: int, claimed) -> dict:
        """How a route claiming the (x, y) tiles `claimed` at `zoom` would
        change the full-history yard and übersquadrat (#640):
        {"yard": {"before", "after"}, "ubersquadrat": {"before", "after"}}.
        Incremental over the cached achievements, so it costs milliseconds
        rather than a full recompute per route."""
        index, result, interior, _, _ = self._achievements_state(zoom)
        return achievement_delta(
            index, interior, result["yard"]["size"], result["ubersquadrat"]["n"], claimed,
        )

    @staticmethod
    def _check_window(window) -> None:
        min_x, min_y, max_x, max_y = window
        if max_x < min_x or max_y < min_y:
            raise ValueError("empty tile window")
        if (max_x - min_x + 1) * (max_y - min_y + 1) > _MAX_OBJECTIVE_WINDOW_CELLS:
            raise ValueError("tile window too large")

    def get_ubersquadrat_candidates(self, zoom: int, window, lookahead: bool = True,
                                    centre=None) -> dict:
        """The next-size übersquadrat squares a ride near `window` could
        complete (#638), from the full tile index.

        `window` is the inclusive tile range the rider can reach (the
        loaded coverage area). Squares of side n + 1 (and n + 2 when
        `lookahead`) are listed when their top-left lies within one side of
        it, so a square straddling its edge still counts; the client drops
        any whose missing tiles it can't reach or that are open water.
        A square may hold at most max(2n + 1, 8) missing tiles for n + 1
        (growing the current square in place needs exactly 2n + 1), and
        proportionally more for n + 2.
        """
        index, result, _, stale, _ = self._achievements_state(zoom)
        u = result["ubersquadrat"]
        n = u["n"]
        sides = [n + 1] + ([n + 2] if lookahead else [])
        m_max = sides[-1]
        min_x, min_y, max_x, max_y = window
        grown = (min_x - m_max + 1, min_y - m_max + 1, max_x + m_max - 1, max_y + m_max - 1)
        self._check_window(grown)
        tiles = list(_tiles_in_range(index, *grown))
        positions = [tuple(p) for p in u["positions"]]
        candidates = []
        for side in sides:
            base = max(2 * n + 1, 8)
            max_missing = base if side == n + 1 else 2 * base + 2
            limit = _MAX_SQUARE_CANDIDATES if side == n + 1 else _MAX_LOOKAHEAD_CANDIDATES
            for c in square_candidates(tiles, grown, side, max_missing, limit, centre):
                c["contains_current"] = any(
                    c["x"] <= px and px + n <= c["x"] + side and c["y"] <= py and py + n <= c["y"] + side
                    for px, py in positions
                ) if n else False
                candidates.append(c)
        return {
            "zoom": zoom,
            "achievements_version": result["achievements_version"],
            "n": n,
            "positions": u["positions"],
            "window": list(grown),
            "candidates": candidates,
            "stale": stale,
        }

    def get_yard_components(self, zoom: int, window) -> dict:
        """Interior tiles in `window` (inclusive tile range) labelled by
        component, with full-history component sizes (#639); see
        yard_components()."""
        index, result, interior, stale, yard = self._achievements_state(zoom)
        self._check_window(window)
        comps = yard_components(index, interior, yard, window)
        return {
            "zoom": zoom,
            "achievements_version": result["achievements_version"],
            "yard_size": result["yard"]["size"],
            "window": list(window),
            "stale": stale,
            **comps,
        }

    def _achievements_state(self, zoom: int):
        """(index, achievements, interior tiles, stale, yard tiles) for
        `zoom`, computed once per tile-index version."""
        index, stale = self._get_tile_index_or_stale(zoom)
        tiles = index["tiles"]
        with self._achievements_locks.setdefault(zoom, threading.Lock()):
            cached = self._achievements_cache.get(zoom)
            if cached is not None and cached[0] is tiles:
                return cached[3], cached[1], cached[2], stale, cached[4]

            start = time.monotonic()
            interior = _interior_tiles(tiles)
            yard = _largest_group(interior)
            yard_s = time.monotonic() - start
            n, positions = find_ubersquadrat(tiles)
            result = {
                "zoom": zoom,
                "achievements_version": self._achievements_version(index),
                "tile_count": len(tiles),
                "yard": {
                    "size": len(yard),
                    # [min_x, min_y, max_x, max_y], inclusive tile coords.
                    "bbox": ([min(x for x, _ in yard), min(y for _, y in yard),
                              max(x for x, _ in yard), max(y for _, y in yard)]
                             if yard else None),
                    "runs": _tile_runs(yard),
                },
                "ubersquadrat": {
                    "n": n,
                    # Top-left corners [x, y] of tied n×n squares, (y, x) order.
                    "positions": [list(p) for p in positions[:_MAX_UBERSQUADRAT_POSITIONS]],
                    "position_count": len(positions),
                },
            }
            # The interior tiles and the index (for its buckets) are kept
            # for get_achievement_delta (#640), the yard's tiles for
            # get_yard_components (#639).
            yard_set = frozenset(yard)
            self._achievements_cache[zoom] = (tiles, result, interior, index, yard_set)
        logger.info(
            "Achievements (zoom=%d) computed in %.2fs (yard %.2fs): yard=%d, übersquadrat=%dx%d (%d positions), %d tiles",
            zoom, time.monotonic() - start, yard_s, len(yard), n, n, len(positions), len(tiles),
        )
        return index, result, interior, stale, yard_set

    def get_tile_coverage(
        self,
        bounds: Optional[Tuple[float, float, float, float]],
        zoom: Optional[int] = None,
    ) -> TileCoverage:
        """
        Compute tile coverage within a bounding box.

        Filters the persisted, incrementally-updated per-zoom tile index
        (`_build_or_update_tile_index`) down to `bounds`, instead of
        rescanning every activity per viewport. The viewport bbox changes on
        nearly every request (pan/zoom/new start point), so caching per-bbox
        on disk was an almost-always-miss cache that forced a full
        recompute — decoding every activity's polyline and walking its
        tiles — on effectively every Explore page load.

        Args:
            bounds: (south, west, north, east) in degrees, or None for the
                full-history view (delegates to get_tile_coverage_all).
            zoom: tile zoom level — TILE_ZOOM (squadrat) or SQUADRATINHO_ZOOM
                (squadratinho). Defaults to the configured zoom.

        Returns:
            TileCoverage with visited tile data and stats
        """
        zoom = zoom or self.zoom
        if bounds is None:
            return self.get_tile_coverage_all(zoom=zoom)

        start = time.monotonic()
        index, stale = self._get_tile_index_or_stale(zoom)

        south, west, north, east = bounds
        min_tx, min_ty = lat_lon_to_tile(north, west, zoom)
        max_tx, max_ty = lat_lon_to_tile(south, east, zoom)

        visited: Dict[str, int] = {
            f"{tx},{ty}": _TRIMMED_TILE_VALUE
            for tx, ty in _tiles_in_range(index, min_tx, min_ty, max_tx, max_ty)
        }

        total_tiles = (max_tx - min_tx + 1) * (max_ty - min_ty + 1)

        logger.info(
            "get_tile_coverage(zoom=%d) served from index in %.3fs "
            "(%d visited-in-bbox / %d total tiles indexed, stale=%s)",
            zoom, time.monotonic() - start, len(visited), len(index["tiles"]), stale,
        )

        return TileCoverage(
            visited=visited,
            total_in_bounds=max(total_tiles, 1),
            bounds=bounds,
            computed_at=datetime.now(timezone.utc).isoformat(),
            zoom=zoom,
            stale=stale,
            achievements_version=self._achievements_version(index),
        )

    def get_tile_coverage_all(self, zoom: Optional[int] = None) -> TileCoverage:
        """
        Compute tile coverage across ALL activities (no bounds filter).

        Useful for getting overall stats and the full visited tile set.
        """
        zoom = zoom or self.zoom
        index = self._build_or_update_tile_index(zoom)
        tiles = index["tiles"]
        visited = {f"{tx},{ty}": _TRIMMED_TILE_VALUE for tx, ty in tiles}

        bounds = None
        total_in_bounds = len(visited)
        if tiles:
            xs = [tx for tx, _ in tiles]
            ys = [ty for _, ty in tiles]
            # Robust to outlier tiles (#556) — see _robust_tile_range.
            min_tx, max_tx = _robust_tile_range(xs)
            min_ty, max_ty = _robust_tile_range(ys)
            south, west, _, _ = tile_to_bounds(min_tx, max_ty, zoom)
            _, _, north, east = tile_to_bounds(max_tx, min_ty, zoom)
            bounds = (south, west, north, east)
            total_in_bounds = max((max_tx - min_tx + 1) * (max_ty - min_ty + 1), 1)

        return TileCoverage(
            visited=visited,
            total_in_bounds=total_in_bounds,
            bounds=bounds,
            computed_at=datetime.now(timezone.utc).isoformat(),
            zoom=zoom,
            achievements_version=self._achievements_version(index),
        )

    # ------------------------------------------------------------------
    # Water polygons (open-water tile exclusion, #525)
    # ------------------------------------------------------------------

    def _get_or_fetch_water_features(
        self,
        bounds: Tuple[float, float, float, float],
        deadline: Optional[float] = None,
    ) -> List[Tuple[Tuple[float, float, float, float], List[np.ndarray]]]:
        """Load cached open-water geometry for `bounds`, querying Overpass
        for whatever isn't cached yet.

        Returns a list of "water groups", each a (bbox, rings) pair where
        `rings` is a list of (N, 2) [lat, lon] arrays combined under the
        even-odd rule (see _rasterize_water_groups). Three sources feed it:

        * a `natural=water` way — one group, one ring;
        * a `natural=water` relation — one group holding its outer AND
          inner rings, with member ways stitched into real rings first
          (_join_ways), so an island inside a lake stays land and a lake
          whose outline is split across several member ways is one ring
          instead of each piece being closed with its own straight chord;
        * `natural=coastline` ways (#603) — sea/ocean coasts are mapped
          as open coastline lines (water on the
          right), never as a water polygon. They're turned into one group of
          water-side rings clipped to the snapped fetch rectangle, see
          _coastline_water_rings.

        Water and coastline are cached in separate files (water_<key>.json,
        coast_<key>.json): a dense metro cell's water is tens of MB from
        Overpass while its coastline is small, so an area whose water is
        already cached only pays for the cheap coastline query. When both
        are missing they're fetched in one query.

        Pure-Python/numpy + `requests` only — no osmnx/shapely.

        `bounds` is snapped outward to a fixed grid (_snap_bbox_to_grid)
        before it's used as a cache key or an Overpass query bbox, so a
        pan/zoom within the same area reuses one cached fetch instead of
        each exact viewport paying out its own Overpass round-trip. The
        snapped rectangle is also the coastline clip rectangle: every
        coastline way with a node inside it was fetched, so a chain can only
        leave it by crossing its boundary.

        `deadline` (time.monotonic()) caps the Overpass call's timeout to
        the caller's remaining budget.

        The whole cache-check/fetch/write sequence runs under a per-key
        lock (_get_water_polygon_lock) so two concurrent requests for the
        same snapped bbox — e.g. explore.js "both" mode's zoom=14 and
        zoom=17 roadless-tile calls, which share identical bounds — share
        one Overpass round-trip and one outcome, instead of each firing its
        own redundant query, doubling load on an already-slow endpoint, and
        potentially racing to write the same cache file.
        """
        bounds = _snap_bbox_to_grid(bounds, _WATER_POLYGON_GRID_DEGREES)
        key = _bbox_cache_key(bounds)
        water_file = self.cache_dir / f"water_{key}.json"
        coast_file = self.cache_dir / f"coast_{key}.json"

        with self._get_water_polygon_lock(key):
            water_stamp = self._fresh_cache_stamp(water_file)
            coast_stamp = self._fresh_cache_stamp(coast_file)
            if water_stamp and coast_stamp:
                with self._water_polygon_memo_lock:
                    memo = self._water_polygon_memo.get(key)
                    if memo is not None and memo[0] == (water_stamp, coast_stamp):
                        self._water_polygon_memo.move_to_end(key)
                        return memo[1]

            water = _water_groups_from_cache(self._read_cache_json(water_file)) if water_stamp else None
            coastline = _coastline_from_cache(self._read_cache_json(coast_file)) if coast_stamp else None

            if water is None or coastline is None:
                parts = _water_query_parts(bounds, water is None, coastline is None)
                try:
                    if key in self._slow_water_cells:
                        # This cell's query already timed out in-request;
                        # don't make another request pay for it.
                        raise RuntimeError("this area's water query is too slow to run in a request")
                    elements = self._overpass_query("(" + "".join(parts) + ");out geom;", deadline)
                except Exception as exc:
                    if isinstance(exc, requests.Timeout) or "budget exhausted" in str(exc):
                        self._slow_water_cells.add(key)
                    started = self._schedule_background_water_fetch(key, bounds, water is None, coastline is None)
                    if water is None:
                        if started:
                            raise RuntimeError(
                                "Water data for this area is downloading in the background — "
                                f"try again in a minute or two ({exc})"
                            ) from exc
                        raise
                    # Water is cached and only the coastline query failed.
                    # Serve the cached water with no coastline instead of
                    # failing the whole box: inland areas (incl. the Great
                    # Lakes, which are natural=water multipolygons, not
                    # coastline) get an empty coastline answer anyway, and
                    # a slow Overpass otherwise discarded a perfectly good
                    # water cache on every request. Nothing is written, so
                    # the coastline is retried on a later request.
                    logger.warning(
                        "Coastline lookup failed (%s) — using cached water without coastline", exc,
                    )
                    return _build_water_groups(water, [], bounds)
                fetched_water, fetched_coast = _parse_overpass_water(elements)
                if water is None:
                    water = fetched_water
                    self._write_cache_json(water_file, {"version": _WATER_CACHE_VERSION, "water": water})
                if coastline is None:
                    coastline = fetched_coast
                    self._write_cache_json(coast_file, {"version": _WATER_CACHE_VERSION, "coastline": coastline})
                self._evict_old_water_polygon_caches()

            groups = _build_water_groups(water, coastline, bounds)
            water_stamp = self._fresh_cache_stamp(water_file)
            coast_stamp = self._fresh_cache_stamp(coast_file)
            if water_stamp and coast_stamp:
                self._remember_water_polygons(key, (water_stamp, coast_stamp), groups)
            return groups

    # Tests switch this off globally (tests/conftest.py) so a background
    # thread can never outlive a test's requests.post patch and reach the
    # real Overpass server.
    BACKGROUND_WATER_FETCH = True

    def _spawn_background(self, fn) -> None:
        threading.Thread(target=fn, name="water-download", daemon=True).start()

    def _schedule_background_water_fetch(
        self, key: str, bounds: Tuple[float, float, float, float], need_water: bool, need_coast: bool,
    ) -> bool:
        """Start a background download of this cell's water/coastline with
        the long _OVERPASS_BACKGROUND_* limits. Returns True if a download
        for it is now running (started here or already in flight)."""
        if not self.BACKGROUND_WATER_FETCH:
            return False
        now = time.time()
        with self._water_bg_lock:
            if self._water_bg_running == key:
                return True
            if self._water_bg_running is not None:
                return False  # one at a time; a later request will start this one
            if self._water_bg_retry_after.get(key, 0) > now:
                return False
            self._water_bg_running = key

        def run():
            try:
                self._download_water_cell(key, bounds, need_water, need_coast)
            finally:
                with self._water_bg_lock:
                    self._water_bg_running = None

        self._spawn_background(run)
        return True

    def _download_water_cell(
        self, key: str, bounds: Tuple[float, float, float, float], need_water: bool, need_coast: bool,
    ) -> None:
        """The background download itself: one Overpass query with long
        limits, then the same cache writes as the in-request path."""
        parts = _water_query_parts(bounds, need_water, need_coast)
        query = f"[out:json][timeout:{_OVERPASS_BACKGROUND_QUERY_TIMEOUT_S}];(" + "".join(parts) + ");out geom;"
        headers = {"User-Agent": "ride-optimizer (exploration water-tile lookup)"}
        started = time.monotonic()
        # Share the Overpass concurrency cap so request-path lookups plus this
        # download never exceed what the endpoint allows per client.
        if not self._overpass_semaphore.acquire(timeout=_WATER_BACKGROUND_SLOT_WAIT_S):
            logger.warning("Background water download for %s: no free Overpass slot — will retry later", key)
            self._water_bg_retry_after[key] = time.time() + 60
            return
        try:
            response = requests.post(
                _OVERPASS_URL, data={"data": query}, headers=headers,
                timeout=_OVERPASS_BACKGROUND_REQUEST_TIMEOUT_S,
            )
            response.raise_for_status()
            elements = response.json().get("elements", [])
        except (requests.RequestException, ValueError, OSError) as exc:
            self._water_bg_retry_after[key] = time.time() + _WATER_BACKGROUND_RETRY_S
            logger.warning(
                "Background water download for %s failed after %.0fs: %s — retrying in %ds",
                key, time.monotonic() - started, exc, _WATER_BACKGROUND_RETRY_S,
            )
            return
        finally:
            self._overpass_semaphore.release()

        water_file = self.cache_dir / f"water_{key}.json"
        coast_file = self.cache_dir / f"coast_{key}.json"
        with self._get_water_polygon_lock(key):
            fetched_water, fetched_coast = _parse_overpass_water(elements)
            if need_water:
                self._write_cache_json(water_file, {"version": _WATER_CACHE_VERSION, "water": fetched_water})
            if need_coast:
                self._write_cache_json(coast_file, {"version": _WATER_CACHE_VERSION, "coastline": fetched_coast})
            self._evict_old_water_polygon_caches()
        self._water_bg_retry_after.pop(key, None)
        # Overpass evidently works — don't keep request-path lookups for
        # other cells blocked behind a stale negative-cache entry.
        with self._overpass_failure_lock:
            self._overpass_failure_until.pop(_OVERPASS_URL, None)
        logger.info(
            "Background water download for %s done in %.0fs (%d elements)",
            key, time.monotonic() - started, len(elements),
        )

    def _fresh_cache_stamp(self, path: Path) -> Optional[Tuple[int, int]]:
        """(mtime_ns, size) of a water/coast cache file, or None if it's
        missing or older than exploration.water_polygon_cache_ttl_seconds
        (0 = never expires)."""
        try:
            st = path.stat()
        except OSError:
            return None
        ttl = int(setting(self.config, 'exploration.water_polygon_cache_ttl_seconds'))
        age_s = time.time() - st.st_mtime
        if ttl > 0 and age_s > ttl:
            logger.info("Water polygon cache %s is %.0fs old (TTL %ds) — refetching", path, age_s, ttl)
            return None
        return (st.st_mtime_ns, st.st_size)

    @staticmethod
    def _read_cache_json(path: Path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return None

    @staticmethod
    def _write_cache_json(path: Path, data) -> None:
        """Atomic write (temp file + os.replace, #562) — like the tile index
        and route cache already do — so a concurrent reader can never
        observe a truncated/partial JSON file mid-write."""
        tmp_path = path.with_name(f"{path.name}.tmp{os.getpid()}")
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, separators=(",", ":"))
            secure_chmod(tmp_path)
            os.replace(tmp_path, path)
            secure_chmod(path)
        except OSError as exc:
            logger.warning("Failed to write water polygon cache: %s", exc)
            try:
                tmp_path.unlink()
            except OSError:
                pass

    def _overpass_query(self, body: str, deadline: Optional[float] = None) -> list:
        """POST one Overpass query and return its elements, behind the
        negative cache (#562) and the concurrency cap (#598)."""
        # Negative cache (#562): skip straight to failure if Overpass
        # failed recently rather than paying out another full timeout for a
        # query that's very likely to fail again during an outage.
        with self._overpass_failure_lock:
            failure_until = self._overpass_failure_until.get(_OVERPASS_URL)
        if failure_until is not None and time.time() < failure_until:
            remaining = failure_until - time.time()
            logger.warning(
                "Overpass endpoint recently failed — skipping retry for %.0fs more", remaining,
            )
            raise RuntimeError(
                f"Overpass water-polygon lookup temporarily unavailable ({remaining:.0f}s)"
            )

        timeout = _OVERPASS_REQUEST_TIMEOUT_S
        if deadline is not None:
            timeout = min(timeout, deadline - time.monotonic())
            if timeout < 1:
                raise RuntimeError("water lookup time budget exhausted")

        # Concurrency cap (#598): bound how many threads can be blocked
        # inside the actual Overpass call at once, across all bboxes — see
        # _MAX_CONCURRENT_OVERPASS_CALLS. Fail fast rather than queue if no
        # slot frees up within the wait budget, instead of silently tying up
        # a thread for however long callers ahead of us take.
        if not self._overpass_semaphore.acquire(timeout=_OVERPASS_SEMAPHORE_WAIT_S):
            logger.warning(
                "Overpass concurrency cap (%d) reached — failing fast instead of queueing",
                _MAX_CONCURRENT_OVERPASS_CALLS,
            )
            raise RuntimeError(
                f"Overpass water-polygon lookup busy "
                f"({_MAX_CONCURRENT_OVERPASS_CALLS} requests already in flight); try again shortly"
            )
        try:
            query = f"[out:json][timeout:{_OVERPASS_QUERY_TIMEOUT_S}];{body}"
            # Overpass rejects requests with no/default User-Agent (406).
            headers = {"User-Agent": "ride-optimizer (exploration water-tile lookup)"}
            try:
                response = requests.post(
                    _OVERPASS_URL, data={"data": query}, headers=headers, timeout=timeout,
                )
                response.raise_for_status()
                elements = response.json().get("elements", [])
            except (requests.RequestException, ValueError, OSError) as exc:
                with self._overpass_failure_lock:
                    self._overpass_failure_until[_OVERPASS_URL] = time.time() + _OVERPASS_NEGATIVE_CACHE_TTL_S
                logger.warning(
                    "Overpass water-polygon query failed: %s — negative-caching endpoint for %ds",
                    exc, _OVERPASS_NEGATIVE_CACHE_TTL_S,
                )
                raise

            # A successful call clears any earlier failure marker so the
            # next request isn't held back by a now-stale negative cache
            # entry.
            with self._overpass_failure_lock:
                self._overpass_failure_until.pop(_OVERPASS_URL, None)
            return elements
        finally:
            self._overpass_semaphore.release()

    def get_roadless_tiles(
        self,
        bounds,
        zoom: Optional[int] = None,
    ) -> dict:
        """Find tiles that fall inside open water — lakes, reservoirs and
        rivers (OSM `natural=water`, including the Great Lakes'
        multipolygons) plus sea coasts (OSM `natural=coastline`, #603).

        The exploration route generator uses this to exclude tiles that
        aren't bikeable or walkable from "new tile" scoring, so routes stop
        being pulled toward tiles they have no way to enter (#525). This
        only catches open water, not genuinely roadless (but dry) terrain.

        `bounds` is either one (south, west, north, east) box or a list of
        them (#604): explore.js's loop/out-and-back area grid and its
        point-to-point corridor chain send every box in ONE request instead
        of one request per box. Each box is evaluated against the water
        fetched for its own snapped grid rectangle; boxes that share a
        snapped rectangle share one fetch. If the Overpass lookup fails (or
        the per-request fetch budget runs out) for some boxes, the others
        still come back, with `failed_boxes` saying how many were skipped;
        the status is "error" only when every box failed.

        Tiles are classified with a numpy scanline rasterizer
        (_rasterize_water_groups) rather than a per-tile ray-cast (#604 —
        the pure-Python tile x polygon sweep took ~5 s per box on the Pi
        even with warm caches). The result is returned as row runs,
        `roadless_runs: [[y, x_start, x_end], ...]` (both x inclusive),
        because an open-lake area at zoom 17 is hundreds of thousands of
        tiles — far too many to ship, or to build on the Pi, as one JSON
        object per tile.
        """
        zoom = zoom or self.zoom
        boxes = _normalize_boxes(bounds)
        if not boxes:
            return {"status": "error", "message": "no bounds given"}

        # One fetch per distinct snapped rectangle, bounded overall so a
        # cold multi-box load can't hold a worker thread for N x the
        # Overpass timeout.
        deadline = time.monotonic() + _ROADLESS_FETCH_BUDGET_S
        groups_by_key: Dict[str, Optional[list]] = {}
        last_error: Optional[str] = None
        for box in boxes:
            key = _bbox_cache_key(_snap_bbox_to_grid(box, _WATER_POLYGON_GRID_DEGREES))
            if key in groups_by_key:
                continue
            if time.monotonic() > deadline:
                groups_by_key[key] = None
                last_error = "water lookup time budget exhausted"
                continue
            try:
                groups_by_key[key] = self._get_or_fetch_water_features(box, deadline)
            except Exception as exc:
                logger.error("Failed to fetch water polygons: %s", exc)
                groups_by_key[key] = None
                last_error = str(exc)

        outer = (
            min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes),
        )
        min_tx, min_ty = lat_lon_to_tile(outer[2], outer[1], zoom)
        max_tx, max_ty = lat_lon_to_tile(outer[0], outer[3], zoom)
        mask = np.zeros((max_ty - min_ty + 1, max_tx - min_tx + 1), dtype=bool)

        failed = 0
        for box in boxes:
            key = _bbox_cache_key(_snap_bbox_to_grid(box, _WATER_POLYGON_GRID_DEGREES))
            groups = groups_by_key.get(key)
            if groups is None:
                failed += 1
                continue
            b_south, b_west, b_north, b_east = box
            bx0, by0 = lat_lon_to_tile(b_north, b_west, zoom)
            bx1, by1 = lat_lon_to_tile(b_south, b_east, zoom)
            relevant = [
                rings for (g_south, g_west, g_north, g_east), rings in groups
                if g_south <= b_north and g_north >= b_south and g_west <= b_east and g_east >= b_west
            ]
            if not relevant:
                continue
            sub = _rasterize_water_groups(relevant, zoom, bx0, bx1, by0, by1)
            mask[by0 - min_ty:by1 - min_ty + 1, bx0 - min_tx:bx1 - min_tx + 1] |= sub

        if failed == len(boxes):
            return {"status": "error", "message": last_error or "water lookup failed"}

        runs = _mask_to_runs(mask, min_tx, min_ty)
        return {
            "status": "success",
            "zoom": zoom,
            "roadless_runs": runs,
            "roadless_count": int(mask.sum()),
            "box_count": len(boxes),
            "failed_boxes": failed,
            "bounds": outer,
            "computed_at": datetime.now(timezone.utc).isoformat(),
        }

    # ------------------------------------------------------------------
    # Cache helpers
    # ------------------------------------------------------------------

    def _remember_water_polygons(self, key: str, stamp: Tuple[int, int], polygons: list) -> None:
        """Store parsed polygons in the small LRU memo."""
        with self._water_polygon_memo_lock:
            self._water_polygon_memo[key] = (stamp, polygons)
            self._water_polygon_memo.move_to_end(key)
            while len(self._water_polygon_memo) > _WATER_POLYGON_MEMO_SIZE:
                self._water_polygon_memo.popitem(last=False)

    def _evict_old_water_polygon_caches(self) -> None:
        """Keep at most MAX_WATER_POLYGON_CACHES water_*.json files,
        evicting the least-recently-modified ones beyond that cap."""
        for pattern in ("water_*.json", "coast_*.json"):
            caches = sorted(
                self.cache_dir.glob(pattern),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for p in caches[MAX_WATER_POLYGON_CACHES:]:
                try:
                    p.unlink()
                except OSError:
                    pass

    def _sweep_legacy_coverage_tile_files(self) -> int:
        """Delete leftover coverage_tiles_*.json files from the per-bbox
        caching scheme that predates the tile-index rewrite (#555).

        Nothing in the current codebase writes these anymore — coverage is
        served from the persisted, incrementally-updated tile_index_{zoom}.json
        instead. The only previous cleanup was inside invalidate_caches(),
        which only runs on a manual resync; in production that apparently
        never happened — 38 of these files (32MB) were still sitting on the
        Pi over five weeks after the rewrite that made them obsolete. Called
        unconditionally at __init__ so a leftover deployment self-heals on
        its next restart instead of waiting on a resync that may never come.

        Returns the number of files removed.
        """
        removed = 0
        for p in self.cache_dir.glob("coverage_tiles_*.json"):
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
        return removed

    def invalidate_caches(self) -> None:
        """Soft-invalidate: clear in-memory state only (#571/#583).

        Drops the cached activities list and the in-memory tile index, so
        the next read reloads the on-disk index and diffs it against
        freshly-loaded activities (see _build_or_update_tile_index) — but
        leaves the on-disk tile_index_{zoom}.json files themselves alone.

        This is what runs automatically after every activity fetch/analyze/
        backfill (the three call sites in app/api/data_bp.py, in turn
        triggered nightly by cron/daily_analysis.py). Those call sites used
        to invoke a fully destructive wipe (see hard_invalidate_caches()
        below) that deleted the on-disk index outright, forcing a full cold
        rebuild — decoding every ridden activity's polyline from scratch —
        on the next Explore page load after every nightly sync. Soft
        invalidation still picks up the new activities (via the diff in
        _build_or_update_tile_index) without paying that cost, since the
        vast majority of previously-indexed tiles didn't change.

        For an explicit, user-initiated "clear my coverage cache" action,
        use hard_invalidate_caches() instead.
        """
        self._activities_cache = None
        self._rides_memo = None
        self._clear_tile_index_cache()
        logger.info("Coverage caches soft-invalidated (in-memory only)")

    def _clear_tile_index_cache(self) -> None:
        """Drop every zoom's in-memory tile index, one zoom at a time under
        that zoom's own lock (#558) — so this can't race a concurrent
        _build_or_update_tile_index() call for the same zoom (there's no
        single global lock anymore to serialize the two under)."""
        for zoom in set(self._tile_index_cache) | set(self._tile_index_locks):
            with self._get_zoom_lock(zoom):
                self._tile_index_cache.pop(zoom, None)
                self._achievements_cache.pop(zoom, None)

    def hard_invalidate_caches(self) -> None:
        """Fully wipe all coverage caches, including the on-disk tile index.

        This is the old (pre-#571) invalidate_caches() behaviour, kept
        available for an explicit, user-initiated cache-clear request —
        e.g. after suspected corruption, or a deliberate full rebuild.
        Do NOT wire this into the automatic post-activity-sync path; use
        the soft invalidate_caches() there instead.
        """
        self._activities_cache = None

        # Delete each zoom's on-disk file under that zoom's own lock (#558),
        # so this can't delete a tile_index_{zoom}.json file out from under
        # an in-flight _build_or_update_tile_index() call for the same
        # zoom. Covers zooms known in memory (cache or lock already exists)
        # as well as zooms only seen on disk (e.g. a fresh process that
        # hasn't read/built a given zoom's index yet this run).
        zooms = set(self._tile_index_cache) | set(self._tile_index_locks)
        for path in self.cache_dir.glob("tile_index_*.json"):
            try:
                zooms.add(int(path.stem.rsplit("_", 1)[-1]))
            except ValueError:
                continue
        for zoom in zooms:
            with self._get_zoom_lock(zoom):
                self._tile_index_cache.pop(zoom, None)
                self._achievements_cache.pop(zoom, None)
                try:
                    self._tile_index_path(zoom).unlink()
                except OSError:
                    pass

        self._sweep_legacy_coverage_tile_files()
        # Water polygons don't change with new activities — not evicted here.
        logger.info("Coverage caches hard-invalidated (on-disk index cleared)")
