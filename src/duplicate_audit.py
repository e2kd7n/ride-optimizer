"""
Duplicate, fragment and name-sync detection across Strava and Garmin (#629).

Pure functions over activity lists — no network, no file I/O — so the rules
can be unit-tested in isolation. ``app/services/cleanup_service.py`` feeds
this module the cached Strava activities and the full Garmin history, and
persists what comes back.

Rules (from the 2026-11-08 prototype, recorded in epic #628):

* **Duplicates** (same platform, same sport family): the time windows overlap
  by ≥80% of the longer one, OR they start within 120 s with durations within
  25%. Groups are built around an anchor (the longest unassigned activity) and
  every member must match the anchor directly — matching transitively with a
  loose test once chained 225 activities into one group.
* **Fragments**: an activity ≥90% contained in a longer one of the same sport
  family. A fragment that covers ≥80% of the container's distance is the same
  ride on a second device, so it's grouped as a duplicate instead.
* **Keeper**: Strava kudos, then name kind (typed > app > import > default),
  then achievements, then the longer recording. Strava is the anchor: when the
  ride exists on Strava, the Garmin keeper is the copy that matches the Strava
  keeper's start time, distance and moving time.
* **Name sync**: one-to-one Strava↔Garmin pairs where the Garmin name is a
  platform default; high confidence = start ≤60 s, distance ≤2%, moving time
  ≤5%, same family. Never suggests overwriting a non-default Garmin name.

Corrupt durations are cleaned first (some Garmin records carry an elapsed time
of ~1,000,000 s, which made them overlap weeks of rides).
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from src.sport_types import CYCLING_TYPES, RUNNING_TYPES

# ---------------------------------------------------------------- thresholds
DUP_OVERLAP_MIN = 0.80          # of the longer window
DUP_START_DELTA_S = 120
DUP_DURATION_RATIO = 0.25
FRAGMENT_CONTAINED_MIN = 0.90   # of the fragment's own window
FRAGMENT_SAME_RIDE_DISTANCE = 0.80  # fragment ≥ this × container distance → duplicate
MAX_DURATION_S = 2 * 24 * 3600

REVIEW_DISTANCE = 0.03
REVIEW_MOVING = 0.05

TWIN_START_S = 120              # loose match used to find a Strava twin
SYNC_START_S = 60
SYNC_DISTANCE = 0.02
SYNC_MOVING = 0.05
GARMIN_NAME_MAX = 250           # Garmin rejects longer names (NAME_TOO_LARGE)

NAME_RANK = {'user': 3, 'app': 2, 'import': 1, 'default': 0}

STRAVA_URL = 'https://www.strava.com/activities/{id}'
GARMIN_URL = 'https://connect.garmin.com/modern/activity/{id}'

# ---------------------------------------------------------------- names
_STRAVA_DEFAULT = re.compile(
    r'^(morning|afternoon|evening|lunch|night)( [a-z][a-z\-]*){1,3}$', re.I)
_GARMIN_SPORT_SUFFIX = re.compile(
    r'(^|\s|-)(road cycling|gravel cycling|indoor cycling|virtual cycling|mountain biking|'
    r'e-?bike(?: ride)?|e-?biking|cycling|biking|trail running|treadmill running|track running|'
    r'virtual run|running|walking|hiking|strength(?: training)?|cardio|yoga|'
    r'pilates|hiit|pool swim(?:ming)?|open water swim(?:ming)?|swimming|rowing|indoor rowing|'
    r'elliptical|stair stepper|multisport)$',
    re.I)
_IMPORT_TITLE = re.compile(r'^\d{1,2}/\d{1,2}/\d{2,4}\b')
_APP_TITLE = re.compile(r'\b(zwift|trainerroad|trainer road|rouvy|wahoo systm|systm|fulgaz|rgt)\b', re.I)


def classify_name(name: Optional[str]) -> str:
    """'default' | 'import' | 'app' | 'user' for an activity title.

    Platform defaults (either platform's — Garmin-generated names often get
    synced to Strava and vice versa): blank, '?', 'Untitled', Strava's
    ``<Time of day> <Sport>`` and Garmin's ``[<Place>] <Sport>``.
    """
    n = (name or '').strip()
    if not n or n in ('?',) or n.lower() in ('untitled', 'activity', 'garmin activity', 'new activity'):
        return 'default'
    if _IMPORT_TITLE.match(n):
        return 'import'
    if _APP_TITLE.search(n):
        return 'app'
    if _STRAVA_DEFAULT.match(n):
        return 'default'
    if _GARMIN_SPORT_SUFFIX.search(n) and len(n.split()) <= 6:
        return 'default'
    return 'user'


def sport_family(sport: Optional[str]) -> str:
    s = sport or ''
    if s in CYCLING_TYPES:
        return 'cycling'
    if s in RUNNING_TYPES:
        return 'running'
    return s.lower() or 'other'


# ---------------------------------------------------------------- records
@dataclass
class AuditActivity:
    platform: str               # 'strava' | 'garmin'
    id: int
    name: str
    sport: str
    start: datetime             # naive, local wall-clock
    elapsed_s: float
    moving_s: float
    distance_m: float
    kudos: int = 0
    achievements: int = 0
    device: str = ''

    def __post_init__(self):
        self.elapsed_s, self.moving_s = sanitize_durations(self.elapsed_s, self.moving_s)

    @property
    def duration_s(self) -> float:
        return self.elapsed_s or self.moving_s

    @property
    def end(self) -> datetime:
        return self.start + timedelta(seconds=self.duration_s)

    @property
    def family(self) -> str:
        return sport_family(self.sport)

    @property
    def name_kind(self) -> str:
        return classify_name(self.name)

    @property
    def url(self) -> str:
        return (STRAVA_URL if self.platform == 'strava' else GARMIN_URL).format(id=self.id)

    def to_dict(self) -> Dict[str, Any]:
        return {
            'id': self.id, 'platform': self.platform, 'name': self.name,
            'name_kind': self.name_kind, 'sport': self.sport,
            'start': self.start.isoformat(timespec='seconds'),
            'distance_m': round(self.distance_m or 0.0, 1),
            'moving_s': int(self.moving_s or 0), 'elapsed_s': int(self.elapsed_s or 0),
            'kudos': self.kudos, 'achievements': self.achievements,
            'device': self.device, 'url': self.url,
        }


def sanitize_durations(elapsed: Any, moving: Any) -> Tuple[float, float]:
    """Repair corrupt durations: when one is more than 3× the other + 1 h, use
    the smaller for both; cap at 2 days."""
    e = max(float(elapsed or 0), 0.0)
    m = max(float(moving or 0), 0.0)
    if m and e > 3 * m + 3600:
        e = m
    elif e and m > 3 * e + 3600:
        m = e
    return min(e, MAX_DURATION_S), min(m, MAX_DURATION_S)


def parse_local_time(value: Any) -> Optional[datetime]:
    """Strava ``2024-05-01T07:30:00Z`` (local wall clock despite the Z) or
    Garmin ``2024-05-01 07:30:00`` → naive datetime."""
    if not value:
        return None
    s = str(value).strip().replace('Z', '')
    for parser in (datetime.fromisoformat,
                   lambda v: datetime.strptime(v, '%Y-%m-%d %H:%M:%S')):
        try:
            return parser(s).replace(tzinfo=None)
        except (ValueError, TypeError):
            continue
    return None


def from_strava_cache(d: Dict[str, Any]) -> Optional[AuditActivity]:
    """AuditActivity from a ``data/cache/activities.json`` row (Strava only)."""
    if d.get('source') not in (None, '', 'strava'):
        return None
    start = parse_local_time(d.get('start_date_local') or d.get('start_date'))
    if start is None or not d.get('id'):
        return None
    return AuditActivity(
        platform='strava', id=int(d['id']), name=d.get('name') or '',
        sport=d.get('sport_type') or d.get('type') or '', start=start,
        elapsed_s=d.get('elapsed_time') or 0, moving_s=d.get('moving_time') or 0,
        distance_m=d.get('distance') or 0.0,
        kudos=int(d.get('kudos_count') or 0), achievements=int(d.get('achievement_count') or 0),
        device=d.get('device_name') or '',
    )


def from_garmin_record(d: Dict[str, Any]) -> Optional[AuditActivity]:
    """AuditActivity from a normalised Garmin history record
    (see CleanupService._normalise_garmin)."""
    start = parse_local_time(d.get('start'))
    if start is None or not d.get('id'):
        return None
    return AuditActivity(
        platform='garmin', id=int(d['id']), name=d.get('name') or '',
        sport=d.get('sport') or '', start=start,
        elapsed_s=d.get('elapsed_s') or 0, moving_s=d.get('moving_s') or 0,
        distance_m=d.get('distance_m') or 0.0, device=d.get('device') or '',
    )


# ---------------------------------------------------------------- matching
def _ratio_diff(a: float, b: float) -> float:
    larger = max(abs(a or 0), abs(b or 0))
    if larger < 1e-6:
        return 0.0
    return abs((a or 0) - (b or 0)) / larger


def _overlap_s(a: AuditActivity, b: AuditActivity) -> float:
    return max(0.0, (min(a.end, b.end) - max(a.start, b.start)).total_seconds())


def is_duplicate(a: AuditActivity, b: AuditActivity) -> bool:
    """Same physical activity? (same sport family required)."""
    if a.family != b.family:
        return False
    da, db = a.duration_s, b.duration_s
    if da <= 0 or db <= 0:
        return False
    if _overlap_s(a, b) >= DUP_OVERLAP_MIN * max(da, db):
        return True
    return (abs((a.start - b.start).total_seconds()) <= DUP_START_DELTA_S
            and _ratio_diff(da, db) <= DUP_DURATION_RATIO)


def contained_fraction(inner: AuditActivity, outer: AuditActivity) -> float:
    if inner.duration_s <= 0:
        return 0.0
    return _overlap_s(inner, outer) / inner.duration_s


def _keeper_key(a: AuditActivity):
    return (a.kudos, NAME_RANK[a.name_kind], a.achievements, a.distance_m, a.moving_s, -a.id)


def pick_keeper(members: Sequence[AuditActivity]) -> AuditActivity:
    return max(members, key=_keeper_key)


def twin_score(a: AuditActivity, b: AuditActivity) -> Optional[float]:
    """How closely two recordings of one ride agree (lower is better);
    None when they don't plausibly match."""
    if a.family != b.family:
        return None
    dt = abs((a.start - b.start).total_seconds())
    if dt > TWIN_START_S and _overlap_s(a, b) < DUP_OVERLAP_MIN * max(a.duration_s, b.duration_s, 1):
        return None
    return dt / SYNC_START_S + _ratio_diff(a.distance_m, b.distance_m) / SYNC_DISTANCE \
        + _ratio_diff(a.moving_s, b.moving_s) / SYNC_MOVING


class _StartIndex:
    """Activities sorted by start time, for window queries."""

    def __init__(self, acts: Iterable[AuditActivity]):
        self.acts = sorted(acts, key=lambda a: (a.start, a.id))
        self.starts = [a.start for a in self.acts]

    def between(self, lo: datetime, hi: datetime) -> List[AuditActivity]:
        i = bisect.bisect_left(self.starts, lo)
        j = bisect.bisect_right(self.starts, hi)
        return self.acts[i:j]


# ---------------------------------------------------------------- audit
def _group_platform(acts: List[AuditActivity]) -> List[List[AuditActivity]]:
    """Anchor-based grouping (no transitive chaining)."""
    index = _StartIndex(acts)
    assigned: set = set()
    groups: List[List[AuditActivity]] = []
    for anchor in sorted(acts, key=lambda a: (-a.duration_s, a.id)):
        if anchor.id in assigned or anchor.duration_s <= 0:
            continue
        slack = timedelta(seconds=max(0.2 * anchor.duration_s, DUP_START_DELTA_S))
        members = [anchor]
        for b in index.between(anchor.start - slack, anchor.end):
            if b.id == anchor.id or b.id in assigned:
                continue
            if is_duplicate(anchor, b):
                members.append(b)
        if len(members) > 1:
            assigned.update(m.id for m in members)
            groups.append(members)
    return groups


def _find_fragments(acts: List[AuditActivity], grouped: set) -> List[Tuple[AuditActivity, AuditActivity, float]]:
    index = _StartIndex(acts)
    out = []
    for frag in acts:
        if frag.id in grouped or frag.duration_s <= 0:
            continue
        lo = frag.start - timedelta(seconds=MAX_DURATION_S)
        hi = frag.start + timedelta(seconds=(1 - FRAGMENT_CONTAINED_MIN) * frag.duration_s)
        best = None
        for outer in index.between(lo, hi):
            if outer.id == frag.id or outer.family != frag.family or outer.duration_s <= frag.duration_s:
                continue
            frac = contained_fraction(frag, outer)
            if frac >= FRAGMENT_CONTAINED_MIN and (best is None or outer.duration_s > best[1].duration_s):
                best = (frag, outer, frac)
        if best:
            out.append(best)
    return out


def _best_twin(target: AuditActivity, candidates: Iterable[AuditActivity]) -> Optional[AuditActivity]:
    scored = [(s, c) for c in candidates if (s := twin_score(target, c)) is not None]
    return min(scored, key=lambda sc: (sc[0], sc[1].id))[1] if scored else None


def _review_reasons(members: Sequence[AuditActivity], keeper: AuditActivity) -> List[str]:
    reasons = []
    others = [m for m in members if m.id != keeper.id]
    if any(_ratio_diff(m.distance_m, keeper.distance_m) > REVIEW_DISTANCE for m in others):
        reasons.append('distance differs >3%')
    if any(_ratio_diff(m.moving_s, keeper.moving_s) > REVIEW_MOVING for m in others):
        reasons.append('moving time differs >5%')
    if len({m.sport for m in members}) > 1:
        reasons.append('different sports')
    if len({m.name.strip() for m in members if m.name_kind == 'user'}) > 1:
        reasons.append('more than one typed name')
    return reasons


def _item_id(prefix: str, platform: str, ids: Iterable[int]) -> str:
    return f"{prefix}-{platform}-" + '_'.join(str(i) for i in sorted(ids))


def run_audit(strava: List[AuditActivity], garmin: List[AuditActivity]) -> Dict[str, Any]:
    """Compute duplicate groups, fragments and name-sync pairs.

    Returns a JSON-serialisable dict:
    ``{groups: [...], fragments: [...], renames: [...], counts: {...}}``.
    """
    by_platform = {'strava': strava, 'garmin': garmin}
    strava_index = _StartIndex(strava)
    garmin_index = _StartIndex(garmin)

    groups_raw: Dict[str, List[List[AuditActivity]]] = {}
    fragments_raw: Dict[str, List[Tuple[AuditActivity, AuditActivity, float]]] = {}
    for platform, acts in by_platform.items():
        groups = _group_platform(acts)
        grouped = {m.id for g in groups for m in g}
        frags = _find_fragments(acts, grouped)
        # A "fragment" covering most of the container's distance is the same
        # ride on a second device: treat it as a duplicate.
        group_of = {m.id: g for g in groups for m in g}
        kept_frags = []
        for frag, outer, frac in frags:
            if outer.distance_m > 0 and frag.distance_m >= FRAGMENT_SAME_RIDE_DISTANCE * outer.distance_m:
                g = group_of.get(outer.id)
                if g is None:
                    g = [outer]
                    groups.append(g)
                    group_of[outer.id] = g
                if frag.id not in group_of:
                    g.append(frag)
                    group_of[frag.id] = g
            else:
                kept_frags.append((frag, outer, frac))
        groups_raw[platform] = groups
        fragments_raw[platform] = kept_frags

    # Strava keepers, for the Strava-anchored Garmin keeper rule.
    strava_keeper_of: Dict[int, AuditActivity] = {}
    for g in groups_raw['strava']:
        k = pick_keeper(g)
        for m in g:
            strava_keeper_of[m.id] = k

    def strava_twin_for(acts: Sequence[AuditActivity]) -> Optional[AuditActivity]:
        lo = min(a.start for a in acts) - timedelta(seconds=TWIN_START_S)
        hi = max(a.start for a in acts) + timedelta(seconds=TWIN_START_S)
        window = strava_index.between(lo - timedelta(hours=1), hi)
        matches = [s for s in window if any(twin_score(a, s) is not None for a in acts)]
        if not matches:
            return None
        keepers = {strava_keeper_of.get(s.id, s).id: strava_keeper_of.get(s.id, s) for s in matches}
        return pick_keeper(list(keepers.values()))

    def garmin_twin_for(act: AuditActivity) -> Optional[AuditActivity]:
        window = garmin_index.between(act.start - timedelta(seconds=TWIN_START_S) - timedelta(hours=1),
                                      act.start + timedelta(seconds=TWIN_START_S))
        return _best_twin(act, window)

    groups_out: List[Dict[str, Any]] = []
    for platform, groups in groups_raw.items():
        for g in groups:
            keeper = pick_keeper(g)
            twin = strava_twin_for(g) if platform == 'garmin' else None
            switched = False
            if twin is not None:
                matched = _best_twin(twin, g)
                if matched is not None and matched.id != keeper.id:
                    keeper, switched = matched, True
            # Name the keeper should carry: the Strava twin's (Garmin groups),
            # else the best typed/app name among the copies being deleted.
            rename = None
            source_name = None
            if twin is not None and NAME_RANK[twin.name_kind] >= NAME_RANK['app']:
                source_name = twin.name
            else:
                best = max(g, key=lambda m: (NAME_RANK[m.name_kind], m.id == keeper.id))
                if NAME_RANK[best.name_kind] > NAME_RANK[keeper.name_kind]:
                    source_name = best.name
            if source_name and source_name.strip() != keeper.name.strip():
                rename = {'id': keeper.id, 'name': source_name.strip()}
            reasons = _review_reasons(g, keeper)
            members = sorted(g, key=lambda m: (m.id != keeper.id, m.start, m.id))
            groups_out.append({
                'id': _item_id('g', platform, (m.id for m in g)),
                'kind': 'duplicate', 'platform': platform,
                'start': min(m.start for m in g).isoformat(timespec='seconds'),
                'members': [m.to_dict() for m in members],
                'keeper_id': keeper.id,
                'delete_ids': [m.id for m in members if m.id != keeper.id],
                'keeper_switched_to_match_strava': switched,
                'strava_twin': twin.to_dict() if twin else None,
                'rename': rename,
                'reasons': reasons,
                'closer_look': bool(reasons),
            })

    fragments_out: List[Dict[str, Any]] = []
    for platform, frags in fragments_raw.items():
        for frag, outer, frac in frags:
            twin = strava_twin_for([frag]) if platform == 'garmin' else None
            reasons = []
            if twin is not None and twin.name_kind == 'user':
                reasons.append('has its own Strava name')
            if frag.name_kind == 'user' and frag.name.strip() != outer.name.strip():
                reasons.append('has its own typed name')
            fragments_out.append({
                'id': _item_id('f', platform, [frag.id]),
                'kind': 'fragment', 'platform': platform,
                'start': frag.start.isoformat(timespec='seconds'),
                'fragment': frag.to_dict(), 'container': outer.to_dict(),
                'contained_pct': round(100 * frac, 1),
                'redundant_sensor': 'speed sensor' in (frag.device or '').lower(),
                'strava_twin': twin.to_dict() if twin else None,
                'reasons': reasons,
            })

    # One-to-one Strava↔Garmin pairs for name sync.
    strava_to_garmin: Dict[int, List[AuditActivity]] = {}
    garmin_to_strava: Dict[int, List[int]] = {}
    for s in strava:
        window = garmin_index.between(s.start - timedelta(seconds=TWIN_START_S),
                                      s.start + timedelta(seconds=TWIN_START_S))
        cands = [g for g in window if twin_score(s, g) is not None]
        strava_to_garmin[s.id] = cands
        for g in cands:
            garmin_to_strava.setdefault(g.id, []).append(s.id)
    strava_by_id = {s.id: s for s in strava}
    renames_out: List[Dict[str, Any]] = []
    for sid, cands in strava_to_garmin.items():
        if len(cands) != 1:
            continue
        g = cands[0]
        if garmin_to_strava.get(g.id) != [sid]:
            continue
        s = strava_by_id[sid]
        if s.name_kind not in ('user', 'app', 'import') or g.name_kind not in ('default', 'import'):
            continue
        if s.name.strip() == g.name.strip():
            continue
        start_ok = abs((s.start - g.start).total_seconds()) <= SYNC_START_S
        dist_ok = _ratio_diff(s.distance_m, g.distance_m) <= SYNC_DISTANCE
        moving_ok = _ratio_diff(s.moving_s, g.moving_s) <= SYNC_MOVING
        import_title = s.name_kind == 'import'
        too_long = len(s.name.strip()) > GARMIN_NAME_MAX
        renames_out.append({
            'id': _item_id('n', 'garmin', [g.id]),
            'kind': 'rename', 'platform': 'garmin',
            'start': g.start.isoformat(timespec='seconds'),
            'garmin': g.to_dict(), 'strava': s.to_dict(),
            'new_name': s.name.strip(),
            'checks': {'start_60s': start_ok, 'distance_2pct': dist_ok, 'moving_5pct': moving_ok},
            'import_title': import_title, 'too_long': too_long,
            'high_confidence': start_ok and dist_ok and moving_ok and not import_title and not too_long,
        })

    for coll in (groups_out, fragments_out, renames_out):
        coll.sort(key=lambda it: it['start'], reverse=True)

    def _count(items, platform=None, pred=lambda it: True):
        return sum(1 for it in items if (platform is None or it['platform'] == platform) and pred(it))

    counts = {
        'strava_activities': len(strava), 'garmin_activities': len(garmin),
        'groups': len(groups_out),
        'groups_garmin': _count(groups_out, 'garmin'), 'groups_strava': _count(groups_out, 'strava'),
        'closer_look': _count(groups_out, pred=lambda it: it['closer_look']),
        'fragments': len(fragments_out),
        'renames': len(renames_out),
        'renames_high_confidence': _count(renames_out, pred=lambda it: it['high_confidence']),
        'renames_import_titles': _count(renames_out, pred=lambda it: it['import_title']),
    }
    return {'groups': groups_out, 'fragments': fragments_out, 'renames': renames_out, 'counts': counts}


# ---------------------------------------------------------------- hold rules
def hold_reason_for_group(decision: Dict[str, Any], garmin_by_id: Dict[int, AuditActivity],
                          current_group: Optional[Dict[str, Any]]) -> Optional[str]:
    """Why an approved Garmin duplicate decision must go back to the user, or None.

    ``decision``: ``{keep, delete_ids, rename: {id, name}|None}``.
    ``current_group``: the freshest audit group containing the keeper (or None).
    """
    keep = garmin_by_id.get(int(decision['keep']))
    if keep is None:
        return 'The copy to keep is no longer on Garmin.'
    new_name = ((decision.get('rename') or {}).get('name') or '').strip()
    for did in decision.get('delete_ids') or []:
        d = garmin_by_id.get(int(did))
        if d is None:
            continue  # already gone; the runner verifies with a read
        if d.name_kind == 'user' and d.name.strip() not in (keep.name.strip(), new_name):
            return f'Deleting {d.id} would lose its typed name "{d.name}" — rename the keeper to it, or confirm.'
        if d.sport != keep.sport and d.duration_s > keep.duration_s * 1.05:
            return f'{d.id} is a longer {d.sport or "activity"} recording than the {keep.sport or "activity"} you kept.'
    if current_group and current_group.get('keeper_switched_to_match_strava') \
            and int(current_group['keeper_id']) != keep.id:
        return (f"The Strava copy now matches Garmin activity {current_group['keeper_id']}, "
                f"not {keep.id} — newer data arrived after this was approved.")
    return None


def hold_reason_for_fragment(fragment_item: Optional[Dict[str, Any]]) -> Optional[str]:
    if fragment_item and 'has its own Strava name' in (fragment_item.get('reasons') or []):
        twin = fragment_item.get('strava_twin') or {}
        return f'This fragment now has its own Strava name ("{twin.get("name", "")}") — probably a separate effort.'
    return None


def hold_reason_for_rename(garmin_act: Optional[AuditActivity], new_name: str) -> Optional[str]:
    if garmin_act is None:
        return 'The activity is no longer on Garmin.'
    if garmin_act.name_kind not in ('default', 'import') and garmin_act.name.strip() != new_name.strip():
        return f'The Garmin name is now "{garmin_act.name}", not a default — not overwriting it.'
    return None
