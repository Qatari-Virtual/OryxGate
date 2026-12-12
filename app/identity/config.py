"""Identity service settings, independent from the gateway's upstream settings."""

from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class IdentitySettings(BaseSettings):
    """Environment configuration for app.identity."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        hide_input_in_errors=True,
        extra="ignore",
    )

    db_host: str
    db_port: int = 3306
    db_user: str
    db_password: SecretStr
    db_name: str

    auth_issuer: str
    auth_signing_key_path: Path
    auth_clients_file: Path = Path("auth-clients.json")
    auth_session_ttl_seconds: int = Field(default=1_209_600, gt=0)
    auth_code_ttl_seconds: int = Field(default=60, gt=0)
    auth_token_ttl_seconds: int = Field(default=900, gt=0)
    auth_bcrypt_rounds: int = Field(default=12, ge=10, le=16)
    auth_max_failures_per_email: int = Field(default=5, gt=0)
    auth_max_failures_per_ip: int = Field(default=20, gt=0)

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)

    @field_validator("auth_issuer")
    @classmethod
    def validate_issuer(cls, value: str) -> str:
        issuer = value.strip().rstrip("/")
        parsed = urlparse(issuer)
        local = parsed.hostname in {"localhost", "127.0.0.1"}
        if not parsed.netloc or not (
            parsed.scheme == "https" or (parsed.scheme == "http" and local)
        ):
            raise ValueError("AUTH_ISSUER must be an https URL (http is allowed for localhost only)")
        return issuer

    @property
    def secure_cookies(self) -> bool:
        return self.auth_issuer.startswith("https://")


@lru_cache
def get_identity_settings() -> IdentitySettings:
    return IdentitySettings()
