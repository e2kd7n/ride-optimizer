"""
RideRepository: the app's data layer (#686).

Owns everything the web app reads about the rider's history, from local files
only — it never talks to Strava:

- activities: the worker's one parsed copy of data/cache/activities.json
  (app/api/activity_cache.py, #655);
- the analysis outputs (route groups, long rides, home/work locations,
  analysis status) from data/analysis_status.json, route_groups.json and
  long_rides.json, reloaded when any of those files changes;
- gear and gear names, through a cache-only StravaDataFetcher.

AnalysisService used to be this role in practice, reached through by
RouteLibrary, Commute, Planner, the blueprints and the chat tools, and its
`data_fetcher` property forced a Strava token refresh on a plain read.
AnalysisService now only runs analyses (in their own process, #657) and the
Strava fetches; everything that just needs data reads it here.

The method names match AnalysisService's old getters (get_route_groups,
get_locations, ...), so a test double for one fits the other. Returned lists
are shared between threads and callers: treat them as read-only.

This is also the single seam an SQLite store (#131) would replace.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from functools import lru_cache
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.geometry_codec import coords_from, decode_coords, encode_coords
from src.json_storage import JSONStorage
from src.secure_logger import SecureLogger

logger = SecureLogger(__name__)

ANALYSIS_FILES = ('analysis_status.json', 'route_groups.json', 'long_rides.json')
STALE_AFTER_HOURS = 24


# ---------------------------------------------------------------------------
# Deserialising the analysis outputs (shared with AnalysisService)
# ---------------------------------------------------------------------------

class _EncodedTrack:
    """Keeps `coordinates` as an encoded polyline and decodes it on each read.

    A decoded track costs ~100 bytes a point as Python tuples; the encoded
    string ~6. The web worker holds ~1M points of group-member and long-ride
    tracks it only reads one ride at a time (detail views), so it keeps those
    encoded (#693). Representative routes, which every map draws, stay
    decoded. Treat what a read returns as a fresh list.
    """

    @property
    def coordinates(self):
        return decode_coords(self._encoded)

    @coordinates.setter
    def coordinates(self, value):
        self._encoded = value if isinstance(value, str) else encode_coords(value)


@lru_cache(maxsize=None)
def _encoded_class(base):
    return type(f'Stored{base.__name__}', (_EncodedTrack, base), {})


def _track(data: Dict[str, Any], lazy: bool):
    """The coordinates argument: decoded, or (lazy) the encoded polyline."""
    if lazy and isinstance(data.get('polyline'), str):
        return data['polyline']
    return coords_from(data)


def route_from_dict(data: Dict[str, Any], lazy: bool = False):
    """A Route; with `lazy`, one whose track stays encoded until read."""
    from src.route_analyzer import Route
    cls = _encoded_class(Route) if lazy else Route
    return cls(
        activity_id=data['activity_id'],
        direction=data['direction'],
        coordinates=_track(data, lazy),
        distance=data['distance'],
        duration=data['duration'],
        elevation_gain=data['elevation_gain'],
        timestamp=data['timestamp'],
        average_speed=data['average_speed'],
        activity_name=data.get('activity_name', ''),
        is_plus_route=data.get('is_plus_route', False),
    )


def route_group_from_dict(data: Dict[str, Any], lazy: bool = False):
    """A RouteGroup; with `lazy`, member tracks stay encoded (the representative
    route is always decoded)."""
    from src.route_analyzer import RouteGroup
    return RouteGroup(
        id=data['id'],
        direction=data['direction'],
        routes=[route_from_dict(r, lazy) for r in data.get('routes', [])],
        representative_route=route_from_dict(data['representative_route']),
        frequency=data['frequency'],
        name=data.get('name'),
        is_plus_route=data.get('is_plus_route', False),
        difficulty=data.get('difficulty', 'Easy'),
    )


def long_ride_from_dict(data: Dict[str, Any], lazy: bool = False):
    """A LongRide; with `lazy`, one whose track stays encoded until read."""
    from src.long_ride_analyzer import LongRide
    cls = _encoded_class(LongRide) if lazy else LongRide
    return cls(
        activity_id=data['activity_id'],
        name=data['name'],
        coordinates=_track(data, lazy),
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


def _location_from_dict(data: Optional[Dict[str, Any]], default_name: str):
    if not data:
        return None
    from src.location_finder import Location
    return Location(lat=data['lat'], lon=data['lon'],
                    name=data.get('name', default_name),
                    activity_count=data.get('activity_count', 0))


@dataclass(frozen=True)
class AnalysisOutputs:
    """One consistent read of the analysis output files."""
    route_groups: Optional[list] = None
    long_rides: Optional[list] = None
    home_location: Any = None
    work_location: Any = None
    last_analysis_time: Optional[datetime] = None
    activities_count: int = 0


def load_analysis_outputs(storage: JSONStorage, lazy_tracks: bool = False) -> AnalysisOutputs:
    """Read and deserialise the analysis outputs through `storage`.

    `lazy_tracks` keeps group-member and long-ride tracks encoded until read
    (the web worker's RideRepository); the analysis itself wants them decoded.

    A group or ride list in an older format that no longer deserialises is
    kept as raw dicts rather than dropped. Storage errors propagate.
    """
    status = storage.read('analysis_status.json', default={}) or {}
    last = status.get('last_analysis')
    last_time = datetime.fromisoformat(last) if last else None

    routes_data = storage.read('route_groups.json', default={}) or {}
    route_groups = home = work = None
    if routes_data.get('route_groups'):
        try:
            route_groups = [route_group_from_dict(rg, lazy_tracks) for rg in routes_data['route_groups']]
            logger.info(f"Loaded {len(route_groups)} route groups from cache")
        except Exception as e:
            logger.warning(f"Could not deserialize route groups (stale format?): {e}")
            route_groups = routes_data['route_groups']
        home = _location_from_dict(routes_data.get('home_location'), 'Home')
        work = _location_from_dict(routes_data.get('work_location'), 'Work')

    long_data = storage.read('long_rides.json', default={}) or {}
    long_rides = None
    if long_data.get('long_rides'):
        try:
            long_rides = [long_ride_from_dict(lr, lazy_tracks) for lr in long_data['long_rides']]
            logger.info(f"Loaded {len(long_rides)} long rides from cache")
        except Exception as e:
            logger.warning(f"Could not deserialize long rides (stale format?): {e}")
            long_rides = long_data['long_rides']

    return AnalysisOutputs(route_groups=route_groups, long_rides=long_rides,
                           home_location=home, work_location=work,
                           last_analysis_time=last_time,
                           activities_count=status.get('activities_count') or 0)


def analysis_status(route_groups, long_rides, last_analysis_time: Optional[datetime],
                    activities_count: int) -> Dict[str, Any]:
    """The status dict /api/status and the commute wiring report."""
    data_age_hours = None
    is_stale = True
    if last_analysis_time:
        data_age_hours = (datetime.now() - last_analysis_time).total_seconds() / 3600
        is_stale = data_age_hours > STALE_AFTER_HOURS
    return {
        'has_data': bool(route_groups),
        'last_analysis': last_analysis_time.isoformat() if last_analysis_time else None,
        'activities_count': activities_count,
        'route_groups_count': len(route_groups) if route_groups else 0,
        'long_rides_count': len(long_rides) if long_rides else 0,
        'data_age_hours': data_age_hours,
        'is_stale': is_stale,
    }


def _map_view(group) -> Dict[str, Any]:
    if isinstance(group, dict):          # an old-format group kept as a dict
        rep = dict(group.get('representative_route') or {})
        rep['coordinates'] = coords_from(rep)
        return dict(group, representative_route=rep)
    rep = group.representative_route
    return {
        'id': group.id,
        'name': group.name,
        'direction': group.direction,
        'frequency': group.frequency,
        'representative_route': {
            'coordinates': rep.coordinates,
            'distance': rep.distance,
            'duration': rep.duration,
            'elevation_gain': rep.elevation_gain,
            'average_speed': rep.average_speed,
        },
    }


# ---------------------------------------------------------------------------
# Queries over activities
# ---------------------------------------------------------------------------

_GENERIC_RIDE_NAMES = frozenset({'morning ride', 'afternoon ride', 'evening ride', 'lunch ride', 'ride'})


def find_group_rides(activities, target_weekday: int, min_duration_minutes: int = 0,
                     limit: int = 5) -> List[Dict[str, Any]]:
    """Recurring named rides on a weekday (0=Monday), most frequent first.

    Rides are grouped by their name with numbers and punctuation stripped;
    Strava's default names ("Morning Ride", ...) are skipped. The weekday is
    the ride's local one (a Monday-evening ride is Tuesday in UTC).
    """
    from src.data_fetcher import local_start_sort_key

    min_duration_s = min_duration_minutes * 60
    groups: Dict[str, list] = {}
    for a in activities:
        if a.type not in ('Ride', 'GravelRide', 'EBikeRide'):
            continue
        start = local_start_sort_key(a)
        try:
            weekday = datetime.fromisoformat(start).weekday()
        except ValueError:
            continue
        if weekday != target_weekday or (a.moving_time or 0) < min_duration_s:
            continue
        key = re.sub(r'\s+', ' ', re.sub(r'[#\d/\-]+', '', (a.name or '').lower().strip())).strip()
        if not key or key in _GENERIC_RIDE_NAMES:
            continue
        groups.setdefault(key, []).append(a)

    results = []
    for key, rides in sorted(groups.items(), key=lambda kv: len(kv[1]), reverse=True):
        rides.sort(key=local_start_sort_key, reverse=True)
        latest = rides[0]
        results.append({
            'name': latest.name,
            'normalized_name': key,
            'frequency': len(rides),
            'avg_duration_minutes': round(sum(a.moving_time or 0 for a in rides) / len(rides) / 60),
            'avg_distance_miles': round(sum(a.distance or 0 for a in rides) / len(rides) / 1609.34, 1),
            'latest_date': latest.start_date,
            'latest_activity_id': latest.id,
            'activity_ids': [a.id for a in rides[:10]],
        })
    return results[:limit]


# ---------------------------------------------------------------------------
# The repository
# ---------------------------------------------------------------------------

Stamp = Tuple[Optional[Tuple[int, int]], ...]


class RideRepository:
    """Local, read-mostly access to activities, analysis outputs and gear."""

    def __init__(self, data_dir: str = 'data'):
        self.storage = JSONStorage(data_dir)
        self._data_dir = Path(data_dir)
        self._load_lock = threading.Lock()
        # (stamp of ANALYSIS_FILES, outputs) — replaced as a whole, never mutated.
        self._current: Optional[Tuple[Stamp, AnalysisOutputs]] = None
        # (outputs they were built from, map views) — see route_group_dicts().
        self._map_views: Optional[Tuple[AnalysisOutputs, list]] = None
        self._fetcher_lock = threading.Lock()
        self._cache_fetcher = None

    # --- analysis outputs ---

    def _stamp(self) -> Stamp:
        stamps = []
        for name in ANALYSIS_FILES:
            try:
                st = (self._data_dir / name).stat()
                stamps.append((st.st_mtime_ns, st.st_size))
            except OSError:
                stamps.append(None)
        return tuple(stamps)

    def outputs(self) -> AnalysisOutputs:
        """The analysis outputs, re-read when any of their files changes.

        Single-flight: one thread parses (the route cache is tens of MB on the
        Pi) while the others wait for its result.
        """
        stamp = self._stamp()
        current = self._current
        if current is not None and current[0] == stamp:
            return current[1]
        with self._load_lock:
            stamp = self._stamp()
            current = self._current
            if current is not None and current[0] == stamp:
                return current[1]
            logger.info("Loading analysis outputs from cache...")
            try:
                outputs = load_analysis_outputs(self.storage, lazy_tracks=True)
            except Exception as e:
                # Published anyway, so a bad file isn't re-read per request;
                # the next write to it changes the stamp.
                logger.warning(f"Failed to load analysis outputs: {e}")
                outputs = AnalysisOutputs()
            self._current = (stamp, outputs)
            return outputs

    def version(self) -> Stamp:
        """Changes whenever the analysis outputs on disk do."""
        self.outputs()
        return self._current[0]

    def get_route_groups(self) -> list:
        return self.outputs().route_groups or []

    def get_long_rides(self) -> list:
        return self.outputs().long_rides or []

    def get_locations(self) -> tuple:
        out = self.outputs()
        return (out.home_location, out.work_location)

    def get_analysis_status(self) -> Dict[str, Any]:
        out = self.outputs()
        return analysis_status(out.route_groups, out.long_rides,
                               out.last_analysis_time, out.activities_count)

    def route_group_dicts(self) -> list:
        """Route groups as the small dicts the /api/maps endpoints read.

        Built from the same RouteGroup objects as everything else and sharing
        their coordinate lists, instead of a second parse of route_groups.json
        (#656). Rebuilt when the outputs change.
        """
        out = self.outputs()
        views = self._map_views
        if views is not None and views[0] is out:
            return views[1]
        built = [_map_view(g) for g in (out.route_groups or [])]
        self._map_views = (out, built)
        return built

    def get_match_review(self) -> Dict[str, Any]:
        """The uncertain cases the last analysis saw (data/match_review.json,
        #617): ride pairs near the match cut-offs, unclassified rides and
        rides near the detour threshold. Activity IDs and metrics only."""
        data = self.storage.read_cached('match_review.json', default={})
        return data if isinstance(data, dict) else {}

    # --- activities ---

    def get_activities(self) -> list:
        # Resolved per call so tests can swap the module function.
        from app.api import activity_cache
        return activity_cache.load_cached_activities()

    def find_group_rides_for_day(self, target_weekday: int, min_duration_minutes: int = 0,
                                 limit: int = 5) -> List[Dict[str, Any]]:
        return find_group_rides(self.get_activities(), target_weekday,
                                min_duration_minutes, limit)

    # --- gear and local cache writes ---

    @property
    def cache_fetcher(self):
        """A StravaDataFetcher with no client: reads and writes the local
        activity/gear caches only, so it keeps working when the Strava token
        can't be refreshed."""
        if self._cache_fetcher is None:
            with self._fetcher_lock:
                if self._cache_fetcher is None:
                    from src.config_manager import ConfigManager
                    from src.data_fetcher import StravaDataFetcher
                    self._cache_fetcher = StravaDataFetcher(None, ConfigManager.get_instance())
        return self._cache_fetcher

    def get_gear(self):
        return self.cache_fetcher.load_cached_gear()
