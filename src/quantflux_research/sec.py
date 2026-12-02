"""Fetch SEC Company Facts into the local raw lake."""

import argparse
import fcntl
import json
import os
import re
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
from pydantic import HttpUrl

from quantflux_research.registry import Source, load_catalog
from quantflux_research.store import SOURCE_ID, Snapshot, lake_root, save_snapshot

MAX_BODY_BYTES = 32 * 1024 * 1024
_CONTACT = re.compile(r"\b[^\s@]+@[^\s@]+\.[^\s@]+\b")


def ingest(
    root: Path, source: Source, cik: str, user_agent: str, client: httpx.Client
) -> Snapshot:
    if not re.fullmatch(r"[0-9]{1,10}", cik) or int(cik) == 0:
        raise ValueError("CIK must be a positive number of at most 10 ASCII digits")
    cik = cik.zfill(10)
    if (
        not user_agent.isascii()
        or not user_agent.isprintable()
        or _CONTACT.search(user_agent) is None
    ):
        raise ValueError("Set QUANTFLUX_SEC_USER_AGENT with a name and contact email")

    url = HttpUrl(source.endpoint_template.format(cik=cik))
    if url.scheme != "https" or url.host != source.host:
        raise ValueError("SEC endpoint does not match the catalog host")
    headers = {"User-Agent": user_agent, "Accept-Encoding": "identity"}

    root.mkdir(parents=True, exist_ok=True)
    with (root / ".sec-fetch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        started = time.monotonic()
        try:
            with client.stream(
                "GET", str(url), headers=headers, follow_redirects=False
            ) as res:
                res.raise_for_status()
                if (
                    res.headers.get("Content-Encoding", "identity").lower()
                    != "identity"
                ):
                    raise ValueError("SEC returned an unexpected content encoding")
                raw = bytearray()
                for chunk in res.iter_raw():
                    raw.extend(chunk)
                    if len(raw) > MAX_BODY_BYTES:
                        raise ValueError("SEC response exceeded the size limit")
                    if time.monotonic() - started > 60:
                        raise ValueError("SEC response exceeded the download deadline")
                retrieved_at = datetime.now(UTC)
        finally:
            # Cap all local workers sharing this lake, including failed requests.
            time.sleep(
                max(
                    0.0,
                    1 / min(10, source.requests_per_second)
                    - (time.monotonic() - started),
                )
            )

    payload = json.loads(raw)
    if (
        not isinstance(payload, dict)
        or type(payload.get("cik")) is not int
        or payload["cik"] != int(cik)
        or not isinstance(payload.get("facts"), dict)
    ):
        raise ValueError("SEC response is not Company Facts for the requested CIK")

    return save_snapshot(root, cik, url, retrieved_at, bytes(raw))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cik", help="SEC Central Index Key")
    args = parser.parse_args()

    try:
        with httpx.Client(timeout=20) as client:
            snapshot = ingest(
                lake_root(),
                load_catalog()[SOURCE_ID],
                args.cik,
                os.environ.get("QUANTFLUX_SEC_USER_AGENT", ""),
                client,
            )
    except (httpx.HTTPError, OSError, ValueError) as exc:
        parser.exit(1, f"SEC refresh failed: {exc}\n")
    print(snapshot.model_dump_json())
