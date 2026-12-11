"""Match review endpoints and page (#617)."""

import json

import pytest

from app.services.match_review_service import MatchReviewService
from src.json_storage import JSONStorage
from src.match_feedback import FeedbackStore
from src.route_analyzer import Route, RouteGroup

pytestmark = pytest.mark.unit


class _Cfg:
    """Schema defaults for every setting."""

    def get(self, key, default=None):
        return default


def _route(aid, direction='home_to_work', distance=9000.0, name='Ride to work'):
    return Route(activity_id=aid, direction=direction,
                 coordinates=[(10.0, 20.0 + aid * 1e-4), (10.01, 20.01)],
                 distance=distance, duration=1800, elevation_gain=10.0,
                 timestamp='2026-05-01T08:00:00Z', average_speed=5.0, activity_name=name)


def _group(gid, ids, direction='home_to_work', name=None):
    routes = [_route(i, direction) for i in ids]
    return RouteGroup(id=gid, direction=direction, routes=routes, representative_route=routes[0],
                      frequency=len(routes), name=name or gid)


class FakeRepository:
    def __init__(self, data_dir):
        self.storage = JSONStorage(str(data_dir))
        self.groups = [_group('home_to_work_0', [1, 2, 3, 4], name='Lakefront'),
                       _group('home_to_work_1', [10, 11], name='Inland <b>'),
                       _group('work_to_home_0', [20, 21], direction='work_to_home')]

    def get_route_groups(self):
        return self.groups

    def get_match_review(self):
        return self.storage.read('match_review.json', default={}) or {}

    def get_activities(self):
        return []


@pytest.fixture
def review(tmp_path):
    from launch import app
    app.config['TESTING'] = True
    repo = FakeRepository(tmp_path)
    repo.storage.write('match_review.json', {
        'generated_at': '2026-01-01T00:00:00',
        'cutoffs': {'max_p95_deviation_m': 100.0, 'min_coverage': 0.85},
        'pairs': [
            {'direction': 'home_to_work', 'a': 1, 'b': 10, 'p95_m': 104.0, 'coverage': 0.93},
            {'direction': 'home_to_work', 'a': 2, 'b': 3, 'p95_m': 115.0, 'coverage': 0.9},
        ],
        'unclassified': [], 'detours': [],
    })
    regroups = []
    svc = MatchReviewService(repo, config=_Cfg(), regroup=lambda reason: regroups.append(reason) or True,
                             is_analysis_running=lambda: False)
    previous = app.container.match_review_service
    app.container.match_review_service = svc
    try:
        with app.test_client() as client:
            yield client, svc, repo, regroups, tmp_path
    finally:
        app.container.match_review_service = previous


def test_analysis_writes_the_review_file(tmp_path):
    """AnalysisService saves what the queue needs, and no coordinates."""
    from types import SimpleNamespace
    from app.services.analysis_service import AnalysisService
    from src.match_feedback import MatchFeedback
    svc = AnalysisService()
    svc.storage = JSONStorage(str(tmp_path))
    analyzer = SimpleNamespace(
        max_p95_deviation_m=100.0, min_coverage=0.85, review_band=(0.8, 1.05),
        review_pairs=[{'direction': 'home_to_work', 'a': 1, 'b': 2, 'p95_m': 104.0, 'coverage': 0.9}],
        unclassified_rides=[{'activity_id': 5, 'direction': 'work_to_home', 'corridor_share': 0.4}],
        detour_candidates=[{'activity_id': 2, 'group_id': 'g', 'ratio': 1.1}])
    svc._save_match_review(analyzer, MatchFeedback(), '2026-01-01T00:00:00')
    data = json.loads((tmp_path / 'match_review.json').read_text())
    assert data['generated_at'] == '2026-01-01T00:00:00' and data['feedback_key'] is None
    assert data['pairs'][0]['p95_m'] == 104.0 and data['unclassified'][0]['activity_id'] == 5
    assert 'coordinates' not in json.dumps(data) and 'polyline' not in json.dumps(data)


def test_page_renders_with_nav_entry(review):
    client, *_ = review
    resp = client.get('/match-review.html')
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert 'Match review' in html and '/js/match-review.js' in html and '/js/match-review-core.js' in html
    assert 'href="/match-review.html"' in html and 'aria-current="page"' in html
    assert 'data-review-badge' in html


def test_badge_markup_on_other_pages(review):
    client, *_ = review
    html = client.get('/routes.html').get_data(as_text=True)
    assert 'data-review-badge' in html and 'href="/match-review.html"' in html


def test_queue_and_count(review):
    client, *_ = review
    q = client.get('/api/match-review/queue').get_json()
    assert q['status'] == 'ok' and q['total'] == 2
    assert [it['id'] for it in q['items']] == ['pair:1_10', 'pair:2_3']   # group-level first
    assert q['items'][0]['kind'] == 'groups' and q['pending_answers'] == 0
    assert client.get('/api/match-review/count').get_json()['count'] == 2


def test_count_is_zero_without_review_data(review):
    client, _, repo, _, tmp_path = review
    (tmp_path / 'match_review.json').unlink()
    assert client.get('/api/match-review/count').get_json()['count'] == 0
    assert client.get('/api/match-review/queue').get_json()['has_review_data'] is False


def test_detail_returns_both_rides(review):
    client, *_ = review
    d = client.get('/api/match-review/detail?kind=pair&a=1&b=10').get_json()
    assert d['a']['activity_id'] == 1 and d['b']['group_name'] == 'Inland <b>'
    assert len(d['a']['coordinates']) == 2 and d['metrics']['p95_m'] == 104.0
    assert d['metrics']['score'] == pytest.approx(100 / 104)
    assert client.get('/api/match-review/detail?kind=pair&a=1&b=999').status_code == 404
    assert client.get('/api/match-review/detail?kind=pair').status_code == 400


def test_answer_is_stored_and_leaves_the_queue(review):
    client, _, repo, _, tmp_path = review
    r = client.post('/api/match-review/answer', json={'kind': 'groups', 'a': 1, 'b': 10, 'answer': 'same'})
    assert r.status_code == 200 and r.get_json()['remaining'] == 1
    fb = FeedbackStore(repo.storage).load()
    assert fb.must_links() == [(1, 10)] and fb.link(1, 10)['p95_m'] == 104.0
    q = client.get('/api/match-review/queue').get_json()
    assert [it['id'] for it in q['items']] == ['pair:2_3'] and q['pending_answers'] == 1
    stored = json.loads((tmp_path / 'match_feedback.json').read_text())
    assert stored['links']['1_10']['kind'] == 'must'


def test_bad_answers_are_rejected(review):
    client, *_ = review
    for body in ({'kind': 'pair', 'a': 1, 'b': 10, 'answer': 'maybe'},
                 {'kind': 'pair', 'a': 'x', 'b': 10, 'answer': 'same'},
                 {'kind': 'pair', 'a': 1, 'answer': 'same'},
                 {'kind': 'commute', 'a': 5, 'answer': 'yes'},          # no direction
                 {'kind': 'nonsense', 'a': 1, 'answer': 'yes'}):
        assert client.post('/api/match-review/answer', json=body).status_code == 400, body


def test_unsure_and_forget(review):
    client, _, repo, _, _ = review
    client.post('/api/match-review/answer', json={'kind': 'pair', 'a': 2, 'b': 3, 'answer': 'unsure'})
    assert client.get('/api/match-review/count').get_json()['count'] == 1
    assert client.post('/api/match-review/forget', json={'a': 2, 'b': 3}).status_code == 200
    assert client.get('/api/match-review/count').get_json()['count'] == 2


def test_commute_and_detour_answers(review):
    client, _, repo, _, _ = review
    assert client.post('/api/match-review/answer', json={
        'kind': 'commute', 'a': 77, 'answer': 'yes', 'direction': 'work_to_home'}).status_code == 200
    assert client.post('/api/match-review/answer', json={
        'kind': 'detour', 'a': 3, 'answer': 'no'}).status_code == 200
    fb = FeedbackStore(repo.storage).load()
    assert fb.commute_answer(77)['direction'] == 'work_to_home' and fb.detour_answer(3) is False


def test_move_out_records_cannot_links_and_regroups(review):
    client, _, repo, regroups, _ = review
    r = client.post('/api/match-review/move-out', json={'group_id': 'home_to_work_0', 'activity_id': 4})
    assert r.status_code == 200 and r.get_json()['regrouping'] is True
    assert regroups == ['move ride out']
    assert FeedbackStore(repo.storage).load().cannot_links() == [(1, 4), (2, 4), (3, 4)]
    assert client.post('/api/match-review/move-out', json={
        'group_id': 'home_to_work_0', 'activity_id': 99}).status_code == 400
    assert client.post('/api/match-review/move-out', json={
        'group_id': 'nope', 'activity_id': 1}).status_code == 404


def test_merge_targets_and_merge(review):
    client, _, repo, regroups, _ = review
    t = client.get('/api/match-review/merge-targets/home_to_work_1').get_json()
    assert [x['id'] for x in t['targets']] == ['home_to_work_0']      # same direction only
    r = client.post('/api/match-review/merge', json={'group_id': 'home_to_work_1',
                                                     'target_group_id': 'home_to_work_0'})
    assert r.status_code == 200 and regroups == ['merge routes']
    assert FeedbackStore(repo.storage).load().must_links() == [(1, 10), (1, 11)]
    assert client.post('/api/match-review/merge', json={
        'group_id': 'home_to_work_1', 'target_group_id': 'work_to_home_0'}).status_code == 400


def test_apply_spawns_a_regroup(review):
    client, _, _, regroups, _ = review
    assert client.post('/api/match-review/apply').get_json()['regrouping'] is True
    assert regroups == ['match review answers']


def test_calibration_needs_answers_and_confirmation(review):
    client, *_ = review
    c = client.get('/api/match-review/calibration').get_json()
    assert c['ready'] is False and c['needed'] == 50
    assert client.post('/api/match-review/calibration/apply', json={}).status_code == 400
    assert client.post('/api/match-review/calibration/apply', json={'confirm': True}).status_code == 400


def test_calibration_apply_and_undo(review):
    client, svc, repo, regroups, _ = review

    def answers(fb):
        for k in range(30):
            fb.answer_pair(100 + k, 200 + k, 'same', {'p95_m': 100 / 0.9, 'coverage': 0.95})
            fb.answer_pair(300 + k, 400 + k, 'different', {'p95_m': 100 / 0.82, 'coverage': 0.95})
    FeedbackStore(repo.storage).update(answers)
    c = client.get('/api/match-review/calibration').get_json()
    assert c['ready'] and c['suggested']['max_p95_deviation_m'] > 100
    r = client.post('/api/match-review/calibration/apply', json={'confirm': True})
    assert r.status_code == 200 and regroups == ['calibrated cut-offs']
    status = client.get('/api/match-review/status').get_json()
    assert status['calibrated'] and status['cutoffs']['max_p95_deviation_m'] > 100
    assert status['pending_answers'] >= 1
    client.post('/api/match-review/calibration/undo')
    status = client.get('/api/match-review/status').get_json()
    assert not status['calibrated'] and status['cutoffs']['max_p95_deviation_m'] == 100.0
