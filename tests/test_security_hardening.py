"""Regression tests for the 2026-11-08 security/robustness fixes."""
import threading

import pytest


@pytest.mark.unit
class TestWriteEnv:
    def test_concurrent_writers_keep_every_key(self, tmp_path, monkeypatch):
        """Unlocked read-modify-write used to drop keys (e.g. HOME_LATITUDE)."""
        from app.credentials import env_helpers
        target = tmp_path / 'runtime_overrides.env'
        monkeypatch.setattr(env_helpers, 'runtime_env_path', lambda: target)

        def writer(i):
            for j in range(20):
                env_helpers.write_env({f'KEY_{i}': str(j)})

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        parsed = env_helpers._parse_env_file(target)
        assert {f'KEY_{i}' for i in range(6)} <= set(parsed)
        assert all(parsed[f'KEY_{i}'] == '19' for i in range(6))
        # No temp files left behind.
        assert [p.name for p in tmp_path.iterdir()] == ['runtime_overrides.env']

    def test_updates_existing_key_and_strips_newlines(self, tmp_path, monkeypatch):
        from app.credentials import env_helpers
        target = tmp_path / 'runtime_overrides.env'
        target.write_text('# comment\nA=1\nB=2\n', encoding='utf-8')
        monkeypatch.setattr(env_helpers, 'runtime_env_path', lambda: target)
        env_helpers.write_env({'A': 'x\ny', 'C': '3'})
        text = target.read_text(encoding='utf-8')
        assert text == '# comment\nA=xy\nB=2\nC=3\n'

    @pytest.mark.parametrize('sep', [' ', ' ', '\x85', '\x0b', '\x0c', '\x1c', '\x1e'])
    def test_unicode_line_breaks_cannot_inject_a_key(self, tmp_path, monkeypatch, sep):
        """splitlines() (used to read the file back) splits on more than \\n/\\r
        (security audit 2026-12-11)."""
        from app.credentials import env_helpers
        target = tmp_path / 'runtime_overrides.env'
        monkeypatch.setattr(env_helpers, 'runtime_env_path', lambda: target)
        env_helpers.write_env({'STRAVA_CLIENT_SECRET': f'secret{sep}INJECTED=1'})
        parsed = env_helpers._parse_env_file(target)
        assert 'INJECTED' not in parsed
        assert parsed == {'STRAVA_CLIENT_SECRET': 'secretINJECTED=1'}


@pytest.mark.unit
def test_csp_restricts_base_uri_form_action_and_objects(client):
    """default-src doesn't cover base-uri/form-action (security audit 2026-12-11)."""
    csp = client.get('/healthz').headers['Content-Security-Policy']
    assert "base-uri 'self'" in csp
    assert "form-action 'self'" in csp
    assert "object-src 'none'" in csp


@pytest.mark.unit
@pytest.mark.skipif(__import__('os').name == 'nt', reason='POSIX permission bits')
def test_existing_secret_key_file_is_tightened_to_owner_only(tmp_path, monkeypatch):
    """A key written before the 0600 create stayed 0644 on the Pi."""
    import os
    from app import factory
    monkeypatch.delenv('FLASK_SECRET_KEY', raising=False)
    monkeypatch.chdir(tmp_path)
    key = tmp_path / 'config' / 'secret_key'
    key.parent.mkdir()
    key.write_text('abc\n')
    os.chmod(key, 0o644)
    assert factory._load_or_create_secret_key() == 'abc'
    assert key.stat().st_mode & 0o777 == 0o600


@pytest.mark.unit
class TestProxyFix:
    def test_client_ip_comes_from_the_proxy_header(self, monkeypatch):
        """Behind Caddy every client was 127.0.0.1, so per-IP limits were global."""
        from werkzeug.middleware.proxy_fix import ProxyFix
        from werkzeug.test import EnvironBuilder
        from launch import app

        proxy = app.wsgi_app
        assert isinstance(proxy, ProxyFix)

        seen = {}

        def capture(environ, start_response):
            seen['addr'] = environ['REMOTE_ADDR']
            seen['scheme'] = environ['wsgi.url_scheme']
            start_response('200 OK', [])
            return [b'ok']

        # Exercise the app's configured middleware around a capturing app.
        monkeypatch.setattr(proxy, 'app', capture)
        environ = EnvironBuilder(path='/', headers={
            'X-Forwarded-For': '192.0.2.23', 'X-Forwarded-Proto': 'https'},
            environ_base={'REMOTE_ADDR': '127.0.0.1'}).get_environ()
        list(proxy(environ, lambda *a, **k: None))
        assert seen == {'addr': '192.0.2.23', 'scheme': 'https'}


@pytest.mark.unit
class TestCoordinateValidation:
    def test_validate_bbox_rejects_nan_and_out_of_range(self):
        from app.api.planner_bp import _validate_bbox
        nan = float('nan')
        assert _validate_bbox(nan, -87.7, 41.9, -87.6)
        assert _validate_bbox(41.8, -87.7, 41.9, float('inf'))
        assert _validate_bbox(95.0, -87.7, 95.1, -87.6)
        assert _validate_bbox(41.8, -87.7, 41.9, -87.6) is None

    def test_tiles_endpoint_rejects_nan_bbox(self, client):
        resp = client.get('/api/exploration/tiles?south=nan&west=-87.7&north=41.9&east=-87.6')
        assert resp.status_code == 400

    def test_lat_lon_pairs_reject_non_finite(self):
        from app.api.planner_bp import _parse_lat_lon_pairs
        assert _parse_lat_lon_pairs([[41.8, -87.6]]) == [(41.8, -87.6)]
        assert _parse_lat_lon_pairs([['nan', -87.6]]) is None
        assert _parse_lat_lon_pairs([[41.8, 200]]) is None
        assert _parse_lat_lon_pairs([[41.8]]) is None


@pytest.mark.unit
@pytest.mark.skipif(__import__('sys').platform == 'win32', reason='POSIX permission bits')
def test_garmin_tokens_are_owner_only(tmp_path):
    import os
    import stat
    from app.services.garmin_service import _secure_token_dir
    token_dir = tmp_path / '.garmin_tokens'
    token_dir.mkdir(mode=0o755)
    (token_dir / 'oauth1_token.json').write_text('{}')
    os.chmod(token_dir / 'oauth1_token.json', 0o644)
    _secure_token_dir(token_dir)
    assert stat.S_IMODE(token_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((token_dir / 'oauth1_token.json').stat().st_mode) == 0o600


@pytest.mark.unit
class TestStravaCallback:
    def test_error_param_is_url_encoded(self, client):
        resp = client.get('/api/strava/callback?error=access_denied%26injected%3D1')
        assert resp.status_code == 302
        location = resp.headers['Location']
        assert 'injected=1' not in location
        assert 'access_denied%26injected%3D1' in location
