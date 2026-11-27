"""Tests for src/duplicate_audit.py (#629)."""

from datetime import datetime, timedelta

import pytest

from src.duplicate_audit import (
    AuditActivity, classify_name, contained_fraction, from_garmin_record,
    from_strava_cache, hold_reason_for_fragment, hold_reason_for_group,
    hold_reason_for_rename, is_duplicate, run_audit, sanitize_durations,
)

T0 = datetime(2026, 6, 1, 7, 0, 0)


def act(platform, id, start_min=0, dur_min=60, dist_km=30.0, name='Morning Ride', sport='Ride',
        moving_min=None, kudos=0, achievements=0, device=''):
    return AuditActivity(
        platform=platform, id=id, name=name, sport=sport,
        start=T0 + timedelta(minutes=start_min), elapsed_s=dur_min * 60,
        moving_s=(moving_min if moving_min is not None else dur_min) * 60,
        distance_m=dist_km * 1000, kudos=kudos, achievements=achievements, device=device)


def G(*a, **k):
    return act('garmin', *a, **k)


def S(*a, **k):
    return act('strava', *a, **k)


# ---------------------------------------------------------------- names
@pytest.mark.parametrize('name,kind', [
    ('', 'default'), ('?', 'default'), ('Untitled', 'default'),
    ('Morning Ride', 'default'), ('Lunch Virtual Ride', 'default'), ('Night Run', 'default'),
    ('Springfield Road Cycling', 'default'), ('Cycling', 'default'), ('Indoor Cycling', 'default'),
    ('Springfield - Gravel Cycling', 'default'),
    ('02/21/2013 Springfield, IL', 'import'),
    ('Zwift - Watopia Figure 8', 'app'), ('TrainerRoad: Baxter', 'app'),
    ('Coffee loop with Sam', 'user'), ('Epic Saturday Ride', 'user'),
])
def test_classify_name(name, kind):
    assert classify_name(name) == kind


# ---------------------------------------------------------------- durations
def test_sanitize_corrupt_elapsed_uses_moving():
    assert sanitize_durations(1_000_000, 3600) == (3600, 3600)


def test_sanitize_corrupt_moving_uses_elapsed():
    assert sanitize_durations(3600, 1_000_000) == (3600, 3600)


def test_sanitize_caps_at_two_days():
    e, m = sanitize_durations(500_000, 400_000)
    assert e == m == 2 * 24 * 3600


def test_corrupt_duration_does_not_chain_unrelated_rides():
    # Elapsed ~11.5 days would overlap every ride below; after cleaning it is 1 h.
    corrupt = AuditActivity('garmin', 1, 'Morning Ride', 'Ride', T0, 1_000_000, 3600, 30000)
    rides = [G(10 + i, start_min=24 * 60 * (i + 1)) for i in range(5)]
    out = run_audit([], [corrupt] + rides)
    assert out['groups'] == []
    assert out['fragments'] == []


# ---------------------------------------------------------------- matching
def test_duplicate_by_overlap_and_by_start():
    assert is_duplicate(G(1), G(2, start_min=5, dur_min=58))           # overlap ≥80%
    assert is_duplicate(G(1, dur_min=60), G(2, start_min=1, dur_min=50))  # start ≤120s, dur ≤25%
    assert not is_duplicate(G(1), G(2, start_min=30))                  # 50% overlap


def test_walk_inside_ride_is_not_a_duplicate_or_fragment():
    ride = G(1, dur_min=120, dist_km=60)
    walk = G(2, start_min=30, dur_min=20, dist_km=1.5, sport='Walk', name='Walking')
    out = run_audit([], [ride, walk])
    assert out['groups'] == [] and out['fragments'] == []


def test_three_copy_group_single_keeper():
    acts = [G(1, name='Cycling'), G(2, start_min=1, name='Coffee loop'), G(3, start_min=2, name='Cycling')]
    out = run_audit([], acts)
    assert len(out['groups']) == 1
    g = out['groups'][0]
    assert g['keeper_id'] == 2                       # typed name wins
    assert sorted(g['delete_ids']) == [1, 3]
    assert g['id'] == 'g-garmin-1_2_3'


def test_no_transitive_chaining():
    # A~B and B~C (each 81% overlap) but A and C barely overlap: B anchors
    # one group; the other stays separate.
    a = G(1, start_min=0, dur_min=100)
    b = G(2, start_min=19, dur_min=100)
    c = G(3, start_min=38, dur_min=100)
    out = run_audit([], [a, b, c])
    for g in out['groups']:
        ids = {m['id'] for m in g['members']}
        assert not {1, 3} <= ids


def test_zwift_and_head_unit_pair_with_different_sport_types():
    zwift = G(1, name='Zwift - London Loop', sport='VirtualRide', device='Zwift')
    head = G(2, start_min=1, name='Indoor Cycling', sport='Ride', device='Edge 530')
    out = run_audit([], [zwift, head])
    assert len(out['groups']) == 1
    g = out['groups'][0]
    assert g['keeper_id'] == 1                       # app name beats default
    assert 'different sports' in g['reasons'] and g['closer_look']


def test_keeper_switched_to_match_strava_twin():
    # Garmin copy 1 has the better (typed) name, but Strava's ride matches copy 2.
    g1 = G(1, name='Coffee loop', dist_km=28.0, moving_min=55)
    g2 = G(2, start_min=0, dist_km=30.0, name='Cycling')
    strava = S(100, dist_km=30.0, name='Coffee loop w/ Sam', kudos=4)
    out = run_audit([strava], [g1, g2])
    grp = next(g for g in out['groups'] if g['platform'] == 'garmin')
    assert grp['keeper_id'] == 2
    assert grp['keeper_switched_to_match_strava'] is True
    assert grp['strava_twin']['id'] == 100
    assert grp['rename'] == {'id': 2, 'name': 'Coffee loop w/ Sam'}


def test_strava_keeper_prefers_kudos():
    out = run_audit([S(1, name='Coffee loop'), S(2, start_min=1, kudos=3)], [])
    assert out['groups'][0]['keeper_id'] == 2
    assert out['groups'][0]['rename'] == {'id': 2, 'name': 'Coffee loop'}


def test_fragment_and_same_ride_on_second_device():
    long_ride = G(1, dur_min=180, dist_km=90)
    frag = G(2, start_min=60, dur_min=30, dist_km=15, device='Speed Sensor 2')
    second_device = G(3, start_min=5, dur_min=170, dist_km=80)   # ≥80% of distance → duplicate
    out = run_audit([], [long_ride, frag])
    assert [f['fragment']['id'] for f in out['fragments']] == [2]
    assert out['fragments'][0]['redundant_sensor'] is True
    assert contained_fraction(frag, long_ride) == 1.0

    out2 = run_audit([], [long_ride, second_device])
    assert len(out2['groups']) == 1 and out2['fragments'] == []


# ---------------------------------------------------------------- name sync
def test_name_sync_high_confidence_and_flags():
    pairs = [
        (S(1, name='Coffee loop'), G(11, name='Cycling')),                                # high
        (S(2, start_min=24 * 60, name='02/21/2013 Springfield, IL'), G(12, start_min=24 * 60, name='Cycling')),
        (S(3, start_min=48 * 60, name='Hill repeats'), G(13, start_min=48 * 60 + 1.5, name='Cycling')),  # 90s
        (S(4, start_min=72 * 60, name='Typed'), G(14, start_min=72 * 60, name='My own Garmin name')),
    ]
    out = run_audit([p[0] for p in pairs], [p[1] for p in pairs])
    by_g = {r['garmin']['id']: r for r in out['renames']}
    assert by_g[11]['high_confidence'] and by_g[11]['new_name'] == 'Coffee loop'
    assert by_g[12]['import_title'] and not by_g[12]['high_confidence']
    assert not by_g[13]['high_confidence'] and not by_g[13]['checks']['start_60s']
    assert 14 not in by_g                            # never overwrite a non-default Garmin name
    assert out['counts']['renames_high_confidence'] == 1


def test_name_sync_requires_one_to_one():
    out = run_audit([S(1, name='Coffee loop')], [G(11, name='Cycling'), G(12, start_min=1, name='Cycling')])
    assert out['renames'] == []


# ---------------------------------------------------------------- adapters
def test_from_strava_cache_skips_garmin_rows_and_parses_z():
    row = {'id': 5, 'name': 'X', 'type': 'Ride', 'start_date_local': '2026-06-01T07:00:00Z',
           'elapsed_time': 3600, 'moving_time': 3500, 'distance': 1000.0, 'kudos_count': 2}
    a = from_strava_cache(row)
    assert a.start == T0 and a.kudos == 2 and a.platform == 'strava'
    assert from_strava_cache({**row, 'source': 'garmin'}) is None


def test_from_garmin_record():
    a = from_garmin_record({'id': 9, 'name': 'Cycling', 'sport': 'Ride', 'start': '2026-06-01 07:00:00',
                            'elapsed_s': 60, 'moving_s': 60, 'distance_m': 10, 'device': 'Edge'})
    assert a.start == T0 and a.device == 'Edge'


# ---------------------------------------------------------------- hold rules
def test_hold_when_deleting_copy_with_typed_name():
    keep, other = G(1, name='Cycling'), G(2, name='Coffee loop')
    by_id = {1: keep, 2: other}
    assert 'typed name' in hold_reason_for_group({'keep': 1, 'delete_ids': [2]}, by_id, None)
    assert hold_reason_for_group({'keep': 1, 'delete_ids': [2], 'rename': {'id': 1, 'name': 'Coffee loop'}},
                                 by_id, None) is None


def test_hold_when_deleting_longer_different_sport():
    keep = G(1, dur_min=60, sport='VirtualRide', name='Zwift - X')
    multi = G(2, dur_min=90, sport='Multisport', name='Multisport')
    assert 'longer' in hold_reason_for_group({'keep': 1, 'delete_ids': [2]}, {1: keep, 2: multi}, None)


def test_hold_when_keeper_breaks_strava_pairing():
    by_id = {1: G(1), 2: G(2)}
    group = {'keeper_id': 2, 'keeper_switched_to_match_strava': True}
    assert 'Strava copy now matches' in hold_reason_for_group({'keep': 1, 'delete_ids': [2]}, by_id, group)


def test_hold_when_keeper_gone():
    assert 'no longer on Garmin' in hold_reason_for_group({'keep': 1, 'delete_ids': [2]}, {}, None)


def test_hold_fragment_with_own_strava_name_and_rename_rules():
    item = {'reasons': ['has its own Strava name'], 'strava_twin': {'name': 'Warmup'}}
    assert 'Warmup' in hold_reason_for_fragment(item)
    assert hold_reason_for_fragment({'reasons': []}) is None
    assert hold_reason_for_rename(G(1, name='Cycling'), 'Coffee') is None
    assert 'not a default' in hold_reason_for_rename(G(1, name='Edited on Garmin'), 'Coffee')
    assert hold_reason_for_rename(None, 'x')
