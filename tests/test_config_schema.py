"""Tests for the typed config schema (#687)."""
import re
from pathlib import Path

import pytest
import yaml

from src.config_manager import ConfigManager
from src.config_schema import (
    RETIRED_KEYS,
    ConfigValidationError,
    default,
    defaults,
    setting,
    validate_config,
)

REPO = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def reset_singleton():
    ConfigManager.reset_instance()
    yield
    ConfigManager.reset_instance()


def _write(tmp_path, text):
    f = tmp_path / 'config.yaml'
    f.write_text(text)
    return str(f)


class TestValidation:
    def test_repo_config_validates(self):
        cm = ConfigManager(str(REPO / 'config' / 'config.yaml'))
        assert cm.get('exploration.rate_limit_route') == '40 per minute'
        assert cm.get('long_rides.min_distance_km') == 15

    def test_repo_config_has_no_retired_keys(self):
        raw = yaml.safe_load((REPO / 'config' / 'config.yaml').read_text(encoding='utf-8'))
        for dotted in RETIRED_KEYS:
            node = raw
            for part in dotted.split('.'):
                node = node.get(part) if isinstance(node, dict) else None
            assert node is None, f'{dotted} is retired but still in config.yaml'

    def test_unknown_top_level_key_fails(self, tmp_path):
        with pytest.raises(ConfigValidationError, match=r'(?m)^  bogus_section: Unknown setting'):
            ConfigManager(_write(tmp_path, 'bogus_section:\n  a: 1\n'))

    def test_unknown_nested_key_names_its_path(self, tmp_path):
        with pytest.raises(ConfigValidationError) as exc:
            ConfigManager(_write(tmp_path, 'exploration:\n  rate_limit_rout: "5 per minute"\n'))
        assert list(exc.value.errors) == ['exploration.rate_limit_rout']
        assert 'exploration.rate_limit_rout' in str(exc.value)

    def test_every_error_reported(self, tmp_path):
        text = ('chat:\n  max_tokens: lots\n'
                'units:\n  system: furlongs\n'
                'location_detection:\n  time_windows:\n    morning_start: "dawn"\n')
        with pytest.raises(ConfigValidationError) as exc:
            ConfigManager(_write(tmp_path, text))
        assert set(exc.value.errors) == {
            'chat.max_tokens', 'units.system', 'location_detection.time_windows.morning_start'}

    def test_bad_rate_limit_string_fails(self):
        with pytest.raises(ConfigValidationError, match='exploration.rate_limit_tiles'):
            validate_config({'exploration': {'rate_limit_tiles': 'often'}})

    def test_duplicate_key_fails(self, tmp_path):
        with pytest.raises(yaml.YAMLError, match='duplicate key'):
            ConfigManager(_write(tmp_path, 'long_rides:\n  min_coverage: 0.9\n  min_coverage: 0.8\n'))

    def test_section_must_be_a_mapping(self):
        with pytest.raises(ConfigValidationError, match='exploration'):
            validate_config({'exploration': 5})

    def test_empty_section_takes_defaults(self, tmp_path):
        # Every child commented out leaves `chat:` holding None.
        cm = ConfigManager(_write(tmp_path, 'chat:\n  # model: x\n'))
        assert cm.get('chat.model') == default('chat.model')

    def test_failed_reload_keeps_last_good_config(self, tmp_path):
        path = _write(tmp_path, 'units:\n  system: imperial\n')
        cm = ConfigManager(path)
        Path(path).write_text('units:\n  sytem: metric\n')
        with pytest.raises(ConfigValidationError):
            cm.reload()
        assert cm.get('units.system') == 'imperial'


class TestDefaults:
    def test_missing_keys_filled_with_defaults(self, tmp_path):
        cm = ConfigManager(_write(tmp_path, 'units:\n  system: imperial\n'))
        assert cm.get('units.system') == 'imperial'
        assert cm.get('exploration.rate_limit_route') == '20 per minute'
        assert cm.get('route_filtering.activity_types') == ['Ride', 'EBikeRide']
        assert cm.get('weather.enabled') is True
        assert cm.get_section('optimization')['weights']['safety'] == 0.25

    def test_empty_file_gives_all_defaults(self, tmp_path):
        cm = ConfigManager(_write(tmp_path, ''))
        assert cm.get_all() == defaults()

    def test_numbers_keep_their_type(self):
        cfg = validate_config({'exploration': {'default_speed_kmh': 20},
                               'route_analysis': {'max_p95_deviation_m': 80}})
        assert cfg['exploration']['default_speed_kmh'] == 20
        assert isinstance(cfg['exploration']['default_speed_kmh'], int)

    def test_float_where_integer_expected_fails(self):
        with pytest.raises(ConfigValidationError, match='data_fetching.max_activities'):
            validate_config({'data_fetching': {'max_activities': 1.5}})

    def test_env_placeholders_pass_through(self, tmp_path, monkeypatch):
        monkeypatch.setenv('HOME_LATITUDE', '41.9')
        monkeypatch.setenv('HOME_LONGITUDE', '')  # set but empty must not stop startup
        monkeypatch.delenv('RIDE_TEST_UNSET_LATITUDE', raising=False)
        text = ('location:\n  home:\n    latitude: ${HOME_LATITUDE}\n    longitude: ${HOME_LONGITUDE}\n'
                '  work:\n    latitude: ${RIDE_TEST_UNSET_LATITUDE}\n')
        cm = ConfigManager(_write(tmp_path, text))
        assert cm.get('location.home.latitude') == 41.9
        assert cm.get('location.home.longitude') == ''
        assert cm.get('location.work.latitude') is None

    def test_retired_key_dropped_not_fatal(self, tmp_path):
        text = ('output:\n  report_directory: x\n'
                'route_analysis:\n  similarity_threshold: 0.8\n  min_coverage: 0.7\n')
        cm = ConfigManager(_write(tmp_path, text))
        assert cm.get('output') is None
        assert cm.get('route_analysis.similarity_threshold') is None
        assert cm.get('route_analysis.min_coverage') == 0.7

    def test_default_returns_a_copy(self):
        default('route_filtering.activity_types').append('Run')
        assert default('route_filtering.activity_types') == ['Ride', 'EBikeRide']

    def test_default_unknown_key_raises(self):
        with pytest.raises(KeyError):
            default('exploration.no_such_key')


class TestSetting:
    def test_reads_config_value(self):
        assert setting({'a': 1}, 'units.system') == 'metric'  # plain dict: dotted get misses
        cm_like = type('C', (), {'get': lambda self, k, d=None: {'units.system': 'imperial'}.get(k, d)})()
        assert setting(cm_like, 'units.system') == 'imperial'

    def test_none_config_gives_default(self):
        assert setting(None, 'long_rides.min_coverage') == 0.9

    def test_null_value_counts_as_unset(self):
        cm_like = type('C', (), {'get': lambda self, k, d=None: None})()
        assert setting(cm_like, 'chat.max_tokens') == 16000


def test_every_key_the_code_reads_is_in_the_schema():
    """Each dotted key read by setting()/config.get() outside legacy/ must be a schema key,
    so a typo at a call site fails here rather than silently using a default."""
    pattern = re.compile(r"""(?:setting\([\w.()]+,\s*|\.get\()['"]((?:%s)\.[a-z0-9_.]+)['"]"""
                         % '|'.join(defaults()))
    unknown = set()
    for folder in ('app', 'src', 'cron'):
        for py in (REPO / folder).rglob('*.py'):
            for key in pattern.findall(py.read_text(encoding='utf-8')):
                try:
                    default(key)
                except KeyError:
                    unknown.add(f'{py.relative_to(REPO)}: {key}')
    assert not unknown, sorted(unknown)
