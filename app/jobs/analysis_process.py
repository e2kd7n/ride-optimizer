"""Run the full analysis in its own process, not a thread in the web worker (#657).

A full analysis of the whole history peaks near 1 GB. Run as a thread in
the single gunicorn worker, that peak stayed in the worker after the run
(Python rarely gives freed heap back to the OS), and the next six days of
uptime pushed it out to swap, where it crowded out every other app on the
Pi (#690, #691). A worker restart also killed the run.

Now every analysis, whether from the nightly cron job, the Analyze button
or the incremental analysis after a fetch or sync, runs here, in a process
that exits when it's done:

- ``run_analysis()`` runs it in the calling process. The nightly cron job
  calls it directly (it's already its own process via ``podman exec``).
- ``spawn()`` starts ``python -m app.jobs.analysis_process`` from the web
  worker and returns at once. The child survives a worker restart.
- A cross-process lock (``data/analysis.lock``) makes sure only one runs.
- Progress goes to ``data/analysis_job.json`` in the same shape the old
  in-worker job state had, so ``/api/analyze/status`` and the Settings page
  are unchanged.
- ``ResultsReloader`` lets the web worker notice a finished run (by the
  state file's mtime) and reload the results from disk.
"""

import argparse
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from src.json_storage import JSONStorage
from src.secure_logger import SecureLogger

if os.name == 'posix':
    import fcntl
    msvcrt = None
else:  # pragma: no cover - Windows local dev only
    fcntl = None
    import msvcrt

logger = SecureLogger(__name__)

# Where the lock, stop flag and state file live (JSONStorage's data dir).
# Module-level so tests can point it at a tmp dir.
DATA_DIR = 'data'
STATE_FILE = 'analysis_job.json'
LOCK_NAME = 'analysis.lock'
STOP_NAME = 'analysis.stop'
LOG_PATH = Path('logs') / 'analysis_process.log'

IDLE_STATE = {'status': 'idle', 'started_at': None, 'result': None}

# How long a 'running' state with nobody holding the lock is still treated
# as "starting up" rather than "the process died". On POSIX the lock is
# handed to the child at spawn, so this only matters on Windows dev boxes.
STARTUP_GRACE_SECONDS = 30

# Progress callbacks fire per route; write the state file at most this often
# (plus on every status/phase change) to spare the SD card.
WRITE_INTERVAL_SECONDS = 2.0


# ---------------------------------------------------------------------------
# Cross-process lock
# ---------------------------------------------------------------------------

class AnalysisLock:
    """Non-blocking exclusive lock on ``<data_dir>/analysis.lock``.

    flock locks belong to the open file description, so a child that
    inherits the fd (``pass_fds``) holds the same lock after the parent
    closes its copy. ``spawn()`` uses that to hand the lock over without a
    gap another starter could slip into.
    """

    def __init__(self, data_dir: Optional[str] = None, fd: Optional[int] = None):
        self.path = Path(data_dir or DATA_DIR) / LOCK_NAME
        self.fd = fd

    def acquire(self) -> bool:
        if self.fd is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            os.close(fd)
            return False
        self.fd = fd
        return True

    def release(self) -> None:
        if self.fd is None:
            return
        try:
            if fcntl is not None:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            else:
                os.lseek(self.fd, 0, os.SEEK_SET)
                msvcrt.locking(self.fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        finally:
            os.close(self.fd)
            self.fd = None

    def detach(self) -> None:
        """Close this process's fd without unlocking (the child keeps it)."""
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def is_running(data_dir: Optional[str] = None) -> bool:
    """True while some process holds the analysis lock."""
    data_dir = data_dir or DATA_DIR
    probe = AnalysisLock(data_dir)
    if probe.acquire():
        probe.release()
        return False
    return True


def request_stop(data_dir: Optional[str] = None) -> bool:
    """Ask a running analysis to stop at its next check. False if none runs."""
    data_dir = data_dir or DATA_DIR
    if not is_running(data_dir):
        return False
    (Path(data_dir) / STOP_NAME).touch()
    return True


def _clear_stop(data_dir: str) -> None:
    try:
        (Path(data_dir) / STOP_NAME).unlink()
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.warning(f"Could not clear the analysis stop flag: {e}")


# ---------------------------------------------------------------------------
# State file
# ---------------------------------------------------------------------------

def _initial_state(source: str, pid: Optional[int]) -> Dict[str, Any]:
    return {
        'status': 'running',
        'phase': 'starting',
        'label': 'Starting…',
        'source': source,
        'pid': pid,
        'started_at': datetime.now().isoformat(),
        'finished_at': None,
        'fetched': 0,
        'preview_ready': False,
        'preview_count': 0,
        'routes_done': 0,
        'routes_total': 0,
        'eta_secs': None,
        'result': None,
    }


class _StateWriter:
    """Merges progress updates and writes them to the state file, throttled."""

    def __init__(self, storage: JSONStorage, state: Dict[str, Any]):
        self.storage = storage
        self.state = dict(state)
        self._last_write = 0.0

    def update(self, **fields: Any) -> None:
        changed_stage = any(
            key in fields and fields[key] != self.state.get(key)
            for key in ('status', 'phase', 'preview_ready'))
        self.state.update(fields)
        if changed_stage or time.monotonic() - self._last_write >= WRITE_INTERVAL_SECONDS:
            self.flush()

    def flush(self) -> None:
        self._last_write = time.monotonic()
        try:
            self.storage.write(STATE_FILE, self.state)
        except Exception as e:  # progress is best effort; never fail the run over it
            logger.warning(f"Could not write analysis progress: {e}")


def _age_seconds(iso_ts: Optional[str]) -> float:
    try:
        return (datetime.now() - datetime.fromisoformat(iso_ts)).total_seconds()
    except (TypeError, ValueError):
        return float('inf')


def read_state(data_dir: Optional[str] = None) -> Dict[str, Any]:
    """The analysis job state, with a dead runner reported as an error."""
    data_dir = data_dir or DATA_DIR
    state = JSONStorage(data_dir).read(STATE_FILE, default=None)
    if not isinstance(state, dict):
        return dict(IDLE_STATE)
    if (state.get('status') == 'running' and not is_running(data_dir)
            and _age_seconds(state.get('started_at')) > STARTUP_GRACE_SECONDS):
        # Killed (OOM, container stop) before it could record an outcome.
        message = 'The analysis process stopped unexpectedly'
        state = {**state, 'status': 'error', 'phase': 'error',
                 'label': f'Error: {message} — previous results kept',
                 'result': {'status': 'error', 'message': message}}
    return state


def _outcome_fields(result: Any, stopped: bool) -> Dict[str, Any]:
    outcome = result.get('status') if isinstance(result, dict) else 'error'
    if stopped or outcome == 'stopped':
        # #663: the previous results are still in place.
        return {'status': 'stopped', 'phase': 'stopped', 'result': result,
                'label': 'Analysis stopped — previous results kept'}
    if outcome == 'error':
        message = (result or {}).get('message') or 'Analysis failed'
        return {'status': 'error', 'phase': 'error', 'result': result,
                'label': f'Error: {message} — previous results kept'}
    return {'status': 'done', 'phase': 'done', 'result': result,
            'label': f"Done — {result.get('activities_count', 0):,} activities"}


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------

def lower_priority() -> None:
    """Make this process yield CPU, disk and memory to the Pi's other apps (#691).

    nice 10, idle I/O class, and a raised OOM score so that if the container
    hits its memory cap the kernel kills the analysis, not the web worker.
    Each step is best effort.
    """
    target = int(os.getenv('ANALYSIS_NICE', '10'))
    if hasattr(os, 'nice'):
        try:
            current = os.nice(0)
            if current < target:
                os.nice(target - current)
        except OSError:
            pass
    if sys.platform.startswith('linux'):
        ionice = shutil.which('ionice')
        if ionice:
            try:
                subprocess.run([ionice, '-c3', '-p', str(os.getpid())],
                               check=False, capture_output=True, timeout=5)
            except (OSError, subprocess.SubprocessError):
                pass
        try:
            Path('/proc/self/oom_score_adj').write_text('500')
        except OSError:
            pass


def _default_service():
    from app.services.analysis_service import AnalysisService
    return AnalysisService()


def run_analysis(*, force_refresh: bool = False, fetch_new: bool = False,
                 after: Optional[datetime] = None, before: Optional[datetime] = None,
                 source: str = 'manual', data_dir: Optional[str] = None,
                 lock: Optional[AnalysisLock] = None, lower: bool = False,
                 service_factory: Callable[[], Any] = _default_service
                 ) -> Optional[Dict[str, Any]]:
    """Run one full analysis in this process.

    Returns the final job state, or None when another analysis already
    holds the lock. Never raises for an analysis failure: that is the
    returned state's 'error' status.
    """
    data_dir = data_dir or DATA_DIR
    lock = lock or AnalysisLock(data_dir)
    handed_over = lock.fd is not None
    if not lock.acquire():
        return None
    try:
        if lower:
            lower_priority()
        if not handed_over:
            _clear_stop(data_dir)  # spawn() already cleared it for a handed-over lock
        stop_path = Path(data_dir) / STOP_NAME
        writer = _StateWriter(JSONStorage(data_dir), _initial_state(source, os.getpid()))
        writer.flush()
        started = time.monotonic()
        logger.info(f"Analysis process started (source={source}, pid={os.getpid()})")
        try:
            service = service_factory()
            result = service.run_full_analysis(
                force_refresh=force_refresh,
                skip_strava_fetch=not fetch_new,
                after=after,
                before=before,
                on_progress=writer.update,
                stop_check=stop_path.exists,
            )
        except Exception as e:
            logger.error(f"Analysis process failed: {e}", exc_info=True)
            result = {'status': 'error', 'message': str(e)}
        writer.state.update(_outcome_fields(result, stop_path.exists()),
                            finished_at=datetime.now().isoformat(),
                            duration_seconds=round(time.monotonic() - started, 1))
        writer.flush()
        logger.info(f"Analysis process finished: {writer.state['status']} "
                    f"in {writer.state['duration_seconds']}s")
        return writer.state
    finally:
        _clear_stop(data_dir)
        lock.release()


_spawn_lock = threading.Lock()


def spawn(*, force_refresh: bool = False, fetch_new: bool = False,
          after: Optional[datetime] = None, before: Optional[datetime] = None,
          source: str = 'web', data_dir: Optional[str] = None) -> bool:
    """Start the analysis in a child process and return at once.

    False when an analysis is already running. The child gets its own
    session, so a gunicorn worker restart doesn't take it down.
    """
    data_dir = data_dir or DATA_DIR
    with _spawn_lock:
        lock = AnalysisLock(data_dir)
        if not lock.acquire():
            return False
        args = [sys.executable, '-m', 'app.jobs.analysis_process',
                '--source', source, '--data-dir', data_dir]
        if force_refresh:
            args.append('--force-refresh')
        if fetch_new:
            args.append('--fetch-new')
        if after is not None:
            args += ['--after', after.isoformat()]
        if before is not None:
            args += ['--before', before.isoformat()]

        _clear_stop(data_dir)
        # Seed the state so a status poll straight after this sees 'running'.
        JSONStorage(data_dir).write(STATE_FILE, _initial_state(source, None))

        popen_kwargs: Dict[str, Any] = {'stdin': subprocess.DEVNULL,
                                        'stderr': subprocess.STDOUT}
        if fcntl is not None:
            args += ['--lock-fd', str(lock.fd)]
            popen_kwargs.update(start_new_session=True, pass_fds=(lock.fd,))
        else:  # pragma: no cover - Windows dev: msvcrt locks don't inherit
            lock.release()

        try:
            LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            with open(LOG_PATH, 'ab') as log:
                proc = subprocess.Popen(args, stdout=log, **popen_kwargs)
        except Exception:
            lock.release()
            JSONStorage(data_dir).write(STATE_FILE, dict(IDLE_STATE))
            raise
        lock.detach()
        # Reap the child when it exits so it doesn't linger as a zombie.
        threading.Thread(target=proc.wait, name='analysis-reaper', daemon=True).start()
        logger.info(f"Spawned analysis process pid={proc.pid} (source={source})")
        return True


def run_and_wait(container, *, data_dir: Optional[str] = None, poll_seconds: float = 5.0,
                 timeout_seconds: float = 3 * 60 * 60) -> Dict[str, Any]:
    """Spawn an incremental analysis, wait for it, and load its results.

    For the fetch, backfill and sync jobs, which already run in a
    background thread. Returns the analysis result dict (status 'error'
    with a message when it failed or another run was in progress).
    """
    data_dir = data_dir or DATA_DIR
    if not spawn(source='incremental', data_dir=data_dir):
        return {'status': 'error', 'message': 'another analysis is already running'}
    deadline = time.monotonic() + timeout_seconds
    state = read_state(data_dir)
    while state.get('status') == 'running':
        if time.monotonic() > deadline:
            return {'status': 'error', 'message': 'analysis is still running; '
                                                  'results will load when it finishes'}
        time.sleep(poll_seconds)
        state = read_state(data_dir)
    reloader = getattr(container, 'analysis_results', None)
    if state.get('status') == 'done' and reloader is not None:
        reloader.reload_now(state)
    result = state.get('result')
    if isinstance(result, dict):
        return result
    return {'status': 'error', 'message': state.get('label') or 'analysis failed'}


# ---------------------------------------------------------------------------
# Web worker side: pick up results a separate process wrote
# ---------------------------------------------------------------------------

def _done_generation(state: Dict[str, Any]) -> Optional[str]:
    return state.get('finished_at') if state.get('status') == 'done' else None


class ResultsReloader:
    """Reloads the analysis results in the web worker after a run finishes.

    The results are files on disk (route_groups.json, long_rides.json,
    analysis_status.json); a run in another process leaves this worker's
    services holding the old ones. A finished run is identified by the
    state file's ``finished_at``.
    """

    def __init__(self, container, data_dir: Optional[str] = None, check_interval: float = 10.0):
        self.container = container
        self._data_dir = data_dir
        self.check_interval = check_interval
        self._lock = threading.Lock()
        self._loaded: Optional[str] = None
        self._reloading: Optional[str] = None
        # -inf, not 0.0: time.monotonic() can be under check_interval on a
        # freshly booted host (CI runners), which skipped the first check.
        self._last_check = float("-inf")
        self._last_mtime: Optional[float] = None

    @property
    def data_dir(self) -> str:
        return self._data_dir or DATA_DIR

    def _state_path(self) -> Path:
        return Path(self.data_dir) / STATE_FILE

    def is_current(self, state: Dict[str, Any]) -> bool:
        """True when this worker serves *state*'s results; else start loading them."""
        generation = _done_generation(state)
        if generation is None or generation == self._loaded:
            return True
        if not getattr(self.container, '_initialised', False):
            # Nothing loaded yet: the first initialise() reads the new files.
            self._loaded = generation
            return True
        with self._lock:
            if self._reloading == generation:
                return False
            self._reloading = generation
        threading.Thread(target=self._reload, args=(generation,),
                         name='analysis-reload', daemon=True).start()
        return False

    def reload_now(self, state: Dict[str, Any]) -> None:
        """Load *state*'s results in the calling thread."""
        generation = _done_generation(state)
        if generation is not None and generation != self._loaded:
            self._reload(generation)

    def maybe_check(self) -> None:
        """Cheap per-request check (throttled; a stat unless the file changed)."""
        now = time.monotonic()
        if now - self._last_check < self.check_interval:
            return
        self._last_check = now
        try:
            mtime = self._state_path().stat().st_mtime
        except OSError:
            return
        if mtime == self._last_mtime:
            return
        self._last_mtime = mtime
        try:
            self.is_current(JSONStorage(self.data_dir).read(STATE_FILE, default={}) or {})
        except Exception as e:
            logger.warning(f"Could not check for new analysis results: {e}")

    def _reload(self, generation: str) -> None:
        container = self.container
        try:
            logger.info("Loading analysis results written by the analysis process")
            # The repository re-reads the result files itself when they
            # change (#686); these two precompute from them.
            container.refresh_services('commute', 'planner')
            # Coverage tiles are cached off activities.json; a run with
            # fetch_new may have added rides. Soft invalidation (#571).
            if getattr(container, 'exploration_service', None) is not None:
                container.exploration_service.invalidate_caches()
            self._loaded = generation
        except Exception as e:
            logger.error(f"Reloading analysis results failed: {e}", exc_info=True)
        finally:
            with self._lock:
                if self._reloading == generation:
                    self._reloading = None


# ---------------------------------------------------------------------------
# CLI: python -m app.jobs.analysis_process
# ---------------------------------------------------------------------------

def _parse_dt(value: Optional[str]) -> Optional[datetime]:
    return datetime.fromisoformat(value) if value else None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--force-refresh', action='store_true')
    parser.add_argument('--fetch-new', action='store_true')
    parser.add_argument('--after')
    parser.add_argument('--before')
    parser.add_argument('--source', default='manual')
    parser.add_argument('--data-dir', default=None)
    parser.add_argument('--lock-fd', type=int, default=None,
                        help='lock fd inherited from spawn() (already held)')
    args = parser.parse_args(argv)

    # stdout only: spawn() points it at logs/analysis_process.log. Not
    # setup_logging(), whose rotating handler on ride_optimizer.log would
    # race the web worker's own handler on the same file.
    import logging
    from src.logging_config import PIISanitizingFilter
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s'))
    handler.addFilter(PIISanitizingFilter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)

    state = run_analysis(
        force_refresh=args.force_refresh,
        fetch_new=args.fetch_new,
        after=_parse_dt(args.after),
        before=_parse_dt(args.before),
        source=args.source,
        data_dir=args.data_dir,
        lock=AnalysisLock(args.data_dir, fd=args.lock_fd),
        lower=True,
    )
    if state is None:
        logger.warning("Another analysis is already running — exiting")
        return 3
    return 0 if state['status'] in ('done', 'stopped') else 1


if __name__ == '__main__':
    sys.exit(main())
