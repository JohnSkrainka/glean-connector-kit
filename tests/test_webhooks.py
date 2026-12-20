from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import boto3
import pytest
from moto import mock_aws

from connector_app import webhook_lambdas
from connectors.hubspot.webhooks import affected_records, is_authentic, sign

SECRET = "shh"
URL = "https://hook.test/hubspot"


def test_signature_matches_an_independent_calculation():
    message = b"POSThttps://hook.test/a%20b?x=a:b&y=%201" + b"{}" + b"1000"
    expected = base64.b64encode(hmac.new(b"shh", message, hashlib.sha256).digest()).decode()
    # Only the query string is decoded, and only the characters HubSpot lists.
    assert sign(SECRET, "POST", "https://hook.test/a%20b?x=a%3Ab&y=%201", b"{}", "1000") == expected


@pytest.mark.parametrize(
    ("change", "valid"),
    [
        ({}, True),
        ({"body": b"[1]"}, False),
        ({"url": URL + "/other"}, False),
        ({"secret": "wrong"}, False),
        ({"signature": "nonsense-é"}, False),
        ({"timestamp": ""}, False),
        ({"now": 1301.0}, False),  # replayed after the 5 minute window
        ({"now": 1299.0}, True),
    ],
)
def test_authenticity(change, valid):
    request = {
        "secret": SECRET, "method": "POST", "url": URL, "body": b"[]", "timestamp": "1000000",
        "signature": sign(SECRET, "POST", URL, b"[]", "1000000"), "now": 1000.0,
    }  # fmt: skip
    assert is_authentic(**(request | change)) is valid


def test_events_reduce_to_unique_records():
    events = [
        {"subscriptionType": "company.propertyChange", "objectId": 1},
        {"subscriptionType": "company.deletion", "objectId": 1},
        {"eventType": "deal.creation", "objectId": 2},
        {"subscriptionType": "company.merge", "primaryObjectId": 3, "mergedObjectIds": [4, 5]},
        {"subscriptionType": "contact.creation", "objectId": 6},
    ]
    assert affected_records(json.dumps(events).encode()) == [
        ("companies", "1"),
        ("deals", "2"),
        ("companies", "3"),
        ("companies", "4"),
        ("companies", "5"),
    ]


@pytest.fixture
def aws(monkeypatch):
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.setenv(name, "test")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    with mock_aws():
        secrets = boto3.client("secretsmanager")
        secrets.create_secret(Name="hubspot", SecretString=json.dumps({"client_secret": SECRET}))
        queue = boto3.client("sqs").create_queue(QueueName="hooks")["QueueUrl"]
        monkeypatch.setenv("CONNECTOR_SECRET_ID", "hubspot")
        monkeypatch.setenv("WEBHOOK_QUEUE_URL", queue)
        monkeypatch.setenv("CONNECTOR", "hubspot")
        webhook_lambdas._signing_secret.cache_clear()
        webhook_lambdas._sqs.cache_clear()
        yield queue


def url_event(body: bytes, signature: str, timestamp: str) -> dict:
    return {
        "requestContext": {"domainName": "hook.test", "http": {"method": "POST"}},
        "rawPath": "/hubspot",
        "rawQueryString": "",
        "headers": {
            "x-hubspot-request-timestamp": timestamp,
            "x-hubspot-signature-v3": signature,
        },
        "body": base64.b64encode(body).decode(),
        "isBase64Encoded": True,
    }


def messages(queue: str) -> list:
    found = boto3.client("sqs").receive_message(QueueUrl=queue).get("Messages", [])
    return [json.loads(m["Body"]) for m in found]


def test_receiver_queues_signed_requests_only(aws):
    body = json.dumps([{"subscriptionType": "deal.creation", "objectId": 7}]).encode()
    stamp = str(int(time.time() * 1000))
    forged = webhook_lambdas.receive(url_event(body, "forged", stamp), None)
    assert forged["statusCode"] == 401
    assert messages(aws) == []

    signature = sign(SECRET, "POST", URL, body, stamp)
    assert webhook_lambdas.receive(url_event(body, signature, stamp), None)["statusCode"] == 200
    assert messages(aws) == [[["deals", "7"]]]


def test_processor_refreshes_the_queued_records(world, monkeypatch):
    world.engine().run("full")
    world.hub.archive("companies", world.birch)
    monkeypatch.setenv("CONNECTOR", "hubspot")
    monkeypatch.setattr(webhook_lambdas, "build_engine", lambda _: world.engine())
    body = json.dumps([["companies", world.birch]])
    webhook_lambdas.process({"Records": [{"body": body}]}, None)
    assert "Birch" not in world.titles
