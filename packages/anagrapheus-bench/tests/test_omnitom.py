"""OmniToM, offline: the split, the table parser, arm B's derivation, each arm end to end."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolCallPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from anagrapheus_bench.omnitom.arms import parse_table
from anagrapheus_bench.omnitom.data import DIMENSIONS, GoldBelief, Labels, Story, split
from anagrapheus_bench.omnitom.fold import (
    Event,
    HybridLink,
    HybridLinks,
    Link,
    Links,
    Reading,
    derive,
    derive_hybrid,
)
from anagrapheus_bench.omnitom.run import OmniConfig, load_results, replay_run, run
from anagrapheus_bench.omnitom.score import score_story, summarize

if TYPE_CHECKING:
    from pathlib import Path

    from pydantic_ai.models import Model


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def labels(**fields: str) -> Labels:
    base = {
        "order": "1",
        "truth_status": "True",
        "knowledge_access": "Public",
        "representation": "Implicit",
        "content_type": "Location",
        "mental_source": "Perception",
        "context": "Neutral",
    }
    return Labels.model_validate({**base, **fields})


WORLD = {"order": "0", "mental_source": "Narration", "representation": "Explicit"}

#: A false-belief story, cut to the beliefs that matter, with the release's labels.
STORY = Story(
    story_id=7,
    story_category="False Belief Task",
    story=(
        "Ann and Bob see a ball in the box. Bob leaves the room. Ann moves the ball to the basket."
    ),
    beliefs=[
        GoldBelief(
            actor="world",
            belief="The ball is in the box",
            labels=labels(**WORLD, context="Temporal"),
        ),
        GoldBelief(
            actor="world",
            belief="Bob leaves the room",
            labels=labels(**WORLD, content_type="Action/Event"),
        ),
        GoldBelief(
            actor="world",
            belief="The ball is in the basket",
            labels=labels(**WORLD, knowledge_access="Private"),
        ),
        GoldBelief(
            actor="Ann",
            belief="The ball is in the box",
            labels=labels(context="Temporal"),
        ),
        GoldBelief(
            actor="Ann",
            belief="The ball is in the basket",
            labels=labels(knowledge_access="Private"),
        ),
        GoldBelief(
            actor="Bob",
            belief="The ball is in the box",
            labels=labels(
                truth_status="False",
                knowledge_access="Private",
                mental_source="Memory",
                context="Temporal",
            ),
        ),
        GoldBelief(
            actor="Ann",
            belief="Bob thinks the ball is in the box",
            labels=labels(
                order="2",
                knowledge_access="Private",
                content_type="Epistemic",
                mental_source="Inference",
            ),
        ),
    ],
)

READING = Reading(
    actors=["Ann", "Bob"],
    present_at_end=["Ann"],
    events=[
        Event(number=1, what="The ball is in the box", kind="state", perceived_by=["Ann", "Bob"]),
        Event(number=2, what="Bob leaves", kind="action", perceived_by=["Ann", "Bob"]),
        Event(
            number=3, what="Ann moves the ball to the basket", kind="action", perceived_by=["Ann"]
        ),
    ],
)


def link(
    index: int, holders: list[str], world_row: int | None, sources: list[int], **rest: Any
) -> Link:  # noqa: ANN401
    gold = STORY.beliefs[index].labels
    return Link.model_validate(
        {
            "index": index,
            "holders": holders,
            "world_row": world_row,
            "sources": sources,
            "representation": gold.representation,
            "content_type": gold.content_type,
            **rest,
        }
    )


LINKS = Links(
    beliefs=[
        link(0, [], None, [1]),
        link(1, [], None, [2]),
        link(2, [], None, [3], supersedes=0),
        link(3, ["Ann"], 0, [1], current=False),
        link(4, ["Ann"], 2, [3]),
        link(5, ["Bob"], 0, [1]),
        link(6, ["Ann", "Bob"], 0, [1]),
    ]
)


def test_split_is_stratified_fixed_and_disjoint() -> None:
    stories = [
        STORY.model_copy(update={"story_id": i, "story_category": f"c{i % 3}"}) for i in range(30)
    ]
    dev, test = split(stories, dev_per_category=2, seed="s")
    assert len(dev) == 6 and len(test) == 24
    assert {s.story_id for s in dev}.isdisjoint({s.story_id for s in test})
    assert sorted(s.story_category for s in dev) == ["c0", "c0", "c1", "c1", "c2", "c2"]
    assert split(stories, dev_per_category=2, seed="s") == (dev, test)
    assert split(stories, dev_per_category=2, seed="t")[0] != dev


def test_derivation_reads_structure_off_the_store() -> None:
    derived = derive(STORY, READING, LINKS)
    score = score_story(STORY, derived)
    for dimension in ("order", "truth_status", "mental_source", "context", "knowledge_access"):
        assert score.by_dimension[dimension] == 1.0, (dimension, derived)


def test_an_unlinked_belief_still_gets_labels() -> None:
    derived = derive(STORY, READING, Links(beliefs=LINKS.beliefs[:3]))
    assert all(label is not None for label in derived)
    assert derived[6].order == "1"  # the fallback: wrong for this belief, but scored


def table(rows: list[tuple[str, str, Labels]]) -> str:
    head = "| Actor | Belief | " + " | ".join(DIMENSIONS) + " |\n|" + "---|" * 9
    lines = [
        f"| {actor} | {belief} | " + " | ".join(lab.get(d) for d in DIMENSIONS) + " |"
        for actor, belief, lab in rows
    ]
    return head + "\n" + "\n".join(lines)


def test_parse_table_by_position_and_by_text() -> None:
    gold = [(b.actor, b.belief, b.labels) for b in STORY.beliefs]
    assert parse_table("Here you go:\n" + table(gold), STORY) == [b.labels for b in STORY.beliefs]

    # A row missing: matched by text, the missing belief unlabelled.
    parsed = parse_table(table(gold[:2] + gold[3:]), STORY)
    assert parsed[2] is None
    assert parsed[3] == STORY.beliefs[3].labels


def test_parse_table_canonicalizes_spelling() -> None:
    reply = table([(b.actor, b.belief, b.labels) for b in STORY.beliefs]).replace(
        "| Location |", "| **location** |"
    )
    reply = reply.replace("Private", "private")
    assert parse_table(reply, STORY) == [b.labels for b in STORY.beliefs]


# --- End to end, with a scripted model -----------------------------------------------


def _output(info: AgentInfo, payload: dict[str, Any]) -> ModelResponse:
    tool = info.output_tools[0].name
    return ModelResponse(parts=[ToolCallPart(tool, json.dumps(payload))])


def scripted(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    """Arm A gets a table; B and C get the reading, then links or labels."""
    instructions = "".join(
        part.content
        for message in messages
        for part in getattr(message, "parts", [])
        if getattr(part, "part_kind", "") == "system-prompt"
    ) + str(getattr(messages[0], "instructions", "") or "")
    if not info.output_tools:
        return ModelResponse(
            parts=[TextPart(table([(b.actor, b.belief, b.labels) for b in STORY.beliefs]))]
        )
    if "read a short story into the events" in instructions:
        return _output(info, READING.model_dump())
    if "your own judgement of four labels" in instructions:
        judged = [
            {
                **link.model_dump(),
                **STORY.beliefs[link.index].labels.model_dump(
                    include={"truth_status", "knowledge_access", "mental_source", "context"}
                ),
            }
            for link in LINKS.beliefs
        ]
        return _output(info, {"beliefs": judged})
    if "Do not judge whether beliefs are true" in instructions:
        return _output(info, LINKS.model_dump())
    return _output(
        info,
        {"beliefs": [{"index": i, **b.labels.model_dump()} for i, b in enumerate(STORY.beliefs)]},
    )


def models(name: str) -> Model:
    return FunctionModel(scripted)


def config(arm: str) -> OmniConfig:
    return OmniConfig.new(arm=arm, model="scripted", split="dev", dev_per_category=1, prices={})


@pytest.mark.anyio
@pytest.mark.parametrize("arm", ["A", "B", "C", "H"])
async def test_each_arm_records_scores_and_replays(arm: str, tmp_path: Path) -> None:
    out = tmp_path / arm
    cfg = config(arm)
    out.mkdir()
    (out / "config.json").write_text(cfg.model_dump_json())

    results = await run(cfg, [STORY], out, models=models)

    assert [r.story_id for r in results] == [7]
    table_ = summarize([r.score for r in results])
    assert table_["order"] == 100.0 and table_["truth_status"] == 100.0
    assert await run(cfg, [STORY], out, models=models) == []
    assert load_results(out) == results
    assert await replay_run([STORY], out, models=models) == (1, [])


def test_a_reworded_belief_is_unpaired_as_in_the_authors_scoring() -> None:
    rows = [(b.actor, b.belief, b.labels) for b in STORY.beliefs]
    rows[1] = (rows[1][0], "Bob walks out of the room", rows[1][2])
    parsed = parse_table(table(rows), STORY)
    assert parsed[1] is None
    assert parsed[0] == STORY.beliefs[0].labels


@pytest.mark.anyio
async def test_a_rate_limited_story_is_tried_again(tmp_path: Path) -> None:
    from pydantic_ai.exceptions import ModelHTTPError

    attempts = {"n": 0}

    def limited(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise ModelHTTPError(status_code=429, model_name="limited", body="slow down")
        return scripted(messages, info)

    out = tmp_path / "A"
    cfg = config("A")
    out.mkdir()
    (out / "config.json").write_text(cfg.model_dump_json())
    results = await run(
        cfg, [STORY], out, models=lambda name: FunctionModel(limited), retry_seconds=0
    )
    assert [r.story_id for r in results] == [7]
    assert attempts["n"] == 2
    # Replayed under the same model, whose name is part of every pin key.
    assert await replay_run([STORY], out, models=lambda name: FunctionModel(limited)) == (1, [])


def test_bad_row_links_are_ignored_not_fatal() -> None:
    bad = Links(
        beliefs=[
            link(0, [], None, [1], supersedes=2),  # a cycle with row 2
            link(1, [], None, [2]),
            link(2, [], None, [3], supersedes=0),
            link(3, ["Ann"], 5, [1], current=False),  # row 5 is not a world row
            link(4, ["Ann"], 2, [3]),
            link(5, ["Bob"], 0, [1]),
            link(6, ["Ann", "Bob"], 99, [1]),  # no such row
        ]
    )
    derived = derive(STORY, READING, bad)
    assert derived[3].truth_status == "Unknown"
    assert derived[6].truth_status == "Unknown"
    assert derived[4].truth_status in ("True", "False")


def test_the_hybrid_takes_structure_from_the_store_and_the_rest_from_the_model() -> None:
    # The model's own labels here are all wrong, so every model-decided label shows.
    wrong = {
        "truth_status": "Unknown",
        "knowledge_access": "Shared",
        "mental_source": "Imagination",
        "context": "Counterfactual",
    }
    links = HybridLinks(
        beliefs=[
            HybridLink.model_validate({**link.model_dump(), **wrong}) for link in LINKS.beliefs
        ]
    )
    labels, deciders = derive_hybrid(STORY, READING, links)
    store = derive(STORY, READING, LINKS)
    for i in range(len(STORY.beliefs)):
        assert labels[i].order == store[i].order
        assert labels[i].mental_source == "Imagination"
        assert labels[i].context == "Counterfactual"
    # World facts: truth from the store, access from the model.
    assert (labels[0].truth_status, labels[0].knowledge_access) == ("True", "Shared")
    assert deciders[0]["knowledge_access"] == "model"
    # A linked character belief: both from the store.
    assert (labels[5].truth_status, labels[5].knowledge_access) == ("False", "Private")
    assert deciders[5] == {
        "order": "store",
        "truth_status": "store",
        "knowledge_access": "store",
        "representation": "model",
        "content_type": "model",
        "mental_source": "model",
        "context": "model",
    }


def test_an_unlinked_belief_takes_the_models_truth() -> None:
    unlinked = [
        HybridLink.model_validate(
            {
                **link.model_dump(),
                "world_row": None if link.index == 4 else link.world_row,
                "truth_status": "True",
                "knowledge_access": "Public",
                "mental_source": "Perception",
                "context": "Neutral",
            }
        )
        for link in LINKS.beliefs
    ]
    labels, deciders = derive_hybrid(STORY, READING, HybridLinks(beliefs=unlinked))
    assert labels[4].truth_status == "True" and deciders[4]["truth_status"] == "model"
    assert deciders[4]["knowledge_access"] == "store"
