"""
Data Cleanup: find and fix duplicate / fragment / unnamed activities across
Garmin Connect and Strava (epic #628).

* **Refresh** (#630): pull the full Garmin history + device names, then run the
  pure detection in ``src/duplicate_audit.py`` (#629) against it and the cached
  Strava activities.
* **Decisions vs results** are separate stores: the user writes decisions from
  the page; only the runner writes results (in the 2026-11-08 prototype,
  results written into the user's own records collided with their edits). A
  result applies to a decision only when it is at least as new.
* **Runner** (#631): approved Garmin deletes/renames run on a background thread
  in the app process — verify the keeper first, write, read back, record.
  Progress is persisted per action, so a container restart resumes without
  double-applying anything. ~1 write/s; HTTP 429 pauses for minutes;
  ``NAME_TOO_LARGE`` is skipped and reported; every rename's old name goes to an
  append-only undo log. Hold rules send questionable items back to the user.
* **Reconcile** (#632): after each batch (and for Strava marks, #634) bring
  ``data/cache/activities.json`` in line — backup first, drop deleted copies only
  when the ride is still represented, re-key to the keeper otherwise, sync names
  — then re-run detection and kick off a regroup.

Files live in ``data/cleanup/`` (0600 via JSONStorage).
"""

from __future__ import annotations

import json
import shutil
import threading
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from src import duplicate_audit as da
from src.json_storage import JSONStorage, secure_chmod
from src.secure_logger import SecureLogger
from src.sport_types import garmin_sport_type

logger = SecureLogger(__name__)

DATA_DIR = Path('data/cleanup')
CACHE_DIR = Path('data/cache')
CACHE_FILE = 'activities.json'

HISTORY_FILE = 'garmin_history.json'
DEVICES_FILE = 'garmin_devices.json'
AUDIT_FILE = 'audit.json'
DECISIONS_FILE = 'decisions.json'
RESULTS_FILE = 'results.json'
RUNNER_FILE = 'runner.json'
RECONCILE_FILE = 'reconcile_log.json'
UNDO_LOG = 'undo_log.jsonl'

CACHE_BACKUPS_KEPT = 3
BACKUP_SHRINK_GUARD = 0.02       # nightly backup refuses to save past this shrink
BACKUP_WARN_AT = 0.8             # warn at 80% of the guard
MAX_METADATA_LOOKUPS = 400       # per refresh, for unlabeled devices in findings
WRITE_INTERVAL_S = 1.0
BACKOFF_START_S = 15 * 60
BACKOFF_MAX_S = 60 * 60

GARMIN_STATES = {'approved', 'not_dupe', 'skip', 'clear'}
STRAVA_STATES = {'strava_deleted', 'strava_renamed', 'not_dupe', 'skip', 'clear'}
APP_MANUFACTURERS = {'ZWIFT': 'Zwift', 'TRAINER_ROAD': 'TrainerRoad', 'TRAINERROAD': 'TrainerRoad',
                     'STRAVA': 'Strava app', 'WAHOO_FITNESS': 'Wahoo', 'ROUVY': 'Rouvy'}


class RateLimited(Exception):
    pass


def _now() -> str:
    # Microseconds: decisions and results are ordered by comparing these, and
    # a re-decision can land in the same second as the result it overrides.
    return datetime.now().isoformat(timespec='microseconds')


def _same_name(a: Optional[str], b: Optional[str]) -> bool:
    norm = lambda s: unicodedata.normalize('NFC', (s or '').strip())  # noqa: E731
    return norm(a) == norm(b)


class CleanupService:
    """Data Cleanup state, background refresh and action runner."""

    def __init__(self, garmin_service_factory: Callable[[], Any],
                 data_dir: Path = DATA_DIR, cache_dir: Path = CACHE_DIR,
                 regroup: Optional[Callable[[str], Any]] = None,
                 write_interval_s: float = WRITE_INTERVAL_S,
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.time):
        self._garmin_factory = garmin_service_factory
        self.data_dir = Path(data_dir)
        self.cache_dir = Path(cache_dir)
        self._regroup = regroup
        self._write_interval = write_interval_s
        self._sleep = sleep
        self._clock = clock
        self._lock = threading.RLock()
        self._refresh_state: Dict[str, Any] = {'status': 'idle'}
        self._run_state: Dict[str, Any] = {'status': 'idle'}
        self._stop = threading.Event()
        self._run_thread: Optional[threading.Thread] = None
        self._refresh_thread: Optional[threading.Thread] = None
        self.store: Optional[JSONStorage] = None
        self.cache_store: Optional[JSONStorage] = None

    # ------------------------------------------------------------------ init
    def initialize(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.store = JSONStorage(data_dir=str(self.data_dir))
        self.cache_store = JSONStorage(data_dir=str(self.cache_dir))
        runner = self.store.read(RUNNER_FILE, default={}) or {}
        if runner.get('status') in ('running', 'paused'):
            logger.info("Resuming Data Cleanup runner after restart")
            self.start_run(resume=True)

    def is_busy(self) -> bool:
        """True while the batch runner or a refresh thread is alive."""
        return any(t is not None and t.is_alive()
                   for t in (self._run_thread, self._refresh_thread))

    def _garmin(self):
        return self._garmin_factory()

    # ------------------------------------------------------------------ reads
    def _read(self, name: str, default: Any) -> Any:
        data = self.store.read(name, default=default)
        return default if data is None else data

    def history(self) -> Dict[str, Any]:
        return self._read(HISTORY_FILE, {})

    def audit(self) -> Dict[str, Any]:
        return self._read(AUDIT_FILE, {})

    def decisions(self) -> Dict[str, Any]:
        return self._read(DECISIONS_FILE, {})

    def results(self) -> Dict[str, Any]:
        return self._read(RESULTS_FILE, {})

    def _cache_rows(self) -> List[Dict[str, Any]]:
        data = self.cache_store.read(CACHE_FILE, default=None) or {}
        return data.get('activities', []) if isinstance(data, dict) else []

    def _garmin_acts(self, history: Optional[Dict[str, Any]] = None) -> List[da.AuditActivity]:
        recs = (history if history is not None else self.history()).get('activities', [])
        return [a for a in (da.from_garmin_record(r) for r in recs) if a is not None]

    def _strava_acts(self) -> List[da.AuditActivity]:
        return [a for a in (da.from_strava_cache(r) for r in self._cache_rows()) if a is not None]

    # ------------------------------------------------------------------ refresh
    @staticmethod
    def _normalise_garmin(raw: Dict[str, Any], device_labels: Dict[str, str],
                          activity_labels: Dict[str, str]) -> Optional[Dict[str, Any]]:
        aid = raw.get('activityId')
        if not aid:
            return None
        manufacturer = (raw.get('manufacturer') or '').upper()
        device_id = raw.get('deviceId')
        device = (APP_MANUFACTURERS.get(manufacturer)
                  or (device_labels.get(str(device_id), '') if device_id is not None else '')
                  or activity_labels.get(str(aid), ''))
        return {
            'id': int(aid),
            'name': raw.get('activityName') or '',
            'sport': garmin_sport_type(((raw.get('activityType') or {}).get('typeKey') or '')),
            'start': raw.get('startTimeLocal'),
            'elapsed_s': raw.get('elapsedDuration') or raw.get('duration') or 0,
            'moving_s': raw.get('movingDuration') or raw.get('duration') or 0,
            'distance_m': raw.get('distance') or 0.0,
            'device_id': device_id,
            'manufacturer': manufacturer,
            'device': device,
        }

    def start_refresh(self, fetch_garmin: bool = True) -> bool:
        with self._lock:
            if self._refresh_state.get('status') == 'running':
                return False
            if self._run_state.get('status') in ('running', 'paused'):
                self._refresh_state = {'status': 'idle', 'label': 'Wait for the running batch to finish'}
                return False
            self._refresh_state = {'status': 'running', 'label': 'Starting…', 'started_at': _now()}
            self._refresh_thread = threading.Thread(target=self._refresh, args=(fetch_garmin,), daemon=True)
            self._refresh_thread.start()
            return True

    def _set_refresh(self, **kw):
        with self._lock:
            self._refresh_state.update(kw)

    def refresh_status(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._refresh_state)

    def _refresh(self, fetch_garmin: bool) -> None:
        try:
            if fetch_garmin:
                garmin = self._garmin()
                if not garmin.is_connected():
                    raise RuntimeError('Garmin is not connected — connect it in Settings first.')
                self._set_refresh(label='Fetching Garmin history…')
                raw = garmin.fetch_history(
                    progress_callback=lambda n: self._set_refresh(label=f'Fetching Garmin history… {n:,}'))
                self._set_refresh(label='Fetching device names…')
                devices = self._read(DEVICES_FILE, {'devices': {}, 'activities': {}})
                try:
                    devices['devices'].update(garmin.device_labels())
                except Exception as e:
                    logger.warning(f"Garmin device list failed: {e}")
                records = [r for r in (self._normalise_garmin(x, devices['devices'], devices['activities'])
                                       for x in raw) if r]
                history = {'fetched_at': _now(), 'activities': records}
                self.store.write(DEVICES_FILE, devices)
                self.store.write(HISTORY_FILE, history)
                self._set_refresh(label='Finding duplicates…')
                audit = self.recompute_audit(history)
                self._label_unknown_devices(garmin, audit, history, devices)
            else:
                self._set_refresh(label='Finding duplicates…')
                self.recompute_audit()
            counts = (self.audit().get('counts') or {})
            self._set_refresh(status='done', finished_at=_now(),
                              label=(f"Found {counts.get('groups', 0):,} duplicate groups, "
                                     f"{counts.get('fragments', 0):,} fragments, "
                                     f"{counts.get('renames', 0):,} name-sync pairs"))
        except Exception as e:
            logger.error(f"Data Cleanup refresh failed: {e}", exc_info=True)
            self._set_refresh(status='error', label=str(e), finished_at=_now())

    def _label_unknown_devices(self, garmin, audit, history, devices) -> None:
        """Per-activity metadata lookups (≈1 s each, cached forever) for Garmin
        activities that appear in findings but have no device label."""
        wanted: List[int] = []
        for g in audit.get('groups', []):
            wanted += [m['id'] for m in g['members'] if m['platform'] == 'garmin' and not m['device']]
        for f in audit.get('fragments', []):
            if f['platform'] == 'garmin':
                wanted += [x['id'] for x in (f['fragment'], f['container']) if not x['device']]
        wanted = [i for i in dict.fromkeys(wanted) if str(i) not in devices['activities']][:MAX_METADATA_LOOKUPS]
        if not wanted:
            return
        for n, aid in enumerate(wanted, 1):
            self._set_refresh(label=f'Looking up recording devices… {n}/{len(wanted)}')
            try:
                devices['activities'][str(aid)] = garmin.activity_device_label(aid) or 'Unknown device'
            except Exception as e:
                logger.debug(f"Device lookup failed for activity_id={aid}: {e}")
                if '429' in str(e):
                    break
        self.store.write(DEVICES_FILE, devices)
        for rec in history['activities']:
            if not rec.get('device'):
                rec['device'] = devices['activities'].get(str(rec['id']), '')
        self.store.write(HISTORY_FILE, history)
        self.recompute_audit(history)

    def recompute_audit(self, history: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        history = history if history is not None else self.history()
        audit = da.run_audit(self._strava_acts(), self._garmin_acts(history))
        audit['generated_at'] = _now()
        audit['history_fetched_at'] = history.get('fetched_at')
        self.store.write(AUDIT_FILE, audit)
        return audit

    # ------------------------------------------------------------------ findings
    def _items(self, audit: Optional[Dict[str, Any]] = None) -> Dict[str, Dict[str, Any]]:
        """Current findings by id, plus decided items that a later scan no
        longer finds (fixed, or changed) from the snapshot kept with the decision."""
        audit = audit if audit is not None else self.audit()
        out = {}
        for d_id, d in self.decisions().items():
            if d.get('item'):
                out[d_id] = d['item']
        for key in ('groups', 'fragments', 'renames'):
            for it in audit.get(key, []):
                out[it['id']] = it
        return out

    @staticmethod
    def _effective(decision: Optional[Dict[str, Any]], result: Optional[Dict[str, Any]]) -> str:
        if result and (not decision or result.get('at', '') >= decision.get('at', '')):
            return result.get('state', 'open')
        if decision:
            return {'approved': 'queued'}.get(decision['state'], decision['state'])
        return 'open'

    def findings(self) -> Dict[str, Any]:
        audit = self.audit()
        decisions, results = self.decisions(), self.results()
        current = {it['id'] for key in ('groups', 'fragments', 'renames') for it in audit.get(key, [])}
        bucket = {'duplicate': 'groups', 'fragment': 'fragments', 'rename': 'renames'}
        for d_id, d in decisions.items():
            snap = d.get('item')
            if d_id in current or not snap or snap.get('kind') not in bucket:
                continue
            audit.setdefault(bucket[snap['kind']], []).append({**snap, 'stale': True})
        for key in ('groups', 'fragments', 'renames'):
            for it in audit.get(key, []):
                d, r = decisions.get(it['id']), results.get(it['id'])
                it['decision'] = {k: v for k, v in d.items() if k != 'item'} if d else None
                it['result'] = r
                it['status'] = self._effective(d, r)
        return audit

    # ------------------------------------------------------------------ decisions
    def set_decision(self, item_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        state = payload.get('state')
        item = self._items().get(item_id)
        if item is None:
            raise ValueError('Unknown item — refresh the page.')
        platform = item['platform']
        allowed = GARMIN_STATES if platform == 'garmin' else STRAVA_STATES
        if state not in allowed:
            raise ValueError(f'Invalid state for a {platform} item: {state}')

        decision: Dict[str, Any] = {'state': state, 'at': _now(), 'kind': item['kind'], 'platform': platform,
                                    'item': {k: v for k, v in item.items()
                                             if k not in ('decision', 'result', 'status', 'stale')}}
        if payload.get('confirm'):
            decision['confirmed'] = True   # "Approve anyway": skip the hold rules
        if state in ('approved', 'strava_deleted'):
            if item['kind'] == 'duplicate':
                member_ids = [m['id'] for m in item['members']]
                keep = int(payload.get('keep', item['keeper_id']))
                if keep not in member_ids:
                    raise ValueError('The copy to keep must be one of the group members.')
                delete_ids = [int(i) for i in payload.get('delete_ids', [i for i in member_ids if i != keep])]
                if not delete_ids or keep in delete_ids or not set(delete_ids) <= set(member_ids):
                    raise ValueError('Choose at least one other copy to delete.')
                decision.update(keep=keep, delete_ids=delete_ids)
                rename = payload.get('rename', item.get('rename') if keep == item['keeper_id'] else None)
                if rename and rename.get('name'):
                    name = str(rename['name']).strip()
                    if len(name) > da.GARMIN_NAME_MAX:
                        raise ValueError(f'Name is longer than {da.GARMIN_NAME_MAX} characters.')
                    decision['rename'] = {'id': keep, 'name': name}
            elif item['kind'] == 'fragment':
                decision.update(keep=item['container']['id'], delete_ids=[item['fragment']['id']])
            elif item['kind'] == 'rename' and state == 'approved':
                name = str(payload.get('name') or item['new_name']).strip()
                if not name or len(name) > da.GARMIN_NAME_MAX:
                    raise ValueError(f'Name must be 1–{da.GARMIN_NAME_MAX} characters.')
                decision['rename'] = {'id': item['garmin']['id'], 'name': name}
            else:
                raise ValueError('That action does not apply to this item.')
        elif state == 'strava_renamed':
            target = int(payload.get('id') or (item.get('rename') or {}).get('id') or 0)
            name = str(payload.get('name') or (item.get('rename') or {}).get('name') or '').strip()
            if not target or not name:
                raise ValueError('Give the activity and its new name.')
            decision['rename'] = {'id': target, 'name': name}
            if item['kind'] == 'duplicate' and payload.get('delete_ids'):
                decision.update(keep=target, delete_ids=[int(i) for i in payload['delete_ids']])

        def _mut(cur):
            cur = cur or {}
            if state == 'clear':
                cur.pop(item_id, None)
            else:
                cur[item_id] = decision
            return cur
        self.store.update(DECISIONS_FILE, _mut, default={})
        return decision

    def bulk_renames_preview(self) -> Dict[str, Any]:
        renames = self.audit().get('renames', [])
        decisions, results = self.decisions(), self.results()
        open_ = [r for r in renames if self._effective(decisions.get(r['id']), results.get(r['id'])) == 'open']
        return {
            'criteria': ['one-to-one Strava↔Garmin match', f'start within {da.SYNC_START_S} s',
                         f'distance within {int(da.SYNC_DISTANCE * 100)}%',
                         f'moving time within {int(da.SYNC_MOVING * 100)}%', 'same sport family',
                         'Garmin name is a platform default'],
            'high_confidence': sum(1 for r in open_ if r['high_confidence']),
            # Import-style titles that otherwise pass every check — exactly what
            # bulk_approve_renames(include_import_titles=True) would add.
            'import_titles': sum(1 for r in open_ if r['import_title'] and not r['too_long']
                                 and all(r['checks'].values())),
            'too_long': sum(1 for r in open_ if r['too_long']),
            'other': sum(1 for r in open_ if not r['high_confidence'] and not r['too_long']
                         and not (r['import_title'] and all(r['checks'].values()))),
        }

    def bulk_approve_renames(self, include_import_titles: bool = False) -> int:
        renames = self.audit().get('renames', [])
        decisions, results = self.decisions(), self.results()
        picked = [r for r in renames
                  if self._effective(decisions.get(r['id']), results.get(r['id'])) == 'open'
                  and not r['too_long']
                  and (r['high_confidence'] or (include_import_titles and r['import_title']
                                                and all(r['checks'].values())))]
        at = _now()

        def _mut(cur):
            cur = cur or {}
            for r in picked:
                cur[r['id']] = {'state': 'approved', 'at': at, 'kind': 'rename', 'platform': 'garmin',
                                'rename': {'id': r['garmin']['id'], 'name': r['new_name']}, 'bulk': True,
                                'item': r}
            return cur
        self.store.update(DECISIONS_FILE, _mut, default={})
        return len(picked)

    def bulk_approve_sensor_fragments(self) -> int:
        frags = [f for f in self.audit().get('fragments', [])
                 if f['platform'] == 'garmin' and f['redundant_sensor'] and not f['reasons']]
        decisions, results = self.decisions(), self.results()
        frags = [f for f in frags if self._effective(decisions.get(f['id']), results.get(f['id'])) == 'open']
        at = _now()

        def _mut(cur):
            cur = cur or {}
            for f in frags:
                cur[f['id']] = {'state': 'approved', 'at': at, 'kind': 'fragment', 'platform': 'garmin',
                                'keep': f['container']['id'], 'delete_ids': [f['fragment']['id']], 'bulk': True,
                                'item': f}
            return cur
        self.store.update(DECISIONS_FILE, _mut, default={})
        return len(frags)

    def revert_renames(self, since: Optional[str] = None) -> int:
        """Queue renames back to the old names recorded in the undo log."""
        entries = self.undo_entries()
        if since:
            entries = [e for e in entries if e.get('at', '') >= since]
        latest: Dict[int, Dict[str, Any]] = {}
        for e in entries:              # oldest name wins: revert to before the first change
            latest.setdefault(int(e['id']), e)
        at = _now()

        def _mut(cur):
            cur = cur or {}
            for aid, e in latest.items():
                cur[f'u-garmin-{aid}'] = {'state': 'approved', 'at': at, 'kind': 'undo', 'platform': 'garmin',
                                          'rename': {'id': aid, 'name': e.get('old_name') or ''}}
            return cur
        self.store.update(DECISIONS_FILE, _mut, default={})
        return len(latest)

    def undo_entries(self) -> List[Dict[str, Any]]:
        path = self.data_dir / UNDO_LOG
        if not path.exists():
            return []
        out = []
        for line in path.read_text(encoding='utf-8').splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out

    def _append_undo(self, entry: Dict[str, Any]) -> None:
        path = self.data_dir / UNDO_LOG
        with open(path, 'a', encoding='utf-8') as f:
            f.write(json.dumps(entry, ensure_ascii=False) + '\n')
        secure_chmod(path)

    # ------------------------------------------------------------------ queue
    @staticmethod
    def _actions_for(decision: Dict[str, Any]) -> List[Tuple[str, int]]:
        acts: List[Tuple[str, int]] = [('delete', int(i)) for i in decision.get('delete_ids') or []]
        if decision.get('rename'):
            acts.append(('rename', int(decision['rename']['id'])))
        return acts

    def queue(self) -> List[Tuple[str, Dict[str, Any]]]:
        decisions, results = self.decisions(), self.results()
        q = []
        for item_id, d in decisions.items():
            if d.get('platform') != 'garmin' or d.get('state') != 'approved':
                continue
            r = results.get(item_id)
            if r and r.get('at', '') >= d.get('at', '') and r.get('state') in ('done', 'failed', 'held'):
                continue
            q.append((item_id, d))
        q.sort(key=lambda x: x[1].get('at', ''))
        return q

    def cache_removal_estimate(self) -> Dict[str, Any]:
        cached = {r.get('id') for r in self._cache_rows()}
        n = sum(1 for _, d in self.queue() for i in d.get('delete_ids') or [] if i in cached)
        total = len(cached)
        return {'removals': n, 'cache_count': total,
                'near_backup_guard': bool(total) and n >= BACKUP_WARN_AT * BACKUP_SHRINK_GUARD * total}

    # ------------------------------------------------------------------ runner
    def _persist_runner(self, **state) -> None:
        with self._lock:
            self._run_state = {**self._run_state, **state}
            snapshot = dict(self._run_state)
        self.store.write(RUNNER_FILE, snapshot)

    def run_status(self) -> Dict[str, Any]:
        with self._lock:
            s = dict(self._run_state)
        s['queue'] = len(self.queue())
        return s

    def start_run(self, resume: bool = False) -> bool:
        with self._lock:
            if self._run_thread is not None and self._run_thread.is_alive():
                return False
            if self._refresh_state.get('status') == 'running':
                return False
            persisted = self._read(RUNNER_FILE, {}) if resume else {}
            self._stop.clear()
            self._run_state = {'status': 'running', 'started_at': persisted.get('started_at') or _now(),
                               'done': persisted.get('done', 0), 'failed': persisted.get('failed', 0),
                               'held': persisted.get('held', 0), 'label': 'Starting…',
                               'paused_until': persisted.get('paused_until'),
                               'backoff_s': persisted.get('backoff_s')}
            self._run_thread = threading.Thread(target=self._run_loop, daemon=True)
            self._run_thread.start()
        self.store.write(RUNNER_FILE, dict(self._run_state))
        return True

    def stop_run(self) -> bool:
        if self._run_thread is None or not self._run_thread.is_alive():
            return False
        self._stop.set()
        self._persist_runner(label='Stopping after the current action…')
        return True

    def _wait(self, seconds: float) -> bool:
        """Sleep in small steps; False if a stop was requested."""
        end = self._clock() + seconds
        while self._clock() < end:
            if self._stop.is_set():
                return False
            self._sleep(min(1.0, max(0.0, end - self._clock())))
        return not self._stop.is_set()

    def _run_loop(self) -> None:
        processed = 0
        try:
            paused_until = self._run_state.get('paused_until')
            if paused_until and paused_until > self._clock():
                self._persist_runner(status='paused', label='Paused by Garmin rate limit — resuming soon')
                if not self._wait(paused_until - self._clock()):
                    return
            garmin = self._garmin()
            if not garmin.is_connected():
                raise RuntimeError('Garmin is not connected.')
            while not self._stop.is_set():
                q = self.queue()
                if not q:
                    break
                item_id, decision = q[0]
                self._persist_runner(status='running', paused_until=None,
                                     label=f'Working… {len(q):,} left', current=item_id)
                try:
                    self._process(garmin, item_id, decision)
                    processed += 1
                    self._persist_runner(backoff_s=None)
                except RateLimited:
                    backoff = min(BACKOFF_MAX_S, (self._run_state.get('backoff_s') or BACKOFF_START_S // 2) * 2)
                    until = self._clock() + backoff
                    self._persist_runner(status='paused', paused_until=until, backoff_s=backoff,
                                         label=f'Garmin rate limit — pausing {backoff // 60} min')
                    logger.warning(f"Garmin 429: pausing cleanup runner for {backoff}s")
                    if not self._wait(backoff):
                        return
            stopped = self._stop.is_set()
            self._persist_runner(status='idle', current=None, paused_until=None,
                                 label='Stopped' if stopped else 'Finished', finished_at=_now())
        except Exception as e:
            logger.error(f"Data Cleanup runner failed: {e}", exc_info=True)
            self._persist_runner(status='error', label=str(e), current=None)
        finally:
            if processed:
                try:
                    self.after_batch()
                except Exception as e:
                    logger.error(f"Post-batch reconcile failed: {e}", exc_info=True)

    def _write_result(self, item_id: str, **fields) -> Dict[str, Any]:
        def _mut(cur):
            cur = cur or {}
            r = dict(cur.get(item_id) or {})
            r.update(fields)
            r['at'] = _now()
            cur[item_id] = r
            return cur
        _, data = self.store.update(RESULTS_FILE, _mut, default={})
        return data[item_id]

    def _hold_reason(self, item_id: str, decision: Dict[str, Any],
                     garmin_by_id: Dict[int, da.AuditActivity]) -> Optional[str]:
        kind = decision.get('kind')
        items = self._items()
        if kind == 'duplicate':
            keep = int(decision['keep'])
            current = next((g for g in self.audit().get('groups', [])
                            if g['platform'] == 'garmin' and keep in [m['id'] for m in g['members']]), None)
            return da.hold_reason_for_group(decision, garmin_by_id, current)
        if kind == 'fragment':
            if int(decision['keep']) not in garmin_by_id:
                return 'The longer activity this fragment sits inside is no longer on Garmin.'
            return da.hold_reason_for_fragment(items.get(item_id))
        if kind == 'rename':
            r = decision['rename']
            return da.hold_reason_for_rename(garmin_by_id.get(int(r['id'])), r['name'])
        return None  # undo

    def _process(self, garmin, item_id: str, decision: Dict[str, Any]) -> None:
        prior = self.results().get(item_id) or {}
        fresh = not prior or prior.get('at', '') < decision.get('at', '')
        done_actions = [] if fresh and prior.get('state') in ('done', 'failed', 'held') else list(prior.get('done_actions') or [])

        if not done_actions and not decision.get('confirmed'):
            garmin_by_id = {a.id: a for a in self._garmin_acts()}
            reason = self._hold_reason(item_id, decision, garmin_by_id)
            if reason:
                self._write_result(item_id, state='held', note=reason, done_actions=[])
                self._bump('held')
                return
        self._write_result(item_id, state='running', done_actions=done_actions)

        notes = []
        for op, aid in self._actions_for(decision):
            key = f'{op}:{aid}'
            if key in done_actions:
                continue
            try:
                if op == 'delete':
                    if decision.get('keep') and garmin.get_activity(int(decision['keep'])) is None:
                        self._write_result(item_id, state='held', done_actions=done_actions,
                                           note='The copy to keep is no longer on Garmin — nothing deleted.')
                        self._bump('held')
                        return
                    note = self._do_delete(garmin, aid)
                else:
                    note = self._do_rename(garmin, item_id, aid, decision['rename']['name'])
            except _ActionFailed as e:
                self._write_result(item_id, state='failed', note=str(e), done_actions=done_actions)
                self._bump('failed')
                return
            if note:
                notes.append(note)
            done_actions.append(key)
            self._write_result(item_id, state='running', done_actions=done_actions)
            self._apply_to_history(op, aid, decision)
        self._write_result(item_id, state='done', done_actions=done_actions, note='; '.join(notes) or None)
        self._bump('done')

    def _bump(self, key: str) -> None:
        with self._lock:
            self._run_state[key] = (self._run_state.get(key) or 0) + 1

    def _call(self, fn, *args):
        from app.services.garmin_client import GarminHTTPError
        try:
            return fn(*args)
        except GarminHTTPError as e:
            if e.status == 429:
                raise RateLimited() from e
            raise

    def _do_delete(self, garmin, aid: int) -> Optional[str]:
        from app.services.garmin_client import GarminHTTPError
        if self._call(garmin.get_activity, aid) is None:
            return f'{aid} was already gone'
        self._sleep(self._write_interval)
        try:
            self._call(garmin.delete_activity, aid)
        except GarminHTTPError as e:
            if e.status != 404:
                raise _ActionFailed(f'Delete of {aid} failed: HTTP {e.status}')
        if self._call(garmin.get_activity, aid) is not None:
            raise _ActionFailed(f'{aid} is still on Garmin after the delete')
        return None

    def _do_rename(self, garmin, item_id: str, aid: int, name: str) -> Optional[str]:
        from app.services.garmin_client import GarminHTTPError
        name = name.strip()
        if len(name) > da.GARMIN_NAME_MAX:
            raise _ActionFailed(f'Name longer than {da.GARMIN_NAME_MAX} characters (NAME_TOO_LARGE) — skipped')
        current = self._call(garmin.get_activity, aid)
        if current is None:
            raise _ActionFailed(f'{aid} is no longer on Garmin')
        old = current.get('activityName') or ''
        if _same_name(old, name):
            return f'{aid} already had this name'
        self._append_undo({'at': _now(), 'id': aid, 'old_name': old, 'new_name': name, 'item': item_id})
        self._sleep(self._write_interval)
        try:
            self._call(garmin.rename_activity, aid, name)
        except GarminHTTPError as e:
            if e.status == 400 and 'NAME_TOO_LARGE' in (e.body or str(e)):
                raise _ActionFailed('Garmin rejected the name as too long (NAME_TOO_LARGE) — skipped')
            raise _ActionFailed(f'Rename of {aid} failed: HTTP {e.status}')
        after = self._call(garmin.get_activity, aid) or {}
        if not _same_name(after.get('activityName'), name):
            raise _ActionFailed(f'Read-back of {aid} shows "{after.get("activityName")}", not the new name')
        return None

    def _apply_to_history(self, op: str, aid: int, decision: Dict[str, Any]) -> None:
        def _mut(h):
            h = h or {}
            acts = h.get('activities', [])
            if op == 'delete':
                h['activities'] = [r for r in acts if r.get('id') != aid]
            else:
                for r in acts:
                    if r.get('id') == aid:
                        r['name'] = decision['rename']['name']
            return h
        self.store.update(HISTORY_FILE, _mut, default={})

    # ------------------------------------------------------------------ reconcile
    def after_batch(self) -> Dict[str, Any]:
        report = self.reconcile()
        self.recompute_audit()
        return report

    def _backup_cache(self) -> Optional[Path]:
        src = self.cache_dir / CACHE_FILE
        if not src.exists():
            return None
        dst = self.cache_dir / f"activities.pre-cleanup-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
        shutil.copy2(src, dst)
        secure_chmod(dst)
        backups = sorted(self.cache_dir.glob('activities.pre-cleanup-*.json'))
        for old in backups[:-CACHE_BACKUPS_KEPT]:
            try:
                old.unlink()
            except OSError:
                pass
        return dst

    def _cache_changes(self) -> Tuple[Dict[int, Optional[int]], Dict[int, str]]:
        """``deletions {id: keeper id}`` and ``renames {id: name}`` from verified
        Garmin results and the user's Strava marks."""
        decisions, results = self.decisions(), self.results()
        deletions: Dict[int, Optional[int]] = {}
        renames: Dict[int, str] = {}
        for item_id, d in decisions.items():
            if d.get('platform') == 'garmin':
                r = results.get(item_id) or {}
                done = set(r.get('done_actions') or [])
                for i in d.get('delete_ids') or []:
                    if f'delete:{i}' in done:
                        deletions[int(i)] = int(d['keep']) if d.get('keep') else None
                if d.get('rename') and f"rename:{d['rename']['id']}" in done:
                    renames[int(d['rename']['id'])] = d['rename']['name']
            elif d.get('state') == 'strava_deleted':
                for i in d.get('delete_ids') or []:
                    deletions[int(i)] = int(d['keep']) if d.get('keep') else None
            elif d.get('state') == 'strava_renamed' and d.get('rename'):
                renames[int(d['rename']['id'])] = d['rename']['name']
                for i in d.get('delete_ids') or []:
                    deletions[int(i)] = int(d['rename']['id'])
        return deletions, renames

    def reconcile(self) -> Dict[str, Any]:
        from src.data_fetcher import Activity, find_cross_source_duplicate

        deletions, renames = self._cache_changes()
        history = self.history()
        garmin_recs = {r['id']: r for r in history.get('activities', [])}
        have_history = bool(history.get('fetched_at'))
        report = {'at': _now(), 'removed': [], 'rekeyed': [], 'renamed': [], 'kept_unverified': [],
                  'dropped_gone': [], 'warnings': []}

        rows_before = self._cache_rows()
        if not rows_before:
            report['warnings'].append('No activity cache yet — nothing to reconcile.')
            self.store.write(RECONCILE_FILE, {**self._read(RECONCILE_FILE, {}), 'last': report})
            return report

        def _plan(rows: List[Dict[str, Any]]) -> bool:
            """Check whether anything would change, without mutating."""
            ids = {r.get('id') for r in rows}
            if any(i in ids for i in deletions):
                return True
            for r in rows:
                rid = r.get('id')
                if rid in renames and r.get('name') != renames[rid]:
                    return True
                if r.get('source') == 'garmin' and have_history:
                    if rid not in garmin_recs or garmin_recs[rid].get('name') != r.get('name'):
                        return True
            return False

        if not _plan(rows_before):
            self.store.write(RECONCILE_FILE, {**self._read(RECONCILE_FILE, {}), 'last': report})
            return report

        self._backup_cache()

        def _mut(data):
            if not isinstance(data, dict) or 'activities' not in data:
                raise RuntimeError('Activity cache unreadable — not touching it')
            rows = data['activities']
            by_id = {r.get('id'): r for r in rows}
            pending = dict(deletions)
            if have_history:
                for r in rows:
                    if r.get('source') == 'garmin' and r.get('id') not in garmin_recs and r.get('id') not in pending:
                        pending[r['id']] = None
                        report['dropped_gone'].append(r['id'])
            drop_rows: set = set()       # python id() of row dicts to remove
            survivors: Dict[Any, Any] = {}

            def _survivors():
                # Rows that stay put (not pending deletion), as Activity
                # objects, built once for the cross-source checks.
                if not survivors:
                    for k, v in by_id.items():
                        if k in pending:
                            continue
                        try:
                            survivors[k] = Activity.from_dict(dict(v))
                        except Exception:
                            continue
                return survivors

            def _cross_copy(row) -> bool:
                try:
                    return find_cross_source_duplicate(Activity.from_dict(dict(row)), _survivors()) is not None
                except Exception:
                    return False

            for did, keep in pending.items():
                row = by_id.get(did)
                if row is None:
                    continue
                if (keep is not None and keep in by_id and keep not in pending) or _cross_copy(row):
                    drop_rows.add(id(row))
                    report['removed'].append(did)
                elif keep is not None and keep not in by_id:
                    # Only copy in the cache: re-key it to the keeper so the
                    # ride doesn't vanish from route grouping.
                    rec = garmin_recs.get(keep)
                    row['id'] = keep
                    by_id[keep] = row
                    if rec is not None:
                        row['source'] = 'garmin'
                        row['name'] = rec.get('name') or row.get('name')
                    elif row.get('source') == 'garmin':
                        row['source'] = 'strava'
                    report['rekeyed'].append({'from': did, 'to': keep})
                else:
                    report['kept_unverified'].append(did)
            final = [r for r in rows if id(r) not in drop_rows]
            for r in final:
                rid = r.get('id')
                new = renames.get(rid)
                if new is None and r.get('source') == 'garmin' and rid in garmin_recs:
                    new = garmin_recs[rid].get('name')
                if new and r.get('name') != new:
                    r['name'] = new
                    report['renamed'].append(rid)
            data['activities'] = final
            data['count'] = len(final)
            data['timestamp'] = datetime.now().isoformat()
            return data

        self.cache_store.update(CACHE_FILE, _mut, default=None)

        log = self._read(RECONCILE_FILE, {})
        today = datetime.now().date().isoformat()
        daily = log.get('daily_removed', {})
        daily = {today: daily.get(today, 0) + len(report['removed'])}
        total = len(rows_before)
        if total and daily[today] >= BACKUP_WARN_AT * BACKUP_SHRINK_GUARD * total:
            report['warnings'].append(
                f"{daily[today]:,} activities removed from the cache today — the nightly backup refuses "
                f"to save when the count drops more than {int(BACKUP_SHRINK_GUARD * 100)}% "
                f"(~{int(BACKUP_SHRINK_GUARD * total):,}). Pause before the next batch.")
        if report['kept_unverified']:
            report['warnings'].append(
                f"{len(report['kept_unverified'])} deleted copies were left in the cache because no "
                f"other copy of the ride could be confirmed there.")
        self.store.write(RECONCILE_FILE, {'last': report, 'daily_removed': daily})

        if (report['removed'] or report['rekeyed'] or report['renamed']) and self._regroup:
            try:
                self._regroup('data cleanup')
            except Exception as e:
                logger.warning(f"Could not start regroup after cleanup: {e}")
        return report

    # ------------------------------------------------------------------ status
    def status(self) -> Dict[str, Any]:
        garmin_connected = False
        try:
            garmin_connected = bool(self._garmin().is_connected())
        except Exception:
            pass
        history = self.history()
        audit = self.audit()
        return {
            'garmin_connected': garmin_connected,
            'history_fetched_at': history.get('fetched_at'),
            'history_count': len(history.get('activities', [])),
            'audit_generated_at': audit.get('generated_at'),
            'counts': audit.get('counts') or {},
            'refresh': self.refresh_status(),
            'runner': self.run_status(),
            'reconcile': (self._read(RECONCILE_FILE, {}) or {}).get('last'),
            'cache_removal_estimate': self.cache_removal_estimate(),
            'undo_entries': len(self.undo_entries()),
        }


class _ActionFailed(Exception):
    pass
