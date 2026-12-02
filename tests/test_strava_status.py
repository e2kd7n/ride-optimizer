"""GET /api/strava/status: no network refresh on every poll after a failure (#680)."""

import time
from unittest.mock import MagicMock

import pytest

from app.api import strava_bp


class _Storage:
    tokens = None

    def __init__(self, *_a, **_k):
        pass

    def load_tokens(self):
        return dict(_Storage.tokens) if _Storage.tokens else None

    def save_tokens(self, tokens):
        _Storage.tokens = dict(tokens)


@pytest.fixture
def status(monkeypatch):
    from flask import Flask
    app = Flask(__name__)
    app.register_blueprint(strava_bp.bp)
    monkeypatch.setattr(strava_bp, 'SecureTokenStorage', _Storage)
    monkeypatch.setattr(strava_bp, 'read_env', lambda: {})
    monkeypatch.setitem(strava_bp._last_refresh_failure, 'token_hash', None)
    monkeypatch.setitem(strava_bp._last_refresh_failure, 'at', 0.0)
    post = MagicMock()
    monkeypatch.setattr('requests.post', post)
    _Storage.tokens = {'access_token': 'a', 'refresh_token': 'r1',
                       'expires_at': time.time() - 10, 'auth_expires_at': time.time() + 86400}
    client = app.test_client()
    return lambda: client.get('/api/strava/status').get_json(), post


def test_valid_token_makes_no_network_call(status):
    get, post = status
    _Storage.tokens['expires_at'] = time.time() + 3600
    assert get()['connected'] is True
    post.assert_not_called()


def test_failed_refresh_not_retried_on_every_poll(status):
    get, post = status
    post.side_effect = RuntimeError('app inactive')
    for _ in range(5):
        assert get() == {'connected': False, 'reason': 'refresh_failed'}
    assert post.call_count == 1


def test_retried_after_ttl(status, monkeypatch):
    get, post = status
    post.side_effect = RuntimeError('app inactive')
    get()
    monkeypatch.setitem(strava_bp._last_refresh_failure, 'at',
                        time.monotonic() - strava_bp._REFRESH_FAILURE_TTL_S - 1)
    get()
    assert post.call_count == 2


def test_new_refresh_token_clears_failure(status):
    get, post = status
    post.side_effect = RuntimeError('app inactive')
    get()
    _Storage.tokens['refresh_token'] = 'r2'  # reconnected
    post.side_effect = None
    post.return_value.json.return_value = {'access_token': 'a2', 'refresh_token': 'r3',
                                           'expires_at': time.time() + 3600}
    assert get()['connected'] is True
    assert post.call_count == 2
    assert _Storage.tokens['refresh_token'] == 'r3'
