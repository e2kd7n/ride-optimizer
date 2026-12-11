"""
MatchReviewService: the rider confirms uncertain route matches (#617).

Reads the analysis outputs through RideRepository (route groups and
data/match_review.json) and the rider's answers from data/match_feedback.json
(src/match_feedback.py). Answers are rules for the next analysis run; nothing
here regroups. ``apply()`` (and a move or merge from the route detail page)
spawns the analysis process, as /api/analyze does (#657).

Nothing here logs coordinates, activity IDs or route names.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Tuple

from src.config_schema import setting
from src.match_feedback import FeedbackStore, MatchFeedback
from src.match_review import build_queue, calibration_suggestion
from src.route_comparison import match_score
from src.secure_logger import SecureLogger

logger = SecureLogger(__name__)

DIRECTIONS = ('home_to_work', 'work_to_home')


class MatchReviewError(ValueError):
    """A request the service can't carry out (bad IDs, unknown answer)."""


def _get(obj, name, default=None):
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


class MatchReviewService:

    def __init__(self, repository, config=None,
                 regroup: Optional[Callable[[str], bool]] = None,
                 is_analysis_running: Optional[Callable[[], bool]] = None):
        self.repository = repository
        if config is None:
            from src.config_manager import ConfigManager
            config = ConfigManager.get_instance()
        self.config = config
        self.store = FeedbackStore(repository.storage)
        self._regroup = regroup
        self._is_running = is_analysis_running

    # --- settings ---

    def _band(self) -> Tuple[float, float]:
        return (float(setting(self.config, 'match_review.band_low')),
                float(setting(self.config, 'match_review.band_high')))

    def _plus_band(self) -> Tuple[float, float]:
        return (float(setting(self.config, 'match_review.detour_ratio_low')),
                float(setting(self.config, 'match_review.detour_ratio_high')))

    def _base_cutoffs(self) -> Tuple[float, float]:
        return (float(setting(self.config, 'route_analysis.max_p95_deviation_m')),
                float(setting(self.config, 'route_analysis.min_coverage')))

    # --- data ---

    def _groups(self) -> List[Dict[str, Any]]:
        out = []
        for g in self.repository.get_route_groups():
            rep = _get(g, 'representative_route')
            routes = _get(g, 'routes') or []
            out.append({
                'id': _get(g, 'id'),
                'name': _get(g, 'name'),
                'direction': _get(g, 'direction'),
                'centre': int(_get(rep, 'activity_id')),
                'members': [int(_get(r, 'activity_id')) for r in routes],
            })
        return out

    def _group_by_id(self, group_id: str):
        for g in self.repository.get_route_groups():
            if _get(g, 'id') == group_id:
                return g
        raise MatchReviewError('Route not found')

    def _ride(self, activity_id: int) -> Optional[Dict[str, Any]]:
        """A ride for the review map: from the route groups, else from the
        activity cache (unclassified rides aren't grouped)."""
        for g in self.repository.get_route_groups():
            for r in _get(g, 'routes') or []:
                if int(_get(r, 'activity_id')) == activity_id:
                    return {
                        'activity_id': activity_id,
                        'name': _get(r, 'activity_name') or '',
                        'timestamp': _get(r, 'timestamp'),
                        'distance_km': (_get(r, 'distance') or 0) / 1000,
                        'coordinates': self._coords(r),
                        'group_id': _get(g, 'id'),
                        'group_name': _get(g, 'name'),
                        'group_size': len(_get(g, 'routes') or []),
                        'is_centre': int(_get(_get(g, 'representative_route'), 'activity_id')) == activity_id,
                        'is_plus_route': bool(_get(r, 'is_plus_route')),
                    }
        for a in self.repository.get_activities():
            if int(a.id) == activity_id:
                from src.geometry_codec import decode_coords
                coords = decode_coords(a.polyline) if a.polyline else []
                return {
                    'activity_id': activity_id, 'name': a.name or '',
                    'timestamp': a.start_date, 'distance_km': (a.distance or 0) / 1000,
                    'coordinates': [list(p) for p in coords],
                    'group_id': None, 'group_name': None, 'group_size': 0,
                    'is_centre': False, 'is_plus_route': False,
                }
        return None

    @staticmethod
    def _coords(route) -> list:
        coords = route.get('coordinates') if isinstance(route, dict) else route.coordinates
        if coords is None and isinstance(route, dict):
            from src.geometry_codec import coords_from
            coords = coords_from(route)
        return [list(p) for p in coords or []]

    def feedback(self) -> MatchFeedback:
        return self.store.load()

    # --- queue ---

    def queue(self, limit: int = 50, offset: int = 0) -> Dict[str, Any]:
        review = self.repository.get_match_review()
        fb = self.feedback()
        items = build_queue(review, self._groups(), fb, band=self._band(),
                            plus_band=self._plus_band())
        return {
            'status': 'ok',
            'total': len(items),
            'items': items[offset:offset + limit],
            **self._state(review, fb),
        }

    def count(self) -> int:
        review = self.repository.get_match_review()
        return len(build_queue(review, self._groups(), self.feedback(), band=self._band(),
                               plus_band=self._plus_band()))

    def _state(self, review: Dict[str, Any], fb: MatchFeedback) -> Dict[str, Any]:
        generated = review.get('generated_at') or ''
        stamps = ([l.get('at') for l in fb.links.values()]
                  + [c.get('at') for c in fb.commute.values()]
                  + [d.get('at') for d in fb.detour.values()])
        pending = sum(1 for s in stamps if s and s > generated)
        used = review.get('cutoffs') or {}
        effective = fb.effective_cutoffs(*self._base_cutoffs())
        if review and (used.get('max_p95_deviation_m'), used.get('min_coverage')) != effective:
            pending += 1  # cut-offs applied or undone since the last run
        return {
            'answers': fb.answer_count(),
            'pending_answers': pending,
            'has_review_data': bool(review),
            'analysis_running': bool(self._is_running and self._is_running()),
        }

    def detail(self, kind: str, a: int, b: Optional[int] = None) -> Dict[str, Any]:
        """Both rides of a question, with tracks, for the review map."""
        ride_a = self._ride(a)
        if ride_a is None:
            raise MatchReviewError('Ride not found')
        out: Dict[str, Any] = {'status': 'ok', 'kind': kind, 'a': ride_a, 'b': None}
        if kind == 'commute':
            direction = None
            for u in self.repository.get_match_review().get('unclassified') or []:
                if int(u['activity_id']) == a:
                    direction = u.get('direction')
            # Compare with the most-ridden route in that direction.
            groups = [g for g in self._groups() if g['direction'] == direction]
            if groups:
                main = max(groups, key=lambda g: len(g['members']))
                out['b'] = self._ride(main['centre'])
            out['direction'] = direction
            return out
        if b is None:
            raise MatchReviewError('Two rides are needed')
        ride_b = self._ride(b)
        if ride_b is None:
            raise MatchReviewError('Ride not found')
        out['b'] = ride_b
        metrics = self._pair_metrics(a, b)
        if metrics:
            p95, cov = self.feedback().effective_cutoffs(*self._base_cutoffs())
            out['metrics'] = dict(metrics, score=match_score(metrics['p95_m'], metrics['coverage'], p95, cov))
        link = self.feedback().link(a, b)
        out['answer'] = link and ('same' if link['kind'] == 'must' else 'different')
        return out

    def _pair_metrics(self, a: int, b: int) -> Optional[Dict[str, float]]:
        lo, hi = min(a, b), max(a, b)
        for p in self.repository.get_match_review().get('pairs') or []:
            if min(int(p['a']), int(p['b'])) == lo and max(int(p['a']), int(p['b'])) == hi:
                return {'p95_m': float(p['p95_m']), 'coverage': float(p['coverage'])}
        return None

    # --- answers ---

    def answer(self, data: Dict[str, Any]) -> Dict[str, Any]:
        kind = data.get('kind')
        answer = data.get('answer')
        try:
            a = int(data.get('a'))
            b = int(data['b']) if data.get('b') is not None else None
        except (TypeError, ValueError):
            raise MatchReviewError('Ride IDs must be numbers')

        if kind in ('pair', 'groups'):
            if b is None:
                raise MatchReviewError('Two rides are needed')
            if answer not in ('same', 'different', 'unsure'):
                raise MatchReviewError('Answer must be same, different or unsure')
            metrics = self._pair_metrics(a, b)
            self._update(lambda fb: fb.answer_pair(a, b, answer, metrics))
        elif kind == 'conflict':
            if b is None or answer not in ('same', 'different'):
                raise MatchReviewError('Answer must be same or different')
            self._update(lambda fb: fb.resolve_conflict(a, b, answer))
        elif kind == 'commute':
            if answer not in ('yes', 'no'):
                raise MatchReviewError('Answer must be yes or no')
            direction = data.get('direction')
            if answer == 'yes' and direction not in DIRECTIONS:
                raise MatchReviewError('Direction must be home_to_work or work_to_home')
            self._update(lambda fb: fb.answer_commute(a, answer, direction))
        elif kind == 'detour':
            if answer not in ('yes', 'no'):
                raise MatchReviewError('Answer must be yes or no')
            self._update(lambda fb: fb.answer_detour(a, answer))
        else:
            raise MatchReviewError('Unknown question kind')
        logger.info(f"Match review: recorded a {kind} answer")
        return {'status': 'ok', 'remaining': self.count()}

    def forget(self, a: int, b: int) -> Dict[str, Any]:
        self._update(lambda fb: fb.forget_pair(a, b))
        return {'status': 'ok'}

    def _update(self, mutate) -> MatchFeedback:
        try:
            return self.store.update(mutate)
        except ValueError as e:
            raise MatchReviewError(str(e))

    # --- route detail actions ---

    def move_out(self, group_id: str, activity_id: int) -> Dict[str, Any]:
        group = self._group_by_id(group_id)
        members = [int(_get(r, 'activity_id')) for r in _get(group, 'routes') or []]
        if activity_id not in members:
            raise MatchReviewError('That ride is not in this route')
        if len(members) < 2:
            raise MatchReviewError('A one-ride route has nothing to move out of')
        self._update(lambda fb: fb.move_out(activity_id, members))
        logger.info("Match review: moved a ride out of a route")
        return {'status': 'ok', 'regrouping': self._start_regroup('move ride out')}

    def merge_targets(self, group_id: str) -> Dict[str, Any]:
        group = self._group_by_id(group_id)
        direction = _get(group, 'direction')
        targets = [{'id': _get(g, 'id'), 'name': _get(g, 'name'),
                    'uses': len(_get(g, 'routes') or [])}
                   for g in self.repository.get_route_groups()
                   if _get(g, 'direction') == direction and _get(g, 'id') != group_id]
        targets.sort(key=lambda t: (-t['uses'], t['name'] or ''))
        return {'status': 'ok', 'targets': targets}

    def merge(self, group_id: str, target_group_id: str) -> Dict[str, Any]:
        if group_id == target_group_id:
            raise MatchReviewError('Pick a different route to merge with')
        group = self._group_by_id(group_id)
        target = self._group_by_id(target_group_id)
        if _get(group, 'direction') != _get(target, 'direction'):
            raise MatchReviewError('Both routes must go the same way')
        rides = [int(_get(r, 'activity_id')) for r in _get(group, 'routes') or []]
        centre = int(_get(_get(target, 'representative_route'), 'activity_id'))
        self._update(lambda fb: fb.merge(rides, centre))
        logger.info("Match review: merged two routes")
        return {'status': 'ok', 'regrouping': self._start_regroup('merge routes')}

    # --- applying ---

    def _start_regroup(self, reason: str) -> bool:
        if self._regroup is None:
            return False
        try:
            return bool(self._regroup(reason))
        except Exception as e:
            logger.error(f"Could not start the regroup: {e}")
            return False

    def apply(self) -> Dict[str, Any]:
        started = self._start_regroup('match review answers')
        return {'status': 'ok', 'regrouping': started}

    def status(self) -> Dict[str, Any]:
        review = self.repository.get_match_review()
        fb = self.feedback()
        return {'status': 'ok', **self._state(review, fb),
                'cutoffs': dict(zip(('max_p95_deviation_m', 'min_coverage'),
                                    fb.effective_cutoffs(*self._base_cutoffs()))),
                'calibrated': bool((fb.cutoffs or {}).get('active'))}

    # --- calibration ---

    def calibration(self) -> Dict[str, Any]:
        fb = self.feedback()
        result = calibration_suggestion(
            fb, self._base_cutoffs(), self.repository.get_match_review(), self._groups(),
            min_answers=int(setting(self.config, 'match_review.calibration_min_answers')))
        return {'status': 'ok', **result}

    def apply_calibration(self, confirm: bool) -> Dict[str, Any]:
        if not confirm:
            raise MatchReviewError('Confirm the new cut-offs to apply them')
        suggestion = self.calibration()
        if not suggestion.get('ready') or not suggestion.get('suggested'):
            raise MatchReviewError(suggestion.get('reason') or 'Not enough answers to calibrate yet')
        new = suggestion['suggested']
        summary = {k: suggestion.get(k) for k in ('answers', 'before', 'after', 'held_out',
                                                   'estimated_group_change', 'score_threshold')}

        def _apply(fb: MatchFeedback):
            previous = fb.effective_cutoffs(*self._base_cutoffs())
            fb.apply_cutoffs(new['max_p95_deviation_m'], new['min_coverage'], previous, summary)

        self._update(_apply)
        logger.info("Match review: applied calibrated cut-offs")
        return {'status': 'ok', 'applied': new, 'regrouping': self._start_regroup('calibrated cut-offs')}

    def undo_calibration(self) -> Dict[str, Any]:
        self._update(lambda fb: fb.undo_cutoffs(self._base_cutoffs()))
        logger.info("Match review: removed calibrated cut-offs")
        return {'status': 'ok', 'regrouping': self._start_regroup('undo calibration')}
