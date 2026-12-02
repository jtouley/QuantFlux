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
Catalog entries report `loaded: false` and null observation provenance until a
snapshot can be served. Calls use packaged declarations and require no network
access or credentials.

The next research slice is SEC ingestion with raw-byte preservation, manifests
and a point-in-time fundamentals contract. Governed SQL and trade execution are
later slices.
