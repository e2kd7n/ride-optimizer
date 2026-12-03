"""
Route Library Service - Route browsing and management.

This service provides access to the route library:
- Browse all routes (commute and long rides)
- Search and filter routes
- Get route details and statistics
- Annotate routes with favorite status (favorites.json is read-only here; there's
  no server-side way to set it - the live favoriting UX is localStorage-based)
"""

import threading
from src.geometry_codec import coords_from
from src.secure_logger import SecureLogger
from typing import Any, Callable, Dict, List, Optional
from datetime import datetime

from src.route_analyzer import RouteGroup
from src.long_ride_analyzer import LongRide
from src.config_manager import ConfigManager
from src.json_storage import JSONStorage

logger = SecureLogger(__name__)


class RouteLibraryService:
    """
    Service for route library access and management.

    Provides:
    - Browse all routes (commute + long rides)
    - Search and filter capabilities
    - Route details
    - Favorite management (JSON-based storage)
    """

    def __init__(self, data_source: Optional[Callable[[], Any]] = None):
        """Initialize route library service.

        Args:
            data_source: Returns the data source (the app's RideRepository,
                or anything with get_route_groups()/get_long_rides(); None).
                When set, routes are read through it on every access instead
                of loading a second copy of route_groups.json / long_rides.json
                (~75MB parsed at 8k activities, which doubled startup memory on
                the Pi). Reading through also means a new analysis run shows
                up here immediately, and a refreshed AnalysisService is picked
                up because the callable is resolved per call. Without it the
                service falls back to reading the cache files itself.
        """
        self.config = ConfigManager.get_instance()
        self.storage = JSONStorage()
        self._data_source = data_source
        self._route_groups: Optional[List[RouteGroup]] = None
        self._long_rides: Optional[List[LongRide]] = None
        self._favorites: set = set()
        self._cache_loaded = False
        self._cache_lock = threading.Lock()
        self._load_favorites()

    def _load_favorites(self):
        """Load favorites from JSON file into memory cache."""
        try:
            data = self.storage.read('favorite_routes.json', default={'routes': [], 'updated_at': None})
            self._favorites = set(data.get('routes', []))
            logger.info(f"Loaded {len(self._favorites)} favorites from JSON storage")
        except Exception as e:
            logger.error(f"Error loading favorites: {e}")
            self._favorites = set()

    def _load_from_cache(self):
        """
        Load route data from JSON cache.

        This allows the service to serve cached data without requiring
        fresh analysis. Called automatically on first data access.
        """
        analysis = self._data_source() if self._data_source else None
        if analysis is not None:
            # Shared objects, not a copy. AnalysisService does its own
            # (locked, once-only) cache load behind these getters.
            self._route_groups = analysis.get_route_groups()
            self._long_rides = analysis.get_long_rides()
            return
        if self._cache_loaded:
            return
        # Same cold-boot race as AnalysisService._load_from_cache.
        with self._cache_lock:
            if self._cache_loaded:
                return
            self._read_cache()

    def _read_cache(self):
        logger.info("Loading route data from cache...")

        try:
            # Load route groups
            routes_data = self.storage.read('route_groups.json', default={})
            if routes_data.get('route_groups'):
                # Store as dict until we implement proper deserialization
                self._route_groups = routes_data['route_groups']
                logger.info(f"Loaded {len(self._route_groups)} route groups from cache")

            # Load long rides
            long_rides_data = self.storage.read('long_rides.json', default={})
            if long_rides_data.get('long_rides'):
                self._long_rides = long_rides_data['long_rides']
                logger.info(f"Loaded {len(self._long_rides)} long rides from cache")

            self._cache_loaded = True
            logger.info("Route cache loaded successfully")

        except Exception as e:
            logger.error(f"Error loading route cache: {e}")
            self._cache_loaded = True  # Mark as loaded to avoid retry loops

    def initialize(self, route_groups: List[RouteGroup], long_rides: List[LongRide]):
        """
        Initialize the library with route data.

        Must be called before accessing routes.

        Args:
            route_groups: List of commute route groups
            long_rides: List of long rides
        """
        logger.info(f"Initializing route library: {len(route_groups)} commute groups, {len(long_rides)} long rides")
        self._route_groups = route_groups
        self._long_rides = long_rides

    def get_all_routes(self,
                      route_type: str = 'all',
                      sort_by: str = 'uses',
                      limit: Optional[int] = None) -> Dict[str, Any]:
        """
        Get all routes with optional filtering and sorting.

        Args:
            route_type: 'all', 'commute', or 'long_ride'
            sort_by: 'uses', 'distance', 'recent', 'name'
            limit: Maximum number of routes to return

        Returns:
            Dictionary with routes:
            {
                'status': 'success' | 'error',
                'routes': List[Dict],
                'total_count': int,
                'filters': {
                    'type': str,
                    'sort_by': str
                }
            }
        """
        # Load cached data if not already loaded
        self._load_from_cache()

        if not self._route_groups and not self._long_rides:
            return {
                'status': 'error',
                'message': 'Route library not initialized',
                'routes': [],
                'total_count': 0
            }

        try:
            routes = []

            # Add commute routes
            if route_type in ['all', 'commute'] and self._route_groups:
                for group in self._route_groups:
                    routes.append(self._format_commute_route(group))

            # Add long rides
            if route_type in ['all', 'long_ride'] and self._long_rides:
                for ride in self._long_rides:
                    routes.append(self._format_long_ride(ride))

            # Sort routes
            routes = self._sort_routes(routes, sort_by)

            # Apply limit
            if limit:
                routes = routes[:limit]

            return {
                'status': 'success',
                'routes': routes,
                'total_count': len(routes),
                'filters': {
                    'type': route_type,
                    'sort_by': sort_by
                }
            }

        except Exception as e:
            logger.error(f"Failed to get routes: {e}", exc_info=True)
            return {
                'status': 'error',
                'message': f'Failed to retrieve routes: {str(e)}',
                'routes': [],
                'total_count': 0
            }

    def search_routes(self, query: str, limit: int = 10) -> Dict[str, Any]:
        """
        Search routes by name or location.

        Args:
            query: Search query string
            limit: Maximum results to return

        Returns:
            Dictionary with search results
        """
        self._load_from_cache()

        if not self._route_groups and not self._long_rides:
            return {
                'status': 'error',
                'message': 'Route library not initialized',
                'results': [],
                'count': 0
            }

        try:
            query_lower = query.lower()
            results = []

            # Search commute routes
            if self._route_groups:
                for group in self._route_groups:
                    name = ((group.get('name') if isinstance(group, dict) else group.name) or '').lower()
                    if query_lower in name:
                        results.append(self._format_commute_route(group))

            # Search long rides
            if self._long_rides:
                for ride in self._long_rides:
                    name = ((ride.get('name') if isinstance(ride, dict) else ride.name) or '').lower()
                    if query_lower in name:
                        results.append(self._format_long_ride(ride))

            # Limit results
            results = results[:limit]

            return {
                'status': 'success',
                'query': query,
                'results': results,
                'count': len(results)
            }

        except Exception as e:
            logger.error(f"Search failed: {e}", exc_info=True)
            return {
                'status': 'error',
                'message': f'Search failed: {str(e)}',
                'results': [],
                'count': 0
            }

    def get_route_by_id(self, route_id: str, route_type: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Get a single route by ID with full detail payload."""
        self._load_from_cache()

        if route_type in (None, 'all', 'commute') and self._route_groups:
            for group in self._route_groups:
                group_id = group.get('id') if isinstance(group, dict) else group.id
                if group_id == route_id:
                    return self._format_commute_route_detailed(group)

        if route_type in (None, 'all', 'long_ride') and self._long_rides:
            for ride in self._long_rides:
                ride_id = str(ride.get('activity_id') if isinstance(ride, dict) else ride.activity_id)
                if ride_id == route_id:
                    if isinstance(ride, dict):
                        return self._format_long_ride_from_dict_detailed(ride)
                    return self._format_long_ride_detailed(ride)

        return None

    def _format_commute_route(self, group) -> Dict[str, Any]:
        """
        Format a commute route group for API response.

        Args:
            group: RouteGroup object or dict from cache
        """
        # Handle both RouteGroup objects and dict from cache
        if isinstance(group, dict):
            rep_route = group['representative_route']
            # Ensure name is never empty or "Unnamed Activity"
            name = group.get('name') or f"Commute Route {group['id']}"
            if name == "Unnamed Activity":
                name = f"Commute Route {group['id']}"

            routes_data = group.get('routes', [])
            last_ridden = max((r.get('timestamp', '') for r in routes_data), default='') if routes_data else ''

            return {
                'id': group['id'],
                'type': 'commute',
                'name': name,
                'direction': group['direction'],
                'distance': rep_route['distance'] / 1000,  # km
                'duration': rep_route['duration'] / 60,  # minutes
                'elevation': rep_route.get('elevation_gain', 0),
                'uses': group['frequency'],
                'is_plus_route': group.get('is_plus_route', False),
                'is_favorite': group['id'] in self._favorites,
                'difficulty': group.get('difficulty', 'Easy'),
                'sport_type': rep_route.get('sport_type', 'Ride'),
                'last_ridden': last_ridden,
            }
        else:
            # RouteGroup object
            rep_route = group.representative_route
            # Ensure name is never empty or "Unnamed Activity"
            name = group.name or f"Commute Route {group.id}"
            if name == "Unnamed Activity":
                name = f"Commute Route {group.id}"

            last_ridden = max((r.timestamp for r in group.routes if r.timestamp), default='') if group.routes else ''

            return {
                'id': group.id,
                'type': 'commute',
                'name': name,
                'direction': group.direction,
                'distance': rep_route.distance / 1000,  # km
                'duration': rep_route.duration / 60,  # minutes
                'elevation': rep_route.elevation_gain,
                'uses': group.frequency,
                'is_plus_route': group.is_plus_route,
                'is_favorite': group.id in self._favorites,
                'difficulty': getattr(group, 'difficulty', 'Easy'),
                'sport_type': getattr(rep_route, 'sport_type', 'Ride'),
                'last_ridden': last_ridden,
            }

    def _get_meaningful_route_name(self, name: str, distance_km: float, timestamp: str, is_loop: bool = False) -> str:
        """
        Generate a meaningful route name with fallback logic.

        Priority:
        1. Use provided name if not "Unnamed Activity"
        2. Generate descriptive name based on route characteristics

        Args:
            name: Original route name
            distance_km: Distance in kilometers
            timestamp: ISO format timestamp
            is_loop: Whether the route is a loop

        Returns:
            Meaningful route name
        """
        # If name exists and is not "Unnamed Activity", use it
        if name and name.strip() and name != "Unnamed Activity":
            return name

        # Generate fallback name
        try:
            date_obj = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
            date_str = date_obj.strftime('%b %d, %Y')
        except (ValueError, TypeError):
            date_str = timestamp[:10] if timestamp else 'Unknown Date'

        route_type = "Loop" if is_loop else "Route"
        return f"{route_type} {distance_km:.1f}km on {date_str}"

    def _format_long_ride(self, ride) -> Dict[str, Any]:
        """
        Format a long ride for API response.

        Args:
            ride: LongRide object or dict from cache
        """
        # Handle both LongRide objects and dict from cache
        if isinstance(ride, dict):
            distance_km = ride['distance'] / 1000  # stored in meters
            duration_min = ride['duration'] / 60   # stored in seconds
            # Generate meaningful name with fallback
            meaningful_name = self._get_meaningful_route_name(
                ride['name'],
                distance_km,
                ride.get('timestamp', ''),
                ride.get('is_loop', False)
            )

            dates = ride.get('activity_dates') or []
            last_ridden = max(dates) if dates else ride.get('timestamp', '')

            return {
                'id': str(ride['activity_id']),
                'type': 'long_ride',
                'name': meaningful_name,
                'distance': distance_km,
                'duration': duration_min,
                'elevation': ride.get('elevation_gain', 0),
                'uses': ride.get('uses', 1),
                'is_loop': ride.get('is_loop', False),
                'is_favorite': str(ride['activity_id']) in self._favorites,
                'difficulty': ride.get('difficulty', 'Easy'),
                'sport_type': ride.get('type', 'Ride'),
                'last_ridden': last_ridden,
            }
        else:
            # LongRide object
            # Generate meaningful name with fallback
            meaningful_name = self._get_meaningful_route_name(
                ride.name,
                ride.distance_km,
                ride.timestamp,
                ride.is_loop
            )

            dates = ride.activity_dates or []
            last_ridden = max(dates) if dates else (ride.timestamp or '')

            return {
                'id': str(ride.activity_id),
                'type': 'long_ride',
                'name': meaningful_name,
                'distance': ride.distance_km,
                'duration': ride.duration_hours * 60,  # minutes
                'elevation': ride.elevation_gain,
                'uses': ride.uses,
                'is_loop': ride.is_loop,
                'is_favorite': str(ride.activity_id) in self._favorites,
                'difficulty': getattr(ride, 'difficulty', 'Easy'),
                'sport_type': ride.type,
                'last_ridden': last_ridden,
            }

    def _format_commute_route_detailed(self, group) -> Dict[str, Any]:
        """Format detailed commute route information."""
        base = self._format_commute_route(group)

        # Handle both dict and RouteGroup objects
        if isinstance(group, dict):
            routes_data = group.get('routes', [])
            rep_route = group.get('representative_route', {})
            coordinates = coords_from(rep_route)

            base.update({
                'routes': [
                    {
                        'activity_id': r.get('activity_id'),
                        'distance': r.get('distance', 0) / 1000,
                        'duration': r.get('duration', 0) / 60,
                        'elevation': r.get('elevation_gain', 0),
                        'timestamp': r.get('timestamp'),
                        'average_speed': r.get('average_speed', 0) * 3.6,  # km/h
                        'activity_name': r.get('activity_name', '')
                    }
                    for r in routes_data
                ],
                'coordinates': coordinates
            })
        else:
            # RouteGroup object
            base.update({
                'routes': [
                    {
                        'activity_id': r.activity_id,
                        'distance': r.distance / 1000,
                        'duration': r.duration / 60,
                        'elevation': r.elevation_gain,
                        'timestamp': r.timestamp,
                        'average_speed': r.average_speed * 3.6,  # km/h
                        'activity_name': r.activity_name
                    }
                    for r in group.routes
                ],
                'coordinates': group.representative_route.coordinates
            })

        return base

    def _format_long_ride_detailed(self, ride: LongRide) -> Dict[str, Any]:
        """Format detailed long ride information."""
        base = self._format_long_ride(ride)
        base.update({
            'coordinates': ride.coordinates,
            'start_location': list(ride.start_location),
            'end_location': list(ride.end_location),
            'average_speed': ride.average_speed * 3.6,  # km/h
            'activity_ids': ride.activity_ids,
            'activity_dates': ride.activity_dates,
            'activity_names': ride.activity_names,
            'ride_type': ride.type,
            # Same keys as the from-dict path, so the detail payload doesn't
            # depend on which form the ride came in.
            'weather': getattr(ride, 'weather', None),
            'difficulty': getattr(ride, 'difficulty', None),
        })
        return base

    def _format_long_ride_from_dict_detailed(self, ride: Dict[str, Any]) -> Dict[str, Any]:
        """Format detailed long ride information from cached dict data."""
        base = self._format_long_ride(ride)
        base.update({
            'coordinates': coords_from(ride),
            'start_location': ride.get('start_location'),
            'end_location': ride.get('end_location'),
            'average_speed': ride.get('average_speed', 0) * 3.6 if ride.get('average_speed') else 0,
            'activity_ids': ride.get('activity_ids', []),
            'activity_dates': ride.get('activity_dates', []),
            'activity_names': ride.get('activity_names', []),
            'ride_type': ride.get('type'),
            'weather': ride.get('weather'),
            'difficulty': ride.get('difficulty')
        })
        return base

    def _sort_routes(self, routes: List[Dict[str, Any]], sort_by: str) -> List[Dict[str, Any]]:
        """Sort routes by specified criteria."""
        if sort_by == 'uses':
            return sorted(routes, key=lambda r: r['uses'], reverse=True)
        elif sort_by == 'distance':
            return sorted(routes, key=lambda r: r['distance'], reverse=True)
        elif sort_by == 'name':
            return sorted(routes, key=lambda r: r['name'])
        else:  # 'recent' or default
            return routes
