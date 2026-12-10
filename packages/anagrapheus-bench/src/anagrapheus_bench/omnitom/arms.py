"""The three arms: what each asks the model, and how its answer becomes labels."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field
from pydantic_ai import Agent

from anagrapheus_bench.omnitom.data import DIMENSIONS, VALUES, Labels
from anagrapheus_bench.omnitom.fold import Links, Reading, derive
from anagrapheus_bench.omnitom.prompts import (
    EVENTS_INSTRUCTIONS,
    LINK_INSTRUCTIONS,
    STAGE2_L3,
    events_input,
    label_from_events_instructions,
    link_input,
    stage2_input,
)

if TYPE_CHECKING:
    from pydantic_ai.models import Model
    from pydantic_ai.settings import ModelSettings
    from pydantic_ai.usage import RunUsage

    from anagrapheus_bench.omnitom.data import Dimension, Story

__all__ = ["Arm", "label_a", "label_b", "label_c", "parse_table"]

type Arm = Literal["A", "B", "C"]


# --- Arm A: the paper's prompt, a pipe table back -------------------------------------


async def label_a(
    story: Story, model: Model, usage: RunUsage, settings: ModelSettings | None = None
) -> list[Labels | None]:
    """The paper's zero-shot Level 3 prompt; a belief its table leaves out is ``None``."""
    agent = Agent(model, instructions=STAGE2_L3, model_settings=settings)
    reply = (await agent.run(stage2_input(story), usage=usage)).output
    return parse_table(reply, story)


def parse_table(reply: str, story: Story) -> list[Labels | None]:
    """
    The labels in a pipe table, one per belief of ``story``.

    Rows are matched to beliefs by their belief text where it is unambiguous, and by
    position when the table has exactly one row per belief. A row whose labels fall
    outside a dimension's closed set keeps the value as given, so it scores as wrong
    rather than vanishing.
    """
    rows: list[list[str]] = []
    for line in reply.splitlines():
        if "|" not in line:
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 2 + len(DIMENSIONS):
            continue
        if cells[0].lower() == "actor" or set("".join(cells)) <= set("-: "):
            continue
        rows.append(cells)
    labelled = [_labels(row[-len(DIMENSIONS) :]) for row in rows]
    if len(rows) == len(story.beliefs):
        return list(labelled)
    by_text: dict[str, Labels] = {}
    for row, labels in zip(rows, labelled, strict=True):
        by_text.setdefault(_key(row[0], " | ".join(row[1 : -len(DIMENSIONS)])), labels)
    return [by_text.get(_key(b.actor, b.belief)) for b in story.beliefs]


def _key(actor: str, belief: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", f"{actor} {belief}".lower()).strip()


def _labels(cells: list[str]) -> Labels:
    values = {
        dimension: _canonical(dimension, cell)
        for dimension, cell in zip(DIMENSIONS, cells, strict=True)
    }
    return Labels.model_validate(values)


def _canonical(dimension: Dimension, given: str) -> str:
    """``given`` as the closed set spells it, ignoring case, spacing and markdown."""
    loose = re.sub(r"[\s*`]+", "", given).lower()
    for value in VALUES[dimension]:
        if re.sub(r"\s+", "", value).lower() == loose:
            return value
    return given


# --- Arms B and C: read the story into events first -----------------------------------


async def _read(
    story: Story, model: Model, usage: RunUsage, settings: ModelSettings | None
) -> Reading:
    agent = Agent(
        model, instructions=EVENTS_INSTRUCTIONS, output_type=Reading, model_settings=settings
    )
    return (await agent.run(events_input(story), usage=usage)).output


async def label_b(
    story: Story, model: Model, usage: RunUsage, settings: ModelSettings | None = None
) -> list[Labels | None]:
    """Read, link, and derive the structural labels through anagrapheus (see :mod:`.fold`)."""
    reading = await _read(story, model, usage, settings)
    agent = Agent(model, instructions=LINK_INSTRUCTIONS, output_type=Links, model_settings=settings)
    prompt = link_input(story, reading.model_dump_json(indent=1))
    links = (await agent.run(prompt, usage=usage)).output
    return list(derive(story, reading, links))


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


async def label_c(
    story: Story, model: Model, usage: RunUsage, settings: ModelSettings | None = None
) -> list[Labels | None]:
    """The control: read the story into events, then label every dimension itself."""
    reading = await _read(story, model, usage, settings)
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
