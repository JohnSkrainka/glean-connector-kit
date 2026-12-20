"""Verifies HubSpot webhook requests and reduces them to the records they mention."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time

from connector_kit.definition import Webhook, WebhookRequest

MAX_AGE_SECONDS = 300
OBJECT_TYPES = {"company": "companies", "deal": "deals"}
# HubSpot decodes exactly these in the query string before signing.
_DECODE = {
    "%3A": ":", "%2F": "/", "%3F": "?", "%40": "@", "%21": "!", "%24": "$",
    "%27": "'", "%28": "(", "%29": ")", "%2A": "*", "%2C": ",", "%3B": ";",
}  # fmt: skip


def sign(secret: str, method: str, url: str, body: bytes, timestamp: str) -> str:
    path, separator, query = url.split("#")[0].partition("?")
    query = re.sub(r"%[0-9A-Fa-f]{2}", lambda m: _DECODE.get(m[0].upper(), m[0]), query)
    message = f"{method}{path}{separator}{query}".encode() + body + timestamp.encode()
    return base64.b64encode(hmac.new(secret.encode(), message, hashlib.sha256).digest()).decode()


def is_authentic(
    secret: str,
    method: str,
    url: str,
    body: bytes,
    timestamp: str,
    signature: str,
    now: float | None = None,
) -> bool:
    if not timestamp.isdecimal():
        return False
    age = (time.time() if now is None else now) - int(timestamp) / 1000
    if abs(age) > MAX_AGE_SECONDS:
        return False
    expected = sign(secret, method, url, body, timestamp)
    return hmac.compare_digest(expected.encode(), signature.encode())


def affected_records(body: bytes) -> list[tuple[str, str]]:
    """The (object type, ID) pairs to re-read. What happened to them does not matter."""
    found: dict[tuple[str, str], None] = {}
    for event in json.loads(body):
        # HubSpot's docs use both names for this field.
        kind = str(event.get("subscriptionType") or event.get("eventType") or "")
        object_type = OBJECT_TYPES.get(kind.split(".")[0])
        if object_type is None:
            continue
        ids = [event.get("objectId"), event.get("primaryObjectId"), event.get("newObjectId")]
        ids += event.get("mergedObjectIds") or []
        for record_id in ids:
            if record_id:
                found[(object_type, str(record_id))] = None
    return list(found)


def verify(request: WebhookRequest, secret: str) -> bool:
    return is_authentic(
        secret,
        request.method,
        request.url,
        request.body,
        request.headers.get("x-hubspot-request-timestamp", ""),
        request.headers.get("x-hubspot-signature-v3", ""),
    )


WEBHOOK = Webhook(
    secret="client_secret",  # noqa: S106 - the name of a secret, not its value
    is_authentic=verify,
    records=affected_records,
)
