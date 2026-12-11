"""Match review (#617): the queue's order, calibration, and RouteAnalyzer
obeying the rider's answers end to end on synthetic tracks."""

import math

import polyline
import pytest

from src.data_fetcher import Activity
from src.match_feedback import MatchFeedback
from src.match_review import (
    TIER_COMMUTE, build_queue, calibration_suggestion, fit_threshold, scaled_cutoffs,
)
from src.route_comparison import match_score
from tests.test_route_matching_quality import (
    LAT0, LON0, M_PER_DEG_LAT, M_PER_DEG_LON, STAIRCASE, analyzer, densify, partition, route, shift,
)

pytestmark = pytest.mark.unit

CUT = (100.0, 0.85)


def metrics_for(score, by='p95'):
    """(p95_m, coverage) whose match_score under CUT is `score`."""
    if by == 'p95':
        return CUT[0] / score, 0.95
    return 50.0, CUT[1] * score


def pair(a, b, score, direction='home_to_work'):
    p95, cov = metrics_for(score)
    return {'direction': direction, 'a': a, 'b': b, 'p95_m': p95, 'coverage': cov}


def group(gid, members, centre=None, direction='home_to_work'):
    return {'id': gid, 'direction': direction, 'centre': centre or members[0], 'members': members}


# ---------------------------------------------------------------- queue

class TestQueue:
    GROUPS = [
        group('big', list(range(1, 11))),          # 10 rides, centre 1
        group('mid', [20, 21, 22], centre=20),
        group('one', [30]),
        group('two', [40, 41]),
    ]

    def queue(self, pairs, fb=None, **review):
        return build_queue({'pairs': pairs, 'cutoffs': {'max_p95_deviation_m': 100, 'min_coverage': 0.85},
                            **review}, self.GROUPS, fb or MatchFeedback())

    def test_order_follows_impact_then_size_then_closeness(self):
        items = self.queue([
            pair(2, 3, 0.99),        # inside 'big', not a direct match: split candidate
            pair(4, 5, 1.01),        # inside 'big', matches: confirmation
            pair(21, 40, 1.02),      # across mid/two: merge candidate
            pair(5, 41, 0.95),       # across big/two: merge candidate, larger group
            pair(1, 20, 1.03),       # centre vs centre: group-level
            pair(30, 6, 0.9),        # single ride vs large group: group-level
        ])
        ids = [it['id'] for it in items]
        assert ids == ['pair:1_20', 'pair:6_30',              # group-level, closer first
                       'pair:5_41', 'pair:21_40',             # merges, larger group first
                       'pair:2_3', 'pair:4_5']                # split, then confirm
        assert [it['kind'] for it in items[:2]] == ['groups', 'groups']
        assert items[0]['current'] == 'different' and items[-1]['current'] == 'same'

    def test_closest_to_one_first_within_a_tier(self):
        items = self.queue([pair(2, 3, 0.81), pair(4, 5, 0.97), pair(6, 7, 0.9)])
        assert [it['id'] for it in items] == ['pair:4_5', 'pair:6_7', 'pair:2_3']

    def test_outside_the_band_is_not_asked(self):
        assert self.queue([pair(2, 3, 0.7), pair(4, 5, 1.4)]) == []

    def test_one_question_per_pair_of_groups(self):
        items = self.queue([pair(21, 40, 1.04), pair(22, 41, 1.02), pair(21, 41, 0.9)])
        assert [it['id'] for it in items] == ['pair:22_41']

    def test_answered_and_decided_pairs_drop_out(self):
        fb = MatchFeedback().answer_pair(2, 3, 'same').answer_pair(4, 5, 'unsure')
        fb.answer_pair(3, 6, 'same')
        items = self.queue([pair(2, 3, 0.95), pair(4, 5, 0.95), pair(2, 6, 0.95), pair(7, 8, 0.95)], fb)
        # 2-3 answered, 4-5 unsure, 2-6 decided by transitivity (2=3=6).
        assert [it['id'] for it in items] == ['pair:7_8']

    def test_an_answer_between_two_groups_stops_other_questions_about_them(self):
        fb = MatchFeedback().answer_pair(21, 40, 'different')
        assert self.queue([pair(22, 41, 1.02)], fb) == []

    def test_conflicts_come_first(self):
        fb = MatchFeedback().answer_pair(2, 3, 'same').answer_pair(3, 4, 'same')
        fb.answer_pair(2, 4, 'different')
        items = self.queue([pair(1, 20, 1.2)], fb)
        assert items[0]['kind'] == 'conflict' and (items[0]['a'], items[0]['b']) == (2, 4)

    def test_ride_questions_come_last_and_drop_out_when_answered(self):
        review = dict(
            unclassified=[{'activity_id': 90, 'direction': 'home_to_work', 'corridor_share': 0.4},
                          {'activity_id': 91, 'direction': 'work_to_home', 'corridor_share': 0.8}],
            detours=[{'activity_id': 3, 'group_id': 'big', 'ratio': 1.12},
                     {'activity_id': 4, 'group_id': 'big', 'ratio': 1.4}])   # outside the band
        items = self.queue([pair(2, 3, 0.95)], **review)
        assert [it['kind'] for it in items] == ['pair', 'commute', 'commute', 'detour']
        assert [it['a'] for it in items if it['kind'] == 'commute'] == [91, 90]
        fb = MatchFeedback().answer_commute(91, 'no').answer_detour(3, 'yes')
        items = self.queue([], fb, **review)
        assert [(it['kind'], it['a']) for it in items] == [('commute', 90)]

    def test_rides_no_longer_grouped_are_skipped(self):
        assert self.queue([pair(2, 999, 0.95)]) == []

    def test_empty_review(self):
        assert build_queue(None, [], MatchFeedback()) == []


# ---------------------------------------------------------------- calibration

def labelled(n_same, n_diff, same_score, diff_score):
    fb = MatchFeedback()
    k = 0
    for i in range(n_same):
        p95, cov = metrics_for(same_score + 0.001 * i)
        fb.answer_pair(1000 + k, 2000 + k, 'same', {'p95_m': p95, 'coverage': cov})
        k += 1
    for i in range(n_diff):
        p95, cov = metrics_for(diff_score - 0.001 * i)
        fb.answer_pair(1000 + k, 2000 + k, 'different', {'p95_m': p95, 'coverage': cov})
        k += 1
    return fb


class TestCalibration:
    def test_threshold_sits_between_the_answers(self):
        # Rider calls pairs scoring 0.9 the same route and 0.82 different.
        fb = labelled(30, 30, 0.9, 0.82)
        t = fit_threshold(fb.labelled_pairs(), CUT)
        assert 0.82 < t < 0.9
        p95, cov = scaled_cutoffs(CUT, t)
        assert p95 > CUT[0] and cov < CUT[1]
        # Under the new cut-offs the same-route answers match and the others don't.
        assert all((match_score(s['p95_m'], s['coverage'], p95, cov) >= 1.0) == s['same']
                   for s in fb.labelled_pairs())

    def test_one_sided_answers_give_no_threshold(self):
        assert fit_threshold(labelled(10, 0, 0.9, 0.8).labelled_pairs(), CUT) is None

    def test_not_ready_below_the_minimum(self):
        out = calibration_suggestion(labelled(5, 5, 0.9, 0.82), CUT, {}, [], min_answers=50)
        assert out['ready'] is False and out['answers'] == 10 and out['needed'] == 50
        assert 'suggested' not in out

    def test_suggestion_has_before_after_and_held_out(self):
        fb = labelled(30, 30, 0.9, 0.82)
        review = {'pairs': [pair(1, 20, 0.88)]}
        groups = [group('a', [1, 2]), group('b', [20, 21], centre=20)]
        out = calibration_suggestion(fb, CUT, review, groups, min_answers=50)
        assert out['ready'] and out['suggested']['max_p95_deviation_m'] > 100
        assert out['before']['same_would_not_match'] == 30
        assert out['after']['agree'] == 60 and out['after']['different_would_match'] == 0
        assert out['held_out']['fitted'] > out['held_out']['current']
        assert out['estimated_merges'] == 1 and out['estimated_group_change'] == -1

    def test_threshold_is_clamped_to_the_band(self):
        fb = labelled(30, 30, 0.5, 0.3)
        assert fit_threshold(fb.labelled_pairs(), CUT) == pytest.approx(0.8)


# ---------------------------------------------------------------- RouteAnalyzer

def detour(base_waypoints, north=120.0):
    """The staircase with a bump `north` metres off its first leg (east 300-1000 m):
    about 9% of the ride off the route, so a near miss rather than a match."""
    (n0, e0), rest = base_waypoints[0], base_waypoints[1:]
    return [(n0, e0), (0, 300), (north, 300), (north, 1000), (0, 1000)] + rest


class TestAnalyzerObeysAnswers:
    def rides(self):
        base = densify(STAIRCASE)
        a = [route(base) for _ in range(3)]
        b = [route(densify(detour(STAIRCASE))) for _ in range(2)]
        return a, b

    def test_near_miss_is_reported_for_review_but_not_grouped(self, tmp_path):
        a, b = self.rides()
        an = analyzer(tmp_path / 'c')
        groups = an.group_similar_routes(a + b)
        assert len(groups) == 2
        cross = [p for p in an.review_pairs
                 if {p['a'], p['b']} & {r.activity_id for r in a}
                 and {p['a'], p['b']} & {r.activity_id for r in b}]
        assert cross, 'the A/B near misses should be review pairs'
        for p in cross:
            assert 0.8 <= match_score(p['p95_m'], p['coverage'], 100, 0.85) < 1.0
            assert set(p) == {'direction', 'a', 'b', 'p95_m', 'coverage'}   # no coordinates

    def test_same_answer_merges_and_survives_a_regroup(self, tmp_path):
        a, b = self.rides()
        fb = MatchFeedback().answer_pair(a[0].activity_id, b[0].activity_id, 'same')
        cache = tmp_path / 'c'
        an = analyzer(cache, force=False)
        assert len(an.group_similar_routes(a + b)) == 2          # cached without answers
        an = analyzer(cache, force=False)
        an.feedback = fb
        groups = an.group_similar_routes(a + b)                  # the answer invalidates the cache
        assert partition(groups) == {frozenset(r.activity_id for r in a + b)}
        an = analyzer(cache, force=True)
        an.feedback = fb
        assert len(an.group_similar_routes(a + b)) == 1          # and holds on a full regroup

    def test_different_answer_splits(self, tmp_path):
        a, _ = self.rides()
        fb = MatchFeedback().move_out(a[2].activity_id, [r.activity_id for r in a])
        an = analyzer(tmp_path / 'c')
        an.feedback = fb
        groups = an.group_similar_routes(a)
        assert partition(groups) == {frozenset({a[0].activity_id, a[1].activity_id}),
                                     frozenset({a[2].activity_id})}

    def test_transitive_must_links_merge_three_routes(self, tmp_path):
        a, b = self.rides()
        c = [route(densify(shift(STAIRCASE, east=400))) for _ in range(2)]
        fb = MatchFeedback().answer_pair(a[0].activity_id, b[0].activity_id, 'same')
        fb.answer_pair(b[1].activity_id, c[0].activity_id, 'same')
        an = analyzer(tmp_path / 'c')
        an.feedback = fb
        groups = an.group_similar_routes(a + b + c)
        together = next(g for g in partition(groups) if a[0].activity_id in g)
        assert {b[0].activity_id, b[1].activity_id, c[0].activity_id} <= together

    def test_detour_answer_sets_the_plus_flag(self, tmp_path):
        base = densify(STAIRCASE)
        rides = [route(base) for _ in range(3)]
        rides[2].distance *= 1.1                 # 10% long: under the 15% rule
        an = analyzer(tmp_path / 'c')
        (g,) = an.group_similar_routes(rides)
        assert not any(r.is_plus_route for r in g.routes)
        assert [d['activity_id'] for d in an.detour_candidates] == [rides[2].activity_id]
        an = analyzer(tmp_path / 'c')
        an.feedback = MatchFeedback().answer_detour(rides[2].activity_id, 'yes')
        (g,) = an.group_similar_routes(rides)
        assert {r.activity_id for r in g.routes if r.is_plus_route} == {rides[2].activity_id}

    def test_commute_answer_classifies_an_unclassified_ride(self, tmp_path):
        # Starts ~1 km from home and ends ~1 km from work: a near miss, and with
        # no commute corridor yet it can't be classified by shape.
        an = analyzer(tmp_path / 'c')
        home, work = (an.home.lat, an.home.lon), (an.work.lat, an.work.lon)
        start = (home[0] + 1000 / M_PER_DEG_LAT, home[1])
        end = (work[0] - 1000 / M_PER_DEG_LAT, work[1])
        coords = [start, ((start[0] + end[0]) / 2, start[1]), end]
        act = Activity(id=4242, name='Ride', type='Ride', start_latlng=start, end_latlng=end,
                       polyline=polyline.encode(coords), distance=9000.0)
        an.activities = [act]
        assert an.extract_routes() == []
        assert [u['activity_id'] for u in an.unclassified_rides] == [4242]
        an.feedback = MatchFeedback().answer_commute(4242, 'yes', 'home_to_work')
        (r,) = an.extract_routes()
        assert r.activity_id == 4242 and r.direction == 'home_to_work'
        assert an.unclassified_rides == []

    def test_no_answers_keeps_the_plain_cache_key(self, tmp_path):
        an = analyzer(tmp_path / 'c')
        assert an._groups_cache_config()['feedback'] is None

    def test_calibrated_cutoffs_are_used(self, tmp_path):
        an = analyzer(tmp_path / 'c')
        fb = MatchFeedback().apply_cutoffs(125.0, 0.8, previous=(100.0, 0.85))
        an2 = type(an)([], an.home, an.work, an.config, n_workers=1, cache_dir=tmp_path / 'c2',
                       enable_geocoding=False, feedback=fb)
        assert (an2.max_p95_deviation_m, an2.min_coverage) == (125.0, 0.8)
        assert an2._groups_cache_config()['feedback'] is not None
