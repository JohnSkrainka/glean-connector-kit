from __future__ import annotations

import io
import json
import stat
from datetime import UTC, datetime

import boto3
import pytest
from moto import mock_aws

from connector_kit.metrics import EmfMetrics, SyncResult
from connector_kit.secrets import AwsSecretStore, FileSecretStore
from connector_kit.state import DynamoStateStore, FileStateStore, MemoryStateStore, SyncState

STATE = SyncState(datetime(2026, 12, 18, 9, 30, tzinfo=UTC), 1234, "abc")


@pytest.fixture(params=["memory", "file", "dynamo"])
def make_store(request, tmp_path, monkeypatch):
    if request.param == "memory":
        yield lambda clock: MemoryStateStore(clock)
    elif request.param == "file":

        def file_store(clock):
            store = FileStateStore(tmp_path / "state.json")
            store._clock = clock
            return store

        yield file_store
    else:
        for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
            monkeypatch.setenv(name, "test")
        with mock_aws():
            table = boto3.resource("dynamodb", region_name="us-west-2").create_table(
                TableName="state",
                KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
                AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
                BillingMode="PAY_PER_REQUEST",
            )
            yield lambda clock: DynamoStateStore(table, clock)


def test_state_round_trips(make_store):
    store = make_store(lambda: 0)
    assert store.load("a") == SyncState()
    store.save("a", STATE)
    assert store.load("a") == STATE
    assert store.load("b") == SyncState()


def test_lock_is_exclusive_until_released_or_expired(make_store):
    now = [1000.0]
    store = make_store(lambda: now[0])
    assert store.acquire("a", "one", 60)
    assert not store.acquire("a", "two", 60)
    assert store.acquire("b", "two", 60)
    store.release("a", "two")  # not the holder, so nothing happens
    assert not store.acquire("a", "two", 60)
    now[0] += 61
    assert store.acquire("a", "two", 60)
    store.release("a", "one")  # the expired holder must not free the new one's lock
    assert not store.acquire("a", "three", 60)


def test_secret_file_is_private(tmp_path):
    path = tmp_path / "nested" / "secrets.json"
    store = FileSecretStore(path)
    assert store.read() == {}
    store.write({"a": "b"})
    assert store.read() == {"a": "b"}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@mock_aws
def test_aws_secret_round_trips():
    client = boto3.client(
        "secretsmanager",
        region_name="us-west-2",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    client.create_secret(Name="s", SecretString="{}")
    store = AwsSecretStore(client, "s")
    store.write({"a": "b"})
    assert store.read() == {"a": "b"}


def test_metrics_use_embedded_metric_format():
    stream = io.StringIO()
    EmfMetrics("prod", stream).record(SyncResult("hubspotcrm", "full", success=True, indexed=3))
    line = json.loads(stream.getvalue())
    directive = line["_aws"]["CloudWatchMetrics"][0]
    for metric in directive["Metrics"]:
        assert metric["Name"] in line
    for dimension in {d for group in directive["Dimensions"] for d in group}:
        assert dimension in line
    assert (line["SyncSuccess"], line["DocumentsIndexed"]) == (1, 3)
