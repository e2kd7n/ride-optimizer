"""
Analysis Service - Core route analysis and data processing.

This service orchestrates the main analysis workflow:
- Fetching activities from Strava
- Analyzing routes and grouping similar routes
- Processing long rides
- Managing data freshness and caching
"""

import json
import os
import tempfile
import threading
from src.secure_logger import SecureLogger
from pathlib import Path
from typing import List, Dict, Any, Optional, Tuple
from datetime import datetime

from src.data_fetcher import StravaDataFetcher, Activity, local_start_sort_key
from src.route_analyzer import RouteAnalyzer, RouteGroup
from src.long_ride_analyzer import LongRideAnalyzer, LongRide
from src.location_finder import LocationFinder, Location
from src.config_manager import ConfigManager
from app.services.weather_service import WeatherService

logger = SecureLogger(__name__)


def _analysis_workers(default: int = 2) -> int:
    """Worker-process count for route analysis, capped by ANALYSIS_N_WORKERS.

    Memory-constrained deployments (the Pi container) set ANALYSIS_N_WORKERS=1
    so analysis never forks extra copies of the numpy stack.
    """
    try:
        return max(1, int(os.getenv('ANALYSIS_N_WORKERS', default)))
    except (TypeError, ValueError):
        return default


class AnalysisService:
    """
    Service for core route analysis and data processing.
    
    This service provides a clean interface for:
    - Running full analysis (fetch + analyze)
    - Getting analysis status and freshness
    - Accessing analyzed data (route groups, long rides)
    - Managing cache and data lifecycle
    """
    
    def __init__(self, weather_service: Optional['WeatherService'] = None):
        """
        Initialize analysis service.

        Args:
            weather_service: Optional pre-built WeatherService instance for dependency injection
        """
        self.config = ConfigManager.get_instance()

        from src.json_storage import JSONStorage
        self.storage = JSONStorage()
        self._cache_loaded = False
        self._cache_lock = threading.Lock()

        self._strava_client = None
        self._data_fetcher = None
        self._cache_fetcher = None

        # Only set during a run (in the analysis process, #657); readers go
        # through _activity_list(), which falls back to the worker's shared
        # copy of activities.json (#655).
        self._activities: Optional[List[Activity]] = None
        self._activities_count: int = 0
        self._route_groups: Optional[List[RouteGroup]] = None
        self._long_rides: Optional[List[LongRide]] = None
        self._home_location: Optional[Location] = None
        self._work_location: Optional[Location] = None
        self._last_analysis_time: Optional[datetime] = None
        self.weather_service = weather_service or WeatherService()
    
    def _ensure_authenticated(self):
        """
        Ensure Strava client is authenticated (lazy initialization).
        
        This method is called only when we need to fetch fresh data from Strava.
        For read-only operations on cached data, authentication is not required.
        
        Returns:
            Authenticated Strava client
            
        Raises:
            ValueError: If authentication fails
        """
        if self._strava_client is None:
            from src.auth_secure import get_authenticated_client
            logger.info("Authenticating with Strava (lazy initialization)...")
            self._strava_client = get_authenticated_client(self.config)
            self._data_fetcher = StravaDataFetcher(self._strava_client, self.config)
            logger.info("Authentication successful")
        
        return self._strava_client
    
    @property
    def data_fetcher(self):
        """Get data fetcher, ensuring authentication first."""
        if self._data_fetcher is None:
            self._ensure_authenticated()
        return self._data_fetcher

    @property
    def cache_fetcher(self):
        """Data fetcher for local cache reads/writes only — never touches Strava.

        load_cached_activities/load_cached_gear/cache_activities only use the
        local files, so they must keep working when the Strava token can't be
        refreshed (Strava API access is inactive). Going through
        ``data_fetcher`` made every gear read and every Garmin sync do a
        blocking Strava token refresh first, and fail when it failed.
        """
        if self._data_fetcher is not None:
            return self._data_fetcher
        if self._cache_fetcher is None:
            self._cache_fetcher = StravaDataFetcher(None, self.config)
        return self._cache_fetcher
    
    def _load_from_cache(self):
        """
        Load analysis results from JSON cache.
        
        This allows the service to serve cached data without requiring
        Strava authentication. Called automatically on first data access.
        """
        if self._cache_loaded:
            return
        # On a cold boot the healthcheck, status probes and page loads all
        # arrive before the first load finishes; without the lock each one
        # parsed the ~50MB route cache in parallel and pushed the Pi into swap.
        with self._cache_lock:
            if self._cache_loaded:
                return
            self._read_cache()

    def _read_cache(self):
        logger.info("Loading analysis data from cache...")
        
        try:
            # Load analysis status
            status_data = self.storage.read('analysis_status.json', default={})
            
            if status_data.get('last_analysis'):
                self._last_analysis_time = datetime.fromisoformat(status_data['last_analysis'])
            
            # Load route groups
            routes_data = self.storage.read('route_groups.json', default={})
            if routes_data.get('route_groups'):
                try:
                    self._route_groups = [
                        self._deserialize_route_group(rg)
                        for rg in routes_data['route_groups']
                    ]
                    logger.info(f"Loaded {len(self._route_groups)} route groups from cache")
                except Exception as deser_err:
                    logger.warning(f"Could not deserialize route groups (stale format?): {deser_err}")
                    self._route_groups = routes_data['route_groups']
                
                # Extract home and work locations from route groups metadata
                if routes_data.get('home_location'):
                    home_data = routes_data['home_location']
                    self._home_location = Location(
                        lat=home_data['lat'],
                        lon=home_data['lon'],
                        name=home_data.get('name', 'Home'),
                        activity_count=home_data.get('activity_count', 0)
                    )
                    logger.info(f"Loaded home location: {self._home_location.name}")
                
                if routes_data.get('work_location'):
                    work_data = routes_data['work_location']
                    self._work_location = Location(
                        lat=work_data['lat'],
                        lon=work_data['lon'],
                        name=work_data.get('name', 'Work'),
                        activity_count=work_data.get('activity_count', 0)
                    )
                    logger.info(f"Loaded work location: {self._work_location.name}")
            
            # Load long rides
            long_rides_data = self.storage.read('long_rides.json', default={})
            if long_rides_data.get('long_rides'):
                try:
                    self._long_rides = [
                        self._deserialize_long_ride(lr)
                        for lr in long_rides_data['long_rides']
                    ]
                    logger.info(f"Loaded {len(self._long_rides)} long rides from cache")
                except Exception as deser_err:
                    logger.warning(f"Could not deserialize long rides (stale format?): {deser_err}")
                    self._long_rides = long_rides_data['long_rides']
            
            # Activities themselves come from the shared cache (#655).
            self._activities_count = status_data.get('activities_count') or 0
            if self._activities_count:
                logger.info(f"Cache contains {self._activities_count} activities")
            
            self._cache_loaded = True
            logger.info("Cache loaded successfully")
            
        except Exception as e:
            logger.warning(f"Failed to load cache: {e}")
            self._cache_loaded = True  # Mark as loaded to avoid retry loops
    
    def _save_to_cache(self):
        """
        Save analysis results to JSON cache.
        
        Called after successful analysis to persist results for offline access.
        """
        logger.info("Saving analysis results to cache...")
        
        try:
            # Save analysis status
            status_data = {
                'last_analysis': self._last_analysis_time.isoformat() if self._last_analysis_time else None,
                'activities_count': len(self._activities) if self._activities else 0,
                'route_groups_count': len(self._route_groups) if self._route_groups else 0,
                'long_rides_count': len(self._long_rides) if self._long_rides else 0,
                'has_data': bool(self._activities and self._route_groups)
            }
            self.storage.write('analysis_status.json', status_data)
            
            # Save route groups with locations
            if self._route_groups:
                routes_data = {
                    'route_groups': [self._serialize_route_group(rg) for rg in self._route_groups],
                    'updated_at': datetime.now().isoformat()
                }
                
                # Add home and work locations to route groups cache
                if self._home_location:
                    routes_data['home_location'] = {
                        'lat': self._home_location.lat,
                        'lon': self._home_location.lon,
                        'name': self._home_location.name,
                        'activity_count': self._home_location.activity_count
                    }
                
                if self._work_location:
                    routes_data['work_location'] = {
                        'lat': self._work_location.lat,
                        'lon': self._work_location.lon,
                        'name': self._work_location.name,
                        'activity_count': self._work_location.activity_count
                    }
                
                self.storage.write('route_groups.json', routes_data)
            
            # Save long rides
            if self._long_rides:
                long_rides_data = {
                    'long_rides': [self._serialize_long_ride(lr) for lr in self._long_rides],
                    'updated_at': datetime.now().isoformat()
                }
                self.storage.write('long_rides.json', long_rides_data)
            
            logger.info("Cache saved successfully")
            
        except Exception as e:
            logger.error(f"Failed to save cache: {e}", exc_info=True)
    
    def _serialize_route(self, route) -> Dict[str, Any]:
        """Serialize a Route object to a JSON-compatible dict."""
        return {
            'activity_id': route.activity_id,
            'direction': route.direction,
            'coordinates': route.coordinates,
            'distance': route.distance,
            'duration': route.duration,
            'elevation_gain': route.elevation_gain,
            'timestamp': route.timestamp,
            'average_speed': route.average_speed,
            'activity_name': getattr(route, 'activity_name', ''),
            'is_plus_route': getattr(route, 'is_plus_route', False),
        }

    def _serialize_route_group(self, route_group: RouteGroup) -> Dict[str, Any]:
        """Serialize RouteGroup to JSON-compatible dict."""
        return {
            'id': route_group.id,
            'direction': route_group.direction,
            'routes': [self._serialize_route(r) for r in route_group.routes],
            'representative_route': self._serialize_route(route_group.representative_route),
            'frequency': route_group.frequency,
            'name': route_group.name,
            'is_plus_route': getattr(route_group, 'is_plus_route', False),
            'difficulty': getattr(route_group, 'difficulty', 'Easy'),
        }

    def _deserialize_route(self, data: Dict[str, Any]):
        """Deserialize a Route from a dict."""
        from src.route_analyzer import Route
        return Route(
            activity_id=data['activity_id'],
            direction=data['direction'],
            coordinates=[tuple(c) for c in data.get('coordinates', [])],
            distance=data['distance'],
            duration=data['duration'],
            elevation_gain=data['elevation_gain'],
            timestamp=data['timestamp'],
            average_speed=data['average_speed'],
            activity_name=data.get('activity_name', ''),
            is_plus_route=data.get('is_plus_route', False),
        )

    def _deserialize_route_group(self, data: Dict[str, Any]):
        """Deserialize a RouteGroup from a dict."""
        routes = [self._deserialize_route(r) for r in data.get('routes', [])]
        rep = self._deserialize_route(data['representative_route'])
        return RouteGroup(
            id=data['id'],
            direction=data['direction'],
            routes=routes,
            representative_route=rep,
            frequency=data['frequency'],
            name=data.get('name'),
            is_plus_route=data.get('is_plus_route', False),
            difficulty=data.get('difficulty', 'Easy'),
        )

    def _serialize_long_ride(self, long_ride: LongRide) -> Dict[str, Any]:
        """Serialize LongRide to JSON-compatible dict."""
        return {
            'activity_id': long_ride.activity_id,
            'name': long_ride.name,
            'coordinates': long_ride.coordinates,
            'distance': long_ride.distance,
            'duration': long_ride.duration,
            'elevation_gain': long_ride.elevation_gain,
            'timestamp': long_ride.timestamp,
            'average_speed': long_ride.average_speed,
            'start_location': list(long_ride.start_location),
            'end_location': list(long_ride.end_location),
            'is_loop': long_ride.is_loop,
            'type': long_ride.type,
            'uses': getattr(long_ride, 'uses', 1),
            'activity_ids': getattr(long_ride, 'activity_ids', None),
            'activity_dates': getattr(long_ride, 'activity_dates', None),
            'activity_names': getattr(long_ride, 'activity_names', None),
            'part_of': list(getattr(long_ride, 'part_of', None) or []),
            'contains': list(getattr(long_ride, 'contains', None) or []),
        }

    def _deserialize_long_ride(self, data: Dict[str, Any]):
        """Deserialize a LongRide from a dict."""
        from src.long_ride_analyzer import LongRide as LR
        return LR(
            activity_id=data['activity_id'],
            name=data['name'],
            coordinates=[tuple(c) for c in data.get('coordinates', [])],
            distance=data['distance'],
            duration=data['duration'],
            elevation_gain=data['elevation_gain'],
            timestamp=data['timestamp'],
            average_speed=data['average_speed'],
            start_location=tuple(data['start_location']),
            end_location=tuple(data['end_location']),
            is_loop=data['is_loop'],
            type=data['type'],
            uses=data.get('uses', 1),
            activity_ids=data.get('activity_ids'),
            activity_dates=data.get('activity_dates'),
            activity_names=data.get('activity_names'),
            part_of=data.get('part_of') or [],
            contains=data.get('contains') or [],
        )

    def _run_preview_analysis(self, preview_acts: List[Activity]) -> None:
        """Best-effort grouping pass over the first few activities.

        Runs in a throwaway cache dir: with the default cache/ dir its
        force_reanalysis deleted the real route groups cache and replaced it with
        groups for these few rides, which the full run then built on (#612).
        """
        lf = LocationFinder(preview_acts, self.config)
        h, w = lf.identify_home_work()
        with tempfile.TemporaryDirectory(prefix='ride_preview_') as tmp:
            ra = RouteAnalyzer(activities=preview_acts, home=h, work=w,
                               config=self.config, force_reanalysis=True,
                               n_workers=_analysis_workers(),
                               enable_geocoding=False, cache_dir=tmp)
            ra.group_similar_routes()

    _PUBLISHED_FIELDS = ('_activities', '_route_groups', '_long_rides',
                         '_home_location', '_work_location', '_last_analysis_time')

    def run_full_analysis(self, force_refresh: bool = False, skip_strava_fetch: bool = False,
                          after: Optional[datetime] = None, before: Optional[datetime] = None,
                          on_progress=None, stop_check=None) -> Dict[str, Any]:
        """Run the analysis; on stop or error, keep the previous results (#663).

        The steps assign route groups, locations and long rides to ``self`` as
        they go (and the preview step writes partial groups), so a run that is
        stopped mid-grouping or fails used to leave partial results in memory,
        which the caller then published to CommuteService/PlannerService.
        """
        previous = {name: getattr(self, name) for name in self._PUBLISHED_FIELDS}
        result = self._run_full_analysis(force_refresh, skip_strava_fetch, after, before,
                                         on_progress, stop_check)
        if not isinstance(result, dict) or result.get('status') in ('stopped', 'error'):
            for name, value in previous.items():
                setattr(self, name, value)
        elif self._activities is not None:
            self._activities_count = len(self._activities)
        return result

    def _activity_list(self) -> List[Activity]:
        """This run's activities, else the worker's shared parsed copy of
        activities.json (read-only; see app/api/activity_cache.py)."""
        if self._activities is not None:
            return self._activities
        from app.api.activity_cache import load_cached_activities
        return load_cached_activities()

    def _run_full_analysis(self, force_refresh: bool = False, skip_strava_fetch: bool = False,
                           after: Optional[datetime] = None, before: Optional[datetime] = None,
                           on_progress=None, stop_check=None) -> Dict[str, Any]:
        """
        Run complete analysis workflow.

        Steps:
        1. Fetch activities from Strava (or load from cache)
        2. Find home and work locations
        3. Analyze and group routes
        4. Analyze long rides
        5. Cache results

        Args:
            force_refresh: If True, bypass cache and re-fetch data from Strava
            skip_strava_fetch: If True, load cached activities as-is without any Strava call
            on_progress: Optional callable(**kwargs) for live status updates
            stop_check: Optional callable() → bool; returns True when caller wants early exit
        """
        def _notify(**kwargs):
            if on_progress:
                try:
                    on_progress(**kwargs)
                except Exception:
                    pass

        def _should_stop():
            return stop_check is not None and stop_check()

        logger.info(f"Starting full analysis (force_refresh={force_refresh}, skip_strava_fetch={skip_strava_fetch})")
        errors = []

        try:
            # Step 1: Fetch or load activities
            if skip_strava_fetch:
                _notify(phase='loading', label='Loading cached activities…')
                cache_path = Path('data/cache/activities.json')
                if not cache_path.exists():
                    return {
                        'status': 'error',
                        'message': 'No cached activities found. Use "Fetch new Strava data" to download activities first.',
                        'activities_count': 0,
                        'route_groups_count': 0,
                        'long_rides_count': 0,
                        'analysis_time': datetime.now().isoformat(),
                        'data_freshness': 'unknown',
                        'errors': ['No cached activities'],
                    }
                logger.info("Loading activities from local cache (no Strava auth required)...")
                with open(cache_path) as f:
                    raw = json.load(f)
                    acts = raw['activities'] if isinstance(raw, dict) else raw
                    self._activities = [Activity.from_dict(a) for a in acts]
            else:
                _notify(phase='fetching', fetched=0, label='Connecting to Strava…')
                logger.info("Fetching activities from Strava...")

                def _fetch_cb(count):
                    _notify(phase='fetching', fetched=count,
                            label=f'Fetching from Strava… {count:,} activities so far')

                try:
                    self._activities = self.data_fetcher.fetch_activities(
                        use_cache=not force_refresh,
                        after=after,
                        before=before,
                        progress_callback=_fetch_cb,
                        merge_cache=True,
                    )
                except Exception as fetch_err:
                    # Strava unreachable / auth revoked / API access ended:
                    # analyze what's already cached rather than failing the
                    # whole run (the daily cron job would otherwise error out
                    # every night once the 365-day cache window lapses).
                    cached = self.cache_fetcher.load_cached_activities()
                    if not cached:
                        raise
                    logger.warning(
                        f"Strava fetch failed ({fetch_err}); analyzing "
                        f"{len(cached)} cached activities instead"
                    )
                    errors.append(f"Strava fetch failed, used cached activities: {fetch_err}")
                    self._activities = cached
            logger.info(f"Loaded {len(self._activities)} activities")
            
            if not self._activities:
                return {
                    'status': 'error',
                    'message': 'No activities found',
                    'activities_count': 0,
                    'route_groups_count': 0,
                    'long_rides_count': 0,
                    'analysis_time': datetime.now().isoformat(),
                    'data_freshness': 'unknown',
                    'errors': ['No activities available for analysis']
                }

            total = len(self._activities)

            # Preview: best-effort pipeline on first ~10 activities after a live Strava fetch.
            # Gives the user something to look at while the full analysis runs.
            if not skip_strava_fetch:
                preview_n = min(10, total)
                _notify(phase='processing_preview', fetched=total, preview_count=preview_n,
                        label=f'Processing first {preview_n} of {total:,} activities for preview…')
                try:
                    self._run_preview_analysis(self._activities[:preview_n])
                    logger.info(f"Preview analysis complete on {preview_n} activities")
                except Exception as exc:
                    logger.warning(f"Preview analysis skipped ({exc})")
                _notify(preview_ready=True, preview_count=preview_n,
                        label=f'Preview ready — {total:,} activities fetched, '
                              f'processing {total - preview_n:,} more…')

            # Step 2: Find locations (full dataset)
            _notify(phase='processing', fetched=total,
                    label=f'Detecting your home and work locations…')
            logger.info("Finding home and work locations...")
            location_finder = LocationFinder(self._activities, self.config)
            self._home_location, self._work_location = location_finder.identify_home_work()
            logger.info(f"Home: {self._home_location.name}, Work: {self._work_location.name}")

            # Step 3: Analyze routes
            _notify(phase='processing', fetched=total, routes_done=0, routes_total=0,
                    label=f'Grouping {total:,} activities into routes…')
            logger.info("Analyzing and grouping routes...")

            _grouping_start = datetime.now()
            _eta_smoothed = None

            def _route_progress(done, route_total, direction,
                                comparisons_done=0, comparisons_estimated=0):
                nonlocal _eta_smoothed
                elapsed = (datetime.now() - _grouping_start).total_seconds()
                # Base ETA on comparisons (linear in time) rather than routes
                # consumed (front-loaded — first pivot is the most expensive).
                if comparisons_done > 0 and comparisons_estimated > comparisons_done:
                    raw_eta = elapsed / comparisons_done * (comparisons_estimated - comparisons_done)
                elif done > 0 and route_total > done:
                    raw_eta = elapsed / done * (route_total - done)
                else:
                    raw_eta = None
                if raw_eta is not None:
                    alpha = 0.15
                    _eta_smoothed = raw_eta if _eta_smoothed is None else (
                        alpha * raw_eta + (1 - alpha) * _eta_smoothed
                    )
                eta = int(_eta_smoothed) if _eta_smoothed is not None else None
                pct = int(done / route_total * 100) if route_total > 0 else 0
                _notify(
                    phase='grouping',
                    routes_done=done,
                    routes_total=route_total,
                    eta_secs=eta,
                    label=f'Grouping routes… {done}/{route_total} ({pct}%)'
                    + (f' — {eta // 60}m {eta % 60}s remaining' if eta is not None else ''),
                )

            route_analyzer = RouteAnalyzer(
                activities=self._activities,
                home=self._home_location,
                work=self._work_location,
                config=self.config,
                force_reanalysis=force_refresh,
                n_workers=_analysis_workers(),
                progress_callback=_route_progress,
                stop_check=stop_check,
            )

            self._route_groups = route_analyzer.group_similar_routes()
            logger.info(f"Found {len(self._route_groups)} route groups")

            if _should_stop():
                return {'status': 'stopped', 'activities_count': total,
                        'route_groups_count': len(self._route_groups),
                        'long_rides_count': 0, 'errors': []}

            # Step 4: Analyze long rides
            _notify(phase='long_rides', fetched=total, label='Analyzing long rides…')
            logger.info("Analyzing long rides...")
            long_ride_analyzer = LongRideAnalyzer(
                activities=self._activities,
                config=self.config
            )

            # Get commute activities from route groups
            commute_activity_ids = set()
            for group in self._route_groups:
                for route in group.routes:
                    commute_activity_ids.add(route.activity_id)

            commute_activities = [
                a for a in self._activities
                if a.id in commute_activity_ids
            ]

            _, long_ride_activities = long_ride_analyzer.classify_activities(commute_activities)

            def _long_ride_progress(**kwargs):
                _notify(phase='long_rides', fetched=total, **kwargs)

            self._long_rides = long_ride_analyzer.group_similar_rides(
                long_ride_activities, on_progress=_long_ride_progress)
            logger.info(f"Found {len(self._long_rides)} unique long rides")

            # Step 5: Update analysis time and persist results
            self._last_analysis_time = datetime.now()
            self._save_to_cache()

            return {
                'status': 'success',
                'message': 'Analysis completed successfully',
                'activities_count': total,
                'route_groups_count': len(self._route_groups),
                'long_rides_count': len(self._long_rides),
                'analysis_time': self._last_analysis_time.isoformat(),
                'data_freshness': 'fresh',
                'errors': errors
            }
            
        except Exception as e:
            logger.error(f"Analysis failed: {e}", exc_info=True)
            return {
                'status': 'error',
                'message': f'Analysis failed: {str(e)}',
                'activities_count': len(self._activities) if self._activities else 0,
                'route_groups_count': 0,
                'long_rides_count': 0,
                'analysis_time': datetime.now().isoformat(),
                'data_freshness': 'unknown',
                'errors': [str(e)]
            }
    
    def get_analysis_status(self) -> Dict[str, Any]:
        """
        Get current analysis status without running analysis.
        
        Returns:
            Dictionary with status information:
            {
                'has_data': bool,
                'last_analysis': str | None (ISO format),
                'activities_count': int,
                'route_groups_count': int,
                'long_rides_count': int,
                'data_age_hours': float | None,
                'is_stale': bool
            }
        """
        # Load cached data if not already loaded
        self._load_from_cache()
        
        # Check if we have route groups (primary indicator of data)
        has_data = (self._route_groups is not None and len(self._route_groups) > 0)
        
        data_age_hours = None
        is_stale = True
        
        if self._last_analysis_time:
            age = datetime.now() - self._last_analysis_time
            data_age_hours = age.total_seconds() / 3600
            # Consider data stale after 24 hours
            is_stale = data_age_hours > 24
        
        return {
            'has_data': has_data,
            'last_analysis': self._last_analysis_time.isoformat() if self._last_analysis_time else None,
            'activities_count': len(self._activities) if self._activities else self._activities_count,
            'route_groups_count': len(self._route_groups) if self._route_groups else 0,
            'long_rides_count': len(self._long_rides) if self._long_rides else 0,
            'data_age_hours': data_age_hours,
            'is_stale': is_stale
        }
    
    def get_route_groups(self) -> List[RouteGroup]:
        """
        Get analyzed route groups.
        
        Returns:
            List of RouteGroup objects, or empty list if no analysis has been run
        """
        self._load_from_cache()
        return self._route_groups if self._route_groups else []
    
    def get_long_rides(self) -> List[LongRide]:
        """
        Get analyzed long rides.
        
        Returns:
            List of LongRide objects, or empty list if no analysis has been run
        """
        self._load_from_cache()
        return self._long_rides if self._long_rides else []
    
    def get_activities(self) -> List[Activity]:
        """
        Get all activities.
        
        Returns:
            List of Activity objects (shared; don't mutate), or empty list if
            no data has been fetched
        """
        return self._activity_list()

    def find_group_rides_for_day(self, target_weekday: int,
                                 min_duration_minutes: int = 0,
                                 limit: int = 5) -> List[Dict[str, Any]]:
        """
        Find recurring non-commute rides for a specific day of week.

        Looks at historical activities, groups by name similarity on the
        target weekday, and returns the most frequent patterns.

        Args:
            target_weekday: 0=Monday .. 6=Sunday
            min_duration_minutes: Minimum ride duration to consider
            limit: Max results to return

        Returns:
            List of dicts with ride pattern info, sorted by frequency
        """
        import re

        self._load_from_cache()
        # The worker never holds _activities (the analysis runs in its own
        # process, #657), so this used to see no rides at all (#655).
        activities = self._activity_list()

        commute_directions = set()
        if self._route_groups:
            for rg in self._route_groups:
                commute_directions.add(rg.direction)

        min_duration_s = min_duration_minutes * 60

        day_rides = []
        for a in activities:
            if not a.start_date or a.type not in ('Ride', 'GravelRide', 'EBikeRide'):
                continue
            try:
                dt = datetime.fromisoformat(a.start_date.replace('Z', '+00:00'))
            except (ValueError, AttributeError):
                continue
            if dt.weekday() != target_weekday:
                continue
            if a.moving_time < min_duration_s:
                continue
            day_rides.append(a)

        if not day_rides:
            return []

        # Normalize ride names for grouping
        def normalize(name: str) -> str:
            name = name.lower().strip()
            name = re.sub(r'[#\d/\-]+', '', name)
            name = re.sub(r'\s+', ' ', name).strip()
            return name

        # Group by normalized name
        name_groups: Dict[str, List] = {}
        for a in day_rides:
            key = normalize(a.name)
            if not key or key in ('morning ride', 'afternoon ride', 'evening ride',
                                   'lunch ride', 'ride'):
                continue
            name_groups.setdefault(key, []).append(a)

        if not name_groups:
            return []

        results = []
        for norm_name, rides in sorted(name_groups.items(),
                                        key=lambda x: len(x[1]), reverse=True):
            rides.sort(key=local_start_sort_key, reverse=True)
            latest = rides[0]
            avg_duration = sum(a.moving_time for a in rides) / len(rides)
            avg_distance = sum(a.distance for a in rides) / len(rides)

            results.append({
                'name': latest.name,
                'normalized_name': norm_name,
                'frequency': len(rides),
                'avg_duration_minutes': round(avg_duration / 60),
                'avg_distance_miles': round(avg_distance / 1609.34, 1),
                'latest_date': latest.start_date,
                'latest_activity_id': latest.id,
                'activity_ids': [a.id for a in rides[:10]],
            })

        return results[:limit]

    def get_locations(self) -> Tuple[Optional[Location], Optional[Location]]:
        """
        Get home and work locations.
        
        Returns:
            Tuple of (home_location, work_location), or (None, None) if not found
        """
        self._load_from_cache()
        return (self._home_location, self._work_location)
    

