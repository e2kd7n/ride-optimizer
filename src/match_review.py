"""
Match review queue and cut-off calibration (#617). Pure functions: no I/O.

The analysis (``RouteAnalyzer``) writes the uncertain cases it saw to
``data/match_review.json``: ride pairs whose ``match_score`` fell in a band
around 1.0, rides that end near home and work but weren't classified as
commutes, and rides near the PLUS (detour) threshold. ``build_queue`` turns
that, the current route groups and the rider's answers into an ordered list
of questions, cheaply enough to run per request.

Order (first = the answer most likely to change the grouping):

0. conflicts: a "different" answer between rides other answers chain together;
1. group-level cases: two groups whose centre rides almost match, or a
   single-ride group that almost matches a large group;
2. pairs across two groups (a "same" answer would merge them);
3. pairs inside one group that don't match each other directly (a
   "different" answer would split them);
4. pairs inside one group that do match (confirmation);
5. "Is this a commute?" for unclassified rides, closest to the corridor first;
6. "Is this a detour?" for rides near the PLUS threshold.

Within a tier: pairs involving larger groups first, then the score closest to
1.0. Only one question is asked per pair of groups, and none about two rides
the answers already decide (same must-link block, or a cannot-link between
their blocks).

Calibration fits the match boundary to the rider's answers: a logistic model
on log(match_score) under the configured cut-offs, whose 50% point ``t``
scales both cut-offs (p95 limit / t, coverage x t), so the decision stays
"these tracks are X m apart and overlap Y%".
"""

from __future__ import annotations

import math
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .match_feedback import MatchFeedback, link_conflicts, must_blocks, pair_key
from .route_comparison import P95_CAP_M, match_score

LARGE_GROUP = 3

TIER_CONFLICT, TIER_GROUPS, TIER_MERGE, TIER_SPLIT, TIER_CONFIRM, TIER_COMMUTE, TIER_DETOUR = range(7)


def group_index(groups: Iterable[Dict[str, Any]]) -> Dict[int, Dict[str, Any]]:
    """{activity_id: group summary} for [{id, direction, centre, members}]."""
    out = {}
    for g in groups:
        for rid in g['members']:
            out[int(rid)] = g
    return out


def build_queue(review: Optional[Dict[str, Any]], groups: List[Dict[str, Any]],
                feedback: MatchFeedback, band: Tuple[float, float] = (0.8, 1.05),
                cutoffs: Optional[Tuple[float, float]] = None,
                plus_band: Tuple[float, float] = (1.05, 1.25)) -> List[Dict[str, Any]]:
    """The ordered review queue. ``groups`` are summaries
    {id, direction, centre, members} of the current route groups; ``cutoffs``
    (max p95 m, min coverage) score the pairs, defaulting to the ones the
    analysis used."""
    review = review or {}
    by_ride = group_index(groups)
    must, cannot = feedback.must_links(), feedback.cannot_links()
    blocks = must_blocks(must)
    cannot_blocks = {(min(blocks.get(a, a), blocks.get(b, b)), max(blocks.get(a, a), blocks.get(b, b)))
                     for a, b in cannot}
    if cutoffs is None:
        used = review.get('cutoffs') or {}
        cutoffs = (float(used.get('max_p95_deviation_m', 100.0)), float(used.get('min_coverage', 0.85)))
    lo, hi = band

    items: List[Tuple[tuple, Dict[str, Any]]] = []

    for a, b in link_conflicts(must, cannot):
        ga, gb = by_ride.get(a), by_ride.get(b)
        items.append(((TIER_CONFLICT, 0, 0.0, a, b), {
            'kind': 'conflict', 'id': f'conflict:{pair_key(a, b)}', 'a': a, 'b': b,
            'direction': (ga or gb or {}).get('direction'),
            'group_a': ga and ga['id'], 'group_b': gb and gb['id'],
            'current': 'same' if ga is not None and ga is gb else 'different',
            'reason': 'You marked these two rides different, but other answers say they are '
                      'the same route. Which is right?',
        }))

    asked_group_pairs = set()
    # Group pairs the rider already answered a question about: don't ask again
    # until a regroup changes the groups.
    for link in feedback.links.values():
        ga, gb = by_ride.get(int(link['a'])), by_ride.get(int(link['b']))
        if ga is not None and gb is not None and ga is not gb:
            asked_group_pairs.add(tuple(sorted((ga['id'], gb['id']))))

    seen_cross = {}
    for p in review.get('pairs') or []:
        a, b = int(p['a']), int(p['b'])
        key = pair_key(a, b)
        if key in feedback.links or key in feedback.unsure:
            continue
        ba, bb = blocks.get(a, a), blocks.get(b, b)
        if ba == bb or (min(ba, bb), max(ba, bb)) in cannot_blocks:
            continue
        ga, gb = by_ride.get(a), by_ride.get(b)
        if ga is None or gb is None:
            continue  # a ride no longer grouped (deleted, reclassified)
        score = match_score(float(p['p95_m']), float(p['coverage']), *cutoffs)
        if not (lo <= score <= hi):
            continue
        closeness = abs(math.log(max(score, 1e-9)))
        sizes = (len(ga['members']), len(gb['members']))
        item = {
            'kind': 'pair', 'id': f'pair:{key}', 'a': a, 'b': b, 'direction': ga['direction'],
            'p95_m': float(p['p95_m']), 'coverage': float(p['coverage']), 'score': score,
            'group_a': ga['id'], 'group_b': gb['id'], 'group_sizes': list(sizes),
            'current': 'same' if ga is gb else 'different',
        }
        if ga is gb:
            tier = TIER_SPLIT if score < 1.0 else TIER_CONFIRM
            item['reason'] = ('These rides are grouped together through the group\'s centre ride, '
                              'but only partly match each other.' if score < 1.0 else
                              'These rides are grouped together and match, but only just.')
            items.append(((tier, -max(sizes), closeness, a, b), item))
            continue
        gpair = tuple(sorted((ga['id'], gb['id'])))
        if gpair in asked_group_pairs:
            continue
        centres = a == int(ga['centre']) and b == int(gb['centre'])
        singleton_vs_large = (min(sizes) == 1 and max(sizes) >= LARGE_GROUP)
        if centres or singleton_vs_large:
            tier = TIER_GROUPS
            item['kind'] = 'groups'
            item['reason'] = ('The centre rides of these two routes almost match. Are they one route?'
                              if centres else
                              'This one-ride route almost matches a route you ride often.')
        else:
            tier = TIER_MERGE
            item['reason'] = 'These rides are in different groups but almost match.'
        sort_key = (tier, -max(sizes), closeness, a, b)
        prev = seen_cross.get(gpair)
        if prev is None or sort_key < prev[0]:
            seen_cross[gpair] = (sort_key, item)
    items.extend(seen_cross.values())

    for u in review.get('unclassified') or []:
        rid = int(u['activity_id'])
        if feedback.commute_answer(rid) is not None or rid in by_ride:
            continue
        share = float(u.get('corridor_share') or 0.0)
        items.append(((TIER_COMMUTE, 0, -share, rid, 0), {
            'kind': 'commute', 'id': f'commute:{rid}', 'a': rid, 'direction': u.get('direction'),
            'corridor_share': share,
            'reason': 'This ride starts and ends near home and work, but it isn\'t counted as a '
                      'commute. Is it one?',
        }))

    plo, phi = plus_band
    for d in review.get('detours') or []:
        rid = int(d['activity_id'])
        g = by_ride.get(rid)
        ratio = float(d.get('ratio') or 0.0)
        if g is None or feedback.detour_answer(rid) is not None or not (plo <= ratio <= phi):
            continue
        items.append(((TIER_DETOUR, -len(g['members']), abs(ratio - 1.15), rid, 0), {
            'kind': 'detour', 'id': f'detour:{rid}', 'a': rid, 'b': int(g['centre']),
            'direction': g['direction'], 'group_a': g['id'], 'ratio': ratio,
            'reason': f'This ride is {round((ratio - 1) * 100)}% longer than the usual ride on '
                      f'its route. Was it a detour?',
        }))

    items.sort(key=lambda t: t[0])
    return [item for _, item in items]


# ---------------------------------------------------------------------------
# Calibration
# ---------------------------------------------------------------------------

# The fitted score threshold stays within the band the rider was asked about:
# outside it the answers say nothing.
THRESHOLD_RANGE = (0.8, 1.15)


def _fit_logistic(x: List[float], y: List[int], l2: float = 0.1, iters: int = 50) -> Tuple[float, float]:
    """(b0, b1) of P(same) = sigmoid(b0 + b1 x), by Newton's method with a
    little L2 on b1 so a perfectly separable set still gives a finite fit."""
    b0, b1 = 0.0, 1.0
    for _ in range(iters):
        g0 = g1 = h00 = h01 = h11 = 0.0
        for xi, yi in zip(x, y):
            p = 1.0 / (1.0 + math.exp(-max(-30.0, min(30.0, b0 + b1 * xi))))
            w = p * (1 - p)
            g0 += p - yi
            g1 += (p - yi) * xi
            h00 += w
            h01 += w * xi
            h11 += w * xi * xi
        g1 += l2 * b1
        h11 += l2
        h00 += 1e-9
        det = h00 * h11 - h01 * h01
        if abs(det) < 1e-12:
            break
        d0 = (h11 * g0 - h01 * g1) / det
        d1 = (h00 * g1 - h01 * g0) / det
        b0, b1 = b0 - d0, b1 - d1
        if abs(d0) + abs(d1) < 1e-9:
            break
    return b0, b1


def fit_threshold(samples: List[Dict[str, Any]], cutoffs: Tuple[float, float]) -> Optional[float]:
    """Score threshold t where P(same) = 0.5, clamped to THRESHOLD_RANGE, or
    None when the answers say nothing (one class only, or no slope)."""
    ys = [1 if s['same'] else 0 for s in samples]
    if not samples or len(set(ys)) < 2:
        return None
    xs = [math.log(max(match_score(s['p95_m'], s['coverage'], *cutoffs), 1e-6)) for s in samples]
    b0, b1 = _fit_logistic(xs, ys)
    if b1 <= 0:
        return None
    t = math.exp(-b0 / b1)
    return min(max(t, THRESHOLD_RANGE[0]), THRESHOLD_RANGE[1])


def scaled_cutoffs(cutoffs: Tuple[float, float], t: float) -> Tuple[float, float]:
    """Cut-offs under which match_score >= 1 exactly when the old score >= t."""
    p95, cov = cutoffs
    return min(p95 / t, P95_CAP_M - 1.0), min(cov * t, 0.99)


def _agreement(samples, cutoffs) -> Dict[str, int]:
    out = {'agree': 0, 'different_would_match': 0, 'same_would_not_match': 0}
    for s in samples:
        match = match_score(s['p95_m'], s['coverage'], *cutoffs) >= 1.0
        if match == s['same']:
            out['agree'] += 1
        elif match:
            out['different_would_match'] += 1
        else:
            out['same_would_not_match'] += 1
    return out


def _held_out_accuracy(samples, cutoffs, folds: int = 5) -> Optional[Dict[str, float]]:
    """k-fold accuracy of the fitted cut-offs vs the current ones, on answers
    the fit didn't see. Folds are fixed by pair order, so it's repeatable."""
    if len(samples) < folds * 2:
        return None
    fitted_ok = current_ok = 0
    for k in range(folds):
        test = samples[k::folds]
        train = [s for i, s in enumerate(samples) if i % folds != k]
        t = fit_threshold(train, cutoffs) or 1.0
        new = scaled_cutoffs(cutoffs, t)
        fitted_ok += _agreement(test, new)['agree']
        current_ok += _agreement(test, cutoffs)['agree']
    return {'fitted': fitted_ok / len(samples), 'current': current_ok / len(samples)}


def calibration_suggestion(feedback: MatchFeedback, base_cutoffs: Tuple[float, float],
                           review: Optional[Dict[str, Any]], groups: List[Dict[str, Any]],
                           min_answers: int = 50) -> Dict[str, Any]:
    """Suggested cut-offs with a before/after summary (nothing is applied).

    base_cutoffs are config.yaml's: the fit is always relative to them, so
    applying twice doesn't compound. The group-count change is an estimate
    from the review pairs (centre rides that would start or stop matching);
    the real numbers come from the regroup after applying.
    """
    samples = feedback.labelled_pairs()
    current = feedback.effective_cutoffs(*base_cutoffs)
    out: Dict[str, Any] = {
        'answers': len(samples), 'needed': min_answers, 'ready': len(samples) >= min_answers,
        'current': {'max_p95_deviation_m': current[0], 'min_coverage': current[1]},
        'base': {'max_p95_deviation_m': base_cutoffs[0], 'min_coverage': base_cutoffs[1]},
        'applied': bool((feedback.cutoffs or {}).get('active')),
        'previous': (feedback.cutoffs or {}).get('previous'),
    }
    if not out['ready']:
        return out
    t = fit_threshold(samples, base_cutoffs)
    if t is None:
        out.update(ready=False, reason='Your answers need both "same" and "different" pairs '
                                       'that the two numbers can tell apart.')
        return out
    new = scaled_cutoffs(base_cutoffs, t)

    centres = {int(g['centre']): g for g in groups}
    by_ride = group_index(groups)
    merges = splits = 0
    for p in (review or {}).get('pairs') or []:
        a, b = int(p['a']), int(p['b'])
        before = match_score(p['p95_m'], p['coverage'], *current) >= 1.0
        after = match_score(p['p95_m'], p['coverage'], *new) >= 1.0
        ga, gb = by_ride.get(a), by_ride.get(b)
        if ga is None or gb is None:
            continue
        if ga is not gb and a in centres and b in centres and after and not before:
            merges += 1
        elif ga is gb and (a in centres or b in centres) and before and not after:
            splits += 1

    out.update(
        suggested={'max_p95_deviation_m': round(new[0], 1), 'min_coverage': round(new[1], 3)},
        score_threshold=round(t, 3),
        before=_agreement(samples, current),
        after=_agreement(samples, new),
        held_out=_held_out_accuracy(samples, base_cutoffs),
        estimated_group_change=splits - merges,
        estimated_merges=merges,
        estimated_splits=splits,
    )
    return out
