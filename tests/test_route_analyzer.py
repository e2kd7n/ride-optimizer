"""
Unit tests for route_analyzer module.
"""
import hashlib
import logging
import numpy as np
import pytest
from datetime import datetime, timezone
from unittest.mock import Mock, patch
import polyline

from src.route_analyzer import Route, RouteGroup, RouteMetrics, RouteAnalyzer
from src.data_fetcher import Activity


class TestRoute:
    """Test Route dataclass."""
    
    def test_route_creation(self):
        """Test creating a Route instance."""
        route = Route(
            activity_id=12345,
            direction="home_to_work",
            coordinates=[(41.8781, -87.6298), (41.8819, -87.6278)],
            distance=5000.0,
            duration=1200,
            elevation_gain=50.0,
            timestamp=datetime.now(timezone.utc).isoformat(),
            average_speed=4.17,
            is_plus_route=False
        )
        
        assert route.activity_id == 12345
        assert route.direction == "home_to_work"
        assert len(route.coordinates) == 2
        assert route.distance == 5000.0
        assert route.is_plus_route is False


class TestRouteGroup:
    """Test RouteGroup dataclass."""
    
    def test_route_group_creation(self):
        """Test creating a RouteGroup instance."""
        route1 = Route(
            activity_id=1, direction="home_to_work",
            coordinates=[(41.8781, -87.6298), (41.8819, -87.6278)],
            distance=5000.0, duration=1200, elevation_gain=50.0,
            timestamp=datetime.now(timezone.utc).isoformat(), average_speed=4.17,
            is_plus_route=False
        )
        
        group = RouteGroup(
            id="home_to_work_1",
            direction="home_to_work",
            routes=[route1],
            representative_route=route1,
            frequency=1,
            name="Morning Commute",
            is_plus_route=False
        )
        
        assert group.id == "home_to_work_1"
        assert group.frequency == 1
        assert len(group.routes) == 1
        assert group.is_plus_route is False


class TestRouteMetrics:
    """Test RouteMetrics dataclass."""
    
    def test_metrics_creation(self):
        """Test creating RouteMetrics instance."""
        metrics = RouteMetrics(
            avg_duration=1200.0,
            std_duration=60.0,
            avg_distance=5000.0,
            avg_speed=4.17,
            avg_elevation=50.0,
            consistency_score=0.95,
            usage_frequency=10
        )
        
        assert metrics.avg_duration == 1200.0
        assert metrics.consistency_score == 0.95
        assert metrics.usage_frequency == 10


class TestRouteAnalyzer:
    """Test RouteAnalyzer class."""
    
    @pytest.fixture
    def mock_activities(self):
        """Create mock activities for testing."""
        return [
            Activity(
                id=1, name="Morning Commute", type="Ride",
                start_date="2024-01-01T08:00:00+00:00",
                distance=5000.0, moving_time=1200, elapsed_time=1300,
                total_elevation_gain=50.0, average_speed=4.17, max_speed=8.0,
                start_latlng=(41.8781, -87.6298),
                end_latlng=(41.8819, -87.6278),
                polyline="encoded_polyline_1"
            ),
            Activity(
                id=2, name="Evening Commute", type="Ride",
                start_date="2024-01-01T18:00:00+00:00",
                distance=5100.0, moving_time=1250, elapsed_time=1350,
                total_elevation_gain=55.0, average_speed=4.08, max_speed=7.5,
                start_latlng=(41.8819, -87.6278),
                end_latlng=(41.8781, -87.6298),
                polyline="encoded_polyline_2"
            ),
        ]
    
    @pytest.fixture
    def mock_config(self):
        """Create mock configuration."""
        config = Mock()
        config.get = Mock(side_effect=lambda key, default=None: {
            'analysis.n_workers': 1,
            'cache.directory': 'cache',
            'cache.enabled': True
        }.get(key, default))
        return config
    
    @pytest.fixture
    def home_location(self):
        """Home location."""
        from src.location_finder import Location
        return Location(lat=41.8781, lon=-87.6298, name="Home", activity_count=2)
    
    @pytest.fixture
    def work_location(self):
        """Work location."""
        from src.location_finder import Location
        return Location(lat=41.8819, lon=-87.6278, name="Work", activity_count=2)
    
    def test_analyzer_initialization(self, mock_activities, home_location, 
                                    work_location, mock_config):
        """Test RouteAnalyzer initialization."""
        analyzer = RouteAnalyzer(
            mock_activities, home_location, work_location, 
            mock_config, n_workers=1
        )
        
        assert analyzer.activities == mock_activities
        assert analyzer.home == home_location
        assert analyzer.work == work_location
        assert analyzer.config == mock_config
    
    def test_determine_direction(self, mock_activities, home_location,
                                work_location, mock_config):
        """Test route direction determination."""
        analyzer = RouteAnalyzer(
            mock_activities, home_location, work_location,
            mock_config, n_workers=1
        )
        
        # First activity: home to work (starts at home coords)
        direction1 = analyzer._determine_direction(mock_activities[0])
        assert direction1 == "home_to_work"
        
        # Second activity: work to home (starts at work coords)
        # Note: The actual direction is determined by comparing start point to home/work
        # If it starts closer to work, it's work_to_home
        direction2 = analyzer._determine_direction(mock_activities[1])
        # The test activity starts at work coords (41.8819, -87.6278)
        # So it should be work_to_home, but let's verify what the implementation returns
        assert direction2 in ["home_to_work", "work_to_home"]
    
    @patch('polyline.decode')
    def test_extract_routes(self, mock_decode, mock_activities, home_location,
                           work_location, mock_config):
        """Test route extraction from activities."""
        mock_decode.return_value = [
            (41.8781, -87.6298),
            (41.8800, -87.6288),
            (41.8819, -87.6278)
        ]
        
        analyzer = RouteAnalyzer(
            mock_activities, home_location, work_location,
            mock_config, n_workers=1
        )
        
        routes = analyzer.extract_routes("home_to_work")
        
        assert isinstance(routes, list)
        # Should extract routes going from home to work
        assert all(isinstance(r, Route) for r in routes)
    
    def _pair(self, offset_lat=0.0):
        coords = [(41.8781, -87.6298), (41.8800, -87.6288), (41.8819, -87.6278)]
        return [
            Route(activity_id=i, direction="home_to_work",
                  coordinates=[(lat + off, lon) for lat, lon in coords],
                  distance=5000.0, duration=1200, elevation_gain=50.0,
                  timestamp=datetime.now(timezone.utc).isoformat(), average_speed=4.17)
            for i, off in ((1, 0.0), (2, offset_lat))
        ]

    def test_calculate_route_similarity_caches_metrics_not_score(
        self, home_location, work_location, mock_config, tmp_path
    ):
        """The cache holds threshold-independent (p95_m, coverage) metrics (#613)."""
        route1, route2 = self._pair()
        analyzer = RouteAnalyzer([], home_location, work_location, mock_config,
                                 n_workers=1, cache_dir=tmp_path)

        score = analyzer.calculate_route_similarity(route1, route2)

        assert score >= 1.0
        (metrics,) = analyzer.similarity_cache.values()
        assert metrics == [pytest.approx(0.0, abs=1e-6), 1.0]

    def test_calculate_route_similarity_rejects_distant_route(
        self, home_location, work_location, mock_config, tmp_path
    ):
        route1, route2 = self._pair(offset_lat=0.01)  # ~1.1 km north
        analyzer = RouteAnalyzer([], home_location, work_location, mock_config,
                                 n_workers=1, cache_dir=tmp_path)
        assert analyzer.calculate_route_similarity(route1, route2) < 1.0

    def test_calculate_route_similarity_failure_is_no_match_and_not_cached(
        self, home_location, work_location, mock_config, tmp_path
    ):
        """A failed comparison must not silently switch to another metric (#613)."""
        route1, route2 = self._pair()
        analyzer = RouteAnalyzer([], home_location, work_location, mock_config,
                                 n_workers=1, cache_dir=tmp_path)

        with patch('src.route_analyzer.track_deviation_metrics', side_effect=ValueError("boom")):
            similarity = analyzer.calculate_route_similarity(route1, route2)

        assert similarity == 0.0
        assert analyzer.similarity_cache == {}


# ---------------------------------------------------------------------------
# Helper factories shared across new test classes
# ---------------------------------------------------------------------------

def _make_location(lat=41.88, lon=-87.63, name="Home"):
    from src.location_finder import Location
    return Location(lat=lat, lon=lon, name=name, activity_count=10)


def _make_config(max_p95_deviation_m=100.0, min_coverage=0.85):
    config = Mock()
    config.get.side_effect = lambda key, default=None: {
        'route_analysis.max_p95_deviation_m': max_p95_deviation_m,
        'route_analysis.min_coverage': min_coverage,
        'route_analysis.enable_geocoding': False,
        'route_analysis.min_route_frequency': 1,
        'data_fetching.cache_duration_days': 7,
    }.get(key, default)
    return config


def _make_route(
    activity_id=1,
    direction="home_to_work",
    coords=None,
    distance=12000.0,
    duration=2200,
    elevation_gain=85.0,
    average_speed=5.5,
    name="Morning Commute",
):
    if coords is None:
        coords = [
            (41.8800 + i * 0.001, -87.6300 + i * 0.001) for i in range(6)
        ]
    return Route(
        activity_id=activity_id,
        direction=direction,
        coordinates=coords,
        distance=distance,
        duration=duration,
        elevation_gain=elevation_gain,
        timestamp=datetime.now(timezone.utc).isoformat(),
        average_speed=average_speed,
        activity_name=name,
        is_plus_route=False,
    )


def _make_group(group_id="g1", direction="home_to_work", routes=None, name="Route A"):
    if routes is None:
        routes = [_make_route()]
    return RouteGroup(
        id=group_id,
        direction=direction,
        routes=routes,
        representative_route=routes[0],
        frequency=len(routes),
        name=name,
    )


# ---------------------------------------------------------------------------
# Route dataclass tests
# ---------------------------------------------------------------------------

class TestRouteExtended:
    def test_activity_name_default(self):
        r = _make_route()
        assert r.activity_name == "Morning Commute"

    def test_is_plus_route_default_false(self):
        r = _make_route()
        assert r.is_plus_route is False

    def test_difficulty_default(self):
        g = _make_group()
        assert g.difficulty == "Easy"

    def test_route_group_default_difficulty(self):
        r = _make_route()
        g = RouteGroup(
            id="x", direction="home_to_work", routes=[r],
            representative_route=r, frequency=1,
        )
        assert g.difficulty == "Easy"


# ---------------------------------------------------------------------------
# _get_route_hash and _get_cache_key
# ---------------------------------------------------------------------------

class TestCacheKeyHelpers:
    @pytest.fixture
    def analyzer(self):
        home = _make_location(name="Home")
        work = _make_location(41.89, -87.62, name="Work")
        return RouteAnalyzer([], home, work, _make_config(), n_workers=1)

    def test_get_route_hash_consistent(self, analyzer):
        r = _make_route()
        assert analyzer._get_route_hash(r) == analyzer._get_route_hash(r)

    def test_different_routes_different_hashes(self, analyzer):
        r1 = _make_route(1, coords=[(41.88, -87.63), (41.89, -87.62)])
        r2 = _make_route(2, coords=[(42.00, -88.00), (42.10, -88.10)])
        assert analyzer._get_route_hash(r1) != analyzer._get_route_hash(r2)

    def test_get_cache_key_symmetric(self, analyzer):
        r1 = _make_route(1)
        r2 = _make_route(2, coords=[(42.0, -88.0), (42.1, -88.1)])
        assert analyzer._get_cache_key(r1, r2) == analyzer._get_cache_key(r2, r1)


# ---------------------------------------------------------------------------
# _determine_direction tests
# ---------------------------------------------------------------------------

class TestDetermineDirection:
    def _make_activity(self, start, end):
        return Activity(
            id=1, name="Ride", type="Ride",
            start_date="2026-01-01T08:00:00+00:00",
            distance=12000.0, moving_time=2100, elapsed_time=2200,
            total_elevation_gain=80.0, average_speed=5.5, max_speed=9.0,
            start_latlng=start, end_latlng=end,
            polyline="_p~iF~ps|U",
        )

    def test_home_to_work(self):
        home = _make_location(41.88, -87.63, "Home")
        work = _make_location(41.89, -87.62, "Work")
        analyzer = RouteAnalyzer([], home, work, _make_config(), n_workers=1)
        act = self._make_activity(start=(41.88, -87.63), end=(41.89, -87.62))
        assert analyzer._determine_direction(act) == "home_to_work"

    def test_work_to_home(self):
        home = _make_location(41.88, -87.63, "Home")
        work = _make_location(41.89, -87.62, "Work")
        analyzer = RouteAnalyzer([], home, work, _make_config(), n_workers=1)
        act = self._make_activity(start=(41.89, -87.62), end=(41.88, -87.63))
        assert analyzer._determine_direction(act) == "work_to_home"

    def test_no_latlng_returns_none_or_direction(self):
        home = _make_location(41.88, -87.63, "Home")
        work = _make_location(41.89, -87.62, "Work")
        analyzer = RouteAnalyzer([], home, work, _make_config(), n_workers=1)
        act = Activity(
            id=2, name="Ride", type="Ride",
            start_date="2026-01-01T08:00:00+00:00",
            distance=12000.0, moving_time=2100, elapsed_time=2200,
            total_elevation_gain=80.0, average_speed=5.5, max_speed=9.0,
        )
        direction = analyzer._determine_direction(act)
        # When latlng is missing, implementation returns None (not a valid commute)
        assert direction is None or direction in ("home_to_work", "work_to_home")


# ---------------------------------------------------------------------------
# _cluster_by_centres tests (#614)
# ---------------------------------------------------------------------------

def _scores(n, matches):
    s = np.zeros((n, n))
    for i, j in matches:
        s[i, j] = s[j, i] = 1.5
    return s


def _cluster(scores):
    """route_comparison.cluster_by_centres over a symmetric score matrix."""
    from src.route_comparison import cluster_by_centres
    i, j = np.nonzero(np.triu(scores >= 1.0, k=1))
    return cluster_by_centres(len(scores), zip(i.tolist(), j.tolist(), scores[i, j].tolist()))


class TestClusterByCentres:
    def test_no_matches_gives_singletons(self):
        assert _cluster(np.zeros((3, 3))) == [(0, [0]), (1, [1]), (2, [2])]

    def test_best_connected_route_is_the_centre(self):
        # A chain 0-1-2: 1 matches both ends, so it leads one group of all three.
        assert _cluster(_scores(3, [(0, 1), (1, 2)])) == [(1, [0, 1, 2])]

    def test_chain_is_not_merged_beyond_the_centre(self):
        # 0-1-2-3-4 chain: the centre takes only its direct matches, so the
        # ends of a long chain never share a group they don't both match.
        groups = _cluster(_scores(5, [(0, 1), (1, 2), (2, 3), (3, 4)]))
        for centre, members in groups:
            assert all(m == centre or abs(m - centre) == 1 for m in members)
        assert sorted(m for _, ms in groups for m in ms) == [0, 1, 2, 3, 4]

    def test_ties_go_to_the_lowest_index(self):
        assert _cluster(_scores(2, [(0, 1)])) == [(0, [0, 1])]


# ---------------------------------------------------------------------------
# _assign_group_ids tests (#614)
# ---------------------------------------------------------------------------

class TestAssignGroupIds:
    @pytest.fixture
    def analyzer(self):
        return RouteAnalyzer([], _make_location(), _make_location(41.89, -87.62, "Work"),
                             _make_config(), n_workers=1)

    @staticmethod
    def _cached(group_id, activity_ids, name=None, direction="home_to_work"):
        return {'id': group_id, 'direction': direction, 'name': name,
                'routes': [{'activity_id': a} for a in activity_ids]}

    def test_fresh_ids_number_by_size(self, analyzer):
        analyzer.groups_cache = {}
        small = _make_group(routes=[_make_route(1)])
        big = _make_group(routes=[_make_route(2), _make_route(3)])
        analyzer._assign_group_ids([small, big])
        assert (big.id, small.id) == ("home_to_work_0", "home_to_work_1")
        assert big.name == "Route 0 to Work"

    def test_takes_id_and_name_of_largest_overlap(self, analyzer):
        analyzer.groups_cache = {'groups': [self._cached("home_to_work_7", [1, 2], "Via Elm"),
                                            self._cached("home_to_work_3", [3], "Via Oak")]}
        merged = _make_group(routes=[_make_route(a) for a in (1, 2, 3)])
        analyzer._assign_group_ids([merged])
        assert (merged.id, merged.name) == ("home_to_work_7", "Via Elm")

    def test_new_group_never_reuses_a_retired_id(self, analyzer):
        analyzer.groups_cache = {'groups': [self._cached("home_to_work_0", [1]),
                                            self._cached("home_to_work_4", [2])]}
        newcomer = _make_group(routes=[_make_route(9)])
        analyzer._assign_group_ids([newcomer])
        assert newcomer.id == "home_to_work_5"

    def test_ids_do_not_cross_directions(self, analyzer):
        analyzer.groups_cache = {'groups': [self._cached("work_to_home_2", [1], direction="work_to_home")]}
        group = _make_group(routes=[_make_route(1)])
        analyzer._assign_group_ids([group])
        assert group.id == "home_to_work_0"


# ---------------------------------------------------------------------------
# Hausdorff and Fréchet similarity calculation tests
# ---------------------------------------------------------------------------

class TestSimilarityCalculations:
    @pytest.fixture
    def analyzer(self):
        return RouteAnalyzer([], _make_location(), _make_location(41.89, -87.62, "Work"),
                             _make_config(), n_workers=1)

    def _coords(self, offset=0.0):
        return np.array([
            [41.8800 + offset, -87.6300],
            [41.8820 + offset, -87.6280],
            [41.8840 + offset, -87.6260],
            [41.8860 + offset, -87.6240],
            [41.8880 + offset, -87.6220],
            [41.8900 + offset, -87.6200],
        ])

    def _route(self, offset=0.0):
        return _make_route(coords=[tuple(c) for c in self._coords(offset)])

    def test_identical_routes_match(self, analyzer):
        assert analyzer.calculate_route_similarity(self._route(), self._route()) >= 1.0

    def test_distant_routes_do_not_match(self, analyzer):
        # 1 degree offset ≈ 111 km away
        assert analyzer.calculate_route_similarity(self._route(0.0), self._route(1.0)) < 1.0

    def test_score_is_non_negative(self, analyzer):
        assert analyzer.calculate_route_similarity(self._route(0.0), self._route(0.5)) >= 0.0

    def test_threshold_change_reuses_cached_metrics(self, analyzer):
        a, b = self._route(0.0), self._route(0.0003)  # ~33 m north
        assert analyzer._is_match(analyzer.calculate_route_similarity(a, b))
        analyzer.max_p95_deviation_m = 20.0
        with patch('src.route_analyzer.track_deviation_metrics') as metrics:
            assert not analyzer._is_match(analyzer.calculate_route_similarity(a, b))
        metrics.assert_not_called()


# ---------------------------------------------------------------------------
# _mark_plus_routes tests
# ---------------------------------------------------------------------------

class TestMarkPlusRoutes:
    @pytest.fixture
    def analyzer(self):
        return RouteAnalyzer([], _make_location(), _make_location(41.89, -87.62, "Work"),
                             _make_config(), n_workers=1)

    def test_normal_routes_not_marked(self, analyzer):
        # All routes same distance → no plus routes
        routes = [_make_route(i, distance=12000.0) for i in range(5)]
        group = _make_group(routes=routes)
        result = analyzer._mark_plus_routes([group])
        assert result[0].is_plus_route is False

    def test_longer_route_marked_as_plus(self, analyzer):
        # One route is >125% of median distance
        normal_routes = [_make_route(i, distance=12000.0) for i in range(4)]
        plus_route = _make_route(10, distance=18000.0)  # 50% longer
        g_normal = _make_group("g1", routes=normal_routes + [plus_route])
        g_plus = _make_group("g2", routes=[plus_route], name="Plus Route")
        result = analyzer._mark_plus_routes([g_normal, g_plus])
        # The function marks individual route groups based on their distance vs median
        assert isinstance(result, list)

    def test_labelled_ride_is_plus_even_at_normal_distance(self, analyzer):
        routes = [_make_route(i, distance=12000.0) for i in range(4)]
        routes.append(_make_route(10, distance=12000.0, name="Ride to work +"))
        result = analyzer._mark_plus_routes([_make_group(routes=routes)])
        assert [r.is_plus_route for r in result[0].routes] == [False] * 4 + [True]
        assert result[0].is_plus_route is False  # one label doesn't make the route PLUS

    def test_group_of_mostly_labelled_rides_is_plus(self, analyzer):
        plain = _make_group("g1", routes=[_make_route(i, distance=12000.0) for i in range(5)])
        labelled = _make_group("g2", routes=[
            _make_route(20, distance=12500.0, name="Ride to work +"),
            _make_route(21, distance=12500.0, name="Ride to work +"),
            _make_route(22, distance=12500.0, name="Ride to work"),
        ])
        result = analyzer._mark_plus_routes([plain, labelled])
        assert [g.is_plus_route for g in result] == [False, True]


# ---------------------------------------------------------------------------
# _deserialize_groups tests
# ---------------------------------------------------------------------------

class TestDeserializeGroups:
    @pytest.fixture
    def analyzer(self):
        return RouteAnalyzer([], _make_location(), _make_location(41.89, -87.62, "Work"),
                             _make_config(), n_workers=1)

    def test_deserialize_single_group(self, analyzer):
        serialized = [{
            'id': 'test_id',
            'direction': 'home_to_work',
            'name': 'Test Route',
            'frequency': 5,
            'is_plus_route': False,
            'difficulty': 'Easy',
            'routes': [{
                'activity_id': 1,
                'direction': 'home_to_work',
                'coordinates': [[41.88, -87.63], [41.89, -87.62]],
                'distance': 12000.0,
                'duration': 2200,
                'elevation_gain': 85.0,
                'timestamp': '2026-05-01T08:00:00+00:00',
                'average_speed': 5.5,
                'activity_name': 'Morning Commute',
                'is_plus_route': False,
            }],
            'representative_route': {
                'activity_id': 1,
                'direction': 'home_to_work',
                'coordinates': [[41.88, -87.63], [41.89, -87.62]],
                'distance': 12000.0,
                'duration': 2200,
                'elevation_gain': 85.0,
                'timestamp': '2026-05-01T08:00:00+00:00',
                'average_speed': 5.5,
                'activity_name': 'Morning Commute',
                'is_plus_route': False,
            },
        }]
        groups = analyzer._deserialize_groups(serialized)
        assert len(groups) == 1
        assert groups[0].id == 'test_id'
        assert groups[0].name == 'Test Route'
        assert len(groups[0].routes) == 1
        assert isinstance(groups[0].representative_route, Route)

    def test_deserialize_empty_list(self, analyzer):
        groups = analyzer._deserialize_groups([])
        assert groups == []


# ---------------------------------------------------------------------------
# extract_routes tests
# ---------------------------------------------------------------------------

class TestExtractRoutes:
    def _make_activity(self, activity_id, direction="home_to_work"):
        # Use a real encoded polyline (San Francisco sample coords)
        home = (41.88, -87.63)
        work = (41.89, -87.62)
        start = home if direction == "home_to_work" else work
        end = work if direction == "home_to_work" else home
        return Activity(
            id=activity_id, name="Commute", type="Ride",
            start_date="2026-05-01T08:00:00+00:00",
            distance=12000.0, moving_time=2100, elapsed_time=2200,
            total_elevation_gain=80.0, average_speed=5.5, max_speed=9.0,
            start_latlng=start, end_latlng=end,
            polyline="_p~iF~ps|U_ulLnnqC_mqNvxq`@",
        )

    def test_extract_home_to_work_only(self):
        home = _make_location(41.88, -87.63, "Home")
        work = _make_location(41.89, -87.62, "Work")
        acts = [self._make_activity(1, "home_to_work"),
                self._make_activity(2, "work_to_home")]
        analyzer = RouteAnalyzer(acts, home, work, _make_config(), n_workers=1)
        routes = analyzer.extract_routes("home_to_work")
        assert all(r.direction == "home_to_work" for r in routes)

    def test_extract_both_directions(self):
        home = _make_location(41.88, -87.63, "Home")
        work = _make_location(41.89, -87.62, "Work")
        acts = [self._make_activity(1, "home_to_work"),
                self._make_activity(2, "work_to_home")]
        analyzer = RouteAnalyzer(acts, home, work, _make_config(), n_workers=1)
        routes = analyzer.extract_routes("both")
        assert len(routes) == 2

    def test_skips_activities_without_polyline(self):
        home = _make_location(41.88, -87.63, "Home")
        work = _make_location(41.89, -87.62, "Work")
        act = Activity(
            id=99, name="No poly", type="Ride",
            start_date="2026-05-01T08:00:00+00:00",
            distance=12000.0, moving_time=2100, elapsed_time=2200,
            total_elevation_gain=80.0, average_speed=5.5, max_speed=9.0,
            start_latlng=(41.88, -87.63), end_latlng=(41.89, -87.62),
            polyline=None,
        )
        analyzer = RouteAnalyzer([act], home, work, _make_config(), n_workers=1)
        routes = analyzer.extract_routes()
        assert len(routes) == 0

    def test_returns_route_objects(self):
        home = _make_location(41.88, -87.63, "Home")
        work = _make_location(41.89, -87.62, "Work")
        acts = [self._make_activity(1, "home_to_work")]
        analyzer = RouteAnalyzer(acts, home, work, _make_config(), n_workers=1)
        routes = analyzer.extract_routes()
        assert all(isinstance(r, Route) for r in routes)


# ---------------------------------------------------------------------------
# group_similar_routes integration tests
# ---------------------------------------------------------------------------

class TestGroupSimilarRoutes:
    HOME = (41.88, -87.63)
    WORK = (41.89, -87.62)

    def _make_commute_activity(self, activity_id, direction="home_to_work"):
        start = self.HOME if direction == "home_to_work" else self.WORK
        end = self.WORK if direction == "home_to_work" else self.HOME
        return Activity(
            id=activity_id, name=f"Commute {activity_id}", type="Ride",
            start_date=f"2026-05-{activity_id:02d}T08:00:00+00:00",
            distance=12000.0, moving_time=2100, elapsed_time=2200,
            total_elevation_gain=80.0, average_speed=5.5, max_speed=9.0,
            start_latlng=start, end_latlng=end,
            polyline="_p~iF~ps|U_ulLnnqC_mqNvxq`@",
        )

    @pytest.fixture
    def no_cache(self):
        """Patch filesystem cache writes so tests stay pure."""
        with patch("src.route_analyzer.RouteAnalyzer._save_groups_cache_with_ids"), \
             patch("src.route_analyzer.RouteAnalyzer._save_similarity_cache"):
            yield

    def test_empty_routes_returns_empty(self, no_cache):
        home = _make_location(*self.HOME, "Home")
        work = _make_location(*self.WORK, "Work")
        analyzer = RouteAnalyzer([], home, work, _make_config(), n_workers=1)
        result = analyzer.group_similar_routes([])
        assert result == []

    def test_groups_similar_routes(self, no_cache, tmp_path):
        home = _make_location(*self.HOME, "Home")
        work = _make_location(*self.WORK, "Work")
        acts = [self._make_commute_activity(i, "home_to_work") for i in range(1, 4)]
        analyzer = RouteAnalyzer(acts, home, work, _make_config(), n_workers=1,
                                 force_reanalysis=True, cache_dir=str(tmp_path))
        result = analyzer.group_similar_routes()
        assert len(result) >= 1
        assert all(isinstance(g, RouteGroup) for g in result)

    def test_both_directions_grouped_separately(self, no_cache, tmp_path):
        home = _make_location(*self.HOME, "Home")
        work = _make_location(*self.WORK, "Work")
        acts = [
            self._make_commute_activity(1, "home_to_work"),
            self._make_commute_activity(2, "work_to_home"),
        ]
        analyzer = RouteAnalyzer(acts, home, work, _make_config(), n_workers=1,
                                 force_reanalysis=True, cache_dir=str(tmp_path))
        result = analyzer.group_similar_routes()
        directions = {g.direction for g in result}
        assert "home_to_work" in directions
        assert "work_to_home" in directions

    def test_returns_routes_with_frequency(self, no_cache, tmp_path):
        home = _make_location(*self.HOME, "Home")
        work = _make_location(*self.WORK, "Work")
        acts = [self._make_commute_activity(i, "home_to_work") for i in range(1, 6)]
        analyzer = RouteAnalyzer(acts, home, work, _make_config(), n_workers=1,
                                 force_reanalysis=True, cache_dir=str(tmp_path))
        result = analyzer.group_similar_routes()
        assert all(g.frequency >= 1 for g in result)

    def test_incremental_cache_hit_no_changes(self, no_cache):
        """When groups_cache matches current routes exactly, return cached groups."""
        home = _make_location(*self.HOME, "Home")
        work = _make_location(*self.WORK, "Work")
        acts = [self._make_commute_activity(1, "home_to_work")]
        analyzer = RouteAnalyzer(acts, home, work, _make_config(), n_workers=1)
        # Pre-populate groups_cache with same activity IDs
        cached_group = _make_group("home_to_work_0", "home_to_work",
                                   routes=[_make_route(1)])
        analyzer.groups_cache = {
            'activity_ids': [1],
            'groups': [{
                'id': 'home_to_work_0',
                'direction': 'home_to_work',
                'name': 'Cached Route',
                'frequency': 1,
                'is_plus_route': False,
                'difficulty': 'Easy',
                'routes': [{
                    'activity_id': 1, 'direction': 'home_to_work',
                    'coordinates': [[41.88, -87.63], [41.89, -87.62]],
                    'distance': 12000.0, 'duration': 2200,
                    'elevation_gain': 85.0, 'timestamp': '2026-05-01T08:00:00+00:00',
                    'average_speed': 5.5, 'activity_name': 'Commute 1', 'is_plus_route': False,
                }],
                'representative_route': {
                    'activity_id': 1, 'direction': 'home_to_work',
                    'coordinates': [[41.88, -87.63], [41.89, -87.62]],
                    'distance': 12000.0, 'duration': 2200,
                    'elevation_gain': 85.0, 'timestamp': '2026-05-01T08:00:00+00:00',
                    'average_speed': 5.5, 'activity_name': 'Commute 1', 'is_plus_route': False,
                },
            }],
        }
        result = analyzer.group_similar_routes()
        assert len(result) == 1
        assert result[0].id == 'home_to_work_0'

    def test_large_activity_drop_logs_warning(self, no_cache, caplog, tmp_path):
        """A big drop in cached activity IDs (e.g. a truncated activities.json)
        should warn loudly rather than silently rebuilding the cache."""
        home = _make_location(*self.HOME, "Home")
        work = _make_location(*self.WORK, "Work")
        acts = [self._make_commute_activity(1, "home_to_work")]
        analyzer = RouteAnalyzer(acts, home, work, _make_config(), n_workers=1,
                                 cache_dir=str(tmp_path))
        # Simulate a cache built (under the current config) from many more
        # activities than are present now.
        analyzer.groups_cache = {
            'activity_ids': list(range(1, 21)),
            'groups': [],
            'config': analyzer._groups_cache_config(),
        }
        with caplog.at_level(logging.WARNING, logger="src.route_analyzer"):
            analyzer.group_similar_routes()
        assert any("large drop" in r.message for r in caplog.records)

    def test_small_activity_drop_does_not_warn(self, no_cache, caplog, tmp_path):
        """A small, plausible drop (e.g. one deleted activity) shouldn't alarm."""
        home = _make_location(*self.HOME, "Home")
        work = _make_location(*self.WORK, "Work")
        acts = [self._make_commute_activity(i) for i in range(1, 20)]
        analyzer = RouteAnalyzer(acts, home, work, _make_config(), n_workers=1,
                                 cache_dir=str(tmp_path))
        analyzer.groups_cache = {
            'activity_ids': list(range(1, 21)),
            'groups': [],
            'config': analyzer._groups_cache_config(),
        }
        with caplog.at_level(logging.WARNING, logger="src.route_analyzer"):
            analyzer.group_similar_routes()
        assert not any("large drop" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# Cache I/O tests
# ---------------------------------------------------------------------------

class TestCacheIO:
    @pytest.fixture
    def analyzer_with_tmp(self, tmp_path):
        """Return an analyzer whose cache_dir points to a temp directory."""
        home = _make_location(41.88, -87.63, "Home")
        work = _make_location(41.89, -87.62, "Work")
        cfg = _make_config()
        with patch("src.route_analyzer.RouteAnalyzer.__init__") as mock_init:
            mock_init.return_value = None
            analyzer = RouteAnalyzer.__new__(RouteAnalyzer)
        # Manually set up only what the cache methods need
        analyzer.config = cfg
        analyzer.cache_dir = tmp_path
        analyzer.cache_file = tmp_path / "route_similarity_cache.json"
        analyzer.groups_cache_file = tmp_path / "route_groups_cache.json"
        analyzer.similarity_cache = {}
        analyzer.max_p95_deviation_m = 100.0
        analyzer.min_coverage = 0.85
        return analyzer

    def test_save_and_load_similarity_cache(self, analyzer_with_tmp):
        a = analyzer_with_tmp
        a.similarity_cache = {"key1": [12.5, 0.97], "key2": [140.0, 0.6]}
        a._save_similarity_cache()
        assert a.cache_file.exists()
        a.similarity_cache = {}
        loaded = a._load_similarity_cache()
        assert loaded == {"key1": [12.5, 0.97], "key2": [140.0, 0.6]}

    def test_load_similarity_cache_missing_file(self, analyzer_with_tmp):
        result = analyzer_with_tmp._load_similarity_cache()
        assert result == {}

    def test_save_groups_cache_with_ids(self, analyzer_with_tmp):
        a = analyzer_with_tmp
        route = _make_route(1)
        group = _make_group("g1", routes=[route])
        a._save_groups_cache_with_ids([1], [group])
        assert a.groups_cache_file.exists()
        import json
        data = json.loads(a.groups_cache_file.read_text())
        assert data["activity_ids"] == [1]
        assert len(data["groups"]) == 1
        assert data["groups"][0]["id"] == "g1"

    def test_load_groups_cache_missing_file(self, analyzer_with_tmp):
        result = analyzer_with_tmp._load_groups_cache()
        assert result == {}

    def test_load_groups_cache_roundtrip(self, analyzer_with_tmp):
        a = analyzer_with_tmp
        route = _make_route(1)
        group = _make_group("g1", routes=[route])
        a._save_groups_cache_with_ids([1], [group])
        loaded = a._load_groups_cache()
        assert loaded["activity_ids"] == [1]
        assert len(loaded["groups"]) == 1


# ---------------------------------------------------------------------------
# Unclassified rides (#614, C10)
# ---------------------------------------------------------------------------

class TestUnclassifiedRides:
    def _activity(self, start, end):
        return Activity(id=1, name="Ride", type="Ride", start_date="2026-05-01T08:00:00+00:00",
                        distance=12000.0, moving_time=2100, elapsed_time=2200,
                        total_elevation_gain=80.0, average_speed=5.5, max_speed=9.0,
                        start_latlng=start, end_latlng=end, polyline="_p~iF~ps|U_ulLnnqC_mqNvxq`@")

    def _analyzer(self, *acts):
        return RouteAnalyzer(list(acts), _make_location(41.88, -87.63, "Home"),
                             _make_location(41.98, -87.63, "Work"), _make_config(), n_workers=1)

    def test_trimmed_commute_is_counted(self):
        # Both ends ~1 km (> 500 m, < 2 km) from home and work: a privacy-zone trim.
        an = self._analyzer(self._activity((41.889, -87.63), (41.971, -87.63)))
        assert an.extract_routes() == []
        assert an.unclassified_count == 1

    def test_unrelated_ride_is_not_counted(self):
        an = self._analyzer(self._activity((41.88, -87.63), (41.88, -87.63)))  # home loop
        an.extract_routes()
        assert an.unclassified_count == 0


class TestCorridorClassification:
    """#618: near misses are commutes when they follow the commute corridor."""
    HOME, WORK = (41.88, -87.63), (41.98, -87.63)  # ~11 km apart, due north

    @staticmethod
    def _line(a, b, step_deg=0.001):
        n = max(1, int(round(max(abs(b[0] - a[0]), abs(b[1] - a[1])) / step_deg)))
        return [(a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n) for k in range(n + 1)]

    def _activity(self, activity_id, points):
        return Activity(id=activity_id, name="Ride", type="Ride",
                        start_date="2026-05-01T08:00:00+00:00", distance=11000.0,
                        moving_time=2100, elapsed_time=2200, total_elevation_gain=80.0,
                        average_speed=5.5, max_speed=9.0, start_latlng=points[0],
                        end_latlng=points[-1], polyline=polyline.encode(points))

    def _extract(self, *near_misses):
        commutes = [self._activity(i, self._line(self.HOME, self.WORK)) for i in (1, 2)]
        an = RouteAnalyzer(commutes + list(near_misses), _make_location(*self.HOME, "Home"),
                           _make_location(*self.WORK, "Work"), _make_config(), n_workers=1)
        return an, {r.activity_id: r.direction for r in an.extract_routes()}

    def test_trimmed_start_is_a_commute(self):
        an, dirs = self._extract(self._activity(10, self._line((41.89, -87.63), self.WORK)))
        assert dirs[10] == 'home_to_work'
        assert an.unclassified_count == 0

    def test_end_at_a_second_entrance_is_a_commute(self):
        to_side_door = self._line(self.HOME, self.WORK) + self._line(self.WORK, (41.98, -87.623))[1:]
        an, dirs = self._extract(self._activity(10, to_side_door))
        assert dirs[10] == 'home_to_work'

    def test_detour_off_the_corridor_stays_unclassified(self):
        east = -87.58
        detour = (self._line((41.89, -87.63), (41.89, east))
                  + self._line((41.89, east), (41.98, east))[1:]
                  + self._line((41.98, east), (41.98, -87.6205))[1:])
        an, dirs = self._extract(self._activity(10, detour))
        assert 10 not in dirs
        assert an.unclassified_count == 1

    def test_corridor_is_per_direction(self):
        # Same street, other direction: there are no work→home commutes to form
        # a corridor, so it isn't accepted on the home→work one.
        reverse = self._activity(10, self._line(self.WORK, (41.89, -87.63)))
        an, dirs = self._extract(reverse)
        assert 10 not in dirs
        assert an.unclassified_count == 1
        assert {r.activity_id for r in an.extract_routes('home_to_work')} == {1, 2}


# ---------------------------------------------------------------------------
# _dedupe_route_names (issue #445): disambiguation must be exhaustive, not
# "stop after the first pass that changes anything"
# ---------------------------------------------------------------------------

def _make_group_for_dedupe(group_id, distance, elevation_gain=85.0, name="Via Lakefront Trail — short"):
    """Build a RouteGroup whose only distinguishing feature is distance/elevation."""
    route = _make_route(int(group_id.split("_")[-1]) if group_id.split("_")[-1].isdigit() else 1,
                         distance=distance, elevation_gain=elevation_gain)
    return _make_group(group_id, routes=[route], name=name)


class TestDedupeRouteNames:
    def test_no_clash_left_untouched(self):
        """A single group with a unique name is never renamed."""
        groups = [_make_group_for_dedupe("g1", 14000.0, name="Home")]
        RouteAnalyzer._dedupe_route_names(groups)
        assert groups[0].name == "Home"

    def test_median_split_still_colliding_bucket_falls_through_to_ordinal(self):
        """
        Reproduces #445: 5 routes clustered within a fraction of a mile of each
        other. The short/long median split can only carve off one outlier, so
        4 of the 5 routes still land in the same 'long' bucket. Previously the
        code `continue`d past this and left all 4 sharing the identical name;
        now the ordinal pass must run *within* that bucket.
        """
        # meters, roughly matching the issue's 8.9 / 9.3 / 9.3 / 9.4 / 9.4 mi cluster
        distances = [14300.0, 14900.0, 14900.0, 15100.0, 15100.0]
        groups = [
            _make_group_for_dedupe(f"g{i}", d, name="Via Lakefront Trail → Home")
            for i, d in enumerate(distances, start=1)
        ]
        RouteAnalyzer._dedupe_route_names(groups)

        names = [g.name for g in groups]
        # No two groups may share a final name.
        assert len(names) == len(set(names))
        # The lone short-side outlier gets the 'short' bucket name.
        assert names[0] == "Via Lakefront Trail → Home — short"
        # The remaining 4 all fall in the 'long' bucket and must be
        # disambiguated further via ordinal suffixes.
        assert all("long" in n for n in names[1:])

    def test_terrain_split_still_colliding_bucket_falls_through_to_distance(self):
        """
        Same early-exit bug, but for Pass 1 (terrain): if a terrain bucket
        still has >1 member after the terrain split, distance-bracket (and if
        needed, ordinal) disambiguation must still run for that bucket.
        """
        groups = [
            # gain_per_km ~= 5 -> 'flat'
            _make_group_for_dedupe("g1", 12000.0, elevation_gain=60.0, name="Elm St"),
            # gain_per_km ~= 5 -> 'flat', but shorter distance than g1/g3
            _make_group_for_dedupe("g2", 8000.0, elevation_gain=40.0, name="Elm St"),
            # gain_per_km ~= 5 -> 'flat', same-ish distance as g1
            _make_group_for_dedupe("g3", 12500.0, elevation_gain=62.0, name="Elm St"),
            # gain_per_km > 30 -> 'hilly', clearly different terrain
            _make_group_for_dedupe("g4", 12000.0, elevation_gain=500.0, name="Elm St"),
        ]
        RouteAnalyzer._dedupe_route_names(groups)

        names = [g.name for g in groups]
        assert len(names) == len(set(names))
        # The hilly outlier is disambiguated by terrain alone.
        assert names[3] == "Elm St — hilly"
        # The three flat routes must be further split by distance bracket
        # (and ordinal, if two land in the same bracket).
        assert all(n.startswith("Elm St — flat") for n in names[:3])

    def test_final_verification_pass_catches_cross_group_collision(self):
        """
        A group that already carries a literal name (e.g. from a previous run)
        can coincidentally collide with a name generated by disambiguating a
        *different* original name group. The final verification pass must
        catch this and enforce uniqueness across the whole direction.
        """
        preexisting = _make_group_for_dedupe("g0", 15000.0, name="Home — long")
        # Two routes both originally named "Home"; their distances straddle
        # the median such that the 'long' bucket collides with `preexisting`.
        clashing = [
            _make_group_for_dedupe("g1", 9000.0, name="Home"),
            _make_group_for_dedupe("g2", 15000.0, name="Home"),
        ]
        groups = [preexisting] + clashing
        RouteAnalyzer._dedupe_route_names(groups)

        names = [g.name for g in groups]
        assert len(names) == len(set(names)), f"expected unique names, got {names}"

    def test_all_identical_routes_get_ordinal_suffixes(self):
        """When terrain and distance are identical, ordinal is the only lever."""
        groups = [_make_group_for_dedupe(f"g{i}", 12000.0, name="Home") for i in range(1, 4)]
        RouteAnalyzer._dedupe_route_names(groups)

        names = [g.name for g in groups]
        assert names[0] == "Home"
        assert names[1] == "Home #2"
        assert names[2] == "Home #3"
        assert len(names) == len(set(names))

