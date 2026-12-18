"""Metrics as CloudWatch Embedded Metric Format: one JSON log line, no API calls or extra IAM."""

from __future__ import annotations

import json
import sys
import time
from dataclasses import dataclass
from typing import Protocol, TextIO

NAMESPACE = "GleanConnectors"


@dataclass
class SyncResult:
    connector: str
    mode: str
    success: bool = False
    indexed: int = 0
    deleted: int = 0
    guard_tripped: bool = False
    duration_seconds: float = 0.0
    error: str | None = None


class Metrics(Protocol):
    def record(self, result: SyncResult) -> None: ...


class EmfMetrics:
    def __init__(self, environment: str, stream: TextIO | None = None) -> None:
        self._environment = environment
        self._stream = stream

    def record(self, result: SyncResult) -> None:
        units = {
            "SyncSuccess": "None",
            "DocumentsIndexed": "Count",
            "DocumentsDeleted": "Count",
            "GuardTripped": "Count",
            "SyncDuration": "Seconds",
        }
        line = {
            "_aws": {
                "Timestamp": int(time.time() * 1000),
                "CloudWatchMetrics": [
                    {
                        "Namespace": NAMESPACE,
                        "Dimensions": [
                            ["Environment", "Connector"],
                            ["Environment", "Connector", "Mode"],
                        ],
                        "Metrics": [{"Name": n, "Unit": u} for n, u in units.items()],
                    }
                ],
            },
            "Environment": self._environment,
            "Connector": result.connector,
            "Mode": result.mode,
            "SyncSuccess": int(result.success),
            "DocumentsIndexed": result.indexed,
            "DocumentsDeleted": result.deleted,
            "GuardTripped": int(result.guard_tripped),
            "SyncDuration": round(result.duration_seconds, 3),
            "Error": result.error,
        }
        print(json.dumps(line), file=self._stream or sys.stdout, flush=True)
