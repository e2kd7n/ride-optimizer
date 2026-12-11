"""Planner, Exploration, and Geocode API Blueprint.

Routes:
  GET  /api/planner/recommendations
  GET  /api/planner/rides/nearby
  GET  /api/planner/rides/<ride_id>
  POST /api/planner/analyze
  GET  /api/exploration/tiles
  GET  /api/exploration/roadless-tiles
  GET  /api/exploration/achievements
  POST /api/exploration/invalidate
  POST /api/exploration/route
  POST /api/exploration/verify-tiles
  POST /api/exploration/new-tiles
  POST /api/exploration/achievement-delta
  GET  /api/exploration/ubersquadrat-candidates
  GET  /api/exploration/yard-components
  GET  /api/geocode
"""

import math

from flask import Blueprint, current_app, jsonify, request

from app.extensions import limiter
from src.config_manager import ConfigManager
from src.config_schema import setting
from src.secure_logger import SecureLogger

logger = SecureLogger(__name__)

bp = Blueprint('planner', __name__, url_prefix='/api')

# Largest bbox span (degrees) accepted by bbox-based exploration endpoints.
# Matches what the Explore UI can realistically request on-screen; anything
# larger risks a huge Overpass download / graph build (#481).
MAX_BBOX_DEGREES = 0.5
# Largest bbox span (degrees) for the yard / übersquadrat objective
# endpoints (#638, #639). They only read the in-memory tile index (no
# Overpass), and a long loop's reach area — the coverage area explore.js
# loads, up to 3x3 boxes of 0.45° — is wider than MAX_BBOX_DEGREES.
MAX_OBJECTIVE_BBOX_DEGREES = 2.0
# Most bboxes one /exploration/roadless-tiles request may carry (#604) —
# a 3x3 loop area grid fits easily; explore.js chunks a longer corridor.
MAX_ROADLESS_BOXES = 16


def _rate_limit(config_key: str):
    """Build a Flask-Limiter limit-string callable read from config.yaml.

    Flask-Limiter calls this per-request (not once at import time), so the
    exploration.* rate_limit_* config values can be tuned without touching
    code — matching the pattern for ors_max_wait_seconds/ors_timeout_seconds
    elsewhere in this config section — instead of being hardcoded decorator
    arguments. The default lives in src/config_schema.py (#687); an unknown
    key raises here, at import, rather than silently falling back.
    """
    setting(None, config_key)  # fail fast on a misspelled key

    def _get():
        return setting(ConfigManager.get_instance(), config_key)
    return _get


def _validate_bbox(south, west, north, east, max_degrees=MAX_BBOX_DEGREES):
    """Return an error message string if the bbox is malformed or too large, else None."""
    # NaN compares False with everything, so without this check a NaN bbox
    # sailed through every test below (and could trigger an Overpass fetch).
    if not all(isinstance(v, (int, float)) and math.isfinite(v) for v in (south, west, north, east)):
        return 'bounding box values must be finite numbers'
    if not (-90 <= south <= 90 and -90 <= north <= 90 and -180 <= west <= 180 and -180 <= east <= 180):
        return 'bounding box is out of range'
    if south >= north:
        return 'south must be less than north'
    if west >= east:
        return 'west must be less than east'
    if (north - south) > max_degrees or (east - west) > max_degrees:
        return f'bounding box too large (max {max_degrees} degrees per side)'
    return None


def _parse_lat_lon_pairs(raw):
    """[[lat, lon], ...] -> [(lat, lon), ...], or None if any pair is invalid,
    non-finite or out of range."""
    try:
        pairs = [(float(c[0]), float(c[1])) for c in raw]
    except (TypeError, ValueError, IndexError, KeyError):
        return None
    for lat, lon in pairs:
        if not (math.isfinite(lat) and math.isfinite(lon) and -90 <= lat <= 90 and -180 <= lon <= 180):
            return None
    return pairs


# ---------------------------------------------------------------------------
# Planner routes
# ---------------------------------------------------------------------------

@bp.route('/planner/recommendations')
def planner_recommendations():
    """Weather-optimized long ride recommendations for upcoming days."""
    container = current_app.container
    container.initialise()

    planner_service = container.planner_service
    if planner_service is None:
        return jsonify({'status': 'error', 'message': 'Planner is currently unavailable'}), 503

    forecast_days = request.args.get('forecast_days', 7, type=int)
    min_distance = request.args.get('min_distance', 30.0, type=float)
    max_distance = request.args.get('max_distance', 100.0, type=float)

    result = planner_service.get_recommendations(
        forecast_days=forecast_days,
        min_distance=min_distance,
        max_distance=max_distance,
    )
    return jsonify(result)


@bp.route('/planner/rides/nearby')
def planner_rides_nearby():
    """Find rides near a given lat/lon."""
    container = current_app.container
    container.initialise()

    planner_service = container.planner_service
    if planner_service is None:
        return jsonify({'status': 'error', 'message': 'Planner is currently unavailable'}), 503

    lat = request.args.get('lat', type=float)
    lon = request.args.get('lon', type=float)
    if lat is None or lon is None:
        return jsonify({'status': 'error', 'message': 'lat and lon are required'}), 400

    radius = request.args.get('radius_miles', 10.0, type=float)
    limit = request.args.get('limit', 10, type=int)

    result = planner_service.get_rides_near_location(lat, lon, radius, limit)
    return jsonify(result)


@bp.route('/planner/rides/<int:ride_id>')
def planner_ride_detail(ride_id):
    """Get details for a specific long ride."""
    container = current_app.container
    container.initialise()

    planner_service = container.planner_service
    if planner_service is None:
        return jsonify({'status': 'error', 'message': 'Planner is currently unavailable'}), 503

    result = planner_service.get_ride_details(ride_id)
    if result.get('status') == 'error':
        return jsonify(result), 404
    return jsonify(result)


@bp.route('/planner/analyze', methods=['POST'])
def planner_analyze_ride():
    """Analyze a planned long ride for difficulty and weather suitability."""
    container = current_app.container
    container.initialise()

    planner_service = container.planner_service
    if planner_service is None:
        return jsonify({'status': 'error', 'message': 'Planner is currently unavailable'}), 503

    data = request.get_json(silent=True) or {}
    distance = data.get('distance')
    duration = data.get('duration')
    if distance is None or duration is None:
        return jsonify({'status': 'error', 'message': 'distance and duration are required'}), 400

    date_str = data.get('date')
    ride_date = None
    if date_str:
        try:
            from datetime import date as _date
            ride_date = _date.fromisoformat(date_str)
        except ValueError:
            return jsonify({'status': 'error', 'message': 'date must be YYYY-MM-DD'}), 400

    result = planner_service.analyze_long_ride(distance, duration, ride_date)
    status_code = result.pop('status', 200) if isinstance(result.get('status'), int) else 200
    if status_code >= 400:
        return jsonify(result), status_code
    return jsonify(result)


# ---------------------------------------------------------------------------
# Exploration routes
# ---------------------------------------------------------------------------

@bp.route('/exploration/tiles')
@limiter.limit(_rate_limit("exploration.rate_limit_tiles"))
def exploration_tiles():
    """Tile coverage within a bounding box, or all tiles if no bounds given."""
    from src.coverage_tracker import TILE_ZOOM, SQUADRATINHO_ZOOM

    svc = current_app.container.get_exploration_service()

    south = request.args.get('south', type=float)
    west = request.args.get('west', type=float)
    north = request.args.get('north', type=float)
    east = request.args.get('east', type=float)

    zoom = request.args.get('zoom', type=int)
    if zoom is not None and zoom not in (TILE_ZOOM, SQUADRATINHO_ZOOM):
        return jsonify({
            'status': 'error',
            'message': f'zoom must be {TILE_ZOOM} (squadrat) or {SQUADRATINHO_ZOOM} (squadratinho)',
        }), 400

    if all(v is not None for v in (south, west, north, east)):
        bbox_error = _validate_bbox(south, west, north, east)
        if bbox_error:
            return jsonify({'status': 'error', 'message': bbox_error}), 400
        result = svc.get_tile_coverage((south, west, north, east), zoom=zoom)
    else:
        result = svc.get_tile_coverage_all(zoom=zoom)

    status_code = 200 if result.get('status') == 'success' else 500
    return jsonify(result), status_code


@bp.route('/exploration/achievements')
@limiter.limit(_rate_limit("exploration.rate_limit_tiles"))
def exploration_achievements():
    """The rider's current yard and übersquadrat at one zoom (#637),
    over the full ride history: 14 = yard / übersquadrat, 17 = yardinho /
    übersquadratinho. The yard comes back as run-length rows
    `[[y, x_start, x_end], ...]`; the übersquadrat as its size `n` and the
    top-left tile `[x, y]` of every tied n×n square. Coverage responses
    carry `achievements_version`, so the client refetches only when the
    ride history changes."""
    from src.coverage_tracker import TILE_ZOOM, SQUADRATINHO_ZOOM

    zoom = request.args.get('zoom', type=int)
    if zoom is not None and zoom not in (TILE_ZOOM, SQUADRATINHO_ZOOM):
        return jsonify({
            'status': 'error',
            'message': f'zoom must be {TILE_ZOOM} (squadrat) or {SQUADRATINHO_ZOOM} (squadratinho)',
        }), 400

    result = current_app.container.get_exploration_service().get_achievements(zoom=zoom)
    status_code = 200 if result.get('status') == 'success' else 500
    return jsonify(result), status_code


def _objective_window():
    """(zoom, tile window, error response) from an objective endpoint's
    zoom + south/west/north/east query args (#638, #639)."""
    from src.coverage_tracker import TILE_ZOOM, SQUADRATINHO_ZOOM, lat_lon_to_tile

    zoom = request.args.get('zoom', type=int)
    if zoom not in (TILE_ZOOM, SQUADRATINHO_ZOOM):
        return None, None, (jsonify({
            'status': 'error',
            'message': f'zoom must be {TILE_ZOOM} (squadrat) or {SQUADRATINHO_ZOOM} (squadratinho)',
        }), 400)
    box = [request.args.get(k, type=float) for k in ('south', 'west', 'north', 'east')]
    if any(v is None for v in box):
        return None, None, (jsonify({'status': 'error', 'message': 'south, west, north and east are required'}), 400)
    error = _validate_bbox(*box, max_degrees=MAX_OBJECTIVE_BBOX_DEGREES)
    if error:
        return None, None, (jsonify({'status': 'error', 'message': error}), 400)
    south, west, north, east = box
    min_x, min_y = lat_lon_to_tile(north, west, zoom)
    max_x, max_y = lat_lon_to_tile(south, east, zoom)
    return zoom, (min_x, min_y, max_x, max_y), None


@bp.route('/exploration/ubersquadrat-candidates')
@limiter.limit(_rate_limit("exploration.rate_limit_tiles"))
def exploration_ubersquadrat_candidates():
    """Next-size übersquadrat squares a ride in a bbox could complete
    (#638), from the full ride history: every (n+1)×(n+1) square (plus a
    few n+2 lookahead ones) near the bbox with few tiles missing, fewest
    missing first, each with its missing tiles. Optional lat/lon (the start
    point) breaks ties by distance. Water is filtered client-side."""
    from src.coverage_tracker import lat_lon_to_tile

    zoom, window, error = _objective_window()
    if error:
        return error
    centre = None
    lat = request.args.get('lat', type=float)
    lon = request.args.get('lon', type=float)
    if lat is not None and lon is not None and math.isfinite(lat) and math.isfinite(lon) \
            and -85 <= lat <= 85 and -180 <= lon <= 180:
        centre = lat_lon_to_tile(lat, lon, zoom)
    result = current_app.container.get_exploration_service().get_ubersquadrat_candidates(
        zoom, window, centre=centre)
    status_code = 200 if result.get('status') == 'success' else 500
    return jsonify(result), status_code


@bp.route('/exploration/yard-components')
@limiter.limit(_rate_limit("exploration.rate_limit_tiles"))
def exploration_yard_components():
    """Yard data for scoring yard growth inside a bbox (#639): the
    interior tiles there (all four neighbours collected) as run-length rows
    `[[y, x_start, x_end, component], ...]`, every component's size over
    the full history, and which one is the yard. The client scores marginal
    gains and bridges from this plus its own coverage, so neither is wrong
    where a component runs past the loaded area."""
    zoom, window, error = _objective_window()
    if error:
        return error
    result = current_app.container.get_exploration_service().get_yard_components(zoom, window)
    status_code = 200 if result.get('status') == 'success' else 500
    return jsonify(result), status_code


@bp.route('/exploration/roadless-tiles')
@limiter.limit(_rate_limit("exploration.rate_limit_roadless"))
def exploration_roadless_tiles():
    """Tiles that fall inside open water (OSM `natural=water`, plus
    stitched multipolygon lakes such as the Great Lakes and sea coasts, #603) — used to keep
    the route generator from targeting non-bikeable tiles as "new tile"
    candidates (#525).

    Takes either one bbox (south/west/north/east) or `boxes`, a
    semicolon-separated list of `south,west,north,east` bboxes (#604), so
    explore.js's area grid / corridor chain is one request rather than one
    per box. Each box is held to the same size limit as a single bbox.
    Tiles come back as `roadless_runs: [[y, x_start, x_end], ...]`."""
    from src.coverage_tracker import TILE_ZOOM, SQUADRATINHO_ZOOM

    svc = current_app.container.get_exploration_service()

    boxes_param = request.args.get('boxes')
    if boxes_param:
        boxes = []
        try:
            for part in boxes_param.split(';'):
                values = [float(v) for v in part.split(',')]
                if len(values) != 4:
                    raise ValueError
                boxes.append(tuple(values))
        except ValueError:
            return jsonify({'status': 'error', 'message': 'boxes must be "south,west,north,east;..."'}), 400
        if len(boxes) > MAX_ROADLESS_BOXES:
            return jsonify({'status': 'error', 'message': f'too many boxes (max {MAX_ROADLESS_BOXES})'}), 400
    else:
        south = request.args.get('south', type=float)
        west = request.args.get('west', type=float)
        north = request.args.get('north', type=float)
        east = request.args.get('east', type=float)
        if any(v is None for v in (south, west, north, east)):
            return jsonify({'status': 'error', 'message': 'south, west, north, east are required'}), 400
        boxes = [(south, west, north, east)]

    for box in boxes:
        bbox_error = _validate_bbox(*box)
        if bbox_error:
            return jsonify({'status': 'error', 'message': bbox_error}), 400

    zoom = request.args.get('zoom', type=int)
    if zoom is not None and zoom not in (TILE_ZOOM, SQUADRATINHO_ZOOM):
        return jsonify({
            'status': 'error',
            'message': f'zoom must be {TILE_ZOOM} (squadrat) or {SQUADRATINHO_ZOOM} (squadratinho)',
        }), 400

    result = svc.get_roadless_tiles(boxes, zoom=zoom)
    status_code = 200 if result.get('status') == 'success' else 500
    return jsonify(result), status_code


@bp.route('/exploration/invalidate', methods=['POST'])
@limiter.limit(_rate_limit("exploration.rate_limit_invalidate"))
def exploration_invalidate():
    """Fully clear coverage caches, including the on-disk tile index — the
    explicit user-initiated "Clear Cache" action.

    This is the manual path #571 designed hard_invalidate_caches() for: an
    explicit user action expecting a full recompute, as opposed to the
    automatic post-activity-sync path (data_bp.py), which calls the soft
    invalidate_caches() so it doesn't force a cold rebuild on every sync.
    Calling the soft version here (as this endpoint did until now) made
    "Clear Cache" silently a no-op against the on-disk index.

    Unlike every sibling /exploration/* endpoint, this had no rate limit
    (#576) — repeatedly hitting it reproduces the full cold-rebuild
    incident on demand. Also re-triggers the cold-start pre-warm (#560)
    after invalidating, since start_prewarm() is single-fire and would
    otherwise never build a fresh index again — leaving the next live
    coverage request to pay for a synchronous rebuild inline.
    """
    svc = current_app.container.get_exploration_service()
    svc.hard_invalidate_caches()
    svc.restart_prewarm()
    return jsonify({'status': 'success', 'message': 'Coverage caches invalidated'})


# Explore sends long stop lists for cluster sweeps; compute_route splits
# anything over ORS's 50-waypoint limit into chunks.
MAX_ROUTE_WAYPOINTS = 250


def _parse_exclude(exclude_raw):
    """Parse the exploration/route request's ``exclude`` road-filter param
    into a normalized tuple of lowercase tokens (#575), or return an error
    message.

    The frontend (static/js/explore.js) sends this as a comma-separated
    string, e.g. ``"motorway,trunk"`` (named for an old OSRM integration —
    field name/shape unchanged by this fix). A list of strings is also
    accepted for robustness/future callers. Unrecognized tokens are not
    rejected here — compute_route() maps only the ones with a real ORS
    equivalent ("motorway"/"trunk") and ignores the rest.
    """
    if exclude_raw is None or exclude_raw == '':
        return (), None
    if isinstance(exclude_raw, str):
        raw_tokens = exclude_raw.split(',')
    elif isinstance(exclude_raw, list) and all(isinstance(t, str) for t in exclude_raw):
        raw_tokens = exclude_raw
    else:
        return None, 'exclude must be a comma-separated string or a list of strings'
    tokens = tuple(t.strip().lower() for t in raw_tokens if t.strip())
    return tokens, None


def _validate_waypoints(waypoints):
    """Return an error message string if waypoints are malformed, else None."""
    if not waypoints or not isinstance(waypoints, list) or len(waypoints) < 2:
        return 'waypoints must be a list of at least 2 [lat, lon] pairs'
    if len(waypoints) > MAX_ROUTE_WAYPOINTS:
        return f'waypoints list too large (max {MAX_ROUTE_WAYPOINTS})'
    for wp in waypoints:
        if not isinstance(wp, (list, tuple)) or len(wp) != 2:
            return 'each waypoint must be a [lat, lon] pair'
        lat, lon = wp
        if isinstance(lat, bool) or isinstance(lon, bool) or not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
            return 'each waypoint must be a [lat, lon] pair of numbers'
        if not (math.isfinite(lat) and math.isfinite(lon)):
            return 'waypoint coordinates must be finite numbers'
        if not (-90 <= lat <= 90):
            return 'waypoint latitude must be between -90 and 90'
        if not (-180 <= lon <= 180):
            return 'waypoint longitude must be between -180 and 180'
    return None


def _validate_route_bounds(bounds):
    """Validate an optional rider-drawn area ``[south, west, north, east]``
    for /exploration/route. Returns an error message string, or None."""
    if not isinstance(bounds, (list, tuple)) or len(bounds) != 4:
        return 'bounds must be [south, west, north, east]'
    for v in bounds:
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
            return 'bounds must be four finite numbers'
    south, west, north, east = bounds
    if not (-90 <= south < north <= 90) or not (-180 <= west < east <= 180):
        return 'bounds must satisfy south < north and west < east'
    # Same order of magnitude as the area the Explore UI can draw on-screen;
    # anything bigger isn't a real "stay inside this box" request.
    if north - south > 2 * MAX_BBOX_DEGREES or east - west > 2 * MAX_BBOX_DEGREES:
        return f'bounds span too large (max {2 * MAX_BBOX_DEGREES} degrees per side)'
    return None


MAX_ROUTE_POLYGON_VERTICES = 40


def _validate_route_polygon(polygon):
    """Validate an optional rider-drawn polygon ``[[lat, lon], ...]`` for
    /exploration/route. Returns an error message string, or None."""
    if not isinstance(polygon, list) or not (3 <= len(polygon) <= MAX_ROUTE_POLYGON_VERTICES):
        return f'polygon must be a list of 3 to {MAX_ROUTE_POLYGON_VERTICES} [lat, lon] points'
    for pt in polygon:
        if not isinstance(pt, (list, tuple)) or len(pt) != 2:
            return 'polygon points must be [lat, lon] pairs'
        for v in pt:
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                return 'polygon points must be finite numbers'
        if not (-90 <= pt[0] <= 90) or not (-180 <= pt[1] <= 180):
            return 'polygon point out of range'
    lats = [pt[0] for pt in polygon]
    lons = [pt[1] for pt in polygon]
    if max(lats) - min(lats) > 2 * MAX_BBOX_DEGREES or max(lons) - min(lons) > 2 * MAX_BBOX_DEGREES:
        return f'polygon span too large (max {2 * MAX_BBOX_DEGREES} degrees per side)'
    if max(lats) == min(lats) or max(lons) == min(lons):
        return 'polygon has no area'
    return None


@bp.route('/exploration/route', methods=['POST'])
@limiter.limit(_rate_limit("exploration.rate_limit_route"))
def exploration_route():
    """Compute a road-following route via ORS for a given waypoint list."""
    svc = current_app.container.get_exploration_service()
    data = request.get_json(silent=True) or {}
    waypoints = data.get('waypoints')
    waypoints_error = _validate_waypoints(waypoints)
    if waypoints_error:
        return jsonify({'status': 'error', 'message': waypoints_error}), 400
    surface_preference = data.get('surface_preference', 'any')
    if surface_preference not in ('any', 'paved', 'unpaved'):
        return jsonify({'status': 'error', 'message': 'surface_preference must be any, paved, or unpaved'}), 400

    exclude, exclude_error = _parse_exclude(data.get('exclude'))
    if exclude_error:
        return jsonify({'status': 'error', 'message': exclude_error}), 400

    bounds = data.get('bounds')
    if bounds is not None:
        bounds_error = _validate_route_bounds(bounds)
        if bounds_error:
            return jsonify({'status': 'error', 'message': bounds_error}), 400

    polygon = data.get('polygon')
    if polygon is not None:
        polygon_error = _validate_route_polygon(polygon)
        if polygon_error:
            return jsonify({'status': 'error', 'message': polygon_error}), 400

    # Area kwargs only when drawn, so an unfenced call looks exactly as it
    # did before areas existed.
    area_kwargs = {k: v for k, v in (('bounds', bounds), ('polygon', polygon)) if v is not None}
    result = svc.compute_route(
        waypoints, surface_preference=surface_preference, exclude=exclude, **area_kwargs,
    )
    status_code = 200 if result.get('status') == 'success' else 500
    return jsonify(result), status_code


@bp.route('/exploration/verify-tiles', methods=['POST'])
@limiter.limit(_rate_limit("exploration.rate_limit_verify"))
def exploration_verify_tiles():
    """Check which planned tiles a route's actual polyline really crosses.

    Planned "new tile" claims are computed before the road route is known
    (see exploration-worker.js); a claim corner can end up snapped to a road
    that never enters the tile. This re-checks claims against the real
    routed coordinates using the same tile-crossing math used to score
    recorded activities (#493).
    """
    from src.coverage_tracker import TILE_ZOOM, SQUADRATINHO_ZOOM

    svc = current_app.container.get_exploration_service()
    data = request.get_json(silent=True) or {}

    coordinates = data.get('coordinates')
    if not isinstance(coordinates, list) or len(coordinates) < 1:
        return jsonify({'status': 'error', 'message': 'coordinates must be a non-empty list of [lat, lon] pairs'}), 400
    if len(coordinates) > 5000:
        return jsonify({'status': 'error', 'message': 'coordinates list too large (max 5000)'}), 400
    coordinates = _parse_lat_lon_pairs(coordinates)
    if coordinates is None:
        return jsonify({'status': 'error', 'message': 'coordinates must be finite [lat, lon] number pairs'}), 400

    tiles = data.get('tiles')
    if not isinstance(tiles, list) or len(tiles) < 1:
        return jsonify({'status': 'error', 'message': 'tiles must be a non-empty list of {x, y, zoom}'}), 400
    if len(tiles) > 500:
        return jsonify({'status': 'error', 'message': 'tiles list too large (max 500)'}), 400

    allowed_zooms = (TILE_ZOOM, SQUADRATINHO_ZOOM)
    try:
        tiles = [{'x': int(t['x']), 'y': int(t['y']), 'zoom': int(t['zoom'])} for t in tiles]
    except (TypeError, ValueError, KeyError):
        return jsonify({'status': 'error', 'message': 'each tile must have integer x, y, zoom'}), 400
    if any(t['zoom'] not in allowed_zooms for t in tiles):
        return jsonify({'status': 'error', 'message': f'zoom must be one of {allowed_zooms}'}), 400
    if any(not (0 <= t['x'] < 2 ** t['zoom'] and 0 <= t['y'] < 2 ** t['zoom']) for t in tiles):
        return jsonify({'status': 'error', 'message': 'tile x/y out of range for its zoom'}), 400

    result = svc.verify_tile_claims(coordinates, tiles)
    return jsonify(result), 200


@bp.route('/exploration/new-tiles', methods=['POST'])
@limiter.limit(_rate_limit("exploration.rate_limit_verify"))
def exploration_new_tiles():
    """Find every tile a route's real polyline crosses that isn't already
    covered by a past activity (#493 follow-up).

    Unlike /exploration/verify-tiles, which only checks a fixed candidate
    list picked before the road route was known, this derives new tiles
    directly from the routed coordinates — so tiles picked up incidentally
    (a detour to hit a distance target, a road-snap that wanders outside
    the planned corner) are still counted.
    """
    svc = current_app.container.get_exploration_service()
    data = request.get_json(silent=True) or {}

    coordinates = data.get('coordinates')
    if not isinstance(coordinates, list) or len(coordinates) < 1:
        return jsonify({'status': 'error', 'message': 'coordinates must be a non-empty list of [lat, lon] pairs'}), 400
    if len(coordinates) > 5000:
        return jsonify({'status': 'error', 'message': 'coordinates list too large (max 5000)'}), 400
    coordinates = _parse_lat_lon_pairs(coordinates)
    if coordinates is None:
        return jsonify({'status': 'error', 'message': 'coordinates must be finite [lat, lon] number pairs'}), 400

    result = svc.find_new_tiles(coordinates)
    return jsonify(result), 200


@bp.route('/exploration/achievement-delta', methods=['POST'])
@limiter.limit(_rate_limit("exploration.rate_limit_verify"))
def exploration_achievement_delta():
    """How a plotted route's claimed tiles would change the rider's yard and
    übersquadrat (#640). Body: {tiles: [{x, y, zoom}]}, the tiles
    /exploration/new-tiles reported for the routed geometry. Returns
    {achievementDelta: {"14": {yard: {before, after}, ubersquadrat: {before,
    after}}, "17": {...}}} for each zoom present, from the full tile index
    rather than the client's viewport-clipped coverage. A separate call so
    the route card renders without waiting for it."""
    from src.coverage_tracker import TILE_ZOOM, SQUADRATINHO_ZOOM

    data = request.get_json(silent=True) or {}
    tiles = data.get('tiles')
    if not isinstance(tiles, list) or len(tiles) < 1:
        return jsonify({'status': 'error', 'message': 'tiles must be a non-empty list of {x, y, zoom}'}), 400
    if len(tiles) > 20000:
        return jsonify({'status': 'error', 'message': 'tiles list too large (max 20000)'}), 400
    try:
        tiles = [{'x': int(t['x']), 'y': int(t['y']), 'zoom': int(t['zoom'])} for t in tiles]
    except (TypeError, ValueError, KeyError):
        return jsonify({'status': 'error', 'message': 'each tile must have integer x, y, zoom'}), 400
    allowed_zooms = (TILE_ZOOM, SQUADRATINHO_ZOOM)
    if any(t['zoom'] not in allowed_zooms for t in tiles):
        return jsonify({'status': 'error', 'message': f'zoom must be one of {allowed_zooms}'}), 400
    if any(not (0 <= t['x'] < 2 ** t['zoom'] and 0 <= t['y'] < 2 ** t['zoom']) for t in tiles):
        return jsonify({'status': 'error', 'message': 'tile x/y out of range for its zoom'}), 400

    result = current_app.container.get_exploration_service().get_achievement_delta(tiles)
    status_code = 200 if result.get('status') == 'success' else 500
    return jsonify(result), status_code


# ---------------------------------------------------------------------------
# Geocode route
# ---------------------------------------------------------------------------

@bp.route('/geocode')
@limiter.limit("1 per second")
def geocode_location():
    """Forward-geocode a city/state or postal code to coordinates."""
    query = (request.args.get('query') or '').strip()
    if not query:
        return jsonify({'status': 'error', 'message': 'query is required'}), 400
    if len(query) > 200:
        return jsonify({'status': 'error', 'message': 'query is too long'}), 400

    svc = current_app.container.get_geocoding_service()
    result = svc.geocode(query)
    status_code = 200 if result.get('status') == 'success' else 404
    return jsonify(result), status_code
