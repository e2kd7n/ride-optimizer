"""Tests for Personal Records activity links in app/api/stats_bp.py.

Records link out to the activity on whichever service it was imported from,
since there's no in-app activity detail page.
"""

import pytest

from app.api.stats_bp import _activity_url, _compute_records


class _FakeActivity:
    def __init__(self, id, source=None, distance=10000.0, kilojoules=None):
        self.id = id
        self.name = f'Ride {id}'
        self.source = source
        self.start_date = '2026-07-01T10:00:00Z'
        self.start_date_local = '2026-07-01T10:00:00Z'
        self.distance = distance
        self.average_speed = 6.0
        self.total_elevation_gain = 100.0
        self.moving_time = 3600
        self.kilojoules = kilojoules


@pytest.mark.unit
class TestActivityUrl:
    def test_strava_activity_links_to_strava(self):
        assert _activity_url(_FakeActivity(123, source='strava')) == 'https://www.strava.com/activities/123'

    def test_garmin_activity_links_to_garmin_connect(self):
        assert _activity_url(_FakeActivity(456, source='garmin')) == 'https://connect.garmin.com/modern/activity/456'

    def test_legacy_activity_without_source_links_to_strava(self):
        assert _activity_url(_FakeActivity(789)) == 'https://www.strava.com/activities/789'


@pytest.mark.unit
class TestComputeRecordsLinks:
    def test_each_record_carries_url_and_source(self):
        acts = [
            _FakeActivity(1, source='strava', distance=5000.0),
            _FakeActivity(2, source='garmin', distance=90000.0, kilojoules=2000.0),
        ]
        records = _compute_records(acts)

        assert records['longest_ride']['url'] == 'https://connect.garmin.com/modern/activity/2'
        assert records['longest_ride']['source'] == 'garmin'
        assert records['most_kilojoules']['url'] == 'https://connect.garmin.com/modern/activity/2'
        for rec in records.values():
            assert rec['url'].endswith(f"/{rec['id']}")

    def test_missing_source_reported_as_strava(self):
        records = _compute_records([_FakeActivity(7)])
        assert records['longest_ride']['source'] == 'strava'


def _speed_act(id, mph, sport='Ride', moving_time=3600):
    a = _FakeActivity(id)
    a.sport_type = a.type = sport
    a.average_speed = mph * 0.44704
    a.moving_time = moving_time
    return a


@pytest.mark.unit
class TestFastestRecordPlausibility:
    """#624: the Fastest record skips GPS glitches, short manual entries and non-rides."""

    def test_glitches_and_non_rides_do_not_win(self):
        acts = [
            _speed_act(1, 18.0),
            _speed_act(2, 22.5, sport='GravelRide'),
            _speed_act(3, 1800.0),                      # GPS glitch
            _speed_act(4, 30.0, sport='Swim'),          # non-ride
            _speed_act(5, 360.0, moving_time=60),       # 6 mi in 60 s manual entry
            _speed_act(6, 40.0, moving_time=90),        # under two minutes
        ]
        assert _compute_records(acts)['fastest_speed']['id'] == 2

    def test_only_glitches_means_no_fastest_record(self):
        records = _compute_records([_speed_act(1, 1800.0)])
        assert 'fastest_speed' not in records
        assert records['longest_ride']['id'] == 1

    def test_non_cycling_pool_still_gets_a_plausible_record(self):
        acts = [_speed_act(1, 7.0, sport='Run'), _speed_act(2, 95.0, sport='Run')]
        assert _compute_records(acts)['fastest_speed']['id'] == 1

    def test_missing_moving_time_is_tolerated(self):
        a = _speed_act(1, 20.0)
        a.moving_time = None
        assert _compute_records([a, _speed_act(2, 1800.0)])['fastest_speed']['id'] == 1


@pytest.mark.unit
def test_summary_avg_speed_ignores_glitches():
    from app.api.stats_bp import _compute_summary
    acts = [_speed_act(1, 15.0), _speed_act(2, 17.0), _speed_act(3, 1800.0)]
    for a in acts:
        a.kudos_count = 0
        a.average_heartrate = None
    summary = _compute_summary(acts)
    assert summary['avg_speed_mph'] == pytest.approx(16.0, abs=0.1)
    assert summary['total_rides'] == 3
