"""Drawn-area fence for Explore road routes: when the rider draws a box, the
ORS route is fenced inside it with thin avoid_polygons strips just outside
each edge. Phase 2 used to ignore the box entirely (its padding detours ran
straight out of it)."""

import time
from unittest.mock import MagicMock, patch

import pytest

from app.services.exploration_service import ExplorationService

_RAW = {
    "features": [{
        "geometry": {"coordinates": [[-87.65, 41.98], [-87.64, 41.99]]},
        "properties": {
            "summary": {"distance": 1000.0, "duration": 300.0},
            "extras": {},
        },
    }],
}
_WPS = [[41.98, -87.65], [41.99, -87.64]]
_BOX = [41.95, -87.80, 42.10, -87.60]


@pytest.fixture
def service_with_key(tmp_path):
    config = MagicMock()
    config.get = MagicMock(side_effect=lambda key, default=None: 'fake-key' if key == 'ors.api_key' else default)
    with patch('app.services.exploration_service.ConfigManager.get_instance', return_value=config):
        svc = ExplorationService()
    svc._tracker.cache_dir = tmp_path
    return svc


@pytest.mark.unit
class TestFencePolygons:
    def test_strips_sit_outside_every_edge(self):
        south, west, north, east = _BOX
        fence = ExplorationService._fence_polygons(tuple(_BOX))
        assert fence["type"] == "MultiPolygon"
        assert len(fence["coordinates"]) >= 4
        for poly in fence["coordinates"]:
            ring = poly[0]
            assert ring[0] == ring[-1]
            lons = [p[0] for p in ring]
            lats = [p[1] for p in ring]
            # Entirely beyond at least one edge — never overlapping the box.
            assert (min(lats) > north or max(lats) < south
                    or min(lons) > east or max(lons) < west)

    def test_strips_are_segmented_under_ors_extent_limit(self):
        fence = ExplorationService._fence_polygons((41.5, -88.3, 42.4, -87.5))   # ~100 x 66 km
        for poly in fence["coordinates"]:
            ring = poly[0]
            lat_span_m = (max(p[1] for p in ring) - min(p[1] for p in ring)) * 111320
            lon_span_m = (max(p[0] for p in ring) - min(p[0] for p in ring)) * 111320 * 0.74
            assert max(lat_span_m, lon_span_m) < 20000

    def test_corners_are_closed(self):
        """North/south strips extend past the west/east strips' outer edges."""
        south, west, north, east = _BOX
        fence = ExplorationService._fence_polygons(tuple(_BOX))
        north_strip_lons = [p[0] for poly in fence["coordinates"] for p in poly[0]
                            if min(q[1] for q in poly[0]) > north]
        west_strip_lons = [p[0] for poly in fence["coordinates"] for p in poly[0]
                           if max(q[0] for q in poly[0]) < west]
        assert min(north_strip_lons) <= min(west_strip_lons)


@pytest.mark.unit
class TestComputeRouteWithBounds:
    def test_bounds_passes_avoid_polygons_and_flags_enforced(self, service_with_key):
        with patch("src.ors_client.get_route", return_value=_RAW) as mock_get:
            result = service_with_key.compute_route(_WPS, bounds=_BOX)
        assert mock_get.call_args.kwargs["avoid_polygons"]["type"] == "MultiPolygon"
        assert result["status"] == "success"
        assert result["bounds_enforced"] is True

    def test_no_bounds_sends_no_avoid_polygons(self, service_with_key):
        with patch("src.ors_client.get_route", return_value=_RAW) as mock_get:
            result = service_with_key.compute_route(_WPS)
        assert "avoid_polygons" not in mock_get.call_args.kwargs
        assert "bounds_enforced" not in result

    def test_fenced_and_unfenced_cached_separately(self, service_with_key):
        with patch("src.ors_client.get_route", return_value=_RAW) as mock_get:
            service_with_key.compute_route(_WPS)
            service_with_key.compute_route(_WPS, bounds=_BOX)
            service_with_key.compute_route(_WPS, bounds=_BOX)
        assert mock_get.call_count == 2

    def test_fenced_failure_falls_back_unfenced(self, service_with_key):
        """If ORS rejects the fenced request, route unfenced and say so."""
        def fake(coords, profile, **kwargs):
            return None if "avoid_polygons" in kwargs else _RAW
        with patch("src.ors_client.get_route", side_effect=fake) as mock_get:
            result = service_with_key.compute_route(_WPS, bounds=_BOX)
        assert mock_get.call_count == 2
        assert result["status"] == "success"
        assert result["bounds_enforced"] is False

    def test_rate_limit_does_not_trigger_unfenced_retry(self, service_with_key):
        with patch("src.ors_client.get_route", return_value={"_ors_rate_limited": True}) as mock_get:
            result = service_with_key.compute_route(_WPS, bounds=_BOX)
        assert mock_get.call_count == 1
        assert result["status"] == "error"
        assert "_rate_limited" not in result

    def test_fence_survives_cache_persist_roundtrip(self, service_with_key, tmp_path):
        with patch("src.ors_client.get_route", return_value=_RAW):
            service_with_key.compute_route(_WPS, bounds=_BOX)
        # compute_route schedules a background persist (#573) — let it land
        # rather than racing it with a second writer on the same tmp file.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            thread = service_with_key._persist_thread
            if thread is None or not thread.is_alive():
                break
            time.sleep(0.02)
        service_with_key._route_cache.clear()
        service_with_key._load_route_cache_from_disk()
        (key,) = service_with_key._route_cache.keys()
        assert key[3] == tuple(round(v, 5) for v in _BOX)


@pytest.mark.unit
class TestChunkedRoute:
    """ORS caps a request at 50 waypoints; longer lists (Explore's cluster
    sweep) are routed in chunks sharing boundary waypoints and stitched."""

    @staticmethod
    def _fake(coords, profile, **kwargs):
        # One straight segment per waypoint pair; 1 km each.
        n = len(coords)
        return {"features": [{
            "geometry": {"coordinates": coords},
            "properties": {"summary": {"distance": 1000.0 * (n - 1), "duration": 60.0 * (n - 1)}, "extras": {}},
        }]}

    def test_long_list_is_chunked_and_stitched(self, service_with_key):
        wps = [[41.9 + i * 0.001, -87.7] for i in range(120)]
        with patch("src.ors_client.get_route", side_effect=self._fake) as mock_get:
            result = service_with_key.compute_route(wps)
        assert result["status"] == "success"
        assert mock_get.call_count == 3                      # 50 + 50 + 22 (shared boundaries)
        for call in mock_get.call_args_list:
            assert len(call.args[0]) <= 50
        assert len(result["coordinates"]) == 120             # boundaries not duplicated
        assert result["coordinates"][0] == [41.9, -87.7]
        assert result["distance_km"] == pytest.approx(119.0)
        assert result["segments"] == 3

    def test_chunk_failure_fails_whole_route_with_segment(self, service_with_key):
        calls = {"n": 0}

        def flaky(coords, profile, **kwargs):
            calls["n"] += 1
            return None if calls["n"] == 2 else self._fake(coords, profile)
        wps = [[41.9 + i * 0.001, -87.7] for i in range(120)]
        with patch("src.ors_client.get_route", side_effect=flaky):
            result = service_with_key.compute_route(wps)
        assert result["status"] == "error"
        assert "segment 2 of 3" in result["message"]

    def test_chunks_share_one_deadline(self, service_with_key, monkeypatch):
        """#667: each chunk used to get a fresh ors_max_wait_seconds budget."""
        import app.services.exploration_service as es
        clock = {"t": 1000.0}
        monkeypatch.setattr(es.time, "monotonic", lambda: clock["t"])
        timeouts = []

        def slow(coords, profile, **kwargs):
            timeouts.append(kwargs["timeout"])
            clock["t"] += 25.0          # each chunk's ORS call takes 25 s
            return self._fake(coords, profile)

        wps = [[41.9 + i * 0.001, -87.7] for i in range(120)]
        with patch("src.ors_client.get_route", side_effect=slow) as mock_get:
            result = service_with_key.compute_route(wps)   # default budget 40 s
        # Chunks 1 and 2 use 50 s of the shared 40 s budget; chunk 3 is never
        # sent. With a fresh budget per chunk all three ran (75 s).
        assert result["status"] == "error"
        assert "segment 3 of 3" in result["message"]
        assert mock_get.call_count == 2
        assert all(t > 0 for t in timeouts)

    def test_budget_timeout_never_zero(self, service_with_key, monkeypatch):
        """#667: requests raises ValueError for timeout=0."""
        import app.services.exploration_service as es
        clock = {"t": 1000.0}
        monkeypatch.setattr(es.time, "monotonic", lambda: clock["t"])
        seen = []

        def nearly_out(coords, profile, **kwargs):
            seen.append(kwargs["timeout"])
            if len(seen) == 1:
                clock["t"] += 39.9999   # leaves almost nothing of the 40 s
                return {"_ors_profile_unavailable": True}
            return self._fake(coords, profile)

        with patch("src.ors_client.get_route", side_effect=nearly_out):
            service_with_key.compute_route(_WPS, surface_preference="paved")
        assert len(seen) == 2
        assert min(seen) >= es._MIN_ORS_CALL_TIMEOUT_S

    def test_pruned_route_cached_under_requested_key(self, service_with_key):
        """#667: a route that succeeded after dropping an unroutable waypoint
        was cached only under the pruned key, so repeating the request cost
        two ORS calls every time."""
        wps = [[41.98, -87.65], [41.985, -87.645], [41.99, -87.64]]
        bad = [[-87.645, 41.985]]

        def unroutable_middle(coords, profile, **kwargs):
            if len(coords) == 3:
                return {"_ors_unroutable": bad}
            return self._fake(coords, profile)

        with patch("src.ors_client.get_route", side_effect=unroutable_middle) as mock_get:
            first = service_with_key.compute_route(wps)
            second = service_with_key.compute_route(wps)
        assert first["status"] == second["status"] == "success"
        assert mock_get.call_count == 2   # failed call + pruned retry, then a cache hit

    def test_short_list_is_not_chunked(self, service_with_key):
        with patch("src.ors_client.get_route", side_effect=self._fake) as mock_get:
            result = service_with_key.compute_route([[41.9 + i * 0.001, -87.7] for i in range(50)])
        assert mock_get.call_count == 1
        assert "segments" not in result


@pytest.mark.unit
class TestValidateRouteBounds:
    def test_valid_box(self):
        from app.api.planner_bp import _validate_route_bounds
        assert _validate_route_bounds([41.95, -87.80, 42.10, -87.60]) is None

    @pytest.mark.parametrize("bad", [
        [1, 2, 3],
        "41,-87,42,-86",
        [42.1, -87.8, 41.9, -87.6],          # south > north
        [41.9, -87.6, 42.1, -87.8],          # west > east
        [41.0, -88.0, 43.0, -87.0],          # too big
        [41.9, -87.8, float("nan"), -87.6],
        [True, -87.8, 42.1, -87.6],
    ])
    def test_rejects_bad_boxes(self, bad):
        from app.api.planner_bp import _validate_route_bounds
        assert _validate_route_bounds(bad) is not None


# L-shaped polygon (one reflex corner at the inside of the L), ~10 x 10 km.
_L_POLY = [
    [41.90, -87.80], [41.90, -87.68], [41.945, -87.68],
    [41.945, -87.74], [41.99, -87.74], [41.99, -87.80],
]

# Square with a deep, narrow V notch cut down from the north edge: the notch
# tip is a sharp reflex corner where untrimmed strips would cross into the
# polygon on the far side of the notch.
_NOTCH_POLY = [
    [41.90, -87.80], [41.90, -87.70], [41.99, -87.70], [41.99, -87.745],
    [41.92, -87.75], [41.99, -87.755], [41.99, -87.80],
]


def _point_in_poly(lat, lon, poly):
    inside = False
    n = len(poly)
    for i in range(n):
        (y1, x1), (y2, x2) = poly[i], poly[(i + 1) % n]
        if (y1 > lat) != (y2 > lat) and lon < x1 + (lat - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


@pytest.mark.unit
class TestPolygonFence:
    def _fence(self, poly):
        from app.services.exploration_service import _fence_key
        return ExplorationService._fence_polygons(_fence_key(None, poly))

    @pytest.mark.parametrize("poly", [_L_POLY, list(reversed(_L_POLY)),
                                      _NOTCH_POLY, list(reversed(_NOTCH_POLY))])
    def test_strips_never_enter_polygon(self, poly):
        fence = self._fence(poly)
        assert fence["type"] == "MultiPolygon"
        assert len(fence["coordinates"]) >= len(poly)
        for strip in fence["coordinates"]:
            ring = strip[0]
            assert ring[0] == ring[-1]
            # Corners plus the centre of each strip stay outside.
            pts = ring[:-1] + [[sum(p[0] for p in ring[:-1]) / 4, sum(p[1] for p in ring[:-1]) / 4]]
            for lon, lat in pts:
                assert not _point_in_poly(lat, lon, poly)

    def test_every_edge_is_fenced(self):
        """A probe just outside each edge's midpoint sits inside some strip."""
        fence = self._fence(_L_POLY)
        n = len(_L_POLY)
        for i in range(n):
            (lat1, lon1), (lat2, lon2) = _L_POLY[i], _L_POLY[(i + 1) % n]
            mlat, mlon = (lat1 + lat2) / 2, (lon1 + lon2) / 2
            # ~100 m outside: try both normals, keep the one outside the polygon.
            for dlat, dlon in ((0.0009, 0), (-0.0009, 0), (0, 0.0012), (0, -0.0012)):
                if (dlat and lat1 == lat2) or (dlon and lon1 == lon2):
                    plat, plon = mlat + dlat, mlon + dlon
                    if not _point_in_poly(plat, plon, _L_POLY):
                        break
            assert any(_point_in_poly(plat, plon, [[p[1], p[0]] for p in s[0][:-1]])
                       for s in fence["coordinates"])

    def test_convex_corner_is_closed(self):
        """A probe diagonally outside a convex corner is covered."""
        fence = self._fence(_L_POLY)
        plat, plon = 41.90 - 0.0009, -87.80 - 0.0012   # SW corner, ~100 m out each way
        assert any(_point_in_poly(plat, plon, [[p[1], p[0]] for p in s[0][:-1]])
                   for s in fence["coordinates"])

    def test_compute_route_with_polygon(self, service_with_key):
        with patch("src.ors_client.get_route", return_value=_RAW) as mock_get:
            result = service_with_key.compute_route(_WPS, bounds=_BOX, polygon=_L_POLY)
            service_with_key.compute_route(_WPS, bounds=_BOX)
        assert mock_get.call_count == 2   # polygon and box fences cached separately
        sent = mock_get.call_args_list[0].kwargs["avoid_polygons"]
        assert sent == self._fence(_L_POLY)
        assert result["bounds_enforced"] is True

    def test_polygon_fence_survives_cache_persist_roundtrip(self, service_with_key):
        with patch("src.ors_client.get_route", return_value=_RAW):
            service_with_key.compute_route(_WPS, polygon=_L_POLY)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            thread = service_with_key._persist_thread
            if thread is None or not thread.is_alive():
                break
            time.sleep(0.02)
        service_with_key._route_cache.clear()
        service_with_key._load_route_cache_from_disk()
        (key,) = service_with_key._route_cache.keys()
        assert len(key[3]) == 2 * len(_L_POLY)


@pytest.mark.unit
class TestValidateRoutePolygon:
    def test_valid_polygon(self):
        from app.api.planner_bp import _validate_route_polygon
        assert _validate_route_polygon(_L_POLY) is None

    @pytest.mark.parametrize("bad", [
        [[41.9, -87.8], [42.0, -87.7]],                       # too few points
        [[41.9, -87.8]] * 41,                                 # too many
        "41.9,-87.8",
        [[41.9, -87.8], [42.0, -87.7], [41.95]],              # malformed point
        [[41.9, -87.8], [42.0, -87.7], [41.95, float("inf")]],
        [[41.9, -87.8], [42.0, -87.7], [True, -87.6]],
        [[41.0, -87.8], [42.5, -87.7], [41.5, -87.6]],        # too big
        [[41.9, -87.8], [41.9, -87.7], [41.9, -87.6]],        # zero area
    ])
    def test_rejects_bad_polygons(self, bad):
        from app.api.planner_bp import _validate_route_polygon
        assert _validate_route_polygon(bad) is not None
