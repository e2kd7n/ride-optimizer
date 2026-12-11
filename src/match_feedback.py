"""
The rider's answers about route matches (#617), kept as rules the matcher obeys.

Answers live in ``data/match_feedback.json`` (written through JSONStorage, so
0o600 and never in the repo). They hold activity IDs, never coordinates.

- **links**: one per ride pair, ``must`` (same route) or ``cannot`` (different
  route). The latest answer for a pair replaces any earlier one. Queue answers
  also keep the pair's metrics at answer time, which calibration fits on.
  "Move this ride out" and "Merge with…" on the route detail page are stored
  as the equivalent links (``source`` move / merge), so they survive every
  regroup.
- **unsure**: pairs answered "Not sure", so the queue stops asking.
- **commute**: answers to "Is this a commute?" for rides that end near home and
  work but weren't classified as commutes.
- **detour**: answers to "Is this a detour?" (the PLUS flag).
- **cutoffs**: calibrated match cut-offs the rider confirmed, with the ones
  they replaced, so the change can be undone.

``grouping_key()`` is part of the route groups cache key: any answer that can
change the grouping forces a regroup on the next analysis run.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict, deque
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

FEEDBACK_FILE = 'match_feedback.json'
REVIEW_FILE = 'match_review.json'
FEEDBACK_VERSION = 1

MUST = 'must'
CANNOT = 'cannot'
PAIR_ANSWERS = {'same': MUST, 'different': CANNOT}

Pair = Tuple[int, int]


def pair_key(a: int, b: int) -> str:
    a, b = int(a), int(b)
    return f"{min(a, b)}_{max(a, b)}"


def _pair(a: int, b: int) -> Pair:
    a, b = int(a), int(b)
    return (a, b) if a < b else (b, a)


def _now() -> str:
    return datetime.now().isoformat(timespec='seconds')


class MatchFeedback:
    """In-memory view of match_feedback.json. Mutators return self."""

    def __init__(self, data: Optional[Dict[str, Any]] = None):
        data = data if isinstance(data, dict) else {}
        self.links: Dict[str, Dict[str, Any]] = dict(data.get('links') or {})
        self.unsure: Dict[str, str] = dict(data.get('unsure') or {})
        self.commute: Dict[str, Dict[str, Any]] = dict(data.get('commute') or {})
        self.detour: Dict[str, Dict[str, Any]] = dict(data.get('detour') or {})
        self.cutoffs: Optional[Dict[str, Any]] = data.get('cutoffs') or None

    # --- serialisation ---

    def to_dict(self) -> Dict[str, Any]:
        return {
            'version': FEEDBACK_VERSION,
            'links': self.links,
            'unsure': self.unsure,
            'commute': self.commute,
            'detour': self.detour,
            'cutoffs': self.cutoffs,
            'updated_at': _now(),
        }

    def is_empty(self) -> bool:
        return not (self.links or self.commute or self.detour or self.cutoffs)

    # --- reading ---

    def _links_of(self, kind: str) -> List[Pair]:
        return sorted(_pair(l['a'], l['b']) for l in self.links.values() if l.get('kind') == kind)

    def must_links(self) -> List[Pair]:
        return self._links_of(MUST)

    def cannot_links(self) -> List[Pair]:
        return self._links_of(CANNOT)

    def link(self, a: int, b: int) -> Optional[Dict[str, Any]]:
        return self.links.get(pair_key(a, b))

    def commute_answer(self, activity_id: int) -> Optional[Dict[str, Any]]:
        return self.commute.get(str(int(activity_id)))

    def detour_answer(self, activity_id: int) -> Optional[bool]:
        entry = self.detour.get(str(int(activity_id)))
        return None if entry is None else entry.get('answer') == 'yes'

    def effective_cutoffs(self, max_p95_m: float, min_coverage: float) -> Tuple[float, float]:
        """The calibrated cut-offs when the rider applied some, else the given ones."""
        active = (self.cutoffs or {}).get('active')
        if active:
            return float(active['max_p95_deviation_m']), float(active['min_coverage'])
        return float(max_p95_m), float(min_coverage)

    def grouping_key(self) -> Optional[str]:
        """A hash of every answer that can change the grouping (None when there
        are none, so a rider who never answers keeps the plain cache key)."""
        relevant = {
            'must': self.must_links(),
            'cannot': self.cannot_links(),
            'commute': sorted((k, v.get('answer'), v.get('direction'))
                              for k, v in self.commute.items()),
            'cutoffs': (self.cutoffs or {}).get('active'),
        }
        if not any(relevant.values()):
            return None
        raw = json.dumps(relevant, sort_keys=True, default=str).encode()
        return hashlib.sha256(raw).hexdigest()[:16]

    def answer_count(self) -> int:
        return len(self.links) + len(self.unsure) + len(self.commute) + len(self.detour)

    # --- answering ---

    def set_link(self, a: int, b: int, kind: str, source: str = 'review',
                 metrics: Optional[Dict[str, float]] = None) -> 'MatchFeedback':
        if kind not in (MUST, CANNOT):
            raise ValueError(f"unknown link kind {kind!r}")
        a, b = _pair(a, b)
        if a == b:
            raise ValueError("a ride can't be linked to itself")
        entry: Dict[str, Any] = {'a': a, 'b': b, 'kind': kind, 'source': source, 'at': _now()}
        if metrics:
            entry.update({k: float(metrics[k]) for k in ('p95_m', 'coverage') if k in metrics})
        self.links[pair_key(a, b)] = entry
        self.unsure.pop(pair_key(a, b), None)
        return self

    def answer_pair(self, a: int, b: int, answer: str,
                    metrics: Optional[Dict[str, float]] = None) -> 'MatchFeedback':
        """same / different / unsure for one ride pair."""
        if answer == 'unsure':
            self.links.pop(pair_key(a, b), None)
            self.unsure[pair_key(a, b)] = _now()
            return self
        if answer not in PAIR_ANSWERS:
            raise ValueError(f"unknown answer {answer!r}")
        return self.set_link(a, b, PAIR_ANSWERS[answer], 'review', metrics)

    def forget_pair(self, a: int, b: int) -> 'MatchFeedback':
        self.links.pop(pair_key(a, b), None)
        self.unsure.pop(pair_key(a, b), None)
        return self

    def answer_commute(self, activity_id: int, answer: str,
                       direction: Optional[str] = None) -> 'MatchFeedback':
        if answer not in ('yes', 'no'):
            raise ValueError(f"unknown answer {answer!r}")
        if answer == 'yes' and direction not in ('home_to_work', 'work_to_home'):
            raise ValueError("a commute needs its direction")
        self.commute[str(int(activity_id))] = {'answer': answer, 'direction': direction, 'at': _now()}
        return self

    def answer_detour(self, activity_id: int, answer: str) -> 'MatchFeedback':
        if answer not in ('yes', 'no'):
            raise ValueError(f"unknown answer {answer!r}")
        self.detour[str(int(activity_id))] = {'answer': answer, 'at': _now()}
        return self

    def move_out(self, activity_id: int, group_ride_ids: Iterable[int]) -> 'MatchFeedback':
        """"This ride isn't this route": cannot-links to every other ride of
        the group, so it stays out whichever of them becomes the centre.
        Must-links holding it to those rides are replaced."""
        for other in group_ride_ids:
            if int(other) != int(activity_id):
                self.set_link(activity_id, other, CANNOT, 'move')
        return self

    def merge(self, group_ride_ids: Iterable[int], target_centre_id: int) -> 'MatchFeedback':
        """"These two routes are one": every ride of the group is must-linked
        to the target group's centre ride, so the rides stay together."""
        for rid in group_ride_ids:
            if int(rid) != int(target_centre_id):
                self.set_link(rid, target_centre_id, MUST, 'merge')
        return self

    def resolve_conflict(self, a: int, b: int, answer: str) -> 'MatchFeedback':
        """A cannot-link inside a must-linked block. "same" replaces the
        cannot-link; "different" keeps it and drops must-links until a and b
        are no longer chained together."""
        if answer == 'same':
            return self.set_link(a, b, MUST, 'review')
        if answer != 'different':
            raise ValueError(f"unknown answer {answer!r}")
        self.set_link(a, b, CANNOT, 'review')
        while True:
            path = must_path(self.must_links(), int(a), int(b))
            if not path:
                return self
            for u, v in zip(path, path[1:]):
                self.links.pop(pair_key(u, v), None)

    # --- calibration ---

    def apply_cutoffs(self, max_p95_m: float, min_coverage: float,
                      previous: Tuple[float, float], summary: Optional[Dict] = None) -> 'MatchFeedback':
        self.cutoffs = {
            'active': {'max_p95_deviation_m': float(max_p95_m), 'min_coverage': float(min_coverage)},
            'previous': {'max_p95_deviation_m': float(previous[0]), 'min_coverage': float(previous[1])},
            'summary': summary or {},
            'applied_at': _now(),
        }
        return self

    def undo_cutoffs(self, base: Tuple[float, float]) -> 'MatchFeedback':
        """Back to the cut-offs in force before the last apply: config.yaml's
        (base), or an earlier calibration."""
        previous = (self.cutoffs or {}).get('previous')
        if previous and (float(previous['max_p95_deviation_m']), float(previous['min_coverage'])) != \
                (float(base[0]), float(base[1])):
            self.cutoffs = {'active': previous, 'previous': None, 'summary': {},
                            'applied_at': _now()}
        else:
            self.cutoffs = None
        return self

    def labelled_pairs(self) -> List[Dict[str, Any]]:
        """Queue answers that carry metrics: [{a, b, same, p95_m, coverage}]."""
        out = []
        for l in self.links.values():
            if l.get('source') == 'review' and 'p95_m' in l and 'coverage' in l:
                out.append({'a': l['a'], 'b': l['b'], 'same': l['kind'] == MUST,
                            'p95_m': float(l['p95_m']), 'coverage': float(l['coverage'])})
        return sorted(out, key=lambda r: (r['a'], r['b']))


# ---------------------------------------------------------------------------
# Link graph helpers
# ---------------------------------------------------------------------------

def must_blocks(must: Iterable[Pair]) -> Dict[int, int]:
    """{ride: block root} for rides in a must-link (transitive closure)."""
    parent: Dict[int, int] = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in must:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)
    return {x: find(x) for x in list(parent)}


def link_conflicts(must: Iterable[Pair], cannot: Iterable[Pair]) -> List[Pair]:
    """Cannot-links between two rides the must-links chain together."""
    blocks = must_blocks(must)
    return sorted(_pair(a, b) for a, b in cannot
                  if a in blocks and b in blocks and blocks[a] == blocks[b])


def must_path(must: Iterable[Pair], a: int, b: int) -> List[int]:
    """Shortest chain of must-links from a to b ([] if none)."""
    adj: Dict[int, Set[int]] = defaultdict(set)
    for u, v in must:
        adj[u].add(v)
        adj[v].add(u)
    if a not in adj or b not in adj:
        return []
    prev = {a: None}
    todo = deque([a])
    while todo:
        u = todo.popleft()
        if u == b:
            path = [b]
            while prev[path[-1]] is not None:
                path.append(prev[path[-1]])
            return path[::-1]
        for v in sorted(adj[u]):
            if v not in prev:
                prev[v] = u
                todo.append(v)
    return []


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

class FeedbackStore:
    """Reads and atomically updates data/match_feedback.json."""

    def __init__(self, storage):
        self.storage = storage

    def load(self) -> MatchFeedback:
        try:
            return MatchFeedback(self.storage.read(FEEDBACK_FILE, default={}))
        except Exception:
            # An unreadable file means "no answers" for the analysis; the
            # web side's update() refuses to overwrite it (CorruptJSONError).
            return MatchFeedback()

    def update(self, mutate) -> MatchFeedback:
        """Apply mutate(MatchFeedback) under the file lock and save. Errors
        from mutate propagate and nothing is written."""
        result = {}

        def _apply(data):
            fb = MatchFeedback(data)
            mutate(fb)
            result['fb'] = fb
            return fb.to_dict()

        self.storage.update(FEEDBACK_FILE, _apply, default={})
        return result['fb']
