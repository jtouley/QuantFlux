"""What the tests of the Alpaca paper account do again and again at its gateway."""

import json
from datetime import timedelta
from decimal import Decimal

import httpx
from alpaca_fake import Paper, buy
from exec_fixtures import place, result_file

from quantflux_exec.reconcile import run_reconciliation

# A proposal ID of the shape the adapter takes, for calls past the gateway.
KNOWN = "20260304150000000000-" + "a" * 32
OPEN = {"new", "held", "partially_filled"}


def posts(paper: Paper) -> list[dict]:
    return [json.loads(item.content) for item in paper.fake.sent("POST")]


def findings(paper: Paper) -> set[tuple[str, str]]:
    _, result = run_reconciliation(
        paper.ledger, {"alpaca": paper.broker}, paper.clock(), paper.clock
    )
    return {(item.kind, item.what) for item in result.findings}


def next_day(paper: Paper) -> None:
    paper.clock.now += timedelta(days=1)
    at = (paper.clock.now - timedelta(hours=1)).isoformat()
    paper.regime = result_file(paper.root, "get_regime", {"state": "calm", "as_of": at})


def rename_overnight(paper: Paper) -> None:
    """ACME becomes ACMEQ, with ten shares held."""
    next_day(paper)
    paper.fake.prices["ACMEQ"] = Decimal(100)
    paper.fake.post("NC", "SNC", ("ACME", "-10"), ("ACMEQ", "10"))
    paper.gateway.portfolio()


def split(paper: Paper, old: str, new: str, price: str, **changes) -> None:
    kind = "FSPLIT" if Decimal(new) > Decimal(old) else "RSPLIT"
    paper.fake.post("SPLIT", kind, ("ACME", f"-{old}"), ("ACME", new), **changes)
    paper.fake.prices["ACME"] = Decimal(price)


def send(gateway, proposal: str):
    report = gateway.check(proposal)
    return gateway.execute(report, gateway.confirmation_text(report), "elicitation")


def move(paper: Paper, price: str, stop_id: str | None = None):
    gateway = paper.gateway
    proposal = gateway.propose_stop_move(
        "ACME", Decimal(price), "it rose", [paper.regime], "the stop", stop_id
    )
    report = gateway.check(proposal)
    if not report.passed:
        return [check.name for check in report.checks if check.status == "fail"]
    return send(gateway, proposal)


def enter(paper: Paper, asked=None):
    placed = place(paper.gateway, paper.regime, asked or buy(attached_stop="95"))
    assert placed.placed, placed
    return paper.fake.orders[-1]


def resting(paper: Paper) -> list[tuple[str, str]]:
    return [
        (o["stop_price"], o["qty"])
        for o in paper.fake.orders
        if o["stop_price"] and o["status"] in OPEN
    ]


def after_replacing(fake, then) -> None:
    """Alpaca answers 200, and `then` says what the two orders really read as."""
    real = fake._replace

    def replace(item, body):
        answer = real(item, body)
        then(item, fake.orders[-1])
        return answer

    fake._replace = replace


def in_between(old, new) -> None:
    old["status"], new["status"] = "pending_replace", "pending_new"


def lose(fake, method):
    """The answer is lost once the call has taken effect, and looking for it fails."""
    real = fake._answer

    def answer(request):
        if request.method != method:
            return real(request)
        real(request)
        fake.fail("GET", "/v2/orders:by_client_order_id", 500, times=50)
        raise httpx.ReadTimeout("lost", request=request)

    fake._answer = answer

    def found() -> None:
        fake._answer = real
        fake.faults.clear()

    return found
