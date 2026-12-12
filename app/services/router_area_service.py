"""
RouterAreaService: the own router's routing areas and graph packages (#646).

The rider defines routing areas (#653): an id, a name and a box. The Pi
stores the definitions in data/router/areas.json. That is a cheap JSON write:
the Pi never builds a graph (ARCHITECTURE.md R4). The dev box reads the list,
builds each area's package (tools/router/publish.js) and uploads it here.
Each upload is checked before it is installed:

  - it is format v2 (the version static/js/router/graph-format.js decodes)
    and built for this area and this definition of it (bbox hash);
  - graph.bin, gzipped for the upload, inflates to exactly manifest.bytes
    and its SHA-256 matches manifest.sha256;
  - the optional ways.bin debug sidecar is 4 bytes per edge.

Packages are stored gzipped, under content-hashed names
(data/router/packages/<id>-<sha12>.bin.gz), so they can be served with
`Cache-Control: immutable`. The previous package is kept, so a page that
loaded the old manifest a moment ago can still fetch its file.

The packages hold OSM data (ODbL). They are served only to this app's own
pages, never published (#653).
"""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import re
import threading
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from src.json_storage import JSONStorage, secure_chmod
from src.secure_logger import SecureLogger

logger = SecureLogger(__name__)

DATA_DIR = Path('data') / 'router'
AREAS_FILE = 'areas.json'
PACKAGE_DIR = 'packages'

FORMAT = 'ride-optimizer-graph'
FORMAT_VERSION = 2
ATTRIBUTION = '© OpenStreetMap contributors, ODbL 1.0 (https://www.openstreetmap.org/copyright)'

AREA_ID_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,39}$')
SHA_RE = re.compile(r'^[0-9a-f]{64}$')
MAX_NAME_LEN = 80

# Upload caps: an 800 km² area is ~2 MiB gzipped and ~6 MiB raw (M0, v2).
MAX_UPLOAD_BYTES = 64 * 1024 * 1024
MAX_RAW_BYTES = 256 * 1024 * 1024

# Size guidance (ARCHITECTURE.md §4.1, from the M0 measurements): dense
# urban/suburban land costs about 0.33 MiB gzipped per 100 km² in format v2.
GZIP_MIB_PER_100_KM2 = 0.33
GUIDANCE = (  # (max km², level, text)
    (400, 'instant', 'Loads instantly.'),
    (1000, 'comfortable', 'Loads in about a second on a phone.'),
    (2500, 'acceptable', 'A few seconds to load on a phone; fine on Wi-Fi.'),
    (5000, 'large', 'Large: slow to load on a phone. Consider a smaller area.'),
)
SPLIT_KM2 = 5000      # above this, suggest splitting into several areas
MAX_AREA_KM2 = 10000  # refused outright


class RouterAreaError(ValueError):
    """A request the service refuses; ``status`` is the HTTP status to answer."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')


def area_km2(bbox: List[float]) -> float:
    s, w, n, e = bbox
    return (n - s) * 111.32 * (e - w) * 111.32 * math.cos(math.radians((s + n) / 2))


def size_estimate(bbox: List[float]) -> Dict[str, Any]:
    """What a package for this box will cost to download and load, and the
    guidance the UI shows while the rider draws it."""
    km2 = area_km2(bbox)
    level, text = 'split', 'Too large for one package: split it into several areas.'
    for limit, lv, tx in GUIDANCE:
        if km2 <= limit:
            level, text = lv, tx
            break
    return {
        'area_km2': round(km2, 1),
        'gzip_mib': round(km2 / 100 * GZIP_MIB_PER_100_KM2, 1),
        'guidance': level,
        'message': text,
    }


def definition_hash(bbox: List[float]) -> str:
    """Identifies what a package must be built from. Renaming an area doesn't
    change it; moving or resizing it does."""
    canon = json.dumps({'bbox': [round(float(v), 6) for v in bbox]}, separators=(',', ':'))
    return hashlib.sha256(canon.encode()).hexdigest()[:16]


def validate_bbox(bbox: Any) -> List[float]:
    if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
        raise RouterAreaError('bbox must be [south, west, north, east]')
    try:
        s, w, n, e = (float(v) for v in bbox)
    except (TypeError, ValueError):
        raise RouterAreaError('bbox values must be numbers')
    if not all(math.isfinite(v) for v in (s, w, n, e)):
        raise RouterAreaError('bbox values must be finite')
    if not (-85 <= s < n <= 85) or not (-180 <= w < e <= 180):
        raise RouterAreaError('bbox must have south < north and west < east, inside ±85° latitude')
    out = [round(v, 6) for v in (s, w, n, e)]
    km2 = area_km2(out)
    if km2 > MAX_AREA_KM2:
        raise RouterAreaError(
            f'Area is {km2:,.0f} km²; the limit is {MAX_AREA_KM2:,} km². Split it into several areas.')
    return out


def validate_id(area_id: Any) -> str:
    if not isinstance(area_id, str) or not AREA_ID_RE.match(area_id):
        raise RouterAreaError('id must be 1–40 lowercase letters, digits or dashes, starting with a letter or digit')
    return area_id


def _inflate_capped(data: bytes, cap: int) -> bytes:
    """gunzip `data`, refusing more than `cap` bytes of output (no zip bombs)."""
    d = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
    try:
        out = d.decompress(data, cap + 1)
    except zlib.error as exc:
        raise RouterAreaError(f'not valid gzip: {exc}')
    if len(out) > cap or d.unconsumed_tail:
        raise RouterAreaError('package is too large when decompressed', 413)
    if not d.eof:
        raise RouterAreaError('gzip stream is truncated')
    return out


class RouterAreaService:

    def __init__(self, data_dir: Path | str = DATA_DIR):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.package_dir = self.data_dir / PACKAGE_DIR
        self.storage = JSONStorage(str(self.data_dir))
        self._install_lock = threading.Lock()

    # --- reading ---

    def _read(self) -> Dict[str, Any]:
        data = self.storage.read(AREAS_FILE, default=None)
        if not isinstance(data, dict) or not isinstance(data.get('areas'), dict):
            return {'areas': {}}
        return data

    def _public(self, area: Dict[str, Any]) -> Dict[str, Any]:
        out = {k: area.get(k) for k in ('id', 'name', 'bbox', 'created_at', 'updated_at')}
        out['definition_hash'] = definition_hash(area['bbox'])
        out['estimate'] = size_estimate(area['bbox'])
        pkg = area.get('package')
        if not pkg:
            out['package'] = None
            out['status'] = 'missing'
            return out
        built_for = (pkg.get('manifest', {}).get('definition') or {}).get('hash')
        out['status'] = 'current' if built_for == out['definition_hash'] else 'stale'
        sha = pkg['sha256']
        out['package'] = {
            'sha256': sha,
            'url': f"/api/router/area/{area['id']}/{sha}.bin",
            'ways_url': f"/api/router/area/{area['id']}/{sha}.ways.bin" if pkg.get('ways_file') else None,
            'gzip_bytes': pkg.get('gzip_bytes'),
            'installed_at': pkg.get('installed_at'),
            'manifest': pkg.get('manifest'),
        }
        return out

    def list_areas(self) -> List[Dict[str, Any]]:
        areas = self._read()['areas']
        return [self._public(a) for _, a in sorted(areas.items())]

    def get_area(self, area_id: str) -> Dict[str, Any]:
        area = self._read()['areas'].get(validate_id(area_id))
        if not area:
            raise RouterAreaError(f'No routing area "{area_id}"', 404)
        return self._public(area)

    # --- area definitions ---

    def save_area(self, area_id: str, name: Optional[str] = None, bbox: Any = None,
                  create: bool = False) -> Dict[str, Any]:
        """Create (create=True) or update an area. An update may change the
        name, the box or both; a changed box marks the package stale."""
        validate_id(area_id)
        if name is not None:
            if not isinstance(name, str) or not name.strip() or len(name) > MAX_NAME_LEN:
                raise RouterAreaError(f'name must be 1–{MAX_NAME_LEN} characters')
            name = name.strip()
        box = validate_bbox(bbox) if bbox is not None else None
        result: Dict[str, Any] = {}

        def mutate(data):
            data = data if isinstance(data, dict) and isinstance(data.get('areas'), dict) else {'areas': {}}
            areas = data['areas']
            now = _now()
            if create:
                if area_id in areas:
                    raise RouterAreaError(f'Routing area "{area_id}" already exists', 409)
                if box is None:
                    raise RouterAreaError('bbox is required')
                areas[area_id] = {'id': area_id, 'name': name or area_id, 'bbox': box,
                                  'created_at': now, 'updated_at': now, 'package': None}
            else:
                area = areas.get(area_id)
                if not area:
                    raise RouterAreaError(f'No routing area "{area_id}"', 404)
                if name is not None:
                    area['name'] = name
                if box is not None:
                    area['bbox'] = box
                area['updated_at'] = now
            result['area'] = areas[area_id]
            return data

        self.storage.update(AREAS_FILE, mutate, default={'areas': {}})
        return self._public(result['area'])

    def delete_area(self, area_id: str) -> None:
        validate_id(area_id)
        found = {}

        def mutate(data):
            areas = (data or {}).get('areas') or {}
            found['area'] = areas.pop(area_id, None)
            return {'areas': areas}

        self.storage.update(AREAS_FILE, mutate, default={'areas': {}})
        if not found.get('area'):
            raise RouterAreaError(f'No routing area "{area_id}"', 404)
        self._remove_files(area_id, keep=())

    # --- packages ---

    def install_package(self, area_id: str, graph_gz: bytes, manifest: Any,
                        ways_gz: Optional[bytes] = None) -> Dict[str, Any]:
        """Verify an uploaded package and make it the area's current one."""
        area = self._read()['areas'].get(validate_id(area_id))
        if not area:
            raise RouterAreaError(f'No routing area "{area_id}"', 404)
        if not isinstance(manifest, dict):
            raise RouterAreaError('manifest must be a JSON object')
        if manifest.get('format') != FORMAT or manifest.get('version') != FORMAT_VERSION:
            raise RouterAreaError(
                f"manifest is {manifest.get('format')} v{manifest.get('version')}; "
                f'this server takes {FORMAT} v{FORMAT_VERSION}')
        if manifest.get('area') != area_id:
            raise RouterAreaError(f"package was built for area \"{manifest.get('area')}\", not \"{area_id}\"")
        want = definition_hash(area['bbox'])
        got = (manifest.get('definition') or {}).get('hash')
        if got != want:
            raise RouterAreaError(
                'package was built for a different definition of this area (it was moved or '
                'resized since); rebuild it', 409)
        sha = manifest.get('sha256')
        if not isinstance(sha, str) or not SHA_RE.match(sha):
            raise RouterAreaError('manifest.sha256 is missing or malformed')
        expected_bytes = manifest.get('bytes')
        edges = manifest.get('edges')
        if not isinstance(expected_bytes, int) or not isinstance(edges, int) or expected_bytes <= 0 or edges < 0:
            raise RouterAreaError('manifest.bytes and manifest.edges must be integers')

        raw = _inflate_capped(graph_gz, MAX_RAW_BYTES)
        if len(raw) != expected_bytes:
            raise RouterAreaError(f'graph.bin is {len(raw)} bytes; the manifest says {expected_bytes}')
        if hashlib.sha256(raw).hexdigest() != sha:
            raise RouterAreaError('graph.bin does not match manifest.sha256')
        if ways_gz is not None:
            ways = _inflate_capped(ways_gz, MAX_RAW_BYTES)
            if len(ways) != 4 * edges:
                raise RouterAreaError('ways.bin does not match the graph (4 bytes per edge)')

        stem = f'{area_id}-{sha[:12]}'
        with self._install_lock:
            self.package_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            self._write_atomic(self.package_dir / f'{stem}.bin.gz', graph_gz)
            if ways_gz is not None:
                self._write_atomic(self.package_dir / f'{stem}.ways.bin.gz', ways_gz)
            pkg = {
                'sha256': sha,
                'file': f'{stem}.bin.gz',
                'ways_file': f'{stem}.ways.bin.gz' if ways_gz is not None else None,
                'gzip_bytes': len(graph_gz),
                'installed_at': _now(),
                'manifest': manifest,
            }
            result: Dict[str, Any] = {}

            def mutate(data):
                areas = (data or {}).get('areas') or {}
                current = areas.get(area_id)
                if not current:
                    raise RouterAreaError(f'No routing area "{area_id}"', 404)
                old = current.get('package')
                if old and old.get('sha256') != sha:
                    current['previous_package'] = {k: old.get(k) for k in ('sha256', 'file', 'ways_file')}
                current['package'] = pkg
                result['area'] = current
                return {'areas': areas}

            self.storage.update(AREAS_FILE, mutate, default={'areas': {}})
            prev = result['area'].get('previous_package') or {}
            self._remove_files(area_id, keep={pkg['file'], pkg['ways_file'], prev.get('file'), prev.get('ways_file')})
        logger.info('Installed router package %s (%d bytes gzipped, %d edges)', stem, len(graph_gz), edges)
        return self._public(result['area'])

    def package_file(self, area_id: str, sha: Optional[str] = None,
                     ways: bool = False) -> Tuple[Path, str]:
        """The stored gzip file for an area's current package, or for the
        given hash if it's the current or previous one. Returns (path, sha)."""
        area = self._read()['areas'].get(validate_id(area_id))
        if not area or not area.get('package'):
            raise RouterAreaError(f'No package for routing area "{area_id}"', 404)
        for pkg in (area['package'], area.get('previous_package') or {}):
            if sha is None or pkg.get('sha256') == sha:
                name = pkg.get('ways_file') if ways else pkg.get('file')
                if not name:
                    break
                path = self.package_dir / name
                if not path.is_file():
                    break
                return path, pkg['sha256']
        raise RouterAreaError('No such package file', 404)

    # --- files ---

    def _write_atomic(self, path: Path, data: bytes) -> None:
        tmp = path.with_name(path.name + '.tmp')
        with open(tmp, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        secure_chmod(path)

    def _remove_files(self, area_id: str, keep) -> None:
        if not self.package_dir.is_dir():
            return
        keep = {k for k in keep if k}
        for path in self.package_dir.glob(f'{area_id}-*'):
            # "<id>-<12 hex>.…" only: another area's id may start with this one's.
            rest = path.name[len(area_id) + 1:]
            if not re.match(r'^[0-9a-f]{12}\.', rest) or path.name in keep:
                continue
            try:
                path.unlink()
            except OSError as exc:
                logger.warning('Could not remove old router package %s: %s', path.name, exc)


def gunzip(data: bytes) -> bytes:
    """For the rare client that doesn't accept gzip."""
    return gzip.decompress(data)
