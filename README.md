# QuantFlux

QuantFlux v2 starts with a read-only market research MCP server. The initial catalog
declares SEC EDGAR Company Facts, including the source URL, access rules, row grain,
and point-in-time caveats.

## Run the research server

From the repository root with Python 3.12 or newer and uv installed:

```sh
make check
uv run --locked --no-editable quantflux-research
```

For a stdio MCP client, set the command to `uv` and the arguments to
`["--directory", "/absolute/path/to/quantflux", "run", "--locked", "--no-editable", "quantflux-research"]`.

The server exposes `list_sources`, `describe_dataset`, and `list_caveats`.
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
```

The command saves the response bytes by SHA-256 and appends a manifest containing
the CIK, endpoint, retrieval time, hash, and dataset version. The MCP server
reports the latest manifest across CIKs from the same `QUANTFLUX_LAKE` directory.
Its `loaded` flag indicates raw snapshot availability. Fundamentals queries and
filing acceptance timestamps are pending.
