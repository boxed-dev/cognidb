"""Configuration loader with multiple source support."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import fields
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

import yaml

from ..core.exceptions import ConfigurationError
from .secrets import SecretsManager
from .settings import (
    CacheConfig,
    CacheProvider,
    DatabaseConfig,
    DatabaseType,
    LLMConfig,
    LLMProvider,
    SecurityConfig,
    Settings,
)


class ConfigLoader:
    """
    Load configuration from multiple sources.
    
    Priority order (highest to lowest):
    1. Overrides passed to :meth:`load`
    2. Environment variables
    3. Config file (JSON/YAML)
    4. Defaults
    """

    # Matches explicit ``${VAR}`` placeholders in loaded string values.
    _ENV_VAR_PATTERN = re.compile(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}')


    def __init__(self, 
                 config_file: str | None = None,
                 secrets_manager: SecretsManager | None = None):
        """
        Initialize config loader.
        
        Args:
            config_file: Path to configuration file
            secrets_manager: Secrets manager instance
        """
        # "" means "no file"; None means "look in the standard places".
        self.config_file = self._find_config_file() if config_file is None else config_file
        self._explicit_file = bool(config_file)
        self.secrets_manager = secrets_manager or SecretsManager()
        self._config_data: dict[str, Any] = {}
    
    def load(
        self, overrides: Mapping[str, Any] | None = None, *, require_llm: bool = True
    ) -> Settings:
        """
        Load configuration from all sources.

        Args:
            overrides: Settings by section, e.g. ``{"database": {"type": "sqlite"}}``.
                ``database`` may also be a URL string.
            require_llm: Whether to insist on usable LLM settings.
        
        Returns:
            Settings object
        """
        if self.config_file:
            if Path(self.config_file).exists():
                self._load_from_file()
            elif self._explicit_file:
                raise ConfigurationError(f"Config file not found: {self.config_file}")
        
        # Override with environment variables
        self._load_from_env()
        self._apply_overrides(overrides or {})
        
        # Load secrets
        self._load_secrets()
        
        # Create settings object
        settings = self._create_settings()
        
        # Validate
        errors = settings.validate(require_llm=require_llm)
        if errors:
            raise ConfigurationError(f"Configuration errors: {', '.join(errors)}")
        
        return settings
    
    def _find_config_file(self) -> str | None:
        """Find configuration file in standard locations."""
        # Check environment variable
        if 'COGNIDB_CONFIG' in os.environ:
            return os.environ['COGNIDB_CONFIG']
        
        # Check standard locations
        locations = [
            'cognidb.yaml',
            'cognidb.yml',
            'cognidb.json',
            '.cognidb.yaml',
            '.cognidb.yml',
            '.cognidb.json',
            str(Path.home() / '.cognidb' / 'config.yaml'),
            str(Path.home() / '.cognidb' / 'config.yml'),
            str(Path.home() / '.cognidb' / 'config.json'),
            '/etc/cognidb/config.yaml',
            '/etc/cognidb/config.yml',
            '/etc/cognidb/config.json',
        ]
        
        for location in locations:
            if Path(location).exists():
                return location
        
        return None
    
    def _load_from_file(self) -> None:
        """Load configuration from file, expanding ``${ENV_VAR}`` placeholders."""
        try:
            path = str(self.config_file)
            with open(path, encoding="utf-8") as f:
                if path.endswith(('.yaml', '.yml')):
                    raw = yaml.safe_load(f)
                else:
                    raw = json.load(f)
        except Exception as e:
            raise ConfigurationError(f"Failed to load config file: {e}") from e
        if raw is not None and not isinstance(raw, dict):
            raise ConfigurationError("The config file must contain a mapping of settings")

        # Resolve ${ENV_VAR} references after parsing so an unset variable
        # raises a clear ConfigurationError (never a silent placeholder).
        self._config_data = self._expand_env_vars(raw or {})

    def _expand_env_vars(self, value: Any) -> Any:
        """Recursively expand ``${VAR}`` placeholders in string values only.

        Raises:
            ConfigurationError: if a referenced environment variable is unset.
        """
        if isinstance(value, dict):
            return {k: self._expand_env_vars(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._expand_env_vars(item) for item in value]
        if isinstance(value, str):
            return self._expand_str(value)
        return value

    def _expand_str(self, value: str) -> str:
        """Substitute every ``${VAR}`` in ``value`` from the environment."""
        def _replace(match: re.Match[str]) -> str:
            name = match.group(1)
            if name not in os.environ:
                raise ConfigurationError(
                    f"Environment variable '{name}' referenced in configuration "
                    f"is not set"
                )
            return os.environ[name]

        return self._ENV_VAR_PATTERN.sub(_replace, value)
    
    def _load_from_env(self) -> None:
        """Load configuration from environment variables."""
        # Database settings
        # Many apps set DATABASE_URL for themselves, so it never displaces a database
        # named in the config file.
        if os.environ.get('DATABASE_URL') and not self._section('database'):
            self._merge('database', database_from_url(os.environ['DATABASE_URL']))
        if 'DB_TYPE' in os.environ:
            self._set_nested('database.type', os.environ['DB_TYPE'])
        if 'DB_HOST' in os.environ:
            self._set_nested('database.host', os.environ['DB_HOST'])
        if 'DB_PORT' in os.environ:
            try:
                self._set_nested('database.port', int(os.environ['DB_PORT']))
            except ValueError:
                raise ConfigurationError("DB_PORT must be a number") from None
        if 'DB_NAME' in os.environ:
            self._set_nested('database.database', os.environ['DB_NAME'])
        if 'DB_USER' in os.environ:
            self._set_nested('database.username', os.environ['DB_USER'])
        if 'DB_PASSWORD' in os.environ:
            self._set_nested('database.password', os.environ['DB_PASSWORD'])
        
        # LLM settings
        if 'LLM_PROVIDER' in os.environ:
            self._set_nested('llm.provider', os.environ['LLM_PROVIDER'])
        if 'LLM_API_KEY' in os.environ:
            self._set_nested('llm.api_key', os.environ['LLM_API_KEY'])
        if 'LLM_MODEL' in os.environ:
            self._set_nested('llm.model_name', os.environ['LLM_MODEL'])
        if 'LLM_BASE_URL' in os.environ:
            self._set_nested('llm.base_url', os.environ['LLM_BASE_URL'])
        
        # Cache settings
        if 'CACHE_PROVIDER' in os.environ:
            self._set_nested('cache.provider', os.environ['CACHE_PROVIDER'])
        
        # Security settings
        if 'SECURITY_SELECT_ONLY' in os.environ:
            self._set_nested('security.allow_only_select', 
                           os.environ['SECURITY_SELECT_ONLY'].lower() == 'true')
        
        # Application settings
        if 'ENVIRONMENT' in os.environ:
            self._set_nested('environment', os.environ['ENVIRONMENT'])
        if 'DEBUG' in os.environ:
            self._set_nested('debug', os.environ['DEBUG'].lower() == 'true')
        if 'LOG_LEVEL' in os.environ:
            self._set_nested('log_level', os.environ['LOG_LEVEL'])
    
    def _load_secrets(self) -> None:
        """Load secrets from secrets manager."""
        # Database password
        if not self._get_nested('database.password'):
            password = self.secrets_manager.get_secret('DB_PASSWORD')
            if password:
                self._set_nested('database.password', password)
        
        # LLM API key
        if not self._get_nested('llm.api_key'):
            provider = str(self._get_nested('llm.provider') or 'openai')
            standard_name = {
                'openai': 'OPENAI_API_KEY',
                'anthropic': 'ANTHROPIC_API_KEY',
                'azure_openai': 'AZURE_OPENAI_API_KEY',
            }.get(provider)
            api_key = self.secrets_manager.get_secret('LLM_API_KEY')
            if not api_key and standard_name:
                api_key = self.secrets_manager.get_secret(standard_name)
            if api_key:
                self._set_nested('llm.api_key', api_key)

    def _create_settings(self) -> Settings:
        """Create Settings object from loaded configuration."""
        data = self._config_data
        sections: dict[str, tuple[Any, dict[str, Any], dict[str, Any]]] = {
            'database': (DatabaseConfig, {'type': DatabaseType}, {'type': 'postgresql'}),
            'llm': (LLMConfig, {'provider': LLMProvider}, {'provider': 'openai'}),
            'cache': (CacheConfig, {'provider': CacheProvider}, {}),
            'security': (SecurityConfig, {}, {}),
        }
        built = {
            name: _build(cls, {**defaults, **self._section(name)}, enums, name)
            for name, (cls, enums, defaults) in sections.items()
        }
        top_level = {k: v for k, v in data.items() if k not in sections}
        return _build(Settings, {**top_level, **built}, {}, None)

    def _section(self, name: str) -> dict[str, Any]:
        section = self._config_data.get(name)
        if section is None:
            return {}
        if name == 'database' and isinstance(section, str):
            return database_from_url(section)
        if not isinstance(section, Mapping):
            raise ConfigurationError(f"'{name}' must be a mapping of settings")
        return dict(section)

    def _merge(self, name: str, values: Mapping[str, Any]) -> None:
        self._config_data[name] = {**self._section(name), **values}

    def _apply_overrides(self, overrides: Mapping[str, Any]) -> None:
        for name, value in overrides.items():
            if name == 'database' and isinstance(value, str):
                self._config_data[name] = database_from_url(value)
            elif name in ('database', 'llm', 'cache', 'security'):
                if not isinstance(value, Mapping):
                    raise ConfigurationError(f"'{name}' must be a mapping of settings")
                current = self._section(name)
                changed = {'database': 'type', 'llm': 'provider'}.get(name, '')
                if changed in value and current.get(changed) not in (None, value[changed]):
                    # Another engine or vendor: the old host, model or key cannot apply.
                    self._config_data[name] = {}
                self._merge(name, value)
            else:
                self._config_data[name] = value
    
    def _get_nested(self, path: str, default: Any = None) -> Any:
        """Get nested configuration value."""
        keys = path.split('.')
        value = self._config_data
        
        for key in keys:
            if isinstance(value, dict) and key in value:
                value = value[key]
            else:
                return default
        
        return value
    
    def _set_nested(self, path: str, value: Any) -> None:
        """Set nested configuration value."""
        keys = path.split('.')
        target = self._config_data
        
        for key in keys[:-1]:
            if key not in target:
                target[key] = {}
            target = target[key]
        
        target[keys[-1]] = value


def _build(cls: Any, values: dict[str, Any], enums: dict[str, Any], section: str | None) -> Any:
    """Construct a settings dataclass, rejecting unknown keys (usually typos)."""
    known = {f.name for f in fields(cls)}
    unknown = sorted(set(values) - known)
    if unknown:
        where = f" in '{section}'" if section else ""
        raise ConfigurationError(f"Unknown setting{where}: {', '.join(unknown)}")
    kwargs = dict(values)
    for name, enum in enums.items():
        if name in kwargs and not isinstance(kwargs[name], enum):
            try:
                kwargs[name] = enum(str(kwargs[name]).lower())
            except ValueError:
                choices = ", ".join(m.value for m in enum)
                raise ConfigurationError(
                    f"Invalid {section}.{name}: {kwargs[name]!r} (use one of: {choices})"
                ) from None
    return cls(**kwargs)


def database_from_url(url: str) -> dict[str, Any]:
    """Turn ``postgresql://user:pass@host:5432/db`` or ``sqlite:///file.db`` into settings.

    Query parameters such as ``sslmode`` are passed to the driver.
    """
    parts = urlsplit(url)
    scheme = parts.scheme.split("+", 1)[0].lower()
    options = dict(parse_qsl(parts.query))
    if scheme == "sqlite":
        # As in SQLAlchemy: three slashes for a relative path, four for an absolute one.
        path = unquote(parts.path)
        if parts.netloc:
            raise ConfigurationError("Use sqlite:///relative.db or sqlite:////absolute/path.db")
        return {"type": "sqlite", "database": path[1:] or ":memory:", "options": options}
    kind = {"postgres": "postgresql", "postgresql": "postgresql", "mysql": "mysql"}.get(scheme)
    if kind is None:
        raise ConfigurationError(
            f"Unsupported database URL scheme: {scheme or '(none)'} "
            "(use sqlite, postgresql or mysql)"
        )
    try:
        port = parts.port
    except ValueError:
        raise ConfigurationError("The database URL has an invalid port") from None
    settings = {
        "type": kind,
        "host": parts.hostname or "localhost",
        "port": port,
        "database": unquote(parts.path.lstrip("/")),
        "username": unquote(parts.username) if parts.username else None,
        "password": unquote(parts.password) if parts.password else None,
        "options": options,
    }
    if options.get("sslmode") == "disable":
        settings["ssl_enabled"] = False
    return {k: v for k, v in settings.items() if v is not None}
