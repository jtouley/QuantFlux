"""The person's yes to an order, on both generations of the protocol."""

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import anyio
import pytest
from exec_fixtures import (
    EXIT_PLAN,
    LIMITS,
    QUOTES,
    THESIS,
    YES,
    move_price,
    order,
    run,
)
from mcp import MCPError
from mcp.client.client import Client
from mcp.client.session import ClientSession
from mcp.server import request_state
from mcp.server.mcpserver import resolve
from mcp.types import (
    ElicitationCapability,
    ElicitResult,
    FormElicitationCapability,
    InputRequiredResult,
    ListRootsResult,
    UrlElicitationCapability,
)
from mcp.types.version import LATEST_MODERN_VERSION

from quantflux_exec.server import create_server

CANNOT_ASK = "this client cannot ask the person to confirm"


def propose(gateway, regime: str, **fields) -> str:
    return gateway.propose(order(**fields), THESIS, [regime], EXIT_PLAN)


def events(gateway, kind: str) -> list[dict]:
    return [event["payload"] for event in gateway.ledger.events(kind)]


def nothing_happened(gateway, broker) -> None:
    """No order at the broker, and nobody's answer in the ledger."""
    assert broker.holdings == {}
    assert events(gateway, "order") == events(gateway, "intent") == []
    assert events(gateway, "confirmation") == []


def placed_once(gateway, broker) -> None:
    assert broker.holdings["ACME"].quantity == 10
    assert len(events(gateway, "order")) == len(events(gateway, "confirmation")) == 1


async def round_of(session, proposal_id: str, question=None, answer=None):
    """One call of place_order by a client that drives the rounds itself.

    `question` is an earlier round's result: its token goes back, and `answer` to it.
    """
    return await session.session.call_tool(
        "place_order",
        {"proposal_id": proposal_id},
        request_state=None if question is None else question.request_state,
        input_responses=None
        if answer is None
        else dict.fromkeys(question.input_requests, answer),
        allow_input_required=True,
    )


def modern(gateway, journey) -> None:
    run(gateway, journey, YES, mode=LATEST_MODERN_VERSION)


# Both generations -------------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [
        ElicitResult(action="accept"),
        ElicitResult(action="accept", content={}),
        ElicitResult(action="accept", content={"place_it": "true"}),
        ElicitResult(action="accept", content={"place_it": 1}),
    ],
)
def test_a_yes_that_is_not_a_boolean_places_nothing(world, mode, answer) -> None:
    gateway, broker, _, regime, _ = world
    proposal_id = propose(gateway, regime)

    async def journey(session, asked) -> None:
        refused = await session.call_tool("place_order", {"proposal_id": proposal_id})
        assert refused.is_error
        assert len(asked) == 1

    run(gateway, journey, answer, mode=mode)
    nothing_happened(gateway, broker)


@pytest.mark.parametrize(
    "offered,asks",
    [
        (None, False),
        (ElicitationCapability(url=UrlElicitationCapability()), False),
        (ElicitationCapability(), True),
        (ElicitationCapability(form=FormElicitationCapability()), True),
    ],
)
def test_only_a_client_that_shows_forms_is_asked(
    world, mode, monkeypatch, offered, asks
) -> None:
    gateway, broker, _, regime, _ = world
    proposal_id = propose(gateway, regime)
    declared = ClientSession._build_capabilities

    def capabilities(session, version):
        found = declared(session, version)
        return found.model_copy(update={"elicitation": offered})

    monkeypatch.setattr(ClientSession, "_build_capabilities", capabilities)

    async def journey(session, asked) -> None:
        placed = await session.call_tool("place_order", {"proposal_id": proposal_id})
        assert len(asked) == asks
        assert placed.is_error is not asks
        assert asks or CANNOT_ASK in placed.content[0].text

    run(gateway, journey, YES, mode=mode)
    if asks:
        assert broker.holdings["ACME"].quantity == 10
    else:
        nothing_happened(gateway, broker)


@pytest.mark.parametrize("price,passes", [("99.50", True), ("102", False)])
def test_a_quote_that_moves_while_the_person_reads_is_judged_by_the_recheck(
    world, mode, monkeypatch, price, passes
) -> None:
    gateway, broker, _, regime, _ = world
    proposal_id = propose(gateway, regime, quantity=Decimal(90))
    seen, checks, looks = [], [], []
    count = gateway._count_looks
    monkeypatch.setattr(
        gateway, "_count_looks", lambda *a: looks.append(a) or count(*a)
    )

    async def answer(context, params) -> ElicitResult:
        seen.append(params.message)
        move_price(broker, price)
        now = gateway.confirmation_text(gateway.check(proposal_id))
        assert "near limit" in params.message and now != params.message
        checks.append(len(events(gateway, "check")))
        # Whatever the text would be now, the ledger gets what was on the screen.
        monkeypatch.setattr(gateway, "confirmation_text", lambda report: "later")
        return YES

    async def main() -> None:
        async with Client(
            create_server(gateway), mode=mode, elicitation_callback=answer
        ) as session:
            placed = await session.call_tool(
                "place_order", {"proposal_id": proposal_id}
            )
            assert placed.structured_content["placed"] is passes, placed

    anyio.run(main)
    (shown,) = seen
    (confirmation,) = events(gateway, "confirmation")
    assert confirmation["shown"] == shown
    assert confirmation["confirmed"] is True
    # The one look of the asking; after the yes there is execute's check alone.
    assert len(looks) == 1
    assert len(events(gateway, "check")) == checks[0] + 1
    assert len(events(gateway, "order")) == passes
    assert (broker.holdings != {}) is passes


@pytest.mark.parametrize("change", ["limit", "kill switch"])
def test_what_changes_between_question_and_yes_stops_the_order(
    world, mode, change
) -> None:
    gateway, broker, _, regime, _ = world
    proposal_id = propose(gateway, regime)

    async def answer(context, params) -> ElicitResult:
        if change == "limit":
            gateway.limits = LIMITS.model_copy(
                update={"position_max_per_underlying_pct": Decimal("0.5")}
            )
        else:
            gateway.switch_on("synthetic stop")
        return YES

    async def main() -> None:
        async with Client(
            create_server(gateway), mode=mode, elicitation_callback=answer
        ) as session:
            refused = await session.call_tool(
                "place_order", {"proposal_id": proposal_id}
            )
            assert refused.structured_content["placed"] is False

    anyio.run(main)
    assert broker.holdings == {}
    assert events(gateway, "order") == []
    (confirmation,) = events(gateway, "confirmation")
    assert confirmation["confirmed"] is True


# 2026-07-28: the client calls again with the answer ---------------------------


def test_a_token_replayed_after_success_places_nothing_more(world) -> None:
    gateway, broker, _, regime, _ = world
    proposal_id = propose(gateway, regime)

    async def journey(session, asked) -> None:
        question = await round_of(session, proposal_id)
        first = await round_of(session, proposal_id, question, YES)
        assert first.structured_content["placed"] is True
        again = await round_of(session, proposal_id, question, YES)
        assert "already sent" in again.structured_content["reason"]

    modern(gateway, journey)
    placed_once(gateway, broker)


def hold_after_the_answer(monkeypatch) -> None:
    """Let two calls both have their answer read before either acts on it."""
    fulfil = resolve._fulfil

    async def slow(*args):
        found = await fulfil(*args)
        await anyio.sleep(0.05)
        return found

    monkeypatch.setattr(resolve, "_fulfil", slow)


async def at_once(session, proposal_id: str, *answers) -> list:
    """One question, answered by several calls at the same time."""
    question = await round_of(session, proposal_id)
    found = []

    async def send(answer) -> None:
        found.append(await round_of(session, proposal_id, question, answer))

    async with anyio.create_task_group() as group:
        for answer in answers:
            group.start_soon(send, answer)
    return [result.structured_content for result in found]


@pytest.mark.parametrize("held", [False, True])
def test_one_token_sent_twice_at_once_places_once(world, monkeypatch, held) -> None:
    gateway, broker, _, regime, _ = world
    proposal_id = propose(gateway, regime)
    if held:
        hold_after_the_answer(monkeypatch)

    async def journey(session, asked) -> None:
        answers = await at_once(session, proposal_id, YES, YES)
        assert sorted(a["placed"] for a in answers) == [False, True]
        (other,) = [a for a in answers if not a["placed"]]
        assert "already sent" in other["reason"]

    modern(gateway, journey)
    placed_once(gateway, broker)


def test_a_no_and_a_yes_at_once_count_as_one_answer(world, monkeypatch) -> None:
    gateway, broker, _, regime, _ = world
    proposal_id = propose(gateway, regime)
    hold_after_the_answer(monkeypatch)
    no = ElicitResult(action="decline")

    async def journey(session, asked) -> None:
        answers = await at_once(session, proposal_id, no, YES)
        assert [a["placed"] for a in answers] == [False, False]
        assert any("already used" in a["reason"] for a in answers)

    modern(gateway, journey)
    assert broker.holdings == {}
    (confirmation,) = events(gateway, "confirmation")
    assert confirmation["confirmed"] is False


def test_a_token_without_an_answer_asks_the_same_again(world) -> None:
    gateway, broker, _, regime, _ = world
    proposal_id = propose(gateway, regime)

    async def journey(session, asked) -> None:
        first = await round_of(session, proposal_id)
        second = await round_of(session, proposal_id, first)
        assert isinstance(second, InputRequiredResult)
        assert second.input_requests == first.input_requests
        assert len(events(gateway, "check")) == 1

    modern(gateway, journey)
    nothing_happened(gateway, broker)


def test_an_answer_that_is_no_elicitation_result_places_nothing(world) -> None:
    gateway, broker, _, regime, _ = world
    proposal_id = propose(gateway, regime)
    none = ListRootsResult(roots=[])

    async def journey(session, asked) -> None:
        question = await round_of(session, proposal_id)
        refused = await round_of(session, proposal_id, question, none)
        assert refused.is_error and "non-elicitation" in refused.content[0].text

    modern(gateway, journey)
    nothing_happened(gateway, broker)


@pytest.mark.parametrize("what", ["another proposal", "forged", "another process"])
def test_a_token_that_is_not_for_this_call_is_turned_away(world, what) -> None:
    gateway, broker, _, regime, _ = world
    proposal_id, other = propose(gateway, regime), propose(gateway, regime)
    questions = []

    async def take(session, asked) -> None:
        questions.append(await round_of(session, proposal_id))
        if what == "another proposal":
            with pytest.raises(MCPError, match="requestState"):
                await round_of(session, other, questions[0], YES)

    async def use(session, asked) -> None:
        question = questions[0]
        if what == "forged":
            question = question.model_copy(update={"request_state": "v1.forged"})
        with pytest.raises(MCPError, match="requestState"):
            await round_of(session, proposal_id, question, YES)

    modern(gateway, take)
    if what != "another proposal":
        modern(gateway, use)  # a new server has a key and a store of its own
    nothing_happened(gateway, broker)


@pytest.mark.parametrize("seconds,holds", [(700, True), (901, False)])
def test_the_sealed_token_lives_as_long_as_the_question(
    world, monkeypatch, seconds, holds
) -> None:
    gateway, broker, _, regime, _ = world
    proposal_id = propose(gateway, regime)
    real = request_state.time.time

    async def journey(session, asked) -> None:
        question = await round_of(session, proposal_id)
        later = SimpleNamespace(time=lambda: real() + seconds)
        monkeypatch.setattr(request_state, "time", later)
        if holds:
            placed = await round_of(session, proposal_id, question, YES)
            assert placed.structured_content["placed"] is True
        else:
            with pytest.raises(MCPError, match="requestState"):
                await round_of(session, proposal_id, question, YES)

    modern(gateway, journey)
    if not holds:
        nothing_happened(gateway, broker)


@pytest.mark.parametrize("answer", [YES, ElicitResult(action="decline")])
def test_an_answered_question_cannot_be_answered_again(
    world, monkeypatch, answer
) -> None:
    """The next question reads the same but for its check, so the old yes is not one."""
    gateway, broker, _, regime, _ = world
    proposal_id = propose(gateway, regime)
    kept = gateway.limits

    async def journey(session, asked) -> None:
        first = await round_of(session, proposal_id)
        if answer.action == "accept":  # a yes that the gate then refuses
            gateway.limits = LIMITS.model_copy(
                update={"position_max_per_underlying_pct": Decimal("0.5")}
            )
        refused = await round_of(session, proposal_id, first, answer)
        assert refused.structured_content["placed"] is False
        gateway.limits = kept
        again = await round_of(session, proposal_id, first, YES)
        assert isinstance(again, InputRequiredResult)
        one, two = (
            r.input_requests[k].params.message.split("\n")
            for r in (first, again)
            for k in r.input_requests
        )
        assert one[:-1] == two[:-1] and one[-1] != two[-1]

    modern(gateway, journey)
    assert broker.holdings == {}
    assert events(gateway, "order") == events(gateway, "intent") == []
    (confirmation,) = events(gateway, "confirmation")
    assert confirmation["confirmed"] is (answer.action == "accept")


def test_a_proposal_that_expired_before_the_yes_is_not_sent(world) -> None:
    gateway, broker, clock, regime, _ = world
    proposal_id = propose(gateway, regime)

    async def journey(session, asked) -> None:
        question = await round_of(session, proposal_id)
        clock.now += timedelta(seconds=901)
        # A fresh quote, so that nothing but its age stands against the proposal.
        fresh = QUOTES["ACME"].model_copy(update={"as_of": clock.now})
        broker.market["ACME"] = fresh
        late = await round_of(session, proposal_id, question, YES)
        assert late.structured_content["placed"] is False
        assert "expired" in late.structured_content["reason"]

    modern(gateway, journey)
    assert broker.holdings == {}
    assert events(gateway, "order") == []
    (confirmation,) = events(gateway, "confirmation")
    assert confirmation["confirmed"] is True


def test_two_questions_at_once_are_each_recorded_as_shown(world) -> None:
    """Up to 2025-11-25 a second call can ask while the first still waits."""
    gateway, broker, _, regime, _ = world
    proposal_id = propose(gateway, regime)
    seen, both = [], anyio.Event()

    async def answer(context, params) -> ElicitResult:
        seen.append(params.message)
        if len(seen) == 2:
            both.set()
        await both.wait()
        if params.message == seen[0]:
            return YES
        await anyio.sleep(0.2)
        return ElicitResult(action="decline")

    async def main() -> None:
        async with Client(
            create_server(gateway), mode="legacy", elicitation_callback=answer
        ) as session:
            call = session.call_tool, "place_order", {"proposal_id": proposal_id}
            async with anyio.create_task_group() as group:
                group.start_soon(*call)
                group.start_soon(*call)

    anyio.run(main)
    yes, no = events(gateway, "confirmation")
    assert yes["shown"] == seen[0] and f"check: {yes['check_id']}" in seen[0]
    assert no["confirmed"] is False and f"check: {no['check_id']}" in seen[1]
    assert broker.holdings["ACME"].quantity == 10


def test_an_answer_from_a_client_that_cannot_ask_is_refused(world) -> None:
    gateway, broker, _, regime, _ = world
    proposal_id = propose(gateway, regime)
    server = create_server(gateway)

    async def answer(context, params) -> ElicitResult:
        return YES

    async def main() -> None:
        async with Client(
            server, mode=LATEST_MODERN_VERSION, elicitation_callback=answer
        ) as able:
            question = await round_of(able, proposal_id)
        async with Client(server, mode=LATEST_MODERN_VERSION) as unable:
            refused = await round_of(unable, proposal_id, question, YES)
            assert refused.is_error and CANNOT_ASK in refused.content[0].text

    anyio.run(main)
    nothing_happened(gateway, broker)
