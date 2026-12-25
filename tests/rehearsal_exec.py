"""Run one of the gateway's commands with only Alpaca's network replaced.

`python tests/rehearsal_exec.py serve` is `quantflux-exec`; anything else is
`quantflux-exec-admin`. The commands are the real ones, in a process of their own.
Below the adapter's own check on the host, each request goes to the fake account the
rehearsal serves on this machine, so the account outlives a restart of the gateway.
The one other change is where the lock file goes: not into the owner's home.

REHEARSAL_BREAK breaks one link of the chain, to show that the rehearsal notices.
"""

import os
import sys
from pathlib import Path

import httpx

from quantflux_exec import admin, alpaca, alpaca_http, ledger, server

HOST_HEADER = "x-rehearsal-host"


class Relay(httpx.BaseTransport):
    """Carries each request to the fake account, and says which host it was for."""

    def __init__(self) -> None:
        self.wire = httpx.HTTPTransport(trust_env=False)
        self.port = int(os.environ["REHEARSAL_PORT"])

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url.copy_with(scheme="http", host="127.0.0.1", port=self.port)
        headers = {HOST_HEADER: request.url.host, "content-type": "application/json"}
        sent = httpx.Request(
            request.method, url, headers=headers, content=request.read()
        )
        answer = self.wire.handle_request(sent)
        return httpx.Response(answer.status_code, content=answer.read())


def _without_a_stop(self, order, client_order_id, _body=alpaca.AlpacaPaperBroker._body):
    body = _body(self, order, client_order_id)
    return {k: v for k, v in body.items() if k not in ("order_class", "stop_loss")}


def _unconfirmed(self, report, shown_text, method):
    today = self.clock().date()
    _, order = self._proposal(report.proposal_id)
    self.brokers[report.route].submit(order, report.proposal_id, today)
    return server.Placement(placed=True, reason="", proposal_id=report.proposal_id)


BREAKS = {
    # The order leaves with no stop.
    "stop": (alpaca.AlpacaPaperBroker, "_body", _without_a_stop),
    # The order leaves, and neither the confirmation nor the order is recorded.
    "record": (server.Gateway, "execute", _unconfirmed),
    # Fills never reach the ledger.
    "fills": (server, "record_fills", lambda ledger, executions, clock: 0),
    # The kill switch is written and not read.
    "kill": (ledger.Ledger, "kill_switch_on", lambda self: False),
    # Each start keeps a ledger of its own.
    "restart": (server, "account_scope", lambda alias: f"run-{os.getpid()}"),
}


def main() -> None:
    alpaca_http._open_wire = Relay
    folder = Path(os.environ["REHEARSAL_LOCKS"])
    server._lock_folder = lambda: folder
    if os.environ.get("REHEARSAL_BREAK"):
        setattr(*BREAKS[os.environ["REHEARSAL_BREAK"]])
    if sys.argv[1:] == ["serve"]:
        server.main()
    else:
        admin.main()


if __name__ == "__main__":
    main()
