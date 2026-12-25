# Where these skills come from

`odcs-data-contracts` and `odcs-context` are copied unchanged from
[jtouley/odcs-skills](https://github.com/jtouley/odcs-skills), commit
`982d99bca70db96dbebb86f850f53e1b0f80c51a`, under the Apache-2.0 licence in `LICENSE-odcs-skills`.

- To update them, copy both folders again from a newer commit and change the
  commit named here. Do not edit the copies.
- `standards/odcs-json-schema-v3.2.0.json` is the copy of the schema the
  validator finds for this repository's contracts. A test runs the validator
  over every contract and fails on an error or a deprecated field.
- Where a skill and this repository's `CLAUDE.md` differ, `CLAUDE.md` wins:
  only the subset of ODCS that `contracts.py` reads is accepted.
