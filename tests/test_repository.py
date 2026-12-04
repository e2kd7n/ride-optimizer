"""RideRepository, the app's data layer (#686)."""

import json
import os
import threading
import time
from types import SimpleNamespace

import pytest

from app.repository import RideRepository, find_group_rides, load_analysis_outputs
from src.data_fetcher import Activity


def _route(aid, direction='home_to_work'):
    return {'activity_id': aid, 'direction': direction, 'coordinates': [[41.0, -87.0], [41.1, -87.1]],
            'distance': 10000.0, 'duration': 1800, 'elevation_gain': 10.0,
            'timestamp': '2026-07-01T08:00:00', 'average_speed': 5.5}


def _write_outputs(data_dir, *, groups=1, last='2026-12-01T03:00:00', count=42):
    (data_dir / 'analysis_status.json').write_text(json.dumps(
        {'last_analysis': last, 'activities_count': count}))
    (data_dir / 'route_groups.json').write_text(json.dumps({
        'route_groups': [{'id': f'htw_{i}', 'direction': 'home_to_work', 'routes': [_route(i)],
                          'representative_route': _route(i), 'frequency': 3, 'name': f'G{i}'}
                         for i in range(groups)],
        'home_location': {'lat': 41.0, 'lon': -87.0, 'name': 'Home'},
        'work_location': {'lat': 41.1, 'lon': -87.1, 'name': 'Work'},
    }))
    (data_dir / 'long_rides.json').write_text(json.dumps({'long_rides': []}))


def _bump(path):
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))


@pytest.fixture
def repo(tmp_path):
    _write_outputs(tmp_path)
    return RideRepository(str(tmp_path))


class TestAnalysisOutputs:
    def test_reads_groups_locations_and_status(self, repo):
        groups = repo.get_route_groups()
        assert [g.id for g in groups] == ['htw_0']
        home, work = repo.get_locations()
        assert (home.name, work.name) == ('Home', 'Work')
        status = repo.get_analysis_status()
        assert status['has_data'] is True and status['activities_count'] == 42
        assert status['route_groups_count'] == 1 and status['long_rides_count'] == 0

    def test_served_from_memory_until_a_file_changes(self, repo, tmp_path):
        first = repo.get_route_groups()
        assert repo.get_route_groups() is first
        v1 = repo.version()
        _write_outputs(tmp_path, groups=2)
        _bump(tmp_path / 'route_groups.json')
        assert len(repo.get_route_groups()) == 2
        assert repo.version() != v1

    def test_concurrent_reloads_parse_once(self, repo, monkeypatch):
        import app.repository as repository_mod
        calls = []
        real = repository_mod.load_analysis_outputs

        def slow(storage, **kw):
            calls.append(1)
            time.sleep(0.2)
            return real(storage, **kw)

        monkeypatch.setattr(repository_mod, 'load_analysis_outputs', slow)
        threads = [threading.Thread(target=repo.get_route_groups) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        assert len(calls) == 1

    def test_unreadable_outputs_give_empty_data_once(self, tmp_path, monkeypatch):
        import app.repository as repository_mod
        (tmp_path / 'route_groups.json').write_text('{}')
        calls = []

        def broken(storage, **kw):
            calls.append(1)
            raise OSError('disk error')

        monkeypatch.setattr(repository_mod, 'load_analysis_outputs', broken)
        repo = RideRepository(str(tmp_path))
        assert repo.get_route_groups() == [] and repo.get_route_groups() == []
        assert repo.get_analysis_status()['has_data'] is False
        assert len(calls) == 1

    def test_missing_files(self, tmp_path):
        repo = RideRepository(str(tmp_path))
        assert repo.get_route_groups() == [] and repo.get_locations() == (None, None)

    def test_old_format_kept_as_dicts(self, tmp_path):
        (tmp_path / 'route_groups.json').write_text(json.dumps({'route_groups': [{'id': 'x'}]}))
        from src.json_storage import JSONStorage
        assert load_analysis_outputs(JSONStorage(str(tmp_path))).route_groups == [{'id': 'x'}]


class TestFindGroupRides:
    def _ride(self, aid, name, local, utc):
        return Activity(id=aid, name=name, type='Ride', start_date=utc, start_date_local=local,
                        moving_time=3600, distance=30000.0)

    def test_groups_by_name_on_the_local_weekday(self):
        rides = [
            # Monday 18:30 in Chicago is Tuesday in UTC.
            self._ride(1, 'Monday Night Worlds #12', '2026-11-30T18:30:00Z', '2026-12-01T00:30:00Z'),
            self._ride(2, 'Monday Night Worlds #11', '2026-11-23T18:30:00Z', '2026-11-24T00:30:00Z'),
            self._ride(3, 'Morning Ride', '2026-11-30T07:00:00Z', '2026-11-30T13:00:00Z'),
            self._ride(4, 'Tuesday Hills', '2026-12-01T18:00:00Z', '2026-12-02T00:00:00Z'),
        ]
        out = find_group_rides(rides, target_weekday=0)
        assert [(r['normalized_name'], r['frequency']) for r in out] == [('monday night worlds', 2)]
        assert out[0]['latest_activity_id'] == 1

    def test_repository_reads_shared_activities(self, repo, monkeypatch):
        import app.api.activity_cache as activity_cache
        acts = [self._ride(1, 'Club Ride', '2026-11-30T09:00:00Z', '2026-11-30T15:00:00Z')]
        monkeypatch.setattr(activity_cache, 'load_cached_activities', lambda: acts)
        assert repo.get_activities() is acts
        assert repo.find_group_rides_for_day(0)[0]['name'] == 'Club Ride'


class TestContainerWiring:
    def test_route_library_and_commute_read_the_repository(self, monkeypatch):
        from app.container import ServiceContainer
        from app.services.route_library_service import RouteLibraryService

        container = ServiceContainer()
        groups = [SimpleNamespace(id='g')]
        container.repository = SimpleNamespace(get_route_groups=lambda: groups,
                                               get_long_rides=lambda: [])
        container._init_route_library()
        lib = container.route_library_service
        assert isinstance(lib, RouteLibraryService)
        lib._load_from_cache()
        assert lib._route_groups is groups

    def test_cache_fetcher_never_has_a_strava_client(self, repo):
        assert repo.cache_fetcher.client is None
