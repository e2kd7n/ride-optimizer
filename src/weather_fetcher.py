"""
Weather data fetcher module.

Fetches weather data from Open-Meteo API (free, no API key required)
to analyze wind conditions and their impact on cycling routes.
"""

import contextlib
import requests
import threading
from typing import Dict, List, Optional, Tuple
from datetime import datetime, timedelta
import numpy as np
from geopy.distance import geodesic
import json
from pathlib import Path
import hashlib

from src.secure_logger import SecureLogger
from src.json_storage import JSONStorage

logger = SecureLogger(__name__)

# Caps how many threads can be blocked inside an Open-Meteo call at once,
# across all four fetch methods (current conditions, hourly/daily forecast,
# air quality) and both Open-Meteo hosts. The app runs a single gunicorn
# worker with only 4 threads total, shared across every endpoint — the same
# exposure that let Overpass calls starve the app for minutes (#598) applies
# here: a handful of concurrent cache misses during an Open-Meteo slowdown
# could otherwise occupy every thread at once, each blocked for up to the
# request's own 10s timeout. Kept well under the thread count so fast,
# local-only endpoints always keep headroom.
_MAX_CONCURRENT_WEATHER_CALLS = 2
# How long a request waits for a free slot before giving up, mirroring
# _OVERPASS_SEMAPHORE_WAIT_S in src/coverage_tracker.py.
_WEATHER_SEMAPHORE_WAIT_S = 5

# In-memory memo for get_hourly_forecast. Hourly data comes back indexed from
# local midnight and Open-Meteo refreshes it roughly hourly, so a short TTL is
# safe; the key includes today's date so an entry never spans midnight. This
# collapses the identical calls one /api/commute request makes (both
# directions x to_work/to_home for the same corridor midpoint) into one fetch.
_HOURLY_MEMO_TTL = timedelta(minutes=15)
_HOURLY_MEMO_MAX_ENTRIES = 64


class WeatherFetcher:
    """Fetches weather data from Open-Meteo API (free, no API key needed)."""
    
    def __init__(self, cache_radius_km: float = 2.0, cache_duration_hours: float = 1.5,
                 cache_file: Optional[str] = None, max_cache_entries: int = 500,
                 forecast_cache_duration_hours: float = 3.0, forecast_cache_file: Optional[str] = None,
                 aqi_cache_duration_hours: float = 2.0, aqi_cache_file: Optional[str] = None):
        """
        Initialize weather fetcher.

        Args:
            cache_radius_km: Radius in km to consider locations as "same" for caching (default 2.0)
            cache_duration_hours: How long to cache weather data in hours (default 1.5 = 90 minutes)
            cache_file: Path to cache file (default: cache/weather_cache.json)
            max_cache_entries: Hard cap on cache size. Once exceeded, the oldest entries are
                evicted regardless of TTL, bounding both memory use and the cost of the linear
                scan _find_cached_weather does on every lookup (default 500).
            forecast_cache_duration_hours: How long to cache daily-forecast data in hours
                (default 3.0 — longer than cache_duration_hours since a multi-day forecast
                doesn't need to be as fresh as "current conditions").
            forecast_cache_file: Path to the daily-forecast cache file (default: alongside
                cache_file, named daily_forecast_cache.json).
            aqi_cache_duration_hours: How long to cache air-quality data in hours (default 2.0 —
                AQI moves more slowly than temperature/precipitation, so a slightly longer TTL
                than cache_duration_hours is fine).
            aqi_cache_file: Path to the air-quality cache file (default: alongside cache_file,
                named air_quality_cache.json).
        """
        self.base_url = "https://api.open-meteo.com/v1/forecast"
        self.aqi_base_url = "https://air-quality-api.open-meteo.com/v1/air-quality"
        self.session = requests.Session()
        self.cache_radius_km = cache_radius_km
        self.cache_duration_hours = cache_duration_hours
        self.max_cache_entries = max_cache_entries
        self.forecast_cache_duration_hours = forecast_cache_duration_hours
        self.aqi_cache_duration_hours = aqi_cache_duration_hours

        # Set up cache file path
        if cache_file is None:
            cache_dir = Path("cache")
            cache_dir.mkdir(exist_ok=True)
            self.cache_file = cache_dir / "weather_cache.json"
        else:
            self.cache_file = Path(cache_file)
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)

        # Default alongside cache_file (not a fresh Path("cache")) so callers that
        # isolate cache_file (e.g. tests pointing it at tmp_path) get an isolated
        # forecast cache too, instead of silently writing into the real cache dir.
        if forecast_cache_file is None:
            self.forecast_cache_file = self.cache_file.parent / "daily_forecast_cache.json"
        else:
            self.forecast_cache_file = Path(forecast_cache_file)
            self.forecast_cache_file.parent.mkdir(parents=True, exist_ok=True)

        if aqi_cache_file is None:
            self.aqi_cache_file = self.cache_file.parent / "air_quality_cache.json"
        else:
            self.aqi_cache_file = Path(aqi_cache_file)
            self.aqi_cache_file.parent.mkdir(parents=True, exist_ok=True)

        # #666: one lock guards all three cache dicts (lookups prune expired
        # entries while other request threads insert), and saves go through
        # JSONStorage — atomic temp+rename, cross-process locked (the
        # weather_refresh cron writes the same files), 0600.
        self._cache_lock = threading.RLock()
        self._storage = JSONStorage(str(self.cache_file.parent))

        # Load cache from file
        self.cache = self._load_cache()
        logger.info(f"Loaded {len(self.cache)} weather cache entries from {self.cache_file}")

        self.forecast_cache = self._load_forecast_cache()
        logger.info(f"Loaded {len(self.forecast_cache)} daily-forecast cache entries from {self.forecast_cache_file}")

        self.aqi_cache = self._load_aqi_cache()
        logger.info(f"Loaded {len(self.aqi_cache)} air-quality cache entries from {self.aqi_cache_file}")

        self._semaphore = threading.Semaphore(_MAX_CONCURRENT_WEATHER_CALLS)
        self._hourly_memo: Dict[tuple, Tuple[datetime, List[Dict]]] = {}

    @contextlib.contextmanager
    def _limited_call(self):
        """Bound concurrent Open-Meteo calls to _MAX_CONCURRENT_WEATHER_CALLS
        (see module docstring constant) so a slow/degraded endpoint can't tie
        up more than that many of the app's small shared thread pool at once.
        Raises TimeoutError — caught by callers alongside RequestException —
        if no slot frees up within the wait budget, so a caller fails fast
        instead of queueing behind requests already in flight.
        """
        if not self._semaphore.acquire(timeout=_WEATHER_SEMAPHORE_WAIT_S):
            raise TimeoutError(
                f"Open-Meteo call busy ({_MAX_CONCURRENT_WEATHER_CALLS} requests already in flight)"
            )
        try:
            yield
        finally:
            self._semaphore.release()

    def _load_cache(self) -> Dict:
        """
        Load weather cache from JSON file.
        
        Returns:
            Dictionary with cached weather data
        """
        if not self.cache_file.exists():
            logger.debug(f"No cache file found at {self.cache_file}")
            return {}
        
        try:
            with open(self.cache_file, 'r') as f:
                cache_data = json.load(f)
            
            # Convert string keys back to tuples and string timestamps back to datetime
            cache = {}
            for key_str, entry in cache_data.items():
                # Parse key: "lat,lon"
                lat, lon = map(float, key_str.split(','))
                cache[(lat, lon)] = {
                    'data': entry['data'],
                    'timestamp': datetime.fromisoformat(entry['timestamp'])
                }
            
            logger.debug(f"Loaded {len(cache)} entries from cache file")
            return cache
            
        except (json.JSONDecodeError, KeyError, ValueError) as e:
            logger.warning(f"Error loading cache file: {e}. Starting with empty cache.")
            return {}
    
    def _save_cache(self):
        """Save weather cache to JSON file."""
        try:
            # Snapshot under the lock: iterating while another thread inserts
            # raised RuntimeError and the save was silently lost (#666).
            with self._cache_lock:
                cache_data = {
                    f"{lat},{lon}": {
                        'data': entry['data'],
                        'timestamp': entry['timestamp'].isoformat(),
                    }
                    for (lat, lon), entry in self.cache.items()
                }

            if not self._write_cache_file(self.cache_file, cache_data):
                return

            logger.debug(f"Saved {len(cache_data)} entries to cache file")
            
        except Exception as e:
            logger.error(f"Error saving cache file: {e}")

    def _write_cache_file(self, path: Path, data: Dict) -> bool:
        """Atomic, cross-process-locked 0600 write (JSONStorage)."""
        if path.parent.resolve() == self._storage.data_dir:
            storage = self._storage
        else:
            storage = JSONStorage(str(path.parent))
        return storage.write(path.name, data)

    def _evict_oldest_if_needed(self) -> None:
        """
        Bound cache size regardless of TTL.

        _find_cached_weather already prunes expired entries lazily as it scans, but a
        session that queries many distinct locations within a single cache_duration_hours
        window can still grow the cache without limit. Evict the oldest entries by
        timestamp once max_cache_entries is exceeded.
        """
        overflow = len(self.cache) - self.max_cache_entries
        if overflow <= 0:
            return
        oldest_keys = sorted(self.cache.keys(), key=lambda k: self.cache[k]['timestamp'])[:overflow]
        for key in oldest_keys:
            del self.cache[key]
        logger.debug(f"Evicted {overflow} oldest weather cache entries "
                     f"(cache size capped at {self.max_cache_entries})")

    def _find_cached_weather(self, lat: float, lon: float) -> Optional[Dict]:
        """
        Find cached weather data for a nearby location (if not expired).
        
        Args:
            lat: Latitude
            lon: Longitude
            
        Returns:
            Cached weather data or None if not found or expired
        """
        now = datetime.now()

        with self._cache_lock:
            for cache_key, cache_entry in list(self.cache.items()):
                cache_lat, cache_lon = cache_key
            
                # Check if cache entry has expired
                cache_age = now - cache_entry['timestamp']
                if cache_age > timedelta(hours=self.cache_duration_hours):
                    # Remove expired entry
                    self.cache.pop(cache_key, None)
                    logger.debug(f"Removed expired weather cache for ({cache_lat:.4f}, {cache_lon:.4f}) "
                               f"- age: {cache_age.total_seconds()/3600:.1f} hours")
                    continue
            
                # Check if location is within cache radius
                distance_km = geodesic((lat, lon), (cache_lat, cache_lon)).km
                if distance_km <= self.cache_radius_km:
                    cache_age_min = cache_age.total_seconds() / 60
                    logger.debug(f"Using cached weather from ({cache_lat:.4f}, {cache_lon:.4f}) "
                               f"for ({lat:.4f}, {lon:.4f}) - {distance_km:.2f}km away, "
                               f"{cache_age_min:.1f} min old")
                    return cache_entry['data']

            return None

    def _load_forecast_cache(self) -> Dict:
        """Load the daily-forecast cache from JSON file (parallel to _load_cache)."""
        if not self.forecast_cache_file.exists():
            logger.debug(f"No forecast cache file found at {self.forecast_cache_file}")
            return {}

        try:
            with open(self.forecast_cache_file, 'r') as f:
                cache_data = json.load(f)

            cache = {}
            for key_str, entry in cache_data.items():
                lat, lon = map(float, key_str.split(','))
                cache[(lat, lon)] = {
                    'data': entry['data'],
                    'days': entry.get('days', len(entry['data'])),
                    'timestamp': datetime.fromisoformat(entry['timestamp']),
                }

            logger.debug(f"Loaded {len(cache)} entries from forecast cache file")
            return cache

        except (json.JSONDecodeError, KeyError, ValueError) as e:
            logger.warning(f"Error loading forecast cache file: {e}. Starting with empty cache.")
            return {}

    def _save_forecast_cache(self):
        """Save the daily-forecast cache to JSON file (parallel to _save_cache)."""
        try:
            # Snapshot under the lock: iterating while another thread inserts
            # raised RuntimeError and the save was silently lost (#666).
            with self._cache_lock:
                cache_data = {
                    f"{lat},{lon}": {
                        'data': entry['data'],
                        'days': entry['days'],
                        'timestamp': entry['timestamp'].isoformat(),
                    }
                    for (lat, lon), entry in self.forecast_cache.items()
                }

            if not self._write_cache_file(self.forecast_cache_file, cache_data):
                return

            logger.debug(f"Saved {len(cache_data)} entries to forecast cache file")

        except Exception as e:
            logger.error(f"Error saving forecast cache file: {e}")

    def _evict_oldest_forecast_if_needed(self) -> None:
        """Bound forecast cache size regardless of TTL (parallel to _evict_oldest_if_needed)."""
        overflow = len(self.forecast_cache) - self.max_cache_entries
        if overflow <= 0:
            return
        oldest_keys = sorted(self.forecast_cache.keys(), key=lambda k: self.forecast_cache[k]['timestamp'])[:overflow]
        for key in oldest_keys:
            del self.forecast_cache[key]
        logger.debug(f"Evicted {overflow} oldest forecast cache entries "
                     f"(cache size capped at {self.max_cache_entries})")

    def _find_cached_forecast(self, lat: float, lon: float, days: int) -> Optional[List[Dict]]:
        """
        Find a cached daily forecast covering at least `days` days for a nearby
        location (if not expired). A forecast cached with more days than requested
        is trimmed to the requested length rather than treated as a miss.

        Args:
            lat: Latitude
            lon: Longitude
            days: Number of forecast days the caller needs

        Returns:
            Cached forecast data (trimmed to `days` entries) or None if not found/expired
        """
        now = datetime.now()

        with self._cache_lock:
            for cache_key, cache_entry in list(self.forecast_cache.items()):
                cache_lat, cache_lon = cache_key

                cache_age = now - cache_entry['timestamp']
                if cache_age > timedelta(hours=self.forecast_cache_duration_hours):
                    self.forecast_cache.pop(cache_key, None)
                    logger.debug(f"Removed expired forecast cache for ({cache_lat:.4f}, {cache_lon:.4f}) "
                               f"- age: {cache_age.total_seconds()/3600:.1f} hours")
                    continue

                if cache_entry['days'] < days:
                    # Cached forecast doesn't cover enough days for this request.
                    continue

                distance_km = geodesic((lat, lon), (cache_lat, cache_lon)).km
                if distance_km <= self.cache_radius_km:
                    cache_age_min = cache_age.total_seconds() / 60
                    logger.debug(f"Using cached forecast from ({cache_lat:.4f}, {cache_lon:.4f}) "
                               f"for ({lat:.4f}, {lon:.4f}) - {distance_km:.2f}km away, "
                               f"{cache_age_min:.1f} min old")
                    return cache_entry['data'][:days]

            return None

    def _load_aqi_cache(self) -> Dict:
        """Load the air-quality cache from JSON file (parallel to _load_cache)."""
        if not self.aqi_cache_file.exists():
            logger.debug(f"No air-quality cache file found at {self.aqi_cache_file}")
            return {}

        try:
            with open(self.aqi_cache_file, 'r') as f:
                cache_data = json.load(f)

            cache = {}
            for key_str, entry in cache_data.items():
                lat, lon = map(float, key_str.split(','))
                cache[(lat, lon)] = {
                    'data': entry['data'],
                    'timestamp': datetime.fromisoformat(entry['timestamp']),
                }

            logger.debug(f"Loaded {len(cache)} entries from air-quality cache file")
            return cache

        except (json.JSONDecodeError, KeyError, ValueError) as e:
            logger.warning(f"Error loading air-quality cache file: {e}. Starting with empty cache.")
            return {}

    def _save_aqi_cache(self):
        """Save the air-quality cache to JSON file (parallel to _save_cache)."""
        try:
            # Snapshot under the lock: iterating while another thread inserts
            # raised RuntimeError and the save was silently lost (#666).
            with self._cache_lock:
                cache_data = {
                    f"{lat},{lon}": {
                        'data': entry['data'],
                        'timestamp': entry['timestamp'].isoformat(),
                    }
                    for (lat, lon), entry in self.aqi_cache.items()
                }

            if not self._write_cache_file(self.aqi_cache_file, cache_data):
                return

            logger.debug(f"Saved {len(cache_data)} entries to air-quality cache file")

        except Exception as e:
            logger.error(f"Error saving air-quality cache file: {e}")

    def _evict_oldest_aqi_if_needed(self) -> None:
        """Bound air-quality cache size regardless of TTL (parallel to _evict_oldest_if_needed)."""
        overflow = len(self.aqi_cache) - self.max_cache_entries
        if overflow <= 0:
            return
        oldest_keys = sorted(self.aqi_cache.keys(), key=lambda k: self.aqi_cache[k]['timestamp'])[:overflow]
        for key in oldest_keys:
            del self.aqi_cache[key]
        logger.debug(f"Evicted {overflow} oldest air-quality cache entries "
                     f"(cache size capped at {self.max_cache_entries})")

    def _find_cached_aqi(self, lat: float, lon: float) -> Optional[Dict]:
        """Find cached air-quality data for a nearby location (if not expired)."""
        now = datetime.now()

        with self._cache_lock:
            for cache_key, cache_entry in list(self.aqi_cache.items()):
                cache_lat, cache_lon = cache_key

                cache_age = now - cache_entry['timestamp']
                if cache_age > timedelta(hours=self.aqi_cache_duration_hours):
                    self.aqi_cache.pop(cache_key, None)
                    logger.debug(f"Removed expired air-quality cache for ({cache_lat:.4f}, {cache_lon:.4f}) "
                               f"- age: {cache_age.total_seconds()/3600:.1f} hours")
                    continue

                distance_km = geodesic((lat, lon), (cache_lat, cache_lon)).km
                if distance_km <= self.cache_radius_km:
                    cache_age_min = cache_age.total_seconds() / 60
                    logger.debug(f"Using cached air quality from ({cache_lat:.4f}, {cache_lon:.4f}) "
                               f"for ({lat:.4f}, {lon:.4f}) - {distance_km:.2f}km away, "
                               f"{cache_age_min:.1f} min old")
                    return cache_entry['data']

            return None

    def get_air_quality(self, lat: float, lon: float, save_cache: bool = True) -> Optional[Dict]:
        """
        Get current air quality (US AQI) for a location, with radius+TTL caching
        (see _find_cached_aqi) mirroring get_current_conditions.

        Uses Open-Meteo's free Air Quality API (no key required) — a separate
        service/host from the main forecast API, so it has its own base URL and
        cache rather than reusing self.cache.

        Args:
            lat: Latitude
            lon: Longitude
            save_cache: Whether to persist the cache to disk immediately after this
                fetch (see get_current_conditions for why a caller might pass False).

        Returns:
            Dict with 'aqi' (US AQI, 0-500), 'pm2_5', 'pm10', 'timestamp', or None
            if unavailable.
        """
        cached = self._find_cached_aqi(lat, lon)
        if cached:
            return cached

        try:
            params = {
                'latitude': lat,
                'longitude': lon,
                'current': 'us_aqi,pm2_5,pm10',
                'timezone': 'auto',
            }

            with self._limited_call():
                response = self.session.get(self.aqi_base_url, params=params, timeout=10)
                response.raise_for_status()
                data = response.json()

            if 'current' not in data:
                return None

            current = data['current']
            aqi_data = {
                'timestamp': current.get('time'),
                'aqi': current.get('us_aqi'),
                'pm2_5': current.get('pm2_5'),
                'pm10': current.get('pm10'),
                'lat': lat,
                'lon': lon,
            }

            logger.info(f"Fetched air quality for ({lat:.4f}, {lon:.4f}): US AQI {aqi_data['aqi']}")

            with self._cache_lock:
                self.aqi_cache[(lat, lon)] = {
                    'data': aqi_data,
                    'timestamp': datetime.now(),
                }
                self._evict_oldest_aqi_if_needed()

            if save_cache:
                self._save_aqi_cache()

            return aqi_data

        except (requests.exceptions.RequestException, TimeoutError) as e:
            logger.error(f"Error fetching air quality: {e}")
            return None

    def get_current_conditions(self, lat: float, lon: float, save_cache: bool = True) -> Optional[Dict]:
        """
        Get current weather conditions for a location (with caching).

        Args:
            lat: Latitude
            lon: Longitude
            save_cache: Whether to persist the cache to disk immediately after this
                fetch. Callers making several fetches back-to-back (e.g. get_route_weather)
                should pass False and call _save_cache() once at the end instead.

        Returns:
            Dictionary with current conditions or None if unavailable
        """
        # Check cache first
        cached = self._find_cached_weather(lat, lon)
        if cached:
            return cached
        
        try:
            params = {
                'latitude': lat,
                'longitude': lon,
                'current': 'temperature_2m,apparent_temperature,relative_humidity_2m,'
                          'precipitation,weather_code,'
                          'wind_speed_10m,wind_direction_10m,wind_gusts_10m',
                'wind_speed_unit': 'kmh',
                'timezone': 'auto'
            }

            with self._limited_call():
                response = self.session.get(self.base_url, params=params, timeout=10)
                response.raise_for_status()
                data = response.json()

            if 'current' not in data:
                return None

            current = data['current']

            wind_dir = current.get('wind_direction_10m')
            weather_code = current.get('weather_code')
            conditions = {
                'timestamp': current.get('time'),
                'temp_c': current.get('temperature_2m'),
                'feels_like_c': current.get('apparent_temperature'),
                'wind_speed_kph': current.get('wind_speed_10m'),
                'wind_gust_kph': current.get('wind_gusts_10m'),
                'wind_direction_deg': wind_dir,
                'wind_direction_cardinal': WeatherFetcher.degrees_to_cardinal(wind_dir) if wind_dir is not None else 'N/A',
                'humidity': current.get('relative_humidity_2m'),
                'precipitation_mm': current.get('precipitation'),
                'conditions': WeatherFetcher.weather_code_to_conditions(weather_code),
                'lat': lat,
                'lon': lon
            }
            
            logger.info(f"Fetched weather for ({lat:.4f}, {lon:.4f}): "
                       f"Wind {conditions['wind_speed_kph']:.1f} km/h from {conditions['wind_direction_deg']}°")
            
            # Cache the result with timestamp
            with self._cache_lock:
                self.cache[(lat, lon)] = {
                    'data': conditions,
                    'timestamp': datetime.now()
                }
                self._evict_oldest_if_needed()

            if save_cache:
                self._save_cache()

            return conditions

        except (requests.exceptions.RequestException, TimeoutError) as e:
            logger.error(f"Error fetching weather conditions: {e}")
            return None
    
    def get_hourly_forecast(self, lat: float, lon: float,
                           hours: int = 24) -> Optional[List[Dict]]:
        """
        Get hourly weather forecast.

        Args:
            lat: Latitude
            lon: Longitude
            hours: Number of hours to forecast (default 24)

        Returns:
            List of hourly forecasts or None if unavailable
        """
        forecast_days = min((hours // 24) + 1, 7)
        now = datetime.now()
        memo_key = (round(lat, 3), round(lon, 3), forecast_days, now.date())
        memo = self._hourly_memo.get(memo_key)
        if memo and now - memo[0] < _HOURLY_MEMO_TTL:
            return [dict(f) for f in memo[1][:hours]]

        try:
            params = {
                'latitude': lat,
                'longitude': lon,
                'hourly': 'temperature_2m,wind_speed_10m,wind_direction_10m,'
                         'wind_gusts_10m,precipitation_probability',
                'wind_speed_unit': 'kmh',
                'timezone': 'auto',
                'forecast_days': forecast_days
            }

            with self._limited_call():
                response = self.session.get(self.base_url, params=params, timeout=10)
                response.raise_for_status()
                data = response.json()

            if 'hourly' not in data:
                return None

            hourly = data['hourly']
            forecasts = []

            # Parse every returned hour (not just `hours`) so the memo can serve a
            # later call asking for more hours within the same forecast_days window.
            for i in range(len(hourly['time'])):
                forecast = {
                    'timestamp': hourly['time'][i],
                    'temp_c': hourly['temperature_2m'][i],
                    'wind_speed_kph': hourly['wind_speed_10m'][i],
                    'wind_gust_kph': hourly['wind_gusts_10m'][i],
                    'wind_direction_deg': hourly['wind_direction_10m'][i],
                    'precipitation_prob': hourly['precipitation_probability'][i]
                }
                forecasts.append(forecast)

            self._hourly_memo = {
                k: v for k, v in self._hourly_memo.items()
                if now - v[0] < _HOURLY_MEMO_TTL
            }
            if len(self._hourly_memo) >= _HOURLY_MEMO_MAX_ENTRIES:
                self._hourly_memo.clear()
            self._hourly_memo[memo_key] = (now, forecasts)

            return [dict(f) for f in forecasts[:hours]]

        except (requests.exceptions.RequestException, TimeoutError) as e:
            logger.error(f"Error fetching hourly forecast: {e}")
            return None

    def get_daily_forecast(self, lat: float, lon: float, days: int = 7,
                            save_cache: bool = True) -> Optional[List[Dict]]:
        """
        Get daily weather forecast for up to 7 days (cached — see _find_cached_forecast).

        Unlike get_current_conditions, this previously had no caching at all: every
        call — regardless of caller (PlannerService scoring dozens of rides per
        forecast day, /api/weather/forecast) — hit the
        Open-Meteo API fresh. That's what let a single planner recommendations
        request fire hundreds of redundant identical calls (#554).

        Args:
            lat: Latitude
            lon: Longitude
            days: Number of days to forecast (default 7, max 7)
            save_cache: Whether to persist the cache to disk immediately after this
                fetch. Callers making several fetches back-to-back should pass False
                and call _save_forecast_cache() once at the end instead.

        Returns:
            List of daily forecasts or None if unavailable
        """
        days = min(days, 7)

        cached = self._find_cached_forecast(lat, lon, days)
        if cached is not None:
            return cached

        try:
            params = {
                'latitude': lat,
                'longitude': lon,
                'daily': 'temperature_2m_max,temperature_2m_min,precipitation_sum,'
                        'precipitation_probability_max,wind_speed_10m_max,wind_direction_10m_dominant',
                'wind_speed_unit': 'kmh',
                'timezone': 'auto',
                'forecast_days': days
            }

            with self._limited_call():
                response = self.session.get(self.base_url, params=params, timeout=10)
                response.raise_for_status()
                data = response.json()

            if 'daily' not in data:
                return None

            daily = data['daily']
            forecasts = []

            for i in range(min(days, len(daily['time']))):
                forecast = {
                    'date': daily['time'][i],
                    'temp_max_c': daily['temperature_2m_max'][i],
                    'temp_min_c': daily['temperature_2m_min'][i],
                    'precipitation_sum_mm': daily['precipitation_sum'][i],
                    'precipitation_prob_max': daily['precipitation_probability_max'][i],
                    'wind_speed_max_kph': daily['wind_speed_10m_max'][i],
                    'wind_direction_dominant_deg': daily['wind_direction_10m_dominant'][i]
                }
                forecasts.append(forecast)

            logger.info(f"Fetched {len(forecasts)}-day forecast for ({lat:.4f}, {lon:.4f})")

            with self._cache_lock:
                self.forecast_cache[(lat, lon)] = {
                    'data': forecasts,
                    'days': len(forecasts),
                    'timestamp': datetime.now(),
                }
                self._evict_oldest_forecast_if_needed()
            if save_cache:
                self._save_forecast_cache()

            return forecasts

        except (requests.exceptions.RequestException, TimeoutError) as e:
            logger.error(f"Error fetching daily forecast: {e}")
            return None
    
    def get_route_weather(self, coordinates: List[Tuple[float, float]]) -> Dict:
        """
        Get weather conditions along a route.
        
        Args:
            coordinates: List of (lat, lon) tuples representing the route
            
        Returns:
            Dictionary with weather data for the route
        """
        if not coordinates:
            return {}
        
        # Sample weather at start, middle, and end of route
        sample_points = [
            coordinates[0],  # Start
            coordinates[len(coordinates) // 2],  # Middle
            coordinates[-1]  # End
        ]
        
        weather_samples = []
        for lat, lon in sample_points:
            conditions = self.get_current_conditions(lat, lon, save_cache=False)
            if conditions:
                weather_samples.append(conditions)

        if weather_samples:
            self._save_cache()

        if not weather_samples:
            logger.warning("No weather data available for route")
            return {}
        
        # Average the weather conditions
        wind_dir_avg = np.mean([w['wind_direction_deg'] for w in weather_samples if w.get('wind_direction_deg') is not None]) if any(w.get('wind_direction_deg') is not None for w in weather_samples) else 0
        avg_conditions = {
            'timestamp': weather_samples[0]['timestamp'],
            'temp_c': np.mean([w['temp_c'] for w in weather_samples if w.get('temp_c') is not None]) if any(w.get('temp_c') is not None for w in weather_samples) else 0,
            'wind_speed_kph': np.mean([w['wind_speed_kph'] for w in weather_samples if w.get('wind_speed_kph') is not None]) if any(w.get('wind_speed_kph') is not None for w in weather_samples) else 0,
            'wind_gust_kph': np.mean([w['wind_gust_kph'] for w in weather_samples if w.get('wind_gust_kph') is not None]) if any(w.get('wind_gust_kph') is not None for w in weather_samples) else 0,
            'wind_direction_deg': wind_dir_avg,
            'wind_direction_cardinal': WeatherFetcher.degrees_to_cardinal(float(wind_dir_avg)),
            'humidity': np.mean([w['humidity'] for w in weather_samples if w.get('humidity') is not None]) if any(w.get('humidity') is not None for w in weather_samples) else 0,
            'precipitation_mm': np.mean([w['precipitation_mm'] for w in weather_samples if w.get('precipitation_mm') is not None]) if any(w.get('precipitation_mm') is not None for w in weather_samples) else 0,
            'samples': len(weather_samples)
        }
        
        logger.info(f"Route weather: {avg_conditions['wind_speed_kph']:.1f} km/h wind "
                   f"from {avg_conditions['wind_direction_deg']:.0f}°")
        
        return avg_conditions
    
    @staticmethod
    def weather_code_to_conditions(code: Optional[int]) -> str:
        """Map WMO weather interpretation code to a human-readable conditions string."""
        if code is None:
            return 'Unknown'
        if code == 0:
            return 'Clear Sky'
        if code in (1, 2, 3):
            return ('Mainly Clear', 'Partly Cloudy', 'Overcast')[code - 1]
        if code in (45, 48):
            return 'Foggy'
        if code in (51, 53, 55):
            return 'Drizzle'
        if code in (61, 63, 65):
            return 'Rain'
        if code in (71, 73, 75, 77):
            return 'Snow'
        if code in (80, 81, 82):
            return 'Rain Showers'
        if code in (85, 86):
            return 'Snow Showers'
        if code in (95, 96, 99):
            return 'Thunderstorm'
        return 'Unknown'

    @staticmethod
    def degrees_to_cardinal(degrees: float) -> str:
        """
        Convert wind direction in degrees to cardinal direction.
        
        Args:
            degrees: Wind direction in degrees (0-360)
            
        Returns:
            Cardinal direction string (N, NNE, NE, etc.)
        """
        directions = ['N', 'NNE', 'NE', 'ENE', 'E', 'ESE', 'SE', 'SSE',
                     'S', 'SSW', 'SW', 'WSW', 'W', 'WNW', 'NW', 'NNW']
        index = round(degrees / 22.5) % 16
        return directions[index]
    
class WindImpactCalculator:
    """Calculates the impact of wind on cycling routes."""
    
    @staticmethod
    def calculate_bearing(coord1: Tuple[float, float], 
                         coord2: Tuple[float, float]) -> float:
        """
        Calculate bearing between two coordinates.
        
        Args:
            coord1: (lat, lon) of first point
            coord2: (lat, lon) of second point
            
        Returns:
            Bearing in degrees (0-360)
        """
        lat1, lon1 = np.radians(coord1)
        lat2, lon2 = np.radians(coord2)
        
        dlon = lon2 - lon1
        
        x = np.sin(dlon) * np.cos(lat2)
        y = np.cos(lat1) * np.sin(lat2) - np.sin(lat1) * np.cos(lat2) * np.cos(dlon)
        
        bearing = np.degrees(np.arctan2(x, y))
        bearing = (bearing + 360) % 360
        
        return bearing
    
    @staticmethod
    def calculate_wind_component(wind_speed: float, wind_direction: float,
                                travel_direction: float) -> Dict[str, float]:
        """
        Calculate headwind/tailwind and crosswind components.
        
        Args:
            wind_speed: Wind speed in km/h
            wind_direction: Wind direction in degrees (where wind is coming FROM)
            travel_direction: Travel direction in degrees
            
        Returns:
            Dictionary with headwind (positive = against, negative = with)
            and crosswind components
        """
        # Calculate relative wind angle
        # Wind direction is where wind comes FROM
        # If wind is from North (0°) and you're traveling North (0°), that's a headwind
        # The angle between wind direction and travel direction tells us the component
        relative_angle = (wind_direction - travel_direction) % 360
        
        # Normalize to -180 to 180 for easier interpretation
        if relative_angle > 180:
            relative_angle -= 360
        
        # Convert to radians
        angle_rad = np.radians(relative_angle)
        
        # Calculate components
        # cos(0°) = 1 (direct headwind), cos(180°) = -1 (direct tailwind)
        headwind = wind_speed * np.cos(angle_rad)  # Positive = headwind, negative = tailwind
        crosswind = abs(wind_speed * np.sin(angle_rad))
        
        return {
            'headwind_kph': headwind,
            'crosswind_kph': crosswind,
            'relative_angle': relative_angle
        }
    
    def analyze_route_wind_impact(self, coordinates: List[Tuple[float, float]],
                                  wind_speed: float, wind_direction: float,
                                  sample_rate: int = 10) -> Dict:
        """
        Analyze wind impact along entire route.
        
        Uses caching to avoid recalculating for the same route/wind combination.
        Uses coordinate sampling to reduce computation time while maintaining accuracy.
        
        Args:
            coordinates: List of (lat, lon) tuples
            wind_speed: Wind speed in km/h
            wind_direction: Wind direction in degrees
            sample_rate: Analyze every Nth coordinate (default: 10 for 90% reduction)
            
        Returns:
            Dictionary with wind impact analysis
        """
        if len(coordinates) < 2:
            return {}
        
        # Create cache key from coordinates and wind conditions
        coords_str = str(coordinates)
        cache_key = hashlib.sha256(
            f"{coords_str}_{wind_speed}_{wind_direction}_{sample_rate}".encode()
        ).hexdigest()
        
        # Check if we have cached result
        if hasattr(self, '_wind_analysis_cache'):
            if cache_key in self._wind_analysis_cache:
                return self._wind_analysis_cache[cache_key]
        else:
            self._wind_analysis_cache = {}
        
        headwinds = []
        crosswinds = []
        segment_distances = []
        
        # Sample coordinates for performance (analyze every Nth point)
        # Always include first and last coordinates
        sampled_indices = list(range(0, len(coordinates) - 1, sample_rate))
        if sampled_indices[-1] != len(coordinates) - 2:
            sampled_indices.append(len(coordinates) - 2)
        
        # Analyze sampled segments
        for i in sampled_indices:
            coord1 = coordinates[i]
            coord2 = coordinates[i + 1]
            
            # Calculate segment bearing
            bearing = self.calculate_bearing(coord1, coord2)
            
            # Calculate wind components
            components = self.calculate_wind_component(
                wind_speed, wind_direction, bearing
            )
            
            # Calculate segment distance
            distance = geodesic(coord1, coord2).km
            
            headwinds.append(components['headwind_kph'])
            crosswinds.append(components['crosswind_kph'])
            segment_distances.append(distance)
        
        # Calculate weighted averages
        total_distance = sum(segment_distances)
        
        if total_distance > 0:
            avg_headwind = sum(h * d for h, d in zip(headwinds, segment_distances)) / total_distance
            avg_crosswind = sum(c * d for c, d in zip(crosswinds, segment_distances)) / total_distance
        else:
            avg_headwind = 0
            avg_crosswind = 0
        
        # Estimate time penalty (rough approximation based on cycling research)
        # Headwind: ~1.5% slower per 1 km/h headwind
        # Crosswind: ~0.5% slower per 1 km/h crosswind
        # Tailwind: ~1% faster per 1 km/h tailwind (but less efficient than headwind penalty)
        if avg_headwind > 0:
            time_penalty_pct = avg_headwind * 1.5 + avg_crosswind * 0.5
        else:
            time_penalty_pct = avg_headwind * 1.0 + avg_crosswind * 0.5
        
        # Determine wind favorability
        if avg_headwind < -5:
            favorability = 'favorable'
        elif avg_headwind > 5:
            favorability = 'unfavorable'
        else:
            favorability = 'neutral'
        
        result = {
            'avg_headwind_kph': avg_headwind,
            'avg_crosswind_kph': avg_crosswind,
            'max_headwind_kph': max(headwinds) if headwinds else 0,
            'max_crosswind_kph': max(crosswinds) if crosswinds else 0,
            'time_penalty_pct': time_penalty_pct,
            'wind_favorability': favorability,
            'estimated_time_impact_min': 0  # Will be calculated based on route duration
        }
        
        # Cache the result
        self._wind_analysis_cache[cache_key] = result
        
        return result


