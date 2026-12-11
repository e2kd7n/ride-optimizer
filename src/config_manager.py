"""
Centralized Configuration Manager

This module provides a singleton ConfigManager that handles all configuration
management for the ride-optimizer application. Instead of passing config objects
through function parameters, all code imports ConfigManager and accesses the
global singleton instance.

Benefits:
- Eliminates config parameter threading throughout the codebase
- Single source of truth for configuration
- Easier to test (can mock the singleton)
- Simpler function signatures
- Consistent access pattern across the entire app

The loaded file is validated against the typed schema in
src/config_schema.py (#687), which also holds every default: an unknown key
or a wrongly typed value raises ConfigValidationError at load.

Usage:
    from src.config_manager import ConfigManager
    from src.config_schema import setting

    config_mgr = ConfigManager.get_instance()
    min_coverage = setting(config_mgr, 'route_analysis.min_coverage')

Copyright (c) 2024-2026 e2kd7n
Licensed under the MIT License - see LICENSE file for details.
"""

from src.secure_logger import SecureLogger
import os
from pathlib import Path
from typing import Any, Optional, Dict
import yaml

from src.config_schema import ConfigValidationError, validate_config  # noqa: F401 (re-exported)


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that rejects a mapping key appearing twice.

    PyYAML silently keeps the last of two same-named keys, so a second
    `long_rides:` block quietly replaced the first (#678).
    """

    def construct_mapping(self, node, deep=False):
        seen = set()
        # Only this mapping's own keys: overriding a key pulled in with a
        # `<<:` merge is legitimate, so check before flatten_mapping runs.
        for key_node, _ in node.value:
            if key_node.tag == 'tag:yaml.org,2002:merge':
                continue
            key = self.construct_object(key_node, deep=deep)
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, f"duplicate key {key!r}", key_node.start_mark)
            seen.add(key)
        return super().construct_mapping(node, deep=deep)
from dotenv import load_dotenv

logger = SecureLogger(__name__)


class ConfigManager:
    """
    Singleton class for centralized configuration management.
    
    This class loads configuration from YAML files and provides a clean interface
    for accessing configuration values throughout the application.
    """
    
    _instance: Optional['ConfigManager'] = None
    _lock = None  # For thread-safe singleton pattern if needed
    
    def __init__(self, config_file: str = 'config/config.yaml'):
        """
        Initialize ConfigManager with a configuration file.
        
        Args:
            config_file: Path to the YAML configuration file
        """
        self.config_file = Path(config_file)
        self._config: Dict[str, Any] = {}
        self._load_config()
    
    @classmethod
    def get_instance(cls, config_file: str = 'config/config.yaml') -> 'ConfigManager':
        """
        Get the singleton instance of ConfigManager.
        
        Creates the instance on first call, returns existing instance on subsequent calls.
        The config_file parameter is only used on first initialization.
        
        Args:
            config_file: Path to the YAML configuration file (ignored after first call)
            
        Returns:
            ConfigManager singleton instance
        """
        if cls._instance is None:
            cls._instance = ConfigManager(config_file)
            logger.info(f"ConfigManager initialized with {config_file}")
        return cls._instance
    
    @classmethod
    def reset_instance(cls):
        """
        Reset the singleton instance. Useful for testing.
        
        After calling this, the next call to get_instance() will create a new instance.
        """
        cls._instance = None
        logger.debug("ConfigManager instance reset")
    
    def _load_config(self) -> None:
        """
        Load configuration from YAML file and substitute environment variables.

        Raises:
            FileNotFoundError: If config file does not exist
            yaml.YAMLError: If config file has invalid YAML syntax or a duplicate key
            ConfigValidationError: If the config does not match src/config_schema.py
        """
        load_dotenv()
        # Runtime overrides written via the Settings UI (write_env() in
        # app/credentials/env_helpers.py) live under config/, not .env — .env
        # is only injected at container creation and isn't bind-mounted, so
        # in-container writes to it don't survive a redeploy. override=True
        # so a value saved through the UI wins over a stale .env entry.
        load_dotenv(Path('config') / 'runtime_overrides.env', override=True)

        if not self.config_file.exists():
            raise FileNotFoundError(f"Configuration file not found: {self.config_file}")

        try:
            with open(self.config_file, 'r') as f:
                raw = yaml.load(f, Loader=_UniqueKeyLoader) or {}
        except yaml.YAMLError as e:
            raise yaml.YAMLError(f"Invalid YAML in {self.config_file}: {e}")
        # Assign only once valid, so a failed reload() keeps the last good config.
        self._config = validate_config(self._replace_env_vars(raw), source=str(self.config_file))
        logger.info(f"Configuration loaded from {self.config_file}")

    def _replace_env_vars(self, config: Any) -> Any:
        """Replace ${VAR_NAME} placeholders with environment variable values."""
        if isinstance(config, dict):
            return {k: self._replace_env_vars(v) for k, v in config.items()}
        elif isinstance(config, list):
            return [self._replace_env_vars(item) for item in config]
        elif isinstance(config, str) and config.startswith('${') and config.endswith('}'):
            return self._coerce_numeric(os.getenv(config[2:-1]))
        return config

    @staticmethod
    def _coerce_numeric(value: Optional[str]) -> Any:
        """Convert numeric-looking env var strings (e.g. coordinates) back to int/float."""
        if value is None:
            return None
        try:
            return int(value)
        except ValueError:
            pass
        try:
            return float(value)
        except ValueError:
            pass
        return value
    
    def get(self, key: str, default: Any = None) -> Any:
        """
        Get a configuration value using dot notation.
        
        Supports nested access via dot notation. For example:
        - 'strava.client_id' accesses config['strava']['client_id']
        - 'route_analysis.min_coverage' accesses config['route_analysis']['min_coverage']
        
        Args:
            key: Configuration key using dot notation
            default: Default value if key is not found
            
        Returns:
            Configuration value or default if not found
            
        Example:
            >>> config_mgr = ConfigManager.get_instance()
            >>> min_coverage = config_mgr.get('route_analysis.min_coverage')
            >>> client_id = config_mgr.get('strava.client_id')
        """
        keys = key.split('.')
        value = self._config
        
        for k in keys:
            if isinstance(value, dict):
                value = value.get(k)
            else:
                return default
            
            if value is None:
                return default
        
        return value
    
    def set(self, key: str, value: Any) -> None:
        """
        Set a configuration value using dot notation.
        
        Creates intermediate dictionaries if needed. Useful for overriding config
        values at runtime (e.g., in tests or when reading from environment variables).
        
        Args:
            key: Configuration key using dot notation
            value: Value to set
            
        Example:
            >>> config_mgr = ConfigManager.get_instance()
            >>> config_mgr.set('route_analysis.min_coverage', 0.90)
        """
        keys = key.split('.')
        current = self._config
        
        # Navigate/create nested structure
        for k in keys[:-1]:
            if k not in current:
                current[k] = {}
            current = current[k]
        
        # Set the final value
        current[keys[-1]] = value
        logger.debug(f"Configuration set: {key} = {value}")
    
    def __getitem__(self, key: str) -> Any:
        """Allow dictionary-style access to top-level configuration keys."""
        return self._config[key]

    def __contains__(self, key: str) -> bool:
        """Check if a top-level key exists in configuration."""
        return key in self._config

    def get_section(self, section: str) -> Dict[str, Any]:
        """
        Get an entire configuration section as a dictionary.
        
        Args:
            section: Section name (e.g., 'strava', 'route_analysis')
            
        Returns:
            Dictionary of configuration values for the section, or empty dict if not found
            
        Example:
            >>> config_mgr = ConfigManager.get_instance()
            >>> strava_config = config_mgr.get_section('strava')
            >>> client_id = strava_config.get('client_id')
        """
        return self._config.get(section, {})
    
    def get_all(self) -> Dict[str, Any]:
        """
        Get the entire configuration dictionary.
        
        Use with caution - prefer get() or get_section() for specific values.
        
        Returns:
            Complete configuration dictionary
        """
        return self._config.copy()
    
    def reload(self) -> None:
        """
        Reload configuration from file.
        
        Useful if configuration file has changed at runtime.
        """
        self._load_config()
        logger.info(f"Configuration reloaded from {self.config_file}")
    
    def validate_required_keys(self, required_keys: list) -> bool:
        """
        Validate that required configuration keys exist.
        
        Args:
            required_keys: List of required keys using dot notation
            
        Returns:
            True if all keys exist, False otherwise
            
        Raises:
            ValueError: If any required keys are missing
            
        Example:
            >>> config_mgr = ConfigManager.get_instance()
            >>> config_mgr.validate_required_keys([
            ...     'strava.client_id',
            ...     'strava.client_secret',
            ...     'location.home.latitude'
            ... ])
        """
        missing_keys = []
        
        for key in required_keys:
            if self.get(key) is None:
                missing_keys.append(key)
        
        if missing_keys:
            raise ValueError(f"Missing required configuration keys: {missing_keys}")
        
        return True


# Convenience function for backward compatibility with old code that used load_config()
def load_config(config_file: str = 'config/config.yaml') -> ConfigManager:
    """
    Load configuration and return the ConfigManager singleton.
    
    This function provides backward compatibility with code that previously
    used a load_config() function. New code should use ConfigManager.get_instance()
    directly.
    
    Args:
        config_file: Path to the YAML configuration file
        
    Returns:
        ConfigManager singleton instance
        
    Example:
        >>> config = load_config('config/config.yaml')
        >>> min_coverage = config.get('route_analysis.min_coverage')
    """
    return ConfigManager.get_instance(config_file)
