"""
Own router API (#646): routing areas and their graph packages.

  GET    /api/router/areas                    area definitions, each with its size
                                              estimate, package status and manifest
  POST   /api/router/areas                    {id, name?, bbox: [S, W, N, E]}: define an area
  PUT    /api/router/areas/<id>               {name?, bbox?}: rename, move or resize
  DELETE /api/router/areas/<id>               remove an area and its package
  PUT    /api/router/area/<id>/package        upload a built package (dev box only,
                                              bearer token): multipart graph (gzip),
                                              manifest (JSON), ways (gzip, optional)
  GET    /api/router/area/<id>/<sha256>.bin        the package, Cache-Control: immutable
  GET    /api/router/area/<id>/<sha256>.ways.bin   its way-id debug sidecar
  GET    /api/router/area/<id>.bin            the current package, revalidated by ETag

The Pi only stores and serves files here. The graph is built on the dev box
(tools/router/publish.js) and never on the Pi (ARCHITECTURE.md R4), so there
are no planning endpoints.

Auth: the package upload needs `Authorization: Bearer $ROUTER_UPLOAD_TOKEN`
(set in the Pi's .env and the dev box's). The area endpoints take the same
token, or the usual CSRF token when the browser calls them. The packages are
OSM-derived (ODbL) and only ever served to this app behind the front door;
they are never published (#653).
"""

import hmac
import json
import os

from flask import Blueprint, Response, current_app, jsonify, request

from app.extensions import limiter
from app.services.router_area_service import (
    ATTRIBUTION, MAX_UPLOAD_BYTES, SHA_RE, RouterAreaError, RouterAreaService, gunzip,
)
from src.secure_logger import SecureLogger

logger = SecureLogger(__name__)

bp = Blueprint('router', __name__, url_prefix='/api/router')

TOKEN_ENV = 'ROUTER_UPLOAD_TOKEN'
MIN_TOKEN_LEN = 24
IMMUTABLE_MAX_AGE = 365 * 24 * 3600


def _svc() -> RouterAreaService:
    svc = current_app.extensions.get('router_area_service')
    if svc is None:
        svc = RouterAreaService()
        current_app.extensions['router_area_service'] = svc
    return svc


def _configured_token():
    token = os.environ.get(TOKEN_ENV, '')
    return token if len(token) >= MIN_TOKEN_LEN else None


def _bearer_ok() -> bool:
    token = _configured_token()
    header = request.headers.get('Authorization', '')
    if not token or not header.startswith('Bearer '):
        return False
    return hmac.compare_digest(header[len('Bearer '):].strip().encode(), token.encode())


def _check_write_auth() -> None:
    """Area edits take the dev box's bearer token or the browser's CSRF
    token. The blueprint is exempt from the global CSRF check (factory.py),
    so it is done here: CSRFError goes to the app's 400 handler."""
    if _bearer_ok() or not current_app.config.get('WTF_CSRF_ENABLED', True):
        return
    csrf = current_app.extensions.get('csrf')
    if csrf is not None:
        csrf.protect()


def _error(exc: RouterAreaError):
    return jsonify({'status': 'error', 'message': str(exc)}), exc.status


@bp.route('/areas', methods=['GET'])
def list_areas():
    return jsonify({
        'areas': _svc().list_areas(),
        'attribution': ATTRIBUTION,
        'upload_configured': _configured_token() is not None,
    })


@bp.route('/areas', methods=['POST'])
@limiter.limit("30 per minute")
def create_area():
    _check_write_auth()
    data = request.get_json(silent=True) or {}
    try:
        area = _svc().save_area(data.get('id'), name=data.get('name'), bbox=data.get('bbox'), create=True)
    except RouterAreaError as exc:
        return _error(exc)
    return jsonify({'status': 'ok', 'area': area}), 201


@bp.route('/areas/<area_id>', methods=['PUT'])
@limiter.limit("30 per minute")
def update_area(area_id):
    _check_write_auth()
    data = request.get_json(silent=True) or {}
    try:
        area = _svc().save_area(area_id, name=data.get('name'), bbox=data.get('bbox'))
    except RouterAreaError as exc:
        return _error(exc)
    return jsonify({'status': 'ok', 'area': area})


@bp.route('/areas/<area_id>', methods=['DELETE'])
@limiter.limit("30 per minute")
def delete_area(area_id):
    _check_write_auth()
    try:
        _svc().delete_area(area_id)
    except RouterAreaError as exc:
        return _error(exc)
    return jsonify({'status': 'ok'})


@bp.route('/area/<area_id>/package', methods=['PUT'])
@limiter.limit("10 per minute")
def upload_package(area_id):
    if _configured_token() is None:
        return jsonify({'status': 'error', 'message':
                        f'Package uploads are not set up: set {TOKEN_ENV} (at least '
                        f'{MIN_TOKEN_LEN} characters) in the server\'s .env'}), 503
    if not _bearer_ok():
        return jsonify({'status': 'error', 'message': 'A valid upload token is required'}), 401
    length = request.content_length
    if length is None:
        return jsonify({'status': 'error', 'message': 'Content-Length is required'}), 411
    if length > MAX_UPLOAD_BYTES:
        return jsonify({'status': 'error', 'message':
                        f'Upload is {length} bytes; the limit is {MAX_UPLOAD_BYTES}'}), 413
    graph = request.files.get('graph')
    manifest_part = request.files.get('manifest')
    if graph is None or manifest_part is None:
        return jsonify({'status': 'error', 'message': 'multipart parts "graph" and "manifest" are required'}), 400
    try:
        manifest = json.loads(manifest_part.read().decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        return jsonify({'status': 'error', 'message': 'manifest is not valid JSON'}), 400
    ways = request.files.get('ways')
    try:
        area = _svc().install_package(area_id, graph.read(), manifest, ways.read() if ways else None)
    except RouterAreaError as exc:
        return _error(exc)
    return jsonify({'status': 'ok', 'area': area})


def _serve_gz(path, sha, immutable):
    etag = f'"{sha}"'
    headers = {'ETag': etag, 'Vary': 'Accept-Encoding', 'X-Content-Type-Options': 'nosniff'}
    if immutable:
        headers['Cache-Control'] = f'public, max-age={IMMUTABLE_MAX_AGE}, immutable'
    else:
        headers['Cache-Control'] = 'no-cache'
    if etag in [t.strip() for t in request.headers.get('If-None-Match', '').split(',')]:
        return Response(status=304, headers=headers)
    data = path.read_bytes()
    if 'gzip' in request.headers.get('Accept-Encoding', '').lower():
        headers['Content-Encoding'] = 'gzip'
    else:
        data = gunzip(data)
    return Response(data, mimetype='application/octet-stream', headers=headers)


@bp.route('/area/<area_id>/<sha>.bin', methods=['GET'])
def package_by_hash(area_id, sha):
    if not SHA_RE.match(sha):
        return jsonify({'status': 'error', 'message': 'Not found'}), 404
    try:
        path, sha = _svc().package_file(area_id, sha)
    except RouterAreaError as exc:
        return _error(exc)
    return _serve_gz(path, sha, immutable=True)


@bp.route('/area/<area_id>/<sha>.ways.bin', methods=['GET'])
def ways_by_hash(area_id, sha):
    if not SHA_RE.match(sha):
        return jsonify({'status': 'error', 'message': 'Not found'}), 404
    try:
        path, sha = _svc().package_file(area_id, sha, ways=True)
    except RouterAreaError as exc:
        return _error(exc)
    return _serve_gz(path, sha, immutable=True)


@bp.route('/area/<area_id>.bin', methods=['GET'])
def current_package(area_id):
    try:
        path, sha = _svc().package_file(area_id)
    except RouterAreaError as exc:
        return _error(exc)
    return _serve_gz(path, sha, immutable=False)
