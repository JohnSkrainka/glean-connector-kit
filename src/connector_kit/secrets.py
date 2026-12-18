"""Where connector credentials live: Secrets Manager in AWS, a private file locally."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from mypy_boto3_secretsmanager import SecretsManagerClient


class SecretStore(Protocol):
    def read(self) -> dict[str, str]: ...
    def write(self, values: dict[str, str]) -> None: ...


class MemorySecretStore:
    def __init__(self, values: dict[str, str]) -> None:
        self.values = dict(values)

    def read(self) -> dict[str, str]:
        return dict(self.values)

    def write(self, values: dict[str, str]) -> None:
        self.values = dict(values)


class FileSecretStore:
    """Local development only. The file is created readable by its owner alone."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def read(self) -> dict[str, str]:
        if not self._path.exists():
            return {}
        values: dict[str, str] = json.loads(self._path.read_text())
        return values

    def write(self, values: dict[str, str]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._path.with_suffix(".tmp")
        with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(values, f)
        temporary.replace(self._path)


class AwsSecretStore:
    def __init__(self, client: SecretsManagerClient, secret_id: str) -> None:
        self._client = client
        self._secret_id = secret_id

    def read(self) -> dict[str, str]:
        values: dict[str, str] = json.loads(
            self._client.get_secret_value(SecretId=self._secret_id)["SecretString"]
        )
        return values

    def write(self, values: dict[str, str]) -> None:
        self._client.put_secret_value(SecretId=self._secret_id, SecretString=json.dumps(values))
