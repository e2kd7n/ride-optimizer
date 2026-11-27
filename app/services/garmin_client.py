"""
Garmin Connect client interface (#636).

``GarminService`` talks to Garmin only through the small ``GarminClient``
protocol below, so the library behind it can be swapped without touching the
service, the sync jobs or the Data Cleanup work (#628) built on top.

``GarthClient`` is the current implementation. ``garth`` was deprecated by its
author in Nov 2026 and is pinned to 0.8.0 (requirements.txt). The recorded
migration target is ``python-garminconnect`` (>= 0.3.x, which no longer
depends on garth); see #636 for the decision and the follow-up issue.

Unlike the old code, ``GarthClient`` owns a private ``garth.Client`` instance
instead of the process-global ``garth.client``, so a connect can't swap tokens
under a running sync, and every call has a timeout.
"""

from __future__ import annotations

import threading
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol

# Seconds per Garmin HTTP call. Without a bound, an expired-token refresh was
# seen hanging forever, taking one of gunicorn's four threads out of service.
GARMIN_TIMEOUT_SECONDS = 30

ACTIVITY_LIST_PATH = '/activitylist-service/activities/search/activities'
ACTIVITY_DETAILS_PATH = '/activity-service/activity/{activity_id}/details'
ACTIVITY_PATH = '/activity-service/activity/{activity_id}'
DEVICES_PATHS = ('/device-service/deviceregistration/devices',
                 '/device-service/deviceregistration/devices/historical')


class GarminHTTPError(Exception):
    """A Garmin call failed with an HTTP status (429 rate limit, 404 gone,
    400 NAME_TOO_LARGE, ...). ``status`` is None for non-HTTP failures."""

    def __init__(self, status: Optional[int], message: str, body: str = ''):
        super().__init__(message)
        self.status = status
        self.body = body or ''


def _wrap_http_error(e: Exception) -> GarminHTTPError:
    inner = getattr(e, 'error', None) or e
    resp = getattr(inner, 'response', None)
    status = getattr(resp, 'status_code', None)
    body = ''
    try:
        body = resp.text if resp is not None else ''
    except Exception:
        pass
    return GarminHTTPError(status, str(e), body)


class GarminClient(Protocol):
    """The Garmin Connect operations the app needs."""

    def resume(self, token_dir: Path) -> bool:
        """Load saved tokens from ``token_dir``; True if usable tokens were found.
        Must not make a network call."""

    def login(self, email: str, password: str, token_dir: Path) -> Optional[str]:
        """Log in, save tokens to ``token_dir``, return the display name if known."""

    def list_activities(self, start_date: Optional[date], end_date: Optional[date],
                        start: int, limit: int) -> List[Dict[str, Any]]:
        """One page of the activity list (Garmin's search endpoint), newest first."""

    def activity_details(self, activity_id: int) -> Optional[Dict[str, Any]]:
        """Activity details including ``geoPolylineDTO`` (the GPS track)."""

    def get_activity(self, activity_id: int) -> Optional[Dict[str, Any]]:
        """The activity summary (incl. ``activityName`` and ``metadataDTO``);
        None when Garmin answers 404. Other failures raise GarminHTTPError."""

    def delete_activity(self, activity_id: int) -> None:
        """Delete an activity. Raises GarminHTTPError on failure."""

    def rename_activity(self, activity_id: int, name: str) -> None:
        """Set an activity's name. Raises GarminHTTPError on failure."""

    def list_devices(self) -> List[Dict[str, Any]]:
        """Registered and historical devices (``deviceId`` + display names)."""


class GarthClient:
    """``GarminClient`` backed by a private ``garth.Client`` instance."""

    def __init__(self, timeout: int = GARMIN_TIMEOUT_SECONDS):
        from garth.http import Client

        self._client = Client()
        try:
            self._client.configure(timeout=timeout, telemetry_enabled=False)
        except TypeError:  # garth without telemetry support
            self._client.configure(timeout=timeout)
        # garth refreshes OAuth2 tokens inside requests; serialise calls so two
        # threads never refresh (or log in) at the same time on one client.
        self._lock = threading.RLock()

    def resume(self, token_dir: Path) -> bool:
        with self._lock:
            self._client.load(str(token_dir))
            return self._client.oauth1_token is not None

    def login(self, email: str, password: str, token_dir: Path) -> Optional[str]:
        with self._lock:
            self._client.login(email, password)
            token_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            self._client.dump(str(token_dir))
            try:
                return self._client.username
            except Exception:
                return None

    def list_activities(self, start_date: Optional[date], end_date: Optional[date],
                        start: int, limit: int) -> List[Dict[str, Any]]:
        params = {'start': str(start), 'limit': str(limit)}
        if start_date is not None:
            params['startDate'] = start_date.isoformat()
        if end_date is not None:
            params['endDate'] = end_date.isoformat()
        with self._lock:
            raw = self._client.connectapi(ACTIVITY_LIST_PATH, params=params)
        return raw if isinstance(raw, list) else []

    def activity_details(self, activity_id: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            details = self._client.connectapi(
                ACTIVITY_DETAILS_PATH.format(activity_id=int(activity_id)),
                params={'maxPolylineSize': 4000},
            )
        return details if isinstance(details, dict) else None

    # -- cleanup operations (#630/#631) ------------------------------------

    def _request(self, method: str, path: str, **kwargs):
        from garth.exc import GarthException
        try:
            with self._lock:
                return self._client.request(method, 'connectapi', path, api=True, **kwargs)
        except GarthException as e:
            raise _wrap_http_error(e) from e

    def get_activity(self, activity_id: int) -> Optional[Dict[str, Any]]:
        try:
            resp = self._request('GET', ACTIVITY_PATH.format(activity_id=int(activity_id)))
        except GarminHTTPError as e:
            if e.status == 404:
                return None
            raise
        if resp.status_code == 204:
            return None
        try:
            data = resp.json()
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def delete_activity(self, activity_id: int) -> None:
        self._request('DELETE', ACTIVITY_PATH.format(activity_id=int(activity_id)))

    def rename_activity(self, activity_id: int, name: str) -> None:
        self._request('PUT', ACTIVITY_PATH.format(activity_id=int(activity_id)),
                      json={'activityId': int(activity_id), 'activityName': name})

    def list_devices(self) -> List[Dict[str, Any]]:
        devices: List[Dict[str, Any]] = []
        for path in DEVICES_PATHS:
            try:
                resp = self._request('GET', path)
                data = resp.json() if resp.status_code != 204 else []
            except (GarminHTTPError, ValueError):
                continue
            if isinstance(data, list):
                devices.extend(d for d in data if isinstance(d, dict))
        return devices
