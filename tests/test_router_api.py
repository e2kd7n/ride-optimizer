"""Own router areas and graph packages (#646): app/api/router_bp.py and
app/services/router_area_service.py."""

import gzip
import hashlib
import io
import json

import pytest

from app.services import router_area_service as ras
from app.services.router_area_service import RouterAreaError, RouterAreaService, definition_hash

pytestmark = pytest.mark.unit

TOKEN = 'test-upload-token-0123456789abcdef'
AUTH = {'Authorization': f'Bearer {TOKEN}'}
BBOX = [41.92, -87.93, 42.20, -87.62]


@pytest.fixture
def svc(tmp_path):
    return RouterAreaService(tmp_path / 'router')


@pytest.fixture
def client(svc, monkeypatch):
    from launch import app
    app.config['TESTING'] = True
    monkeypatch.setenv('ROUTER_UPLOAD_TOKEN', TOKEN)
    old = app.extensions.get('router_area_service')
    app.extensions['router_area_service'] = svc
    with app.test_client() as c:
        yield c
    app.extensions['router_area_service'] = old


def make_package(area='chicago-north', bbox=BBOX, edges=3, raw=None, **overrides):
    raw = raw if raw is not None else bytes(range(256)) * 8
    manifest = {
        'format': 'ride-optimizer-graph', 'version': 2, 'area': area, 'bbox': bbox,
        'nodes': 4, 'edges': edges, 'bytes': len(raw),
        'sha256': hashlib.sha256(raw).hexdigest(),
        'definition': {'hash': definition_hash(bbox)},
    }
    manifest.update(overrides)
    return gzip.compress(raw), manifest, gzip.compress(b'\0' * 4 * edges)


def upload(client, area, graph_gz, manifest, ways_gz=None, headers=AUTH):
    data = {'graph': (io.BytesIO(graph_gz), 'graph.bin.gz'),
            'manifest': (io.BytesIO(json.dumps(manifest).encode()), 'manifest.json')}
    if ways_gz is not None:
        data['ways'] = (io.BytesIO(ways_gz), 'ways.bin.gz')
    return client.put(f'/api/router/area/{area}/package', data=data, headers=headers,
                      content_type='multipart/form-data')


# --- the service ---

def test_area_ids_and_boxes_are_validated(svc):
    for bad in ('', 'Chicago', '-x', 'a' * 41, '../etc', 'a b', None):
        with pytest.raises(RouterAreaError):
            svc.save_area(bad, bbox=BBOX, create=True)
    for bad in ([1, 2, 3], [42.2, -87.9, 41.9, -87.6], [41, -87, 42, 'x'], [41, 200, 42, 201],
                [float('nan'), -87, 42, -86], [30, -100, 45, -80]):  # last: far over the size cap
        with pytest.raises(RouterAreaError):
            svc.save_area('a', bbox=bad, create=True)


def test_size_estimate_follows_the_m0_guidance():
    small = ras.size_estimate([42.0, -87.8, 42.1, -87.7])          # ~92 km²
    m0 = ras.size_estimate(BBOX)                                   # ~800 km², the M0 area
    big = ras.size_estimate([41.6, -88.4, 42.3, -87.5])           # ~5,800 km²
    assert small['guidance'] == 'instant'
    assert m0['guidance'] == 'comfortable' and 700 < m0['area_km2'] < 900
    assert 2.0 < m0['gzip_mib'] < 3.5  # M0 measured ~2.1 MiB for v2
    assert big['guidance'] == 'split'


def test_create_update_delete(svc):
    a = svc.save_area('north', name='North side', bbox=BBOX, create=True)
    assert a['status'] == 'missing' and a['package'] is None
    with pytest.raises(RouterAreaError) as e:
        svc.save_area('north', bbox=BBOX, create=True)
    assert e.value.status == 409
    renamed = svc.save_area('north', name='Lake–Cook')
    assert renamed['name'] == 'Lake–Cook' and renamed['definition_hash'] == a['definition_hash']
    moved = svc.save_area('north', bbox=[41.9, -87.9, 42.1, -87.7])
    assert moved['definition_hash'] != a['definition_hash']
    svc.delete_area('north')
    assert svc.list_areas() == []
    with pytest.raises(RouterAreaError) as e:
        svc.delete_area('north')
    assert e.value.status == 404


def test_install_verifies_the_package(svc):
    svc.save_area('chicago-north', bbox=BBOX, create=True)
    gz, manifest, ways = make_package()

    def refused(graph=gz, m=None, w=None, status=400):
        with pytest.raises(RouterAreaError) as e:
            svc.install_package('chicago-north', graph, m or manifest, w)
        assert e.value.status == status
        return str(e.value)

    assert 'v1' in refused(m={**manifest, 'version': 1})
    assert 'built for area' in refused(m={**manifest, 'area': 'other'})
    assert 'rebuild' in refused(m={**manifest, 'definition': {'hash': 'nope'}}, status=409)
    assert 'sha256' in refused(m={**manifest, 'sha256': '0' * 64})
    assert 'bytes' in refused(m={**manifest, 'bytes': manifest['bytes'] + 1})
    assert 'gzip' in refused(graph=b'not gzip at all')
    assert 'truncated' in refused(graph=gz[:-12])
    assert 'ways.bin' in refused(w=gzip.compress(b'\0' * 5))
    assert svc.get_area('chicago-north')['status'] == 'missing'

    a = svc.install_package('chicago-north', gz, manifest, ways)
    assert a['status'] == 'current'
    assert a['package']['url'] == f"/api/router/area/chicago-north/{manifest['sha256']}.bin"
    assert a['package']['ways_url'].endswith('.ways.bin')
    path, sha = svc.package_file('chicago-north')
    assert sha == manifest['sha256'] and path.read_bytes() == gz


def test_decompression_is_capped(svc, monkeypatch):
    svc.save_area('a', bbox=BBOX, create=True)
    monkeypatch.setattr(ras, 'MAX_RAW_BYTES', 1000)
    gz, manifest, _ = make_package(area='a', raw=b'\0' * 5000)
    with pytest.raises(RouterAreaError) as e:
        svc.install_package('a', gz, manifest)
    assert e.value.status == 413


def test_new_package_keeps_one_previous_and_moving_marks_stale(svc):
    svc.save_area('chicago-north', bbox=BBOX, create=True)
    svc.save_area('chicago-north-2', bbox=BBOX, create=True)  # shares the id prefix
    shas = []
    for i in range(3):
        gz, m, ways = make_package(raw=bytes([i]) * 100)
        svc.install_package('chicago-north', gz, m, ways)
        shas.append(m['sha256'])
    gz2, m2, _ = make_package(area='chicago-north-2', raw=b'other' * 10)
    svc.install_package('chicago-north-2', gz2, m2)

    names = sorted(p.name for p in svc.package_dir.iterdir())
    assert not any(shas[0][:12] in n for n in names)          # oldest one gone
    assert sum(shas[1][:12] in n for n in names) == 2          # previous kept (bin + ways)
    assert sum(shas[2][:12] in n for n in names) == 2          # current
    assert any(n.startswith('chicago-north-2-') for n in names)
    assert svc.package_file('chicago-north', shas[1])[1] == shas[1]
    with pytest.raises(RouterAreaError):
        svc.package_file('chicago-north', shas[0])

    a = svc.save_area('chicago-north', bbox=[41.9, -87.9, 42.1, -87.7])
    assert a['status'] == 'stale' and a['package'] is not None
    svc.delete_area('chicago-north')
    assert all(n.startswith('chicago-north-2-') for n in (p.name for p in svc.package_dir.iterdir()))


# --- the API ---

def test_area_crud_over_the_api(client):
    r = client.post('/api/router/areas', json={'id': 'north', 'name': 'North', 'bbox': BBOX})
    assert r.status_code == 201
    assert r.get_json()['area']['estimate']['guidance'] == 'comfortable'
    assert client.post('/api/router/areas', json={'id': 'north', 'bbox': BBOX}).status_code == 409
    assert client.post('/api/router/areas', json={'id': 'Bad Id', 'bbox': BBOX}).status_code == 400
    r = client.get('/api/router/areas')
    body = r.get_json()
    assert [a['id'] for a in body['areas']] == ['north']
    assert 'OpenStreetMap' in body['attribution'] and body['upload_configured'] is True
    assert client.put('/api/router/areas/north', json={'name': 'N2'}).get_json()['area']['name'] == 'N2'
    assert client.put('/api/router/areas/nope', json={'name': 'x'}).status_code == 404
    assert client.delete('/api/router/areas/north').status_code == 200
    assert client.get('/api/router/areas').get_json()['areas'] == []


def test_area_writes_need_csrf_or_the_token(client):
    from launch import app
    app.config['TESTING'] = False
    try:
        assert client.post('/api/router/areas', json={'id': 'x', 'bbox': BBOX}).status_code == 400  # no CSRF token
        assert client.post('/api/router/areas', json={'id': 'x', 'bbox': BBOX},
                           headers={'Authorization': 'Bearer wrong-token-0123456789abcdef'}).status_code == 400
        assert client.post('/api/router/areas', json={'id': 'x', 'bbox': BBOX}, headers=AUTH).status_code == 201
    finally:
        app.config['TESTING'] = True


def test_upload_needs_the_token(client, monkeypatch):
    client.post('/api/router/areas', json={'id': 'chicago-north', 'bbox': BBOX})
    gz, m, ways = make_package()
    assert upload(client, 'chicago-north', gz, m, headers={}).status_code == 401
    assert upload(client, 'chicago-north', gz, m,
                  headers={'Authorization': 'Bearer ' + 'x' * 40}).status_code == 401
    monkeypatch.setenv('ROUTER_UPLOAD_TOKEN', 'short')
    r = upload(client, 'chicago-north', gz, m)
    assert r.status_code == 503 and 'ROUTER_UPLOAD_TOKEN' in r.get_json()['message']
    monkeypatch.delenv('ROUTER_UPLOAD_TOKEN')
    assert upload(client, 'chicago-north', gz, m).status_code == 503
    assert client.get('/api/router/areas').get_json()['upload_configured'] is False


def test_upload_is_size_capped(client, monkeypatch):
    client.post('/api/router/areas', json={'id': 'chicago-north', 'bbox': BBOX})
    monkeypatch.setattr('app.api.router_bp.MAX_UPLOAD_BYTES', 100)
    gz, m, ways = make_package()
    assert upload(client, 'chicago-north', gz, m, ways).status_code == 413


def test_upload_then_serve(client):
    client.post('/api/router/areas', json={'id': 'chicago-north', 'bbox': BBOX})
    raw = bytes(range(256)) * 8
    gz, m, ways = make_package(raw=raw)
    assert upload(client, 'chicago-north', gz, {**m, 'sha256': '1' * 64}).status_code == 400
    r = upload(client, 'chicago-north', gz, m, ways)
    assert r.status_code == 200, r.get_json()
    area = r.get_json()['area']
    assert area['status'] == 'current'

    # Content-hashed URL: immutable, gzip on the wire.
    r = client.get(area['package']['url'], headers={'Accept-Encoding': 'gzip, br'})
    assert r.status_code == 200
    assert r.headers['Content-Encoding'] == 'gzip'
    assert 'immutable' in r.headers['Cache-Control']
    assert gzip.decompress(r.data) == raw
    # A client without gzip gets the raw bytes.
    r = client.get(area['package']['url'], headers={'Accept-Encoding': 'identity'})
    assert 'Content-Encoding' not in r.headers and r.data == raw
    assert client.get(area['package']['ways_url'], headers={'Accept-Encoding': 'gzip'}).status_code == 200

    # The unversioned URL revalidates by ETag.
    r = client.get('/api/router/area/chicago-north.bin', headers={'Accept-Encoding': 'gzip'})
    assert r.status_code == 200 and r.headers['Cache-Control'] == 'no-cache'
    r2 = client.get('/api/router/area/chicago-north.bin', headers={'If-None-Match': r.headers['ETag']})
    assert r2.status_code == 304 and not r2.data

    # Unknown hash, area or a malformed hash: 404.
    assert client.get(f"/api/router/area/chicago-north/{'0' * 64}.bin").status_code == 404
    assert client.get(f"/api/router/area/nope/{m['sha256']}.bin").status_code == 404
    assert client.get('/api/router/area/chicago-north/..%2F..%2Fareas.bin').status_code == 404
    assert client.get('/api/router/area/nope.bin').status_code == 404
