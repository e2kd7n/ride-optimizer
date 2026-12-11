"""
Typed schema for config/config.yaml (#687).

This module is the one place each config default lives. ``ConfigManager``
validates the loaded YAML against ``AppConfigSchema`` at load time, so:

- an unknown key (a typo, or a setting nothing reads any more) raises
  ``ConfigValidationError`` naming its dotted path, instead of silently
  falling back to a default somewhere downstream;
- a wrong type (``max_activities: lots``) raises the same way;
- every key the code reads comes back filled in with its default.

Call sites read a value with :func:`setting` (or ``ConfigManager.get(key)``),
never with an inline ``config.get(key, <default>)`` — the default is the
``load_default`` below. :func:`setting` also works with a plain dict, a test
double or ``None`` in place of a ConfigManager, falling back to the schema
default, so classes in ``src/`` keep working when built without a config.

Values written as ``${VAR}`` placeholders (credentials, home/work
coordinates, ntfy settings) are substituted from the environment before
validation. Those fields are ``Raw``: an unset or empty variable must not
stop the app from starting — the code using them already copes with a
missing value.

Keys that were in config.yaml once and that nothing reads any more are
listed in ``RETIRED_KEYS``: a deployed config still carrying one is logged
and the key dropped, rather than refusing to start.

Copyright (c) 2024-2026 e2kd7n
Licensed under the MIT License - see LICENSE file for details.
"""

import copy
from typing import Any, Dict, List

from marshmallow import Schema, ValidationError, fields, pre_load, validate

from src.secure_logger import SecureLogger

logger = SecureLogger(__name__)


class ConfigValidationError(ValueError):
    """config.yaml does not match the schema. ``errors`` maps dotted key paths to messages."""

    def __init__(self, errors: Dict[str, List[str]], source: str = 'config'):
        self.errors = errors
        lines = '\n'.join(f'  {path}: {"; ".join(msgs)}' for path, msgs in sorted(errors.items()))
        super().__init__(f'Invalid configuration in {source}:\n{lines}')


class Num(fields.Field):
    """An int or float, returned unchanged (no int -> float conversion)."""

    default_error_messages = {'invalid': 'Not a valid number.'}

    def _deserialize(self, value, attr, data, **kwargs):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise self.make_error('invalid')
        return value


def _int(default, **kw):
    return fields.Integer(strict=True, load_default=default, **kw)


def _num(default, **kw):
    return Num(load_default=default, **kw)


def _str(default, **kw):
    return fields.String(load_default=default, **kw)


def _bool(default):
    return fields.Boolean(load_default=default)


def _raw():
    """A ${VAR}-substituted value: whatever the environment held, or None."""
    return fields.Raw(load_default=None, allow_none=True)


def _check_rate_limit(value):
    from limits import parse_many  # Flask-Limiter's own parser
    try:
        parse_many(value)
    except ValueError:
        raise ValidationError('Not a rate limit string like "40 per minute".') from None


def _rate(default):
    return _str(default, validate=_check_rate_limit)


_HHMM = validate.Regexp(r'^\d{1,2}:\d{2}$', error='Not a HH:MM time.')
_FRACTION = validate.Range(min=0, max=1)
_POSITIVE = validate.Range(min=0, min_inclusive=False)
_NON_NEGATIVE = validate.Range(min=0)


def section(schema_cls):
    """A nested section: may be left out, or left empty (all children commented out)."""
    return fields.Nested(schema_cls, load_default=lambda: schema_cls().load({}))


class _Section(Schema):
    """Base: unknown keys raise (marshmallow's default), empty sections allowed."""

    @pre_load
    def _empty_subsections(self, data, **kwargs):
        if isinstance(data, dict):
            for name, field in self.fields.items():
                if isinstance(field, fields.Nested) and name in data and data[name] is None:
                    data = {**data, name: {}}
        return data


# --- sections ---------------------------------------------------------------

class StravaSchema(_Section):
    client_id = _raw()
    client_secret = _raw()


class OrsSchema(_Section):
    api_key = _raw()


class ChatSchema(_Section):
    model = _str('claude-sonnet-5-5')
    effort = _str('low', validate=validate.OneOf(['low', 'medium', 'high', 'xhigh', 'max']))
    max_tokens = _int(16000, validate=_POSITIVE)
    max_tool_iterations = _int(6, validate=_POSITIVE)
    max_history_messages = _int(20, validate=_POSITIVE)
    timeout_seconds = _num(60, validate=_POSITIVE)
    total_timeout_seconds = _num(150, validate=_POSITIVE)
    fallbacks = _bool(True)


class ExplorationSchema(_Section):
    tile_zoom_level = _int(14, validate=validate.Range(min=1, max=20))  # TILE_ZOOM in coverage_tracker
    ors_timeout_seconds = _int(15, validate=_POSITIVE)
    ors_max_wait_seconds = _num(40, validate=_POSITIVE)
    ors_max_concurrent_calls = _int(2, validate=_POSITIVE)
    route_cache_ttl_seconds = _int(600, validate=_NON_NEGATIVE)
    water_polygon_cache_ttl_seconds = _int(0, validate=_NON_NEGATIVE)  # 0 = never expire
    default_speed_kmh = _num(18, validate=_POSITIVE)
    rate_limit_route = _rate('20 per minute')
    rate_limit_tiles = _rate('60 per minute')
    rate_limit_roadless = _rate('20 per minute')
    rate_limit_verify = _rate('30 per minute')
    rate_limit_invalidate = _rate('10 per minute')
    # Not read by the web app (the OAuth flow uses the request host).
    oauth_callback_host = _str('localhost')
    oauth_callback_port = _int(8000)


class _LatLonSchema(_Section):
    latitude = _raw()
    longitude = _raw()


class LocationSchema(_Section):
    home = section(_LatLonSchema)
    work = section(_LatLonSchema)


class DataFetchingSchema(_Section):
    cache_duration_days = _num(7, validate=_NON_NEGATIVE)
    max_activities = _int(500, validate=_POSITIVE)
    backfill_page_size = _int(200, validate=validate.Range(min=1, max=200))


class _ClusteringSchema(_Section):
    eps = _num(0.002, validate=_POSITIVE)
    min_samples = _int(5, validate=_POSITIVE)


class _TimeWindowsSchema(_Section):
    morning_start = _str('06:00', validate=_HHMM)
    morning_end = _str('10:00', validate=_HHMM)
    evening_start = _str('16:00', validate=_HHMM)
    evening_end = _str('20:00', validate=_HHMM)


class LocationDetectionSchema(_Section):
    clustering = section(_ClusteringSchema)
    time_windows = section(_TimeWindowsSchema)


class RouteFilteringSchema(_Section):
    min_distance_km = _num(2, validate=_NON_NEGATIVE)
    max_distance_km = _num(30, validate=_POSITIVE)
    activity_types = fields.List(fields.String(), load_default=lambda: ['Ride', 'EBikeRide'])
    exclude_virtual = _bool(True)


class RouteAnalysisSchema(_Section):
    max_p95_deviation_m = _num(100.0, validate=_POSITIVE)
    min_coverage = _num(0.85, validate=_FRACTION)
    min_route_frequency = _int(2, validate=_POSITIVE)  # not read by the code today
    enable_geocoding = _bool(True)


class MatchReviewSchema(_Section):
    """The rider's review of uncertain route matches (#617)."""
    # Ride pairs whose match_score falls in [band_low, band_high] are asked
    # about (>= 1.0 is a match). band_low also widens the analysis's candidate
    # screen, so lowering it costs more pair comparisons. Coverage tops out
    # near 98%, so even identical rides score only ~1.15 (0.98 / 0.85): on the
    # benchmark snapshot every pair from 1.05 up is a clear "same", which is
    # why the upper edge sits just above 1.0.
    band_low = _num(0.8, validate=validate.Range(min=0.5, max=1.0))
    band_high = _num(1.05, validate=validate.Range(min=1.0, max=2.0))
    # At most this many uncertain pairs are kept per analysis (closest to 1.0).
    max_pairs = _int(2000, validate=_POSITIVE)
    # "Was this a detour?" for rides this much longer than their group's median.
    detour_ratio_low = _num(1.05, validate=validate.Range(min=1.0, max=2.0))
    detour_ratio_high = _num(1.25, validate=validate.Range(min=1.0, max=2.0))
    # Answers with metrics needed before the cut-offs can be fitted to them.
    calibration_min_answers = _int(50, validate=_POSITIVE)


class RouteNamingSchema(_Section):
    sampling_density = _int(10, validate=_POSITIVE)
    commute_sampling_density = _int(20, validate=_POSITIVE)
    min_segment_length_pct = _num(10, validate=validate.Range(min=0, max=100))
    show_full_path = _bool(True)
    max_segments_in_name = _int(3, validate=_POSITIVE)
    enable_segment_naming = _bool(True)
    geocoder_timeout = _num(10, validate=_POSITIVE)
    geocoder_user_agent = _str('strava_commute_analyzer')
    terrain_rolling_threshold = _num(15, validate=_NON_NEGATIVE)
    terrain_hilly_threshold = _num(30, validate=_NON_NEGATIVE)
    # Location-specific, so no built-in pairs.
    equivalent_streets = fields.Dict(keys=fields.String(), values=fields.String(), load_default=dict)


class _WeightsSchema(_Section):
    time = _num(0.35, validate=_FRACTION)
    distance = _num(0.25, validate=_FRACTION)
    safety = _num(0.25, validate=_FRACTION)
    weather = _num(0.15, validate=_FRACTION)


class OptimizationSchema(_Section):
    weights = section(_WeightsSchema)
    weather_enabled = _bool(True)  # not read by the code today


# visualization: Folium map styling. Accepted as-is; its future is #678/#681.
class _MapSchema(_Section):
    zoom_level = _int(13)
    tile_layer = _str('Esri Light Gray')
    default_center = fields.List(Num(), load_default=None, allow_none=True,
                                 validate=validate.Length(equal=2))


class _ColorsSchema(_Section):
    optimal = _str('#FF0000')
    alternative = fields.List(fields.String(),
                              load_default=lambda: ['#00FF00', '#0000FF', '#FFA500', '#800080'])


class _RouteWeightSchema(_Section):
    optimal = _num(5)
    alternative = _num(3)


class VisualizationSchema(_Section):
    map = section(_MapSchema)
    colors = section(_ColorsSchema)
    route_weight = section(_RouteWeightSchema)
    route_simplify_tolerance_deg = _num(0.00005, validate=_NON_NEGATIVE)


class LongRidesSchema(_Section):
    enabled = _bool(True)  # read by legacy/main.py only
    min_distance_km = _num(15, validate=_NON_NEGATIVE)
    min_coverage = _num(0.9, validate=_FRACTION)
    max_p95_deviation_m = Num(load_default=None, allow_none=True, validate=_POSITIVE)
    name_min_coverage = _num(0.75, validate=_FRACTION)
    max_length_ratio = _num(1.5, validate=validate.Range(min=1))
    contains_min_coverage = _num(0.9, validate=_FRACTION)
    generic_names = fields.List(fields.String(), load_default=list)
    # Not read by the code today.
    search_radius_km = _num(5, validate=_POSITIVE)
    default_target_duration_hours = _num(2.0, validate=_POSITIVE)
    default_target_distance_km = _num(40, validate=_POSITIVE)


class UnitsSchema(_Section):
    system = _str('metric', validate=validate.OneOf(['metric', 'imperial']))


class PreferencesSchema(_Section):
    # Not read by the web app.
    browser = _str('default', validate=validate.OneOf(['chrome', 'firefox', 'safari', 'edge', 'default']))


class _NtfyPrioritiesSchema(_Section):
    critical = _raw()
    warning = _raw()
    info = _raw()


class _NtfySchema(_Section):
    # Unset values fall back to NTFY_* environment variables in NtfyNotifier.
    enabled = _raw()
    server = _raw()
    topic = _raw()
    priorities = section(_NtfyPrioritiesSchema)
    throttle_hours = Num(load_default=None, allow_none=True, validate=_NON_NEGATIVE)
    # Merged over NtfyNotifier's built-in alert types.
    alert_types = fields.Dict(keys=fields.String(), values=fields.Boolean(), load_default=dict)


class NotificationsSchema(_Section):
    ntfy = section(_NtfySchema)


class WeatherSchema(_Section):
    enabled = _bool(True)


class MonitoringSchema(_Section):
    # WORKER_MEMORY_BUDGET_MB wins over this; unset uses system_health's built-in budget.
    worker_memory_budget_mb = fields.Integer(strict=True, load_default=None, allow_none=True,
                                             validate=_POSITIVE)


class AppConfigSchema(_Section):
    strava = section(StravaSchema)
    ors = section(OrsSchema)
    chat = section(ChatSchema)
    exploration = section(ExplorationSchema)
    location = section(LocationSchema)
    data_fetching = section(DataFetchingSchema)
    location_detection = section(LocationDetectionSchema)
    route_filtering = section(RouteFilteringSchema)
    route_analysis = section(RouteAnalysisSchema)
    match_review = section(MatchReviewSchema)
    route_naming = section(RouteNamingSchema)
    optimization = section(OptimizationSchema)
    visualization = section(VisualizationSchema)
    long_rides = section(LongRidesSchema)
    units = section(UnitsSchema)
    preferences = section(PreferencesSchema)
    notifications = section(NotificationsSchema)
    weather = section(WeatherSchema)
    monitoring = section(MonitoringSchema)


# Keys config.yaml once had that nothing reads any more. A deployed config
# that still has one keeps starting: the key is logged and dropped.
RETIRED_KEYS = (
    'output',                                   # legacy CLI report paths (#687)
    'traffic',
    'carbon',
    'data_fetching.cache_enabled',
    'strava.oauth_callback_host',
    'strava.oauth_callback_port',
    'exploration.road_network_cache_ttl_seconds',
    'route_analysis.similarity_threshold',      # replaced by p95/coverage (#613)
    'route_analysis.outlier_tolerance_percentile',
    'long_rides.similarity_threshold',          # replaced by coverage (#615)
)


def _drop_retired(raw: Dict[str, Any], source: str) -> Dict[str, Any]:
    for dotted in RETIRED_KEYS:
        *parents, leaf = dotted.split('.')
        node = raw
        for p in parents:
            node = node.get(p) if isinstance(node, dict) else None
        if isinstance(node, dict) and leaf in node:
            del node[leaf]
            logger.warning(f"{source}: ignoring retired setting '{dotted}' - nothing reads it; "
                           f"delete it from the file")
    return raw


_UNKNOWN = 'Unknown setting (a typo, or a key nothing reads?) - see src/config_schema.py.'


def _flatten(messages: Any, prefix: str = '') -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    if isinstance(messages, dict):
        for key, sub in messages.items():
            path = f'{prefix}.{key}' if prefix else str(key)
            out.update(_flatten(sub, path))
    elif isinstance(messages, list) and all(isinstance(m, str) for m in messages):
        out[prefix or '(root)'] = [_UNKNOWN if m == 'Unknown field.' else m for m in messages]
    else:
        out[prefix or '(root)'] = [str(messages)]
    return out


def validate_config(raw: Any, source: str = 'config') -> Dict[str, Any]:
    """Validate a loaded (env-substituted) config mapping; return it with defaults filled.

    Raises:
        ConfigValidationError: naming each offending dotted key path.
    """
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigValidationError({'(root)': ['Expected a mapping of sections.']}, source)
    raw = _drop_retired(dict(raw), source)
    try:
        return AppConfigSchema().load(raw)
    except ValidationError as exc:
        raise ConfigValidationError(_flatten(exc.messages), source) from None


_DEFAULTS: Dict[str, Any] = {}


def defaults() -> Dict[str, Any]:
    """The full default config (what an empty config.yaml validates to). Don't mutate."""
    if not _DEFAULTS:
        _DEFAULTS.update(AppConfigSchema().load({}))
    return _DEFAULTS


def default(key: str) -> Any:
    """Schema default for a dotted key. KeyError if the schema has no such key."""
    node: Any = defaults()
    for part in key.split('.'):
        if not isinstance(node, dict) or part not in node:
            raise KeyError(f'{key!r} is not a config.yaml setting')
        node = node[part]
    return copy.deepcopy(node) if isinstance(node, (dict, list)) else node


def setting(config: Any, key: str) -> Any:
    """Read a dotted setting from a ConfigManager (or dict-like / None), defaulting from the schema.

    A null value counts as unset, matching ``ConfigManager.get``.
    """
    fallback = default(key)
    if config is None:
        return fallback
    value = config.get(key, fallback)
    return fallback if value is None else value
