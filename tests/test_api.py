"""
Unit tests for launch.py API endpoints.
"""

from unittest.mock import Mock

import pytest
import launch


@pytest.mark.unit
class TestLaunchAPIEndpoints:
    """Test suite for Smart Static API endpoints in launch.py."""

    def test_index_route(self, client):
        """Test index route serves static content."""
        response = client.get('/')
        assert response.status_code in [200, 404]

    def test_weather_endpoint_with_params(self, client, mock_services):
        """Test /api/weather with explicit lat/lon parameters."""
        mock_services['weather'].get_current_weather.return_value = {
            'temperature_f': 72,
            'feels_like_f': 70,
            'conditions': 'Clear',
            'wind_speed_kph': 16,
            'wind_direction_cardinal': 'NW',
            'humidity': 55,
            'precipitation_mm': 0,
            'comfort_score': 0.9
        }

        response = client.get('/api/weather?lat=40.7128&lon=-74.0060&location=NYC')

        assert response.status_code == 200
        data = response.get_json()
        assert data['status'] == 'success'
        assert 'current' in data
        assert data['current']['temperature'] == 72
        assert data['current']['comfort_score'] == 90

    def test_weather_endpoint_no_params_uses_home_location(self, client, mock_services):
        """Test /api/weather falls back to configured home location."""
        mock_services['weather'].get_current_weather.return_value = {
            'temperature_f': 68,
            'feels_like_f': 66,
            'conditions': 'Cloudy',
            'wind_speed_kph': 10,
            'wind_direction_cardinal': 'N',
            'humidity': 70,
            'precipitation_mm': 0.2,
            'comfort_score': 0.7
        }

        response = client.get('/api/weather')

        assert response.status_code == 200
        mock_services['weather'].get_current_weather.assert_called_once()
        args = mock_services['weather'].get_current_weather.call_args[0]
        assert args[0] == 40.7128
        assert args[1] == -74.0060

    def test_weather_endpoint_error(self, client, mock_services):
        """Test /api/weather error handling returns 500 with error status."""
        mock_services['weather'].get_current_weather.side_effect = Exception('API Error')

        response = client.get('/api/weather?lat=40.7128&lon=-74.0060')

        assert response.status_code == 500
        data = response.get_json()
        assert data['status'] == 'error'
        assert 'message' in data

    def test_recommendation_endpoint_formats_success_payload(self, client, mock_services):
        """Test /api/recommendation returns normalized frontend/API payload."""
        mock_services['commute'].get_next_commute.return_value = {
            'status': 'success',
            'direction': 'to_work',
            'time_window': 'morning',
            'is_today': True,
            'departure_time': '8:00 AM',
            'confidence': 'high',
            'route': {
                'id': 'route-1',
                'name': 'Main Route',
                'distance': 5.2,
                'duration': 25,
                'elevation': 45,
                'coordinates': [(40.7128, -74.0060), (40.7589, -73.9851)]
            },
            'score': 0.85,
            'breakdown': {
                'weather': 0.9,
                'time': 0.8
            },
            'weather': {
                'temperature': 72,
                'conditions': 'Clear'
            }
        }

        response = client.get('/api/recommendation')

        assert response.status_code == 200
        data = response.get_json()
        assert data['status'] == 'success'
        assert data['direction'] == 'to_work'
        assert data['score'] == 85
        assert data['recommended_route']['id'] == 'route-1'
        assert data['recommended_route']['distance'] == 5.2
        assert data['route']['name'] == 'Main Route'
        assert 'Weather: 90%' in data['factors']
        assert 'Time: 80%' in data['factors']

    def test_recommendation_with_direction(self, client, mock_services):
        """Test /api/recommendation forwards direction parameter."""
        mock_services['commute'].get_next_commute.return_value = {
            'status': 'error',
            'direction': 'to_home',
            'message': 'No routes available',
            'route': None
        }

        response = client.get('/api/recommendation?direction=to_home')

        assert response.status_code == 200
        mock_services['commute'].get_next_commute.assert_called_with('to_home')
        data = response.get_json()
        assert data['direction'] == 'to_home'

    def test_routes_endpoint(self, client, mock_services):
        """Test /api/routes endpoint."""
        mock_services['route_library'].get_all_routes.return_value = {
            'status': 'success',
            'routes': [
                {'id': '1', 'name': 'Route 1', 'distance': 5.0},
                {'id': '2', 'name': 'Route 2', 'distance': 6.5}
            ],
            'total_count': 2
        }

        response = client.get('/api/routes')

        assert response.status_code == 200
        data = response.get_json()
        assert data['status'] == 'success'
        assert len(data['routes']) == 2

    def test_routes_with_filters(self, client, mock_services):
        """Test /api/routes with filter parameters."""
        mock_services['route_library'].get_all_routes.return_value = {
            'status': 'success',
            'routes': []
        }

        response = client.get('/api/routes?type=commute&sort=distance&limit=10')

        assert response.status_code == 200
        mock_services['route_library'].get_all_routes.assert_called_with(
            route_type='commute',
            sort_by='distance',
            limit=10
        )

    def test_status_endpoint(self, client, mock_services):
        """Test /api/status endpoint."""
        mock_services['analysis'].get_analysis_status.return_value = {
            'has_data': True,
            'last_analysis': '2026-05-07T03:00:00',
            'activities_count': 150,
            'route_groups_count': 12,
            'long_rides_count': 8
        }

        response = client.get('/api/status')

        assert response.status_code == 200
        data = response.get_json()
        assert data['status'] == 'success'
        assert 'services' in data
        assert 'data' in data

    def test_404_error(self, client):
        """Test 404 error handling."""
        response = client.get('/api/nonexistent')

        assert response.status_code == 404
        data = response.get_json()
        assert data['status'] == 'error'
        assert 'not found' in data['message'].lower()


@pytest.mark.unit
class TestExplorationTilesAPI:
    """Tests for /api/exploration/tiles — squadrat/squadratinho coverage retrieval."""

    def test_default_zoom_is_squadrat(self, client):
        response = client.get('/api/exploration/tiles')
        assert response.status_code == 200
        data = response.get_json()
        assert data['status'] == 'success'
        assert data['zoom'] == 14

    def test_explicit_squadratinho_zoom(self, client):
        response = client.get('/api/exploration/tiles?zoom=17')
        assert response.status_code == 200
        data = response.get_json()
        assert data['status'] == 'success'
        assert data['zoom'] == 17

    def test_invalid_zoom_rejected(self, client):
        response = client.get('/api/exploration/tiles?zoom=20')
        assert response.status_code == 400
        data = response.get_json()
        assert data['status'] == 'error'

    def test_bounded_request_with_zoom(self, client):
        response = client.get(
            '/api/exploration/tiles?south=41.0&west=-88.0&north=41.4&east=-87.6&zoom=17'
        )
        assert response.status_code == 200
        data = response.get_json()
        assert data['status'] == 'success'
        assert data['zoom'] == 17
        assert data['bounds'] == [41.0, -88.0, 41.4, -87.6]


@pytest.mark.unit
class TestExplorationAchievementsAPI:
    """GET /api/exploration/achievements — yard and übersquadrat (#637)."""

    def test_default_zoom_is_squadrat(self, client):
        response = client.get('/api/exploration/achievements')
        assert response.status_code == 200
        data = response.get_json()
        assert data['status'] == 'success'
        assert data['zoom'] == 14
        assert set(data['yard']) == {'size', 'bbox', 'runs'}
        assert set(data['ubersquadrat']) == {'n', 'positions', 'position_count'}
        assert data['achievements_version']

    def test_squadratinho_zoom(self, client):
        response = client.get('/api/exploration/achievements?zoom=17')
        assert response.status_code == 200
        assert response.get_json()['zoom'] == 17

    def test_invalid_zoom_rejected(self, client):
        response = client.get('/api/exploration/achievements?zoom=15')
        assert response.status_code == 400
        assert response.get_json()['status'] == 'error'


@pytest.mark.unit
class TestExplorationObjectiveAPI:
    """GET /api/exploration/ubersquadrat-candidates (#638) and
    /api/exploration/yard-components (#639)."""

    BOX = 'south=41.90&west=-87.70&north=41.95&east=-87.65'

    def test_ubersquadrat_candidates(self, client):
        response = client.get(f'/api/exploration/ubersquadrat-candidates?zoom=14&{self.BOX}&lat=41.92&lon=-87.68')
        assert response.status_code == 200
        data = response.get_json()
        assert data['status'] == 'success'
        assert {'n', 'candidates', 'window', 'achievements_version'} <= set(data)

    def test_yard_components(self, client):
        response = client.get(f'/api/exploration/yard-components?zoom=17&{self.BOX}')
        assert response.status_code == 200
        data = response.get_json()
        assert data['status'] == 'success'
        assert {'yard_size', 'yard_component', 'components', 'interior_runs'} <= set(data)

    @pytest.mark.parametrize('path', ['ubersquadrat-candidates', 'yard-components'])
    def test_bad_requests_rejected(self, client, path):
        assert client.get(f'/api/exploration/{path}?zoom=15&{self.BOX}').status_code == 400
        assert client.get(f'/api/exploration/{path}?zoom=14').status_code == 400
        too_big = 'south=40&west=-88&north=42.5&east=-87'
        assert client.get(f'/api/exploration/{path}?zoom=14&{too_big}').status_code == 400


@pytest.mark.unit
class TestExplorationInvalidateAPI:
    """Tests for POST /api/exploration/invalidate (#571, #576).

    Unlike every sibling /exploration/* endpoint this had no rate limit —
    repeatedly hitting it reproduced the full cold-rebuild incident on
    demand — and it never re-triggered the #560 pre-warm after wiping the
    cache, leaving the next live coverage request to pay for a synchronous
    rebuild inline. It must call hard_invalidate_caches() (the full,
    destructive wipe #571 designed for this explicit user action), not the
    soft invalidate_caches() the automatic post-sync path uses — calling
    the soft version here made "Clear Cache" silently a no-op against the
    on-disk tile index.
    """

    def test_invalidate_clears_cache_and_rewarms(self, client):
        from launch import app

        mock_svc = Mock()
        app.container.exploration_service = mock_svc
        try:
            response = client.post('/api/exploration/invalidate')
            assert response.status_code == 200
            data = response.get_json()
            assert data['status'] == 'success'
            mock_svc.hard_invalidate_caches.assert_called_once()
            mock_svc.invalidate_caches.assert_not_called()
            mock_svc.restart_prewarm.assert_called_once()
        finally:
            app.container.exploration_service = None

    def test_rate_limit_config_key_is_used(self):
        """#576: a dedicated config key drives this endpoint's limit,
        matching the _rate_limit() pattern used by every sibling endpoint
        (rate_limit_route, rate_limit_tiles, rate_limit_roadless,
        rate_limit_verify) instead of being left unlimited."""
        from unittest.mock import MagicMock, patch

        from app.api.planner_bp import _rate_limit

        mock_config = MagicMock()
        mock_config.get = MagicMock(return_value="5 per minute")
        with patch("app.api.planner_bp.ConfigManager.get_instance", return_value=mock_config):
            limit_string = _rate_limit("exploration.rate_limit_invalidate")()

        assert limit_string == "5 per minute"
        mock_config.get.assert_called_once_with("exploration.rate_limit_invalidate", "10 per minute")


@pytest.mark.unit
class TestExplorationVerifyTilesAPI:
    """Tests for /api/exploration/verify-tiles (#493) — checks a planned
    route's real coordinates against the tiles it claims to reach."""

    def test_claims_tile_the_route_enters(self, client):
        from src.coverage_tracker import tile_to_bounds
        x, y, zoom = 4825, 6160, 14
        south, west, north, east = tile_to_bounds(x, y, zoom=zoom)
        inside_lon = west + (east - west) * 0.5

        response = client.post('/api/exploration/verify-tiles', json={
            'coordinates': [[south, inside_lon], [north, inside_lon]],
            'tiles': [{'x': x, 'y': y, 'zoom': zoom}],
        })
        assert response.status_code == 200
        data = response.get_json()
        assert data['status'] == 'success'
        assert data['claimed'] == [{'x': x, 'y': y, 'zoom': zoom}]

    def test_does_not_claim_tile_route_only_skirts(self, client):
        from src.coverage_tracker import tile_to_bounds
        x, y, zoom = 4825, 6160, 14
        south, west, north, east = tile_to_bounds(x, y, zoom=zoom)
        just_outside_lon = west - (east - west) * 0.001

        response = client.post('/api/exploration/verify-tiles', json={
            'coordinates': [[south, just_outside_lon], [north, just_outside_lon]],
            'tiles': [{'x': x, 'y': y, 'zoom': zoom}],
        })
        assert response.status_code == 200
        data = response.get_json()
        assert data['status'] == 'success'
        assert data['claimed'] == []

    def test_missing_coordinates_rejected(self, client):
        response = client.post('/api/exploration/verify-tiles', json={
            'tiles': [{'x': 1, 'y': 1, 'zoom': 14}],
        })
        assert response.status_code == 400

    def test_missing_tiles_rejected(self, client):
        response = client.post('/api/exploration/verify-tiles', json={
            'coordinates': [[40.0, -74.0]],
        })
        assert response.status_code == 400

    def test_invalid_zoom_rejected(self, client):
        response = client.post('/api/exploration/verify-tiles', json={
            'coordinates': [[40.0, -74.0]],
            'tiles': [{'x': 1, 'y': 1, 'zoom': 5}],
        })
        assert response.status_code == 400

    def test_oversized_coordinates_rejected(self, client):
        response = client.post('/api/exploration/verify-tiles', json={
            'coordinates': [[40.0, -74.0]] * 5001,
            'tiles': [{'x': 1, 'y': 1, 'zoom': 14}],
        })
        assert response.status_code == 400


@pytest.mark.unit
class TestExplorationNewTilesAPI:
    """Tests for /api/exploration/new-tiles (#493 follow-up) — derives new
    tiles straight from a route's real coordinates, not a planned candidate
    list, so it still counts tiles a distance-refinement detour picks up."""

    def test_fresh_route_reports_new_tile(self, client):
        from src.coverage_tracker import tile_to_bounds
        x, y, zoom = 4825, 6160, 14
        south, west, north, east = tile_to_bounds(x, y, zoom=zoom)
        inside_lon = west + (east - west) * 0.5

        response = client.post('/api/exploration/new-tiles', json={
            'coordinates': [[south, inside_lon], [north, inside_lon]],
        })
        assert response.status_code == 200
        data = response.get_json()
        assert data['status'] == 'success'
        by_zoom = {entry['zoom']: entry['tiles'] for entry in data['newTilesByZoom']}
        assert {'x': x, 'y': y} in by_zoom[zoom]

    def test_missing_coordinates_rejected(self, client):
        response = client.post('/api/exploration/new-tiles', json={})
        assert response.status_code == 400

    def test_oversized_coordinates_rejected(self, client):
        response = client.post('/api/exploration/new-tiles', json={
            'coordinates': [[40.0, -74.0]] * 5001,
        })
        assert response.status_code == 400


@pytest.mark.unit
class TestExplorationAchievementDeltaAPI:
    """POST /api/exploration/achievement-delta (#640)."""

    def test_reports_before_and_after_per_zoom(self, client):
        response = client.post('/api/exploration/achievement-delta', json={
            'tiles': [{'x': 4825, 'y': 6160, 'zoom': 14}, {'x': 38600, 'y': 49280, 'zoom': 17}],
        })
        assert response.status_code == 200
        data = response.get_json()
        assert data['status'] == 'success'
        assert set(data['achievementDelta']) == {'14', '17'}
        for delta in data['achievementDelta'].values():
            assert set(delta) == {'yard', 'ubersquadrat'}
            assert set(delta['yard']) == {'before', 'after'}
            assert delta['ubersquadrat']['after'] >= delta['ubersquadrat']['before']

    def test_missing_tiles_rejected(self, client):
        response = client.post('/api/exploration/achievement-delta', json={})
        assert response.status_code == 400

    def test_bad_zoom_rejected(self, client):
        response = client.post('/api/exploration/achievement-delta', json={
            'tiles': [{'x': 1, 'y': 1, 'zoom': 15}],
        })
        assert response.status_code == 400

    def test_out_of_range_tile_rejected(self, client):
        response = client.post('/api/exploration/achievement-delta', json={
            'tiles': [{'x': 2 ** 14, 'y': 1, 'zoom': 14}],
        })
        assert response.status_code == 400


@pytest.mark.unit
class TestExplorationBboxValidation:
    """Tests for #481 — bbox sanity checks on /api/exploration/tiles and
    /api/exploration/roadless-tiles. (/api/exploration/roads — the osmnx-based
    road-coverage endpoint — was removed in #581: osmnx/shapely were never in
    requirements.txt, so it could only ever 500 in production, and nothing in
    the frontend called it.)"""

    def test_tiles_inverted_bounds_rejected(self, client):
        response = client.get(
            '/api/exploration/tiles?south=42.0&west=-88.0&north=41.0&east=-87.0'
        )
        assert response.status_code == 400

    def test_tiles_oversized_bbox_rejected(self, client):
        response = client.get(
            '/api/exploration/tiles?south=30.0&west=-100.0&north=45.0&east=-70.0'
        )
        assert response.status_code == 400

    def test_tiles_bbox_within_limit_accepted(self, client):
        response = client.get(
            '/api/exploration/tiles?south=41.0&west=-88.0&north=41.4&east=-87.6'
        )
        assert response.status_code == 200

    def test_roads_endpoint_removed(self, client):
        """#581: the endpoint is gone entirely, not just erroring."""
        response = client.get(
            '/api/exploration/roads?south=41.0&west=-88.0&north=41.4&east=-87.6'
        )
        assert response.status_code == 404

    def test_roadless_tiles_inverted_bounds_rejected(self, client):
        response = client.get(
            '/api/exploration/roadless-tiles?south=42.0&west=-88.0&north=41.0&east=-87.0'
        )
        assert response.status_code == 400
        data = response.get_json()
        assert data['status'] == 'error'

    def test_roadless_tiles_oversized_bbox_rejected(self, client):
        response = client.get(
            '/api/exploration/roadless-tiles?south=30.0&west=-100.0&north=45.0&east=-70.0'
        )
        assert response.status_code == 400
        data = response.get_json()
        assert data['status'] == 'error'
        assert 'too large' in data['message'].lower()

    def test_roadless_tiles_missing_bounds_rejected(self, client):
        response = client.get('/api/exploration/roadless-tiles?south=41.0&west=-88.0')
        assert response.status_code == 400

    def test_roadless_tiles_invalid_zoom_rejected(self, client):
        response = client.get(
            '/api/exploration/roadless-tiles?south=41.0&west=-88.0&north=41.4&east=-87.6&zoom=5'
        )
        assert response.status_code == 400

    def test_roadless_tiles_malformed_boxes_rejected(self, client):
        response = client.get('/api/exploration/roadless-tiles?boxes=41.0,-88.0,41.4')
        assert response.status_code == 400
        assert 'boxes' in response.get_json()['message']

    def test_roadless_tiles_oversized_box_in_list_rejected(self, client):
        response = client.get(
            '/api/exploration/roadless-tiles?boxes=41.0,-88.0,41.4,-87.6;30.0,-100.0,45.0,-70.0'
        )
        assert response.status_code == 400
        assert 'too large' in response.get_json()['message'].lower()

    def test_roadless_tiles_too_many_boxes_rejected(self, client):
        from app.api.planner_bp import MAX_ROADLESS_BOXES
        boxes = ';'.join(['41.0,-88.0,41.4,-87.6'] * (MAX_ROADLESS_BOXES + 1))
        response = client.get(f'/api/exploration/roadless-tiles?boxes={boxes}')
        assert response.status_code == 400
        assert 'too many' in response.get_json()['message'].lower()

    def test_roadless_tiles_boxes_passed_to_service_as_one_call(self, client):
        """#604: the whole area grid is one request / one service call."""
        from launch import app

        mock_svc = Mock()
        mock_svc.get_roadless_tiles.return_value = {'status': 'success', 'roadless_runs': []}
        app.container.exploration_service = mock_svc
        try:
            response = client.get(
                '/api/exploration/roadless-tiles?boxes=41.0,-88.0,41.4,-87.6;41.4,-88.0,41.8,-87.6&zoom=14'
            )
            assert response.status_code == 200
            mock_svc.get_roadless_tiles.assert_called_once_with(
                [(41.0, -88.0, 41.4, -87.6), (41.4, -88.0, 41.8, -87.6)], zoom=14
            )
        finally:
            app.container.exploration_service = None


@pytest.mark.unit
class TestExplorationRouteWaypointValidation:
    """Tests for #482 — per-waypoint validation and count cap on /api/exploration/route."""

    def test_too_few_waypoints_rejected(self, client):
        response = client.post('/api/exploration/route', json={'waypoints': [[40.0, -74.0]]})
        assert response.status_code == 400

    def test_missing_waypoints_rejected(self, client):
        response = client.post('/api/exploration/route', json={})
        assert response.status_code == 400

    def test_non_pair_waypoint_rejected(self, client):
        response = client.post('/api/exploration/route', json={
            'waypoints': [[1, 2], 'x'],
        })
        assert response.status_code == 400

    def test_null_coordinate_rejected(self, client):
        response = client.post('/api/exploration/route', json={
            'waypoints': [[None, None], [1, 2]],
        })
        assert response.status_code == 400

    def test_out_of_range_latitude_rejected(self, client):
        response = client.post('/api/exploration/route', json={
            'waypoints': [[95.0, -74.0], [40.0, -73.0]],
        })
        assert response.status_code == 400

    def test_out_of_range_longitude_rejected(self, client):
        response = client.post('/api/exploration/route', json={
            'waypoints': [[40.0, -200.0], [41.0, -73.0]],
        })
        assert response.status_code == 400

    def test_non_numeric_coordinate_rejected(self, client):
        response = client.post('/api/exploration/route', json={
            'waypoints': [["a", "b"], [41.0, -73.0]],
        })
        assert response.status_code == 400

    def test_too_many_waypoints_rejected(self, client):
        response = client.post('/api/exploration/route', json={
            'waypoints': [[40.0 + i * 0.001, -74.0] for i in range(251)],
        })
        assert response.status_code == 400
        data = response.get_json()
        assert 'too large' in data['message'].lower()

    def test_valid_waypoints_pass_validation(self, client):
        """Without an ORS API key configured, valid waypoints still get past
        input validation and fail later with a config error, not a 400."""
        response = client.post('/api/exploration/route', json={
            'waypoints': [[40.0, -74.0], [40.1, -74.1]],
        })
        assert response.status_code == 500
        data = response.get_json()
        assert 'not configured' in data['message'].lower()


@pytest.mark.unit
class TestExplorationRouteExcludeParam:
    """Tests for #575 — the "No motorways" road filter. The frontend already
    sent `exclude` (static/js/explore.js -> api-client.js:351-354) as a
    comma-separated string, e.g. "motorway,trunk", but nothing on the
    backend read it: compute_route() had no such parameter and
    exploration_route() only read waypoints/surface_preference. This checks
    the endpoint now parses `exclude` and forwards it to compute_route()."""

    def test_exclude_parsed_and_forwarded_to_service(self, client):
        from launch import app

        mock_svc = Mock()
        mock_svc.compute_route.return_value = {'status': 'success', 'coordinates': []}
        app.container.exploration_service = mock_svc
        try:
            response = client.post('/api/exploration/route', json={
                'waypoints': [[40.0, -74.0], [40.1, -74.1]],
                'exclude': 'motorway,trunk',
            })
            assert response.status_code == 200
            mock_svc.compute_route.assert_called_once_with(
                [[40.0, -74.0], [40.1, -74.1]],
                surface_preference='any',
                exclude=('motorway', 'trunk'),
            )
        finally:
            app.container.exploration_service = None

    def test_omitted_exclude_forwards_empty_tuple(self, client):
        from launch import app

        mock_svc = Mock()
        mock_svc.compute_route.return_value = {'status': 'success', 'coordinates': []}
        app.container.exploration_service = mock_svc
        try:
            response = client.post('/api/exploration/route', json={
                'waypoints': [[40.0, -74.0], [40.1, -74.1]],
            })
            assert response.status_code == 200
            mock_svc.compute_route.assert_called_once_with(
                [[40.0, -74.0], [40.1, -74.1]],
                surface_preference='any',
                exclude=(),
            )
        finally:
            app.container.exploration_service = None

    def test_exclude_as_list_also_accepted(self, client):
        from launch import app

        mock_svc = Mock()
        mock_svc.compute_route.return_value = {'status': 'success', 'coordinates': []}
        app.container.exploration_service = mock_svc
        try:
            response = client.post('/api/exploration/route', json={
                'waypoints': [[40.0, -74.0], [40.1, -74.1]],
                'exclude': ['motorway'],
            })
            assert response.status_code == 200
            mock_svc.compute_route.assert_called_once_with(
                [[40.0, -74.0], [40.1, -74.1]],
                surface_preference='any',
                exclude=('motorway',),
            )
        finally:
            app.container.exploration_service = None

    def test_malformed_exclude_rejected(self, client):
        response = client.post('/api/exploration/route', json={
            'waypoints': [[40.0, -74.0], [40.1, -74.1]],
            'exclude': {'not': 'a string or list'},
        })
        assert response.status_code == 400
        data = response.get_json()
        assert 'exclude' in data['message'].lower()


@pytest.mark.unit
class TestSavedPlansAPI:
    """Tests for saved plans CRUD endpoints."""

    def test_get_plans_empty(self, client):
        response = client.get('/api/plans')
        assert response.status_code == 200
        data = response.get_json()
        assert data['status'] == 'success'
        assert isinstance(data['plans'], list)

    def test_save_plan(self, client):
        response = client.post('/api/plans', json={
            'route_id': 'test-route-1',
            'route_name': 'Morning Loop',
            'route_type': 'commute',
            'distance': 15.5,
            'duration': 45,
            'elevation': 120,
        })
        assert response.status_code == 201
        data = response.get_json()
        assert data['status'] == 'success'
        assert data['plan']['route_id'] == 'test-route-1'
        assert data['plan']['route_name'] == 'Morning Loop'
        assert 'id' in data['plan']
        assert 'created_at' in data['plan']

    def test_save_plan_requires_route_id(self, client):
        response = client.post('/api/plans', json={'route_name': 'No ID'})
        assert response.status_code == 400

    def test_save_and_delete_plan(self, client):
        create_resp = client.post('/api/plans', json={
            'route_id': 'delete-me',
            'route_name': 'Temp Plan',
        })
        plan_id = create_resp.get_json()['plan']['id']

        delete_resp = client.delete(f'/api/plans/{plan_id}')
        assert delete_resp.status_code == 200
        assert delete_resp.get_json()['status'] == 'success'

    def test_delete_nonexistent_plan(self, client):
        response = client.delete('/api/plans/nonexistent123')
        assert response.status_code == 404

    def test_save_plan_note_too_long(self, client):
        response = client.post('/api/plans', json={
            'route_id': 'test',
            'note': 'x' * 501,
        })
        assert response.status_code == 400

    @pytest.mark.parametrize('field,value', [
        ('distance', {'a': 1}),
        ('duration', '45'),
        ('elevation', -5),
        ('distance', True),
        ('distance', 1e12),
    ])
    def test_save_plan_rejects_non_numeric_fields(self, client, field, value):
        """#668: numeric plan fields were stored as any JSON."""
        response = client.post('/api/plans', json={'route_id': 'r', field: value})
        assert response.status_code == 400
        assert field in response.get_json()['message']


@pytest.mark.unit
class TestHourlyForecastAPI:
    """Tests for /api/weather/hourly endpoint."""

    def test_hourly_forecast_returns_expected_structure(self, client, mock_services):
        mock_services['weather'].fetcher.get_hourly_forecast.return_value = [
            {
                'timestamp': '2026-06-21T07:00',
                'temp_c': 20.0,
                'wind_speed_kph': 15.0,
                'wind_gust_kph': 20.0,
                'wind_direction_deg': 180,
                'precipitation_prob': 10,
            },
            {
                'timestamp': '2026-06-21T08:00',
                'temp_c': 22.0,
                'wind_speed_kph': 12.0,
                'wind_gust_kph': 16.0,
                'wind_direction_deg': 200,
                'precipitation_prob': 5,
            },
            {
                'timestamp': '2026-06-21T12:00',
                'temp_c': 28.0,
                'wind_speed_kph': 10.0,
                'wind_gust_kph': 14.0,
                'wind_direction_deg': 220,
                'precipitation_prob': 0,
            },
        ]

        response = client.get('/api/weather/hourly')
        assert response.status_code == 200
        data = response.get_json()
        assert data['status'] == 'success'
        assert len(data['hours']) == 3
        assert data['commute_hours']['morning'] == [7, 8]
        assert data['commute_hours']['evening'] == [16, 17, 18]

        h0 = data['hours'][0]
        assert h0['time'] == '07:00'
        assert h0['hour'] == 7
        assert h0['temp_f'] == 68
        assert h0['is_commute_hour'] is True

        h2 = data['hours'][2]
        assert h2['hour'] == 12
        assert h2['is_commute_hour'] is False

    def test_hourly_forecast_unavailable(self, client, mock_services):
        mock_services['weather'].fetcher.get_hourly_forecast.return_value = None
        response = client.get('/api/weather/hourly')
        assert response.status_code == 503

    def test_hourly_forecast_with_explicit_coords(self, client, mock_services):
        mock_services['weather'].fetcher.get_hourly_forecast.return_value = []
        response = client.get('/api/weather/hourly?lat=51.5&lon=-0.1')
        mock_services['weather'].fetcher.get_hourly_forecast.assert_called_once_with(
            51.5, -0.1, hours=12
        )


@pytest.mark.unit
class TestDeleteUserData:
    """Tests for GDPR-compliant data deletion endpoint."""

    @pytest.fixture
    def deletion_enabled(self, monkeypatch):
        monkeypatch.setenv('ALLOW_USER_DATA_DELETION', 'true')

    def test_delete_disabled_by_default(self, client, monkeypatch):
        monkeypatch.delenv('ALLOW_USER_DATA_DELETION', raising=False)
        response = client.delete('/api/user/data', json={'confirm': 'DELETE ALL MY DATA'})
        assert response.status_code == 403

    def test_delete_requires_confirmation(self, client, deletion_enabled):
        response = client.delete('/api/user/data', json={})
        assert response.status_code == 400
        data = response.get_json()
        assert 'confirm' in data['message'].lower()

    def test_delete_rejects_false_confirmation(self, client, deletion_enabled):
        response = client.delete('/api/user/data', json={'confirm': False})
        assert response.status_code == 400

    def test_delete_rejects_bare_true(self, client, deletion_enabled):
        response = client.delete('/api/user/data', json={'confirm': True})
        assert response.status_code == 400

    def test_delete_succeeds_with_confirmation(self, client, tmp_path, monkeypatch, deletion_enabled):
        from pathlib import Path
        from src.json_storage import JSONStorage
        from launch import app
        test_storage = JSONStorage(str(tmp_path))
        test_storage.write('test_data.json', {'key': 'value'})
        monkeypatch.setattr(app.container, 'storage', test_storage)

        fake_creds = tmp_path / 'credentials.json'
        fake_creds.write_text('{}')
        monkeypatch.setattr(app.container, 'credentials_path', fake_creds)

        # Regression guard: every path this endpoint unlinks must be derived
        # from the (mocked) container, never hardcoded — otherwise this test
        # deletes the real Strava cache/credentials on disk. See incident
        # where this silently wiped data/cache/activities.json for real.
        real_cache = Path('data/cache/activities.json')
        real_cache_existed_before = real_cache.exists()
        real_creds = Path('config/credentials.json')
        real_creds_existed_before = real_creds.exists()

        response = client.delete('/api/user/data', json={'confirm': 'DELETE ALL MY DATA'})
        assert response.status_code == 200
        data = response.get_json()
        assert data['status'] == 'success'
        assert isinstance(data['deleted'], list)

        assert real_cache.exists() == real_cache_existed_before
        assert real_creds.exists() == real_creds_existed_before
        assert not fake_creds.exists()

    def test_delete_no_body_returns_400(self, client, deletion_enabled):
        response = client.delete('/api/user/data')
        assert response.status_code == 400


@pytest.mark.unit
class TestSettingsAPI:
    """Tests for user settings CRUD endpoints."""

    @pytest.fixture(autouse=True)
    def reset_settings(self, client):
        client.delete('/api/settings')
        yield

    def test_get_settings_returns_defaults(self, client):
        response = client.get('/api/settings')
        assert response.status_code == 200
        data = response.get_json()
        assert data['status'] == 'success'
        assert data['settings']['unit_system'] == 'imperial'
        assert data['settings']['show_elevation'] is True

    def test_put_settings_partial_update(self, client):
        response = client.put('/api/settings', json={
            'unit_system': 'metric',
            'show_elevation': False,
        })
        assert response.status_code == 200
        data = response.get_json()
        assert data['settings']['unit_system'] == 'metric'
        assert data['settings']['show_elevation'] is False
        assert data['settings']['default_view'] == 'home'

    def test_put_settings_ignores_unknown_keys(self, client):
        response = client.put('/api/settings', json={
            'unit_system': 'metric',
            'evil_key': 'hacked',
        })
        assert response.status_code == 200
        assert 'evil_key' not in response.get_json()['settings']

    def test_put_settings_validates_types(self, client):
        client.delete('/api/settings')
        response = client.put('/api/settings', json={'show_elevation': 'not-a-bool'})
        assert response.status_code == 200
        assert response.get_json()['settings']['show_elevation'] is True

    def test_delete_settings_resets(self, client):
        client.put('/api/settings', json={'unit_system': 'metric'})
        response = client.delete('/api/settings')
        assert response.status_code == 200
        assert response.get_json()['settings']['unit_system'] == 'imperial'

    def test_put_settings_empty_body_noop(self, client):
        response = client.put('/api/settings', data='not json', content_type='text/plain')
        assert response.status_code == 200
        assert response.get_json()['settings']['unit_system'] == 'imperial'


@pytest.mark.unit
class TestGracefulDegradation:
    """Test that endpoints return 503 when their service is unavailable."""

    def _set_null_service(self, client, attr):
        """Set a service to None on the app container and keep _initialised=True."""
        container = client.application.container
        setattr(container, attr, None)
        container._initialised = True

    def test_status_reports_service_health(self, client, mock_services):
        response = client.get('/api/status')
        assert response.status_code == 200
        data = response.get_json()
        assert 'services' in data
        for svc in ('analysis', 'commute', 'weather', 'planner', 'route_library', 'trainerroad'):
            assert svc in data['services']
            assert data['services'][svc] in ('available', 'unavailable')

    def test_status_reports_available_services(self, client, mock_services):
        response = client.get('/api/status')
        data = response.get_json()
        assert data['services']['analysis'] == 'available'
        assert data['services']['weather'] == 'available'
        assert data['services']['commute'] == 'available'

    def test_weather_503_when_service_unavailable(self, client, mock_services):
        self._set_null_service(client, 'weather_service')
        response = client.get('/api/weather?lat=40.7&lon=-74.0')
        assert response.status_code == 503
        data = response.get_json()
        assert data['status'] == 'error'
        assert 'Weather' in data['message']

    def test_recommendation_503_when_service_unavailable(self, client, mock_services):
        self._set_null_service(client, 'commute_service')
        response = client.get('/api/recommendation')
        assert response.status_code == 503
        data = response.get_json()
        assert data['status'] == 'error'
        assert 'Commute' in data['message']

    def test_routes_503_when_service_unavailable(self, client, mock_services):
        self._set_null_service(client, 'route_library_service')
        response = client.get('/api/routes')
        assert response.status_code == 503
        data = response.get_json()
        assert data['status'] == 'error'
        assert 'Route Library' in data['message']

    def test_trainerroad_503_when_service_unavailable(self, client, mock_services):
        self._set_null_service(client, 'trainerroad_service')
        response = client.get('/api/trainerroad/status')
        assert response.status_code == 503
        data = response.get_json()
        assert data['status'] == 'error'
        assert 'TrainerRoad' in data['message']

    def test_status_without_analysis_service(self, client, mock_services):
        """Status reads the repository (#686), so it still answers and just
        reports the analysis service as unavailable."""
        self._set_null_service(client, 'analysis_service')
        response = client.get('/api/status')
        assert response.status_code == 200
        assert response.get_json()['services']['analysis'] == 'unavailable'


@pytest.mark.integration
class TestLaunchInitialization:
    """Light integration coverage for service initialization."""

    def test_initialize_services_uses_existing_flag(self):
        """Test container.initialise() is idempotent when already initialized."""
        from launch import app
        container = app.container
        container._initialised = True
        container.initialise()  # should not re-run init
        assert container._initialised is True

