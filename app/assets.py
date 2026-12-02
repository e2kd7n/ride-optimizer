"""Content-hash versioning for local static assets (#660).

Templates write ``{{ asset_url('/js/common.js') }}``, which renders as
``/js/common.js?v=<hash>``. serve_static then gives a long, immutable cache
lifetime only to a request whose ``v`` matches the file's *current* hash;
anything else (an unversioned URL from a standalone static page, a stale or
hand-written ``?v=N``) keeps the default revalidate-every-time behaviour, so
nothing can get pinned to an old copy.

Hashes are memoised per (path, mtime, size), so a redeploy or an edit during
development is picked up without a restart.
"""

import hashlib
import os
import threading
from typing import Dict, Optional, Tuple

IMMUTABLE_MAX_AGE = 365 * 24 * 3600

_cache: Dict[str, Tuple[Tuple[int, int], str]] = {}
_lock = threading.Lock()


def _resolve(static_dir: str, rel_path: str) -> Optional[str]:
    """Absolute path of rel_path inside static_dir, or None if it escapes or is missing."""
    root = os.path.realpath(static_dir)
    full = os.path.realpath(os.path.join(root, rel_path.lstrip('/')))
    if os.path.commonpath([root, full]) != root or not os.path.isfile(full):
        return None
    return full


def content_hash(static_dir: str, rel_path: str) -> Optional[str]:
    """Short content hash of a static file, or None if it doesn't exist."""
    full = _resolve(static_dir, rel_path)
    if full is None:
        return None
    st = os.stat(full)
    key = (st.st_mtime_ns, st.st_size)
    with _lock:
        hit = _cache.get(full)
        if hit and hit[0] == key:
            return hit[1]
    h = hashlib.sha256()
    with open(full, 'rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
    digest = h.hexdigest()[:12]
    with _lock:
        _cache[full] = (key, digest)
    return digest


def asset_url(static_dir: str, path: str) -> str:
    """``path`` with ``?v=<content hash>`` appended (unchanged if the file is missing)."""
    digest = content_hash(static_dir, path)
    return f'{path}?v={digest}' if digest else path


def is_current_version(static_dir: str, rel_path: str, version: Optional[str]) -> bool:
    return bool(version) and version == content_hash(static_dir, rel_path)
