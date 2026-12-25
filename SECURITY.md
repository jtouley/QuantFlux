# Security policy

Please do not describe a vulnerability in a public issue or pull request. Report it on the repository's **Security**
tab with [**Report a vulnerability**](https://github.com/jtouley/quantflux/security/advisories/new), saying what is
affected and how to reproduce it. If that button is missing, open an issue titled "Security contact request" with no
details. One person maintains this; expect a first answer within 14 days.

What counts most:

- an order that reaches a broker without passing the gate, or without the confirmation the gate asks for;
- a limit, kill switch or reconciliation finding that a tool call can change or clear;
- a key, account number, vendor price or owner limit that is stored, logged or committed where it should not be;
- a public Hugging Face dataset that is written to or read from;
- a SQL value passed to a tool that is run as SQL.

Only the newest commit on `main` is supported. Orders go to a simulator; no live broker is connected.
