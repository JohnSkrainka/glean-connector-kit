"""Builds an engine from environment variables. Uses AWS when configured, else local files."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

import boto3

from connector_kit.engine import SyncEngine
from connector_kit.metrics import EmfMetrics
from connector_kit.rest import connect
from connector_kit.secrets import AwsSecretStore, FileSecretStore, SecretStore
from connector_kit.sink import GleanSink
from connector_kit.source import Source
from connector_kit.state import DynamoStateStore, FileStateStore, StateStore
from connectors.registry import CONNECTORS

LOCAL = Path(".local")


def secret_store(connector: str, env: Mapping[str, str] = os.environ) -> SecretStore:
    if secret_id := env.get("CONNECTOR_SECRET_ID"):
        return AwsSecretStore(boto3.client("secretsmanager"), secret_id)
    return FileSecretStore(LOCAL / f"{connector}-secrets.json")


def _state_store(env: Mapping[str, str]) -> StateStore:
    if table := env.get("STATE_TABLE"):
        return DynamoStateStore(boto3.resource("dynamodb").Table(table))
    return FileStateStore(LOCAL / "state.json")


def _glean_token(env: Mapping[str, str]) -> str:
    if secret_id := env.get("GLEAN_SECRET_ID"):
        return AwsSecretStore(boto3.client("secretsmanager"), secret_id).read()["token"]
    return env["GLEAN_INDEXING_API_TOKEN"]


def build_source(connector: str, env: Mapping[str, str] = os.environ) -> Source:
    return connect(CONNECTORS[connector], secret_store(connector, env), env)


def build_sink(source: Source, env: Mapping[str, str] = os.environ) -> GleanSink:
    return GleanSink(env["GLEAN_SERVER_URL"], _glean_token(env), source.datasource.name)


def build_engine(connector: str, env: Mapping[str, str] = os.environ) -> SyncEngine:
    source = build_source(connector, env)
    return SyncEngine(
        source,
        build_sink(source, env),
        _state_store(env),
        EmfMetrics(env.get("ENVIRONMENT", "local")),
    )
