"""L0 beliefs: extraction into events, pinned and replayable, and reading the chains back."""

from __future__ import annotations

import json
from datetime import datetime
from typing import TYPE_CHECKING

import pytest
from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RunUsage

from anagrapheus import register_builtin_events
from anagrapheus.provider import PinnedModel
from anagrapheus.timeline import (
    EventReader,
    EventTypeRegistry,
    PinLedger,
    Projector,
    ReplayPins,
    SQLiteEventStore,
    UpcastRegistry,
)
from anagrapheus_memory import MessageIndex, SessionStarted, TurnObserved, register_memory_events
from anagrapheus_memory.beliefs import Extractor, read_beliefs

if TYPE_CHECKING:
    from pathlib import Path

    from anagrapheus.timeline import PendingEvent

#: Session 1 is seqs 1-3, session 2 is seqs 4-6. User messages: 2, 5, 6.
SESSIONS = [
    (
        datetime(2024, 3, 1),
        [
            ("user", "The language detection module is due 2024-03-15. I've finished the API."),
            ("assistant", "Noted."),
        ],
    ),
    (
        datetime(2024, 3, 10),
        [
            ("user", "I moved the deadline of the language detection module to 2024-03-18."),
            ("user", "Actually I never finished the API."),
        ],
    ),
]

#: What the fake extractor says about each user message, by seq.
FACTS: dict[int, list[dict[str, object]]] = {
    2: [
        {
            "kind": "attr",
            "seq": 2,
            "subject": "language detection module",
            "attribute": "deadline",
            "value": "2024-03-15",
        },
        {"kind": "did", "seq": 2, "activity": "finish the API", "done": True},
        # Cites a message from another chunk: refused.
        {"kind": "did", "seq": 5, "activity": "anything", "done": True},
    ],
    5: [
        {
            "kind": "attr",
            "seq": 5,
            # Same name, other case: the same entity.
            "subject": "Language Detection Module",
            "attribute": "Deadline",
            "value": "2024-03-18",
            "update": True,
        }
    ],
    6: [
        {"kind": "did", "seq": 6, "activity": "finish the API", "done": False},
        # A new entity in the last chunk: its pin must be committed too.
        {"kind": "did", "seq": 6, "activity": "write the docs", "done": False},
    ],
}

prompts: list[str] = []
#: Off for a replay: the model must not be reached.
reachable = [True]


def extractor_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    assert reachable[0], "replay reached the model"
    request = messages[-1]
    assert isinstance(request, ModelRequest)
    prompt = str(request.parts[-1].content)  # pyright: ignore[reportAttributeAccessIssue,reportUnknownMemberType,reportUnknownArgumentType]
    prompts.append(prompt)
    facts = [f for seq, found in FACTS.items() if f"[seq {seq}]" in prompt for f in found]
    output = {
        "attrs": [_without_kind(f) for f in facts if f["kind"] == "attr"],
        "dids": [_without_kind(f) for f in facts if f["kind"] == "did"],
    }
    return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, json.dumps(output))])


def _without_kind(fact: dict[str, object]) -> dict[str, object]:
    return {k: v for k, v in fact.items() if k != "kind"}


def build_types() -> EventTypeRegistry:
    types = EventTypeRegistry()
    register_builtin_events(types)
    register_memory_events(types)
    return types


def conversation(path: Path, types: EventTypeRegistry) -> SQLiteEventStore:
    store = SQLiteEventStore(path)
    for number, (date, turns) in enumerate(SESSIONS, start=1):
        session = f"s{number}"
        events: list[PendingEvent] = [
            types.pending(SessionStarted(session_id=session, started_at=date))
        ]
        events += [
            types.pending(TurnObserved(session_id=session, turn=i, role=role, content=text))  # pyright: ignore[reportArgumentType]
            for i, (role, text) in enumerate(turns)
        ]
        store.append(events)
    index = MessageIndex(store.connection, types)
    Projector(store, EventReader(store, UpcastRegistry(), types), [index]).catch_up()
    return store


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_extract_then_read_chains(tmp_path: Path) -> None:
    types = build_types()
    store = conversation(tmp_path / "c.db", types)
    ledger = PinLedger(store, types)
    prompts.clear()
    extractor = Extractor(
        model=PinnedModel(FunctionModel(extractor_fn), ledger),
        resolver=ledger,
        types=types,
        after_chunk=ledger.commit,
    )
    stats = await extractor.extract(store, RunUsage())

    # One chunk per session, user messages only.
    assert stats.chunks == 2
    assert stats.messages == 3
    assert stats.facts == 5
    assert stats.dropped == 1
    assert stats.entities == 4  # the module, deadline, finishing the API, the docs
    assert "Noted." not in "".join(prompts)
    assert "Session date: 2024-03-10" in prompts[1]
    # The second chunk is shown the names the first made.
    assert "- language detection module: deadline" in prompts[1]
    assert "- finish the API" in prompts[1]

    beliefs = {(b.predicate, b.names): b for b in read_beliefs(store, types)}
    deadline = beliefs["attr", ("language detection module", "deadline")]
    assert [(s.value, s.seq, s.update) for s in deadline.chain] == [
        ("2024-03-15", 2, False),
        ("2024-03-18", 5, True),
    ]
    assert deadline.current.value == "2024-03-18"
    assert not deadline.contradicted
    api = beliefs["did", ("finish the API",)]
    assert [s.value for s in api.chain] == [True, False]
    assert api.contradicted
    assert len(beliefs) == 3

    # Each belief is caused by the turn it was read from.
    reader = EventReader(store, UpcastRegistry(), types)
    by_id = {stored.envelope.event_id: stored.seq for stored, _ in reader.read()}
    causes = [
        by_id[stored.envelope.causation_id]
        for stored, _ in reader.read()
        if stored.envelope.type == "BeliefRevised" and stored.envelope.causation_id is not None
    ]
    assert causes == [2, 2, 5, 6, 6]
    store.close()


@pytest.mark.anyio
async def test_extraction_replays_from_its_pins(tmp_path: Path) -> None:
    types = build_types()
    live = conversation(tmp_path / "live.db", types)
    ledger = PinLedger(live, types)
    await Extractor(
        model=PinnedModel(FunctionModel(extractor_fn), ledger),
        resolver=ledger,
        types=types,
        after_chunk=ledger.commit,
    ).extract(live, RunUsage())
    recorded = list(live.read())

    again = conversation(tmp_path / "again.db", types)
    pins = ReplayPins.from_events(recorded, types, on_miss="strict")
    reachable[0] = False
    try:
        # The same model (the pin key names it), never reached.
        await Extractor(
            model=PinnedModel(FunctionModel(extractor_fn), pins), resolver=pins, types=types
        ).extract(again, RunUsage())
    finally:
        reachable[0] = True

    def shape(store: SQLiteEventStore) -> list[tuple[str, str]]:
        return [
            (b.predicate, f"{b.names}={[s.value for s in b.chain]}")
            for b in read_beliefs(store, types)
        ]

    assert shape(again) == shape(live)
    # Pinned entity ids: the same entities in both logs.
    established = [e.payload["entity_id"] for e in recorded if e.envelope.type == "Established"]
    replayed = [e.payload["entity_id"] for e in again.read() if e.envelope.type == "Established"]
    assert replayed == established
    live.close()
    again.close()


@pytest.mark.anyio
async def test_belief_tools_search_and_quote(tmp_path: Path) -> None:
    from pydantic_ai import ModelRetry

    from anagrapheus_memory import BeliefTools

    types = build_types()
    store = conversation(tmp_path / "c.db", types)
    ledger = PinLedger(store, types)
    await Extractor(
        model=PinnedModel(FunctionModel(extractor_fn), ledger),
        resolver=ledger,
        types=types,
        after_chunk=ledger.commit,
    ).extract(store, RunUsage())
    seen: set[int] = set()
    tools = BeliefTools.over(read_beliefs(store, types), store.connection, seen=seen)

    hits = await tools.search_beliefs("deadline")
    assert [h.names for h in hits] == [["language detection module", "deadline"]]
    values = hits[0].values
    assert [(v.value, v.first_date, v.seqs, v.update) for v in values] == [
        ("2024-03-15", "2024-03-01", [2], False),
        ("2024-03-18", "2024-03-10", [5], True),
    ]
    assert seen == {2, 5}

    api = (await tools.search_beliefs('"finish the API"'))[0]
    assert api.kind == "did"
    assert api.contradicted
    assert [v.value for v in api.values] == [True, False]

    sources = await tools.read_belief(hits[0].belief_id)
    assert [(s.seq, s.session_id, s.session_date) for s in sources.sources] == [
        (2, "s1", "2024-03-01"),
        (5, "s2", "2024-03-10"),
    ]
    assert "2024-03-18" in sources.sources[1].quote

    with pytest.raises(ModelRetry, match="bad search query"):
        await tools.search_beliefs('"unclosed')
    with pytest.raises(ModelRetry, match="no belief 99"):
        await tools.read_belief(99)
    tools.close()
    store.close()


def test_runs_of_one_value_collapse() -> None:
    from anagrapheus_memory import Belief, BeliefTools, Statement
    from anagrapheus_memory.belief_tools import _Message  # pyright: ignore[reportPrivateUsage]

    belief = Belief(
        predicate="attr",
        names=("frontend", "React version"),
        chain=(
            Statement("18.2", 1, update=False),
            Statement("18.2 ", 2, update=False),
            Statement("18.3", 3, update=True),
            Statement("18.2", 4, update=False),
        ),
    )
    messages = {seq: _Message("s1", f"2024-03-0{seq}", f"React {seq}") for seq in (1, 2, 3, 4)}
    tools = BeliefTools([belief], messages)
    hit = tools._hit(1)  # pyright: ignore[reportPrivateUsage]
    # Consecutive restatements collapse; a value that comes back is a new run.
    assert [(v.value, v.times, v.first_date, v.last_date, v.update) for v in hit.values] == [
        ("18.2", 2, "2024-03-01", "2024-03-02", False),
        ("18.3", 1, "2024-03-03", "2024-03-03", True),
        ("18.2", 1, "2024-03-04", "2024-03-04", False),
    ]
    tools.close()
