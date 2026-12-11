"""
Data fetching module.

Handles retrieving and caching activity data from Strava API.

Copyright (c) 2024-2026 e2kd7n
Licensed under the MIT License - see LICENSE file for details.
"""

import json
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional, Dict, Any
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from stravalib.client import Client
from dataclasses import dataclass, asdict


from src.secure_logger import SecureLogger
from src.json_storage import JSONStorage, secure_chmod
from src.config_schema import setting

logger = SecureLogger(__name__)


@dataclass(slots=True)   # ~8k of these live in the worker (#655)
class Activity:
    """Represents a Strava activity."""
    id: int
    name: str
    type: str
    sport_type: Optional[str] = None  # More specific type (e.g., 'GravelRide', 'Ride')
    start_date: Optional[str] = None  # ISO format, UTC
    start_date_local: Optional[str] = None  # ISO format, wall-clock time at the ride's start location
    distance: float = 0.0  # meters
    moving_time: int = 0  # seconds
    elapsed_time: int = 0  # seconds
    total_elevation_gain: float = 0.0  # meters
    start_latlng: Optional[tuple] = None
    end_latlng: Optional[tuple] = None
    polyline: Optional[str] = None  # encoded polyline
    average_speed: float = 0.0  # m/s
    max_speed: float = 0.0  # m/s
    gear_id: Optional[str] = None
    average_heartrate: Optional[float] = None
    max_heartrate: Optional[float] = None
    average_watts: Optional[float] = None
    kilojoules: Optional[float] = None
    suffer_score: Optional[int] = None
    achievement_count: int = 0
    pr_count: int = 0
    kudos_count: int = 0
    source: Optional[str] = None  # 'strava' or 'garmin' — used for cross-source dedup, not persisted before this field existed

    @classmethod
    def from_strava_activity(cls, activity, use_detailed_polyline=False):
        """
        Create Activity from Strava API activity object.
        
        Args:
            activity: Strava activity object
            use_detailed_polyline: If True, use detailed polyline instead of summary
        """
        # Helper function to convert time to seconds
        def to_seconds(time_obj):
            if time_obj is None:
                return 0
            # Handle both timedelta and Duration objects
            if hasattr(time_obj, 'total_seconds'):
                return int(time_obj.total_seconds())
            elif hasattr(time_obj, 'seconds'):
                return int(time_obj.seconds)
            else:
                # Assume it's already an integer
                return int(time_obj)
        
        # Choose polyline based on parameter
        # Detailed polyline is only available from get_activity() endpoint
        # Summary polyline is available from get_activities() list endpoint
        if use_detailed_polyline and activity.map and hasattr(activity.map, 'polyline'):
            polyline_data = activity.map.polyline
        elif activity.map:
            polyline_data = activity.map.summary_polyline
        else:
            polyline_data = None
        
        def _opt_float(val):
            try:
                return float(val) if val is not None else None
            except (TypeError, ValueError):
                return None

        def _opt_int(val):
            try:
                return int(val) if val is not None else None
            except (TypeError, ValueError):
                return None

        return cls(
            id=activity.id,
            name=activity.name,
            type=str(activity.type) if activity.type else "Unknown",
            sport_type=str(getattr(activity.sport_type, 'root', activity.sport_type)) if hasattr(activity, 'sport_type') and activity.sport_type else None,
            start_date=activity.start_date.isoformat() if activity.start_date else None,
            start_date_local=activity.start_date_local.isoformat() if getattr(activity, 'start_date_local', None) else None,
            distance=float(activity.distance) if activity.distance else 0.0,
            moving_time=to_seconds(activity.moving_time),
            elapsed_time=to_seconds(activity.elapsed_time),
            total_elevation_gain=float(activity.total_elevation_gain) if activity.total_elevation_gain else 0.0,
            start_latlng=tuple(activity.start_latlng) if activity.start_latlng else None,
            end_latlng=tuple(activity.end_latlng) if activity.end_latlng else None,
            polyline=polyline_data,
            average_speed=float(activity.average_speed) if activity.average_speed else 0.0,
            max_speed=float(activity.max_speed) if activity.max_speed else 0.0,
            gear_id=str(getattr(activity, 'gear_id', None)) if getattr(activity, 'gear_id', None) else None,
            average_heartrate=_opt_float(getattr(activity, 'average_heartrate', None)),
            max_heartrate=_opt_float(getattr(activity, 'max_heartrate', None)),
            average_watts=_opt_float(getattr(activity, 'average_watts', None)),
            kilojoules=_opt_float(getattr(activity, 'kilojoules', None)),
            suffer_score=_opt_int(getattr(activity, 'suffer_score', None)),
            achievement_count=_opt_int(getattr(activity, 'achievement_count', None)) or 0,
            pr_count=_opt_int(getattr(activity, 'pr_count', None)) or 0,
            kudos_count=_opt_int(getattr(activity, 'kudos_count', None)) or 0,
            source='strava',
        )
    
    @classmethod
    def from_garmin_activity(cls, ga: Dict[str, Any]):
        """Create Activity from a garth activity dict."""
        start_lat = ga.get('startLatitude')
        start_lon = ga.get('startLongitude')
        end_lat = ga.get('endLatitude')
        end_lon = ga.get('endLongitude')

        from src.sport_types import garmin_sport_type

        raw_type = (ga.get('activityType', {}).get('typeKey', '') or '').lower()
        sport_type = garmin_sport_type(raw_type)
        # `type` stays the broad Strava type the analysis code filters on
        # (e.g. mountain biking was, and still is, type 'Ride').
        broad_type = {'MountainBikeRide': 'Ride', 'EMountainBikeRide': 'EBikeRide',
                      'TrailRun': 'Run', 'VirtualRun': 'Run'}.get(sport_type, sport_type)

        return cls(
            id=ga.get('activityId', 0),
            name=ga.get('activityName', 'Garmin Activity'),
            type=broad_type,
            sport_type=sport_type,
            # start_date is UTC everywhere (as Strava's is); Garmin's list
            # payload carries it as startTimeGMT. Only fall back to local
            # time when that's missing (#679).
            start_date=_garmin_utc_iso(ga.get('startTimeGMT')) or ga.get('startTimeLocal'),
            start_date_local=ga.get('startTimeLocal'),
            distance=ga.get('distance', 0.0),
            moving_time=int(ga.get('movingDuration') or ga.get('duration') or 0),
            elapsed_time=int(ga.get('duration', 0)),
            total_elevation_gain=ga.get('elevationGain', 0.0),
            start_latlng=(start_lat, start_lon) if start_lat and start_lon else None,
            end_latlng=(end_lat, end_lon) if end_lat and end_lon else None,
            polyline=None,
            average_speed=ga.get('averageSpeed', 0.0),
            max_speed=ga.get('maxSpeed', 0.0),
            average_heartrate=ga.get('averageHR'),
            max_heartrate=ga.get('maxHR'),
            average_watts=ga.get('avgPower'),
            kilojoules=None,
            source='garmin',
        )

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary."""
        return asdict(self)
    
    @classmethod
    def from_dict(cls, data: Dict[str, Any]):
        """Create Activity from dictionary."""
        # Convert tuples back from lists, handling nested structure from Strava API
        def extract_latlng(latlng_data):
            if not latlng_data:
                return None
            # Handle nested structure: [['root', [lat, lon]]]
            if isinstance(latlng_data, list) and len(latlng_data) > 0:
                if isinstance(latlng_data[0], list) and len(latlng_data[0]) > 1:
                    # Extract from nested structure
                    coords = latlng_data[0][1]
                    if isinstance(coords, list) and len(coords) >= 2:
                        return tuple(coords)
                # Simple list [lat, lon]
                elif len(latlng_data) >= 2 and isinstance(latlng_data[0], (int, float)):
                    return tuple(latlng_data)
            return None
        
        if data.get('start_latlng'):
            data['start_latlng'] = extract_latlng(data['start_latlng'])
        if data.get('end_latlng'):
            data['end_latlng'] = extract_latlng(data['end_latlng'])
        return cls(**data)


def _parse_activity_start(activity: Activity) -> Optional[datetime]:
    """Parse an activity's local start time, tolerant of both Strava's
    ISO-with-'T' format and Garmin's space-separated 'YYYY-MM-DD HH:MM:SS'.

    Returns a naive datetime (tzinfo stripped) since both sources encode
    wall-clock local time — comparing them is only meaningful naive-to-naive.
    """
    value = activity.start_date_local or activity.start_date
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        try:
            dt = datetime.strptime(value, '%Y-%m-%d %H:%M:%S')
        except ValueError:
            return None
    return dt.replace(tzinfo=None)


_HEADER_SCAN_BYTES = 1 << 16


def read_cache_header(path) -> Optional[Dict[str, Any]]:
    """{'timestamp', 'count'} of an activities.json without parsing it (#655).

    Both writers put `timestamp` and `count` ahead of the `activities` list,
    so they are in the first few bytes; checking cache age or size no longer
    parses ~75 MB. Falls back to a full parse when they aren't there. None
    if the file is missing or unreadable.
    """
    try:
        with open(path, 'rb') as f:
            head = f.read(_HEADER_SCAN_BYTES).decode('utf-8', 'ignore')
    except OSError:
        return None
    cut = head.find('"activities"')
    if cut >= 0:
        prefix = head[:cut]
        ts = re.search(r'"timestamp"\s*:\s*"([^"]*)"', prefix)
        count = re.search(r'"count"\s*:\s*(\d+)', prefix)
        if ts and count:
            return {'timestamp': ts.group(1), 'count': int(count.group(1))}
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if isinstance(data, list):
        return {'timestamp': None, 'count': len(data)}
    return {'timestamp': data.get('timestamp'),
            'count': data.get('count', len(data.get('activities', [])))}


def _garmin_utc_iso(value: Optional[str]) -> Optional[str]:
    """Garmin's 'YYYY-MM-DD HH:MM:SS' GMT time as Strava-style UTC ISO
    ('YYYY-MM-DDTHH:MM:SSZ'), or None if it's missing/unparseable."""
    if not value:
        return None
    try:
        dt = datetime.strptime(str(value).strip()[:19], '%Y-%m-%d %H:%M:%S')
    except ValueError:
        try:
            dt = datetime.fromisoformat(str(value).replace('Z', '+00:00')).replace(tzinfo=None)
        except ValueError:
            return None
    return dt.strftime('%Y-%m-%dT%H:%M:%SZ')


def local_start_sort_key(activity) -> str:
    """Sortable ride-local start, 'YYYY-MM-DDTHH:MM:SS' ('' if unknown).

    Sorting on the raw start_date strings mixed Strava's UTC
    '2026-07-01T23:00:00Z' with Garmin's local '2026-07-01 18:00:00' (a
    space sorts before 'T'), so Garmin rides landed out of order (#679).
    The ride-local start is present for both sources.
    """
    value = getattr(activity, 'start_date_local', None) or getattr(activity, 'start_date', None) or ''
    return value.replace(' ', 'T', 1).rstrip('Z')[:19]


def _cache_key(activity) -> tuple:
    """Identity of an activity in the cache: (source, id). Strava and Garmin
    mint IDs independently in overlapping ranges, so the ID alone could let
    a Garmin ride silently replace a Strava one (#679). Activities cached
    before `source` existed are all Strava."""
    return (getattr(activity, 'source', None) or 'strava', activity.id)


def _within_ratio(a: float, b: float, tolerance: float) -> bool:
    """True if `a` and `b` are within `tolerance` fraction of the larger one.

    Two short/near-zero values (e.g. brief indoor efforts) shouldn't fail
    the check just because a tiny absolute difference is a huge ratio.
    """
    larger = max(abs(a or 0), abs(b or 0))
    if larger < 1e-6:
        return True
    return abs((a or 0) - (b or 0)) / larger <= tolerance


def find_cross_source_duplicate(
    candidate: Activity,
    existing_by_id: Dict[int, Activity],
    time_tolerance_seconds: int = 300,
    ratio_tolerance: float = 0.10,
) -> Optional[Activity]:
    """Find an existing activity from a *different* source that likely
    represents the same physical ride as `candidate`.

    Strava and Garmin each mint their own activity IDs, so the same ride
    ingested from both never collides on ID — same-source dedup can't catch
    it. Match on start time + distance + moving time instead. Deliberately
    never considers `name`: ride names are freeform (often a generic default
    like "Morning Ride" from either platform) and are not a reliable key.
    """
    if not candidate.source:
        return None

    candidate_start = _parse_activity_start(candidate)
    if candidate_start is None:
        return None

    for existing in existing_by_id.values():
        if not existing.source or existing.source == candidate.source:
            continue

        existing_start = _parse_activity_start(existing)
        if existing_start is None:
            continue

        if abs((candidate_start - existing_start).total_seconds()) > time_tolerance_seconds:
            continue
        if not _within_ratio(candidate.distance, existing.distance, ratio_tolerance):
            continue
        if not _within_ratio(candidate.moving_time, existing.moving_time, ratio_tolerance):
            continue

        return existing

    return None


class StravaDataFetcher:
    """Fetches and caches activity data from Strava API."""
    
    def __init__(self, client: 'Client', config, use_test_cache: bool = False):
        """
        Initialize data fetcher.
        
        Args:
            client: Authenticated Strava client
            config: Configuration object
            use_test_cache: If True, use test cache instead of production cache
        """
        self.client = client
        self.config = config
        self.use_test_cache = use_test_cache
        
        # Use separate cache paths for test and production data
        if use_test_cache:
            self.cache_path = Path("data/cache/activities_test.json")
            logger.info("Using TEST cache: data/cache/activities_test.json")
        else:
            self.cache_path = Path("data/cache/activities.json")

        # Cross-thread/cross-process locked, atomic access to self.cache_path
        # (#598 follow-up). cache_activities()/backfill_gear_ids() both used
        # to do an unlocked read-modify-write with a plain open()+json.dump()
        # write — a Garmin sync (app/api/integrations_bp.py) and a Strava
        # fetch/backfill landing in the same window could each read the same
        # pre-write state and the second write would silently discard the
        # first's new activities; a reader could also observe a torn/partial
        # file mid-write. JSONStorage.update() holds one exclusive lock
        # across the whole read-modify-write and writes via temp-file+rename.
        # _storage/_cache_filename are properties (below), not attributes
        # set here, so reassigning self.cache_path after construction (as
        # the test suite's fixtures do, pointing it at a tmp_path) keeps
        # working — nothing would notice a stale attribute captured at
        # __init__ time.
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)

    @property
    def _storage(self) -> JSONStorage:
        return JSONStorage(data_dir=str(self.cache_path.parent))

    @property
    def _cache_filename(self) -> str:
        return self.cache_path.name

    def fetch_activities(self, limit: Optional[int] = None,
                        after: Optional[datetime] = None,
                        before: Optional[datetime] = None,
                        use_cache: bool = True,
                        progress_callback=None,
                        merge_cache: bool = True) -> List[Activity]:
        """
        Fetch activities from Strava API.

        Args:
            limit: Maximum number of activities to fetch (default from config or 500)
            after: Only fetch activities after this date
            before: Only fetch activities before this date
            use_cache: If True, check cache first and return cached data if valid (default: True)
            progress_callback: Optional callable(fetched_count) called after each activity

        Returns:
            List of Activity objects
        """
        if limit is None:
            limit = setting(self.config, 'data_fetching.max_activities')
        
        # Check cache first if enabled and no date filters specified
        if use_cache and not after and not before:
            if self.is_cache_valid():
                print("\n" + "="*70)
                print("💾 USING CACHED ACTIVITIES")
                print("="*70)
                cached_activities = self.load_cached_activities()
                cache_age_days = self._get_cache_age_days()
                print(f"Cache age: {cache_age_days:.1f} days")
                print(f"Total activities in cache: {len(cached_activities)}")
                print("="*70 + "\n")
                logger.info(f"Using valid cache with {len(cached_activities)} activities (age: {cache_age_days:.1f} days)")
                return cached_activities
            else:
                if self.cache_path.exists():
                    cache_age_days = self._get_cache_age_days()
                    print("\n" + "="*70)
                    print("⚠️  CACHE EXPIRED")
                    print("="*70)
                    print(f"Cache age: {cache_age_days:.1f} days")
                    print(f"Max cache age: {setting(self.config, 'data_fetching.cache_duration_days')} days")
                    print("Fetching fresh data from Strava...")
                    print("="*70 + "\n")
                    logger.info(f"Cache expired (age: {cache_age_days:.1f} days), fetching from Strava")
        
        # Print fetch parameters
        print("\n" + "="*70)
        print("📥 FETCHING ACTIVITIES FROM STRAVA")
        print("="*70)
        print(f"Max activities to fetch: {limit}")
        if after and before:
            print(f"Date range: {after.date()} to {before.date()}")
        elif after:
            print(f"Fetching activities after: {after.date()}")
        elif before:
            print(f"Fetching activities before: {before.date()}")
        else:
            print("Fetching most recent activities")
        print("="*70 + "\n")
        
        logger.info(f"Fetching up to {limit} activities from Strava...")
        
        activities = []
        earliest_date = None
        latest_date = None
        
        try:
            strava_activities = self.client.get_activities(limit=limit, after=after, before=before)
            
            processed_count = 0
            for activity in strava_activities:
                    try:
                        act = Activity.from_strava_activity(activity)
                        
                        # If before date specified, filter activities (make before timezone-aware for comparison)
                        if before and act.start_date:
                            act_date = datetime.fromisoformat(act.start_date.replace('Z', '+00:00'))
                            # Make before date timezone-aware (UTC) for comparison
                            from datetime import timezone
                            before_aware = before.replace(tzinfo=timezone.utc)
                            if act_date > before_aware:
                                continue  # Skip activities after the before date
                        
                        activities.append(act)
                        processed_count += 1

                        if progress_callback:
                            progress_callback(processed_count)

                        # Show progress every 100 activities
                        if processed_count % 100 == 0:
                            print(f"  Fetched {processed_count} activities so far...")

                        # Throttle to stay well under Strava's rate limits
                        if processed_count % 30 == 0:
                            time.sleep(2)
                        
                        # Track date range
                        if act.start_date:
                            try:
                                act_date = datetime.fromisoformat(act.start_date.replace('Z', '+00:00'))
                                if earliest_date is None or act_date < earliest_date:
                                    earliest_date = act_date
                                if latest_date is None or act_date > latest_date:
                                    latest_date = act_date
                            except (ValueError, AttributeError) as e:
                                logger.debug(f"Failed to parse activity date: {e}")
                                pass
                                
                    except Exception as e:
                        logger.warning(f"Failed to process activity_id={activity.id}: {e}")
                        continue
            
            # Print fetch results
            print(f"✓ Fetched {len(activities)} activities from Strava")
            if earliest_date and latest_date:
                print(f"  Date range: {earliest_date.date()} to {latest_date.date()}")
            print()
            
            logger.info(f"Fetched {len(activities)} activities")

            # Persist to disk so reanalyze-cached-data mode picks up fresh data
            if activities:
                self.cache_activities(activities, merge=merge_cache)

        except Exception as e:
            logger.error(f"Failed to fetch activities: {e}")
            raise

        return activities
    
    def cache_activities(self, activities: List[Activity], merge: bool = True) -> dict:
        """
        Save activities to cache file.
        
        Args:
            activities: List of Activity objects to cache
            merge: If True, merge with existing cache (default). If False, replace cache.
            
        Returns:
            Dictionary with cache statistics: {
                'new': int,
                'updated': int,
                'total': int,
                'previous_total': int
            }
        """
        stats = {
            'new': 0,
            'updated': 0,
            'total': 0,
            'previous_total': 0,
            'cross_source_duplicates': 0,
        }

        def _mutator(current: Optional[dict]) -> dict:
            # Runs inside JSONStorage's exclusive lock, against whatever is
            # actually on disk *right now* — not a snapshot read before the
            # lock was acquired — so a concurrent writer's changes (e.g. a
            # Garmin sync merging in new activities while this Strava fetch
            # was in flight) are merged against, not silently clobbered.
            if merge and current:
                try:
                    existing_activities = [Activity.from_dict(a) for a in current.get('activities', [])]
                    stats['previous_total'] = len(existing_activities)
                    logger.info(f"Loaded {len(existing_activities)} existing activities from cache")

                    existing_by_id = {_cache_key(act): act for act in existing_activities}

                    # Add new activities, replacing any duplicates. A cross-source
                    # duplicate (same physical ride ingested from a different
                    # source, e.g. a Garmin device that also auto-uploads to
                    # Strava) never shares an ID with its counterpart, so it
                    # always looks "new" by ID alone — catch it via a fuzzy
                    # time/distance/moving-time match before adding it (#557).
                    for act in activities:
                        if _cache_key(act) in existing_by_id:
                            stats['updated'] += 1
                            existing_by_id[_cache_key(act)] = act
                            continue

                        duplicate_of = find_cross_source_duplicate(act, existing_by_id)
                        if duplicate_of is not None:
                            stats['cross_source_duplicates'] += 1
                            logger.info(
                                f"Skipping activity id={act.id} source={act.source}: matches "
                                f"existing id={duplicate_of.id} source={duplicate_of.source} "
                                "(same ride, different source)"
                            )
                            continue

                        stats['new'] += 1
                        existing_by_id[_cache_key(act)] = act

                    merged_activities = list(existing_by_id.values())
                    merged_activities.sort(key=local_start_sort_key, reverse=True)

                    stats['total'] = len(merged_activities)

                    print("="*70)
                    print("💾 CACHE UPDATE SUMMARY")
                    print("="*70)
                    print(f"Previous cache size: {stats['previous_total']} activities")
                    print(f"New activities added: {stats['new']}")
                    print(f"Existing activities updated: {stats['updated']}")
                    if stats['cross_source_duplicates']:
                        print(f"Cross-source duplicates skipped: {stats['cross_source_duplicates']}")
                    print(f"Total cache size: {stats['total']} activities")
                    print(f"Net change: +{stats['total'] - stats['previous_total']} activities")
                    print("="*70 + "\n")

                    logger.info(f"Merged cache: {stats['new']} new, {stats['updated']} updated, "
                                f"{stats['cross_source_duplicates']} cross-source duplicates skipped, "
                                f"{stats['total']} total")
                    final_activities = merged_activities

                except Exception as e:
                    # Never fall back to replacing the cache with just this
                    # batch: with Strava API access gone, the existing cache
                    # can't be re-fetched. Raising aborts the write.
                    logger.error(f"Failed to merge with existing cache: {e}. Cache left untouched.")
                    raise
            elif merge and self.cache_path.exists():
                # JSONStorage.update() passes default=None when the file exists
                # but couldn't be parsed — don't treat that as "no cache" and
                # overwrite a possibly recoverable file with this batch alone.
                raise RuntimeError(
                    f"{self.cache_path} exists but could not be read; refusing to overwrite it"
                )
            else:
                # Not merging or no existing cache
                stats['new'] = len(activities)
                stats['total'] = len(activities)

                print("="*70)
                print("💾 CACHE CREATED")
                print("="*70)
                print(f"Total activities cached: {stats['total']}")
                print("="*70 + "\n")
                final_activities = sorted(activities, key=local_start_sort_key, reverse=True)

            return {
                'timestamp': datetime.now().isoformat(),
                'count': len(final_activities),
                'activities': [act.to_dict() for act in final_activities],
            }

        self._storage.update(self._cache_filename, _mutator, default=None)

        logger.info(f"Cached {stats['total']} activities to {self.cache_path}")

        return stats
    
    def load_cached_activities(self) -> List[Activity]:
        """
        Load activities from cache file.
        
        Returns:
            List of Activity objects
        """
        cache_data = self._storage.read(self._cache_filename)
        if cache_data is None:
            logger.warning("No cache file found")
            return []

        activities = [Activity.from_dict(act) for act in cache_data['activities']]

        logger.info(f"Loaded {len(activities)} activities from cache")
        logger.info(f"Cache timestamp: {cache_data['timestamp']}")

        return activities
    
    def is_cache_valid(self) -> bool:
        """
        Check if cache is still valid based on cache duration.
        
        Returns:
            True if cache is valid, False otherwise
        """
        header = read_cache_header(self.cache_path)
        if not header or not header.get('timestamp'):
            return False

        cache_time = datetime.fromisoformat(header['timestamp'])
        cache_duration = timedelta(days=setting(self.config, 'data_fetching.cache_duration_days'))
        
        return datetime.now() - cache_time < cache_duration
    
    def _get_cache_age_days(self) -> float:
        """
        Get the age of the cache in days.
        
        Returns:
            Age of cache in days, or 0 if cache doesn't exist
        """
        header = read_cache_header(self.cache_path)
        if not header or not header.get('timestamp'):
            return 0.0

        try:
            cache_time = datetime.fromisoformat(header['timestamp'])
            age = datetime.now() - cache_time
            return age.total_seconds() / 86400  # Convert to days
        except Exception as e:
            logger.warning(f"Failed to get cache age: {e}")
            return 0.0
    
    def filter_commute_activities(self, activities: List[Activity]) -> List[Activity]:
        """
        Filter activities to find potential commutes.
        
        Args:
            activities: List of Activity objects
            
        Returns:
            Filtered list of Activity objects
        """
        min_distance = setting(self.config, 'route_filtering.min_distance_km') * 1000  # Convert to meters
        max_distance = setting(self.config, 'route_filtering.max_distance_km') * 1000
        activity_types = setting(self.config, 'route_filtering.activity_types')
        exclude_virtual = setting(self.config, 'route_filtering.exclude_virtual')
        
        # Commute name patterns
        commute_keywords = ['work', 'commute', 'to work', 'from work', 'home from work']
        
        filtered = []
        
        for activity in activities:
            # Check if activity name contains commute keywords
            activity_name_lower = activity.name.lower() if activity.name else ""
            is_commute_name = any(keyword in activity_name_lower for keyword in commute_keywords)
            
            # If it doesn't have a commute-related name, skip it
            if not is_commute_name:
                continue
            
            # Check activity type (more lenient for commutes)
            if activity.type not in activity_types and 'Ride' not in activity.type:
                continue
            
            # Check distance (use wider range for commutes)
            if activity.distance < min_distance or activity.distance > max_distance:
                continue
            
            # Check for GPS data
            if not activity.start_latlng or not activity.end_latlng:
                continue
            
            # Check for polyline
            if not activity.polyline:
                continue
            
            # Exclude virtual rides
            if exclude_virtual and 'virtual' in activity_name_lower:
                continue
            
            filtered.append(activity)
        
        logger.info(f"Filtered {len(filtered)} potential commute activities from {len(activities)} total")
        
        return filtered
    
    # ------------------------------------------------------------------
    # Gear (bikes / shoes) — fetched from the athlete profile
    # ------------------------------------------------------------------

    @property
    def _gear_cache_path(self) -> Path:
        return self.cache_path.parent / 'gear.json'

    # Local, user-edited gear names (#623). Strava's athlete profile can no
    # longer be fetched, so these keep gear readable; they're merged into
    # every load_cached_gear() result, so Reports, activities and chat all
    # pick them up.
    GEAR_NAMES_FILE = 'gear_names.json'
    GEAR_TYPES = ('bike', 'shoe')

    def load_gear_names(self) -> Dict[str, Dict[str, str]]:
        names = self._storage.read(self.GEAR_NAMES_FILE, default={})
        return names if isinstance(names, dict) else {}

    def save_gear_names(self, updates: Dict[str, Dict[str, str]]) -> Dict[str, Dict[str, str]]:
        """Merge ``{gear_id: {'name', 'type'}}``; an empty name removes the entry."""
        def mutate(current):
            names = current if isinstance(current, dict) else {}
            for gear_id, entry in updates.items():
                name = (entry or {}).get('name', '').strip()
                if not name:
                    names.pop(gear_id, None)
                    continue
                names[gear_id] = {'name': name, 'type': entry.get('type') or 'bike'}
            return names
        _, names = self._storage.update(self.GEAR_NAMES_FILE, mutate, default={})
        return names if isinstance(names, dict) else {}

    def fetch_athlete_gear(self) -> Dict[str, Any]:
        """
        Fetch the authenticated athlete's bikes and shoes from Strava and cache.

        Returns:
            Dict with 'bikes' and 'shoes' lists, each item a gear dict.
        """
        try:
            athlete = self.client.get_athlete()
            bikes = []
            for g in (athlete.bikes or []):
                bikes.append({
                    'id': str(g.id),
                    'name': g.name or '',
                    'type': 'bike',
                    'brand_name': getattr(g, 'brand_name', '') or '',
                    'model_name': getattr(g, 'model_name', '') or '',
                    'primary': bool(getattr(g, 'primary', False)),
                    'strava_distance_m': float(g.distance) if g.distance else 0.0,
                })
            shoes = []
            for g in (athlete.shoes or []):
                shoes.append({
                    'id': str(g.id),
                    'name': g.name or '',
                    'type': 'shoe',
                    'brand_name': getattr(g, 'brand_name', '') or '',
                    'model_name': getattr(g, 'model_name', '') or '',
                    'primary': bool(getattr(g, 'primary', False)),
                    'strava_distance_m': float(g.distance) if g.distance else 0.0,
                })
            data = {
                'timestamp': datetime.now().isoformat(),
                'bikes': bikes,
                'shoes': shoes,
            }
            if not bikes and not shoes:
                # #623: an empty profile response (Strava API changes, a
                # token without profile:read_all) wiped a populated cache on
                # 2026-10-01 and every bike fell back to its raw ID. Keep
                # what we had instead.
                previous = self._read_gear_file()
                if previous and (previous.get('bikes') or previous.get('shoes')):
                    logger.warning("Strava returned no gear; keeping the existing gear cache")
                    return {**previous, 'kept_previous': True}
            self._gear_cache_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self._gear_cache_path, 'w') as f:
                json.dump(data, f, indent=2)
            secure_chmod(self._gear_cache_path)
            logger.info(f"Cached {len(bikes)} bikes and {len(shoes)} shoes")
            return data
        except Exception as e:
            logger.error(f"Failed to fetch athlete gear: {e}")
            raise

    def _read_gear_file(self) -> Optional[Dict[str, Any]]:
        if not self._gear_cache_path.exists():
            return None
        try:
            with open(self._gear_cache_path, 'r') as f:
                return json.load(f)
        except Exception as e:
            logger.warning(f"Failed to load gear cache: {e}")
            return None

    def load_cached_gear(self) -> Optional[Dict[str, Any]]:
        """Gear from the Strava cache with local names merged in (#623).

        Returns None only when there is neither a gear cache nor any local
        names. A local name replaces the cached one; a locally named gear ID
        the cache doesn't know is added as its own entry.
        """
        data = self._read_gear_file()
        try:
            local = self.load_gear_names()
        except Exception as e:
            logger.warning(f"Failed to load local gear names: {e}")
            local = {}
        if data is None and not local:
            return None

        data = dict(data or {})
        bikes = [dict(g) for g in data.get('bikes', [])]
        shoes = [dict(g) for g in data.get('shoes', [])]
        seen = set()
        for g in bikes + shoes:
            seen.add(g.get('id'))
            override = local.get(g.get('id'))
            if override and override.get('name'):
                g['name'] = override['name']
                g['name_source'] = 'local'
        for gear_id, override in local.items():
            if gear_id in seen or not override.get('name'):
                continue
            kind = override.get('type') if override.get('type') in self.GEAR_TYPES else 'bike'
            entry = {'id': gear_id, 'name': override['name'], 'type': kind,
                     'brand_name': '', 'model_name': '', 'primary': False,
                     'strava_distance_m': 0.0, 'name_source': 'local'}
            (bikes if kind == 'bike' else shoes).append(entry)
        data['bikes'] = bikes
        data['shoes'] = shoes
        return data

    def backfill_gear_ids(self, progress_callback=None) -> Dict[str, Any]:
        """
        Patch gear_id on cached activities that are missing it, without a full re-fetch.

        Strava's list endpoint returns gear_id on every SummaryActivity, so we page
        through get_activities() and update only the gear_id field for each matching
        cached activity.  200 activities per API page — no per-activity detail calls.

        Returns:
            Dict with 'updated', 'skipped', 'total_cached' counts.
        """
        cache_data = self._storage.read(self._cache_filename)
        if cache_data is None:
            return {'updated': 0, 'skipped': 0, 'total_cached': 0}

        # Strava gear for Strava rows only: a Garmin activity can share the
        # numeric id (#679).
        by_id: Dict[int, dict] = {a['id']: a for a in cache_data.get('activities', [])
                                  if (a.get('source') or 'strava') == 'strava'}
        missing_ids = {aid for aid, a in by_id.items() if not a.get('gear_id')}

        if not missing_ids:
            logger.info("All cached activities already have gear_id — nothing to backfill")
            return {'updated': 0, 'skipped': len(by_id), 'total_cached': len(by_id)}

        logger.info(f"Backfilling gear_id for {len(missing_ids)} of {len(by_id)} cached activities")

        # Collect patches in memory rather than mutating by_id/cache_data
        # directly — this loop pages through Strava (potentially many
        # seconds) with no lock held, so the on-disk cache can legitimately
        # change underneath it (e.g. a concurrent Garmin/Strava fetch adding
        # new activities). The actual merge happens under the storage lock
        # below, against whatever is on disk at that moment.
        gear_updates: Dict[int, str] = {}
        updated = 0
        fetched = 0

        try:
            # Page through list endpoint — gear_id is on SummaryActivity
            for activity in self.client.get_activities(limit=len(by_id) + 50):
                fetched += 1
                aid = activity.id
                raw_gear = getattr(activity, 'gear_id', None)
                gear_id = str(raw_gear) if raw_gear else None

                if aid in by_id and not by_id[aid].get('gear_id') and gear_id:
                    gear_updates[aid] = gear_id
                    updated += 1

                if progress_callback:
                    progress_callback(fetched, updated)

                # Stop once we've covered all activities in the cache
                if fetched >= len(by_id) + 10:
                    break

        except Exception as e:
            logger.error(f"Backfill failed after {fetched} activities: {e}")
            raise

        def _mutator(current: Optional[dict]) -> dict:
            if not current:
                return current
            for act in current.get('activities', []):
                if (act.get('source') or 'strava') != 'strava':
                    continue
                gid = gear_updates.get(act.get('id'))
                if gid and not act.get('gear_id'):
                    act['gear_id'] = gid
            current['timestamp'] = datetime.now().isoformat()
            return current

        self._storage.update(self._cache_filename, _mutator, default=None)

        logger.info(f"Backfill complete: {updated} updated, {fetched} fetched from Strava")
        return {'updated': updated, 'skipped': len(by_id) - updated, 'total_cached': len(by_id)}

    def backfill_full_history(self, page_size: Optional[int] = None,
                               progress_callback=None, stop_check=None) -> Dict[str, Any]:
        """
        Page backward through the account's full Strava history using
        before=, merging each page into the cache.

        A normal fetch_activities() call always returns the *n most recent*
        activities (Strava's list endpoint is newest-first), so an account
        with more lifetime activities than `max_activities` has activities
        that are never reachable through that path — see issue #486. This
        walks backward in time, re-querying with `before` set to the oldest
        start_date seen so far, until Strava returns an empty page (start of
        history reached). It always walks the whole history — a page with
        nothing new doesn't mean everything older is cached.

        This is deliberately a separate, explicit action from the normal
        fetch flow — for a large account it's dozens of paginated calls and
        is slow, so it should be user-triggered, not run on every refresh.

        Returns:
            Dict with 'new_total' (activities added) and 'pages' (API calls made).
        """
        if page_size is None:
            page_size = setting(self.config, 'data_fetching.backfill_page_size')

        oldest_seen: Optional[datetime] = None
        total_new = 0
        total_pages = 0

        print("\n" + "="*70)
        print("📦 FULL HISTORY BACKFILL")
        print("="*70)

        while True:
            if stop_check and stop_check():
                logger.info(f"Backfill stopped by request after {total_pages} pages")
                break

            try:
                batch = list(self.client.get_activities(limit=page_size, before=oldest_seen))
            except Exception as e:
                logger.error(f"Backfill failed after {total_pages} pages: {e}")
                raise

            if not batch:
                logger.info(f"Backfill reached the start of activity history after {total_pages} pages")
                break

            page_activities = [Activity.from_strava_activity(a) for a in batch]
            stats = self.cache_activities(page_activities, merge=True)
            total_pages += 1
            total_new += stats['new']

            page_dates = [
                datetime.fromisoformat(a.start_date.replace('Z', '+00:00'))
                for a in page_activities if a.start_date
            ]
            page_oldest = min(page_dates) if page_dates else None

            if progress_callback:
                progress_callback(total_new, total_pages, page_oldest)

            if page_oldest is None or (oldest_seen is not None and page_oldest >= oldest_seen):
                logger.warning("Backfill page had no older activity to page past — stopping")
                break
            oldest_seen = page_oldest

            # Deliberately no "page had nothing new → caught up" early exit:
            # the cache can have holes deeper in history behind fully-cached
            # pages. That shortcut once left 3,123 of 8,218 activities
            # (2005–2008, most of 2011–2016) unfetched while reporting "done".

            # Throttle to stay well under Strava's rate limits
            time.sleep(2)

        logger.info(f"Backfill complete: {total_new} new activities across {total_pages} pages")
        return {'new_total': total_new, 'pages': total_pages}

