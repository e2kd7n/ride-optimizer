"""Activity data model fixes (#679): Garmin start_date in UTC, sorting across
sources, (source, id) cache identity, and API edge cases that returned 500."""

import json
from datetime import datetime
from unittest.mock import MagicMock, Mock

import pytest

from app.api import stats_bp
from src.data_fetcher import Activity, StravaDataFetcher, local_start_sort_key

_YEAR = datetime.now().year


def _garmin_raw(aid=999, local='2026-07-01 18:00:00', gmt='2026-07-01 23:00:00'):
    raw = {
        'activityId': aid, 'activityName': 'Evening Ride',
        'activityType': {'typeKey': 'road_biking'},
        'startTimeLocal': local, 'distance': 20000.0, 'movingDuration': 3600,
        'duration': 3700, 'elevationGain': 150.0,
    }
    if gmt is not None:
        raw['startTimeGMT'] = gmt
    return raw


class TestGarminStartDate:
    def test_start_date_is_utc_iso(self):
        a = Activity.from_garmin_activity(_garmin_raw())
        assert a.start_date == '2026-07-01T23:00:00Z'
        assert a.start_date_local == '2026-07-01 18:00:00'

    def test_falls_back_to_local_without_gmt(self):
        a = Activity.from_garmin_activity(_garmin_raw(gmt=None))
        assert a.start_date == '2026-07-01 18:00:00'


class TestLocalStartSortKey:
    def test_mixed_sources_sort_by_local_start(self):
        strava_late = Activity(id=1, name='s', type='Ride', start_date='2026-07-02T03:30:00Z',
                               start_date_local='2026-07-01T22:30:00Z')
        garmin_mid = Activity(id=2, name='g', type='Ride', start_date='2026-07-01 18:00:00',
                              start_date_local='2026-07-01 18:00:00', source='garmin')
        strava_early = Activity(id=3, name='s', type='Ride', start_date='2026-07-01T13:00:00Z',
                                start_date_local='2026-07-01T08:00:00Z')
        ordered = sorted([garmin_mid, strava_early, strava_late], key=local_start_sort_key)
        assert [a.id for a in ordered] == [3, 2, 1]
        assert local_start_sort_key(garmin_mid) == '2026-07-01T18:00:00'
        assert local_start_sort_key(Activity(id=4, name='x', type='Ride')) == ''


class TestCacheIdentity:
    @pytest.fixture
    def fetcher(self, tmp_path):
        config = Mock()
        config.get.side_effect = lambda key, default=None: default
        f = StravaDataFetcher(Mock(), config, use_test_cache=False)
        f.cache_path = tmp_path / 'activities.json'
        return f

    def test_garmin_id_collision_does_not_replace_strava_ride(self, fetcher):
        strava = Activity(id=17000000001, name='Strava ride', type='Ride', distance=40000.0,
                          moving_time=5400, start_date='2026-06-01T12:00:00Z',
                          start_date_local='2026-06-01T07:00:00Z', source='strava')
        garmin = Activity(id=17000000001, name='Garmin walk', type='Walk', distance=3000.0,
                          moving_time=1800, start_date='2026-08-01T12:00:00Z',
                          start_date_local='2026-08-01 07:00:00', source='garmin')
        fetcher.cache_activities([strava], merge=True)
        stats = fetcher.cache_activities([garmin], merge=True)
        assert stats['new'] == 1 and stats['updated'] == 0
        names = {a['name'] for a in json.loads(fetcher.cache_path.read_text())['activities']}
        assert names == {'Strava ride', 'Garmin walk'}

    def test_same_source_same_id_still_updates(self, fetcher):
        a = Activity(id=5, name='Old', type='Ride', distance=1000.0, source='garmin',
                     start_date_local='2026-01-01 08:00:00')
        b = Activity(id=5, name='New', type='Ride', distance=1000.0, source='garmin',
                     start_date_local='2026-01-01 08:00:00')
        fetcher.cache_activities([a], merge=True)
        assert fetcher.cache_activities([b], merge=True)['updated'] == 1

    def test_merged_cache_sorted_by_local_start(self, fetcher):
        acts = [
            Activity(id=1, name='a', type='Ride', start_date='2026-07-01T13:00:00Z',
                     start_date_local='2026-07-01T08:00:00Z'),
            Activity(id=2, name='b', type='Ride', start_date='2026-07-01 18:00:00',
                     start_date_local='2026-07-01 18:00:00', source='garmin'),
        ]
        fetcher.cache_activities(acts, merge=True)
        ids = [a['id'] for a in json.loads(fetcher.cache_path.read_text())['activities']]
        assert ids == [2, 1]   # newest first


@pytest.fixture
def none_metrics_cache(client, monkeypatch):
    from launch import app
    import app.api.activity_cache as activity_cache
    day = f'{_YEAR}-01-02T10:00:00Z'
    acts = [
        Activity(id=1, name='Strength', type='WeightTraining', sport_type='WeightTraining',
                 start_date=day, start_date_local=day, distance=None, moving_time=1800,
                 total_elevation_gain=None, average_speed=None, source='garmin'),
        Activity(id=2, name='Ride', type='Ride', sport_type='Ride', start_date=day,
                 start_date_local=day, distance=10000.0, moving_time=1800,
                 total_elevation_gain=10.0, average_speed=5.0),
    ]
    monkeypatch.setattr(stats_bp, '_load_activities_for_stats', lambda: acts)
    monkeypatch.setattr(activity_cache, 'load_cached_activities', lambda: acts)
    analysis = MagicMock()
    analysis.cache_fetcher.load_cached_gear.return_value = None
    monkeypatch.setattr(app.container, '_initialised', True)
    monkeypatch.setattr(app.container, 'analysis_service', analysis)
    return acts


@pytest.mark.unit
class TestApiEdgeCases:
    @pytest.mark.parametrize('sort', ['date_desc', 'distance_desc', 'speed_desc', 'elevation_desc'])
    def test_activities_with_none_metrics(self, client, none_metrics_cache, sort):
        r = client.get(f'/api/activities?period=all_time&sort={sort}')
        assert r.status_code == 200
        rows = r.get_json()['data']['activities']
        assert len(rows) == 2
        none_row = next(row for row in rows if row['id'] == 1)
        assert none_row['distance_mi'] == 0

    def test_negative_limit_clamped(self, client, none_metrics_cache):
        r = client.get('/api/activities?period=all_time&limit=-5')
        assert r.status_code == 200
        assert r.get_json()['data']['limit'] == 1

    @pytest.mark.parametrize('year', ['0', '-1', '10000'])
    def test_calendar_rejects_out_of_range_year(self, client, none_metrics_cache, year):
        assert client.get(f'/api/stats/calendar?year={year}&month=1').status_code == 400
