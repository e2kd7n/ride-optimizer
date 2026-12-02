"""job_history.json: the shared log of cron job runs.

Every cron job appends to the same file, and they can overlap (daily
analysis runs for minutes; cache cleanup and the health check are quick), so
the append is one locked read-modify-write (#668) rather than a read() then
a write() that could drop another job's record.
"""

from typing import Any, Dict

JOB_HISTORY_FILE = 'job_history.json'
MAX_JOBS = 100


def append_job_record(storage, record: Dict[str, Any], keep: int = MAX_JOBS) -> None:
    """Append ``record`` to job_history.json, keeping the newest ``keep``.

    A corrupt history is copied aside by JSONStorage and a fresh one started.
    """
    def _append(history):
        if not isinstance(history, dict) or not isinstance(history.get('jobs'), list):
            history = {'jobs': []}
        history['jobs'] = (history['jobs'] + [record])[-keep:]
        return history

    storage.update(JOB_HISTORY_FILE, _append, default={'jobs': []}, reset_if_corrupt=True)
