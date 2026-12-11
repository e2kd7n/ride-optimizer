"""The dashboard commute map is Leaflet in the page, fed by /api/maps/commute (#678).

It used to be Folium HTML from /api/commute/map, loaded into a blob: iframe.
"""

import os
from pathlib import Path
from unittest.mock import Mock

import pytest

from src.location_finder import Location

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def app():
    os.environ.setdefault('STRAVA_CLIENT_ID', 'x')
    os.environ.setdefault('STRAVA_CLIENT_SECRET', 'y')
    from app.factory import create_app
    app = create_app()
    app.config['TESTING'] = True
    return app


def test_dashboard_no_longer_uses_the_folium_map(app):
    page = app.test_client().get('/').get_data(as_text=True)
    script = (ROOT / 'static' / 'js' / 'commute.js').read_text(encoding='utf-8')
    for text in (page, script):
        assert '/api/commute/map' not in text
        assert '<iframe' not in text
    assert '/api/maps/commute' in script
    assert 'leaflet@1.9.4/dist/leaflet.js' in page
    assert 'id="commute-map-container"' in page


def test_folium_endpoint_and_csp_allowances_are_gone(app):
    r = app.test_client().get('/api/commute/map')
    assert r.status_code == 404
    csp = app.test_client().get('/').headers['Content-Security-Policy']
    for gone in ('code.jquery.com', 'cdnjs.cloudflare.com', 'frame-src', 'nonce-'):
        assert gone not in csp


def test_maps_commute_returns_the_next_commutes(app):
    home = Location(lat=41.0, lon=-87.0, name='Home', activity_count=1)
    work = Location(lat=41.1, lon=-87.1, name='Work', activity_count=1)
    service = Mock()
    service.get_next_commute.side_effect = lambda direction: {
        'status': 'success', 'route': {'id': direction, 'name': direction}}
    service.get_commute_map_data.return_value = {'status': 'success', 'routes': [], 'markers': []}
    app.container = Mock(commute_service=service)
    app.container.repository.get_locations.return_value = (home, work)

    r = app.test_client().get('/api/maps/commute')

    assert r.status_code == 200
    routes, got_home, got_work = service.get_commute_map_data.call_args.args
    assert [rt['direction'] for rt in routes] == ['to_work', 'to_home']
    assert (got_home, got_work) == (home, work)


def test_maps_commute_without_routes_is_404(app):
    service = Mock()
    service.get_next_commute.return_value = {'status': 'error', 'route': None}
    app.container = Mock(commute_service=service)

    r = app.test_client().get('/api/maps/commute')

    assert r.status_code == 404
    assert r.get_json()['status'] == 'error'
