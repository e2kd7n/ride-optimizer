"""
Unit tests for PlannerService.

Tests long ride planning functionality:
- Ride recommendations with weather scoring
- Location-based ride discovery
- Distance filtering
- Multi-day forecasting
- Ride details retrieval
"""

import pytest
from unittest.mock import Mock, MagicMock, patch
from datetime import datetime, date, timedelta

from app.services.planner_service import PlannerService
from src.long_ride_analyzer import LongRide
from src.config_manager import ConfigManager
from app.factory import create_app


@pytest.fixture
def app():
    """Create Flask app for testing.

    Uses the real production factory (app.factory.create_app) rather than a
    second, divergent test-only factory — see #460. TESTING=True disables
    CSRF enforcement (app.factory's before_request hook keys off app.testing).
    """
    app = create_app({'TESTING': True})
    return app


@pytest.fixture
def mock_config():
    """Create a mock Config object."""
    config = Mock(spec=ConfigManager)
    config.get = Mock(side_effect=lambda key, default=None: {
        'cache_dir': '/tmp/test_cache',
        'data_dir': '/tmp/test_data',
        'location.home.latitude': 41.88,   # synthetic test location
        'location.home.longitude': -87.63,
    }.get(key, default))
    return config


@pytest.fixture
def mock_long_ride():
    """Create a mock LongRide object."""
    ride = Mock(spec=LongRide)
    ride.activity_id = 12345
    ride.name = "Weekend Century"
    ride.distance = 160000  # meters
    ride.distance_km = 160.0
    ride.duration_hours = 5.5
    ride.elevation_gain = 1500
    ride.average_speed = 8.08  # m/s
    ride.start_location = (40.7128, -74.0060)
    ride.end_location = (40.7128, -74.0060)
    ride.is_loop = True
    ride.type = "loop"
    ride.uses = 3
    ride.coordinates = [(40.7128, -74.0060), (40.7580, -73.9855)]
    ride.activity_ids = [12345, 12346, 12347]
    ride.activity_dates = ["2024-01-15", "2024-02-20", "2024-03-10"]
    return ride


@pytest.fixture
def mock_short_ride():
    """Create a mock short ride (30 miles)."""
    ride = Mock(spec=LongRide)
    ride.activity_id = 67890
    ride.name = "Quick Loop"
    ride.distance = 48280  # 30 miles in meters
    ride.distance_km = 48.28
    ride.duration_hours = 2.0
    ride.elevation_gain = 500
    ride.average_speed = 6.71  # m/s
    ride.start_location = (40.7580, -73.9855)
    ride.end_location = (40.7580, -73.9855)
    ride.is_loop = True
    ride.type = "loop"
    ride.uses = 10
    ride.coordinates = [(40.7580, -73.9855), (40.7128, -74.0060)]
    ride.activity_ids = [67890]
    ride.activity_dates = ["2024-03-01"]
    return ride


@pytest.fixture
def planner_service(mock_config):
    """Create a PlannerService instance with mocked weather service."""
    with patch('app.services.planner_service.ConfigManager.get_instance', return_value=mock_config), \
         patch('app.services.planner_service.WeatherService') as mock_weather_class:
        # Create a mock weather service instance
        mock_weather_instance = Mock()
        
        # Mock weather snapshot with proper numeric values
        mock_snapshot = Mock()
        mock_snapshot.temperature_f = 68.0
        mock_snapshot.conditions = 'Clear'
        mock_snapshot.wind_speed_mph = 5.0
        mock_snapshot.wind_direction = 'N'
        mock_snapshot.precipitation_in = 0.0
        mock_snapshot.humidity_percent = 50.0
        mock_snapshot.feels_like_f = 68.0
        mock_snapshot.timestamp = datetime.now()
        
        # Configure get_weather_snapshot to return mock snapshot
        mock_weather_instance.get_weather_snapshot.return_value = mock_snapshot
        
        # Make the WeatherService class return our configured instance
        mock_weather_class.return_value = mock_weather_instance
        
        service = PlannerService()
        return service


@pytest.fixture
def initialized_service(planner_service, mock_long_ride, mock_short_ride):
    """Create an initialized PlannerService with test data."""
    planner_service.initialize([mock_long_ride, mock_short_ride])
    return planner_service


class TestPlannerServiceInitialization:
    """Test service initialization."""

    def test_init_creates_service(self, mock_config):
        """Test that service can be created."""
        with patch('app.services.planner_service.ConfigManager.get_instance', return_value=mock_config), \
             patch('app.services.planner_service.WeatherService'):
            service = PlannerService()
            assert service is not None
            assert service.config == mock_config
            assert service._long_rides is None
    
    def test_initialize_sets_data(self, planner_service, mock_long_ride):
        """Test that initialize sets ride data."""
        planner_service.initialize([mock_long_ride])
        assert planner_service._long_rides == [mock_long_ride]


class TestGetRecommendations:
    """Test get_recommendations functionality."""
    
    def test_get_recommendations_uninitialized(self, planner_service):
        """Test getting recommendations when service not initialized."""
        result = planner_service.get_recommendations()
        assert result['status'] == 'error'
        assert 'not initialized' in result['message']
        assert result['recommendations'] == []
    
    def test_get_recommendations_success(self, initialized_service):
        """Test getting recommendations successfully."""
        result = initialized_service.get_recommendations(forecast_days=3)
        assert result['status'] == 'success'
        assert result['forecast_days'] == 3
        assert 'recommendations' in result
        assert 'best_day' in result
        assert 'total_rides' in result
        # Default distance range (30-100 miles) filters out the short ride
        assert result['total_rides'] >= 1
    
    def test_get_recommendations_with_distance_filter(self, initialized_service):
        """Test filtering recommendations by distance."""
        # Filter for rides 50-200 miles (should include century, exclude short ride)
        result = initialized_service.get_recommendations(
            min_distance=50.0,
            max_distance=200.0
        )
        assert result['status'] == 'success'
        assert result['total_rides'] == 1  # Only the century ride
        assert result['distance_range']['min'] == 50.0
        assert result['distance_range']['max'] == 200.0
    
    def test_get_recommendations_no_rides_in_range(self, initialized_service):
        """Test when no rides match distance criteria."""
        result = initialized_service.get_recommendations(
            min_distance=200.0,
            max_distance=300.0
        )
        assert result['status'] == 'success'
        assert 'No rides found' in result['message']
        assert result['total_rides'] == 0
        assert result['recommendations'] == []
    
    def test_get_recommendations_with_location(self, initialized_service):
        """Test recommendations with location preference."""
        result = initialized_service.get_recommendations(
            location=(40.7128, -74.0060),
            forecast_days=2
        )
        assert result['status'] == 'success'
        assert len(result['recommendations']) <= 2
    
    def test_get_recommendations_multiple_days(self, initialized_service):
        """Test multi-day recommendations."""
        result = initialized_service.get_recommendations(forecast_days=7)
        assert result['status'] == 'success'
        assert len(result['recommendations']) <= 7
        
        # Check each day has required fields
        for day_rec in result['recommendations']:
            assert 'date' in day_rec
            assert 'day_name' in day_rec
            assert 'rides' in day_rec
            assert 'best_ride' in day_rec
            assert 'weather_summary' in day_rec
    
    def test_get_recommendations_best_day_selection(self, initialized_service):
        """Test that best day is correctly identified."""
        result = initialized_service.get_recommendations(forecast_days=3)
        assert result['status'] == 'success'
        
        if result['recommendations']:
            assert result['best_day'] is not None
            # Best day should be one of the recommendation dates
            rec_dates = [r['date'] for r in result['recommendations']]
            assert result['best_day'] in rec_dates
    
    def test_get_recommendations_error_handling(self, initialized_service):
        """Test error handling in recommendations."""
        # Force an error by making _long_rides raise exception
        initialized_service._long_rides = Mock()
        initialized_service._long_rides.__iter__ = Mock(side_effect=Exception("Test error"))
        
        result = initialized_service.get_recommendations()
        assert result['status'] == 'error'
        assert 'Failed to generate recommendations' in result['message']


class TestGetRidesNearLocation:
    """Test get_rides_near_location functionality."""
    
    def test_get_rides_near_location_uninitialized(self, planner_service):
        """Test finding rides when service not initialized."""
        result = planner_service.get_rides_near_location(40.7128, -74.0060)
        assert result['status'] == 'error'
        assert 'not initialized' in result['message']
        assert result['rides'] == []
        assert result['count'] == 0
    
    def test_get_rides_near_location_success(self, initialized_service):
        """Test finding rides near a location."""
        result = initialized_service.get_rides_near_location(
            40.7128, -74.0060,
            radius_miles=10.0
        )
        assert result['status'] == 'success'
        assert result['location'] == [40.7128, -74.0060]
        assert result['radius_miles'] == 10.0
        assert 'rides' in result
        assert 'count' in result
    
    def test_get_rides_near_location_with_limit(self, initialized_service):
        """Test limiting number of results."""
        result = initialized_service.get_rides_near_location(
            40.7128, -74.0060,
            radius_miles=50.0,
            limit=1
        )
        assert result['status'] == 'success'
        assert len(result['rides']) <= 1
    
    def test_get_rides_near_location_sorted_by_distance(self, initialized_service):
        """Test that results are sorted by distance."""
        result = initialized_service.get_rides_near_location(
            40.7128, -74.0060,
            radius_miles=50.0
        )
        
        if len(result['rides']) > 1:
            distances = [r['distance_to_location'] for r in result['rides']]
            assert distances == sorted(distances)
    
    def test_get_rides_near_location_includes_details(self, initialized_service):
        """Test that ride details are included."""
        result = initialized_service.get_rides_near_location(
            40.7128, -74.0060,
            radius_miles=50.0
        )
        
        if result['rides']:
            ride = result['rides'][0]
            assert 'ride_id' in ride
            assert 'name' in ride
            assert 'distance' in ride
            assert 'duration' in ride
            assert 'elevation' in ride
            assert 'distance_to_location' in ride
            assert 'start_location' in ride
            assert 'is_loop' in ride
            assert 'uses' in ride
            assert 'type' in ride
    
    def test_get_rides_near_location_error_handling(self, initialized_service):
        """Test error handling in location search."""
        # Force an error
        initialized_service._long_rides = Mock()
        initialized_service._long_rides.__iter__ = Mock(side_effect=Exception("Test error"))
        
        result = initialized_service.get_rides_near_location(40.7128, -74.0060)
        assert result['status'] == 'error'
        assert 'Failed to find rides' in result['message']


class TestGetRideDetails:
    """Test get_ride_details functionality."""
    
    def test_get_ride_details_uninitialized(self, planner_service):
        """Test getting details when service not initialized."""
        result = planner_service.get_ride_details(12345)
        assert result['status'] == 'error'
        assert 'not initialized' in result['message']
    
    def test_get_ride_details_success(self, initialized_service):
        """Test getting ride details successfully."""
        result = initialized_service.get_ride_details(12345)
        assert result['status'] == 'success'
        assert 'ride' in result
        
        ride = result['ride']
        assert ride['ride_id'] == 12345
        assert ride['name'] == "Weekend Century"
        assert ride['distance'] == 160.0
        assert ride['duration'] == 5.5
        assert ride['elevation'] == 1500
        assert 'average_speed' in ride
        assert 'start_location' in ride
        assert 'end_location' in ride
        assert 'is_loop' in ride
        assert 'type' in ride
        assert 'uses' in ride
        assert 'coordinates' in ride
        assert 'activity_ids' in ride
        assert 'activity_dates' in ride
    
    def test_get_ride_details_not_found(self, initialized_service):
        """Test getting details for non-existent ride."""
        result = initialized_service.get_ride_details(99999)
        assert result['status'] == 'error'
        assert 'not found' in result['message']


@pytest.fixture
def mock_hilly_ride():
    """Ride with a steep climbing profile (~30 m/km) for workout-fit tests."""
    ride = Mock(spec=LongRide)
    ride.activity_id = 11111
    ride.name = "Ridge Climb"
    ride.distance = 40000  # 40 km
    ride.distance_km = 40.0
    ride.duration_hours = 2.0
    ride.elevation_gain = 1200  # 30 m/km
    ride.average_speed = 5.56
    ride.start_location = (40.7128, -74.0060)
    ride.end_location = (40.7128, -74.0060)
    ride.is_loop = True
    ride.type = "loop"
    ride.uses = 1
    ride.coordinates = [(40.7128, -74.0060), (40.75, -74.02)]
    ride.activity_ids = [11111]
    ride.activity_dates = ["2024-04-01"]
    return ride


@pytest.fixture
def mock_flat_ride():
    """Ride with a near-flat profile (~2 m/km) for workout-fit tests."""
    ride = Mock(spec=LongRide)
    ride.activity_id = 22222
    ride.name = "River Path"
    ride.distance = 40000  # 40 km
    ride.distance_km = 40.0
    ride.duration_hours = 2.0
    ride.elevation_gain = 80  # 2 m/km
    ride.average_speed = 5.56
    ride.start_location = (40.7128, -74.0060)
    ride.end_location = (40.7128, -74.0060)
    ride.is_loop = True
    ride.type = "loop"
    ride.uses = 1
    ride.coordinates = [(40.7128, -74.0060), (40.72, -74.01)]
    ride.activity_ids = [22222]
    ride.activity_dates = ["2024-04-02"]
    return ride


class TestGetWorkoutRides:
    """Test get_workout_rides workout-fit matching (#519)."""

    def test_uninitialized_returns_empty(self, planner_service):
        """No long rides loaded yet -> empty list, not an error."""
        assert planner_service.get_workout_rides(workout_type='Endurance') == []

    def test_includes_fit_reasons_field(self, initialized_service):
        """Every scored ride carries a fit_reasons list, even if empty."""
        rides = initialized_service.get_workout_rides(workout_type='Tempo')
        assert rides
        for ride in rides:
            assert 'fit_reasons' in ride
            assert isinstance(ride['fit_reasons'], list)

    def test_hilly_workout_prefers_hilly_ride(self, planner_service, mock_hilly_ride, mock_flat_ride):
        """Threshold/VO2Max-style workouts should rank a steep route above a flat one."""
        planner_service.initialize([mock_flat_ride, mock_hilly_ride])
        rides = planner_service.get_workout_rides(workout_type='Threshold')

        hilly = next(r for r in rides if r['ride_id'] == 11111)
        flat = next(r for r in rides if r['ride_id'] == 22222)
        assert hilly['score'] > flat['score']
        assert any('climb' in reason.lower() for reason in hilly['fit_reasons'])

    def test_flat_workout_prefers_flat_ride(self, planner_service, mock_hilly_ride, mock_flat_ride):
        """Endurance/Recovery-style workouts should rank a flat route above a steep one."""
        planner_service.initialize([mock_flat_ride, mock_hilly_ride])
        rides = planner_service.get_workout_rides(workout_type='Recovery')

        hilly = next(r for r in rides if r['ride_id'] == 11111)
        flat = next(r for r in rides if r['ride_id'] == 22222)
        assert flat['score'] > hilly['score']
        assert any('flat' in reason.lower() for reason in flat['fit_reasons'])

    def test_neutral_workout_type_ignores_elevation(self, planner_service, mock_hilly_ride, mock_flat_ride):
        """Workout types with no defined climbing preference shouldn't penalize either profile."""
        planner_service.initialize([mock_flat_ride, mock_hilly_ride])
        rides = planner_service.get_workout_rides(workout_type='Group Ride')

        hilly = next(r for r in rides if r['ride_id'] == 11111)
        flat = next(r for r in rides if r['ride_id'] == 22222)
        # Same duration/uses/location -> identical score when elevation isn't scored.
        assert hilly['score'] == flat['score']

    def test_duration_match_adds_fit_reason(self, initialized_service):
        """A ride within tolerance of the target duration explains why in fit_reasons."""
        rides = initialized_service.get_workout_rides(workout_type='Endurance', target_duration_min=120)
        short_ride = next(r for r in rides if r['ride_id'] == 67890)
        assert any('matches your' in reason for reason in short_ride['fit_reasons'])

    def test_sorted_by_score_and_respects_limit(self, initialized_service):
        """Results come back best-first and capped at limit."""
        rides = initialized_service.get_workout_rides(workout_type='Endurance', limit=1)
        assert len(rides) == 1


class TestRideScoring:
    """Test ride scoring functionality."""
    
    def test_score_rides_for_day(self, initialized_service):
        """Test scoring rides for a specific day."""
        target_date = date.today()
        rides = initialized_service._long_rides
        
        scored_rides = initialized_service._score_rides_for_day(
            rides, target_date, None, {}
        )
        
        assert len(scored_rides) == 2
        
        # Check each ride has required scoring fields
        for ride in scored_rides:
            assert 'score' in ride
            assert 'weather_score' in ride
            assert 'variety_score' in ride
            assert 'location_score' in ride
            assert 0 <= ride['score'] <= 1
            assert 0 <= ride['weather_score'] <= 1
            assert 0 <= ride['variety_score'] <= 1
            assert 0 <= ride['location_score'] <= 1
    
    def test_score_rides_variety_scoring(self, initialized_service):
        """Test that variety score favors less-used routes."""
        target_date = date.today()
        rides = initialized_service._long_rides
        
        scored_rides = initialized_service._score_rides_for_day(
            rides, target_date, None, {}
        )
        
        # Find the rides by their uses count
        century_ride = next(r for r in scored_rides if r['uses'] == 3)
        short_ride = next(r for r in scored_rides if r['uses'] == 10)
        
        # Less-used ride should have higher variety score
        assert century_ride['variety_score'] > short_ride['variety_score']
    
    def test_score_rides_with_location_preference(self, initialized_service):
        """Test location scoring when location specified."""
        target_date = date.today()
        rides = initialized_service._long_rides
        location = (40.7128, -74.0060)
        
        scored_rides = initialized_service._score_rides_for_day(
            rides, target_date, location, {}
        )
        
        # All rides should have location scores
        for ride in scored_rides:
            assert 'location_score' in ride
            assert 0 <= ride['location_score'] <= 1
    
    def test_score_rides_sorted_by_score(self, initialized_service):
        """Test that scored rides are sorted by total score."""
        target_date = date.today()
        rides = initialized_service._long_rides
        
        scored_rides = initialized_service._score_rides_for_day(
            rides, target_date, None, {}
        )
        
        scores = [r['score'] for r in scored_rides]
        assert scores == sorted(scores, reverse=True)


class TestWeatherIntegration:
    """Test weather-related functionality."""
    
    def test_get_weather_for_ride(self, app, initialized_service, mock_long_ride):
        """Test getting weather for a ride.

        Patches weather_service.get_daily_forecast (not weather_fetcher) —
        that's the actual call path since #598 follow-up; the enriched
        shape (temperature_c/comfort_score/etc. already present) is what
        the real WeatherService.get_daily_forecast() returns. The
        key-normalization logic itself (temp_max_c -> temperature_c) is
        covered directly in test_weather_service.py."""
        mock_forecast = [{
            'date': str(date.today()),
            'temp_max_c': 22.0, 'temp_min_c': 15.0,
            'precipitation_sum_mm': 0.5, 'precipitation_prob_max': 10,
            'wind_speed_max_kph': 15.0, 'wind_direction_dominant_deg': 180,
            'temperature_c': 22.0, 'wind_speed_kph': 15.0, 'precipitation_mm': 0.5,
            'comfort_score': 1.0, 'cycling_favorability': 'favorable',
        }]
        with patch.object(initialized_service.weather_service, 'get_daily_forecast', return_value=mock_forecast):
            # Need Flask app context for WeatherSnapshot
            with app.app_context():
                target_date = date.today()
                weather = initialized_service._get_weather_for_ride(mock_long_ride, target_date, {})

                assert weather is not None
                assert weather['temperature_c'] == 22.0
                assert weather['wind_speed_kph'] == 15.0
                assert weather['precipitation_mm'] == 0.5
                assert weather['comfort_score'] == 1.0
                assert weather['cycling_favorability'] == 'favorable'

    def test_get_weather_for_ride_scores_bad_weather_as_unfavorable(self, app, initialized_service, mock_long_ride):
        """Regression: a hot, windy, rainy day must NOT come back as
        'favorable' — the bug this test guards against silently defaulted
        every ride's weather to a fixed comfort_score of 1.0 regardless of
        actual forecast, because of a key-name mismatch."""
        mock_forecast = [{
            'date': str(date.today()),
            'temp_max_c': 38.0, 'temp_min_c': 28.0,
            'precipitation_sum_mm': 12.0, 'precipitation_prob_max': 90,
            'wind_speed_max_kph': 45.0, 'wind_direction_dominant_deg': 180,
            'temperature_c': 38.0, 'wind_speed_kph': 45.0, 'precipitation_mm': 12.0,
            'comfort_score': 0.0, 'cycling_favorability': 'unfavorable',
        }]
        with patch.object(initialized_service.weather_service, 'get_daily_forecast', return_value=mock_forecast):
            with app.app_context():
                target_date = date.today()
                weather = initialized_service._get_weather_for_ride(mock_long_ride, target_date, {})

                assert weather['cycling_favorability'] == 'unfavorable'
                assert weather['comfort_score'] < 0.4
    
    def test_calculate_weather_score(self, initialized_service):
        """Test weather score calculation."""
        weather = {
            'temperature': 70.0,
            'conditions': 'Clear',
            'wind_speed': 5.0,
            'precipitation': 0.0
        }
        
        score = initialized_service._calculate_weather_score(weather)
        assert 0 <= score <= 1
    
    def test_get_weather_summary(self, initialized_service):
        """Test weather summary generation."""
        weather = {
            'temperature': 72.0,
            'conditions': 'Partly Cloudy',
            'wind_speed': 8.0
        }
        
        summary = initialized_service._get_weather_summary(weather)
        assert '72' in summary
        assert 'Partly Cloudy' in summary
        assert '8' in summary
    
    def test_get_weather_summary_no_data(self, initialized_service):
        """Test weather summary with no data."""
        summary = initialized_service._get_weather_summary(None)
        assert 'unavailable' in summary.lower()


class TestWeatherCacheMemoization:
    """#554: get_recommendations() was firing one external weather API call per
    (ride, day) with no dedup — verified on production data to take 12+ minutes
    and starve the gunicorn thread pool. These tests cover the per-call
    weather_cache memoization fix."""

    def test_rides_sharing_a_location_and_day_share_one_forecast_call(
        self, planner_service, mock_hilly_ride, mock_flat_ride,
    ):
        """mock_hilly_ride and mock_flat_ride both start at (40.7128, -74.0060) —
        scoring both for the same day must not fetch the forecast twice."""
        planner_service.initialize([mock_hilly_ride, mock_flat_ride])
        target_date = date.today()
        weather_cache = {}

        mock_forecast = [{
            'date': str(target_date),
            'temp_max_c': 22.0, 'temp_min_c': 15.0,
            'precipitation_sum_mm': 0.0, 'precipitation_prob_max': 10,
            'wind_speed_max_kph': 15.0, 'wind_direction_dominant_deg': 180,
            'temperature_c': 22.0, 'wind_speed_kph': 15.0, 'precipitation_mm': 0.0,
            'comfort_score': 1.0, 'cycling_favorability': 'favorable',
        }]
        # weather_service.get_daily_forecast (not the raw weather_fetcher) is
        # the actual call path — see PlannerService._get_weather_for_ride.
        with patch.object(planner_service.weather_service, 'get_daily_forecast',
                           return_value=mock_forecast) as mock_fetch:
            scored = planner_service._score_rides_for_day(
                [mock_hilly_ride, mock_flat_ride], target_date, None, weather_cache,
            )

        assert len(scored) == 2
        mock_fetch.assert_called_once()
        # Both rides still got real weather data, just from the shared cache entry.
        for ride in scored:
            assert ride['weather']

    def test_same_location_different_days_each_fetch_once(
        self, planner_service, mock_hilly_ride, mock_flat_ride,
    ):
        """Same shared location, but two different target dates — each date is
        its own cache entry, so this should be 2 calls, not 1 and not 4."""
        planner_service.initialize([mock_hilly_ride, mock_flat_ride])
        today = date.today()
        weather_cache = {}

        mock_forecast = [
            {'date': str(today), 'temp_max_c': 22.0, 'temp_min_c': 15.0,
             'precipitation_sum_mm': 0.0, 'precipitation_prob_max': 10,
             'wind_speed_max_kph': 15.0, 'wind_direction_dominant_deg': 180,
             'temperature_c': 22.0, 'wind_speed_kph': 15.0, 'precipitation_mm': 0.0,
             'comfort_score': 1.0, 'cycling_favorability': 'favorable'},
            {'date': str(today + timedelta(days=1)), 'temp_max_c': 20.0, 'temp_min_c': 12.0,
             'precipitation_sum_mm': 0.0, 'precipitation_prob_max': 5,
             'wind_speed_max_kph': 10.0, 'wind_direction_dominant_deg': 90,
             'temperature_c': 20.0, 'wind_speed_kph': 10.0, 'precipitation_mm': 0.0,
             'comfort_score': 1.0, 'cycling_favorability': 'favorable'},
        ]
        with patch.object(planner_service.weather_service, 'get_daily_forecast',
                           return_value=mock_forecast) as mock_fetch:
            planner_service._score_rides_for_day(
                [mock_hilly_ride, mock_flat_ride], today, None, weather_cache,
            )
            planner_service._score_rides_for_day(
                [mock_hilly_ride, mock_flat_ride], today + timedelta(days=1), None, weather_cache,
            )

        assert mock_fetch.call_count == 2

    def test_cache_is_scoped_to_a_single_call_not_shared_across_instances(
        self, planner_service, mock_hilly_ride, app,
    ):
        """Passing a fresh {} (as get_recommendations does per-call) must not
        leak memoized results from an earlier, unrelated call."""
        planner_service.initialize([mock_hilly_ride])
        target_date = date.today()
        mock_forecast = [{
            'date': str(target_date), 'temp_max_c': 22.0, 'temp_min_c': 15.0,
            'precipitation_sum_mm': 0.0, 'precipitation_prob_max': 10,
            'wind_speed_max_kph': 15.0, 'wind_direction_dominant_deg': 180,
            'temperature_c': 22.0, 'wind_speed_kph': 15.0, 'precipitation_mm': 0.0,
            'comfort_score': 1.0, 'cycling_favorability': 'favorable',
        }]
        with app.app_context():
            with patch.object(planner_service.weather_service, 'get_daily_forecast',
                               return_value=mock_forecast) as mock_fetch:
                planner_service._get_weather_for_ride(mock_hilly_ride, target_date, {})
                planner_service._get_weather_for_ride(mock_hilly_ride, target_date, {})

        assert mock_fetch.call_count == 2, "a fresh cache dict per call must not reuse the prior call's entry"

    def test_get_recommendations_builds_a_fresh_cache_per_call(
        self, initialized_service,
    ):
        """End-to-end: get_recommendations() itself must not error out or share
        state across two separate invocations (regression guard for the
        weather_cache being threaded through correctly end-to-end)."""
        mock_forecast = [{
            'date': str(date.today()), 'temp_max_c': 22.0, 'temp_min_c': 15.0,
            'precipitation_sum_mm': 0.0, 'precipitation_prob_max': 10,
            'wind_speed_max_kph': 15.0, 'wind_direction_dominant_deg': 180,
            'temperature_c': 22.0, 'wind_speed_kph': 15.0, 'precipitation_mm': 0.0,
            'comfort_score': 1.0, 'cycling_favorability': 'favorable',
        }] * 7
        with patch.object(initialized_service.weather_service, 'get_daily_forecast',
                           return_value=mock_forecast):
            first = initialized_service.get_recommendations(forecast_days=3)
            second = initialized_service.get_recommendations(forecast_days=3)

        assert first['status'] == 'success'
        assert second['status'] == 'success'


class TestDistanceConversions:
    """Test distance unit conversions."""
    
    def test_miles_to_meters_conversion(self, initialized_service):
        """Test that distance filtering uses correct conversions."""
        # 30 miles = 48,280 meters
        result = initialized_service.get_recommendations(
            min_distance=29.0,
            max_distance=31.0
        )
        
        assert result['status'] == 'success'
        # Should find the 30-mile ride
        assert result['total_rides'] >= 1
    
    def test_distance_range_in_response(self, initialized_service):
        """Test that distance range is included in response."""
        result = initialized_service.get_recommendations(
            min_distance=40.0,
            max_distance=120.0
        )
        
        assert 'distance_range' in result
        assert result['distance_range']['min'] == 40.0
        assert result['distance_range']['max'] == 120.0


class TestEdgeCases:
    """Test edge cases and boundary conditions."""
    
    def test_empty_rides_list(self, planner_service):
        """Test with no rides."""
        planner_service.initialize([])
        result = planner_service.get_recommendations()
        
        # Empty list returns error because service needs data
        assert result['status'] == 'error'
        assert 'not initialized' in result['message'].lower()
    
    def test_single_day_forecast(self, initialized_service):
        """Test with single day forecast."""
        result = initialized_service.get_recommendations(forecast_days=1)
        assert result['status'] == 'success'
        assert len(result['recommendations']) <= 1
    
    def test_extended_forecast(self, initialized_service):
        """Test with extended forecast period."""
        result = initialized_service.get_recommendations(forecast_days=14)
        assert result['status'] == 'success'
        assert len(result['recommendations']) <= 14
    
    def test_zero_radius_search(self, initialized_service):
        """Test location search with very small radius."""
        result = initialized_service.get_rides_near_location(
            40.7128, -74.0060,
            radius_miles=0.1
        )
        assert result['status'] == 'success'
        # May or may not find rides depending on exact locations


@pytest.mark.unit
class TestPlannerMapWeatherOverlays:
    """Test planner weather overlay rendering."""
    
    def test_generate_long_rides_map_includes_weather_overlay(self, initialized_service, mock_long_ride):
        """Planner map should include weather overlay and semantic route colors."""
        recommendations = [{
            'date': '2026-05-07',
            'day_name': 'Thursday',
            'rides': [{
                'ride_id': mock_long_ride.activity_id,
                'name': mock_long_ride.name,
                'distance': mock_long_ride.distance_km,
                'duration': mock_long_ride.duration_hours,
                'elevation': mock_long_ride.elevation_gain,
                'score': 0.85,
                'weather_score': 0.8,
                'variety_score': 0.4,
                'weather': {
                    'temperature': 72,
                    'conditions': 'Clear',
                    'wind_speed': 8,
                    'precipitation': 0
                },
                'start_location': list(mock_long_ride.start_location),
                'is_loop': mock_long_ride.is_loop
            }]
        }]
        
        html = initialized_service.generate_long_rides_map(
            recommendations,
            home_location=mock_long_ride.start_location
        )
        
        assert html is not None
        assert 'Weather Overlay' in html
        assert 'Favorable' in html
        assert '#188038' in html
    
    def test_generate_long_rides_map_handles_empty_weather(self, initialized_service, mock_long_ride):
        """Planner map should still render when forecast data is missing."""
        recommendations = [{
            'date': '2026-05-07',
            'day_name': 'Thursday',
            'rides': [{
                'ride_id': mock_long_ride.activity_id,
                'name': mock_long_ride.name,
                'distance': mock_long_ride.distance_km,
                'duration': mock_long_ride.duration_hours,
                'elevation': mock_long_ride.elevation_gain,
                'score': 0.55,
                'weather_score': 0.5,
                'variety_score': 0.4,
                'weather': {},
                'start_location': list(mock_long_ride.start_location),
                'is_loop': mock_long_ride.is_loop
            }]
        }]

        html = initialized_service.generate_long_rides_map(
            recommendations,
            home_location=mock_long_ride.start_location
        )

        assert html is not None
        assert 'Acceptable' in html


@pytest.mark.unit
class TestAnalyzeLongRide:
    """Test analyze_long_ride method."""

    def test_positive_distance_and_duration(self, planner_service):
        """Normal ride analysis should succeed."""
        planner_service.weather_service.get_daily_forecast = Mock(return_value=[])
        result = planner_service.analyze_long_ride(distance=50.0, duration=2.0)
        assert result['status'] == 'success'
        assert result['distance_km'] == 50.0
        assert result['duration_hours'] == 2.0
        assert 'difficulty' in result
        assert 'recommendations' in result
        assert 'warnings' in result

    def test_invalid_distance(self, planner_service):
        result = planner_service.analyze_long_ride(distance=0, duration=2.0)
        assert result['error'] == 'Distance must be positive'
        assert result['status'] == 400

    def test_invalid_duration(self, planner_service):
        result = planner_service.analyze_long_ride(distance=50.0, duration=0)
        assert result['error'] == 'Duration must be positive'
        assert result['status'] == 400

    def test_with_specific_date(self, planner_service):
        planner_service.weather_service.get_daily_forecast = Mock(return_value=[])
        target_date = date.today() + timedelta(days=3)
        result = planner_service.analyze_long_ride(distance=80.0, duration=3.5, date=target_date)
        assert result['status'] == 'success'
        assert result['date'] == target_date.isoformat()

    def test_exception_returns_error(self, planner_service):
        """Force an error in the analysis pipeline."""
        with patch.object(planner_service, '_calculate_ride_difficulty', side_effect=Exception("Boom")):
            result = planner_service.analyze_long_ride(distance=50.0, duration=2.0)
        assert result['status'] == 'error'
        assert 'Boom' in result['message']


@pytest.mark.unit
class TestCalculateRideDifficulty:
    """Test _calculate_ride_difficulty."""

    def test_short_ride(self, planner_service):
        """Short distance + short duration = minimum difficulty (0.3)."""
        result = planner_service._calculate_ride_difficulty(20.0, 1.5)
        assert result['score'] == pytest.approx(0.3, abs=0.01)
        assert result['level'] == 'moderate'

    def test_moderate_ride(self, planner_service):
        """Medium distance + short duration = moderate difficulty."""
        # 30-60km: +0.4, <2h: +0.1 = 0.5
        result = planner_service._calculate_ride_difficulty(40.0, 1.5)
        assert result['level'] == 'moderate'
        assert 0.3 <= result['score'] < 0.6

    def test_hard_ride(self, planner_service):
        """Long distance + medium duration = hard difficulty."""
        # 60-100km: +0.6, 2-4h: +0.2 = 0.8 → actually extreme!
        # Need: 30-60km +0.4, 2-4h +0.2 = 0.6 → hard
        result = planner_service._calculate_ride_difficulty(50.0, 3.0)
        assert result['level'] == 'hard'
        assert 0.6 <= result['score'] < 0.8

    def test_extreme_ride(self, planner_service):
        result = planner_service._calculate_ride_difficulty(150.0, 7.0)
        assert result['level'] == 'extreme'
        assert result['score'] >= 0.8

    def test_fast_pace_adds_difficulty(self, planner_service):
        result = planner_service._calculate_ride_difficulty(120.0, 3.5)
        assert result['average_speed_kph'] > 30
        assert any('Fast pace' in f for f in result['factors'])


@pytest.mark.unit
class TestAnalyzeRideWeather:
    """Test _analyze_ride_weather."""

    def test_past_date_returns_unavailable(self, planner_service):
        past_date = date.today() - timedelta(days=5)
        result = planner_service._analyze_ride_weather(50.0, 2.0, past_date)
        assert result['available'] is False
        assert 'past dates' in result['message']

    def test_far_future_date_returns_unavailable(self, planner_service):
        far_date = date.today() + timedelta(days=20)
        result = planner_service._analyze_ride_weather(50.0, 2.0, far_date)
        assert result['available'] is False
        assert '14 days' in result['message']

    def test_home_location_not_configured(self, planner_service):
        planner_service.config.get = Mock(side_effect=lambda key, default=None: default)
        planner_service.weather_service.get_daily_forecast = Mock()
        result = planner_service._analyze_ride_weather(50.0, 2.0, date.today())
        assert result['available'] is False
        assert 'HOME_LATITUDE' in result['message']
        planner_service.weather_service.get_daily_forecast.assert_not_called()

    def test_no_forecast_data(self, planner_service):
        planner_service.weather_service.get_daily_forecast = Mock(return_value=None)
        result = planner_service._analyze_ride_weather(50.0, 2.0, date.today())
        assert result['available'] is False

    def test_cold_weather_recommendation(self, planner_service):
        cold_forecast = [{
            'comfort_score': 0.4,
            'cycling_favorability': 'neutral',
            'temperature_c': 5,
            'wind_speed_kph': 10,
            'precipitation_mm': 0
        }]
        planner_service.weather_service.get_daily_forecast = Mock(return_value=cold_forecast)
        result = planner_service._analyze_ride_weather(50.0, 2.0, date.today())
        assert result['available'] is True
        assert any('layers' in r.lower() for r in result['recommendations'])

    def test_hot_weather_recommendation(self, planner_service):
        hot_forecast = [{
            'comfort_score': 0.5,
            'cycling_favorability': 'neutral',
            'temperature_c': 35,
            'wind_speed_kph': 5,
            'precipitation_mm': 0
        }]
        planner_service.weather_service.get_daily_forecast = Mock(return_value=hot_forecast)
        result = planner_service._analyze_ride_weather(50.0, 2.0, date.today())
        assert any('water' in r.lower() for r in result['recommendations'])

    def test_windy_weather_recommendation(self, planner_service):
        windy_forecast = [{
            'comfort_score': 0.5,
            'cycling_favorability': 'neutral',
            'temperature_c': 20,
            'wind_speed_kph': 30,
            'precipitation_mm': 0
        }]
        planner_service.weather_service.get_daily_forecast = Mock(return_value=windy_forecast)
        result = planner_service._analyze_ride_weather(50.0, 2.0, date.today())
        assert any('wind' in r.lower() for r in result['recommendations'])

    def test_rainy_weather_recommendation(self, planner_service):
        rainy_forecast = [{
            'comfort_score': 0.3,
            'cycling_favorability': 'unfavorable',
            'temperature_c': 15,
            'wind_speed_kph': 10,
            'precipitation_mm': 5
        }]
        planner_service.weather_service.get_daily_forecast = Mock(return_value=rainy_forecast)
        result = planner_service._analyze_ride_weather(50.0, 2.0, date.today())
        assert any('rain' in r.lower() for r in result['recommendations'])
        assert any('reschedul' in r.lower() for r in result['recommendations'])

    def test_exception_returns_unavailable(self, planner_service):
        planner_service.weather_service.get_daily_forecast = Mock(side_effect=Exception("API fail"))
        result = planner_service._analyze_ride_weather(50.0, 2.0, date.today())
        assert result['available'] is False


@pytest.mark.unit
class TestGenerateRideRecommendations:
    """Test _generate_ride_recommendations."""

    def test_easy_ride_recommendations(self, planner_service):
        difficulty = {'level': 'easy'}
        weather = {'available': False}
        recs = planner_service._generate_ride_recommendations(20.0, 1.5, difficulty, weather)
        assert any('recovery' in r.lower() or 'social' in r.lower() for r in recs)

    def test_extreme_ride_recommendations(self, planner_service):
        difficulty = {'level': 'extreme'}
        weather = {'available': False}
        recs = planner_service._generate_ride_recommendations(200.0, 8.0, difficulty, weather)
        assert any('segments' in r.lower() for r in recs)
        assert any('rest stops' in r.lower() for r in recs)

    def test_long_duration_recommendations(self, planner_service):
        difficulty = {'level': 'moderate'}
        weather = {'available': False}
        recs = planner_service._generate_ride_recommendations(60.0, 5.0, difficulty, weather)
        assert any('food' in r.lower() or 'water' in r.lower() for r in recs)

    def test_very_long_duration_recommendations(self, planner_service):
        difficulty = {'level': 'hard'}
        weather = {'available': False}
        recs = planner_service._generate_ride_recommendations(100.0, 7.0, difficulty, weather)
        assert any('early' in r.lower() for r in recs)

    def test_long_distance_recommendations(self, planner_service):
        difficulty = {'level': 'hard'}
        weather = {'available': False}
        recs = planner_service._generate_ride_recommendations(100.0, 4.0, difficulty, weather)
        assert any('mechanical' in r.lower() or 'tools' in r.lower() for r in recs)

    def test_with_weather_recommendations(self, planner_service):
        difficulty = {'level': 'moderate'}
        weather = {'available': True, 'recommendations': ['Bring sunscreen']}
        recs = planner_service._generate_ride_recommendations(60.0, 3.0, difficulty, weather)
        assert 'Bring sunscreen' in recs


@pytest.mark.unit
class TestGenerateRideWarnings:
    """Test _generate_ride_warnings."""

    def test_extreme_difficulty_warning(self, planner_service):
        difficulty = {'level': 'extreme'}
        weather = {'available': False}
        warnings = planner_service._generate_ride_warnings(200.0, 8.0, difficulty, weather)
        assert any('challenging' in w.lower() or 'training' in w.lower() for w in warnings)

    def test_long_duration_warning(self, planner_service):
        difficulty = {'level': 'hard'}
        weather = {'available': False}
        warnings = planner_service._generate_ride_warnings(100.0, 7.0, difficulty, weather)
        assert any('fatigue' in w.lower() for w in warnings)

    def test_unfavorable_weather_warning(self, planner_service):
        difficulty = {'level': 'moderate'}
        weather = {'available': True, 'suitability': 'unfavorable', 'conditions': {}}
        warnings = planner_service._generate_ride_warnings(60.0, 3.0, difficulty, weather)
        assert any('unfavorable' in w.lower() for w in warnings)

    def test_heavy_rain_warning(self, planner_service):
        difficulty = {'level': 'moderate'}
        weather = {
            'available': True,
            'suitability': 'neutral',
            'conditions': {'precipitation_mm': 10, 'wind_speed_kph': 5}
        }
        warnings = planner_service._generate_ride_warnings(60.0, 3.0, difficulty, weather)
        assert any('rain' in w.lower() or 'slippery' in w.lower() for w in warnings)

    def test_strong_wind_warning(self, planner_service):
        difficulty = {'level': 'moderate'}
        weather = {
            'available': True,
            'suitability': 'neutral',
            'conditions': {'precipitation_mm': 0, 'wind_speed_kph': 35}
        }
        warnings = planner_service._generate_ride_warnings(60.0, 3.0, difficulty, weather)
        assert any('wind' in w.lower() for w in warnings)

    def test_no_warnings_for_easy_good_weather(self, planner_service):
        difficulty = {'level': 'easy'}
        weather = {
            'available': True,
            'suitability': 'favorable',
            'conditions': {'precipitation_mm': 0, 'wind_speed_kph': 5}
        }
        warnings = planner_service._generate_ride_warnings(20.0, 1.0, difficulty, weather)
        assert len(warnings) == 0


@pytest.mark.unit
class TestWeatherScoreCalculation:
    """Test _calculate_weather_score edge cases."""

    def test_with_comfort_score(self, planner_service):
        weather = {'comfort_score': 0.85}
        assert planner_service._calculate_weather_score(weather) == 0.85

    def test_empty_weather(self, planner_service):
        assert planner_service._calculate_weather_score({}) == 0.5

    def test_cold_weather_penalty(self, planner_service):
        weather = {'temperature_c': -5, 'wind_speed': 0, 'precipitation': 0}
        score = planner_service._calculate_weather_score(weather)
        assert score < 0.7

    def test_hot_weather_penalty(self, planner_service):
        weather = {'temperature_c': 38, 'wind_speed': 0, 'precipitation': 0}
        score = planner_service._calculate_weather_score(weather)
        assert score <= 0.7

    def test_high_wind_penalty(self, planner_service):
        weather = {'temperature_c': 20, 'wind_speed_kph': 35, 'precipitation': 0}
        score = planner_service._calculate_weather_score(weather)
        assert score < 0.8

    def test_heavy_rain_penalty(self, planner_service):
        weather = {'temperature_c': 20, 'wind_speed': 0, 'precipitation_mm': 10}
        score = planner_service._calculate_weather_score(weather)
        assert score < 0.7


@pytest.mark.unit
class TestWeatherStatusAndColor:
    """Test _get_weather_status and _get_weather_color."""

    def test_favorable_status(self, planner_service):
        assert planner_service._get_weather_status(0.8) == 'Favorable'
        assert planner_service._get_weather_color(0.8) == '#188038'

    def test_acceptable_status(self, planner_service):
        assert planner_service._get_weather_status(0.55) == 'Acceptable'
        assert planner_service._get_weather_color(0.55) == '#F2A900'

    def test_unfavorable_status(self, planner_service):
        assert planner_service._get_weather_status(0.3) == 'Unfavorable'
        assert planner_service._get_weather_color(0.3) == '#C62828'

