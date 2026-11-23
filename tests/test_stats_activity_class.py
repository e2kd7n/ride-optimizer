"""Reports-page activity filter: ?activity_class= on /api/stats, /api/stats/calendar
and /api/activities.

Without it the Reports cards counted walks, golf and weight training as "Rides"
(614 "rides" vs 372 actual rides this year), so they disagreed with the ride chat.
"""

from datetime import datetime
from unittest.mock import MagicMock

import pytest

from app.api import stats_bp
from src.data_fetcher import Activity

_YEAR = datetime.now().year
_DAY = f'{_YEAR}-01-02T10:00:00Z'


def _act(id, sport, distance_m, speed=5.0):
    return Activity(id=id, name=f'{sport} {id}', type=sport, sport_type=sport,
                    start_date=_DAY, start_date_local=_DAY, distance=distance_m,
                    moving_time=3600, total_elevation_gain=10.0, average_speed=speed)


ACTS = [
    _act(1, 'Ride', 40000.0),
    _act(2, 'GravelRide', 30000.0),
    _act(3, 'VirtualRide', 20000.0),
    _act(4, 'Walk', 5000.0),
    _act(5, 'Run', 10000.0, speed=3.0),
    # Fastest "activity" overall: must not take the cycling speed record.
    _act(6, 'Kayaking', 100000.0, speed=50.0),
]


@pytest.fixture
def cache(client, monkeypatch):
    from launch import app
    import app.api.activity_cache as activity_cache
    monkeypatch.setattr(stats_bp, '_load_activities_for_stats', lambda: ACTS)
    monkeypatch.setattr(activity_cache, 'load_cached_activities', lambda: ACTS)
    analysis = MagicMock()
    analysis.cache_fetcher.load_cached_gear.return_value = None
    monkeypatch.setattr(app.container, '_initialised', True)
    monkeypatch.setattr(app.container, 'analysis_service', analysis)
    return ACTS


def _stats(client, cls=None):
    url = '/api/stats?period=this_year' + (f'&activity_class={cls}' if cls else '')
    return client.get(url).get_json()['data']


@pytest.mark.unit
class TestStatsActivityClass:
    def test_default_counts_everything(self, client, cache):
        data = _stats(client)
        assert data['activity_class'] == 'all'
        assert data['summary']['total_rides'] == 6

    def test_cycling_counts_only_bike_types(self, client, cache):
        data = _stats(client, 'cycling')
        assert data['summary']['total_rides'] == 3
        assert {t['sport_type'] for t in data['by_type']} == {'Ride', 'GravelRide', 'VirtualRide'}
        assert sum(m['total_rides'] for m in data['by_month']) == 3
        assert data['total_activities_in_cache'] == 6

    @pytest.mark.parametrize('cls,expected', [('running', {'Run'}), ('other', {'Walk', 'Kayaking'})])
    def test_other_classes(self, client, cache, cls, expected):
        assert {t['sport_type'] for t in _stats(client, cls)['by_type']} == expected

    def test_unknown_class_falls_back_to_all(self, client, cache):
        assert _stats(client, 'bogus')['summary']['total_rides'] == 6

    @pytest.mark.parametrize('cls', ['all', 'cycling'])
    def test_records_stay_cycling_only(self, client, cache, cls):
        records = _stats(client, cls)['records']
        assert records['fastest_speed']['id'] != 6
        assert records['longest_ride']['id'] == 1

    def test_running_records_rank_runs(self, client, cache):
        assert _stats(client, 'running')['records']['longest_ride']['id'] == 5


@pytest.mark.unit
class TestCalendarActivityClass:
    def test_calendar_filters_but_cache_range_does_not(self, client, cache):
        data = client.get(f'/api/stats/calendar?year={_YEAR}&month=1&activity_class=running').get_json()['data']
        assert data['month_summary']['total_rides'] == 1
        assert data['cache_earliest_date'] == f'{_YEAR}-01-02'


@pytest.mark.unit
class TestActivitiesActivityClass:
    def test_activity_list_filters_by_class(self, client, cache):
        data = client.get('/api/activities?period=this_year&activity_class=cycling').get_json()['data']
        assert data['total'] == 3

    def test_sport_type_narrows_within_class(self, client, cache):
        url = '/api/activities?period=this_year&activity_class=cycling&sport_type=GravelRide'
        assert client.get(url).get_json()['data']['total'] == 1

    def test_default_lists_everything(self, client, cache):
        assert client.get('/api/activities?period=this_year').get_json()['data']['total'] == 6
