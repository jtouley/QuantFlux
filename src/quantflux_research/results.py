"""Record each tool result so an order proposal can cite its evidence.

A result ID is the SHA-256 of the result's canonical JSON, so the same answer
from the same snapshots always has the same ID and is stored once.
"""

import hashlib
import json
from pathlib import Path
from typing import Any

from quantflux_research.store import publish


def record_result(root: Path, tool: str, result: dict[str, Any]) -> str:
    body = json.dumps(
        {"tool": tool, "result": result}, sort_keys=True, allow_nan=False
    ).encode()
    result_id = hashlib.sha256(body).hexdigest()
    publish(root / "results" / f"{result_id}.json", body)
    return result_id
