"""
The worker's one parsed copy of data/cache/activities.json (#461, #655).

Parsed and converted to Activity objects once, then served until the file
changes on disk (mtime + size). Every reader in the worker goes through
here: stats/data blueprints, the chat tools, AnalysisService.get_activities()
and the Explore coverage tracker.

Loads are single-flight: after a write (fetch, Garmin sync, gear backfill)
the first caller parses while concurrent callers wait for its result,
instead of each of the gunicorn threads parsing the ~75 MB file at once.

The returned list is SHARED across callers and threads — treat it as
read-only. Copy (``list(...)``) before sorting or mutating.
"""

import json
import threading
from pathlib import Path
from typing import List, Optional, Tuple

from src.secure_logger import SecureLogger

logger = SecureLogger(__name__)

_CACHE_PATH = Path('data/cache/activities.json')
_guard = threading.Lock()        # protects _memo; never held across a parse
_load_lock = threading.Lock()    # one parse at a time
_memo = {'stamp': None, 'activities': []}


def _stamp() -> Optional[Tuple[int, int]]:
    try:
        st = _CACHE_PATH.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _memoized(stamp) -> Optional[List]:
    with _guard:
        if _memo['stamp'] == stamp:
            return _memo['activities']
    return None


def _publish(stamp, activities: List) -> List:
    with _guard:
        _memo['stamp'] = stamp
        _memo['activities'] = activities
    return activities


def load_cached_activities() -> List:
    """Activity objects from data/cache/activities.json, cached by file stamp.

    Returns [] if the cache file is missing or unreadable.
    """
    from src.data_fetcher import Activity

    stamp = _stamp()
    if stamp is None:
        return _publish(None, [])
    hit = _memoized(stamp)
    if hit is not None:
        return hit

    with _load_lock:
        # Whoever held the lock may just have loaded this very version.
        stamp = _stamp()
        if stamp is None:
            return _publish(None, [])
        hit = _memoized(stamp)
        if hit is not None:
            return hit
        # Drop the stale list first so the old and new copies don't peak
        # together (requests already holding it keep their reference).
        _publish(None, [])
        try:
            with open(_CACHE_PATH, 'r', encoding='utf-8') as f:
                raw = json.load(f)
            rows = raw if isinstance(raw, list) else raw.get('activities', [])
            activities = [Activity.from_dict(a) for a in rows]
        except Exception as e:
            logger.warning(f"Could not load activities cache: {e}")
            activities = []   # memoized too: don't re-parse a bad file per request
        return _publish(stamp, activities)
