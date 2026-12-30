"""Application configuration and environment settings schema."""

import json
from collections.abc import Mapping
from functools import lru_cache
from typing import Annotated, Any
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


def _parse_token_input(value: Any) -> list[SecretStr]:
    """Parse comma-separated, JSON-encoded, or iterable token strings into a list of SecretStr."""
    if value is None:
        raise ValueError("Token list cannot be None.")
    if isinstance(value, Mapping | dict):
        raise ValueError(f"Token list cannot be a mapping, got {type(value).__name__}.")
    if isinstance(value, str):
        v = value.strip()
        if not v:
            return []
        if v.startswith("[") or v.endswith("]") or v.startswith("{") or v.endswith("}"):
            if not (v.startswith("[") and v.endswith("]")):
                raise ValueError("Malformed bracketed token list, expected matching '[' and ']'.")
            try:
                parsed = json.loads(v)
            except Exception:
                raise ValueError("Invalid JSON array syntax for token list.") from None
            if not isinstance(parsed, list):
                raise ValueError(f"Token list JSON must be an array, got {type(parsed).__name__}.")
            parsed_tokens: list[SecretStr] = []
            for item in parsed:
                if not isinstance(item, str):
                    raise ValueError(
                        f"Token list elements must be strings, got {type(item).__name__}."
                    )
                item_str = item.strip()
                if item_str:
                    parsed_tokens.append(SecretStr(item_str))
            return parsed_tokens
        return [SecretStr(tok.strip()) for tok in v.split(",") if tok.strip()]
    if isinstance(value, list | set | tuple):
        tokens: list[SecretStr] = []
        for item in value:
            if isinstance(item, SecretStr):
                raw = item.get_secret_value().strip()
                if raw:
                    tokens.append(SecretStr(raw))
            elif isinstance(item, str):
                raw = item.strip()
                if raw:
                    tokens.append(SecretStr(raw))
            else:
                raise ValueError(f"Token list elements must be strings, got {type(item).__name__}.")
        return tokens
    raise ValueError(f"Token list must be a string or list of tokens, got {type(value).__name__}.")


class Settings(BaseSettings):
    """Central configuration schema for OryxGate gateway microservice."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        hide_input_in_errors=True,
        extra="ignore",
    )

    # Downstream Authentication & Gateway Security
    gateway_api_tokens: Annotated[list[SecretStr], NoDecode] = Field(
        ...,
        description="List of Bearer tokens permitted to access OryxGate REST endpoints.",
    )
    admin_api_tokens: Annotated[list[SecretStr], NoDecode] = Field(
        ...,
        description="List of privileged Bearer tokens permitted for admin actions and force_refresh.",
    )
    if_login_api_tokens: Annotated[list[SecretStr], NoDecode] = Field(
        default_factory=list,
        description="Gateway tokens that may also handle Infinite Flight admin logins.",
    )

    # Infinite Flight Upstream Integration
    if_api_key: SecretStr = Field(
        ...,
        description="Infinite Flight Live API v2 user key (used in query param ?apikey=).",
    )
    if_organization_id: str = Field(
        ...,
        description="Infinite Flight Live API v3 organization UUID.",
    )
    if_client_id: str | None = Field(
        default=None,
        description="Infinite Flight Connect OAuth 2.0 client ID for v3 token refresh/PKCE flows.",
    )
    if_client_secret: SecretStr | None = Field(
        default=None,
        description="Optional Infinite Flight Connect OAuth 2.0 client secret for confidential clients.",
    )
    if_auth_base_url: str = Field(
        default="https://api.infiniteflight.com/auth/v2",
        description="Base URL for Infinite Flight Auth v2 OAuth endpoints.",
    )

    # Crew Center Upstream Integration
    cc_api_key: SecretStr = Field(
        ...,
        description="Crew Center PHP API secret key.",
    )
    cc_api_base_url: str = Field(
        ...,
        description="Base URL for the Crew Center PHP API (e.g. https://crew.qatarairwaysvirtual.com/api).",
    )

    # MySQL Database Connection
    db_host: str = Field(
        ...,
        description="MySQL database hostname or IP address.",
    )
    db_port: int = Field(
        default=3306,
        description="MySQL database connection port.",
    )
    db_user: str = Field(
        ...,
        description="MySQL database username.",
    )
    db_password: SecretStr = Field(
        ...,
        description="MySQL database password.",
    )
    db_name: str = Field(
        ...,
        description="MySQL database schema name.",
    )

    # Application & Environment Runtime
    environment: str = Field(
        default="development",
        description="Deployment environment (development, staging, production, testing).",
    )
    debug: bool = Field(
        default=False,
        description="Enable debug mode and verbose log outputs.",
    )
    host: str = Field(
        default="0.0.0.0",
        description="Server host address.",
    )
    port: int = Field(
        default=8000,
        description="Server listening port.",
    )

    # Caching Layer TTLs (Seconds)
    cache_ttl_sessions: int = Field(
        default=600,
        description="Cache TTL for IF v2 multiplayer sessions list (10m).",
    )
    cache_ttl_flights: int = Field(
        default=20,
        description="Cache TTL for IF v2 multiplayer active flights list (20s).",
    )
    cache_ttl_route: int = Field(
        default=60,
        description="Cache TTL for IF v2 flight breadcrumb routes (60s).",
    )
    cache_ttl_roster: int = Field(
        default=300,
        description="Cache TTL for IF v3 organization aircraft roster (5m).",
    )
    cache_ttl_positions: int = Field(
        default=30,
        description="Cache TTL for IF v3 persistent aircraft positions (30s).",
    )
    cache_ttl_schedules: int = Field(
        default=60,
        description="Cache TTL for IF v3 organization schedules (60s).",
    )
    cache_ttl_flight_log: int = Field(
        default=300,
        description=(
            "Cache TTL for IF v3 per-aircraft flight log pages, clamped to the "
            "Infinite Flight data-rule window of 300-3540 seconds."
        ),
    )

    # Takeoff timers and stopped flights
    monitor_enabled: bool = Field(
        default=False,
        description="Run the monitor worker. Needs the tables of deploy/sql/monitors.sql.",
    )
    monitor_interval_seconds: int = Field(
        default=60, ge=60, description="Pause between two monitor cycles."
    )
    monitor_hub_hours: int = Field(default=6, ge=1, description="Takeoff limit at a hub.")
    monitor_outstation_hours: int = Field(default=12, ge=1, description="Takeoff limit elsewhere.")
    monitor_warning_hours: int = Field(
        default=2, ge=0, description="A reminder is due this long before the limit."
    )
    monitor_hub_icaos: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["OTHH"],
        description="Hub airports of the own fleet.",
    )
    monitor_partner_hubs: dict[str, list[str]] = Field(
        default_factory=lambda: {
            "BLRO": ["VHHH"],
            "ECORE": ["LEMD"],
            "IFKSKI": ["EGLL"],
            "IFMPSK": ["SBGR", "SBBR"],
            "IFFXQK": ["RJTT"],
            "VHZNF": ["YSSY"],
            "N762AN": ["KJFK", "KPHL", "KPHX", "KCLT", "KMIA", "KDFW", "KLAX"],
            "N302NY": ["KJFK", "KPHL", "KPHX", "KCLT", "KMIA", "KDFW", "KLAX"],
        },
        description="Hub airports of partner aircraft, by registration without dashes.",
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)

    @field_validator("monitor_hub_icaos", mode="before")
    @classmethod
    def split_hubs(cls, value: Any) -> Any:
        """Accept a comma-delimited string or a JSON array."""
        if isinstance(value, str):
            text = value.strip()
            value = json.loads(text) if text.startswith("[") else text.split(",")
        if isinstance(value, list):
            return [str(icao).strip().upper() for icao in value if str(icao).strip()]
        return value

    @field_validator("monitor_partner_hubs")
    @classmethod
    def normalize_partner_hubs(cls, value: dict[str, list[str]]) -> dict[str, list[str]]:
        """Registrations match with or without dashes."""
        return {
            registration.replace("-", "").strip().upper(): [icao.strip().upper() for icao in hubs]
            for registration, hubs in value.items()
        }

    @field_validator("gateway_api_tokens", "admin_api_tokens", "if_login_api_tokens", mode="before")
    @classmethod
    def validate_token_list(cls, value: Any) -> list[SecretStr]:
        """Normalize token inputs from strings or lists into SecretStr collections."""
        return _parse_token_input(value)

    @field_validator("gateway_api_tokens")
    @classmethod
    def validate_gateway_tokens_non_empty(cls, value: list[SecretStr]) -> list[SecretStr]:
        """Ensure at least one valid gateway token is configured."""
        if not value:
            raise ValueError(
                "GATEWAY_API_TOKENS cannot be empty. At least one Bearer token is required."
            )
        return value

    @field_validator("cc_api_base_url")
    @classmethod
    def validate_and_normalize_cc_url(cls, value: str) -> str:
        """Validate URL scheme and strip trailing slashes."""
        v = value.strip()
        parsed = urlparse(v)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(f"CC_API_BASE_URL must be a valid HTTP/HTTPS URL, got: '{value}'")
        return v.rstrip("/")

    @property
    def raw_gateway_api_tokens(self) -> list[str]:
        """Return unmasked list of gateway API token strings for constant-time comparisons."""
        return [t.get_secret_value() for t in self.gateway_api_tokens]

    @property
    def raw_admin_api_tokens(self) -> list[str]:
        """Return unmasked list of admin API token strings for constant-time comparisons."""
        return [t.get_secret_value() for t in self.admin_api_tokens]

    @property
    def raw_if_login_api_tokens(self) -> list[str]:
        """Return unmasked list of login-capable token strings for constant-time comparisons."""
        return [t.get_secret_value() for t in self.if_login_api_tokens]

    def __getattr__(self, name: str) -> Any:
        """Support case-insensitive / uppercase attribute access (e.g. settings.DB_HOST)."""
        lower = name.lower()
        if lower in self.__dict__:
            return self.__dict__[lower]
        if lower in self.model_fields:
            return getattr(self, lower)
        raise AttributeError(f"'{type(self).__name__}' object has no attribute '{name}'")


@lru_cache
def get_settings() -> Settings:
    """Dependency provider returning cached Settings singleton."""
    return Settings()
