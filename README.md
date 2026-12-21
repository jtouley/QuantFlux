# QuantFlux

QuantFlux v2 starts with a read-only market research MCP server. The initial catalog
declares SEC EDGAR Company Facts and Submissions, including the source URL, access rules, row grain,
and point-in-time caveats.

## Run the research server

From the repository root with Python 3.12 or newer and uv installed:

```sh
make check
uv run --locked --no-editable quantflux-research
```

For a stdio MCP client, set the command to `uv` and the arguments to
`["--directory", "/absolute/path/to/quantflux", "run", "--locked", "--no-editable", "quantflux-research"]`.

The server exposes `list_sources`, `describe_dataset`, `list_caveats`,
`get_fundamentals`, and `get_provenance`.
Catalog entries report `loaded: false` and null provenance until a local snapshot
is available. MCP calls require no network access or credentials.

## Refresh a local SEC snapshot

Run the refresh on a single machine for your SEC workload. Workers sharing the
same lake are paced together. Other machines and tools accessing the SEC must
share the SEC's overall 10 requests-per-second budget separately.

```sh
export QUANTFLUX_LAKE="$PWD/lake"
export QUANTFLUX_SEC_USER_AGENT="Your Name your-email@example.com"
uv run --locked --no-editable quantflux-refresh-sec 320193
uv run --locked --no-editable quantflux-refresh-sec --dataset submissions 320193
```

The command saves the response bytes by SHA-256 and appends a manifest containing
the CIK, endpoint, retrieval time, hash, and dataset version. The MCP server
reports the latest manifest across CIKs from the same `QUANTFLUX_LAKE` directory.
Its `loaded` flag indicates raw snapshot availability.

## Query point-in-time fundamentals

Refresh both datasets for the same CIK. Call `get_fundamentals` with a taxonomy,
concept, unit, inclusive fiscal end-date range, and timezone-aware cutoff.

```json
{
  "cik": "320193",
  "taxonomy": "us-gaap",
  "concept": "Assets",
  "unit": "USD",
  "period_start": "2024-01-01",
  "period_end": "2024-12-31",
  "as_of": "2025-01-31T21:00:00Z",
  "revision": "first_filed"
}
```

The tool joins by SEC accession number and includes filings accepted at or before
the cutoff. Use `latest_as_of` to include revisions available by that time.
Each result identifies both snapshots. Values are exact decimal strings.
By default the tool reads the most recent snapshots for the requested CIK. To
replay a query, pass the `companyfacts_version` and `submissions_version` values
from its result manifests. Use `get_provenance` with a source ID and dataset
version to inspect any retained manifest. Submissions refreshes fetch the
issuer's listed historical archives and record each archive's URL, retrieval time,
and SHA-256 in the parent manifest. Refresh older local Submissions snapshots to
include archives. The result counts facts excluded for missing acceptance timestamps.
