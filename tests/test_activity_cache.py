"""One parsed copy of activities.json in the worker (#655): single-flight
loads, header-only age/count reads, and every reader on the shared copy."""

import json
import threading
import time
from unittest.mock import Mock

import pytest

import app.api.activity_cache as activity_cache
from src.coverage_tracker import CoverageTracker
from src.data_fetcher import Activity, read_cache_header


def _write_cache(path, activities, timestamp='2026-12-01T10:00:00'):
    path.write_text(json.dumps({'timestamp': timestamp, 'count': len(activities),
                                'activities': activities}), encoding='utf-8')


def _ride(i, polyline='_p~iF~ps|U_ulLnnqC'):
    return {'id': i, 'name': f'r{i}', 'type': 'Ride', 'polyline': polyline,
            'start_date_local': f'2026-07-{i % 28 + 1:02d}T08:00:00Z'}


@pytest.fixture
def cache_file(tmp_path, monkeypatch):
    path = tmp_path / 'activities.json'
    monkeypatch.setattr(activity_cache, '_CACHE_PATH', path)
    monkeypatch.setattr(activity_cache, '_memo', {'stamp': None, 'activities': []})
    return path


class TestSingleFlight:
    def test_concurrent_misses_parse_once(self, cache_file, monkeypatch):
        _write_cache(cache_file, [_ride(i) for i in range(50)])
        parses = []
        real = activity_cache.json.load

        def slow_load(f):
            parses.append(1)
            time.sleep(0.2)          # every thread arrives while this parse runs
            return real(f)

        monkeypatch.setattr(activity_cache.json, 'load', slow_load)
        results = []
        threads = [threading.Thread(target=lambda: results.append(activity_cache.load_cached_activities()))
                   for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        assert len(parses) == 1
        assert len(results) == 4 and all(r is results[0] for r in results)
        assert len(results[0]) == 50

    def test_file_change_reloads(self, cache_file):
        _write_cache(cache_file, [_ride(1)])
        first = activity_cache.load_cached_activities()
        assert activity_cache.load_cached_activities() is first
        _write_cache(cache_file, [_ride(1), _ride(2)])
        second = activity_cache.load_cached_activities()
        assert [a.id for a in second] == [1, 2]

    def test_corrupt_file_parsed_once(self, cache_file, monkeypatch):
        cache_file.write_text('{not json', encoding='utf-8')
        opens = []
        real_open = open
        monkeypatch.setattr('builtins.open', lambda *a, **k: (opens.append(1), real_open(*a, **k))[1])
        assert activity_cache.load_cached_activities() == []
        assert activity_cache.load_cached_activities() == []
        assert len(opens) == 1

    def test_missing_file(self, cache_file):
        assert activity_cache.load_cached_activities() == []


class TestReadCacheHeader:
    def test_reads_header_without_activities(self, tmp_path, monkeypatch):
        path = tmp_path / 'a.json'
        _write_cache(path, [_ride(i) for i in range(3)], timestamp='2026-11-30T09:15:00')
        monkeypatch.setattr(json, 'load', Mock(side_effect=AssertionError('full parse')))
        assert read_cache_header(path) == {'timestamp': '2026-11-30T09:15:00', 'count': 3}

    def test_falls_back_when_header_comes_after_activities(self, tmp_path):
        path = tmp_path / 'a.json'
        path.write_text(json.dumps({'activities': [_ride(1)], 'timestamp': 't', 'count': 1}))
        assert read_cache_header(path) == {'timestamp': 't', 'count': 1}

    def test_legacy_list_and_missing(self, tmp_path):
        path = tmp_path / 'a.json'
        path.write_text(json.dumps([_ride(1), _ride(2)]))
        assert read_cache_header(path) == {'timestamp': None, 'count': 2}
        assert read_cache_header(tmp_path / 'nope.json') is None


def test_activity_has_slots():
    a = Activity(id=1, name='x', type='Ride')
    assert not hasattr(a, '__dict__')
    with pytest.raises(AttributeError):
        a.not_a_field = 1


class TestCoverageTrackerSource:
    def test_uses_shared_activity_objects(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        shared = [Activity.from_dict(_ride(1)), Activity.from_dict(dict(_ride(2), type='Run'))]
        calls = []

        def source():
            calls.append(1)
            return shared

        config = Mock()
        config.get.side_effect = lambda key, default=None: default
        tracker = CoverageTracker(config, activities_source=source)
        rides = tracker._load_activities()
        assert [a.id for a in rides] == [1]
        assert tracker._load_activities() is rides        # same source list: memo hit
        index = tracker._build_or_update_tile_index(14)
        assert index['indexed_activity_ids'] == frozenset({1})
        assert index['tiles']

        shared = [Activity.from_dict(_ride(1)), Activity.from_dict(_ride(3))]  # file changed
        assert [a.id for a in tracker._load_activities()] == [1, 3]


class TestAnalysisServiceSharedActivities:
    @pytest.fixture
    def service(self, monkeypatch):
        from app.services.analysis_service import AnalysisService
        svc = AnalysisService.__new__(AnalysisService)
        svc._activities = None
        svc._activities_count = 0
        svc._route_groups = []
        svc._cache_loaded = True
        shared = [Activity.from_dict(_ride(1))]
        monkeypatch.setattr(activity_cache, 'load_cached_activities', lambda: shared)
        return svc, shared

    def test_get_activities_falls_back_to_shared_copy(self, service):
        svc, shared = service
        assert svc.get_activities() is shared

    def test_status_count_without_own_copy(self, service):
        svc, _ = service
        svc._activities_count = 8123
        svc._long_rides = []
        svc._last_analysis_time = None
        assert svc.get_analysis_status()['activities_count'] == 8123
