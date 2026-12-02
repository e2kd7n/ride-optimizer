"""Tests for src/weather_fetcher.py — daily-forecast caching (#554) and
air-quality fetching (#518).

get_daily_forecast() previously made a fresh Open-Meteo HTTP call on every
invocation with zero caching (unlike get_current_conditions, which already had
a radius+TTL cache). That let PlannerService.get_recommendations() fire one
external call per (ride, day) with no dedup even when many rides shared the
same start location — confirmed on production data to take 12+ minutes and
starve the app's 4-thread gunicorn pool. These tests cover the new
forecast-cache layer added to close that gap.

TestGetAirQuality covers get_air_quality(), added for #518 (indoor-workout
trigger needs an AQI signal) — a separate Open-Meteo host/API with its own
radius+TTL cache mirroring get_current_conditions/get_daily_forecast.
"""

import threading
import time
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

import pytest
import requests

from src.weather_fetcher import (
    WeatherFetcher,
    _MAX_CONCURRENT_WEATHER_CALLS,
    _WEATHER_SEMAPHORE_WAIT_S,
)


def _mock_daily_response(dates, temp_max=22.0):
    """Build a fake Open-Meteo /v1/forecast 'daily' JSON payload for `dates`."""
    return {
        'daily': {
            'time': dates,
            'temperature_2m_max': [temp_max] * len(dates),
            'temperature_2m_min': [temp_max - 7] * len(dates),
            'precipitation_sum': [0.0] * len(dates),
            'precipitation_probability_max': [10] * len(dates),
            'wind_speed_10m_max': [15.0] * len(dates),
            'wind_direction_10m_dominant': [180] * len(dates),
        }
    }


@pytest.fixture
def mock_session():
    with patch('src.weather_fetcher.requests.Session') as mock_session_cls:
        yield mock_session_cls


@pytest.fixture
def fetcher(mock_session, tmp_path):
    """A WeatherFetcher with an isolated cache_file — forecast_cache_file
    should default alongside it (same tmp_path), not the real cache/ dir."""
    return WeatherFetcher(cache_file=str(tmp_path / "weather_cache.json"))


def _set_response(mock_session, dates):
    response = Mock()
    response.json.return_value = _mock_daily_response(dates)
    response.raise_for_status = Mock()
    mock_session.return_value.get.return_value = response
    return response


class TestForecastCacheIsolation:
    def test_forecast_cache_file_defaults_alongside_cache_file(self, fetcher, tmp_path):
        """A caller isolating cache_file (e.g. via tmp_path) must get an
        isolated forecast cache too, not a write into the real cache/ dir."""
        assert fetcher.forecast_cache_file.parent == tmp_path
        assert fetcher.forecast_cache_file.name == "daily_forecast_cache.json"


class TestGetDailyForecastCaching:
    def test_first_call_hits_the_api(self, fetcher, mock_session):
        dates = ['2026-01-01', '2026-01-02']
        _set_response(mock_session, dates)

        result = fetcher.get_daily_forecast(40.7128, -74.0060, days=2)

        assert len(result) == 2
        mock_session.return_value.get.assert_called_once()

    def test_second_call_same_location_and_days_is_cached(self, fetcher, mock_session):
        dates = ['2026-01-01', '2026-01-02']
        _set_response(mock_session, dates)

        first = fetcher.get_daily_forecast(40.7128, -74.0060, days=2)
        second = fetcher.get_daily_forecast(40.7128, -74.0060, days=2)

        mock_session.return_value.get.assert_called_once()
        assert first == second

    def test_nearby_location_within_radius_is_cached(self, fetcher, mock_session):
        """Same dedup radius as get_current_conditions (cache_radius_km, default 2km)."""
        dates = ['2026-01-01']
        _set_response(mock_session, dates)

        fetcher.get_daily_forecast(40.7128, -74.0060, days=1)
        # ~1km away — within the default 2km cache_radius_km.
        result = fetcher.get_daily_forecast(40.7218, -74.0060, days=1)

        mock_session.return_value.get.assert_called_once()
        assert result is not None

    def test_far_location_is_not_cached(self, fetcher, mock_session):
        dates = ['2026-01-01']
        _set_response(mock_session, dates)

        fetcher.get_daily_forecast(40.7128, -74.0060, days=1)
        fetcher.get_daily_forecast(51.5074, -0.1278, days=1)  # London — nowhere close

        assert mock_session.return_value.get.call_count == 2

    def test_cached_forecast_longer_than_requested_is_trimmed(self, fetcher, mock_session):
        """A 5-day forecast already cached satisfies a later 2-day request
        without a new API call, trimmed to the requested length."""
        dates = ['2026-01-01', '2026-01-02', '2026-01-03', '2026-01-04', '2026-01-05']
        _set_response(mock_session, dates)

        fetcher.get_daily_forecast(40.7128, -74.0060, days=5)
        result = fetcher.get_daily_forecast(40.7128, -74.0060, days=2)

        mock_session.return_value.get.assert_called_once()
        assert len(result) == 2

    def test_cached_forecast_shorter_than_requested_refetches(self, fetcher, mock_session):
        """A 2-day cached forecast does NOT satisfy a later 5-day request."""
        _set_response(mock_session, ['2026-01-01', '2026-01-02'])
        fetcher.get_daily_forecast(40.7128, -74.0060, days=2)

        _set_response(mock_session, ['2026-01-01', '2026-01-02', '2026-01-03', '2026-01-04', '2026-01-05'])
        result = fetcher.get_daily_forecast(40.7128, -74.0060, days=5)

        assert mock_session.return_value.get.call_count == 2
        assert len(result) == 5

    def test_expired_forecast_cache_refetches(self, fetcher, mock_session):
        dates = ['2026-01-01']
        _set_response(mock_session, dates)
        fetcher.get_daily_forecast(40.7128, -74.0060, days=1)

        # Force the cached entry to look older than forecast_cache_duration_hours.
        key = (40.7128, -74.0060)
        fetcher.forecast_cache[key]['timestamp'] = (
            datetime.now() - timedelta(hours=fetcher.forecast_cache_duration_hours + 1)
        )

        fetcher.get_daily_forecast(40.7128, -74.0060, days=1)

        assert mock_session.return_value.get.call_count == 2

    def test_forecast_cache_persists_to_disk(self, fetcher, mock_session):
        _set_response(mock_session, ['2026-01-01'])
        fetcher.get_daily_forecast(40.7128, -74.0060, days=1)

        assert fetcher.forecast_cache_file.exists()

        reloaded = WeatherFetcher(cache_file=str(fetcher.cache_file))
        assert (40.7128, -74.0060) in reloaded.forecast_cache

    def test_none_response_is_not_cached(self, fetcher, mock_session):
        """A response missing 'daily' returns None and must not poison the cache."""
        response = Mock()
        response.json.return_value = {}
        response.raise_for_status = Mock()
        mock_session.return_value.get.return_value = response

        result = fetcher.get_daily_forecast(40.7128, -74.0060, days=2)

        assert result is None
        assert (40.7128, -74.0060) not in fetcher.forecast_cache

    def test_forecast_cache_eviction_caps_size(self, mock_session, tmp_path):
        fetcher = WeatherFetcher(cache_file=str(tmp_path / "weather_cache.json"), max_cache_entries=3)
        _set_response(mock_session, ['2026-01-01'])

        for i in range(5):
            fetcher.get_daily_forecast(40.0 + i, -74.0, days=1)

        assert len(fetcher.forecast_cache) == 3


def _mock_aqi_response(aqi=42, pm2_5=10.0, pm10=15.0):
    """Build a fake Open-Meteo air-quality API 'current' JSON payload."""
    return {
        'current': {
            'time': '2026-01-01T12:00',
            'us_aqi': aqi,
            'pm2_5': pm2_5,
            'pm10': pm10,
        }
    }


def _set_aqi_response(mock_session, aqi=42, pm2_5=10.0, pm10=15.0):
    response = Mock()
    response.json.return_value = _mock_aqi_response(aqi, pm2_5, pm10)
    response.raise_for_status = Mock()
    mock_session.return_value.get.return_value = response
    return response


@pytest.mark.unit
class TestGetAirQuality:
    """Test WeatherFetcher.get_air_quality (#518)."""

    def test_first_call_hits_the_aqi_api(self, fetcher, mock_session):
        _set_aqi_response(mock_session, aqi=42)

        result = fetcher.get_air_quality(40.7128, -74.0060)

        assert result['aqi'] == 42
        mock_session.return_value.get.assert_called_once()
        called_url = mock_session.return_value.get.call_args[0][0]
        assert called_url == fetcher.aqi_base_url

    def test_second_call_same_location_is_cached(self, fetcher, mock_session):
        _set_aqi_response(mock_session, aqi=42)

        first = fetcher.get_air_quality(40.7128, -74.0060)
        second = fetcher.get_air_quality(40.7128, -74.0060)

        mock_session.return_value.get.assert_called_once()
        assert first == second

    def test_nearby_location_within_radius_is_cached(self, fetcher, mock_session):
        _set_aqi_response(mock_session, aqi=42)

        fetcher.get_air_quality(40.7128, -74.0060)
        # ~1km away — within the default 2km cache_radius_km.
        result = fetcher.get_air_quality(40.7218, -74.0060)

        mock_session.return_value.get.assert_called_once()
        assert result is not None

    def test_far_location_is_not_cached(self, fetcher, mock_session):
        _set_aqi_response(mock_session, aqi=42)

        fetcher.get_air_quality(40.7128, -74.0060)
        fetcher.get_air_quality(51.5074, -0.1278)  # London — nowhere close

        assert mock_session.return_value.get.call_count == 2

    def test_expired_aqi_cache_refetches(self, fetcher, mock_session):
        _set_aqi_response(mock_session, aqi=42)
        fetcher.get_air_quality(40.7128, -74.0060)

        key = (40.7128, -74.0060)
        fetcher.aqi_cache[key]['timestamp'] = (
            datetime.now() - timedelta(hours=fetcher.aqi_cache_duration_hours + 1)
        )

        fetcher.get_air_quality(40.7128, -74.0060)

        assert mock_session.return_value.get.call_count == 2

    def test_aqi_cache_persists_to_disk(self, fetcher, mock_session):
        _set_aqi_response(mock_session, aqi=42)
        fetcher.get_air_quality(40.7128, -74.0060)

        assert fetcher.aqi_cache_file.exists()

        reloaded = WeatherFetcher(cache_file=str(fetcher.cache_file))
        assert (40.7128, -74.0060) in reloaded.aqi_cache

    def test_none_response_is_not_cached(self, fetcher, mock_session):
        """A response missing 'current' returns None and must not poison the cache."""
        response = Mock()
        response.json.return_value = {}
        response.raise_for_status = Mock()
        mock_session.return_value.get.return_value = response

        result = fetcher.get_air_quality(40.7128, -74.0060)

        assert result is None
        assert (40.7128, -74.0060) not in fetcher.aqi_cache

    def test_request_exception_returns_none(self, fetcher, mock_session):
        mock_session.return_value.get.side_effect = requests.exceptions.RequestException("boom")

        result = fetcher.get_air_quality(40.7128, -74.0060)

        assert result is None

    def test_aqi_cache_eviction_caps_size(self, mock_session, tmp_path):
        fetcher = WeatherFetcher(cache_file=str(tmp_path / "weather_cache.json"), max_cache_entries=3)
        _set_aqi_response(mock_session, aqi=42)

        for i in range(5):
            fetcher.get_air_quality(40.0 + i, -74.0)

        assert len(fetcher.aqi_cache) == 3


def _set_hourly_response(mock_session, n_hours=48):
    response = Mock()
    response.json.return_value = {
        'hourly': {
            'time': [f'2026-01-01T{h % 24:02d}:00' for h in range(n_hours)],
            'temperature_2m': [10.0] * n_hours,
            'wind_speed_10m': [12.0] * n_hours,
            'wind_gusts_10m': [20.0] * n_hours,
            'wind_direction_10m': [180] * n_hours,
            'precipitation_probability': [5] * n_hours,
        }
    }
    response.raise_for_status = Mock()
    mock_session.return_value.get.return_value = response
    return response


@pytest.mark.unit
class TestGetHourlyForecastMemo:
    """One /api/commute request asks for the same corridor's hourly forecast
    several times; the short in-memory memo must collapse those to one call."""

    def test_repeat_call_is_served_from_memo(self, fetcher, mock_session):
        _set_hourly_response(mock_session)
        first = fetcher.get_hourly_forecast(40.7128, -74.0060, hours=24)
        second = fetcher.get_hourly_forecast(40.7128, -74.0060, hours=24)

        assert mock_session.return_value.get.call_count == 1
        assert first == second
        assert len(second) == 24

    def test_returned_list_is_a_copy(self, fetcher, mock_session):
        _set_hourly_response(mock_session)
        fetcher.get_hourly_forecast(40.7128, -74.0060, hours=24)[0]['temp_c'] = 99
        assert fetcher.get_hourly_forecast(40.7128, -74.0060, hours=24)[0]['temp_c'] == 10.0

    def test_more_hours_within_same_forecast_window_uses_memo(self, fetcher, mock_session):
        _set_hourly_response(mock_session)
        fetcher.get_hourly_forecast(40.7128, -74.0060, hours=24)
        longer = fetcher.get_hourly_forecast(40.7128, -74.0060, hours=30)

        assert mock_session.return_value.get.call_count == 1
        assert len(longer) == 30

    def test_expired_entry_refetches(self, fetcher, mock_session):
        _set_hourly_response(mock_session)
        fetcher.get_hourly_forecast(40.7128, -74.0060, hours=24)
        for key, (_, data) in list(fetcher._hourly_memo.items()):
            fetcher._hourly_memo[key] = (datetime.now() - timedelta(hours=1), data)

        fetcher.get_hourly_forecast(40.7128, -74.0060, hours=24)
        assert mock_session.return_value.get.call_count == 2

    def test_different_location_is_not_memoised(self, fetcher, mock_session):
        _set_hourly_response(mock_session)
        fetcher.get_hourly_forecast(40.7128, -74.0060, hours=24)
        fetcher.get_hourly_forecast(41.8781, -87.6298, hours=24)
        assert mock_session.return_value.get.call_count == 2

    def test_failed_fetch_is_not_memoised(self, fetcher, mock_session):
        mock_session.return_value.get.side_effect = requests.exceptions.ConnectionError('down')
        assert fetcher.get_hourly_forecast(40.7128, -74.0060, hours=24) is None
        assert fetcher._hourly_memo == {}


@pytest.mark.unit
class TestWeatherConcurrencyCap:
    """#598 follow-up: Open-Meteo calls (get_current_conditions, get_daily_forecast,
    get_hourly_forecast, get_air_quality) previously had no cap on how many could
    block a thread at once. The app's whole 4-thread gunicorn pool is shared across
    every endpoint, so a handful of concurrent cache misses for *different*
    locations during an Open-Meteo slowdown could occupy every thread — the same
    exposure fixed for Overpass in src/coverage_tracker.py. _limited_call() caps
    concurrent Open-Meteo calls to _MAX_CONCURRENT_WEATHER_CALLS; one more must
    fail fast (return None) rather than queue behind them."""

    def test_concurrency_cap_fails_fast_when_exceeded(self, fetcher, mock_session):
        release_event = threading.Event()
        both_in_flight = threading.Barrier(_MAX_CONCURRENT_WEATHER_CALLS + 1, timeout=5)

        def blocking_get(*args, **kwargs):
            both_in_flight.wait(timeout=5)
            assert release_event.wait(timeout=30)
            response = Mock()
            response.json.return_value = _mock_daily_response(['2026-01-01'])
            response.raise_for_status = Mock()
            return response

        mock_session.return_value.get.side_effect = blocking_get

        # Well-separated locations (>> cache_radius_km) so none collide with
        # each other or share a cache entry.
        in_flight_locations = [(40.0 + i * 5.0, -74.0) for i in range(_MAX_CONCURRENT_WEATHER_CALLS)]
        overflow_location = (40.0 + _MAX_CONCURRENT_WEATHER_CALLS * 5.0, -74.0)

        results = {}

        def worker(name, lat, lon):
            results[name] = fetcher.get_daily_forecast(lat, lon, days=1)

        threads = [
            threading.Thread(target=worker, args=(f"inflight{i}", lat, lon))
            for i, (lat, lon) in enumerate(in_flight_locations)
        ]
        for t in threads:
            t.start()
        both_in_flight.wait(timeout=5)  # all in-flight workers confirmed mid-call

        start = time.monotonic()
        overflow_result = fetcher.get_daily_forecast(*overflow_location, days=1)
        elapsed = time.monotonic() - start

        release_event.set()
        for t in threads:
            t.join(timeout=5)

        assert overflow_result is None
        # Fails fast — bounded by the wait budget, not left to queue
        # indefinitely behind the in-flight calls.
        assert elapsed < _WEATHER_SEMAPHORE_WAIT_S + 3
        for i in range(_MAX_CONCURRENT_WEATHER_CALLS):
            assert results[f"inflight{i}"] is not None


class TestCacheThreadSafety:
    """#666: concurrent lookups/inserts/saves on the shared cache dicts."""

    def _expired(self, fetcher, n=200):
        old = datetime.now() - timedelta(hours=fetcher.cache_duration_hours + 1)
        for i in range(n):
            fetcher.cache[(40.0 + i * 0.1, -87.0)] = {'data': {'i': i}, 'timestamp': old}

    def test_concurrent_expiry_raises_nothing(self, fetcher):
        self._expired(fetcher)
        errors = []

        def lookup():
            try:
                fetcher._find_cached_weather(0.0, 0.0)
            except Exception as exc:  # pragma: no cover - the bug
                errors.append(exc)

        threads = [threading.Thread(target=lookup) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert not errors
        assert fetcher.cache == {}

    def test_save_while_inserting_never_loses_the_file(self, fetcher):
        stop = threading.Event()

        def insert():
            i = 0
            while not stop.is_set():
                with fetcher._cache_lock:
                    fetcher.cache[(i % 300 * 0.001, 0.0)] = {'data': {}, 'timestamp': datetime.now()}
                i += 1
                time.sleep(0)

        t = threading.Thread(target=insert)
        t.start()
        try:
            for _ in range(10):
                fetcher._save_cache()
        finally:
            stop.set()
            t.join()
        reloaded = fetcher._load_cache()
        assert reloaded, 'save was lost'

    def test_save_is_atomic_and_leaves_no_temp_file(self, fetcher):
        fetcher.cache[(1.0, 2.0)] = {'data': {'x': 1}, 'timestamp': datetime.now()}
        fetcher._save_cache()
        assert fetcher._load_cache()[(1.0, 2.0)]['data'] == {'x': 1}
        assert not list(fetcher.cache_file.parent.glob('*.tmp'))
