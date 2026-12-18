"""Two Lambdas with a queue between them.

HubSpot expects an answer within 5 seconds, so `receive` only verifies and enqueues. `process`
does the slow work, and SQS retries it and parks repeated failures in a dead-letter queue.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from functools import lru_cache
from typing import TYPE_CHECKING, Any

import boto3

from connector_app.runtime import build_engine, secret_store
from connectors.hubspot.webhooks import affected_records, is_authentic

if TYPE_CHECKING:
    from mypy_boto3_sqs import SQSClient

log = logging.getLogger(__name__)
MAX_RECORDS_PER_MESSAGE = 50


@lru_cache(maxsize=1)
def _client_secret() -> str:
    return secret_store("hubspot").read()["client_secret"]


@lru_cache(maxsize=1)
def _sqs() -> SQSClient:
    return boto3.client("sqs")


def receive(event: dict[str, Any], context: object) -> dict[str, Any]:
    """Lambda function URL handler."""
    request = event["requestContext"]
    headers = event["headers"]  # AWS lower-cases these
    body = (event.get("body") or "").encode()
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body)
    # domainName comes from AWS, so a forged Host header cannot influence it.
    query = f"?{event['rawQueryString']}" if event.get("rawQueryString") else ""
    url = f"https://{request['domainName']}{event['rawPath']}{query}"
    if not is_authentic(
        _client_secret(),
        request["http"]["method"],
        url,
        body,
        headers.get("x-hubspot-request-timestamp", ""),
        headers.get("x-hubspot-signature-v3", ""),
    ):
        return {"statusCode": 401}

    records = affected_records(body)
    for start in range(0, len(records), MAX_RECORDS_PER_MESSAGE):
        _sqs().send_message(
            QueueUrl=os.environ["WEBHOOK_QUEUE_URL"],
            MessageBody=json.dumps(records[start : start + MAX_RECORDS_PER_MESSAGE]),
        )
    return {"statusCode": 200}


def process(event: dict[str, Any], context: object) -> None:
    """SQS handler. Raising returns the batch to the queue, which is safe to repeat."""
    records = [(kind, rid) for m in event["Records"] for kind, rid in json.loads(m["body"])]
    build_engine("hubspot").refresh(records)
