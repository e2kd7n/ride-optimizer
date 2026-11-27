"""Blueprint + page tests for Data Cleanup (#633)."""

import json

import pytest

from app.services.cleanup_service import CleanupService
from tests.test_cleanup_service import FakeGarmin, garmin_raw, strava_row


@pytest.fixture
def cleanup_client(tmp_path):
    from launch import app
    app.config['TESTING'] = True
    cache = tmp_path / 'cache'
    cache.mkdir()
    (cache / 'activities.json').write_text(json.dumps(
        {'timestamp': 'x', 'count': 1, 'activities': [strava_row(100, 0, name='Coffee loop')]}))
    fake = FakeGarmin([garmin_raw(1, 0), garmin_raw(2, 1)])
    svc = CleanupService(lambda: fake, data_dir=tmp_path / 'cleanup', cache_dir=cache,
                         write_interval_s=0, sleep=lambda s: None)
    svc.initialize()
    previous = app.container.cleanup_service
    app.container.cleanup_service = svc
    try:
        with app.test_client() as client:
            yield client, svc, fake
    finally:
        app.container.cleanup_service = previous


def test_page_renders_with_nav_entry(cleanup_client):
    client, _, _ = cleanup_client
    resp = client.get('/cleanup.html')
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert 'Data Cleanup' in html and '/js/cleanup.js' in html
    assert 'href="/cleanup.html"' in html and 'aria-current="page"' in html


def test_status_before_and_after_refresh(cleanup_client):
    client, svc, _ = cleanup_client
    s = client.get('/api/cleanup/status').get_json()
    assert s['garmin_connected'] is True and s['history_fetched_at'] is None
    svc._refresh(True)
    s = client.get('/api/cleanup/status').get_json()
    assert s['history_count'] == 2 and s['counts']['groups'] == 1


def test_decision_run_flow(cleanup_client):
    client, svc, fake = cleanup_client
    svc._refresh(True)
    findings = client.get('/api/cleanup/findings').get_json()
    g = findings['groups'][0]
    assert g['status'] == 'open'
    bad = client.post('/api/cleanup/decision', json={'item_id': g['id'], 'state': 'strava_deleted'})
    assert bad.status_code == 400
    ok = client.post('/api/cleanup/decision', json={'item_id': g['id'], 'state': 'approved'})
    assert ok.status_code == 200 and ok.get_json()['decision']['keep'] == g['keeper_id']
    assert client.get('/api/cleanup/findings').get_json()['groups'][0]['status'] == 'queued'
    assert client.post('/api/cleanup/run').status_code == 200
    svc._run_thread.join(timeout=10)
    assert client.get('/api/cleanup/findings').get_json()['groups'][0]['status'] == 'done'
    assert len(fake.acts) == 1
    # Nothing left to run.
    assert client.post('/api/cleanup/run').status_code == 400


def test_bulk_renames_endpoints(cleanup_client):
    client, svc, fake = cleanup_client
    del fake.acts[2]
    svc._refresh(True)
    preview = client.get('/api/cleanup/bulk-renames').get_json()
    assert preview['high_confidence'] == 1 and preview['criteria']
    r = client.post('/api/cleanup/bulk-renames', json={}).get_json()
    assert r['approved'] == 1


def test_missing_item_id(cleanup_client):
    client, _, _ = cleanup_client
    assert client.post('/api/cleanup/decision', json={}).status_code == 400
