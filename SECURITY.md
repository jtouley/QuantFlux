# Security policy

## Reporting a vulnerability

Please don't describe a vulnerability in a public issue, pull request or discussion.

Report it privately through GitHub: on the repository's **Security** tab, choose **Report a vulnerability**
(<https://github.com/jtouley/quantflux/security/advisories/new>). Include what is affected, the steps to reproduce it
and the impact you expect.

If the **Report a vulnerability** button is missing, open a public issue titled "Security contact request", with no
details, and the maintainer will set up a private channel.

You will get a first response within 14 days.

## What to report

- **A way past the gate:** an order that reaches a broker without `quantflux_exec`'s checks, a limit that a prompt, a
  tool argument or a broker's answer can change, a live order that no person confirmed, or anything that turns live
  mode on.
- **Untrusted text taken as instructions:** a filing, a vendor's file or a broker's answer that changes what a tool
  does.
- **SQL that escapes:** a contract, a metric or a caller's value that makes DuckDB read or write a file, load an
  extension, reach the network or read a table that is not declared.
- **Leaks:** a broker key, an account number, market data, a strategy or an owner's limits in a log, a tool's answer,
  the ledger or this repository.
- **Workflow and token issues:** a GitHub Actions workflow that runs untrusted input, has more permissions than it
  needs, or exposes a secret.

## Out of scope

- The sources' own sites and APIs (the SEC, the OFR, Massive, Alpaca, Hugging Face). Report those to them.
- Whether a strategy makes money.

## How changes are reviewed

This is a one-person project for its maintainer's own use. There is no second maintainer to approve pull requests, so
OpenSSF Scorecard's Code-Review and Branch-Protection checks stay low. That score reflects the project honestly, and
we don't work around it with a second account or a bot approval. What stands in for a human reviewer is the check
named "CI result" (`.github/workflows/ci.yml`), which passes only when every hook, code gate, test and audit did; a pull
request that changes only documentation skips the tests.

## Supported versions

Only `main` is supported. There are no releases.
