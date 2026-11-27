"""Tests for app/services/cleanup_service.py (#631 runner, #632 reconcile, #634 Strava marks)."""

import json

import pytest

from app.services.cleanup_service import CleanupService, RUNNER_FILE
from app.services.garmin_client import GarminHTTPError


class Crash(Exception):
    """Stands in for the process dying mid-batch."""


class FakeGarmin:
    def __init__(self, activities):
        self.acts = {a['activityId']: dict(a) for a in activities}
        self.calls = []
        self.fail_next = {}        # op -> list of exceptions to raise on successive calls
        self.connected = True

    def _maybe_fail(self, op):
        queue = self.fail_next.get(op)
        if queue:
            exc = queue.pop(0)
            if exc is not None:
                raise exc

    def is_connected(self):
        return self.connected

    def fetch_history(self, progress_callback=None):
        return [dict(a) for a in self.acts.values()]

    def device_labels(self):
        return {'1': 'Edge 530'}

    def activity_device_label(self, aid):
        return 'TCX upload'

    def get_activity(self, aid):
        self.calls.append(('get', aid))
        a = self.acts.get(aid)
        return dict(a) if a else None

    def delete_activity(self, aid):
        self.calls.append(('delete', aid))
        self._maybe_fail('delete')
        if aid not in self.acts:
            raise GarminHTTPError(404, 'gone')
        del self.acts[aid]

    def rename_activity(self, aid, name):
        self.calls.append(('rename', aid))
        self._maybe_fail('rename')
        if len(name) > 250:
            raise GarminHTTPError(400, 'bad', 'NAME_TOO_LARGE')
        self.acts[aid]['activityName'] = name


def garmin_raw(aid, minute, name='Cycling', dist=30000.0, dur=3600, device=1, typ='road_biking'):
    from datetime import datetime, timedelta
    ts = (datetime(2026, 6, 1, 7, 0) + timedelta(minutes=minute)).strftime('%Y-%m-%d %H:%M:%S')
    return {'activityId': aid, 'activityName': name, 'startTimeLocal': ts,
            'duration': dur, 'elapsedDuration': dur, 'movingDuration': dur, 'distance': dist,
            'activityType': {'typeKey': typ}, 'deviceId': device, 'manufacturer': 'GARMIN'}


def strava_row(sid, minute, name='Morning Ride', dist=30000.0, dur=3600, kudos=0):
    from datetime import datetime, timedelta
    ts = (datetime(2026, 6, 1, 7, 0) + timedelta(minutes=minute)).strftime('%Y-%m-%dT%H:%M:%SZ')
    return {'id': sid, 'name': name, 'type': 'Ride', 'sport_type': 'Ride',
            'start_date': ts, 'start_date_local': ts,
            'distance': dist, 'moving_time': dur, 'elapsed_time': dur, 'kudos_count': kudos, 'source': 'strava'}


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += max(s, 0.001)


@pytest.fixture
def env(tmp_path):
    cache_dir = tmp_path / 'cache'
    cache_dir.mkdir()
    clock = Clock()
    regroups = []

    def make(fake, strava_rows=()):
        (cache_dir / 'activities.json').write_text(json.dumps(
            {'timestamp': 'x', 'count': len(strava_rows), 'activities': list(strava_rows)}))
        return _service(fake)

    def _service(fake):
        svc = CleanupService(lambda: fake, data_dir=tmp_path / 'cleanup', cache_dir=cache_dir,
                             regroup=regroups.append, write_interval_s=0, sleep=clock.sleep, clock=clock)
        svc.initialize()
        return svc

    return {'make': make, 'restart': _service, 'cache_dir': cache_dir, 'clock': clock,
            'regroups': regroups, 'tmp': tmp_path}


def refresh(svc):
    svc._refresh(True)
    assert svc.refresh_status()['status'] == 'done', svc.refresh_status()
    return svc.audit()


def run_sync(svc):
    svc._stop.clear()
    svc._run_state = {'status': 'running'}
    svc._run_loop()


def cache_rows(env):
    return json.loads((env['cache_dir'] / 'activities.json').read_text())['activities']


# ---------------------------------------------------------------- refresh / audit
def test_refresh_builds_audit_with_device_labels(env):
    fake = FakeGarmin([garmin_raw(1, 0), garmin_raw(2, 1, device=None)])
    svc = env['make'](fake)
    audit = refresh(svc)
    assert audit['counts']['groups'] == 1
    devices = {m['id']: m['device'] for m in audit['groups'][0]['members']}
    assert devices == {1: 'Edge 530', 2: 'TCX upload'}     # metadata fallback for no device id


# ---------------------------------------------------------------- runner
def test_approve_and_run_group_delete_with_rename(env):
    fake = FakeGarmin([garmin_raw(1, 0), garmin_raw(2, 1)])
    svc = env['make'](fake, [strava_row(100, 0, name='Coffee loop', kudos=2)])
    audit = refresh(svc)
    g = audit['groups'][0]
    svc.set_decision(g['id'], {'state': 'approved'})
    run_sync(svc)
    r = svc.results()[g['id']]
    assert r['state'] == 'done', r
    assert set(fake.acts) == {g['keeper_id']}
    assert fake.acts[g['keeper_id']]['activityName'] == 'Coffee loop'
    assert svc.undo_entries()[0]['old_name'] == 'Cycling'


def test_crash_mid_batch_resumes_without_double_apply(env):
    acts = [garmin_raw(i, i * 1440) for i in (1, 3, 5)] + [garmin_raw(i + 1, i * 1440 + 1) for i in (1, 3, 5)]
    fake = FakeGarmin(acts)
    svc = env['make'](fake)
    audit = refresh(svc)
    assert len(audit['groups']) == 3
    for g in audit['groups']:
        svc.set_decision(g['id'], {'state': 'approved'})
    # Second delete actually happens on Garmin, then the process "dies" before
    # the result is recorded.
    original = fake.delete_activity
    count = {'n': 0}

    def dying_delete(aid):
        original(aid)
        count['n'] += 1
        if count['n'] == 2:
            raise Crash()
    fake.delete_activity = dying_delete
    with pytest.raises(Crash):
        svc._process(fake, *svc.queue()[0])
        svc._process(fake, *svc.queue()[1])
    # A kill leaves the runner marked running on disk.
    (env['tmp'] / 'cleanup' / RUNNER_FILE).write_text(json.dumps({'status': 'running'}))
    fake.delete_activity = original

    svc2 = env['restart'](fake)            # initialize() resumes the batch
    svc2._run_thread.join(timeout=10)
    assert all(svc2.results()[g['id']]['state'] == 'done' for g in audit['groups'])
    deletes = [aid for op, aid in fake.calls if op == 'delete']
    assert len(deletes) == len(set(deletes)) == 3          # nothing deleted twice
    assert len(fake.acts) == 3                              # one keeper per group


def test_429_pauses_and_resumes(env):
    fake = FakeGarmin([garmin_raw(1, 0, name='Cycling')])
    svc = env['make'](fake, [strava_row(100, 0, name='Coffee loop')])
    audit = refresh(svc)
    item = audit['renames'][0]
    svc.set_decision(item['id'], {'state': 'approved'})
    fake.fail_next['rename'] = [GarminHTTPError(429, 'Too Many Requests')]
    t0 = env['clock'].t
    run_sync(svc)
    assert svc.results()[item['id']]['state'] == 'done'
    assert fake.acts[1]['activityName'] == 'Coffee loop'
    assert env['clock'].t - t0 >= 15 * 60                   # backed off for minutes


def test_name_too_large_is_skipped_and_reported(env):
    fake = FakeGarmin([garmin_raw(1, 0, name='Cycling')])
    svc = env['make'](fake, [strava_row(100, 0, name='Coffee loop')])
    item = refresh(svc)['renames'][0]
    svc.set_decision(item['id'], {'state': 'approved'})
    fake.fail_next['rename'] = [GarminHTTPError(400, 'bad', '{"code":"NAME_TOO_LARGE"}')]
    run_sync(svc)
    r = svc.results()[item['id']]
    assert r['state'] == 'failed' and 'NAME_TOO_LARGE' in r['note']
    with pytest.raises(ValueError):
        svc.set_decision(item['id'], {'state': 'approved', 'name': 'x' * 251})


def test_every_rename_can_be_reverted(env):
    fake = FakeGarmin([garmin_raw(1, 0), garmin_raw(2, 1440)])
    svc = env['make'](fake, [strava_row(100, 0, name='Coffee loop'), strava_row(200, 1440, name='Hill repeats')])
    audit = refresh(svc)
    assert svc.bulk_approve_renames() == 2
    run_sync(svc)
    assert {a['activityName'] for a in fake.acts.values()} == {'Coffee loop', 'Hill repeats'}
    assert svc.revert_renames() == 2
    run_sync(svc)
    assert {a['activityName'] for a in fake.acts.values()} == {'Cycling'}


def test_hold_rule_and_approve_anyway(env):
    fake = FakeGarmin([garmin_raw(1, 0, name='Cycling'), garmin_raw(2, 1, name='Coffee loop')])
    svc = env['make'](fake)
    g = refresh(svc)['groups'][0]
    # Keep the default-named copy and delete the typed one, without moving the name.
    svc.set_decision(g['id'], {'state': 'approved', 'keep': 1, 'delete_ids': [2], 'rename': None})
    run_sync(svc)
    r = svc.results()[g['id']]
    assert r['state'] == 'held' and 'typed name' in r['note']
    assert set(fake.acts) == {1, 2}
    svc.set_decision(g['id'], {'state': 'approved', 'keep': 1, 'delete_ids': [2], 'rename': None, 'confirm': True})
    run_sync(svc)
    assert svc.results()[g['id']]['state'] == 'done' and set(fake.acts) == {1}


def test_keeper_gone_before_delete_holds(env):
    fake = FakeGarmin([garmin_raw(1, 0), garmin_raw(2, 1)])
    svc = env['make'](fake)
    g = refresh(svc)['groups'][0]
    svc.set_decision(g['id'], {'state': 'approved'})
    del fake.acts[g['keeper_id']]                 # deleted on Garmin by hand meanwhile
    run_sync(svc)
    assert svc.results()[g['id']]['state'] == 'held'
    assert [op for op, _ in fake.calls if op == 'delete'] == []


# ---------------------------------------------------------------- reconcile
def test_reconcile_rekeys_only_cached_copy_and_regroups(env):
    # Cached Garmin copy 2 is deleted; the keeper 1 isn't in the cache, so the
    # row is re-keyed to 1 rather than dropped.
    fake = FakeGarmin([garmin_raw(1, 0, name='Coffee loop'), garmin_raw(2, 1)])
    cached = {'id': 2, 'name': 'Cycling', 'type': 'Ride', 'start_date_local': '2026-06-01 07:01:00',
              'distance': 30000.0, 'moving_time': 3600, 'elapsed_time': 3600, 'source': 'garmin'}
    svc = env['make'](fake, [cached])
    g = refresh(svc)['groups'][0]
    assert g['keeper_id'] == 1
    svc.set_decision(g['id'], {'state': 'approved'})
    run_sync(svc)                                   # after_batch() reconciles
    rows = cache_rows(env)
    assert [(r['id'], r['name']) for r in rows] == [(1, 'Coffee loop')]
    assert env['regroups'] == ['data cleanup']
    assert list(env['cache_dir'].glob('activities.pre-cleanup-*.json'))


def test_strava_mark_removes_copy_when_keeper_cached(env):
    fake = FakeGarmin([])
    svc = env['make'](fake, [strava_row(100, 0, kudos=3), strava_row(101, 1, name='Coffee loop')])
    g = refresh(svc)['groups'][0]
    assert g['platform'] == 'strava' and g['keeper_id'] == 100
    svc.set_decision(g['id'], {'state': 'strava_renamed', 'id': 100, 'name': 'Coffee loop', 'delete_ids': [101]})
    report = svc.after_batch()
    rows = cache_rows(env)
    assert [(r['id'], r['name']) for r in rows] == [(100, 'Coffee loop')]
    assert report['removed'] == [101] and report['renamed'] == [100]


def test_garmin_gone_upstream_dropped_only_when_represented(env):
    fake = FakeGarmin([garmin_raw(9, 600)])           # history no longer has 7 or 8
    represented = {'id': 7, 'name': 'Cycling', 'type': 'Ride', 'start_date_local': '2026-06-01 07:00:30',
                   'distance': 30000.0, 'moving_time': 3600, 'elapsed_time': 3600, 'source': 'garmin'}
    orphan = {'id': 8, 'name': 'Cycling', 'type': 'Ride', 'start_date_local': '2026-06-01 12:00:00',
              'distance': 20000.0, 'moving_time': 3000, 'elapsed_time': 3000, 'source': 'garmin'}
    svc = env['make'](fake, [strava_row(100, 0), represented, orphan])
    refresh(svc)
    report = svc.after_batch()
    ids = {r['id'] for r in cache_rows(env)}
    assert 7 not in ids and 8 in ids and 100 in ids
    assert report['kept_unverified'] == [8]


def test_decision_validation(env):
    fake = FakeGarmin([garmin_raw(1, 0), garmin_raw(2, 1)])
    svc = env['make'](fake)
    g = refresh(svc)['groups'][0]
    with pytest.raises(ValueError):
        svc.set_decision('nope', {'state': 'approved'})
    with pytest.raises(ValueError):
        svc.set_decision(g['id'], {'state': 'strava_deleted'})       # garmin item
    with pytest.raises(ValueError):
        svc.set_decision(g['id'], {'state': 'approved', 'keep': 999})
    svc.set_decision(g['id'], {'state': 'skip'})
    assert svc.findings()['groups'][0]['status'] == 'skip'
    svc.set_decision(g['id'], {'state': 'clear'})
    assert svc.findings()['groups'][0]['status'] == 'open'


def test_bulk_preview_matches_what_bulk_approve_adds(env):
    # An import-style title with a 90 s start gap fails the checks: not offered.
    fake = FakeGarmin([garmin_raw(1, 0), garmin_raw(2, 1440), garmin_raw(3, 2880)])
    svc = env['make'](fake, [strava_row(100, 0, name='02/21/2013 Springfield, IL'),
                             strava_row(200, 1440 + 1.5, name='03/01/2013 Springfield, IL'),
                             strava_row(300, 2880, name='Coffee loop')])
    refresh(svc)
    p = svc.bulk_renames_preview()
    assert (p['high_confidence'], p['import_titles'], p['other']) == (1, 1, 1)
    assert svc.bulk_approve_renames(include_import_titles=True) == p['high_confidence'] + p['import_titles']
