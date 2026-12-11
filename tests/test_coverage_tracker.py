"""Tests for src/coverage_tracker.py — tile and road coverage tracking."""

import json
import math
import os
import threading
import time
from pathlib import Path
from unittest.mock import patch, MagicMock

import numpy as np
import pytest
import requests

from src.coverage_tracker import (
    _make_tile_index,
    CoverageTracker,
    TileCoverage,
    lat_lon_to_tile,
    tile_to_bounds,
    _bbox_cache_key,
    _snap_bbox_to_grid,
    _WATER_POLYGON_GRID_DEGREES,
    _MAX_CONCURRENT_OVERPASS_CALLS,
    _OVERPASS_SEMAPHORE_WAIT_S,
    _WATER_POLYGON_MEMO_SIZE,
    _WATER_CACHE_VERSION,
    _join_ways,
    _coastline_water_rings,
    _rasterize_water_groups,
    _mask_to_runs,
    _segment_tiles,
    _activity_tiles,
    _robust_tile_range,
    find_yard,
    find_ubersquadrat,
    _tile_runs,
    _interior_tiles,
    achievement_delta,
    square_candidates,
    yard_components,
    _largest_group,
    TILE_ZOOM,
    SQUADRATINHO_ZOOM,
)


def _roadless_set(result):
    """Expand a roadless-tiles result's [y, x0, x1] runs into {(x, y)}."""
    return {
        (x, y)
        for y, x0, x1 in result["roadless_runs"]
        for x in range(x0, x1 + 1)
    }


def _v2_cache(rings):
    """A current-format water cache file body: one water group per ring."""
    return json.dumps({"version": _WATER_CACHE_VERSION, "water": [[r] for r in rings]})


def _write_empty_coast_cache(cache_dir, bounds):
    """An (empty) coastline cache alongside a test's water cache, so the
    water-cache tests don't also trigger a coastline fetch."""
    (cache_dir / f"coast_{_bbox_cache_key(bounds)}.json").write_text(
        json.dumps({"version": _WATER_CACHE_VERSION, "coastline": []})
    )


# ── lat_lon_to_tile ──────────────────────────────────────────────

class TestLatLonToTile:
    def test_known_coordinate_nyc(self):
        x, y = lat_lon_to_tile(40.7128, -74.0060, zoom=14)
        assert isinstance(x, int) and isinstance(y, int)
        assert 4000 < x < 5000
        assert 5000 < y < 7000

    def test_known_coordinate_london(self):
        x, y = lat_lon_to_tile(51.5074, -0.1278, zoom=14)
        assert isinstance(x, int) and isinstance(y, int)

    def test_equator_prime_meridian(self):
        x, y = lat_lon_to_tile(0.0, 0.0, zoom=14)
        n = 2 ** 14
        assert x == n // 2
        assert y == n // 2

    def test_same_tile_for_nearby_points(self):
        t1 = lat_lon_to_tile(40.7128, -74.0060)
        t2 = lat_lon_to_tile(40.7130, -74.0058)
        assert t1 == t2

    def test_different_zoom_gives_different_tiles(self):
        t14 = lat_lon_to_tile(40.7128, -74.0060, zoom=14)
        t10 = lat_lon_to_tile(40.7128, -74.0060, zoom=10)
        assert t14 != t10


# ── tile_to_bounds ───────────────────────────────────────────────

class TestTileToBounds:
    def test_returns_four_floats(self):
        south, west, north, east = tile_to_bounds(8192, 8192)
        assert south < north
        assert west < east

    def test_round_trip(self):
        lat, lon = 40.7128, -74.0060
        x, y = lat_lon_to_tile(lat, lon)
        south, west, north, east = tile_to_bounds(x, y)
        assert south <= lat <= north
        assert west <= lon <= east

    def test_tile_size_zoom_14(self):
        south, west, north, east = tile_to_bounds(4825, 6160, zoom=14)
        lat_span = north - south
        lon_span = east - west
        assert 0.005 < lat_span < 0.025
        assert 0.01 < lon_span < 0.03


# ── _segment_tiles / _activity_tiles (grid traversal) ────────────

class TestSegmentTiles:
    def test_same_tile_returns_single_tile(self):
        tiles = _segment_tiles(40.0, -74.0, 40.0001, -74.0001, TILE_ZOOM)
        assert tiles == [lat_lon_to_tile(40.0, -74.0, TILE_ZOOM)]

    def test_endpoints_match_lat_lon_to_tile(self):
        tiles = _segment_tiles(40.7, -74.05, 40.7, -73.95, SQUADRATINHO_ZOOM)
        assert tiles[0] == lat_lon_to_tile(40.7, -74.05, SQUADRATINHO_ZOOM)
        assert tiles[-1] == lat_lon_to_tile(40.7, -73.95, SQUADRATINHO_ZOOM)

    def test_path_is_four_connected(self):
        """No diagonal jumps — every step must share an edge with the last
        (otherwise a tile the line actually crosses would be skipped)."""
        tiles = _segment_tiles(40.5, -74.1, 40.9, -73.7, SQUADRATINHO_ZOOM)
        assert len(tiles) > 1
        for prev, curr in zip(tiles, tiles[1:]):
            dx = abs(curr[0] - prev[0])
            dy = abs(curr[1] - prev[1])
            assert dx + dy == 1

    def test_vertical_segment_stays_in_one_column(self):
        tiles = _segment_tiles(40.5, -74.0, 40.9, -74.0, SQUADRATINHO_ZOOM)
        assert all(t[0] == tiles[0][0] for t in tiles)

    def test_zoom_affects_tile_count(self):
        coarse = _segment_tiles(40.5, -74.1, 40.9, -73.7, TILE_ZOOM)
        fine = _segment_tiles(40.5, -74.1, 40.9, -73.7, SQUADRATINHO_ZOOM)
        assert len(fine) > len(coarse)


class TestActivityTiles:
    def test_empty_coords(self):
        assert _activity_tiles([], TILE_ZOOM) == set()

    def test_single_point(self):
        tiles = _activity_tiles([(40.0, -74.0)], TILE_ZOOM)
        assert tiles == {lat_lon_to_tile(40.0, -74.0, TILE_ZOOM)}

    def test_multi_point_covers_all_segments(self):
        coords = [(40.0, -74.0), (40.01, -74.0), (40.01, -73.99)]
        tiles = _activity_tiles(coords, TILE_ZOOM)
        for lat, lon in coords:
            assert lat_lon_to_tile(lat, lon, TILE_ZOOM) in tiles


# ── CoverageTracker.tiles_crossed_by_path (#493) ──────────────────

class TestTilesCrossedByPath:
    @pytest.fixture
    def mock_config(self):
        config = MagicMock()
        config.get = MagicMock(side_effect=lambda key, default=None: default)
        return config

    @pytest.fixture
    def tracker(self, mock_config, tmp_path):
        t = CoverageTracker(mock_config)
        t.cache_dir = tmp_path
        return t

    def test_matches_activity_tiles(self, tracker):
        coords = [(40.5, -74.1), (40.6, -74.0), (40.7, -73.9)]
        assert tracker.tiles_crossed_by_path(coords, TILE_ZOOM) == _activity_tiles(coords, TILE_ZOOM)

    def test_empty_path(self, tracker):
        assert tracker.tiles_crossed_by_path([], TILE_ZOOM) == set()

    def test_single_point(self, tracker):
        result = tracker.tiles_crossed_by_path([(40.0, -74.0)], TILE_ZOOM)
        assert result == {lat_lon_to_tile(40.0, -74.0, TILE_ZOOM)}

    def test_road_route_boundary_never_enters_tile(self, tracker):
        """Regression for #493: a route that hugs a tile's boundary edge
        (e.g. a road running along a section line) must NOT be reported as
        crossing the adjacent tile just because it runs close to it."""
        x, y = 4825, 6160
        south, west, north, east = tile_to_bounds(x, y, zoom=TILE_ZOOM)
        tile_width = east - west

        # Path runs just outside the tile's west edge (in the neighbouring
        # tile) — this is the "road along the section line" case from the
        # bug report: geometrically close, but never actually inside.
        just_outside_lon = west - tile_width * 0.001
        outside_path = [(south, just_outside_lon), (north, just_outside_lon)]
        crossed = tracker.tiles_crossed_by_path(outside_path, TILE_ZOOM)
        assert (x, y) not in crossed

        # A path that actually dips into the tile's interior does enter it.
        inside_lon = west + tile_width * 0.5
        inside_path = [(south, inside_lon), (north, inside_lon)]
        crossed_interior = tracker.tiles_crossed_by_path(inside_path, TILE_ZOOM)
        assert (x, y) in crossed_interior


# ── TileCoverage dataclass ───────────────────────────────────────

class TestTileCoverage:
    def test_empty_coverage(self):
        tc = TileCoverage()
        assert tc.visited_count == 0
        assert tc.coverage_pct == 0.0

    def test_coverage_pct(self):
        # #579: visited values are a trimmed placeholder, not per-tile detail.
        tc = TileCoverage(
            visited={"1,2": 1},
            total_in_bounds=4,
        )
        assert tc.visited_count == 1
        assert tc.coverage_pct == 25.0

    def test_to_dict(self):
        tc = TileCoverage(
            visited={"1,2": 1},
            total_in_bounds=10,
            bounds=(40.0, -74.0, 41.0, -73.0),
            computed_at="2026-01-01T00:00:00",
        )
        d = tc.to_dict()
        assert d["visited_count"] == 1
        assert d["coverage_pct"] == 10.0
        assert d["bounds"] == (40.0, -74.0, 41.0, -73.0)

    def test_coverage_pct_caps_at_100(self):
        """#556: get_tile_coverage_all() trims outlier tiles out of
        total_in_bounds while keeping them in `visited`, which can push the
        raw ratio above 100%. Capped rather than shown as nonsensical."""
        tc = TileCoverage(
            visited={f"{i},0": 1 for i in range(10)},
            total_in_bounds=5,
        )
        assert tc.coverage_pct == 100.0


# ── _robust_tile_range (#556) ──────────────────────────────────────

class TestRobustTileRange:
    """A single geographically-distant activity (a trip, or a corrupted GPS
    point) shouldn't balloon get_tile_coverage_all()'s reported bounds to span
    the outlier — verified on production data: 5,849 visited tiles produced a
    bounding box spanning nearly the whole globe (69.6M total_in_bounds,
    permanent ~0.0% coverage_pct)."""

    def test_small_sample_uses_raw_min_max(self):
        """Below _OUTLIER_MIN_SAMPLES, trimming is skipped entirely — not
        enough points to trust percentile statistics."""
        assert _robust_tile_range([10, 11, 12, 1000]) == (10, 1000)

    def test_large_cluster_trims_far_outlier(self):
        cluster = list(range(100, 150))  # 50 tightly-packed points
        coords = cluster + [50000]  # one wild outlier, 31st+ point
        min_v, max_v = _robust_tile_range(coords)
        assert (min_v, max_v) == (100, 149)

    def test_large_cluster_trims_outlier_on_either_side(self):
        cluster = list(range(1000, 1050))
        coords = [-99999] + cluster + [99999]
        min_v, max_v = _robust_tile_range(coords)
        assert (min_v, max_v) == (1000, 1049)

    def test_uniform_values_zero_iqr_no_crash(self):
        """All-identical values (zero spread) can't have outliers by
        definition — must not divide by zero or otherwise error."""
        assert _robust_tile_range([5] * 25) == (5, 5)

    def test_no_outliers_returns_raw_min_max(self):
        coords = list(range(200, 240))
        assert _robust_tile_range(coords) == (200, 239)


class TestGetTileCoverageAllOutlierBounds:
    """Integration-level: get_tile_coverage_all() end to end with a synthetic
    tile index reproducing the production scenario."""

    @pytest.fixture
    def mock_config(self):
        config = MagicMock()
        config.get = MagicMock(side_effect=lambda key, default=None: default)
        return config

    @pytest.fixture
    def tracker(self, mock_config, tmp_path):
        t = CoverageTracker(mock_config)
        t.cache_dir = tmp_path
        return t

    def test_outlier_tile_does_not_balloon_bounds(self, tracker):
        zoom = TILE_ZOOM
        tiles = {(4825 + i, 6160 + i % 5) for i in range(30)}
        outlier_key = "100,9000"  # a tile from the other side of the world
        tiles.add((100, 9000))

        # Seed the persisted tile index directly rather than synthesizing a
        # real cross-globe polyline — _build_or_update_tile_index() only
        # re-decodes activities whose id isn't already in indexed_activity_ids.
        tracker._tile_index_cache[zoom] = _make_tile_index({1, 2}, tiles)
        tracker._activities_cache = []

        result = tracker.get_tile_coverage_all(zoom=zoom)

        # The outlier tile is still reported as visited (real progress, still
        # shown on the map)...
        assert outlier_key in result.visited
        assert result.visited_count == 31
        # ...but no longer blows up the reported bounding box.
        assert result.total_in_bounds < 1000
        assert result.coverage_pct <= 100.0

    def test_no_outliers_bounds_unaffected(self, tracker):
        """A tight, outlier-free cluster gets the same bounds as before."""
        zoom = TILE_ZOOM
        tiles = {(4825 + i, 6160 + i % 5) for i in range(30)}
        tracker._tile_index_cache[zoom] = _make_tile_index({1}, tiles)
        tracker._activities_cache = []

        result = tracker.get_tile_coverage_all(zoom=zoom)

        assert result.visited_count == 30
        assert result.total_in_bounds == 30 * 5  # 30 x-values x 5 y-values


# ── trimmed per-tile response payload (#579) ──────────────────────

class TestTrimmedTileCoverageResponse:
    """The frontend (exploration-worker.js, explore.js's drawTileGrid) only
    ever reads Object.keys(coverageData.visited) — per-tile
    first_ridden/activity_ids detail was shipped over the wire and
    silently discarded on every request, several MB of wasted payload at
    full-history scale. Response-building trims tile values to a
    placeholder; the tile index itself keeps full detail for incremental
    updates."""

    @pytest.fixture
    def mock_config(self):
        config = MagicMock()
        config.get = MagicMock(side_effect=lambda key, default=None: default)
        return config

    @pytest.fixture
    def tracker(self, mock_config, tmp_path):
        t = CoverageTracker(mock_config)
        t.cache_dir = tmp_path
        return t

    @staticmethod
    def _activity(act_id, coords, date="2026-01-01"):
        import polyline as codec
        return {"id": act_id, "polyline": codec.encode(coords), "start_date": date, "type": "Ride"}

    def test_get_tile_coverage_all_trims_per_tile_detail(self, tracker):
        a1 = self._activity(1, [(40.7128, -74.0060), (40.7130, -74.0058)])
        tracker._activities_cache = [a1]
        result = tracker.get_tile_coverage_all()
        assert result.visited_count >= 1
        for value in result.visited.values():
            assert not isinstance(value, dict)

    def test_get_tile_coverage_trims_per_tile_detail(self, tracker):
        a1 = self._activity(1, [(40.7128, -74.0060), (40.7130, -74.0058)])
        tracker._activities_cache = [a1]
        bounds = (40.0, -75.0, 41.0, -73.0)
        result = tracker.get_tile_coverage(bounds)
        assert result.visited_count >= 1
        for value in result.visited.values():
            assert not isinstance(value, dict)

    def test_internal_tile_index_keeps_only_tiles(self, tracker):
        """#659: the index is a set of (tx, ty) int tuples — the per-tile
        first_ridden/activity_ids detail was unused (and first_ridden wrong)."""
        a1 = self._activity(1, [(40.7128, -74.0060), (40.7130, -74.0058)])
        tracker._activities_cache = [a1]
        tracker.get_tile_coverage_all()
        index = tracker._tile_index_cache[TILE_ZOOM]
        assert index["tiles"]
        for tile in index["tiles"]:
            assert isinstance(tile, tuple) and all(isinstance(v, int) for v in tile)
        on_disk = json.loads(tracker._tile_index_path(TILE_ZOOM).read_text())
        assert on_disk["version"] == 2
        assert sorted(map(tuple, on_disk["tiles"])) == sorted(index["tiles"])


# ── Yard ─────────────────────────────────────────────────────────

def _block(x0, y0, w, h):
    """Keys of a w x h block of tiles with top-left corner (x0, y0)."""
    return {f"{x},{y}" for x in range(x0, x0 + w) for y in range(y0, y0 + h)}


class TestFindYard:
    def test_three_by_three_has_one_interior_tile(self):
        assert find_yard(_block(0, 0, 3, 3)) == ["1,1"]

    def test_plus_shape_counts_only_orthogonal_neighbours(self):
        assert find_yard({"1,0", "0,1", "1,1", "2,1", "1,2"}) == ["1,1"]

    def test_no_interior_tile_means_no_yard(self):
        assert find_yard(_block(0, 0, 2, 2)) == []
        assert find_yard(set()) == []

    def test_largest_group_wins(self):
        tiles = _block(0, 0, 3, 3) | _block(10, 10, 5, 5)
        assert find_yard(tiles) == sorted(_block(11, 11, 3, 3))

    def test_tie_is_deterministic(self):
        tiles = _block(10, 0, 3, 3) | _block(0, 0, 3, 3)
        assert find_yard(tiles) == ["1,1"]
        assert find_yard(sorted(tiles, reverse=True)) == ["1,1"]


def _brute_ubersquadrat(keys):
    """Reference: try every n×n square anchored at every tile."""
    tiles = {tuple(map(int, k.split(","))) for k in keys}
    best, positions = 0, []
    for x, y in tiles:
        n = 1
        while all((x + i, y + j) in tiles for i in range(n + 1) for j in range(n + 1)):
            n += 1
        if n > best:
            best, positions = n, [(x, y)]
        elif n == best:
            positions.append((x, y))
    if not tiles:
        return 0, []
    # A corner of an n-square is also a corner of every smaller one, so
    # collect every corner whose n-square is full, not just the maximal ones.
    corners = [(x, y) for x, y in tiles
               if all((x + i, y + j) in tiles for i in range(best) for j in range(best))]
    return best, sorted(corners, key=lambda p: (p[1], p[0]))


class TestFindUbersquadrat:
    def test_empty(self):
        assert find_ubersquadrat(set()) == (0, [])

    def test_single_tile(self):
        assert find_ubersquadrat({"5,7"}) == (1, [(5, 7)])

    def test_solid_block(self):
        assert find_ubersquadrat(_block(3, 4, 6, 6)) == (6, [(3, 4)])

    def test_rectangle_reports_every_tied_position(self):
        n, positions = find_ubersquadrat(_block(0, 0, 5, 3))
        assert n == 3
        assert positions == [(0, 0), (1, 0), (2, 0)]

    def test_hole_breaks_the_square(self):
        tiles = _block(0, 0, 7, 7) - {"3,3"}
        n, positions = find_ubersquadrat(tiles)
        assert n == 3
        # Every 3x3 square whose top-left is in 0..4 x 0..4, minus the
        # 3x3 block of corners (1..3, 1..3) whose square covers the hole.
        expected = [(x, y) for y in range(5) for x in range(5)
                    if not (1 <= x <= 3 and 1 <= y <= 3)]
        assert positions == expected

    def test_far_away_outlier_ride_does_not_matter(self):
        home = _block(4800, 6100, 9, 9)
        trip = {f"{x},100" for x in range(12000, 12040)}  # a long, thin ride far away
        assert find_ubersquadrat(home | trip) == (9, [(4800, 6100)])

    def test_tuple_keys_and_zoom17_coordinates(self):
        tiles = {(130000 + x, 100000 + y) for x in range(4) for y in range(4)}
        assert find_ubersquadrat(tiles) == (4, [(130000, 100000)])

    def test_matches_brute_force_on_random_grids(self):
        import random
        for seed in range(150):
            rnd = random.Random(seed)
            keys = {f"{rnd.randint(0, 10)},{rnd.randint(0, 10)}"
                    for _ in range(rnd.randint(0, 110))}
            assert find_ubersquadrat(keys) == _brute_ubersquadrat(keys), seed


class TestTileRuns:
    def test_rows_and_gaps(self):
        tiles = {(1, 0), (2, 0), (3, 0), (5, 0), (2, 1)}
        assert _tile_runs(tiles) == [[0, 1, 3], [0, 5, 5], [1, 2, 2]]

    def test_empty(self):
        assert _tile_runs(set()) == []


class TestAchievements:
    """Yard and übersquadrat come from the full ride history (#637), never
    the viewport: before the yard was computed server-side, explore.js
    derived it from the bbox-clipped `visited` map, so tiles just outside
    the viewport looked uncollected and the yard shrank as the map moved."""

    X0, Y0 = 4800, 6100  # top-left of a 7x7 ridden block at zoom 14

    @pytest.fixture
    def tracker(self, tmp_path):
        config = MagicMock()
        config.get = MagicMock(side_effect=lambda key, default=None: default)
        t = CoverageTracker(config)
        t.cache_dir = tmp_path
        t._activities_cache = []
        tiles = {tuple(map(int, k.split(","))) for k in _block(self.X0, self.Y0, 7, 7)}
        t._tile_index_cache[TILE_ZOOM] = _make_tile_index(set(), tiles)
        return t

    def _bbox(self, x0, y0, x1, y1):
        """A bbox strictly inside tiles x0..x1, y0..y1 at zoom 14."""
        s, w, n, e = tile_to_bounds(x0, y0, TILE_ZOOM)
        s2, w2, n2, e2 = tile_to_bounds(x1, y1, TILE_ZOOM)
        eps = 1e-6
        return (s2 + eps, w + eps, n - eps, e2 - eps)

    def test_yard_and_ubersquadrat(self, tracker):
        a = tracker.get_achievements(TILE_ZOOM)
        assert a["zoom"] == TILE_ZOOM
        assert a["tile_count"] == 49
        assert a["yard"]["size"] == 25
        assert a["yard"]["bbox"] == [self.X0 + 1, self.Y0 + 1, self.X0 + 5, self.Y0 + 5]
        assert a["yard"]["runs"] == [[self.Y0 + r, self.X0 + 1, self.X0 + 5] for r in range(1, 6)]
        assert a["ubersquadrat"] == {"n": 7, "positions": [[self.X0, self.Y0]], "position_count": 1}
        assert a["stale"] is False

    def test_empty_history(self, tracker):
        tracker._tile_index_cache[TILE_ZOOM] = _make_tile_index(set(), set())
        a = tracker.get_achievements(TILE_ZOOM)
        assert a["yard"] == {"size": 0, "bbox": None, "runs": []}
        assert a["ubersquadrat"] == {"n": 0, "positions": [], "position_count": 0}

    def test_coverage_responses_carry_the_version_not_the_yard(self, tracker):
        version = tracker.get_achievements(TILE_ZOOM)["achievements_version"]
        corner = tracker.get_tile_coverage(self._bbox(self.X0, self.Y0, self.X0 + 2, self.Y0 + 2))
        assert len(corner.visited) == 9
        d = corner.to_dict()
        assert "yard" not in d
        assert d["achievements_version"] == version
        assert tracker.get_tile_coverage_all().achievements_version == version

    def test_cached_until_index_replaced(self, tracker):
        with patch("src.coverage_tracker.find_ubersquadrat", wraps=find_ubersquadrat) as spy:
            first = tracker.get_achievements(TILE_ZOOM)
            tracker.get_achievements(TILE_ZOOM)
            assert spy.call_count == 1
            # Copy-on-write update (e.g. an activity was deleted): new tiles
            # set, new achievements and a new version.
            index = tracker._tile_index_cache[TILE_ZOOM]
            tracker._tile_index_cache[TILE_ZOOM] = _make_tile_index(
                set(), {t for t in index["tiles"] if t != (self.X0 + 3, self.Y0 + 3)})
            second = tracker.get_achievements(TILE_ZOOM)
            assert spy.call_count == 2
        assert second["achievements_version"] != first["achievements_version"]
        assert second["yard"]["size"] < 25
        assert second["ubersquadrat"]["n"] == 3

    def test_version_is_stable_across_equal_indexes(self, tracker):
        index = tracker._tile_index_cache[TILE_ZOOM]
        copy = _make_tile_index(set(), set(index["tiles"]))
        assert CoverageTracker._achievements_version(index) == CoverageTracker._achievements_version(copy)

    def test_soft_invalidate_drops_cached_achievements(self, tracker):
        tracker.get_achievements(TILE_ZOOM)
        tracker.invalidate_caches()
        assert TILE_ZOOM not in tracker._achievements_cache


class TestAchievementDelta:
    """Yard / übersquadrat gain from a route's claimed tiles (#640),
    computed incrementally; checked against a full recompute."""

    @staticmethod
    def _full(tiles):
        return len(find_yard(tiles)), find_ubersquadrat(tiles)[0]

    def _delta(self, tiles, claimed):
        tiles = {tuple(map(int, k.split(","))) if isinstance(k, str) else k for k in tiles}
        index = _make_tile_index(set(), tiles)
        yard, n = self._full(tiles)
        return achievement_delta(index, _interior_tiles(tiles), yard, n, claimed)

    def test_nothing_new_claimed(self):
        tiles = _block(0, 0, 5, 5)
        d = self._delta(tiles, [(1, 1), (2, 2)])  # already collected
        assert d == {"yard": {"before": 9, "after": 9},
                     "ubersquadrat": {"before": 5, "after": 5}}

    def test_filling_a_hole_grows_both(self):
        tiles = _block(0, 0, 7, 7) - {"3,3"}
        d = self._delta(tiles, [(3, 3)])
        assert d["yard"] == {"before": 20, "after": 25}
        assert d["ubersquadrat"] == {"before": 3, "after": 7}

    def test_extending_a_side(self):
        d = self._delta(_block(0, 0, 5, 5), [(5, y) for y in range(5)])
        assert d["yard"] == {"before": 9, "after": 12}
        assert d["ubersquadrat"] == {"before": 5, "after": 5}

    def test_bridging_two_yards_merges_them(self):
        # Two 5x5 blocks with a one-tile-wide gap column between them.
        tiles = _block(0, 0, 5, 5) | _block(6, 0, 5, 5)
        d = self._delta(tiles, [(5, y) for y in range(5)])
        assert d["yard"] == {"before": 9, "after": 27}
        assert d["ubersquadrat"] == {"before": 5, "after": 5}

    def test_big_square_needs_window_growth(self):
        # A 30x30 block missing one column: the new square (30) is far
        # wider than the first search margin (15 + 8).
        tiles = _block(0, 0, 30, 30) - {f"15,{y}" for y in range(30)}
        d = self._delta(tiles, [(15, y) for y in range(30)])
        assert d["ubersquadrat"] == {"before": 15, "after": 30}
        assert d["yard"]["after"] == 28 * 28

    def test_matches_full_recompute_on_random_grids(self):
        import random
        for seed in range(150):
            rnd = random.Random(seed)
            tiles = {(rnd.randint(0, 12), rnd.randint(0, 12)) for _ in range(rnd.randint(0, 140))}
            claimed = [(rnd.randint(0, 12), rnd.randint(0, 12)) for _ in range(rnd.randint(1, 25))]
            d = self._delta(tiles, claimed)
            yard, n = self._full(tiles | set(claimed))
            assert d["yard"]["after"] == yard, seed
            assert d["ubersquadrat"]["after"] == n, seed

    def test_tracker_uses_full_index_and_cache(self, tmp_path):
        config = MagicMock()
        config.get = MagicMock(side_effect=lambda key, default=None: default)
        t = CoverageTracker(config)
        t.cache_dir = tmp_path
        t._activities_cache = []
        tiles = {tuple(map(int, k.split(","))) for k in _block(4800, 6100, 7, 7) - {"4803,6103"}}
        t._tile_index_cache[TILE_ZOOM] = _make_tile_index(set(), tiles)
        with patch("src.coverage_tracker.find_ubersquadrat", wraps=find_ubersquadrat) as spy:
            t.get_achievements(TILE_ZOOM)
            full_calls = spy.call_count
            d = t.get_achievement_delta(TILE_ZOOM, [(4803, 6103)])
            # One windowed search, not another full recompute of the cache.
            assert spy.call_count == full_calls + 1
            assert len(spy.call_args.args[0]) <= 49
        assert d["yard"] == {"before": 20, "after": 25}
        assert d["ubersquadrat"] == {"before": 3, "after": 7}
        assert t.get_achievements(TILE_ZOOM)["yard"]["size"] == 20


def _pairs(keys):
    return {tuple(map(int, k.split(","))) for k in keys}


class TestSquareCandidates:
    """Next-size übersquadrat candidates (#638): squares in a window with
    few missing tiles, from a prefix sum over a dense bitmap."""

    def _brute(self, tiles, window, side, max_missing):
        min_x, min_y, max_x, max_y = window
        out = {}
        for x in range(min_x, max_x - side + 2):
            for y in range(min_y, max_y - side + 2):
                missing = {(a, b) for a in range(x, x + side) for b in range(y, y + side)} - tiles
                if 0 < len(missing) <= max_missing:
                    out[(x, y)] = missing
        return out

    def test_growing_the_current_square_in_place(self):
        tiles = _pairs(_block(10, 10, 5, 5))
        cands = square_candidates(tiles, (5, 5, 20, 20), 6, 11)
        # Four 6x6 squares hold the 5x5 one, each missing an L of 11 tiles.
        assert {(c["x"], c["y"]) for c in cands} == {(9, 9), (10, 9), (9, 10), (10, 10)}
        for c in cands:
            assert c["side"] == 6 and c["missing_count"] == 11 == len(c["missing"])
            square = {(a, b) for a in range(c["x"], c["x"] + 6) for b in range(c["y"], c["y"] + 6)}
            assert {tuple(t) for t in c["missing"]} == square - tiles

    def test_a_nearly_full_square_elsewhere_ranks_first(self):
        tiles = _pairs(_block(0, 0, 5, 5)) | (_pairs(_block(30, 0, 6, 6)) - {(32, 2), (33, 4)})
        cands = square_candidates(tiles, (0, 0, 40, 10), 6, 11)
        assert (cands[0]["x"], cands[0]["y"], cands[0]["missing_count"]) == (30, 0, 2)
        assert sorted(map(tuple, cands[0]["missing"])) == [(32, 2), (33, 4)]
        assert [c["missing_count"] for c in cands] == sorted(c["missing_count"] for c in cands)

    def test_matches_brute_force_on_random_grids(self):
        import random
        for seed in range(60):
            rnd = random.Random(seed)
            tiles = {(rnd.randint(0, 14), rnd.randint(0, 14)) for _ in range(rnd.randint(20, 200))}
            side, max_missing = rnd.randint(1, 6), rnd.randint(1, 10)
            window = (0, 0, 14, 14)
            got = {(c["x"], c["y"]): {tuple(t) for t in c["missing"]}
                   for c in square_candidates(tiles, window, side, max_missing, limit=10_000)}
            assert got == self._brute(tiles, window, side, max_missing), seed

    def test_limit_and_tiebreak_by_distance(self):
        tiles = _pairs(_block(0, 0, 20, 20)) - {(2, 2), (17, 17)}
        cands = square_candidates(tiles, (0, 0, 19, 19), 3, 1, limit=1, centre=(18, 18))
        assert len(cands) == 1
        assert [17, 17] in cands[0]["missing"]

    def test_side_larger_than_window(self):
        assert square_candidates({(0, 0)}, (0, 0, 2, 2), 5, 25) == []


class TestYardComponents:
    """Interior components near a window, sized over the full history (#639)."""

    def _run(self, keys, window):
        tiles = _pairs(keys)
        index = _make_tile_index(set(), tiles)
        interior = _interior_tiles(tiles)
        yard = frozenset(_largest_group(interior))
        return yard_components(index, interior, yard, window), interior, yard

    def test_sizes_are_global_even_when_the_window_clips(self):
        # 9x9 block (interior 7x7 = 49) and a 5x5 one (interior 9), gap of 1.
        keys = _block(0, 0, 9, 9) | _block(10, 0, 5, 5)
        res, interior, yard = self._run(keys, (7, 0, 12, 8))
        assert res["components"][res["yard_component"]] == 49
        other = [i for i in range(len(res["components"])) if i != res["yard_component"]]
        assert [res["components"][i] for i in other] == [9]
        labelled = {(x, y): cid for y, x0, x1, cid in res["interior_runs"] for x in range(x0, x1 + 1)}
        assert set(labelled) == {t for t in interior if 7 <= t[0] <= 12 and t[1] <= 8}
        assert {t for t, cid in labelled.items() if cid == res["yard_component"]} == \
            {t for t in yard if 7 <= t[0] <= 12}

    def test_window_without_the_yard(self):
        keys = _block(0, 0, 9, 9) | _block(20, 0, 5, 5)
        res, _, _ = self._run(keys, (19, 0, 30, 10))
        assert res["yard_component"] is None
        assert res["components"] == [9]

    def test_rows_split_at_gaps_between_components(self):
        keys = _block(0, 0, 5, 3) | _block(6, 0, 5, 3)
        res, _, _ = self._run(keys, (0, 0, 10, 2))
        assert [r[:3] for r in res["interior_runs"]] == [[1, 1, 3], [1, 7, 9]]
        assert res["interior_runs"][0][3] != res["interior_runs"][1][3]


class TestObjectiveTrackerMethods:
    X0, Y0 = 4800, 6100

    @pytest.fixture
    def tracker(self, tmp_path):
        config = MagicMock()
        config.get = MagicMock(side_effect=lambda key, default=None: default)
        t = CoverageTracker(config)
        t.cache_dir = tmp_path
        t._activities_cache = []
        tiles = _pairs(_block(self.X0, self.Y0, 7, 7))
        t._tile_index_cache[TILE_ZOOM] = _make_tile_index(set(), tiles)
        return t

    def test_ubersquadrat_candidates_flag_the_current_square(self, tracker):
        window = (self.X0 - 3, self.Y0 - 3, self.X0 + 10, self.Y0 + 10)
        res = tracker.get_ubersquadrat_candidates(TILE_ZOOM, window)
        assert res["n"] == 7
        eight = [c for c in res["candidates"] if c["side"] == 8]
        nine = [c for c in res["candidates"] if c["side"] == 9]
        assert len(eight) == 4 and all(c["contains_current"] and c["missing_count"] == 15 for c in eight)
        assert nine and all(c["missing_count"] == 32 for c in nine)
        # The window grows by a side so a square on its edge still counts.
        assert res["window"] == [window[0] - 8, window[1] - 8, window[2] + 8, window[3] + 8]

    def test_window_too_large_is_rejected(self, tracker):
        with pytest.raises(ValueError):
            tracker.get_ubersquadrat_candidates(TILE_ZOOM, (0, 0, 5000, 5000))

    def test_yard_components(self, tracker):
        res = tracker.get_yard_components(TILE_ZOOM, (self.X0, self.Y0, self.X0 + 3, self.Y0 + 3))
        assert res["yard_size"] == 25
        assert res["components"] == [25]
        assert res["yard_component"] == 0
        assert res["interior_runs"] == [[self.Y0 + r, self.X0 + 1, self.X0 + 3, 0] for r in (1, 2, 3)]


# ── CoverageTracker ─────────────────────────────────────────────

class TestCoverageTracker:
    @pytest.fixture
    def mock_config(self):
        config = MagicMock()
        config.get = MagicMock(side_effect=lambda key, default=None: default)
        return config

    @pytest.fixture
    def tracker(self, mock_config, tmp_path):
        t = CoverageTracker(mock_config)
        t.cache_dir = tmp_path
        return t

    def test_no_activities_empty_coverage(self, tracker):
        tracker._activities_cache = []
        result = tracker.get_tile_coverage_all()
        assert result.visited_count == 0

    def test_empty_polyline_skipped(self, tracker):
        tracker._activities_cache = [{"id": 1, "polyline": None}]
        result = tracker.get_tile_coverage_all()
        assert result.visited_count == 0

    def test_valid_activity_produces_tiles(self, tracker):
        import polyline as codec
        coords = [(40.7128, -74.0060), (40.7130, -74.0058)]
        encoded = codec.encode(coords)
        tracker._activities_cache = [{
            "id": 1,
            "polyline": encoded,
            "start_date": "2026-01-01",
            "type": "Ride",
        }]
        result = tracker.get_tile_coverage_all()
        assert result.visited_count >= 1
        index = tracker._tile_index_cache[TILE_ZOOM]
        assert {f"{x},{y}" for x, y in index["tiles"]} == set(result.visited)
        assert index["indexed_activity_ids"] == {1}

    def test_bounds_filter_excludes_outside(self, tracker):
        import polyline as codec
        coords = [(40.7128, -74.0060), (40.7130, -74.0058)]
        encoded = codec.encode(coords)
        tracker._activities_cache = [{
            "id": 1,
            "polyline": encoded,
            "start_date": "2026-01-01",
            "type": "Ride",
        }]
        far_bounds = (10.0, 10.0, 11.0, 11.0)
        result = tracker.get_tile_coverage(far_bounds)
        assert result.visited_count == 0

    def test_bounds_filter_includes_inside(self, tracker):
        import polyline as codec
        coords = [(40.7128, -74.0060), (40.7130, -74.0058)]
        encoded = codec.encode(coords)
        tracker._activities_cache = [{
            "id": 1,
            "polyline": encoded,
            "start_date": "2026-01-01",
            "type": "Ride",
        }]
        bounds = (40.0, -75.0, 41.0, -73.0)
        result = tracker.get_tile_coverage(bounds)
        assert result.visited_count >= 1

    def test_cache_write_and_read(self, tracker):
        import polyline as codec
        coords = [(40.7128, -74.0060), (40.7130, -74.0058)]
        encoded = codec.encode(coords)
        tracker._activities_cache = [{
            "id": 1,
            "polyline": encoded,
            "start_date": "2026-01-01",
            "type": "Ride",
        }]
        bounds = (40.0, -75.0, 41.0, -73.0)
        r1 = tracker.get_tile_coverage(bounds)
        r2 = tracker.get_tile_coverage(bounds)
        assert r1.visited_count == r2.visited_count

    def test_squadratinho_zoom_produces_finer_grid(self, tracker):
        import polyline as codec
        coords = [(40.7128, -74.0060), (40.72, -74.0), (40.73, -73.99)]
        encoded = codec.encode(coords)
        tracker._activities_cache = [{
            "id": 1, "polyline": encoded, "start_date": "2026-01-01", "type": "Ride",
        }]
        squadrat = tracker.get_tile_coverage_all(zoom=TILE_ZOOM)
        squadratinho = tracker.get_tile_coverage_all(zoom=SQUADRATINHO_ZOOM)
        assert squadratinho.zoom == SQUADRATINHO_ZOOM
        assert squadrat.zoom == TILE_ZOOM
        assert squadratinho.visited_count > squadrat.visited_count

    def test_zoom_uses_separate_cache_entries(self, tracker):
        import polyline as codec
        coords = [(40.7128, -74.0060), (40.7130, -74.0058)]
        encoded = codec.encode(coords)
        tracker._activities_cache = [{
            "id": 1, "polyline": encoded, "start_date": "2026-01-01", "type": "Ride",
        }]
        bounds = (40.0, -75.0, 41.0, -73.0)
        tracker.get_tile_coverage(bounds, zoom=TILE_ZOOM)
        tracker.get_tile_coverage(bounds, zoom=SQUADRATINHO_ZOOM)
        cache_files = list(tracker.cache_dir.glob("tile_index_*.json"))
        assert len(cache_files) == 2

    def test_invalidate_caches_is_soft(self, tracker):
        """#571: the automatic post-sync path (invalidate_caches()) must
        clear in-memory state without deleting the on-disk tile index —
        otherwise every nightly sync forces a full cold rebuild."""
        cache_file = tracker.cache_dir / "tile_index_14.json"
        cache_file.write_text('{"indexed_activity_ids": [], "tiles": {}}')
        tracker._tile_index_cache[14] = {"indexed_activity_ids": set(), "tiles": {}}
        tracker._activities_cache = [{"id": 1, "type": "Ride"}]

        tracker.invalidate_caches()

        assert cache_file.exists()  # on-disk index NOT deleted
        assert tracker._activities_cache is None  # #583: activities cache cleared too
        assert tracker._tile_index_cache == {}

    def test_hard_invalidate_caches_removes_on_disk_index(self, tracker):
        cache_file = tracker.cache_dir / "tile_index_14.json"
        cache_file.write_text('{"indexed_activity_ids": [], "tiles": {}}')
        tracker._tile_index_cache[14] = {"indexed_activity_ids": set(), "tiles": {}}
        tracker.hard_invalidate_caches()
        assert not cache_file.exists()
        assert tracker._activities_cache is None
        assert tracker._tile_index_cache == {}

    def test_multiple_activities_same_tile(self, tracker):
        import polyline as codec
        coords = [(40.7128, -74.0060)]
        encoded = codec.encode(coords)
        tracker._activities_cache = [
            {"id": 1, "polyline": encoded, "start_date": "2026-01-01", "type": "Ride"},
            {"id": 2, "polyline": encoded, "start_date": "2026-01-02", "type": "Ride"},
        ]
        result = tracker.get_tile_coverage_all()
        assert result.visited_count == 1
        assert tracker._tile_index_cache[TILE_ZOOM]["indexed_activity_ids"] == {1, 2}

    def test_removed_activity_drops_its_tiles(self, tracker):
        """#659: the index used to only ever add, so a deduplicated or
        Data-Cleanup-deleted activity kept its tiles until a manual clear."""
        import polyline as codec
        keep = {"id": 1, "polyline": codec.encode([(40.7128, -74.0060)]), "type": "Ride"}
        gone = {"id": 2, "polyline": codec.encode([(41.5, -75.5), (41.501, -75.501)]), "type": "Ride"}
        tracker._activities_cache = [keep, gone]
        both = set(tracker.get_tile_coverage_all().visited)
        tracker._activities_cache = [keep]
        only_keep = set(tracker.get_tile_coverage_all().visited)
        assert only_keep and only_keep < both
        tracker._tile_index_cache.clear()          # and on disk too
        assert set(tracker.get_tile_coverage_all().visited) == only_keep

    def test_unreadable_activities_do_not_wipe_index(self, tracker):
        import polyline as codec
        tracker._activities_cache = [{"id": 1, "polyline": codec.encode([(40.7128, -74.0060)]), "type": "Ride"}]
        before = tracker.get_tile_coverage_all().visited
        tracker._activities_cache = []   # what _load_activities returns on a read error
        assert tracker.get_tile_coverage_all().visited == before

    def test_version_1_index_file_converted_without_rebuild(self, tracker):
        tracker._tile_index_path(TILE_ZOOM).write_text(json.dumps({
            "indexed_activity_ids": [7],
            "tiles": {"4825,6160": {"first_ridden": "x", "activity_ids": [7]},
                      "4826,6160": {"first_ridden": "x", "activity_ids": [7]}},
        }))
        tracker._activities_cache = [{"id": 7, "polyline": "", "type": "Ride"}]
        with patch.object(tracker, "_decode_activity_coords") as decode:
            result = tracker.get_tile_coverage_all()
        decode.assert_not_called()
        assert set(result.visited) == {"4825,6160", "4826,6160"}

    def test_viewport_query_matches_full_scan(self, tracker):
        """Bucketed lookup returns exactly what a scan of every tile would."""
        import random
        rng = random.Random(1)
        tiles = {(rng.randrange(4700, 5000), rng.randrange(6000, 6300)) for _ in range(5000)}
        tracker._tile_index_cache[TILE_ZOOM] = _make_tile_index(set(), tiles)
        tracker._activities_cache = []
        for _ in range(20):
            x0, y0 = rng.randrange(4690, 4990), rng.randrange(5990, 6290)
            x1, y1 = x0 + rng.randrange(0, 130), y0 + rng.randrange(0, 130)
            s_, w, n, e = tile_to_bounds(x0, y0, TILE_ZOOM)
            s2, w2, n2, e2 = tile_to_bounds(x1, y1, TILE_ZOOM)
            eps = 1e-6
            got = set(tracker.get_tile_coverage((s2 + eps, w + eps, n - eps, e2 - eps)).visited)
            want = {f"{x},{y}" for x, y in tiles if x0 <= x <= x1 and y0 <= y <= y1}
            assert got == want

    def test_missing_polyline_activity_skipped(self, tracker):
        tracker._activities_cache = [
            {"id": 1, "type": "Ride"},
            {"id": 2, "polyline": "", "type": "Ride"},
        ]
        result = tracker.get_tile_coverage_all()
        assert result.visited_count == 0


# ── Tile index incremental build/update (perf rewrite) ───────────

class TestTileIndex:
    @pytest.fixture
    def mock_config(self):
        config = MagicMock()
        config.get = MagicMock(side_effect=lambda key, default=None: default)
        return config

    @pytest.fixture
    def tracker(self, mock_config, tmp_path):
        t = CoverageTracker(mock_config)
        t.cache_dir = tmp_path
        return t

    @staticmethod
    def _activity(act_id, coords, date="2026-01-01"):
        import polyline as codec
        return {"id": act_id, "polyline": codec.encode(coords), "start_date": date, "type": "Ride"}

    def test_incremental_update_only_decodes_new_activities(self, tracker):
        a1 = self._activity(1, [(40.7128, -74.0060), (40.7130, -74.0058)])
        tracker._activities_cache = [a1]
        tracker.get_tile_coverage_all()  # first build indexes activity 1

        a2 = self._activity(2, [(41.0, -75.0), (41.001, -75.001)])
        tracker._activities_cache = [a1, a2]
        with patch.object(tracker, "_decode_activity_coords", wraps=tracker._decode_activity_coords) as spy:
            tracker.get_tile_coverage_all()
            # Only the new activity (id=2) should be decoded on the second call.
            assert spy.call_count == 1
            assert spy.call_args[0][0]["id"] == 2

    def test_staleness_check_triggers_rebuild_on_activity_count_change(self, tracker):
        a1 = self._activity(1, [(40.7128, -74.0060), (40.7130, -74.0058)])
        tracker._activities_cache = [a1]
        first = tracker.get_tile_coverage_all()
        assert first.visited_count >= 1

        a2 = self._activity(2, [(41.0, -75.0), (41.001, -75.001)])
        tracker._activities_cache = [a1, a2]
        second = tracker.get_tile_coverage_all()
        assert second.visited_count > first.visited_count

    def test_bbox_filter_matches_full_rescan_baseline(self, tracker):
        """The bbox-filtered index result must match a from-scratch scan of
        the same activities using the exact tile-crossing math directly."""
        from src.coverage_tracker import _activity_tiles as activity_tiles_fn

        coords1 = [(40.7128, -74.0060), (40.72, -74.0), (40.73, -73.99)]
        coords2 = [(41.0, -75.0), (41.01, -75.0)]
        a1 = self._activity(1, coords1)
        a2 = self._activity(2, coords2)
        tracker._activities_cache = [a1, a2]

        bounds = (40.0, -75.5, 41.5, -73.0)
        result = tracker.get_tile_coverage(bounds, zoom=TILE_ZOOM)

        min_tx, min_ty = lat_lon_to_tile(bounds[2], bounds[1], TILE_ZOOM)
        max_tx, max_ty = lat_lon_to_tile(bounds[0], bounds[3], TILE_ZOOM)
        expected = set()
        for coords in (coords1, coords2):
            for tx, ty in activity_tiles_fn(coords, TILE_ZOOM):
                if min_tx <= tx <= max_tx and min_ty <= ty <= max_ty:
                    expected.add(f"{tx},{ty}")

        assert set(result.visited.keys()) == expected

    def test_concurrent_index_writes_produce_valid_json(self, tracker):
        """Two threads building the index at once for different zooms must
        not corrupt each other's cache file (atomic write via temp+replace)."""
        import threading as th

        activities = [self._activity(i, [(40.0 + i * 0.01, -74.0), (40.01 + i * 0.01, -74.01)])
                      for i in range(20)]
        tracker._activities_cache = activities

        errors = []

        def build(zoom):
            try:
                tracker._build_or_update_tile_index(zoom)
            except Exception as exc:  # pragma: no cover - failure path
                errors.append(exc)

        threads = [th.Thread(target=build, args=(TILE_ZOOM,)) for _ in range(4)]
        threads += [th.Thread(target=build, args=(SQUADRATINHO_ZOOM,)) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)

        assert errors == []
        for zoom in (TILE_ZOOM, SQUADRATINHO_ZOOM):
            path = tracker._tile_index_path(zoom)
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)  # must not raise — valid JSON
            assert "tiles" in data


# ── per-zoom locking / copy-on-write (#558, absorbs #559) ────────

class TestPerZoomLocking:
    """A single global lock across every zoom meant a cold rebuild at one
    zoom (e.g. squadratinho) serialized reads/writes at an already-warm
    zoom (squadrat) behind it. #558 redesigns this as per-zoom locks plus
    copy-on-write index updates, which also fixes #559: a reader iterating
    index["tiles"] after _build_or_update_tile_index() returns (outside any
    lock) used to be exposed to a concurrent rebuild mutating that exact
    same dict object out from under it."""

    @pytest.fixture
    def mock_config(self):
        config = MagicMock()
        config.get = MagicMock(side_effect=lambda key, default=None: default)
        return config

    @pytest.fixture
    def tracker(self, mock_config, tmp_path):
        t = CoverageTracker(mock_config)
        t.cache_dir = tmp_path
        return t

    @staticmethod
    def _activity(act_id, coords, date="2026-01-01"):
        import polyline as codec
        return {"id": act_id, "polyline": codec.encode(coords), "start_date": date, "type": "Ride"}

    def test_different_zooms_use_different_lock_objects(self, tracker):
        lock_a = tracker._get_zoom_lock(TILE_ZOOM)
        lock_b = tracker._get_zoom_lock(SQUADRATINHO_ZOOM)
        assert lock_a is not lock_b

    def test_same_zoom_reuses_same_lock_object(self, tracker):
        assert tracker._get_zoom_lock(TILE_ZOOM) is tracker._get_zoom_lock(TILE_ZOOM)

    def test_cold_rebuild_at_one_zoom_does_not_block_another_zoom(self, tracker):
        """A slow build at SQUADRATINHO_ZOOM must not hold up a concurrent
        read/build at TILE_ZOOM (#558) — the old design shared one lock
        across every zoom."""
        import threading as th

        a1 = self._activity(1, [(40.7128, -74.0060), (40.7130, -74.0058)])
        tracker._activities_cache = [a1]

        release_slow_zoom = th.Event()
        entered_slow_zoom = th.Event()
        real_decode = tracker._decode_activity_coords

        def slow_decode(activity):
            entered_slow_zoom.set()
            release_slow_zoom.wait(timeout=5)
            return real_decode(activity)

        with patch.object(tracker, "_decode_activity_coords", side_effect=slow_decode):
            t = th.Thread(target=tracker._build_or_update_tile_index, args=(SQUADRATINHO_ZOOM,))
            t.start()
            assert entered_slow_zoom.wait(timeout=5), "slow zoom build never started"

            # TILE_ZOOM must complete promptly even though SQUADRATINHO_ZOOM's
            # build is blocked mid-decode — this would hang under the old
            # single global lock.
            fast_result = tracker._build_or_update_tile_index(TILE_ZOOM)
            assert fast_result["tiles"]

            release_slow_zoom.set()
            t.join(timeout=5)
            assert not t.is_alive()

    def test_reader_iterating_old_snapshot_survives_concurrent_rebuild(self, tracker):
        """Regression for #559: a reader that already has a reference to
        index["tiles"] (as get_tile_coverage() does, after the lock is
        released) must not see a RuntimeError or a torn/partial dict if
        another thread rebuilds the same zoom's index concurrently —
        copy-on-write means the rebuild publishes a brand new dict rather
        than mutating the one the reader is iterating."""
        import threading as th

        a1 = self._activity(1, [(40.7128, -74.0060), (40.7130, -74.0058)])
        tracker._activities_cache = [a1]
        index = tracker._build_or_update_tile_index(TILE_ZOOM)
        tiles_snapshot = index["tiles"]
        assert len(tiles_snapshot) >= 1
        snapshot_keys_before = set(tiles_snapshot)

        a2 = self._activity(2, [(41.0, -75.0), (41.001, -75.001)])
        tracker._activities_cache = [a1, a2]

        errors = []

        def rebuild():
            try:
                tracker._build_or_update_tile_index(TILE_ZOOM)
            except Exception as exc:  # pragma: no cover - failure path
                errors.append(exc)

        t = th.Thread(target=rebuild)
        t.start()
        collected = []
        for key in tiles_snapshot:  # iterating the OLD set
            collected.append(key)
            time.sleep(0.001)  # widen the race window
        t.join(timeout=5)

        assert errors == []
        # The old snapshot must be exactly as it was — never mutated by the
        # concurrent rebuild, which published a separate new dict instead.
        assert set(collected) == snapshot_keys_before
        assert set(tiles_snapshot) == snapshot_keys_before

    def test_update_publishes_new_index_leaving_old_one_untouched(self, tracker):
        """Copy-on-write: folding in a new activity publishes a new index
        rather than mutating the one a reader may still hold."""
        a1 = self._activity(1, [(40.7128, -74.0060)])
        tracker._activities_cache = [a1]
        first_index = tracker._build_or_update_tile_index(TILE_ZOOM)
        first_tiles = set(first_index["tiles"])

        a2 = self._activity(2, [(41.0, -75.0), (41.001, -75.001)])
        tracker._activities_cache = [a1, a2]
        second_index = tracker._build_or_update_tile_index(TILE_ZOOM)

        assert second_index is not first_index
        assert set(first_index["tiles"]) == first_tiles
        assert first_index["indexed_activity_ids"] == {1}
        assert set(second_index["tiles"]) > first_tiles


# ── stale-serving on lock contention (#563) ───────────────────────

class TestStaleServingOnLockContention:
    """get_tile_coverage() must fail fast rather than block the requesting
    thread for a full rebuild's duration: if another thread already holds
    the zoom's lock (a rebuild in progress — cold start, #560 pre-warm, or
    a concurrent request), it should immediately return the last-published
    snapshot marked stale=True instead of waiting."""

    @pytest.fixture
    def mock_config(self):
        config = MagicMock()
        config.get = MagicMock(side_effect=lambda key, default=None: default)
        return config

    @pytest.fixture
    def tracker(self, mock_config, tmp_path):
        t = CoverageTracker(mock_config)
        t.cache_dir = tmp_path
        return t

    @staticmethod
    def _activity(act_id, coords, date="2026-01-01"):
        import polyline as codec
        return {"id": act_id, "polyline": codec.encode(coords), "start_date": date, "type": "Ride"}

    BOUNDS = (40.0, -75.5, 41.5, -73.0)

    def test_get_tile_coverage_not_stale_when_lock_is_free(self, tracker):
        a1 = self._activity(1, [(40.7128, -74.0060), (40.7130, -74.0058)])
        tracker._activities_cache = [a1]
        result = tracker.get_tile_coverage(self.BOUNDS, zoom=TILE_ZOOM)
        assert result.stale is False
        assert "stale" in result.to_dict()
        assert result.to_dict()["stale"] is False

    def test_get_tile_coverage_serves_stale_snapshot_without_blocking(self, tracker):
        """While another thread holds TILE_ZOOM's lock mid-rebuild, a
        concurrent get_tile_coverage() call must return immediately with
        the previously-published snapshot and stale=True, not block until
        the slow rebuild finishes."""
        import threading as th

        a1 = self._activity(1, [(40.7128, -74.0060), (40.7130, -74.0058)])
        tracker._activities_cache = [a1]
        # Publish an initial snapshot so there's something to serve as stale.
        first = tracker.get_tile_coverage(self.BOUNDS, zoom=TILE_ZOOM)
        assert first.stale is False
        assert first.visited_count >= 1

        a2 = self._activity(2, [(41.0, -75.0), (41.001, -75.001)])
        tracker._activities_cache = [a1, a2]

        entered_slow_build = th.Event()
        release_slow_build = th.Event()
        real_decode = tracker._decode_activity_coords

        def slow_decode(activity):
            entered_slow_build.set()
            release_slow_build.wait(timeout=5)
            return real_decode(activity)

        with patch.object(tracker, "_decode_activity_coords", side_effect=slow_decode):
            t = th.Thread(target=tracker._build_or_update_tile_index, args=(TILE_ZOOM,))
            t.start()
            assert entered_slow_build.wait(timeout=5), "slow rebuild never started"

            start = time.monotonic()
            stale_result = tracker.get_tile_coverage(self.BOUNDS, zoom=TILE_ZOOM)
            elapsed = time.monotonic() - start

            # Must return promptly — well under the time the slow rebuild
            # would take if this blocked on the same lock.
            assert elapsed < 1.0
            assert stale_result.stale is True
            # Stale snapshot is the pre-rebuild data (activity 2 not yet folded in).
            assert stale_result.visited_count == first.visited_count

            release_slow_build.set()
            t.join(timeout=5)
            assert not t.is_alive()

        # Next call, after the rebuild finished, sees fresh (non-stale) data.
        fresh_result = tracker.get_tile_coverage(self.BOUNDS, zoom=TILE_ZOOM)
        assert fresh_result.stale is False
        assert fresh_result.visited_count > first.visited_count

    def test_falls_back_to_blocking_when_no_snapshot_published_yet(self, tracker):
        """A genuinely cold zoom (nothing published in memory yet) has no
        stale snapshot to serve, so this must still block and return a
        real (non-stale) result rather than an empty one."""
        import threading as th

        a1 = self._activity(1, [(40.7128, -74.0060), (40.7130, -74.0058)])
        tracker._activities_cache = [a1]

        entered_slow_build = th.Event()
        release_slow_build = th.Event()
        real_decode = tracker._decode_activity_coords

        def slow_decode(activity):
            entered_slow_build.set()
            release_slow_build.wait(timeout=5)
            return real_decode(activity)

        with patch.object(tracker, "_decode_activity_coords", side_effect=slow_decode):
            t = th.Thread(target=tracker._build_or_update_tile_index, args=(TILE_ZOOM,))
            t.start()
            assert entered_slow_build.wait(timeout=5), "slow rebuild never started"

            # No snapshot exists yet in tracker._tile_index_cache — must block
            # rather than return nothing.
            release_thread = th.Thread(target=lambda: (time.sleep(0.1), release_slow_build.set()))
            release_thread.start()
            result = tracker.get_tile_coverage(self.BOUNDS, zoom=TILE_ZOOM)
            release_thread.join()

            assert result.stale is False
            assert result.visited_count >= 1

            t.join(timeout=5)
            assert not t.is_alive()

    def test_get_tile_index_or_stale_direct(self, tracker):
        """Direct unit test of _get_tile_index_or_stale()'s (index, stale)
        contract, independent of get_tile_coverage()'s bbox filtering."""
        import threading as th

        a1 = self._activity(1, [(40.7128, -74.0060), (40.7130, -74.0058)])
        tracker._activities_cache = [a1]
        index, stale = tracker._get_tile_index_or_stale(TILE_ZOOM)
        assert stale is False
        assert index["tiles"]

        lock = tracker._get_zoom_lock(TILE_ZOOM)
        lock.acquire()
        try:
            index2, stale2 = tracker._get_tile_index_or_stale(TILE_ZOOM)
            assert stale2 is True
            assert index2 is index  # exact same published snapshot object
        finally:
            lock.release()


# ── roadless (open-water) tile detection (#525) ──────────────────

class TestGetRoadlessTiles:
    @pytest.fixture
    def mock_config(self):
        config = MagicMock()
        config.get = MagicMock(side_effect=lambda key, default=None: default)
        return config

    @pytest.fixture
    def tracker(self, mock_config, tmp_path):
        t = CoverageTracker(mock_config)
        t.cache_dir = tmp_path
        return t

    # Small bbox that spans exactly a 2x2 tile block at TILE_ZOOM.
    _x0, _y0 = lat_lon_to_tile(40.7, -74.0, TILE_ZOOM)
    _south, _west, _, _ = tile_to_bounds(_x0, _y0 + 1, TILE_ZOOM)
    _, _, _north, _east = tile_to_bounds(_x0 + 1, _y0, TILE_ZOOM)
    BOUNDS = (_south, _west, _north, _east)

    @staticmethod
    def _overpass_response(elements):
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        resp.json.return_value = {"elements": elements}
        return resp

    def test_no_water_marks_every_tile_reachable(self, tracker):
        with patch("requests.post", return_value=self._overpass_response([])):
            result = tracker.get_roadless_tiles(self.BOUNDS, zoom=TILE_ZOOM)

        assert result["status"] == "success"
        assert _roadless_set(result) == set()

    def test_water_polygon_covering_bounds_marks_every_tile_roadless(self, tracker):
        # A single "natural=water" way whose ring encloses the whole bbox —
        # every tile's center falls inside it.
        south, west, north, east = self.BOUNDS
        pad = 1.0  # degrees — comfortably outside the small test bbox
        ring = [
            {"lat": south - pad, "lon": west - pad},
            {"lat": south - pad, "lon": east + pad},
            {"lat": north + pad, "lon": east + pad},
            {"lat": north + pad, "lon": west - pad},
            {"lat": south - pad, "lon": west - pad},
        ]
        elements = [{"type": "way", "geometry": ring}]

        with patch("requests.post", return_value=self._overpass_response(elements)):
            result = tracker.get_roadless_tiles(self.BOUNDS, zoom=TILE_ZOOM)

        assert result["status"] == "success"
        min_tx, min_ty = lat_lon_to_tile(north, west, TILE_ZOOM)
        max_tx, max_ty = lat_lon_to_tile(south, east, TILE_ZOOM)
        expected_count = (max_tx - min_tx + 1) * (max_ty - min_ty + 1)
        assert len(_roadless_set(result)) == expected_count

    def test_water_relation_outer_ring_is_used(self, tracker):
        south, west, north, east = self.BOUNDS
        pad = 1.0
        ring = [
            {"lat": south - pad, "lon": west - pad},
            {"lat": south - pad, "lon": east + pad},
            {"lat": north + pad, "lon": east + pad},
            {"lat": north + pad, "lon": west - pad},
            {"lat": south - pad, "lon": west - pad},
        ]
        elements = [{
            "type": "relation",
            "members": [{"role": "outer", "geometry": ring}],
        }]

        with patch("requests.post", return_value=self._overpass_response(elements)):
            result = tracker.get_roadless_tiles(self.BOUNDS, zoom=TILE_ZOOM)

        assert result["status"] == "success"
        assert len(_roadless_set(result)) > 0

    def test_water_far_from_bounds_leaves_tiles_reachable(self, tracker):
        # A water polygon nowhere near the query bbox shouldn't mark any
        # tile as roadless.
        ring = [
            {"lat": 10.0, "lon": 10.0},
            {"lat": 10.0, "lon": 10.1},
            {"lat": 10.1, "lon": 10.1},
            {"lat": 10.1, "lon": 10.0},
            {"lat": 10.0, "lon": 10.0},
        ]
        elements = [{"type": "way", "geometry": ring}]

        with patch("requests.post", return_value=self._overpass_response(elements)):
            result = tracker.get_roadless_tiles(self.BOUNDS, zoom=TILE_ZOOM)

        assert result["status"] == "success"
        assert _roadless_set(result) == set()

    def test_result_uses_cached_polygons_on_second_call(self, tracker):
        with patch("requests.post", return_value=self._overpass_response([])) as mock_post:
            tracker.get_roadless_tiles(self.BOUNDS, zoom=TILE_ZOOM)
            tracker.get_roadless_tiles(self.BOUNDS, zoom=TILE_ZOOM)

        mock_post.assert_called_once()

    def test_overpass_failure_returns_error_status(self, tracker):
        with patch("requests.post", side_effect=OSError("network down")):
            result = tracker.get_roadless_tiles(self.BOUNDS, zoom=TILE_ZOOM)
        assert result["status"] == "error"

    def test_nearby_viewport_reuses_cached_water_polygons(self, tracker):
        # Two distinct-but-nearby bboxes, as explore.js would send for a
        # small pan/zoom — both fall in the same grid cell, so this should
        # be one Overpass call, not two (the bug this guards against: keying
        # the cache on the exact viewport bbox made it an almost-always-miss,
        # so every pan/zoom paid out a fresh Overpass round-trip).
        south, west, north, east = self.BOUNDS
        nudged = (south + 0.001, west + 0.001, north + 0.001, east + 0.001)
        assert nudged != self.BOUNDS

        with patch("requests.post", return_value=self._overpass_response([])) as mock_post:
            tracker.get_roadless_tiles(self.BOUNDS, zoom=TILE_ZOOM)
            tracker.get_roadless_tiles(nudged, zoom=TILE_ZOOM)

        mock_post.assert_called_once()

    def test_concurrent_requests_for_same_bbox_share_one_overpass_call(self, tracker):
        """explore.js "both" mode fires zoom=14 and zoom=17 roadless-tile
        requests for the identical viewport bounds, from separate threads
        (gthread workers) at effectively the same time. Without a per-key
        lock, both would independently miss the cache and each fire their
        own Overpass query; this asserts they instead share one."""
        call_count = 0
        both_started = threading.Barrier(2, timeout=5)

        def slow_post(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            # Give the second thread a chance to reach the lock while the
            # first is "mid-request" — proves the second waits for the
            # first's result rather than firing its own concurrent query.
            time.sleep(0.05)
            return self._overpass_response([])

        results = {}

        def worker(name, zoom):
            try:
                both_started.wait()
            except threading.BrokenBarrierError:
                pass
            results[name] = tracker.get_roadless_tiles(self.BOUNDS, zoom=zoom)

        with patch("requests.post", side_effect=slow_post):
            t14 = threading.Thread(target=worker, args=("zoom14", TILE_ZOOM))
            t17 = threading.Thread(target=worker, args=("zoom17", SQUADRATINHO_ZOOM))
            t14.start()
            t17.start()
            t14.join(timeout=5)
            t17.join(timeout=5)

        assert call_count == 1
        assert results["zoom14"]["status"] == "success"
        assert results["zoom17"]["status"] == "success"

    def test_concurrency_cap_fails_fast_when_exceeded(self, tracker):
        """#598: the app's whole 4-thread pool is shared across every
        endpoint, so a handful of concurrent Overpass cache misses for
        *different* bboxes must not be able to occupy every thread. Once
        _MAX_CONCURRENT_OVERPASS_CALLS requests are genuinely in flight, one
        more must fail fast rather than queue behind them."""
        release_event = threading.Event()
        # Parties = the in-flight calls + this test thread, so the test
        # thread only proceeds once both workers are confirmed blocked
        # inside their "Overpass" call.
        both_in_flight = threading.Barrier(_MAX_CONCURRENT_OVERPASS_CALLS + 1, timeout=5)

        def blocking_post(*args, **kwargs):
            both_in_flight.wait(timeout=5)
            # No timeout here deliberately: this must only unblock when the
            # test calls release_event.set(), *after* it has confirmed the
            # overflow request failed fast. A timeout here would race
            # against the overflow request's own semaphore wait — if this
            # fired first, the in-flight calls would free their semaphore
            # slots mid-wait and let the overflow request sneak through,
            # making the test flaky.
            assert release_event.wait(timeout=30)
            return self._overpass_response([])

        # Pure translations of the same tiny bbox (not expansions — the
        # span stays whatever self.BOUNDS is), well within valid lat/lon
        # range, just far enough apart (> the 0.5-degree water-polygon
        # grid) to land in different snapped cells and avoid the per-key
        # lock from the dedup test above.
        south, west, north, east = self.BOUNDS
        in_flight_bboxes = [
            (south + i * 1.0, west + i * 1.0, north + i * 1.0, east + i * 1.0)
            for i in range(_MAX_CONCURRENT_OVERPASS_CALLS)
        ]
        overflow_bounds = (south + 3.0, west + 3.0, north + 3.0, east + 3.0)

        results = {}

        def worker(name, bounds):
            results[name] = tracker.get_roadless_tiles(bounds, zoom=TILE_ZOOM)

        with patch("requests.post", side_effect=blocking_post):
            threads = [
                threading.Thread(target=worker, args=(f"inflight{i}", b))
                for i, b in enumerate(in_flight_bboxes)
            ]
            for t in threads:
                t.start()
            both_in_flight.wait(timeout=5)  # both workers are now mid-call

            start = time.monotonic()
            overflow_result = tracker.get_roadless_tiles(overflow_bounds, zoom=TILE_ZOOM)
            elapsed = time.monotonic() - start

            release_event.set()
            for t in threads:
                t.join(timeout=5)

        assert overflow_result["status"] == "error"
        assert "busy" in overflow_result["message"].lower()
        # Fails fast — bounded by the wait budget, not left to queue
        # indefinitely behind the in-flight calls.
        assert elapsed < _OVERPASS_SEMAPHORE_WAIT_S + 3
        for i in range(_MAX_CONCURRENT_OVERPASS_CALLS):
            assert results[f"inflight{i}"]["status"] == "success"


# ── water rasterizer (#604, replaces the #574 per-tile ray-cast) ──────

def _brute_force_point_in_polygon(lat, lon, polygon):
    """Reference ray-cast (the pre-#604 implementation) the scanline
    rasterizer must agree with."""
    inside = False
    n = len(polygon)
    j = n - 1
    for i in range(n):
        yi, xi = polygon[i]
        yj, xj = polygon[j]
        if (yi > lat) != (yj > lat):
            x_at_lat = (xj - xi) * (lat - yi) / (yj - yi) + xi
            if lon < x_at_lat:
                inside = not inside
        j = i
    return inside


class TestRasterizeWaterGroups:
    """The per-tile ray-cast sweep took ~5 s per box on the Pi (#604); the
    numpy scanline rasterizer must give the same tiles, far faster."""

    _x0, _y0 = lat_lon_to_tile(40.7, -74.0, TILE_ZOOM)
    _south, _west, _, _ = tile_to_bounds(_x0, _y0 + 9, TILE_ZOOM)
    _, _, _north, _east = tile_to_bounds(_x0 + 9, _y0, TILE_ZOOM)

    def _tile_range(self, zoom):
        min_tx, min_ty = lat_lon_to_tile(self._north, self._west, zoom)
        max_tx, max_ty = lat_lon_to_tile(self._south, self._east, zoom)
        return min_tx, max_tx, min_ty, max_ty

    def _brute_force(self, rings, zoom):
        min_tx, max_tx, min_ty, max_ty = self._tile_range(zoom)
        out = set()
        for tx in range(min_tx, max_tx + 1):
            for ty in range(min_ty, max_ty + 1):
                s, w, n, e = tile_to_bounds(tx, ty, zoom)
                parity = sum(_brute_force_point_in_polygon((s + n) / 2, (w + e) / 2, r) for r in rings)
                if parity % 2:
                    out.add((tx, ty))
        return out

    def _raster(self, groups, zoom):
        min_tx, max_tx, min_ty, max_ty = self._tile_range(zoom)
        mask = _rasterize_water_groups(
            [[np.asarray(r, dtype=float) for r in g] for g in groups],
            zoom, min_tx, max_tx, min_ty, max_ty,
        )
        return {(x, y) for y, x0, x1 in _mask_to_runs(mask, min_tx, min_ty) for x in range(x0, x1 + 1)}

    @pytest.mark.parametrize("zoom", [TILE_ZOOM, SQUADRATINHO_ZOOM])
    def test_matches_brute_force_ray_cast_on_irregular_polygon(self, zoom):
        s, w, n, e = self._south, self._west, self._north, self._east
        # A concave, partly-outside polygon (unclosed — the closing edge is
        # implicit, as in the old ray-cast).
        ring = [
            (s - 0.01, w + 0.3 * (e - w)),
            (s + 0.4 * (n - s), e + 0.01),
            (n + 0.01, w + 0.7 * (e - w)),
            (s + 0.5 * (n - s), w + 0.45 * (e - w)),
            (s + 0.8 * (n - s), w - 0.01),
        ]
        expected = self._brute_force([ring], zoom)
        assert expected  # sanity: covers some tiles
        assert self._raster([[ring]], zoom) == expected

    def test_island_ring_in_same_group_is_a_hole(self):
        s, w, n, e = self._south, self._west, self._north, self._east
        outer = [(s - 1, w - 1), (s - 1, e + 1), (n + 1, e + 1), (n + 1, w - 1)]
        mid_lat, mid_lon = (s + n) / 2, (w + e) / 2
        d_lat, d_lon = (n - s) / 4, (e - w) / 4
        island = [
            (mid_lat - d_lat, mid_lon - d_lon), (mid_lat - d_lat, mid_lon + d_lon),
            (mid_lat + d_lat, mid_lon + d_lon), (mid_lat + d_lat, mid_lon - d_lon),
        ]
        tiles = self._raster([[outer, island]], TILE_ZOOM)
        assert tiles == self._brute_force([outer, island], TILE_ZOOM)
        min_tx, max_tx, min_ty, max_ty = self._tile_range(TILE_ZOOM)
        assert 0 < len(tiles) < (max_tx - min_tx + 1) * (max_ty - min_ty + 1)

    def test_overlapping_groups_are_unioned_not_xored(self):
        s, w, n, e = self._south, self._west, self._north, self._east
        big = [(s - 1, w - 1), (s - 1, e + 1), (n + 1, e + 1), (n + 1, w - 1)]
        tiles = self._raster([[big], [big]], TILE_ZOOM)
        min_tx, max_tx, min_ty, max_ty = self._tile_range(TILE_ZOOM)
        assert len(tiles) == (max_tx - min_tx + 1) * (max_ty - min_ty + 1)

    def test_no_groups_gives_empty_mask(self):
        min_tx, max_tx, min_ty, max_ty = self._tile_range(TILE_ZOOM)
        mask = _rasterize_water_groups([], TILE_ZOOM, min_tx, max_tx, min_ty, max_ty)
        assert not mask.any()
        assert _mask_to_runs(mask, min_tx, min_ty) == []


# ── bbox cache key (#481, used for water-polygon caching) ────────

class TestBboxCacheKey:
    def test_different_bounds_give_different_keys(self):
        k1 = _bbox_cache_key((40.0, -75.0, 41.0, -74.0))
        k2 = _bbox_cache_key((10.0, 10.0, 11.0, 11.0))
        assert k1 != k2

    def test_same_bounds_give_same_key(self):
        k1 = _bbox_cache_key((40.0, -75.0, 41.0, -74.0))
        k2 = _bbox_cache_key((40.0, -75.0, 41.0, -74.0))
        assert k1 == k2

    def test_rounding_collapses_near_identical_bounds(self):
        k1 = _bbox_cache_key((40.000001, -75.0, 41.0, -74.0))
        k2 = _bbox_cache_key((40.000002, -75.0, 41.0, -74.0))
        assert k1 == k2


# ── water-polygon cache grid snapping ─────────────────────────────

class TestSnapBboxToGrid:
    def test_already_aligned_bbox_is_unchanged(self):
        bounds = (40.0, -75.0, 41.0, -74.0)
        assert _snap_bbox_to_grid(bounds, 0.5) == bounds

    def test_unaligned_bbox_expands_outward(self):
        bounds = (40.1, -74.9, 40.4, -74.6)
        snapped = _snap_bbox_to_grid(bounds, 0.5)
        south, west, north, east = snapped
        # Contains the original bbox...
        assert south <= bounds[0] and west <= bounds[1]
        assert north >= bounds[2] and east >= bounds[3]
        # ...and lands exactly on the grid.
        for v in snapped:
            assert math.isclose(v / 0.5, round(v / 0.5), abs_tol=1e-9)

    def test_nearby_bboxes_snap_to_same_cell(self):
        a = _snap_bbox_to_grid((40.10, -74.90, 40.40, -74.60), _WATER_POLYGON_GRID_DEGREES)
        b = _snap_bbox_to_grid((40.15, -74.95, 40.45, -74.65), _WATER_POLYGON_GRID_DEGREES)
        assert a == b


# ── legacy coverage_tiles_*.json cleanup (#555) ────────────────────

class TestLegacyCoverageTileSweep:
    """The pre-tile-index-rewrite per-bbox cache (coverage_tiles_*.json) is
    dead weight nothing writes anymore, but was previously only cleaned up
    inside invalidate_caches() — which, on the production Pi, apparently
    hadn't run since the rewrite: 38 files / 32MB were still sitting there
    over five weeks later. _sweep_legacy_coverage_tile_files() now also runs
    unconditionally at __init__ so a deployment self-heals on its next
    restart rather than waiting on a resync that may never come."""

    @pytest.fixture
    def mock_config(self):
        config = MagicMock()
        config.get = MagicMock(side_effect=lambda key, default=None: default)
        return config

    @pytest.fixture
    def tracker(self, mock_config, tmp_path):
        t = CoverageTracker(mock_config)
        t.cache_dir = tmp_path
        return t

    def test_sweep_removes_legacy_files(self, tracker):
        for i in range(3):
            (tracker.cache_dir / f"coverage_tiles_17_fake{i}.json").write_text("{}")
        (tracker.cache_dir / "coverage_tiles_14_all.json").write_text("{}")

        removed = tracker._sweep_legacy_coverage_tile_files()

        assert removed == 4
        assert list(tracker.cache_dir.glob("coverage_tiles_*.json")) == []

    def test_sweep_leaves_current_caches_untouched(self, tracker):
        (tracker.cache_dir / "coverage_tiles_17_fake.json").write_text("{}")
        (tracker.cache_dir / "tile_index_14.json").write_text("{}")
        (tracker.cache_dir / "water_abc123.json").write_text("{}")

        tracker._sweep_legacy_coverage_tile_files()

        remaining = {p.name for p in tracker.cache_dir.glob("*.json")}
        assert remaining == {"tile_index_14.json", "water_abc123.json"}

    def test_sweep_is_a_no_op_when_nothing_legacy_exists(self, tracker):
        assert tracker._sweep_legacy_coverage_tile_files() == 0

    def test_init_calls_the_sweep(self, mock_config):
        """Verifies the __init__ wiring without touching the real filesystem
        default (data/cache) — the sweep itself is exercised directly above."""
        with patch.object(CoverageTracker, '_sweep_legacy_coverage_tile_files', return_value=0) as mock_sweep:
            CoverageTracker(mock_config)
        mock_sweep.assert_called_once()

    def test_hard_invalidate_caches_still_removes_legacy_files(self, tracker):
        """Regression guard: hard_invalidate_caches() used to inline this
        glob/unlink loop directly; it now delegates to
        _sweep_legacy_coverage_tile_files()."""
        (tracker.cache_dir / "coverage_tiles_17_fake.json").write_text("{}")
        tracker.hard_invalidate_caches()
        assert list(tracker.cache_dir.glob("coverage_tiles_*.json")) == []


# ── water_polygon cache TTL (#532) ─────────────────────────────────

class TestCacheTtl:
    """The water-polygon file cache never expired on its own (only
    count-based eviction / explicit invalidate_caches()). An optional TTL
    lets a cached file be treated as stale by age alone."""

    BOUNDS = (40.0, -75.0, 41.0, -74.0)

    @pytest.fixture
    def tracker(self, tmp_path):
        config = MagicMock()
        self._config_values = {}
        config.get = MagicMock(side_effect=lambda key, default=None: self._config_values.get(key, default))
        t = CoverageTracker(config)
        t.cache_dir = tmp_path
        return t

    def _age_file(self, path: Path, age_seconds: float) -> None:
        now = time.time()
        os.utime(path, (now - age_seconds, now - age_seconds))

    def test_water_polygons_reused_when_default_ttl_disabled(self, tracker):
        cache_file = tracker.cache_dir / f"water_{_bbox_cache_key(self.BOUNDS)}.json"
        cache_file.write_text(_v2_cache([[[40.1, -74.5], [40.2, -74.5], [40.2, -74.4]]]))
        _write_empty_coast_cache(tracker.cache_dir, self.BOUNDS)
        self._age_file(cache_file, age_seconds=10_000_000)

        with patch("requests.post") as mock_post:
            polygons = tracker._get_or_fetch_water_features(self.BOUNDS)

        assert len(polygons) == 1
        mock_post.assert_not_called()

    def test_water_polygons_refetched_once_stale(self, tracker):
        self._config_values["exploration.water_polygon_cache_ttl_seconds"] = 3600
        cache_file = tracker.cache_dir / f"water_{_bbox_cache_key(self.BOUNDS)}.json"
        cache_file.write_text(_v2_cache([[[40.1, -74.5], [40.2, -74.5], [40.2, -74.4]]]))
        _write_empty_coast_cache(tracker.cache_dir, self.BOUNDS)
        self._age_file(cache_file, age_seconds=7200)

        mock_response = MagicMock()
        mock_response.json.return_value = {"elements": []}
        mock_response.raise_for_status = MagicMock()
        with patch("requests.post", return_value=mock_response) as mock_post:
            polygons = tracker._get_or_fetch_water_features(self.BOUNDS)

        assert polygons == []
        mock_post.assert_called_once()


class TestWaterPolygonMemo:
    """A cache hit used to json.load() the whole water_*.json file (several MB
    on the Pi) on every roadless-tile request; parsed polygons now stay in a
    small in-memory LRU keyed on the file's (mtime, size)."""

    BOUNDS = (40.0, -75.0, 41.0, -74.0)

    @pytest.fixture
    def tracker(self, tmp_path):
        config = MagicMock()
        config.get = MagicMock(side_effect=lambda key, default=None: default)
        t = CoverageTracker(config)
        t.cache_dir = tmp_path
        return t

    def _write_cache(self, tracker, bounds, polygons):
        path = tracker.cache_dir / f"water_{_bbox_cache_key(bounds)}.json"
        path.write_text(_v2_cache(polygons))
        _write_empty_coast_cache(tracker.cache_dir, bounds)
        return path

    def test_repeat_hit_does_not_reread_file(self, tracker):
        self._write_cache(tracker, self.BOUNDS, [[[40.1, -74.5], [40.2, -74.5], [40.2, -74.4]]])
        first = tracker._get_or_fetch_water_features(self.BOUNDS)

        with patch("src.coverage_tracker.json.load") as mock_load, patch("requests.post") as mock_post:
            second = tracker._get_or_fetch_water_features(self.BOUNDS)

        assert second is first
        mock_load.assert_not_called()
        mock_post.assert_not_called()

    def test_rewritten_file_is_reread(self, tracker):
        path = self._write_cache(tracker, self.BOUNDS, [[[40.1, -74.5], [40.2, -74.5], [40.2, -74.4]]])
        tracker._get_or_fetch_water_features(self.BOUNDS)

        path.write_text(_v2_cache([]))
        later = time.time() + 5
        os.utime(path, (later, later))

        assert tracker._get_or_fetch_water_features(self.BOUNDS) == []

    def test_memo_is_bounded(self, tracker):
        for i in range(_WATER_POLYGON_MEMO_SIZE + 2):
            bounds = (20.0 + i, -75.0, 21.0 + i, -74.0)
            self._write_cache(tracker, bounds, [])
            tracker._get_or_fetch_water_features(bounds)

        assert len(tracker._water_polygon_memo) == _WATER_POLYGON_MEMO_SIZE


# ── Overpass timeout / retry / negative cache (#562) ──────────────

class TestOverpassTimeoutAndNegativeCache:
    """_get_or_fetch_water_features() previously made a single
    requests.post(timeout=30) call with a [timeout:25] Overpass query and
    no negative cache, so a slow/degraded Overpass endpoint made every
    roadless-tile request pay out a ~30s wait, one at a time, forever."""

    BOUNDS = (40.0, -75.0, 41.0, -74.0)

    @pytest.fixture
    def mock_config(self):
        config = MagicMock()
        config.get = MagicMock(side_effect=lambda key, default=None: default)
        return config

    @pytest.fixture
    def tracker(self, mock_config, tmp_path):
        t = CoverageTracker(mock_config)
        t.cache_dir = tmp_path
        return t

    @staticmethod
    def _overpass_response(elements=None):
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        resp.json.return_value = {"elements": elements or []}
        return resp

    def test_client_and_query_timeouts_move_together(self, tracker):
        """The client-side requests.post timeout and Overpass's own internal
        [out:json][timeout:N] budget must stay paired — lowering only the
        client side would abort queries Overpass would've legitimately
        finished. (Raised back from #562's 10/12 s: a cold dense-metro water
        fetch measured 14.7 s from the Pi, #604.)"""
        from src.coverage_tracker import _OVERPASS_QUERY_TIMEOUT_S, _OVERPASS_REQUEST_TIMEOUT_S

        assert _OVERPASS_REQUEST_TIMEOUT_S <= 30
        # Client timeout must not be tighter than Overpass's own query
        # budget, or we'd abort queries Overpass was about to finish.
        assert _OVERPASS_REQUEST_TIMEOUT_S >= _OVERPASS_QUERY_TIMEOUT_S

        with patch("requests.post", return_value=self._overpass_response()) as mock_post:
            tracker._get_or_fetch_water_features(self.BOUNDS)

        _, kwargs = mock_post.call_args
        assert kwargs["timeout"] == _OVERPASS_REQUEST_TIMEOUT_S
        sent_query = mock_post.call_args[1]["data"]["data"]
        assert f"[timeout:{_OVERPASS_QUERY_TIMEOUT_S}]" in sent_query

    def test_failure_sets_negative_cache_and_fails_fast_on_next_call(self, tracker):
        """A failed Overpass call must mark the endpoint so the very next
        call (different bbox — an outage is endpoint-wide) fails
        immediately instead of paying out another full timeout."""
        with patch("requests.post", side_effect=requests.ConnectionError("boom")) as mock_post:
            with pytest.raises(Exception):
                tracker._get_or_fetch_water_features(self.BOUNDS)

        other_bounds = (10.0, 10.0, 11.0, 11.0)
        with patch("requests.post", return_value=self._overpass_response()) as mock_post2:
            with pytest.raises(Exception):
                tracker._get_or_fetch_water_features(other_bounds)
            # Negative cache means the second bbox's request never even
            # tried the network.
            mock_post2.assert_not_called()

    def test_negative_cache_key_is_endpoint_not_bbox(self, tracker):
        """Regression guard: the marker must be keyed by endpoint URL, not
        by bbox — a bbox-keyed marker would miss on nearly every call since
        the bbox changes on every pin placement."""
        from src.coverage_tracker import _OVERPASS_URL

        with patch("requests.post", side_effect=requests.ConnectionError("boom")):
            with pytest.raises(Exception):
                tracker._get_or_fetch_water_features(self.BOUNDS)

        assert _OVERPASS_URL in tracker._overpass_failure_until
        assert self.BOUNDS not in tracker._overpass_failure_until

    def test_negative_cache_expires_after_ttl(self, tracker):
        """Once the negative-cache window has passed, the next call must
        hit the network again rather than staying blocked forever."""
        from src.coverage_tracker import _OVERPASS_URL

        # Simulate a failure marker that already expired.
        tracker._overpass_failure_until[_OVERPASS_URL] = time.time() - 1

        with patch("requests.post", return_value=self._overpass_response()) as mock_post:
            polygons = tracker._get_or_fetch_water_features(self.BOUNDS)

        assert polygons == []
        mock_post.assert_called_once()

    def test_success_clears_a_stale_negative_cache_marker(self, tracker):
        from src.coverage_tracker import _OVERPASS_URL

        with patch("requests.post", side_effect=requests.ConnectionError("boom")):
            with pytest.raises(Exception):
                tracker._get_or_fetch_water_features(self.BOUNDS)
        assert _OVERPASS_URL in tracker._overpass_failure_until

        # Manually expire the marker (simulating TTL elapsed) and retry —
        # a subsequent success should clear it so it doesn't linger.
        tracker._overpass_failure_until[_OVERPASS_URL] = time.time() - 1
        other_bounds = (10.0, 10.0, 11.0, 11.0)
        with patch("requests.post", return_value=self._overpass_response()):
            tracker._get_or_fetch_water_features(other_bounds)

        assert _OVERPASS_URL not in tracker._overpass_failure_until

    def test_deadline_caps_the_request_timeout(self, tracker):
        with patch("requests.post", return_value=self._overpass_response()) as mock_post:
            tracker._get_or_fetch_water_features(self.BOUNDS, deadline=time.monotonic() + 5)
        assert mock_post.call_args[1]["timeout"] <= 5

    def test_exhausted_deadline_fails_without_calling_overpass(self, tracker):
        with patch("requests.post") as mock_post:
            with pytest.raises(RuntimeError):
                tracker._get_or_fetch_water_features(self.BOUNDS, deadline=time.monotonic())
        mock_post.assert_not_called()

    def test_water_polygon_cache_write_leaves_no_tmp_file_behind(self, tracker):
        with patch("requests.post", return_value=self._overpass_response()):
            tracker._get_or_fetch_water_features(self.BOUNDS)

        cache_file = tracker.cache_dir / f"water_{_bbox_cache_key(self.BOUNDS)}.json"
        assert cache_file.exists()
        with open(cache_file, "r", encoding="utf-8") as f:
            json.load(f)  # must be valid, complete JSON
        tmp_files = list(tracker.cache_dir.glob("water_*.tmp*"))
        assert tmp_files == []


# ── coastline-bounded water: Great Lakes / sea coasts (#603) ──────────

# A lakefront-shaped shore drawn as natural=coastline (land on the left,
# water on the right): west along the Indiana shore, then north up the
# Chicago lakefront. The Great Lakes themselves are natural=water
# multipolygons in OSM (see _lake_michigan_relation); this exercises the
# coastline path that sea coasts use, on familiar geography.
_LAKE_MICHIGAN_SOUTH_SHORE = [
    (41.73, -86.80), (41.62, -87.25), (41.65, -87.52), (41.87, -87.61),
    (41.97, -87.64), (42.07, -87.68), (42.25, -87.80), (42.60, -87.82),
]
# The #603 repro's Northeast area box for a 100 km loop from 60660 —
# almost entirely open lake.
_NE_LAKE_BOX = (41.949, -87.600, 42.311, -87.237)
# The adjacent box spanning downtown plus the shoreline.
_DOWNTOWN_BOX = (41.674, -87.847, 42.036, -87.484)


def _coastline_way(points):
    return {
        "type": "way",
        "tags": {"natural": "coastline"},
        "geometry": [{"lat": lat, "lon": lon} for lat, lon in points],
    }


def _overpass(elements):
    resp = MagicMock()
    resp.raise_for_status = MagicMock()
    resp.json.return_value = {"elements": elements}
    return resp


def _tile_total(box, zoom):
    min_tx, min_ty = lat_lon_to_tile(box[2], box[1], zoom)
    max_tx, max_ty = lat_lon_to_tile(box[0], box[3], zoom)
    return (max_tx - min_tx + 1) * (max_ty - min_ty + 1)


def _lake_michigan_relation():
    """Lake Michigan as OSM actually maps it (#603): a natural=water
    multipolygon relation whose outer ring is split across several member
    ways — not all drawn in the same direction — plus inner island rings.
    (The issue blamed missing natural=coastline handling, but the Great
    Lakes aren't coastline; the old parser closed each outer member way
    with its own straight chord, leaving the open lake as land.)"""
    outer = [
        (41.62, -87.55), (42.00, -87.66), (42.60, -87.82),  # west shore, south -> north
        (42.60, -86.20), (41.75, -86.80), (41.62, -87.55),  # east/south shore back to start
    ]
    pieces = [outer[0:3], outer[2:5], outer[4:6]]
    pieces[1] = list(reversed(pieces[1]))  # member ways aren't consistently oriented
    island = [(42.20, -87.40), (42.20, -87.35), (42.25, -87.35), (42.25, -87.40), (42.20, -87.40)]

    def geom(pts):
        return [{"lat": lat, "lon": lon} for lat, lon in pts]

    members = [{"type": "way", "role": "outer", "geometry": geom(pc)} for pc in pieces]
    members.append({"type": "way", "role": "inner", "geometry": geom(island)})
    return {"type": "relation", "tags": {"natural": "water", "name": "Lake Michigan"}, "members": members}


class TestGreatLakesMultipolygon:
    """#603 regression: the 100 km loop from 60660 planned waypoints miles
    out in Lake Michigan because the lake relation's split outer ring was
    never stitched into one ring."""

    @pytest.fixture
    def tracker(self, tmp_path):
        config = MagicMock()
        config.get = MagicMock(side_effect=lambda key, default=None: default)
        t = CoverageTracker(config)
        t.cache_dir = tmp_path
        return t

    @pytest.mark.parametrize("zoom", [TILE_ZOOM, SQUADRATINHO_ZOOM])
    def test_open_lake_box_is_mostly_roadless(self, tracker, zoom):
        with patch("requests.post", return_value=_overpass([_lake_michigan_relation()])):
            result = tracker.get_roadless_tiles(_NE_LAKE_BOX, zoom=zoom)
        assert result["status"] == "success"
        assert result["roadless_count"] / _tile_total(_NE_LAKE_BOX, zoom) > 0.8

    def test_inner_island_stays_land(self, tracker):
        with patch("requests.post", return_value=_overpass([_lake_michigan_relation()])):
            tiles = _roadless_set(tracker.get_roadless_tiles(_NE_LAKE_BOX, zoom=TILE_ZOOM))
        assert lat_lon_to_tile(42.225, -87.375, TILE_ZOOM) not in tiles
        assert lat_lon_to_tile(42.10, -87.40, TILE_ZOOM) in tiles

    def test_shoreline_box_splits_land_from_lake(self, tracker):
        with patch("requests.post", return_value=_overpass([_lake_michigan_relation()])):
            tiles = _roadless_set(tracker.get_roadless_tiles(_DOWNTOWN_BOX, zoom=TILE_ZOOM))
        assert lat_lon_to_tile(41.89, -87.55, TILE_ZOOM) in tiles
        assert lat_lon_to_tile(41.88, -87.70, TILE_ZOOM) not in tiles


class TestCoastlineWater:
    """Sea and ocean coasts are OSM `natural=coastline` lines, not
    `natural=water` polygons, so the original water query never returned
    anything for them (#603)."""

    @pytest.fixture
    def tracker(self, tmp_path):
        config = MagicMock()
        config.get = MagicMock(side_effect=lambda key, default=None: default)
        t = CoverageTracker(config)
        t.cache_dir = tmp_path
        return t

    def test_overpass_query_asks_for_coastline(self, tracker):
        with patch("requests.post", return_value=_overpass([])) as mock_post:
            tracker.get_roadless_tiles(_NE_LAKE_BOX, zoom=TILE_ZOOM)
        query = mock_post.call_args[1]["data"]["data"]
        assert 'way["natural"="coastline"]' in query

    @pytest.mark.parametrize("zoom", [TILE_ZOOM, SQUADRATINHO_ZOOM])
    def test_lakefront_box_is_mostly_roadless(self, tracker, zoom):
        """Regression for the #603 repro: the NE area box must come back
        as (mostly) open water, not 0 tiles."""
        with patch("requests.post", return_value=_overpass([_coastline_way(_LAKE_MICHIGAN_SOUTH_SHORE)])):
            result = tracker.get_roadless_tiles(_NE_LAKE_BOX, zoom=zoom)
        assert result["status"] == "success"
        assert result["roadless_count"] / _tile_total(_NE_LAKE_BOX, zoom) > 0.8

    def test_shoreline_box_splits_land_from_lake(self, tracker):
        with patch("requests.post", return_value=_overpass([_coastline_way(_LAKE_MICHIGAN_SOUTH_SHORE)])):
            result = tracker.get_roadless_tiles(_DOWNTOWN_BOX, zoom=TILE_ZOOM)
        tiles = _roadless_set(result)
        share = len(tiles) / _tile_total(_DOWNTOWN_BOX, TILE_ZOOM)
        assert 0.15 < share < 0.6
        # A lake tile off Navy Pier is water; a tile in the West Loop isn't.
        assert lat_lon_to_tile(41.89, -87.50, TILE_ZOOM) in tiles
        assert lat_lon_to_tile(41.88, -87.66, TILE_ZOOM) not in tiles

    def test_reversed_coastline_marks_the_other_side(self, tracker):
        """Way direction decides the water side: the same line drawn the
        other way round must flag the inland side instead."""
        reversed_shore = list(reversed(_LAKE_MICHIGAN_SOUTH_SHORE))
        with patch("requests.post", return_value=_overpass([_coastline_way(reversed_shore)])):
            result = tracker.get_roadless_tiles(_DOWNTOWN_BOX, zoom=TILE_ZOOM)
        tiles = _roadless_set(result)
        assert lat_lon_to_tile(41.89, -87.50, TILE_ZOOM) not in tiles
        assert lat_lon_to_tile(41.88, -87.66, TILE_ZOOM) in tiles

    def test_coastline_split_across_ways_is_stitched(self, tracker):
        """OSM splits coastline into many ways; they're joined end-to-start
        before clipping."""
        shore = _LAKE_MICHIGAN_SOUTH_SHORE
        ways = [_coastline_way(shore[:4]), _coastline_way(shore[3:6]), _coastline_way(shore[5:])]
        with patch("requests.post", return_value=_overpass(ways)):
            result = tracker.get_roadless_tiles(_NE_LAKE_BOX, zoom=TILE_ZOOM)
        assert result["roadless_count"] / _tile_total(_NE_LAKE_BOX, TILE_ZOOM) > 0.8

    def test_no_coastline_means_no_coastline_water(self, tracker):
        with patch("requests.post", return_value=_overpass([])):
            result = tracker.get_roadless_tiles(_NE_LAKE_BOX, zoom=TILE_ZOOM)
        assert result["roadless_runs"] == []

    def test_legacy_water_cache_is_refetched(self, tracker):
        """A pre-#603 water cache is unstitched member pieces with inner
        rings dropped — on the Pi, Lake Michigan's cached pieces didn't
        close into a ring at all — so it counts as a miss."""
        snapped = _snap_bbox_to_grid(_NE_LAKE_BOX, _WATER_POLYGON_GRID_DEGREES)
        (tracker.cache_dir / f"water_{_bbox_cache_key(snapped)}.json").write_text(json.dumps([]))
        _write_empty_coast_cache(tracker.cache_dir, snapped)
        with patch("requests.post", return_value=_overpass([_lake_michigan_relation()])) as mock_post:
            result = tracker.get_roadless_tiles(_NE_LAKE_BOX, zoom=TILE_ZOOM)
        mock_post.assert_called_once()
        query = mock_post.call_args[1]["data"]["data"]
        assert '"water"' in query and '"coastline"' not in query
        assert result["roadless_count"] / _tile_total(_NE_LAKE_BOX, TILE_ZOOM) > 0.8

    def test_warm_water_cache_only_fetches_missing_coastline(self, tracker):
        snapped = _snap_bbox_to_grid(_NE_LAKE_BOX, _WATER_POLYGON_GRID_DEGREES)
        (tracker.cache_dir / f"water_{_bbox_cache_key(snapped)}.json").write_text(_v2_cache([]))
        with patch("requests.post", return_value=_overpass([_coastline_way(_LAKE_MICHIGAN_SOUTH_SHORE)])) as mock_post:
            result = tracker.get_roadless_tiles(_NE_LAKE_BOX, zoom=TILE_ZOOM)
        mock_post.assert_called_once()
        query = mock_post.call_args[1]["data"]["data"]
        assert '"coastline"' in query and '"water"' not in query
        assert result["roadless_count"] > 0

    def _warm_lake_water_cache(self, tracker):
        """Cache Lake Michigan's water (no coastline file), as on the Pi
        for areas cached before #603 added the coastline cache."""
        with patch("requests.post", return_value=_overpass([_lake_michigan_relation()])):
            tracker.get_roadless_tiles(_NE_LAKE_BOX, zoom=TILE_ZOOM)
        snapped = _snap_bbox_to_grid(_NE_LAKE_BOX, _WATER_POLYGON_GRID_DEGREES)
        (tracker.cache_dir / f"coast_{_bbox_cache_key(snapped)}.json").unlink()
        tracker._water_polygon_memo.clear()
        return snapped

    def test_coastline_failure_still_serves_cached_water(self, tracker):
        """A slow/failing Overpass on the coastline-only query must not
        discard an already-cached lake — it used to fail the whole box and
        show 'Water exclusion unavailable' on every Explore load."""
        self._warm_lake_water_cache(tracker)
        with patch("requests.post", side_effect=requests.exceptions.ReadTimeout("slow")):
            result = tracker.get_roadless_tiles(_NE_LAKE_BOX, zoom=TILE_ZOOM)
        assert result["status"] == "success"
        assert result["failed_boxes"] == 0
        assert result["roadless_count"] / _tile_total(_NE_LAKE_BOX, TILE_ZOOM) > 0.8

    def test_coastline_failure_is_not_cached(self, tracker):
        """The degraded answer isn't persisted; the coastline is retried —
        by the background download once a request has timed out on it, and
        that download writes the file."""
        snapped = self._warm_lake_water_cache(tracker)
        tracker._overpass_failure_until.clear()
        with patch("requests.post", side_effect=requests.exceptions.ReadTimeout("slow")):
            tracker.get_roadless_tiles(_NE_LAKE_BOX, zoom=TILE_ZOOM)
        assert not (tracker.cache_dir / f"coast_{_bbox_cache_key(snapped)}.json").exists()
        key = _bbox_cache_key(snapped)
        with patch("requests.post", return_value=_overpass([])) as mock_post:
            tracker._download_water_cell(key, snapped, need_water=False, need_coast=True)
        mock_post.assert_called_once()
        assert (tracker.cache_dir / f"coast_{key}.json").exists()

    def test_cold_cache_failure_still_fails(self, tracker):
        """With no water cached there's nothing to fall back to."""
        with patch("requests.post", side_effect=requests.exceptions.ReadTimeout("slow")):
            result = tracker.get_roadless_tiles(_NE_LAKE_BOX, zoom=TILE_ZOOM)
        assert result["status"] == "error"

    def test_small_water_ways_are_filtered_by_perimeter(self, tracker):
        with patch("requests.post", return_value=_overpass([])) as mock_post:
            tracker.get_roadless_tiles(_NE_LAKE_BOX, zoom=TILE_ZOOM)
        query = mock_post.call_args[1]["data"]["data"]
        assert "(if: length() >" in query

    def test_cold_cache_fetches_water_and_coastline_in_one_query(self, tracker):
        with patch("requests.post", return_value=_overpass([])) as mock_post:
            tracker.get_roadless_tiles(_NE_LAKE_BOX, zoom=TILE_ZOOM)
        mock_post.assert_called_once()
        query = mock_post.call_args[1]["data"]["data"]
        assert '"coastline"' in query and '"water"' in query


class TestCoastlineWaterRings:
    RECT = (0.0, 0.0, 1.0, 1.0)  # south, west, north, east

    @staticmethod
    def _inside(rings, lat, lon):
        return sum(_brute_force_point_in_polygon(lat, lon, r) for r in rings) % 2 == 1

    def test_line_crossing_rect_keeps_right_hand_side(self):
        # Heading south down the middle: land on the left (east), water
        # on the right (west).
        rings = _coastline_water_rings([[(1.5, 0.5), (-0.5, 0.5)]], self.RECT)
        assert self._inside(rings, 0.5, 0.25)
        assert not self._inside(rings, 0.5, 0.75)

    def test_island_alone_makes_the_rest_of_the_rect_water(self):
        # Counter-clockwise closed ring = island (land inside, sea outside).
        island = [(0.4, 0.4), (0.4, 0.6), (0.6, 0.6), (0.6, 0.4), (0.4, 0.4)]
        rings = _coastline_water_rings([island], self.RECT)
        assert self._inside(rings, 0.1, 0.1)
        assert not self._inside(rings, 0.5, 0.5)

    def test_enclosed_clockwise_ring_is_water_inside_only(self):
        lake = [(0.4, 0.4), (0.6, 0.4), (0.6, 0.6), (0.4, 0.6), (0.4, 0.4)]
        rings = _coastline_water_rings([lake], self.RECT)
        assert self._inside(rings, 0.5, 0.5)
        assert not self._inside(rings, 0.1, 0.1)

    def test_closed_ring_crossing_the_rect_boundary(self):
        # A clockwise lake ring straddling the rect's east edge.
        lake = [(0.3, 0.7), (0.7, 0.7), (0.7, 1.3), (0.3, 1.3), (0.3, 0.7)]
        rings = _coastline_water_rings([lake], self.RECT)
        assert self._inside(rings, 0.5, 0.9)
        assert not self._inside(rings, 0.5, 0.5)

    def test_dangling_piece_is_dropped(self):
        # Starts inside the rect: broken data, can't be closed.
        assert _coastline_water_rings([[(0.5, 0.5), (1.5, 0.5)]], self.RECT) == []


class TestJoinWays:
    def test_directed_join_follows_direction(self):
        chains = _join_ways([[(0, 0), (0, 1)], [(0, 1), (0, 2)]], directed=True)
        assert chains == [[(0, 0), (0, 1), (0, 2)]]

    def test_directed_join_does_not_reverse(self):
        chains = _join_ways([[(0, 0), (0, 1)], [(0, 2), (0, 1)]], directed=True)
        assert len(chains) == 2

    def test_undirected_join_closes_multipolygon_ring(self):
        # Two halves of a ring, the second drawn "backwards".
        chains = _join_ways([[(0, 0), (0, 1), (1, 1)], [(0, 0), (1, 0), (1, 1)]], directed=False)
        assert len(chains) == 1
        assert chains[0][0] == chains[0][-1]
        assert len(chains[0]) == 5


class TestMultiBoxRoadless:
    """#604: explore.js now sends every area-grid/corridor box in one
    request instead of one request per box."""

    @pytest.fixture
    def tracker(self, tmp_path):
        config = MagicMock()
        config.get = MagicMock(side_effect=lambda key, default=None: default)
        t = CoverageTracker(config)
        t.cache_dir = tmp_path
        return t

    def test_boxes_sharing_a_snapped_rect_share_one_fetch(self, tracker):
        a = (41.60, -87.90, 41.80, -87.70)
        b = (41.80, -87.90, 42.00, -87.70)
        with patch("requests.post", return_value=_overpass([])) as mock_post:
            result = tracker.get_roadless_tiles([a, b], zoom=TILE_ZOOM)
        assert result["status"] == "success"
        assert result["box_count"] == 2
        mock_post.assert_called_once()

    def test_union_of_boxes_matches_single_box_results(self, tracker):
        with patch("requests.post", return_value=_overpass([_coastline_way(_LAKE_MICHIGAN_SOUTH_SHORE)])):
            both = tracker.get_roadless_tiles([_NE_LAKE_BOX, _DOWNTOWN_BOX], zoom=TILE_ZOOM)
            ne = tracker.get_roadless_tiles(_NE_LAKE_BOX, zoom=TILE_ZOOM)
            downtown = tracker.get_roadless_tiles(_DOWNTOWN_BOX, zoom=TILE_ZOOM)
        assert _roadless_set(both) == _roadless_set(ne) | _roadless_set(downtown)

    def test_partial_failure_reports_failed_boxes(self, tracker):
        ok_box = (41.60, -87.90, 41.80, -87.70)
        far_box = (10.1, 10.1, 10.3, 10.3)  # different snapped rect
        calls = {"n": 0}

        def post(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise requests.ConnectionError("boom")
            return _overpass([])

        with patch("requests.post", side_effect=post):
            result = tracker.get_roadless_tiles([ok_box, far_box], zoom=TILE_ZOOM)
        assert result["status"] == "success"
        assert result["failed_boxes"] == 1

    def test_every_box_failing_is_an_error(self, tracker):
        with patch("requests.post", side_effect=requests.ConnectionError("boom")):
            result = tracker.get_roadless_tiles([(41.6, -87.9, 41.8, -87.7)], zoom=TILE_ZOOM)
        assert result["status"] == "error"


class TestBackgroundWaterDownload:
    """A dense metro cell's water query (Chicago: 48 s / 10 MB measured
    2026-11-08) can't finish inside a request's 25/30 s Overpass limits, so it
    failed on every attempt and water exclusion stayed unavailable. A miss
    now starts one background download with long limits."""

    @pytest.fixture
    def tracker(self, tmp_path, monkeypatch):
        config = MagicMock()
        config.get = MagicMock(side_effect=lambda key, default=None: default)
        t = CoverageTracker(config)
        t.cache_dir = tmp_path
        monkeypatch.setattr(CoverageTracker, "BACKGROUND_WATER_FETCH", True)
        t.spawned = []
        t._spawn_background = lambda fn: t.spawned.append(fn)   # run on demand
        return t

    @staticmethod
    def _key():
        return _bbox_cache_key(_snap_bbox_to_grid(_NE_LAKE_BOX, _WATER_POLYGON_GRID_DEGREES))

    def test_timeout_starts_background_download_and_says_so(self, tracker):
        with patch("requests.post", side_effect=requests.exceptions.ReadTimeout("slow")):
            result = tracker.get_roadless_tiles(_NE_LAKE_BOX, zoom=TILE_ZOOM)
        assert result["status"] == "error"
        assert "downloading in the background" in result["message"]
        assert len(tracker.spawned) == 1

    def test_background_download_fills_cache_and_next_request_is_offline(self, tracker):
        with patch("requests.post", side_effect=requests.exceptions.ReadTimeout("slow")):
            tracker.get_roadless_tiles(_NE_LAKE_BOX, zoom=TILE_ZOOM)
        with patch("requests.post", return_value=_overpass([_lake_michigan_relation()])) as mock_post:
            tracker.spawned.pop()()
        sent = mock_post.call_args[1]
        assert sent["timeout"] > 60
        assert "[timeout:240]" in sent["data"]["data"]
        assert json.loads((tracker.cache_dir / f"water_{self._key()}.json").read_text())["version"] == 3
        with patch("requests.post", side_effect=AssertionError("should be cached")):
            result = tracker.get_roadless_tiles(_NE_LAKE_BOX, zoom=TILE_ZOOM)
        assert result["status"] == "success"
        assert result["roadless_count"] / _tile_total(_NE_LAKE_BOX, TILE_ZOOM) > 0.8

    def test_legacy_cache_is_replaced_by_background_download(self, tracker):
        """The Pi's Chicago water file was a pre-#603 bare list, rejected as
        lossy; the background download is what finally replaces it."""
        (tracker.cache_dir / f"water_{self._key()}.json").write_text(json.dumps([[[41.9, -87.6]]]))
        with patch("requests.post", side_effect=requests.exceptions.ReadTimeout("slow")):
            tracker.get_roadless_tiles(_NE_LAKE_BOX, zoom=TILE_ZOOM)
        with patch("requests.post", return_value=_overpass([_lake_michigan_relation()])):
            tracker.spawned.pop()()
        raw = json.loads((tracker.cache_dir / f"water_{self._key()}.json").read_text())
        assert isinstance(raw, dict) and raw["version"] == 3

    def test_slow_cell_skips_the_in_request_query_next_time(self, tracker):
        with patch("requests.post", side_effect=requests.exceptions.ReadTimeout("slow")):
            tracker.get_roadless_tiles(_NE_LAKE_BOX, zoom=TILE_ZOOM)
        tracker._overpass_failure_until.clear()
        with patch("requests.post", return_value=_overpass([])) as mock_post:
            tracker.get_roadless_tiles(_NE_LAKE_BOX, zoom=TILE_ZOOM)
        mock_post.assert_not_called()

    def test_only_one_download_at_a_time_and_backoff_after_failure(self, tracker):
        key = self._key()
        snapped = _snap_bbox_to_grid(_NE_LAKE_BOX, _WATER_POLYGON_GRID_DEGREES)
        assert tracker._schedule_background_water_fetch(key, snapped, True, True) is True
        assert tracker._schedule_background_water_fetch("other", (0.0, 0.0, 0.5, 0.5), True, True) is False
        with patch("requests.post", side_effect=requests.ConnectionError("down")):
            tracker.spawned.pop()()
        # Failed: backs off instead of retrying on the next page load.
        assert tracker._schedule_background_water_fetch(key, snapped, True, True) is False
        assert not tracker.spawned
