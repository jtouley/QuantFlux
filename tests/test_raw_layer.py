"""Hard rule 5 for every adapter type: the lake holds each response exactly as
it was sent, whatever the type, and a manifest names only those bytes.

One case per registered type, so a new type needs its case here and never a
test file of its own; the guard below fails a type without one. Adapted from
health-data-registry's test_raw_layer.py. Synthetic responses only.
"""

import hashlib
import json
from pathlib import Path

import pytest
from covenant.lake.sources import TYPES
from dataset_fixtures import form345
from fsi_fixtures import fsi_csv, today
from ingest_fixtures import SEC_ENV, no_pause, respond

from quantflux_research import ingest
from quantflux_research.registry import load_catalog

INDEX = b'<a href="/files/structureddata/data/insider/2026q3_form345.zip">x</a>'
RECENT = {"accessionNumber": [], "acceptanceDateTime": []}
OLDER = "CIK0000000123-submissions-001.json"
# Odd spacing, number forms and key order: none of it may be tidied on the way in.
ODD = b'{ "results":[{"T":"SYNA","c":1.10,"v":1e3}],\r\n "adjusted":false }'

# type -> (source, scope, environment, path prefix -> body sent)
CASES: dict[str, tuple[str, dict[str, str], dict[str, str], dict[str, bytes]]] = {
    "massive": ("massive-stocks-daily", {"period": "2026-03-02"}, {}, {"/v2/": ODD}),
    "alpaca": (
        "alpaca-stocks-daily",
        {
            "symbol": "SYNA",
            "adjustment": "raw",
            "start": "2026-03-02",
            "end": "2026-03-06",
        },
        {},
        {"/v2/stocks/SYNA/": b'{"symbol":"SYNA",  "bars":[{"c":1.10}]}'},
    ),
    "fred": (
        "fred-vixcls",
        {},
        {"QUANTFLUX_FRED_API_KEY": "0" * 32},
        {"/fred/": b'{"observations":[{"date":"2026-03-02","value":"19.50"}] }'},
    ),
    "file": (
        "ofr-fsi",
        {"period": "snapshot"},
        {},
        {"/fin": fsi_csv(today())},
    ),
    "https_json": (
        "sec-submissions",
        {"cik": "123"},
        SEC_ENV,
        {
            f"/submissions/{OLDER}": json.dumps(RECENT).encode() + b"\n",
            "/submissions/CIK0000000123.json": json.dumps(
                {
                    "cik": "123",
                    "filings": {"recent": RECENT, "files": [{"name": OLDER}]},
                }
            ).encode(),
        },
    ),
    "sec_dataset": (
        "sec-insider-transactions",
        {"period": "2026q3_form345.zip"},
        SEC_ENV,
        {"/files/": form345(), "/data-research/": INDEX},
    ),
}


def test_every_adapter_type_has_a_case() -> None:
    used = {source.adapter for source in load_catalog().values()}
    assert set(CASES) == used <= set(TYPES)


@pytest.mark.parametrize("kind", sorted(CASES))
def test_a_type_keeps_every_response_as_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    no_pause(monkeypatch)
    source_id, scope, env, sent = CASES[kind]
    source = load_catalog()[source_id].model_copy(update={"terms": None})
    assert source.adapter == kind
    manifest = ingest.load(tmp_path, source, scope, respond(sent), env=env)
    by_hash = {hashlib.sha256(body).hexdigest(): body for body in sent.values()}
    kept = {path.name: path.read_bytes() for path in (tmp_path / "raw").iterdir()}
    assert kept == by_hash
    named = json.dumps(manifest.model_dump(mode="json"))
    assert manifest.raw_sha256 in by_hash
    for digest in by_hash:
        # Every response is in the landing file; the manifest may leave out a
        # page that holds no data (the SEC index page).
        assert digest in named or by_hash[digest] == INDEX
