"""Cold boot (#658): /healthz answers without loading services, /api/status
reports "warming" instead of blocking, and the warm-up runs on its own thread."""

import runpy
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.container import ServiceContainer


@pytest.fixture
def cold_container(monkeypatch):
    """A fresh, uninitialised container whose service load blocks until
    released, swapped into the app."""
    from launch import app
    release = threading.Event()
    calls = []

    def slow_init(self):
        calls.append(threading.current_thread().name)
        release.wait(5)
        self._initialised = True

    monkeypatch.setattr(ServiceContainer, '_initialise_services', slow_init)
    container = ServiceContainer()
    monkeypatch.setattr(app, 'container', container)
    yield SimpleNamespace(container=container, release=release, calls=calls)
    release.set()
    if container._warmup_thread is not None:
        container._warmup_thread.join(5)


def test_healthz_answers_without_initialising(client, cold_container):
    r = client.get('/healthz')
    assert r.status_code == 200
    assert r.get_json() == {'status': 'ok', 'ready': False}
    assert cold_container.calls == []


def test_status_reports_warming_and_starts_warmup(client, cold_container):
    r = client.get('/api/status')           # returns while the load is blocked
    assert r.status_code == 200
    assert r.get_json()['status'] == 'warming'
    t = cold_container.container._warmup_thread
    assert t is not None and t.name == 'ServiceWarmup'

    cold_container.release.set()
    t.join(5)
    assert cold_container.container.is_initialised
    assert cold_container.calls == ['ServiceWarmup']
    assert client.get('/healthz').get_json()['ready'] is True


def test_background_init_starts_once(cold_container):
    c = cold_container.container
    for _ in range(5):
        c.start_background_init()
    cold_container.release.set()
    c._warmup_thread.join(5)
    assert len(cold_container.calls) == 1


def test_warmup_failure_leaves_lazy_init_working(monkeypatch):
    attempts = []
    go = threading.Event()

    def flaky(self):
        attempts.append(1)
        if len(attempts) == 1:
            go.wait(5)                      # until the test holds the thread
            raise RuntimeError('boom')
        self._initialised = True

    monkeypatch.setattr(ServiceContainer, '_initialise_services', flaky)
    c = ServiceContainer()
    c.start_background_init()
    t = c._warmup_thread
    go.set()
    t.join(5)
    assert not c.is_initialised
    assert c._warmup_thread is None         # a later /api/status can retry
    c.initialise()                          # the next request retries
    assert c.is_initialised and len(attempts) == 2


def test_gunicorn_post_worker_init_starts_warmup():
    conf = runpy.run_path(str(Path(__file__).parent.parent / 'gunicorn.conf.py'))
    started = []
    container = SimpleNamespace(start_background_init=lambda: started.append(1))
    conf['post_worker_init'](SimpleNamespace(wsgi=SimpleNamespace(container=container)))
    assert started == [1]


def test_gunicorn_post_worker_init_never_raises():
    conf = runpy.run_path(str(Path(__file__).parent.parent / 'gunicorn.conf.py'))
    warned = []
    worker = SimpleNamespace(wsgi=object(), log=SimpleNamespace(warning=lambda *a: warned.append(a)))
    conf['post_worker_init'](worker)        # no .container: logged, not raised
    assert warned
