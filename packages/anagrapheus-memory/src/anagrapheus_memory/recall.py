"""
Retrieval as a sub-agent: search happens in one context, answering in another.

:class:`Recall` gives an answering agent a single ``recall`` tool. Calling it runs a
separate retriever agent that holds the search tools, searches as many times as it needs,
and returns a :class:`RecallBundle`: a bounded, ranked set of excerpts, each citing the
``seq`` of the turn it quotes. The answerer never sees raw search results.

The retriever works from the question it was configured with, not from anything the
answerer writes, so its model calls are keyed on the question alone: swap the answering
model and a recording still answers every retrieval call.

Two sets make the hand-off measurable: :attr:`Recall.tools`'s ``seen`` is what the
retriever encountered (trajectory recall), :attr:`Recall.delivered` is what it handed
back (output recall).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field
from pydantic_ai import Agent
from pydantic_ai.usage import RunUsage, UsageLimits

if TYPE_CHECKING:
    from pydantic_ai.models import Model
    from pydantic_ai.toolsets import FunctionToolset

    from anagrapheus_memory.tools import MemoryTools

__all__ = ["RETRIEVER_INSTRUCTIONS", "Recall", "RecallBundle", "RecallItem"]

#: The most excerpts a bundle may carry.
MAX_ITEMS = 8

RETRIEVER_INSTRUCTIONS = """\
You are a retrieval assistant. Another model will answer a question about a user's past \
conversations with an AI assistant, using only the excerpts you return. You have tools \
to search and read those conversations; the other model has none.

Find the evidence the question needs:
- Search several ways: different wordings, synonyms, names, and the entities involved.
- Read the sessions around good hits; the useful detail is often in a nearby turn.
- When a fact may have changed over time, find every statement of it and its date, so \
the latest one can be identified.
- When the question involves time, include the session dates needed to work it out.

Return at most 8 excerpts, most important first. Quote the conversation's own words \
in each excerpt, and give the seq and session date of the turn you quote. If nothing \
relevant exists, return no items and say so in the note.\
"""


class RecallItem(BaseModel, frozen=True):
    """One excerpt, citing the turn it quotes."""

    seq: int = Field(description="The seq of the quoted turn.")
    session_date: str = Field(description="The date of the session the turn is in.")
    excerpt: str = Field(max_length=1000, description="The relevant words, quoted.")


class RecallBundle(BaseModel, frozen=True):
    """What the retriever hands back: ranked excerpts and an optional note."""

    items: list[RecallItem] = Field(default_factory=list[RecallItem], max_length=MAX_ITEMS)
    note: str = Field(default="", description="Anything the answerer should know, briefly.")


@dataclass
class Recall:
    """
    A ``recall`` tool backed by a retriever agent over ``tools``.

    ``model`` should already be pinned (wrapped in ``PinnedModel``) if the run is to
    replay.
    """

    model: Model
    tools: MemoryTools
    #: The question the retriever searches for, as the answerer was asked it.
    question: str
    instructions: str = RETRIEVER_INSTRUCTIONS
    limits: UsageLimits = field(default_factory=lambda: UsageLimits(request_limit=25))
    #: Every ``seq`` the retriever has handed back.
    delivered: set[int] = field(default_factory=set[int])
    #: What the retriever's own model calls used, kept apart from the answerer's.
    usage: RunUsage = field(default_factory=RunUsage)

    def toolset(self) -> FunctionToolset[None]:
        """A toolset holding the single ``recall`` tool, for the answering agent."""
        from pydantic_ai.toolsets import FunctionToolset

        toolset = FunctionToolset[None]()
        toolset.add_function(self.recall, name="recall")
        return toolset

    async def recall(self) -> RecallBundle:
        """
        Search the user's past conversations for the evidence your question needs.

        Returns up to 8 quoted excerpts, most important first, each with the session
        date it comes from. Takes no arguments: it already knows your question.
        """
        retriever = Agent(
            model=self.model,
            deps_type=type(None),
            output_type=RecallBundle,
            instructions=self.instructions,
            toolsets=[self.tools.toolset()],
        )
        result = await retriever.run(self.question, usage_limits=self.limits)
        self.usage.incr(result.usage)
        bundle = result.output
        self.delivered.update(item.seq for item in bundle.items)
        return bundle
