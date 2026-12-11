"""The rider's match answers as rules (#617): storage, links and clustering."""

import json
import os
import random
import stat
import sys

import numpy as np
import pytest

from src.json_storage import CorruptJSONError, JSONStorage
from src.match_feedback import (
    CANNOT, MUST, FeedbackStore, MatchFeedback, link_conflicts, must_blocks, must_path, pair_key,
)
from src.route_comparison import cluster_by_centres

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------- MatchFeedback

class TestAnswers:
    def test_same_and_different_become_links_and_latest_wins(self):
        fb = MatchFeedback()
        fb.answer_pair(5, 2, 'same', {'p95_m': 110.0, 'coverage': 0.9})
        assert fb.must_links() == [(2, 5)] and fb.cannot_links() == []
        assert fb.link(2, 5)['p95_m'] == 110.0
        fb.answer_pair(2, 5, 'different')
        assert fb.must_links() == [] and fb.cannot_links() == [(2, 5)]

    def test_unsure_is_remembered_but_is_not_a_rule(self):
        fb = MatchFeedback().answer_pair(1, 2, 'same').answer_pair(1, 2, 'unsure')
        assert fb.must_links() == [] and pair_key(1, 2) in fb.unsure
        assert fb.grouping_key() is None

    def test_bad_answers_are_rejected(self):
        fb = MatchFeedback()
        with pytest.raises(ValueError):
            fb.answer_pair(1, 2, 'maybe')
        with pytest.raises(ValueError):
            fb.answer_pair(1, 1, 'same')
        with pytest.raises(ValueError):
            fb.answer_commute(1, 'yes')  # needs a direction
        with pytest.raises(ValueError):
            fb.answer_detour(1, 'perhaps')

    def test_move_out_cannot_links_every_other_member(self):
        fb = MatchFeedback().answer_pair(1, 2, 'same')
        fb.move_out(1, [1, 2, 3, 4])
        assert fb.cannot_links() == [(1, 2), (1, 3), (1, 4)]
        assert fb.must_links() == []  # the old must-link was replaced
        assert all(l['source'] == 'move' for l in fb.links.values())

    def test_merge_must_links_every_ride_to_the_target_centre(self):
        fb = MatchFeedback().merge([7, 8, 9], target_centre_id=1)
        assert fb.must_links() == [(1, 7), (1, 8), (1, 9)]
        assert len(set(must_blocks(fb.must_links()).values())) == 1

    def test_grouping_key_changes_with_rules_not_with_detours(self):
        fb = MatchFeedback()
        assert fb.grouping_key() is None
        fb.answer_detour(3, 'yes')
        assert fb.grouping_key() is None
        fb.answer_pair(1, 2, 'same')
        k1 = fb.grouping_key()
        fb.answer_pair(1, 2, 'different')
        k2 = fb.grouping_key()
        fb.answer_commute(9, 'yes', 'home_to_work')
        assert None not in (k1, k2) and len({k1, k2, fb.grouping_key()}) == 3

    def test_labelled_pairs_are_queue_answers_with_metrics(self):
        fb = MatchFeedback()
        fb.answer_pair(1, 2, 'same', {'p95_m': 90, 'coverage': 0.9})
        fb.answer_pair(3, 4, 'different')            # no metrics
        fb.merge([5], 6)                              # not a queue answer
        assert fb.labelled_pairs() == [{'a': 1, 'b': 2, 'same': True, 'p95_m': 90.0, 'coverage': 0.9}]

    def test_cutoffs_apply_and_undo(self):
        fb = MatchFeedback()
        assert fb.effective_cutoffs(100, 0.85) == (100, 0.85)
        fb.apply_cutoffs(110, 0.8, previous=(100, 0.85))
        assert fb.effective_cutoffs(100, 0.85) == (110, 0.8)
        fb.apply_cutoffs(120, 0.75, previous=fb.effective_cutoffs(100, 0.85))
        fb.undo_cutoffs((100, 0.85))
        assert fb.effective_cutoffs(100, 0.85) == (110, 0.8)   # back one step
        fb.undo_cutoffs((100, 0.85))
        assert fb.effective_cutoffs(100, 0.85) == (100, 0.85) and fb.cutoffs is None


class TestLinkGraph:
    def test_must_links_are_transitive(self):
        blocks = must_blocks([(1, 2), (2, 3), (7, 8)])
        assert blocks[1] == blocks[2] == blocks[3] != blocks[7] == blocks[8]

    def test_conflict_is_a_cannot_inside_a_block(self):
        assert link_conflicts([(1, 2), (2, 3)], [(1, 3), (4, 5)]) == [(1, 3)]

    def test_must_path(self):
        assert must_path([(1, 2), (2, 3), (3, 4), (1, 4)], 1, 3) in ([1, 2, 3], [1, 4, 3])
        assert must_path([(1, 2)], 1, 3) == []

    def test_resolve_conflict(self):
        fb = MatchFeedback().answer_pair(1, 2, 'same').answer_pair(2, 3, 'same')
        fb.answer_pair(1, 3, 'different')
        assert link_conflicts(fb.must_links(), fb.cannot_links()) == [(1, 3)]
        kept_together = MatchFeedback(fb.to_dict()).resolve_conflict(1, 3, 'same')
        assert link_conflicts(kept_together.must_links(), kept_together.cannot_links()) == []
        assert (1, 3) in kept_together.must_links()
        apart = MatchFeedback(fb.to_dict()).resolve_conflict(1, 3, 'different')
        assert link_conflicts(apart.must_links(), apart.cannot_links()) == []
        assert (1, 3) in apart.cannot_links()
        assert must_path(apart.must_links(), 1, 3) == []


class TestPersistence:
    def test_round_trip(self, tmp_path):
        store = FeedbackStore(JSONStorage(str(tmp_path)))
        assert store.load().is_empty()
        store.update(lambda fb: fb.answer_pair(1, 2, 'same').answer_commute(5, 'no'))
        store.update(lambda fb: fb.answer_detour(6, 'yes'))
        fb = store.load()
        assert fb.must_links() == [(1, 2)]
        assert fb.commute_answer(5)['answer'] == 'no' and fb.detour_answer(6) is True
        raw = json.loads((tmp_path / 'match_feedback.json').read_text())
        assert raw['version'] == 1 and 'updated_at' in raw

    def test_file_holds_no_coordinates(self, tmp_path):
        store = FeedbackStore(JSONStorage(str(tmp_path)))
        store.update(lambda fb: fb.answer_pair(1, 2, 'same', {'p95_m': 1.5, 'coverage': 0.9}))
        text = (tmp_path / 'match_feedback.json').read_text()
        assert 'lat' not in text and 'polyline' not in text and 'coordinates' not in text

    @pytest.mark.skipif(sys.platform == 'win32', reason='POSIX file modes')
    def test_file_is_private(self, tmp_path):
        FeedbackStore(JSONStorage(str(tmp_path))).update(lambda fb: fb.answer_pair(1, 2, 'same'))
        mode = stat.S_IMODE(os.stat(tmp_path / 'match_feedback.json').st_mode)
        assert mode == 0o600

    def test_a_failed_mutation_writes_nothing(self, tmp_path):
        store = FeedbackStore(JSONStorage(str(tmp_path)))
        store.update(lambda fb: fb.answer_pair(1, 2, 'same'))
        with pytest.raises(ValueError):
            store.update(lambda fb: fb.answer_pair(3, 4, 'bogus'))
        assert store.load().must_links() == [(1, 2)]

    def test_corrupt_file_is_not_overwritten(self, tmp_path):
        (tmp_path / 'match_feedback.json').write_text('{not json')
        store = FeedbackStore(JSONStorage(str(tmp_path)))
        assert store.load().is_empty()          # the analysis carries on without answers
        with pytest.raises(CorruptJSONError):
            store.update(lambda fb: fb.answer_pair(1, 2, 'same'))


# ---------------------------------------------------------------- clustering

def _butina_before_617(n, edges):
    """cluster_by_centres as it was before #617, kept to prove that with no
    answers the grouping is unchanged."""
    neighbours = [dict() for _ in range(n)]
    for i, j, score in edges:
        if score >= 1.0 and i != j:
            neighbours[i][j] = neighbours[j][i] = float(score)
    degree = np.array([len(nb) + 1 for nb in neighbours], dtype=np.int64)
    ungrouped = np.ones(n, dtype=bool)
    result = []
    while ungrouped.any():
        live = np.flatnonzero(ungrouped)
        top = live[degree[live] == degree[live].max()]
        centre = int(top[0])
        if len(top) > 1:
            best = None
            for c in top:
                row = np.zeros(n)
                for v, score in neighbours[c].items():
                    if ungrouped[v]:
                        row[v] = score
                total = row.sum()
                if best is None or total > best:
                    best, centre = total, int(c)
        members = sorted([centre] + [v for v in neighbours[centre] if ungrouped[v]])
        ungrouped[members] = False
        for m in members:
            for v in neighbours[m]:
                degree[v] -= 1
        result.append((centre, members))
    return result


def _random_edges(rng, n, p):
    return [(i, j, rng.choice([0.5, 0.9, 1.0, 1.1, 1.3, 1.6, rng.uniform(0.5, 2)]))
            for i in range(n) for j in range(i + 1, n) if rng.random() < p]


class TestClusteringWithAnswers:
    def test_without_answers_the_grouping_is_unchanged(self):
        rng = random.Random(617)
        for trial in range(200):
            n = rng.randint(1, 40)
            edges = _random_edges(rng, n, rng.choice([0.05, 0.2, 0.5]))
            assert cluster_by_centres(n, edges) == _butina_before_617(n, edges), trial

    def test_must_link_counts_as_a_match(self):
        # 0-1 match; 2 matches nothing. A must-link 1-2 brings 2 in.
        edges = [(0, 1, 1.2)]
        assert cluster_by_centres(3, edges) == [(0, [0, 1]), (2, [2])]
        (only,) = cluster_by_centres(3, edges, must_links=[(1, 2)])
        assert only[1] == [0, 1, 2]

    def test_must_links_are_transitive_within_a_group(self):
        # No match edges at all: 0-1 and 1-2 must-links still make one group with 0 and 2.
        groups = cluster_by_centres(4, [], must_links=[(0, 1), (1, 2)])
        assert sorted(m for _, m in groups) == [[0, 1, 2], [3]]

    def test_merging_two_groups_by_their_centres(self):
        # Two groups {0,1,2} centred on 0 and {3,4} centred on 3; must-link 0-3.
        edges = [(0, 1, 1.5), (0, 2, 1.5), (3, 4, 1.5)]
        assert len(cluster_by_centres(5, edges)) == 2
        (only,) = cluster_by_centres(5, edges, must_links=[(0, 3)])
        assert only[1] == [0, 1, 2, 3, 4] and only[0] == 0

    def test_cannot_link_blocks_joining_the_centre(self):
        edges = [(0, 1, 1.5), (0, 2, 1.5), (1, 2, 1.5)]
        groups = cluster_by_centres(3, edges, cannot_links=[(0, 2)])
        assert all(not ({0, 2} <= set(m)) for _, m in groups)
        assert sorted(sorted(m) for _, m in groups) == [[0, 1], [2]]

    def test_cannot_link_between_two_members_keeps_them_apart(self):
        # 0 is the centre matching 1 and 2; the rider says 1 and 2 differ.
        # The closer match (higher score) stays.
        edges = [(0, 1, 1.2), (0, 2, 1.6), (0, 3, 1.1)]
        groups = cluster_by_centres(4, edges, cannot_links=[(1, 2)])
        assert groups[0] == (0, [0, 2, 3])
        assert (1, [1]) in groups

    def test_cannot_link_keeps_a_moved_ride_out_whoever_is_centre(self):
        edges = [(i, j, 1.5) for i in range(4) for j in range(i + 1, 4)]
        groups = cluster_by_centres(4, edges, cannot_links=[(3, 0), (3, 1), (3, 2)])
        assert sorted(sorted(m) for _, m in groups) == [[0, 1, 2], [3]]

    def test_conflicting_cannot_link_is_ignored(self):
        groups = cluster_by_centres(3, [], must_links=[(0, 1), (1, 2)], cannot_links=[(0, 2)])
        assert [m for _, m in groups] == [[0, 1, 2]]

    def test_block_with_a_cannot_link_to_the_centre_stays_out_whole(self):
        # 0 centre matches 1, 2, 3; 2 and 4 are must-linked and 4 is different from 0.
        edges = [(0, 1, 1.5), (0, 2, 1.5), (0, 3, 1.5)]
        groups = cluster_by_centres(5, edges, must_links=[(2, 4)], cannot_links=[(0, 4)])
        by_member = {i: tuple(m) for _, m in groups for i in m}
        assert by_member[2] == by_member[4] and 0 not in by_member[2]

    def test_block_centre_is_the_member_matching_most(self):
        # Block {0, 5}: 5 matches 1, 2, 3; 0 matches nothing.
        edges = [(5, 1, 1.5), (5, 2, 1.5), (5, 3, 1.5)]
        groups = cluster_by_centres(6, edges, must_links=[(0, 5)])
        assert groups[0] == (5, [0, 1, 2, 3, 5])

    def test_answers_do_not_depend_on_link_order(self):
        rng = random.Random(1)
        n = 30
        edges = _random_edges(rng, n, 0.2)
        must = [(rng.randrange(n), rng.randrange(n)) for _ in range(5)]
        cannot = [(rng.randrange(n), rng.randrange(n)) for _ in range(5)]
        a = cluster_by_centres(n, edges, must, cannot)
        b = cluster_by_centres(n, edges, list(reversed(must)), [(j, i) for i, j in reversed(cannot)])
        assert a == b
