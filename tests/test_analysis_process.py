"""The full analysis runs in its own process (#657), plus the worker-side
pieces of #690 (recycling hook) and #691 (memory in the health check)."""

import os
import runpy
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.jobs import analysis_process as ap
from src.json_storage import JSONStorage


def _write_state(**state):
    JSONStorage(ap.DATA_DIR).write(ap.STATE_FILE, state)


class FakeService:
    """Stands in for AnalysisService: reports progress, honours stop."""

    def __init__(self, result=None, raises=None, stop_when_asked=False):
        self.result = result or {'status': 'success', 'activities_count': 1234,
                                 'route_groups_count': 7, 'long_rides_count': 2, 'errors': []}
        self.raises = raises
        self.stop_when_asked = stop_when_asked
        self.kwargs = None

    def run_full_analysis(self, **kwargs):
        self.kwargs = kwargs
        kwargs['on_progress'](phase='grouping', routes_done=1, routes_total=2, label='Grouping…')
        if self.raises:
            raise self.raises
        if self.stop_when_asked:
            (Path(ap.DATA_DIR) / ap.STOP_NAME).touch()  # the Stop button
            assert kwargs['stop_check']() is True
            return {'status': 'stopped'}
        return self.result


@pytest.mark.unit
class TestLock:
    def test_one_holder_at_a_time(self):
        first, second = ap.AnalysisLock(), ap.AnalysisLock()
        assert first.acquire()
        try:
            assert ap.is_running()
            assert not second.acquire()
        finally:
            first.release()
        assert not ap.is_running()
        assert second.acquire()
        second.release()

    def test_request_stop_only_while_running(self):
        assert ap.request_stop() is False
        lock = ap.AnalysisLock()
        lock.acquire()
        try:
            assert ap.request_stop() is True
            assert (Path(ap.DATA_DIR) / ap.STOP_NAME).exists()
        finally:
            lock.release()


@pytest.mark.unit
class TestRunAnalysis:
    def test_success_records_done_state_and_releases_the_lock(self):
        service = FakeService()
        state = ap.run_analysis(source='cron', service_factory=lambda: service)

        assert state['status'] == 'done'
        assert state['label'] == 'Done — 1,234 activities'
        assert state['source'] == 'cron'
        assert state['pid'] == os.getpid()
        assert state['finished_at'] is not None
        assert state['routes_total'] == 2  # progress made it into the state
        assert service.kwargs['skip_strava_fetch'] is True
        assert service.kwargs['force_refresh'] is False
        assert ap.read_state() == state
        assert not ap.is_running()

    def test_fetch_new_and_dates_pass_through(self):
        service = FakeService()
        after = datetime(2026, 11, 1)
        ap.run_analysis(fetch_new=True, force_refresh=True, after=after,
                        service_factory=lambda: service)
        assert service.kwargs['skip_strava_fetch'] is False
        assert service.kwargs['force_refresh'] is True
        assert service.kwargs['after'] == after

    def test_returns_none_while_another_run_holds_the_lock(self):
        lock = ap.AnalysisLock()
        lock.acquire()
        try:
            assert ap.run_analysis(service_factory=FakeService) is None
        finally:
            lock.release()

    def test_error_payload_keeps_previous_results(self):
        state = ap.run_analysis(service_factory=lambda: FakeService(
            result={'status': 'error', 'message': 'No cached activities'}))
        assert state['status'] == 'error'
        assert state['label'] == 'Error: No cached activities — previous results kept'

    def test_exception_becomes_an_error_state(self):
        state = ap.run_analysis(service_factory=lambda: FakeService(raises=MemoryError('oom')))
        assert state['status'] == 'error'
        assert state['result'] == {'status': 'error', 'message': 'oom'}
        assert not ap.is_running()

    def test_stop_flag_stops_the_run_and_is_cleared(self):
        state = ap.run_analysis(service_factory=lambda: FakeService(stop_when_asked=True))
        assert state['status'] == 'stopped'
        assert 'previous results kept' in state['label']
        assert not (Path(ap.DATA_DIR) / ap.STOP_NAME).exists()

    def test_progress_writes_are_throttled(self, monkeypatch):
        writes = []
        monkeypatch.setattr(ap.JSONStorage, 'write',
                            lambda self, name, data: writes.append(dict(data)) or True)

        class Chatty(FakeService):
            def run_full_analysis(self, **kwargs):
                for i in range(200):
                    kwargs['on_progress'](phase='grouping', routes_done=i, routes_total=200)
                return self.result

        ap.run_analysis(service_factory=Chatty)
        # initial + phase change + final, not one per route
        assert len(writes) < 10
        assert writes[-1]['status'] == 'done'


@pytest.mark.unit
class TestReadState:
    def test_idle_without_a_state_file(self):
        assert ap.read_state()['status'] == 'idle'

    def test_running_without_a_lock_holder_is_reported_as_died(self):
        _write_state(status='running', started_at=(datetime.now() - timedelta(minutes=5)).isoformat())
        state = ap.read_state()
        assert state['status'] == 'error'
        assert 'stopped unexpectedly' in state['label']

    def test_just_spawned_is_still_running(self):
        _write_state(status='running', started_at=datetime.now().isoformat())
        assert ap.read_state()['status'] == 'running'

    def test_running_with_the_lock_held_is_running(self):
        _write_state(status='running', started_at=(datetime.now() - timedelta(hours=1)).isoformat())
        lock = ap.AnalysisLock()
        lock.acquire()
        try:
            assert ap.read_state()['status'] == 'running'
        finally:
            lock.release()


@pytest.mark.unit
class TestSpawn:
    def test_starts_the_module_and_seeds_a_running_state(self, monkeypatch):
        calls = {}

        class FakePopen:
            pid = 4242

            def __init__(self, args, **kwargs):
                calls['args'], calls['kwargs'] = args, kwargs

            def wait(self):
                return 0

        monkeypatch.setattr(ap.subprocess, 'Popen', FakePopen)
        monkeypatch.setattr(ap, 'LOG_PATH', Path(ap.DATA_DIR) / 'analysis_process.log')

        assert ap.spawn(force_refresh=True, after=datetime(2026, 11, 1), source='web') is True

        args = calls['args']
        assert args[1:3] == ['-m', 'app.jobs.analysis_process']
        assert '--force-refresh' in args and '--fetch-new' not in args
        assert args[args.index('--after') + 1] == '2026-11-01T00:00:00'
        assert args[args.index('--data-dir') + 1] == ap.DATA_DIR
        if os.name == 'posix':
            # The lock is handed to the child, and the child outlives the worker.
            fd = int(args[args.index('--lock-fd') + 1])
            assert calls['kwargs']['pass_fds'] == (fd,)
            assert calls['kwargs']['start_new_session'] is True
        state = ap.read_state()
        assert state['status'] == 'running' and state['source'] == 'web'

    @pytest.mark.skipif(os.name != 'posix', reason='flock handoff via pass_fds is POSIX-only')
    def test_handed_over_lock_stays_held_by_the_child(self):
        """spawn() closes its copy of the locked fd without unlocking; the
        child's inherited fd keeps the flock, so nobody can start a second
        run in between, and it frees up when the child exits."""
        import subprocess
        import sys
        lock = ap.AnalysisLock()
        assert lock.acquire()
        child = subprocess.Popen(
            [sys.executable, '-c', 'import sys, time; sys.stdin.read()'],
            stdin=subprocess.PIPE, pass_fds=(lock.fd,), start_new_session=True)
        lock.detach()
        try:
            assert ap.is_running()
            assert ap.spawn() is False
        finally:
            child.communicate(b'', timeout=10)
        assert not ap.is_running()

    def test_refuses_while_an_analysis_runs(self, monkeypatch):
        popen = Mock()
        monkeypatch.setattr(ap.subprocess, 'Popen', popen)
        lock = ap.AnalysisLock()
        lock.acquire()
        try:
            assert ap.spawn() is False
        finally:
            lock.release()
        popen.assert_not_called()

    def test_popen_failure_leaves_nothing_claimed(self, monkeypatch):
        monkeypatch.setattr(ap.subprocess, 'Popen', Mock(side_effect=OSError('no fork')))
        monkeypatch.setattr(ap, 'LOG_PATH', Path(ap.DATA_DIR) / 'analysis_process.log')
        with pytest.raises(OSError):
            ap.spawn()
        assert not ap.is_running()
        assert ap.read_state()['status'] == 'idle'


@pytest.mark.unit
class TestRunAndWait:
    def test_waits_then_reloads_the_results(self, monkeypatch):
        monkeypatch.setattr(ap, 'spawn', lambda **kw: True)
        states = iter([{'status': 'running'},
                       {'status': 'done', 'finished_at': 't1', 'result': {'status': 'success'}}])
        monkeypatch.setattr(ap, 'read_state', lambda data_dir=None: next(states))
        container = SimpleNamespace(analysis_results=Mock())

        result = ap.run_and_wait(container, poll_seconds=0)

        assert result == {'status': 'success'}
        container.analysis_results.reload_now.assert_called_once()

    def test_busy_is_an_error_result(self, monkeypatch):
        monkeypatch.setattr(ap, 'spawn', lambda **kw: False)
        result = ap.run_and_wait(SimpleNamespace(analysis_results=Mock()))
        assert result['status'] == 'error'
        assert 'already running' in result['message']

    def test_failed_run_does_not_reload(self, monkeypatch):
        monkeypatch.setattr(ap, 'spawn', lambda **kw: True)
        monkeypatch.setattr(ap, 'read_state', lambda data_dir=None: {
            'status': 'error', 'label': 'Error: boom', 'result': {'status': 'error', 'message': 'boom'}})
        container = SimpleNamespace(analysis_results=Mock())
        assert ap.run_and_wait(container, poll_seconds=0)['status'] == 'error'
        container.analysis_results.reload_now.assert_not_called()


@pytest.mark.unit
class TestResultsReloader:
    def _container(self, initialised=True):
        return SimpleNamespace(_initialised=initialised, refresh_services=Mock(),
                               exploration_service=Mock())

    def test_before_first_init_nothing_needs_reloading(self):
        container = self._container(initialised=False)
        reloader = ap.ResultsReloader(container)
        assert reloader.is_current({'status': 'done', 'finished_at': 't1'}) is True
        container.refresh_services.assert_not_called()

    def test_reload_now_refreshes_the_derived_services(self):
        container = self._container()
        reloader = ap.ResultsReloader(container)
        reloader.reload_now({'status': 'done', 'finished_at': 't1'})
        # The repository re-reads the files itself (#686).
        container.refresh_services.assert_called_once_with('commute', 'planner')
        container.exploration_service.invalidate_caches.assert_called_once()
        assert reloader.is_current({'status': 'done', 'finished_at': 't1'}) is True
        reloader.reload_now({'status': 'done', 'finished_at': 't1'})  # same run: no-op
        assert container.refresh_services.call_count == 1

    def test_only_done_runs_reload(self):
        container = self._container()
        reloader = ap.ResultsReloader(container)
        for status in ('running', 'error', 'stopped', 'idle'):
            assert reloader.is_current({'status': status, 'finished_at': 't1'}) is True
        container.refresh_services.assert_not_called()

    def test_maybe_check_picks_up_a_finished_run_in_the_background(self):
        container = self._container()
        done = threading.Event()
        container.refresh_services.side_effect = lambda *names: done.set()
        reloader = ap.ResultsReloader(container, check_interval=0)

        reloader.maybe_check()  # no state file yet: nothing to do
        _write_state(status='done', finished_at='t1')
        reloader.maybe_check()
        assert done.wait(5)
        for _ in range(100):
            if reloader.is_current({'status': 'done', 'finished_at': 't1'}):
                break
            time.sleep(0.01)
        assert reloader.is_current({'status': 'done', 'finished_at': 't1'})

    def test_maybe_check_is_throttled(self, monkeypatch):
        reloader = ap.ResultsReloader(self._container(), check_interval=60)
        stat = Mock(side_effect=OSError)
        monkeypatch.setattr(ap.Path, 'stat', stat)
        reloader.maybe_check()
        reloader.maybe_check()
        assert stat.call_count == 1


@pytest.mark.unit
class TestMain:
    @pytest.mark.parametrize('state, code', [
        ({'status': 'done'}, 0), ({'status': 'stopped'}, 0),
        ({'status': 'error'}, 1), (None, 3),
    ])
    def test_exit_codes(self, monkeypatch, state, code):
        seen = {}

        def fake_run(**kwargs):
            seen.update(kwargs)
            return state
        monkeypatch.setattr(ap, 'run_analysis', fake_run)
        monkeypatch.setattr('logging.basicConfig', lambda **kw: None)
        assert ap.main(['--fetch-new', '--after', '2026-11-01T00:00:00', '--source', 'web']) == code
        assert seen['fetch_new'] is True and seen['lower'] is True
        assert seen['after'] == datetime(2026, 11, 1)
        assert seen['source'] == 'web'


@pytest.mark.unit
class TestGunicornRecycleHook:
    """#690: max_requests must not kill a background job thread mid-run."""

    @pytest.fixture
    def pre_request(self):
        conf = runpy.run_path(str(Path(__file__).parent.parent / 'gunicorn.conf.py'))
        assert conf['max_requests'] > 0 and conf['graceful_timeout'] < 30
        return conf['pre_request']

    def _worker(self, nr, max_requests=3000):
        return SimpleNamespace(nr=nr, max_requests=max_requests, log=Mock())

    def test_holds_the_recycle_off_while_a_job_runs(self, pre_request, monkeypatch):
        monkeypatch.setattr('app.jobs.job_state.any_job_running', lambda: True)
        worker = self._worker(nr=2999)
        pre_request(worker, SimpleNamespace(method='GET', path='/api/status'))
        assert worker.nr == 2998  # gunicorn's +1 then stays under the limit

    def test_recycles_normally_when_idle(self, pre_request, monkeypatch):
        monkeypatch.setattr('app.jobs.job_state.any_job_running', lambda: False)
        worker = self._worker(nr=2999)
        pre_request(worker, SimpleNamespace(method='GET', path='/api/status'))
        assert worker.nr == 2999

    def test_cheap_far_from_the_limit(self, pre_request, monkeypatch):
        probe = Mock(return_value=True)
        monkeypatch.setattr('app.jobs.job_state.any_job_running', probe)
        worker = self._worker(nr=10)
        pre_request(worker, SimpleNamespace(method='GET', path='/'))
        probe.assert_not_called()
        assert worker.nr == 10


@pytest.mark.unit
class TestHealthMemoryCheck:
    """#691: worker memory in the health check."""

    def _proc(self, root, pid, cmdline, ppid, rss_kb, swap_kb):
        d = root / str(pid)
        d.mkdir()
        (d / 'cmdline').write_bytes(cmdline.replace(' ', '\0').encode() + b'\0')
        (d / 'status').write_text(f"Name:\tx\nPPid:\t{ppid}\nVmRSS:\t{rss_kb} kB\nVmSwap:\t{swap_kb} kB\n")

    def test_warns_when_the_worker_is_over_budget(self, tmp_path):
        from cron.system_health import check_memory
        proc, cgroup = tmp_path / 'proc', tmp_path / 'cgroup'
        proc.mkdir()
        cgroup.mkdir()
        self._proc(proc, 1, '/opt/venv/bin/python /opt/venv/bin/gunicorn --config gunicorn.conf.py wsgi:app', 0, 30_000, 0)
        self._proc(proc, 7, '/opt/venv/bin/python /opt/venv/bin/gunicorn --config gunicorn.conf.py wsgi:app', 1, 409_600, 307_200)
        self._proc(proc, 40, 'python -m app.jobs.analysis_process --source web', 0, 900_000, 0)
        self._proc(proc, 41, 'sleep 100', 0, 100, 0)
        (proc / 'self').mkdir()
        (cgroup / 'memory.current').write_text(str(1300 * 1024 * 1024))
        (cgroup / 'memory.max').write_text(str(1536 * 1024 * 1024))
        (cgroup / 'memory.swap.current').write_text(str(200 * 1024 * 1024))
        (cgroup / 'memory.swap.max').write_text('max')

        result = check_memory(600, proc_root=str(proc), cgroup_root=str(cgroup))

        assert result['status'] == 'warning'
        roles = {p['pid']: p['role'] for p in result['processes']}
        assert roles == {1: 'master', 7: 'worker', 40: 'analysis'}
        worker = next(p for p in result['processes'] if p['role'] == 'worker')
        assert (worker['rss_mb'], worker['swap_mb']) == (400, 300)
        assert '400 MB RSS + 300 MB swap' in result['message']
        assert result['container'] == {'memory_mb': 1300, 'memory_max_mb': 1536,
                                       'swap_mb': 200, 'swap_max_mb': None}

    def test_healthy_under_budget(self, tmp_path):
        from cron.system_health import check_memory
        proc = tmp_path / 'proc'
        proc.mkdir()
        self._proc(proc, 1, 'gunicorn wsgi:app', 0, 30_000, 0)
        self._proc(proc, 7, 'gunicorn wsgi:app', 1, 350_000, 1_000)
        result = check_memory(600, proc_root=str(proc), cgroup_root=str(tmp_path / 'none'))
        assert result['status'] == 'healthy'
        assert 'message' not in result

    def test_outside_the_container_is_informational(self, tmp_path):
        from cron.system_health import check_memory
        (tmp_path / 'proc').mkdir()
        assert check_memory(proc_root=str(tmp_path / 'proc'))['status'] == 'info'

    def test_healthy_summary_is_one_line(self):
        from cron.system_health import _summary
        line = _summary({
            'disk_space': {'status': 'healthy', 'percent_used': 41.5},
            'last_analysis': {'status': 'healthy', 'age_hours': 3.2},
            'memory': {'status': 'healthy',
                       'processes': [{'role': 'master', 'rss_mb': 30, 'swap_mb': 0},
                                     {'role': 'worker', 'rss_mb': 380, 'swap_mb': 12}],
                       'container': {'swap_mb': 15}},
        })
        assert line == ('disk 41.5% used, last analysis 3.2h ago, '
                        'worker 380 MB RSS + 12 MB swap, container swap 15 MB')
        assert '\n' not in line


@pytest.mark.unit
class TestCleanupIntegration:
    """#628's Data Cleanup runs alongside #657/#690."""

    def test_regroup_after_cleanup_spawns_the_analysis_process(self, monkeypatch):
        from app.container import ServiceContainer
        seen = {}

        def fake_spawn(**kwargs):
            seen.update(kwargs)
            return True
        monkeypatch.setattr(ap, 'spawn', fake_spawn)
        container = ServiceContainer()
        container.analysis_service = Mock()

        assert container.start_background_regroup('data cleanup') is True
        assert seen == {'source': 'regroup: data cleanup'}
        container.analysis_service.run_full_analysis.assert_not_called()

    def test_regroup_reports_busy_and_spawn_failure(self, monkeypatch):
        from app.container import ServiceContainer
        container = ServiceContainer()
        monkeypatch.setattr(ap, 'spawn', lambda **kw: False)
        assert container.start_background_regroup() is False
        monkeypatch.setattr(ap, 'spawn', Mock(side_effect=OSError('no fork')))
        assert container.start_background_regroup() is False

    def test_busy_checks_hold_off_the_recycle(self, monkeypatch):
        from app.jobs import job_state
        monkeypatch.setattr(job_state, '_busy_checks', [])
        busy = {'value': True}
        job_state.register_busy_check(lambda: busy['value'])
        job_state.register_busy_check(Mock(side_effect=RuntimeError('broken check')))
        assert job_state.any_job_running() is True
        busy['value'] = False
        assert job_state.any_job_running() is False

    def test_cleanup_service_is_busy_while_its_thread_runs(self):
        from app.services.cleanup_service import CleanupService
        service = CleanupService(lambda: None)
        assert service.is_busy() is False
        release = threading.Event()
        service._run_thread = threading.Thread(target=release.wait, daemon=True)
        service._run_thread.start()
        try:
            assert service.is_busy() is True
        finally:
            release.set()
            service._run_thread.join(5)
        assert service.is_busy() is False
