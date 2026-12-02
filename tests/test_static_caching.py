"""Content-hash asset versioning and long-lived caching (#660)."""

import os
import re

import pytest

from app import assets

PAGES = ['/', '/routes.html', '/weather.html', '/reports.html', '/settings.html',
         '/explore.html', '/route-detail.html', '/compare.html', '/cleanup.html']


@pytest.fixture(scope='module')
def client():
    os.environ.setdefault('STRAVA_CLIENT_ID', 'x')
    os.environ.setdefault('STRAVA_CLIENT_SECRET', 'y')
    from app.factory import create_app
    app = create_app()
    app.config['TESTING'] = True
    return app.test_client()


@pytest.mark.parametrize('page', PAGES)
def test_every_local_asset_is_content_versioned(client, page):
    html = client.get(page).get_data(as_text=True)
    refs = re.findall(r'(?:src|href)="(/(?:js|css)/[^"]*)"', html)
    assert refs, page
    for ref in refs:
        path, _, query = ref.partition('?')
        assert re.fullmatch(r'v=[0-9a-f]{12}', query), ref
        r = client.get(ref)
        assert r.status_code == 200, ref
        assert 'immutable' in r.headers['Cache-Control'], ref
        assert 'max-age=31536000' in r.headers['Cache-Control'], ref


@pytest.mark.parametrize('suffix', ['', '?v=1', '?v=000000000000'])
def test_unversioned_or_stale_requests_revalidate(client, suffix):
    r = client.get('/js/common.js' + suffix)
    assert r.status_code == 200
    assert 'immutable' not in (r.headers.get('Cache-Control') or '')


def test_hash_tracks_content(tmp_path):
    f = tmp_path / 'a.js'
    f.write_text('one')
    h1 = assets.content_hash(str(tmp_path), '/a.js')
    f.write_text('two!')
    os.utime(f, ns=(1, 1))  # force a different mtime even on coarse clocks
    h2 = assets.content_hash(str(tmp_path), '/a.js')
    assert h1 and h2 and h1 != h2
    assert assets.asset_url(str(tmp_path), '/a.js') == f'/a.js?v={h2}'


def test_paths_outside_static_are_not_hashed(tmp_path):
    (tmp_path / 'static').mkdir()
    (tmp_path / 'secret.txt').write_text('x')
    assert assets.content_hash(str(tmp_path / 'static'), '/../secret.txt') is None
    assert assets.asset_url(str(tmp_path / 'static'), '/missing.js') == '/missing.js'
