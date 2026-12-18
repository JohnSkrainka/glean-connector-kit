from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent


def test_demo_runs_the_cli_over_real_http():
    run = subprocess.run(
        [sys.executable, ROOT / "scripts" / "demo.py"], capture_output=True, text=True, timeout=120
    )
    assert run.returncode == 0, run.stderr
    results = [line.strip() for line in run.stdout.splitlines() if " | mode=" in line]
    assert results == [
        "exit 0 | mode=full indexed=252 deleted=0 guard_tripped=0",
        "exit 0 | mode=incremental indexed=1 deleted=1 guard_tripped=0",
        "exit 1 | mode=full indexed=0 deleted=0 guard_tripped=1",
        "exit 0 | mode=full indexed=251 deleted=0 guard_tripped=0",
    ]
