"""Statistics API Blueprint.

Routes:
  GET  /api/stats
  GET  /api/stats/gear
  POST /api/stats/refresh-gear
  GET  /api/stats/refresh-gear/status
  POST /api/stats/backfill-gear-ids
  GET  /api/stats/backfill-gear-ids/status
"""

import re
import threading
from datetime import datetime, timedelta
from typing import Dict

from flask import Blueprint, current_app, jsonify, request

from app.extensions import limiter
from app.jobs.job_state import claim_job, job_started
from src.secure_logger import SecureLogger
from src.sport_types import ACTIVITY_CLASSES, activity_class

logger = SecureLogger(__name__)

bp = Blueprint('stats', __name__, url_prefix='/api')


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------

def _load_activities_for_stats():
    """Load raw activities from cache for stats computation.

    Served from the shared mtime-invalidated cache — do not mutate the
    returned list.
    """
    from app.api.activity_cache import load_cached_activities
    return load_cached_activities()


def _activity_class_arg(default='all'):
    """The ?activity_class= query param, or ``default`` when absent/unknown."""
    cls = (request.args.get('activity_class') or '').strip().lower()
    return cls if cls in ACTIVITY_CLASSES else default


def _filter_by_activity_class(activities, cls):
    """Activities in sport class ``cls`` (cycling/running/other); 'all' keeps everything."""
    if cls == 'all':
        return activities
    return [a for a in activities if activity_class(a) == cls]


def _meters_to_miles(m):
    return m * 0.000621371


def _meters_to_feet(m):
    return m * 3.28084


def _ms_to_mph(ms):
    return ms * 2.23694


def _seconds_to_hours(s):
    return s / 3600.0


def _default_speed_mph():
    """Configured fallback average speed (#490), for callers converting a
    duration target to a distance budget when the rider has no ride history
    to average — e.g. the Explore page's duration-based route target."""
    from src.config_manager import ConfigManager
    default_kmh = ConfigManager.get_instance().get('exploration.default_speed_kmh', 18)
    return round(default_kmh * 0.621371, 1)


def _activity_local_start(a):
    """
    Return an activity's start as a naive datetime in the *ride's own*
    local time — i.e. the calendar day/month/year it actually started in,
    regardless of where this server happens to run (issue #496).

    Strava's `start_date_local` carries the wall-clock time at the ride's
    start location, encoded with a spurious UTC/`Z` marker; we take its
    date/time components at face value rather than converting through any
    timezone (converting would re-introduce the server-timezone bug this
    field exists to avoid). Garmin-sourced activities already store local
    wall-clock time in both `start_date` and `start_date_local`.

    Falls back to `start_date` (true UTC) converted via the *server's*
    local timezone for activities cached before `start_date_local` existed
    — an approximation, not a fix, for that older data.
    """
    local = getattr(a, 'start_date_local', None)
    if local:
        return datetime.fromisoformat(local.replace('Z', '+00:00')).replace(tzinfo=None)
    return datetime.fromisoformat(a.start_date.replace('Z', '+00:00')).astimezone().replace(tzinfo=None)


def _activity_local_date_str(a):
    """Return an activity's local calendar date as 'YYYY-MM-DD', or None."""
    if not a.start_date and not getattr(a, 'start_date_local', None):
        return None
    try:
        return _activity_local_start(a).strftime('%Y-%m-%d')
    except (ValueError, AttributeError):
        return None


def _filter_activities_by_period(activities, period):
    """Return activities within the requested period."""
    now = datetime.now()
    if period == 'this_week':
        start = now - timedelta(days=now.weekday())
        start = start.replace(hour=0, minute=0, second=0, microsecond=0)
    elif period == 'this_month':
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    elif period == 'this_year':
        start = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    elif period == 'last_30d':
        start = now - timedelta(days=30)
    elif period == 'last_year':
        start = now.replace(year=now.year - 1, month=1, day=1,
                            hour=0, minute=0, second=0, microsecond=0)
        end = now.replace(year=now.year - 1, month=12, day=31,
                          hour=23, minute=59, second=59, microsecond=0)
        result = []
        for a in activities:
            if not a.start_date:
                continue
            try:
                d = _activity_local_start(a)
                if start <= d <= end:
                    result.append(a)
            except (ValueError, AttributeError):
                pass
        return result
    else:
        # all_time
        return activities

    result = []
    for a in activities:
        if not a.start_date:
            continue
        try:
            d = _activity_local_start(a)
            if d >= start:
                result.append(a)
        except (ValueError, AttributeError):
            pass
    return result


def _compute_speed_distribution(activities):
    """Histogram of average speeds (mph) in 2 mph bins."""
    speeds = [round(_ms_to_mph(a.average_speed), 1)
              for a in activities if a.average_speed and a.average_speed > 0]
    if not speeds:
        return []
    bin_width = 2
    min_bin = int(min(speeds) // bin_width) * bin_width
    max_bin = int(max(speeds) // bin_width) * bin_width + bin_width
    bins = list(range(min_bin, max_bin + bin_width, bin_width))
    counts = [0] * (len(bins) - 1)
    for s in speeds:
        idx = min(int((s - min_bin) // bin_width), len(counts) - 1)
        counts[idx] += 1
    return [{'label': f'{bins[i]}-{bins[i+1]}', 'min': bins[i], 'max': bins[i+1], 'count': counts[i]}
            for i in range(len(counts))]


def _compute_elevation_distribution(activities):
    """Histogram of elevation gain per ride (ft) in 250 ft bins."""
    elevations = [round(_meters_to_feet(a.total_elevation_gain))
                  for a in activities if a.total_elevation_gain and a.total_elevation_gain > 0]
    if not elevations:
        return []
    bin_width = 250
    min_bin = int(min(elevations) // bin_width) * bin_width
    max_bin = int(max(elevations) // bin_width) * bin_width + bin_width
    bins = list(range(min_bin, max_bin + bin_width, bin_width))
    counts = [0] * (len(bins) - 1)
    for e in elevations:
        idx = min(int((e - min_bin) // bin_width), len(counts) - 1)
        counts[idx] += 1
    return [{'label': f'{bins[i]}-{bins[i+1]}', 'min': bins[i], 'max': bins[i+1], 'count': counts[i]}
            for i in range(len(counts))]


def _compute_summary(activities):
    """Compute aggregate summary stats for a list of activities."""
    if not activities:
        return {
            'total_rides': 0, 'total_distance_mi': 0, 'total_time_h': 0,
            'total_elevation_ft': 0, 'avg_distance_mi': 0, 'avg_speed_mph': 0,
            'avg_elevation_ft': 0, 'avg_heartrate': None, 'total_kudos': 0,
            'total_kilojoules': 0,
        }
    total_dist = sum(a.distance for a in activities)
    total_time = sum(a.moving_time for a in activities)
    total_elev = sum(a.total_elevation_gain for a in activities)
    n = len(activities)
    hr_vals = [a.average_heartrate for a in activities if a.average_heartrate]
    kj_vals = [a.kilojoules for a in activities if a.kilojoules]
    speed_vals = [a.average_speed for a in activities if a.average_speed]
    return {
        'total_rides': n,
        'total_distance_mi': round(_meters_to_miles(total_dist), 1),
        'total_time_h': round(_seconds_to_hours(total_time), 1),
        'total_elevation_ft': round(_meters_to_feet(total_elev)),
        'avg_distance_mi': round(_meters_to_miles(total_dist / n), 1),
        'avg_speed_mph': round(_ms_to_mph(sum(speed_vals) / len(speed_vals)), 1) if speed_vals else 0,
        'avg_elevation_ft': round(_meters_to_feet(total_elev / n)),
        'avg_heartrate': round(sum(hr_vals) / len(hr_vals), 1) if hr_vals else None,
        'total_kudos': sum(a.kudos_count for a in activities),
        'total_kilojoules': round(sum(kj_vals), 1) if kj_vals else 0,
    }


def _activity_url(a):
    """External page for an activity on the service it was imported from.

    There's no in-app activity detail page, so records link out instead.
    Activities cached before the `source` field existed are all Strava.
    """
    if getattr(a, 'source', None) == 'garmin':
        return f'https://connect.garmin.com/modern/activity/{a.id}'
    return f'https://www.strava.com/activities/{a.id}'


def _compute_records(activities):
    """Personal records across activities."""
    if not activities:
        return {}

    def _fmt(a):
        return {
            'id': a.id, 'name': a.name,
            'source': getattr(a, 'source', None) or 'strava',
            'url': _activity_url(a),
            'date': _activity_local_date_str(a) or '',
            'distance_mi': round(_meters_to_miles(a.distance), 1),
            'speed_mph': round(_ms_to_mph(a.average_speed), 1),
            'elevation_ft': round(_meters_to_feet(a.total_elevation_gain)),
            'time_h': round(_seconds_to_hours(a.moving_time), 1),
        }

    longest = max(activities, key=lambda a: a.distance)
    highest_elev = max(activities, key=lambda a: a.total_elevation_gain)
    fastest = max(activities, key=lambda a: a.average_speed)
    most_kj = max((a for a in activities if a.kilojoules), key=lambda a: a.kilojoules, default=None)
    records = {
        'longest_ride': _fmt(longest),
        'most_elevation': _fmt(highest_elev),
        'fastest_speed': _fmt(fastest),
    }
    if most_kj:
        records['most_kilojoules'] = {**_fmt(most_kj), 'kilojoules': round(most_kj.kilojoules)}
    return records


# ---------------------------------------------------------------------------
# Route handlers
# ---------------------------------------------------------------------------

@bp.route('/stats')
@limiter.limit("30 per minute")
def get_stats():
    """
    Aggregate ride statistics.

    Query params:
    - period: all_time | this_year | last_year | this_month | this_week | last_30d (default: all_time)
    - activity_class: cycling | running | other | all (default: all). Scopes every
      total, breakdown and trend; records stay cycling-only unless running/other is asked for.
    """
    period = request.args.get('period', 'all_time')
    valid_periods = {'all_time', 'this_year', 'last_year', 'this_month', 'this_week', 'last_30d'}
    if period not in valid_periods:
        period = 'all_time'
    cls = _activity_class_arg()

    cached = _load_activities_for_stats()
    if not cached:
        return jsonify({'status': 'no_data',
                        'message': 'No activities cached. Fetch activities from Strava first.',
                        'default_speed_mph': _default_speed_mph()})

    all_activities = _filter_by_activity_class(cached, cls)
    activities = _filter_activities_by_period(all_activities, period)
    # Records compare rides (speed, elevation): a walk or a kayak shouldn't win them (#376).
    record_pool = (_filter_by_activity_class(activities, 'cycling')
                   if cls in ('all', 'cycling') else activities)

    # By-type breakdown
    type_map: Dict[str, list] = {}
    for a in activities:
        t = a.sport_type or a.type or 'Unknown'
        type_map.setdefault(t, []).append(a)
    by_type = []
    for t, acts in sorted(type_map.items(), key=lambda x: -len(x[1])):
        s = _compute_summary(acts)
        by_type.append({'sport_type': t, **s})

    # Weekly trend — last 52 weeks
    week_buckets: Dict[str, list] = {}
    for a in all_activities:
        if not a.start_date:
            continue
        try:
            d = _activity_local_start(a)
            label = d.strftime('%G-W%V')
            week_buckets.setdefault(label, []).append(a)
        except (ValueError, AttributeError):
            pass
    sorted_weeks = sorted(week_buckets.keys())[-52:]
    by_week = [{'week': wk, **_compute_summary(week_buckets[wk])} for wk in sorted_weeks]

    # Monthly trend — last 24 months
    month_buckets: Dict[str, list] = {}
    for a in all_activities:
        if not a.start_date:
            continue
        try:
            d = _activity_local_start(a)
            label = d.strftime('%Y-%m')
            month_buckets.setdefault(label, []).append(a)
        except (ValueError, AttributeError):
            pass
    sorted_months = sorted(month_buckets.keys())[-24:]
    by_month = [{'month': mo, **_compute_summary(month_buckets[mo])} for mo in sorted_months]

    return jsonify({
        'status': 'success',
        'data': {
            'period': period,
            'activity_class': cls,
            'total_activities_in_cache': len(cached),
            'summary': _compute_summary(activities),
            'default_speed_mph': _default_speed_mph(),
            'records': _compute_records(record_pool),
            'by_type': by_type,
            'by_week': by_week,
            'by_month': by_month,
            'speed_distribution': _compute_speed_distribution(activities),
            'elevation_distribution': _compute_elevation_distribution(activities),
        },
        'timestamp': datetime.now().isoformat(),
    })


@bp.route('/stats/calendar')
@limiter.limit("30 per minute")
def get_calendar_stats():
    """
    Per-day activity counts/summary for a single calendar month, for the
    Reports page's calendar view.

    Query params:
    - year: int, required
    - month: int 1-12, required
    - activity_class: cycling | running | other | all (default: all)
    """
    import calendar as _calendar

    try:
        year = int(request.args.get('year'))
        month = int(request.args.get('month'))
        # calendar.monthrange raises for year 0 (#679).
        if not (1 <= month <= 12) or not (1 <= year <= 9999):
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({'status': 'error',
                        'message': 'year (1-9999) and month (1-12) query params are required'}), 400

    cached = _load_activities_for_stats()
    month_pool = _filter_by_activity_class(cached, _activity_class_arg())

    days_in_month = _calendar.monthrange(year, month)[1]
    day_buckets: Dict[int, list] = {d: [] for d in range(1, days_in_month + 1)}
    month_prefix = f'{year:04d}-{month:02d}'

    for a in month_pool:
        local_date = _activity_local_date_str(a)
        if not local_date or not local_date.startswith(month_prefix):
            continue
        try:
            day = int(local_date[8:10])
            day_buckets[day].append(a)
        except (ValueError, IndexError, KeyError):
            continue

    days = []
    for d in range(1, days_in_month + 1):
        acts = day_buckets[d]
        s = _compute_summary(acts)
        days.append({
            'date': f'{month_prefix}-{d:02d}',
            'count': s['total_rides'],
            'distance_mi': s['total_distance_mi'],
            'elevation_ft': s['total_elevation_ft'],
            'time_h': s['total_time_h'],
        })

    month_activities = [a for acts in day_buckets.values() for a in acts]

    # Cache coverage is about what's been synced, so it ignores the sport filter.
    dates = sorted(d for d in (_activity_local_date_str(a) for a in cached) if d)
    cache_earliest = dates[0] if dates else None
    cache_latest = dates[-1] if dates else None

    return jsonify({
        'status': 'success',
        'data': {
            'year': year,
            'month': month,
            'days': days,
            'month_summary': _compute_summary(month_activities),
            'cache_earliest_date': cache_earliest,
            'cache_latest_date': cache_latest,
        },
        'timestamp': datetime.now().isoformat(),
    })


@bp.route('/stats/gear')
def get_gear_stats():
    """Per-gear (bike/shoe) statistics computed from cached activities."""
    container = current_app.container
    container.initialise()

    analysis_service = container.analysis_service
    if analysis_service is None:
        return jsonify({'status': 'error', 'message': 'Analysis is currently unavailable'}), 503

    all_activities = _load_activities_for_stats()

    gear_cache = analysis_service.cache_fetcher.load_cached_gear() if analysis_service else None
    gear_meta: Dict[str, dict] = {}
    if gear_cache:
        for g in gear_cache.get('bikes', []) + gear_cache.get('shoes', []):
            gear_meta[g['id']] = g

    gear_buckets: Dict[str, list] = {}
    unassigned = []
    for a in all_activities:
        if a.gear_id:
            gear_buckets.setdefault(a.gear_id, []).append(a)
        else:
            unassigned.append(a)

    gear_list = []
    for gear_id, acts in gear_buckets.items():
        meta = gear_meta.get(gear_id, {'id': gear_id, 'name': gear_id, 'type': 'unknown'})
        s = _compute_summary(acts)
        last_used = max((_activity_local_date_str(a) or '' for a in acts), default='')
        gear_list.append({**meta, **s, 'last_used': last_used})

    gear_list.sort(key=lambda g: (0 if g.get('type') == 'bike' else 1, -g.get('total_distance_mi', 0)))

    return jsonify({
        'status': 'success',
        'data': {
            'gear': gear_list,
            'unassigned': _compute_summary(unassigned),
            'gear_cache_available': gear_cache is not None,
        },
        'timestamp': datetime.now().isoformat(),
    })


_GEAR_ID_RE = re.compile(r'^[A-Za-z0-9_-]{1,40}$')


@bp.route('/gear/names', methods=['GET'])
def get_gear_names():
    """Local gear names (#623), keyed by gear ID."""
    container = current_app.container
    container.initialise()
    if container.analysis_service is None:
        return jsonify({'status': 'error', 'message': 'Analysis is currently unavailable'}), 503
    return jsonify({'status': 'success',
                    'names': container.analysis_service.cache_fetcher.load_gear_names()})


@bp.route('/gear/names', methods=['PUT'])
@limiter.limit("30 per minute")
def put_gear_names():
    """Set local gear names: ``{"names": {gear_id: {"name": str, "type": "bike"|"shoe"}}}``.

    An empty name removes that gear's local name. Strava's athlete profile
    can't be re-fetched any more, so this is how gear stays readable (#623).
    """
    container = current_app.container
    container.initialise()
    if container.analysis_service is None:
        return jsonify({'status': 'error', 'message': 'Analysis is currently unavailable'}), 503
    data = request.get_json(silent=True) or {}
    names = data.get('names')
    if not isinstance(names, dict) or len(names) > 200:
        return jsonify({'status': 'error', 'message': 'names must be an object of at most 200 entries'}), 400
    updates = {}
    for gear_id, entry in names.items():
        if not isinstance(gear_id, str) or not _GEAR_ID_RE.match(gear_id):
            return jsonify({'status': 'error', 'message': f'invalid gear id {gear_id!r}'}), 400
        if not isinstance(entry, dict):
            return jsonify({'status': 'error', 'message': 'each entry must be an object'}), 400
        name = entry.get('name', '')
        kind = entry.get('type', 'bike')
        if not isinstance(name, str) or len(name.strip()) > 60:
            return jsonify({'status': 'error', 'message': 'name must be a string of at most 60 characters'}), 400
        if kind not in ('bike', 'shoe'):
            return jsonify({'status': 'error', 'message': "type must be 'bike' or 'shoe'"}), 400
        updates[gear_id] = {'name': name.strip(), 'type': kind}
    saved = container.analysis_service.cache_fetcher.save_gear_names(updates)
    return jsonify({'status': 'success', 'names': saved})


@bp.route('/stats/refresh-gear', methods=['POST'])
@limiter.limit("10 per minute")
def refresh_gear():
    """Fetch athlete's bikes and shoes from Strava and update the gear cache.

    Runs as a background job (#598 follow-up) rather than blocking the
    request thread: data_fetcher.fetch_athlete_gear() goes through
    stravalib, whose DefaultRateLimiter can synchronously time.sleep() the
    calling thread for the rest of Strava's current rate-limit window (up to
    ~15 minutes short-term, or until midnight UTC for the daily cap) if that
    limit is hit — previously running inline here, unlike every sibling
    Strava-fetch endpoint (/api/fetch, /api/analyze,
    /api/stats/backfill-gear-ids), which already backgrounds the call. With
    only 4 gunicorn threads shared across the whole app, one such call could
    tie up a thread for that entire window. Poll
    /api/stats/refresh-gear/status for progress.
    """
    jobs = current_app.container.jobs
    if not claim_job(jobs.refresh_gear, {'status': 'running', 'label': 'Connecting to Strava…'}):
        return jsonify({'status': 'already_running'}), 409

    container = current_app.container
    container.initialise()

    analysis_service = container.analysis_service
    if analysis_service is None:
        jobs.refresh_gear.reset({'status': 'idle'})
        return jsonify({'status': 'error', 'message': 'Analysis is currently unavailable'}), 503

    def _run():
        try:
            data = analysis_service.data_fetcher.fetch_athlete_gear()
            bikes = len(data.get('bikes', []))
            shoes = len(data.get('shoes', []))
            label = f'Refreshed {bikes} bikes and {shoes} shoes'
            if data.get('kept_previous'):
                label = (f'Strava returned no gear — kept the existing {bikes} bikes and '
                         f'{shoes} shoes')
            jobs.refresh_gear.update(
                status='done',
                label=label,
                bikes=bikes,
                shoes=shoes,
            )
        except Exception as e:
            logger.error(f"Failed to refresh gear: {e}", exc_info=True)
            jobs.refresh_gear.update(status='error', label=str(e))

    threading.Thread(target=_run, daemon=True).start()
    job_started()
    return jsonify({'status': 'started'})


@bp.route('/stats/refresh-gear/status')
def refresh_gear_status():
    return jsonify(current_app.container.jobs.refresh_gear.snapshot())


@bp.route('/stats/backfill-gear-ids', methods=['POST'])
def backfill_gear_ids():
    """
    Patch gear_id on cached activities that are missing it.
    Runs as a background job; poll /api/stats/backfill-gear-ids/status for progress.
    """
    jobs = current_app.container.jobs
    if not claim_job(jobs.backfill, {'status': 'running', 'fetched': 0, 'updated': 0,
                                    'label': 'Connecting to Strava…'}):
        return jsonify({'status': 'already_running'}), 409

    container = current_app.container
    container.initialise()

    analysis_service = container.analysis_service
    if analysis_service is None:
        jobs.backfill.reset({'status': 'idle'})
        return jsonify({'status': 'error', 'message': 'Analysis is currently unavailable'}), 503

    def _run():
        try:
            def _progress(fetched, updated):
                jobs.backfill.update(
                    fetched=fetched, updated=updated,
                    label=f'Scanned {fetched:,} activities, patched {updated:,} gear IDs…')

            result = analysis_service.data_fetcher.backfill_gear_ids(progress_callback=_progress)
            jobs.backfill.update(
                status='done',
                label=f"Done — {result['updated']} activities updated, {result['skipped']} already had gear ID",
                **result,
            )
        except Exception as e:
            logger.error(f"Gear backfill failed: {e}", exc_info=True)
            jobs.backfill.update(status='error', label=f'Error: {e}')

    threading.Thread(target=_run, daemon=True).start()
    job_started()
    return jsonify({'status': 'started'})


@bp.route('/stats/backfill-gear-ids/status')
def backfill_gear_ids_status():
    return jsonify(current_app.container.jobs.backfill.snapshot())
