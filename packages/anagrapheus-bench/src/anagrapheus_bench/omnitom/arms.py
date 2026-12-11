"""The three arms: what each asks the model, and how its answer becomes labels."""

from __future__ import annotations

import asyncio
from collections import Counter
from typing import TYPE_CHECKING, Final, Literal

from pydantic import BaseModel, Field
from pydantic_ai import Agent

from anagrapheus_bench.omnitom.data import Labels
from anagrapheus_bench.omnitom.fold import Links, Reading, derive, derive_hybrid
from anagrapheus_bench.omnitom.prompts import (
    EVENTS_INSTRUCTIONS,
    LINK_INSTRUCTIONS,
    events_input,
    label_from_events_instructions,
    link_input,
)
from anagrapheus_bench.omnitom.upstream import label_messages, parse_label_rows, row_key

if TYPE_CHECKING:
    from pydantic_ai.models import Model
    from pydantic_ai.settings import ModelSettings
    from pydantic_ai.usage import RunUsage

    from anagrapheus_bench.omnitom.data import Story

__all__ = ["Arm", "label_a", "label_b", "label_c", "label_h", "parse_table"]

type Arm = Literal["A", "B", "C", "H"]


# --- Arm A: the paper's prompt, a pipe table back -------------------------------------


async def label_a(
    story: Story, model: Model, usage: RunUsage, settings: ModelSettings | None = None
) -> list[Labels | None]:
    """
    The authors' zero-shot labelling call (:mod:`.upstream`), paired with gold as theirs is.

    A belief whose row is missing, or whose actor or belief text the model changed, is
    ``None``, and scores as wrong on every dimension, as it does in their metrics.
    """
    system, user = label_messages(story)
    agent = Agent(model, instructions=system, model_settings=settings)
    reply = (await agent.run(user, usage=usage)).output
    return parse_table(reply, story)


#: Their column names, as :class:`Labels` spells them.
_FIELDS: Final = {
    "order": "order",
    "truth-status": "truth_status",
    "knowledge-access": "knowledge_access",
    "representation": "representation",
    "content_type": "content_type",
    "mental-source": "mental_source",
    "context": "context",
}


def parse_table(reply: str, story: Story) -> list[Labels | None]:
    """The labels in ``reply`` for each of ``story``'s beliefs, paired as theirs are."""
    predicted = dict(parse_label_rows(reply))
    seen: Counter[tuple[str, str]] = Counter()
    labels: list[Labels | None] = []
    for belief in story.beliefs:
        base = row_key(belief.actor, belief.belief)
        row = predicted.get((base[0], base[1], seen[base]))
        seen[base] += 1
        labels.append(
            None if row is None else Labels.model_validate({_FIELDS[k]: v for k, v in row.items()})
        )
    return labels


# --- Arms B and C: read the story into events first -----------------------------------


async def _read(
    story: Story, model: Model, usage: RunUsage, settings: ModelSettings | None
) -> Reading:
    agent = Agent(
        model, instructions=EVENTS_INSTRUCTIONS, output_type=Reading, model_settings=settings
    )
    return (await agent.run(events_input(story), usage=usage)).output


async def _link(
    story: Story, reading: Reading, model: Model, usage: RunUsage, settings: ModelSettings | None
) -> Links:
    agent = Agent(model, instructions=LINK_INSTRUCTIONS, output_type=Links, model_settings=settings)
    return (
        await agent.run(link_input(story, reading.model_dump_json(indent=1)), usage=usage)
    ).output


async def label_b(
    story: Story, model: Model, usage: RunUsage, settings: ModelSettings | None = None
) -> list[Labels | None]:
    """Read, link, and derive the structural labels through anagrapheus (see :mod:`.fold`)."""
    reading = await _read(story, model, usage, settings)
    links = await _link(story, reading, model, usage, settings)
    return list(derive(story, reading, links))


async def label_h(
    story: Story, model: Model, usage: RunUsage, settings: ModelSettings | None = None
) -> list[Labels | None]:
    """
    One reading, then arm B's linking and arm C's labelling, each unchanged.

    The store decides where it has structure and the model elsewhere (see
    :func:`.fold.derive_hybrid`). The two calls after the reading are independent, so
    they go out together: in batch mode both join the same round.
    """
    reading = await _read(story, model, usage, settings)
    linked, judged = await asyncio.gather(
        _link(story, reading, model, usage, settings),
        _judge(story, reading, model, usage, settings),
        return_exceptions=True,
    )
    for outcome in (linked, judged):
        if isinstance(outcome, BaseException):
            raise outcome
    assert isinstance(linked, Links) and isinstance(judged, list)
    labels, _ = derive_hybrid(story, reading, linked, judged)
    return list(labels)


class _Labelled(BaseModel, frozen=True):
    index: int = Field(description="the belief's number in the table")
    order: Literal["0", "1", "2", "3"]
    truth_status: Literal["True", "False", "Unknown"]
    knowledge_access: Literal["Private", "Shared", "Public"]
    representation: Literal["Explicit", "Implicit"]
    content_type: Literal[
        "Location",
        "Contents/Physical State",
        "Identity/Relation",
        "Epistemic",
        "Desire/Intention",
        "Emotion",
        "Trait/Value",
        "Action/Event",
    ]
    mental_source: Literal[
        "Narration", "Perception", "Memory", "Testimony", "Inference", "Imagination", "Unknown"
    ]
    context: Literal["Deceptive", "Temporal", "Counterfactual", "Neutral"]


class _AllLabelled(BaseModel, frozen=True):
    beliefs: list[_Labelled]


async def _judge(
    story: Story, reading: Reading, model: Model, usage: RunUsage, settings: ModelSettings | None
) -> list[Labels | None]:
    agent = Agent(
        model,
        instructions=label_from_events_instructions(),
        output_type=_AllLabelled,
        model_settings=settings,
    )
    prompt = link_input(story, reading.model_dump_json(indent=1))
    answer = (await agent.run(prompt, usage=usage)).output
    by_index = {item.index: item for item in answer.beliefs}
    return [
        Labels.model_validate(by_index[i].model_dump(exclude={"index"})) if i in by_index else None
        for i in range(len(story.beliefs))
    ]


async def label_c(
    story: Story, model: Model, usage: RunUsage, settings: ModelSettings | None = None
) -> list[Labels | None]:
    """The control: read the story into events, then label every dimension itself."""
    reading = await _read(story, model, usage, settings)
    return await _judge(story, reading, model, usage, settings)
