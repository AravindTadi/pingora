"""Secret store for per-restaurant provider credentials.

The database only ever holds a reference (``channel_account.credentials_secret_arn``).
The credentials themselves live in AWS Secrets Manager as a JSON object, and are read
through the task's IAM role. Outside production a reference may also be ``env:NAME``,
which reads the same JSON from the environment variable ``NAME``.
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Any, Protocol

from app.config import Settings
from app.logging_config import get_logger

log = get_logger(__name__)

AWS_PREFIX = "arn:aws:secretsmanager:"
ENV_PREFIX = "env:"


class SecretStoreError(Exception):
    """The secret could not be read or written. The message never contains secret values."""


class SecretStore(Protocol):
    async def get(self, ref: str) -> dict[str, Any]:
        """The secret's JSON object. Raises ``SecretStoreError`` when it cannot be read."""
        ...

    async def put(self, name: str, value: dict[str, Any]) -> str:
        """Create or replace the secret called ``name`` and return the reference to store."""
        ...


def is_supported_ref(ref: str, settings: Settings) -> bool:
    """True for a Secrets Manager ARN, and for ``env:NAME`` outside production."""
    if ref.startswith(AWS_PREFIX):
        return True
    return ref.startswith(ENV_PREFIX) and len(ref) > len(ENV_PREFIX) and not settings.is_production


def _as_object(raw: str | None, ref: str) -> dict[str, Any]:
    try:
        value = json.loads(raw or "")
    except ValueError as exc:
        raise SecretStoreError(f"Secret {ref} is not valid JSON") from exc
    if not isinstance(value, dict):
        raise SecretStoreError(f"Secret {ref} is not a JSON object")
    return value


class AwsSecretsManagerStore:
    """AWS Secrets Manager through boto3, which is blocking, so calls run in a thread."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client: Any = None

    def _get_client(self) -> Any:
        if self._client is None:
            import boto3  # imported late: most processes never touch Secrets Manager

            session = boto3.Session(profile_name=self._settings.aws_profile, region_name=self._settings.aws_region)
            self._client = session.client("secretsmanager")
        return self._client

    async def get(self, ref: str) -> dict[str, Any]:
        def read() -> str | None:
            # A full ARN names its own region, so one client reads secrets from any of them.
            response: dict[str, Any] = self._get_client().get_secret_value(SecretId=ref)
            return response.get("SecretString")

        try:
            raw = await asyncio.to_thread(read)
        except Exception as exc:  # botocore raises many types; none carries the secret value
            log.warning("secrets.read_failed", error_type=type(exc).__name__)
            raise SecretStoreError(f"Could not read secret {ref}: {type(exc).__name__}") from exc
        return _as_object(raw, ref)

    async def put(self, name: str, value: dict[str, Any]) -> str:
        body = json.dumps(value)

        def write() -> str:
            client = self._get_client()
            try:
                response: dict[str, Any] = client.create_secret(Name=name, SecretString=body)
            except client.exceptions.ResourceExistsException:
                response = client.put_secret_value(SecretId=name, SecretString=body)
            return str(response["ARN"])

        try:
            return await asyncio.to_thread(write)
        except Exception as exc:
            log.warning("secrets.write_failed", error_type=type(exc).__name__)
            raise SecretStoreError(f"Could not store secret {name}: {type(exc).__name__}") from exc


class EnvSecretStore:
    """``env:NAME`` references, for local development only. Read-only."""

    async def get(self, ref: str) -> dict[str, Any]:
        name = ref.removeprefix(ENV_PREFIX)
        raw = os.environ.get(name)
        if raw is None:
            raise SecretStoreError(f"Environment variable {name} is not set")
        return _as_object(raw, ref)

    async def put(self, name: str, value: dict[str, Any]) -> str:
        raise SecretStoreError("The environment secret store is read-only")


class DefaultSecretStore:
    """Reads by reference scheme; writes always go to AWS Secrets Manager."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._aws = AwsSecretsManagerStore(settings)
        self._env = EnvSecretStore()

    async def get(self, ref: str) -> dict[str, Any]:
        if not is_supported_ref(ref, self._settings):
            raise SecretStoreError("Unsupported secret reference")
        if ref.startswith(ENV_PREFIX):
            return await self._env.get(ref)
        return await self._aws.get(ref)

    async def put(self, name: str, value: dict[str, Any]) -> str:
        return await self._aws.put(name, value)
