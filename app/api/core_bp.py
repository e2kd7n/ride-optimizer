"""Core API Blueprint.

Routes:
  GET    /api/status
  GET    /api/settings
  PUT    /api/settings
  DELETE /api/settings
  DELETE /api/user/data
  GET    /api/plans
  POST   /api/plans
  DELETE /api/plans/<plan_id>
  GET    /api/csrf-token
"""

import math
import os
import secrets
from datetime import datetime
from pathlib import Path

from flask import Blueprint, current_app, jsonify, request
from flask_wtf.csrf import generate_csrf

from app.extensions import limiter
from src.json_storage import CorruptJSONError
from src.secure_logger import SecureLogger

logger = SecureLogger(__name__)

bp = Blueprint('core', __name__, url_prefix='/api')

# Saved ride plans (#668): newest kept first, capped; numbers sanity-bounded.
_MAX_SAVED_PLANS = 200
_PLAN_NUMBER_MAX = 1e7


@bp.route('/csrf-token')
def get_csrf_token():
    """Return a CSRF token for clients making state-changing requests.

    Explicitly no-store: this response has no validator (ETag/Last-Modified)
    and Flask sets no Cache-Control by default, so a browser is free to serve
    a stale copy from disk/back-forward cache on a later request — the
    client would then hold a token whose matching session cookie was never
    actually (re)written by this response, since a cache hit never reaches
    the server at all. That produces "The CSRF session token is missing."
    on the next state-changing request with no server-side trace of it ever
    happening (confirmed on the deployed Pi: zero logged /api/csrf-token
    hits from the browser despite the client clearly holding *some* token).
    """
    response = jsonify({'csrf_token': generate_csrf()})
    response.headers['Cache-Control'] = 'no-store'
    return response


@bp.route('/status')
def get_status():
    """Get system health and data freshness status.

    While the services are still loading (minutes on the Pi after a boot or
    worker recycle) this answers "warming" at once instead of blocking a
    request thread on the init lock (#658). Liveness is /healthz.
    """
    container = current_app.container
    if not container.is_initialised:
        container.start_background_init()
        return jsonify({'status': 'warming',
                        'message': 'Services are loading',
                        'timestamp': datetime.now().isoformat()})

    analysis_service = container.analysis_service
    if analysis_service is None:
        return jsonify({'status': 'error', 'message': 'Analysis is currently unavailable'}), 503

    try:
        analysis_status = analysis_service.get_analysis_status()

        cache_files = {}
        for name in ('analysis_status.json', 'route_groups.json', 'long_rides.json'):
            path = Path('data') / name
            if path.exists():
                cache_files[name] = {'exists': True, 'size_bytes': path.stat().st_size}
            else:
                cache_files[name] = {'exists': False, 'size_bytes': 0}

        status_data = {
            'status': 'success',
            'timestamp': datetime.now().isoformat(),
            'last_update': analysis_status.get('last_analysis'),
            'services': {
                'analysis': 'available' if container.analysis_service else 'unavailable',
                'commute': 'available' if container.commute_service else 'unavailable',
                'weather': 'available' if container.weather_service else 'unavailable',
                'planner': 'available' if container.planner_service else 'unavailable',
                'route_library': 'available' if container.route_library_service else 'unavailable',
                'trainerroad': 'available' if container.trainerroad_service else 'unavailable'
            },
            'data': analysis_status,
            'cache': {
                'files': cache_files,
                'total_size_bytes': sum(f['size_bytes'] for f in cache_files.values()),
            }
        }
        return jsonify(status_data)

    except Exception as e:
        logger.error(f"Error getting status: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': 'Status temporarily unavailable'}), 500


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

@bp.route('/settings', methods=['GET'])
def get_settings():
    """Return current user settings merged with defaults."""
    try:
        settings = current_app.container.settings_service.get_settings()
        return jsonify({'status': 'success', 'settings': settings})
    except Exception as e:
        logger.error(f"Error reading settings: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': 'Failed to read settings'}), 500


@bp.route('/settings', methods=['PUT'])
def update_settings():
    """Partial-update user settings. Only known keys are accepted."""
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'status': 'error', 'message': 'Request body must be a JSON object'}), 400

    try:
        settings = current_app.container.settings_service.update_settings(data)
        return jsonify({'status': 'success', 'settings': settings})
    except Exception as e:
        logger.error(f"Error updating settings: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': 'Failed to update settings'}), 500


@bp.route('/settings', methods=['DELETE'])
def reset_settings():
    """Reset user settings to defaults."""
    try:
        settings = current_app.container.settings_service.reset_settings()
        return jsonify({'status': 'success', 'settings': settings})
    except Exception as e:
        logger.error(f"Error resetting settings: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': 'Failed to reset settings'}), 500


# ---------------------------------------------------------------------------
# User data
# ---------------------------------------------------------------------------

DELETE_ALL_CONFIRMATION = 'DELETE ALL MY DATA'


@bp.route('/user/data', methods=['DELETE'])
@limiter.limit("10 per minute")
def delete_user_data():
    """GDPR-compliant endpoint to delete all user data.

    The app has no login and hands a CSRF token to any LAN client, and
    data/cache/activities.json can no longer be rebuilt from Strava. So this
    is off unless the operator sets ALLOW_USER_DATA_DELETION=true in the
    server environment, and the request must carry the exact phrase
    {"confirm": "DELETE ALL MY DATA"} rather than a bare boolean.
    """
    if os.environ.get('ALLOW_USER_DATA_DELETION', '').strip().lower() not in ('1', 'true', 'yes'):
        return jsonify({
            'status': 'error',
            'message': 'Data deletion is disabled on this server. '
                       'Set ALLOW_USER_DATA_DELETION=true in the server environment to enable it.'
        }), 403

    data = request.get_json(silent=True) or {}
    if data.get('confirm') != DELETE_ALL_CONFIRMATION:
        return jsonify({
            'status': 'error',
            'message': f'Confirmation required. Send {{"confirm": "{DELETE_ALL_CONFIRMATION}"}} '
                       'to delete all data.'
        }), 400

    deleted = []

    container = current_app.container
    storage = container.storage
    for filename in storage.list_files():
        if storage.delete(filename):
            deleted.append(f'data/{filename}')

    # Derived from storage.data_dir (not hardcoded) so tests that monkeypatch
    # container.storage to a tmp_path don't fall through to the real cache file.
    cache_path = storage.data_dir / 'cache' / 'activities.json'
    if cache_path.exists():
        try:
            cache_path.unlink()
            deleted.append('data/cache/activities.json')
        except Exception as e:
            logger.error(f"Failed to delete activity cache: {e}")

    credentials_path = container.credentials_path
    if credentials_path.exists():
        try:
            credentials_path.unlink()
            deleted.append('config/credentials.json')
        except Exception as e:
            logger.error(f"Failed to delete credentials: {e}")

    logger.info(f"GDPR data deletion completed. Deleted: {deleted}")
    return jsonify({'status': 'success', 'deleted': deleted})


# ---------------------------------------------------------------------------
# Plans
# ---------------------------------------------------------------------------

@bp.route('/plans', methods=['GET'])
def get_plans():
    """List all saved plans."""
    plans = current_app.container.storage.read('saved_plans.json', default=[])
    return jsonify({'status': 'success', 'plans': plans})


@bp.route('/plans', methods=['POST'])
def save_plan():
    """Save a ride plan from an existing route."""
    data = request.get_json(silent=True) or {}
    route_id = data.get('route_id')
    route_name = data.get('route_name', '')
    route_type = data.get('route_type', '')
    note = data.get('note', '')
    if not route_id:
        return jsonify({'status': 'error', 'message': 'route_id is required'}), 400
    if len(str(note)) > 500:
        return jsonify({'status': 'error', 'message': 'Note must be 500 characters or less'}), 400

    # #668: these were stored as whatever JSON arrived (objects, strings, …).
    numbers = {}
    for field in ('distance', 'duration', 'elevation'):
        value = data.get(field, 0)
        if value is None:
            value = 0
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or not 0 <= value <= _PLAN_NUMBER_MAX):
            return jsonify({'status': 'error',
                            'message': f'{field} must be a non-negative number'}), 400
        numbers[field] = value
    distance, duration, elevation = numbers['distance'], numbers['duration'], numbers['elevation']

    plan = {
        'id': secrets.token_hex(8),
        'route_id': str(route_id),
        'route_name': str(route_name)[:200],
        'route_type': str(route_type)[:50],
        'note': str(note)[:500],
        'distance': distance,
        'duration': duration,
        'elevation': elevation,
        'created_at': datetime.now().isoformat(),
    }

    def _add(plans):
        if not isinstance(plans, list):
            plans = []
        # Newest first; the oldest fall off past the cap (#668).
        return [plan] + plans[:_MAX_SAVED_PLANS - 1]

    try:
        saved, _ = current_app.container.storage.update('saved_plans.json', _add, default=[])
    except CorruptJSONError:
        return jsonify({'status': 'error',
                        'message': 'Saved plans file is unreadable; it was left untouched'}), 500
    if not saved:
        return jsonify({'status': 'error', 'message': 'Failed to save plan'}), 500
    return jsonify({'status': 'success', 'plan': plan}), 201


@bp.route('/plans/<plan_id>', methods=['DELETE'])
def delete_plan(plan_id):
    """Delete a saved plan."""
    if not plan_id or not plan_id.replace('-', '').replace('_', '').isalnum():
        return jsonify({'status': 'error', 'message': 'Invalid plan ID'}), 400

    found = False

    def _remove(plans):
        nonlocal found
        if not isinstance(plans, list):
            plans = []
        remaining = [p for p in plans if not (isinstance(p, dict) and p.get('id') == plan_id)]
        found = len(remaining) != len(plans)
        return remaining

    try:
        saved, _ = current_app.container.storage.update('saved_plans.json', _remove, default=[])
    except CorruptJSONError:
        return jsonify({'status': 'error',
                        'message': 'Saved plans file is unreadable; it was left untouched'}), 500

    if not found:
        return jsonify({'status': 'error', 'message': 'Plan not found'}), 404
    if not saved:
        return jsonify({'status': 'error', 'message': 'Failed to delete plan'}), 500
    return jsonify({'status': 'success'})
