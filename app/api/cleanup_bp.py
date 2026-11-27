"""
Data Cleanup API (#628/#633).

  GET  /api/cleanup/status            connection, counts, refresh/runner state, warnings
  GET  /api/cleanup/findings          duplicate groups, fragments, name-sync pairs + decisions/results
  POST /api/cleanup/refresh           {fetch_garmin: bool} — re-fetch Garmin history and re-run detection
  POST /api/cleanup/decision          {item_id, state, keep?, delete_ids?, rename?, name?, id?}
  GET  /api/cleanup/bulk-renames      counts + criteria for the bulk rename approval
  POST /api/cleanup/bulk-renames      {include_import_titles: bool}
  POST /api/cleanup/bulk-sensor-fragments
  POST /api/cleanup/run               start (or resume) the Garmin action runner
  POST /api/cleanup/stop              stop after the current action
  POST /api/cleanup/reconcile         apply finished work + Strava marks to the activity cache
  POST /api/cleanup/undo-renames      {since?: iso} — queue renames back to the old names
"""

from flask import Blueprint, current_app, jsonify, request

from app.extensions import limiter
from src.secure_logger import SecureLogger

logger = SecureLogger(__name__)

bp = Blueprint('cleanup', __name__, url_prefix='/api/cleanup')


def _svc():
    return current_app.container.get_cleanup_service()


@bp.route('/status')
def status():
    return jsonify(_svc().status())


@bp.route('/findings')
def findings():
    return jsonify(_svc().findings())


@bp.route('/refresh', methods=['POST'])
@limiter.limit("6 per minute")
def refresh():
    data = request.get_json(silent=True) or {}
    started = _svc().start_refresh(fetch_garmin=bool(data.get('fetch_garmin', True)))
    if not started:
        return jsonify({'status': 'busy', 'message': 'A refresh or cleanup batch is already running.'}), 409
    return jsonify({'status': 'started'})


@bp.route('/decision', methods=['POST'])
@limiter.limit("240 per minute")
def decision():
    data = request.get_json(silent=True) or {}
    item_id = str(data.get('item_id') or '')
    if not item_id:
        return jsonify({'status': 'error', 'message': 'item_id is required'}), 400
    try:
        saved = _svc().set_decision(item_id, data)
    except ValueError as e:
        return jsonify({'status': 'error', 'message': str(e)}), 400
    return jsonify({'status': 'ok', 'decision': saved})


@bp.route('/bulk-renames', methods=['GET'])
def bulk_renames_preview():
    return jsonify(_svc().bulk_renames_preview())


@bp.route('/bulk-renames', methods=['POST'])
@limiter.limit("10 per minute")
def bulk_renames():
    data = request.get_json(silent=True) or {}
    n = _svc().bulk_approve_renames(include_import_titles=bool(data.get('include_import_titles')))
    return jsonify({'status': 'ok', 'approved': n})


@bp.route('/bulk-sensor-fragments', methods=['POST'])
@limiter.limit("10 per minute")
def bulk_sensor_fragments():
    return jsonify({'status': 'ok', 'approved': _svc().bulk_approve_sensor_fragments()})


@bp.route('/run', methods=['POST'])
@limiter.limit("10 per minute")
def run():
    svc = _svc()
    if not svc.queue():
        return jsonify({'status': 'empty', 'message': 'Nothing approved is waiting to run.'}), 400
    if not svc.start_run():
        return jsonify({'status': 'busy', 'message': 'Already running, or a refresh is in progress.'}), 409
    return jsonify({'status': 'started'})


@bp.route('/stop', methods=['POST'])
def stop():
    return jsonify({'status': 'stopping' if _svc().stop_run() else 'not_running'})


@bp.route('/reconcile', methods=['POST'])
@limiter.limit("6 per minute")
def reconcile():
    svc = _svc()
    if svc.run_status().get('status') in ('running', 'paused'):
        return jsonify({'status': 'busy', 'message': 'Wait for the running batch to finish.'}), 409
    try:
        report = svc.after_batch()
    except Exception as e:
        logger.error(f"Cleanup reconcile failed: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': str(e)}), 500
    return jsonify({'status': 'ok', 'report': report})


@bp.route('/undo-renames', methods=['POST'])
@limiter.limit("6 per minute")
def undo_renames():
    data = request.get_json(silent=True) or {}
    n = _svc().revert_renames(since=data.get('since'))
    return jsonify({'status': 'ok', 'queued': n})
