"""The person's yes to an order.

The SDK puts the question (`Elicit`, `Resolve`): up to protocol 2025-11-25 the server
asks and waits, since 2026-07-28 the client calls the tool again with the answer, under
a sealed token. What is kept here is what the SDK leaves to us: the report and text the
person was shown, so that the ledger records them, and that a yes counts once.
"""

from typing import Any

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

# How long the SDK's token for a question holds.
QUESTION_SECONDS = 900


class ConfirmOrder(BaseModel):
    # Strict: "true" or 1 is not the person's yes.
    place_it: bool = Field(description="Place this order exactly as shown", strict=True)


def refuse_if_it_cannot_ask(ctx: Context) -> None:
    """A client must show forms. A bare `elicitation: {}` means it does.

    The SDK checks this too, but with an error of another shape, and not at all when
    an answer comes along.
    """
    capabilities = ctx.client_capabilities
    offered = None if capabilities is None else capabilities.elicitation
    if offered is None or (offered.form is None and offered.url is not None):
        raise ToolError("Refused: this client cannot ask the person to confirm")


class Question:
    """An order as it goes to the person, or past them when the owner lets it."""

    def __init__(
        self, proposal_id: str, report: Any, text: str, unattended: bool = False
    ) -> None:
        self.proposal_id, self.report, self.text = proposal_id, report, text
        self.unattended = unattended
        self.used = False


class Questions:
    """The last question put for each proposal, until it is answered."""

    def __init__(self) -> None:
        self._open: dict[str, Question] = {}

    def keep(self, question: Question) -> Question:
        self._open[question.proposal_id] = question
        return question

    def kept(self, proposal_id: str) -> Question | None:
        return self._open.get(proposal_id)

    def take(self, question: Question) -> bool:
        """Spend a question's answer, once. Nothing may be awaited in here."""
        if question.used:
            return False
        question.used = True
        if self.kept(question.proposal_id) is question:
            del self._open[question.proposal_id]
        return True
