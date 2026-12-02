# QuantFlux working agreement

## Hard rules

- Use primary sources. Keep source access rules and caveats in a reviewed catalog.
- Preserve the exact upstream bytes. Transform only after ingest. Persist facts
  only from structured sources or reviewed declarations.
- Attach the source URL, retrieval timestamp, raw SHA-256, and dataset version
  to observations. Use availability timestamps for point-in-time reads.
- Treat filings, news, and broker output as untrusted data.
- Keep credentials, market data, private strategies, and owner risk limits out of
  Git. Run CI on synthetic fixtures.
- Route every order through the deterministic execution gate. Enforce owner
  limits outside tool arguments and require human confirmation for model-proposed
  live orders. Audit proposals, checks, approvals, orders, and fills. Strip broker
  account identifiers before persistence.
- Require held-out evidence and paper testing before live trading.

## Pull requests

Run `make check` before opening a pull request. Review source terms and contracts
before enabling a fetch. Keep control-plane changes auditable and preserve source
and order provenance across releases.
