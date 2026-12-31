"""HTTP service around the validator. Only the worker can reach it, and only with the token."""

import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

import docker
from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings

from legacylens.observability.logs import configure_logging
from legacylens.sandbox.containers import ContainerRuntime, SandboxError
from legacylens.sandbox.protocol import ValidationReport, ValidationRequest
from legacylens.sandbox.runner import Validator


class SandboxSettings(BaseSettings):
    """The sandbox gets only what it needs, so it never sees the database or JWT secrets."""

    sandbox_token: SecretStr = Field(min_length=32)
    socket_volume: str = "legacylens-sandbox-sockets"
    validation_timeout_seconds: int = Field(default=30, ge=1)
    log_level: str = "INFO"


def create_app(settings: SandboxSettings | None = None) -> FastAPI:
    settings = settings or SandboxSettings()  # type: ignore[call-arg]  # from the environment
    configure_logging(settings.log_level)
    runtime = ContainerRuntime(docker.from_env(), settings.socket_volume)
    validator = Validator(runtime, settings.validation_timeout_seconds)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        runtime.remove_leftovers()
        yield
        runtime.remove_leftovers()

    app = FastAPI(title="LegacyLens sandbox", lifespan=lifespan, docs_url=None, openapi_url=None)
    bearer = HTTPBearer()

    def check_token(
        credentials: Annotated[HTTPAuthorizationCredentials, Depends(bearer)],
    ) -> None:
        expected = settings.sandbox_token.get_secret_value()
        if not secrets.compare_digest(credentials.credentials.encode(), expected.encode()):
            raise HTTPException(401)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/validations", dependencies=[Depends(check_token)])
    def validate(request: ValidationRequest) -> ValidationReport:
        try:
            return validator.validate(request)
        except SandboxError as error:
            raise HTTPException(503, "SANDBOX_UNAVAILABLE") from error

    return app
