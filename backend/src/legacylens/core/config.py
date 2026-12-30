"""Settings, read from the environment. Unsafe values stop the process at startup."""

from functools import lru_cache
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

MEGABYTE = 1024 * 1024
MIN_SECRET_LENGTH = 32


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=None, extra="ignore")

    app_env: Literal["development", "test", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    data_dir: Path = Path("/data")

    database_url: str
    jwt_secret: SecretStr
    sandbox_token: SecretStr
    access_token_minutes: int = Field(default=30, ge=1, le=1440)
    bootstrap_admin_email: str | None = None
    bootstrap_admin_password: SecretStr | None = None

    model_provider: Literal["ollama", "fake"] = "ollama"
    ollama_base_url: str = "http://host.docker.internal:11434"
    ollama_model: str = "qwen2.5:3b"
    embedding_model: str = "bge-m3"
    model_timeout_seconds: int = Field(default=180, ge=1)

    max_archive_mb: int = Field(default=100, ge=1)
    max_extracted_mb: int = Field(default=500, ge=1)
    max_files: int = Field(default=10_000, ge=1)
    max_file_mb: int = Field(default=20, ge=1)
    parse_timeout_seconds: int = Field(default=30, ge=1)
    max_report_mb: int = Field(default=20, ge=1)

    # Source code, search index and converted scripts of one project.
    max_project_storage_mb: int = Field(default=2000, ge=1)
    min_free_disk_mb: int = Field(default=1024, ge=0)
    # Projects without activity for this many days are deleted. 0 keeps them.
    project_retention_days: int = Field(default=0, ge=0)

    sandbox_url: str = "http://sandbox:8100"
    sql_source_dialect: Literal["mysql"] = "mysql"
    sql_target_dialect: Literal["postgres"] = "postgres"
    validation_timeout_seconds: int = Field(default=30, ge=1)

    job_lease_seconds: int = Field(default=60, ge=5)
    job_max_attempts: int = Field(default=3, ge=1)
    # The worker's metrics are on this port, inside the container network only. 0 turns them off.
    metrics_port: int = Field(default=0, ge=0, le=65535)

    @model_validator(mode="after")
    def reject_weak_secrets(self) -> Self:
        for name in ("jwt_secret", "sandbox_token"):
            value: str = getattr(self, name).get_secret_value()
            if len(value) < MIN_SECRET_LENGTH or "change-me" in value:
                raise ValueError(
                    f"{name.upper()} must be at least {MIN_SECRET_LENGTH} random characters"
                )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # required values come from the environment
