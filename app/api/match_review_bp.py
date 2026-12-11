"""
Match review API (#617): the rider confirms uncertain route matches.

  GET  /api/match-review/queue?limit=&offset=   ordered questions + answer state
  GET  /api/match-review/count                  queue length (the nav badge)
  GET  /api/match-review/detail?kind=&a=&b=     both rides of a question, with tracks
  GET  /api/match-review/status                 answers, pending answers, cut-offs
  POST /api/match-review/answer                 {kind, a, b?, answer, direction?}
  POST /api/match-review/forget                 {a, b} — drop the answer for a pair
  POST /api/match-review/apply                  regroup now with the answers
  POST /api/match-review/move-out               {group_id, activity_id}
  POST /api/match-review/merge                  {group_id, target_group_id}
  GET  /api/match-review/merge-targets/<group_id>
  GET  /api/match-review/calibration            suggested cut-offs + before/after
  POST /api/match-review/calibration/apply      {confirm: true}
  POST /api/match-review/calibration/undo

Answers are rules for the next analysis run (data/match_feedback.json);
regrouping happens in the analysis process, never in this request.
"""

from flask import Blueprint, current_app, jsonify, request

from app.extensions import limiter
from app.services.match_review_service import MatchReviewError
from src.secure_logger import SecureLogger

logger = SecureLogger(__name__)

bp = Blueprint('match_review', __name__, url_prefix='/api/match-review')


def _svc():
    return current_app.container.get_match_review_service()


def _int_arg(name, default=None, lo=None, hi=None):
    try:
        value = int(request.args.get(name, default))
    except (TypeError, ValueError):
        return default
    if lo is not None:
        value = max(lo, value)
    if hi is not None:
        value = min(hi, value)
    return value


def _error(e, code=400):
    return jsonify({'status': 'error', 'message': str(e)}), code


@bp.errorhandler(MatchReviewError)
def _review_error(e):
    return _error(e, 404 if 'not found' in str(e).lower() else 400)


@bp.route('/queue')
def queue():
    return jsonify(_svc().queue(limit=_int_arg('limit', 50, 1, 500),
                                offset=_int_arg('offset', 0, 0)))


@bp.route('/count')
@limiter.exempt
def count():
    try:
        return jsonify({'status': 'ok', 'count': _svc().count()})
    except Exception as e:  # the badge must never break a page
        logger.warning(f"Match review count failed: {e}")
        return jsonify({'status': 'ok', 'count': 0})


@bp.route('/detail')
def detail():
    kind = request.args.get('kind', 'pair')
    a = _int_arg('a')
    b = _int_arg('b')
    if a is None:
        return _error('a is required')
    return jsonify(_svc().detail(kind, a, b))


@bp.route('/status')
def status():
    return jsonify(_svc().status())


@bp.route('/answer', methods=['POST'])
@limiter.limit("240 per minute")
def answer():
    return jsonify(_svc().answer(request.get_json(silent=True) or {}))


@bp.route('/forget', methods=['POST'])
@limiter.limit("60 per minute")
def forget():
    data = request.get_json(silent=True) or {}
    try:
        a, b = int(data.get('a')), int(data.get('b'))
    except (TypeError, ValueError):
        return _error('a and b must be ride IDs')
    return jsonify(_svc().forget(a, b))


@bp.route('/apply', methods=['POST'])
@limiter.limit("6 per minute")
def apply():
    return jsonify(_svc().apply())


@bp.route('/move-out', methods=['POST'])
@limiter.limit("30 per minute")
def move_out():
    data = request.get_json(silent=True) or {}
    group_id = str(data.get('group_id') or '')
    try:
        activity_id = int(data.get('activity_id'))
    except (TypeError, ValueError):
        return _error('activity_id must be a ride ID')
    if not group_id:
        return _error('group_id is required')
    return jsonify(_svc().move_out(group_id, activity_id))


@bp.route('/merge', methods=['POST'])
@limiter.limit("30 per minute")
def merge():
    data = request.get_json(silent=True) or {}
    group_id = str(data.get('group_id') or '')
    target = str(data.get('target_group_id') or '')
    if not group_id or not target:
        return _error('group_id and target_group_id are required')
    return jsonify(_svc().merge(group_id, target))


@bp.route('/merge-targets/<group_id>')
def merge_targets(group_id):
    return jsonify(_svc().merge_targets(group_id))


@bp.route('/calibration')
def calibration():
    return jsonify(_svc().calibration())


@bp.route('/calibration/apply', methods=['POST'])
@limiter.limit("6 per minute")
def calibration_apply():
    data = request.get_json(silent=True) or {}
    return jsonify(_svc().apply_calibration(data.get('confirm') is True))


@bp.route('/calibration/undo', methods=['POST'])
@limiter.limit("6 per minute")
def calibration_undo():
    return jsonify(_svc().undo_calibration())
