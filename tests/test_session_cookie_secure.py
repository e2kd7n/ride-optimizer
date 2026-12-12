"""The session (and CSRF) cookie is Secure over HTTPS only (security audit
2026-12-11, L6).

Browsers come through the Caddy front door over HTTPS, so their cookie must be
Secure. The cron jobs (cron/daily_analysis.py) talk to http://127.0.0.1 with a
requests.Session, which never sends a Secure cookie back over http, so a
blanket Secure flag would break the nightly sync's CSRF check.
"""

import pytest

from app.factory import create_app


@pytest.fixture
def app():
    return create_app()


def _session_cookie_header(resp):
    cookies = [h for h in resp.headers.getlist('Set-Cookie') if h.startswith('session=')]
    assert cookies, 'expected /api/csrf-token to set the session cookie'
    return cookies[0]


@pytest.mark.integration
def test_cookie_is_secure_behind_https_proxy(app):
    with app.test_client() as client:
        # What Caddy sends; ProxyFix turns it into request.is_secure.
        resp = client.get('/api/csrf-token', headers={'X-Forwarded-Proto': 'https'})
    assert '; Secure' in _session_cookie_header(resp)


@pytest.mark.integration
def test_cookie_is_not_secure_over_plain_http(app):
    """The loopback path the cron jobs use keeps working."""
    with app.test_client() as client:
        resp = client.get('/api/csrf-token')
    header = _session_cookie_header(resp)
    assert '; Secure' not in header
    assert 'HttpOnly' in header


@pytest.mark.integration
def test_plain_http_session_round_trip_passes_csrf(app):
    """cron/daily_analysis.py: token over http, then a CSRF-protected write."""
    with app.test_client() as client:
        token = client.get('/api/csrf-token').get_json()['csrf_token']
        resp = client.put('/api/settings', json={}, headers={'X-CSRFToken': token})
    assert resp.status_code == 200


@pytest.mark.integration
def test_config_flag_still_forces_secure(app):
    app.config['SESSION_COOKIE_SECURE'] = True
    with app.test_client() as client:
        resp = client.get('/api/csrf-token')
    assert '; Secure' in _session_cookie_header(resp)
