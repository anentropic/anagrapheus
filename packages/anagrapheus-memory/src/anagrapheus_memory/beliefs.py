"""
L0: beliefs extracted from what the user said, kept as an anagrapheus belief fold.

An extractor reads the user's messages a chunk at a time and states what they assert as
**facts** of two kinds, which are two predicates (_design/08 §16, step 2):

- ``attr(subject, attribute)``: a value of some attribute of some thing, such as the TTL
  of a cache or the deadline of a module. A later value replaces an earlier one; the
  revision chain keeps both.
- ``did(activity)``: whether the user has done something. A past action cannot be
  undone, so a "no" after a "yes" is not an update but a contradiction, and the chain
  shows both.

Each fact becomes a ``BeliefRevised`` in the ``user`` scope, caused by the
``TurnObserved`` it was read from, its value carrying that turn's ``seq`` and whether the
user marked it as a change. Subjects, attributes and activities are identity entities,
established through the extractor's resolver so a replayed extraction mints the same
ids. Nothing is written but events: :func:`read_beliefs` folds them back through
:class:`~anagrapheus.beliefs.BeliefFold` into doxastica and reads the chains out.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from doxastica import InMemoryBackend, MemoryCore
from pydantic import BaseModel, Field
from pydantic_ai import Agent

from anagrapheus.beliefs import (
    BeliefEvents,
    BeliefFold,
    Predicate,
    PredicateKind,
    PredicateRegistry,
    SQLiteBeliefIndexStore,
)
from anagrapheus.identity import Established, establish, normalize_surface_form
from anagrapheus.timeline import EventReader, Projector, UpcastRegistry
from anagrapheus_memory.events import NAMESPACE, TurnObserved

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence
    from uuid import UUID

    from pydantic_ai.models import Model
    from pydantic_ai.settings import ModelSettings
    from pydantic_ai.usage import RunUsage

    from anagrapheus.timeline import (
        EventTypeRegistry,
        PendingEvent,
        PinResolver,
        SQLiteEventStore,
    )

__all__ = [
    "EXTRACTOR_INSTRUCTIONS",
    "INSTRUCTIONS",
    "PREDICATES",
    "SCOPE",
    "AttrFact",
    "Belief",
    "DidFact",
    "Extraction",
    "ExtractionStats",
    "Extractor",
    "Statement",
    "predicates",
    "read_beliefs",
]

#: The scope every extracted belief is held in: what the user has said.
SCOPE = "user"

PREDICATES = (
    Predicate("attr", 2, PredicateKind.FUNCTIONAL),
    Predicate("did", 1, PredicateKind.FUNCTIONAL),
)

type Kind = Literal["subject", "attribute", "activity"]


def predicates() -> PredicateRegistry:
    """The registry every extracted belief is minted through."""
    return PredicateRegistry(PREDICATES, namespace=NAMESPACE)


# v1's examples (a cache TTL, a module deadline) came from the first BEAM conversation's
# own questions, which flatters that conversation; v2's examples are not from BEAM.
_V1 = """\
You read messages a user wrote to an AI assistant and record the facts they state about \
their own work, plans and life, so the facts can be looked up later. You see only the \
user's messages, each with its seq number, and the date of the session they are from.

Record two kinds of fact:

1. attr: a specific value of an attribute of a specific thing. Values are things like \
numbers, durations, dates, deadlines, versions, names, settings, scores, counts and \
places. Examples: subject "Redis cache for recent translations", attribute "TTL", value \
"15 minutes"; subject "language detection module", attribute "deadline", value \
"2024-03-15"; subject "Sprint 2", attribute "start date", value "2024-03-20".
   - Write dates as YYYY-MM-DD. Resolve relative dates ("next Friday", "in two weeks") \
from the session date; if a date cannot be resolved, write it as the user did.
   - Set update to true only when the user says the value changed: "extended the TTL to \
20 minutes", "moved the deadline to", "now", "instead of", "switched to".
2. did: whether the user says they have or have not done something. Examples: "I've \
completed the translation microservice" (activity "complete the translation \
microservice", done true); "I've never fixed a movement sync bug" (activity "fix a \
player movement synchronization bug", done false).

Rules:
- Record what the user asserts about themselves, their projects and their life. Skip \
questions, hypotheticals, wishes, requests, and code unless the user states a value of \
their own setup in it.
- Name subjects specifically enough to stand alone: "translation microservice", not \
"service"; "Sprint 2", not "the sprint". Keep attribute names short and generic: \
"deadline", "TTL", "average latency", "accuracy", "start date".
- Reuse the exact names from the list of names already in use whenever you mean the \
same thing. Make a new name only for something new.
- Cite the seq of the message each fact comes from.
- Record each fact once per message. A message may hold several facts, or none.\
"""

_V2 = """\
You read messages a user wrote to an AI assistant and record the facts they state about \
their own work, plans and life, so the facts can be looked up later. You see only the \
user's messages, each with its seq number, and the date of the session they are from.

Record two kinds of fact:

1. attr: a specific value of an attribute of a specific thing. Values are things like \
numbers, durations, dates, times, versions, names, settings, scores, counts and places. \
Examples: subject "home Wi-Fi router", attribute "firmware version", value "3.2.1"; \
subject "kitchen renovation", attribute "budget", value "12,000 EUR"; subject "annual \
check-up with Dr. Lee", attribute "date", value "2024-06-03 09:30".
   - Write dates as YYYY-MM-DD and times as HH:MM. Resolve relative dates ("next \
Friday", "in two weeks") from the session date; if a date cannot be resolved, write it \
as the user did.
   - Set update to true only when the user says the value changed: "raised the budget \
to", "moved the appointment to", "rescheduled", "now", "instead of", "switched to".
2. did: whether the user says they have or have not done something. Examples: "I've \
finished painting the hallway" (activity "paint the hallway", done true); "I've never \
filed a tax return myself" (activity "file a tax return myself", done false).

Events happen more than once: meetings, appointments, calls, visits, tours, reviews, \
inspections, trips, sessions, releases. Give each occurrence its own subject, named by \
what makes it that one: its purpose, who it is with, what it is part of. "Contract \
review meeting with lawyer Kim" and "closing meeting with lawyer Kim" are two subjects, \
never one "meeting with lawyer Kim". A new date or time for the same occurrence \
(rescheduled, moved) is a value of that occurrence's subject. Another occurrence of the \
same kind of event gets a new subject, even when an existing name looks close: \
"second dental cleaning" or "dental cleaning in May", not the first cleaning again.

Rules:
- Record what the user asserts about themselves, their projects and their life. Skip \
questions, hypotheticals, wishes, requests, and code unless the user states a value of \
their own setup in it.
- Name subjects specifically enough to stand alone: "living room radiator", not \
"radiator"; "Sprint 2", not "the sprint". A subject is a thing or an occurrence; never \
put an attribute in its name. Keep attribute names short and generic: "deadline", \
"date", "start date", "version", "average latency", "accuracy".
- Attach each value to the thing it belongs to. "Reach 95% accuracy by May 10" is the \
date of an accuracy target, not the project's deadline.
- Reuse the exact names from the list of names already in use whenever you mean the \
same thing. Make a new name only for something new.
- Cite the seq of the message each fact comes from.
- Record each fact once per message. A message may hold several facts, or none.\
"""

#: Every version of the extractor's instructions. The instructions are part of every
#: pin key, so an extraction replays only with the version it was made with.
INSTRUCTIONS: dict[str, str] = {"v1": _V1, "v2": _V2}

#: The current version.
EXTRACTOR_INSTRUCTIONS = _V2


class AttrFact(BaseModel):
    """A value of an attribute of a thing."""

    seq: int = Field(description="The seq of the message the fact is from.")
    subject: str
    attribute: str
    value: str
    update: bool = Field(default=False, description="The user said the value changed.")


class DidFact(BaseModel):
    """Whether the user has done something."""

    seq: int = Field(description="The seq of the message the fact is from.")
    activity: str
    done: bool


class Extraction(BaseModel):
    """What the extractor read from one chunk of messages."""

    # Two lists, not one of a tagged union: Anthropic's structured output refuses the
    # ``oneOf`` a union's schema needs.
    attrs: list[AttrFact] = Field(default_factory=list[AttrFact])
    dids: list[DidFact] = Field(default_factory=list[DidFact])

    def facts(self) -> list[AttrFact | DidFact]:
        """Every fact, in message order (stable: attributes first within a message)."""
        return sorted([*self.attrs, *self.dids], key=lambda fact: fact.seq)


@dataclass
class ExtractionStats:
    """What an extraction did."""

    chunks: int = 0
    messages: int = 0
    facts: int = 0
    #: Facts refused: citing a message outside their chunk, or an empty name.
    dropped: int = 0
    entities: int = 0


@dataclass
class _Message:
    seq: int
    session_date: str
    content: str


@dataclass
class _Catalog:
    """The names in use, by kind, and the attributes seen on each subject."""

    ids: dict[tuple[Kind, str], UUID] = field(default_factory=dict[tuple[Kind, str], "UUID"])
    names: dict[tuple[Kind, str], str] = field(default_factory=dict[tuple[Kind, str], str])
    attributes: dict[str, set[str]] = field(default_factory=dict[str, set[str]])

    def render(self) -> str:
        subjects = sorted(name for (kind, _), name in self.names.items() if kind == "subject")
        activities = sorted(name for (kind, _), name in self.names.items() if kind == "activity")
        if not subjects and not activities:
            return "Names already in use: none yet."
        lines = ["Names already in use:", "", "Subjects (with their attributes):"]
        lines += [
            f"- {name}: {', '.join(sorted(self.attributes.get(_key(name), ())))}"
            for name in subjects
        ]
        lines += ["", "Activities:"]
        lines += [f"- {name}" for name in activities]
        return "\n".join(lines)


@dataclass
class Extractor:
    """
    Reads a conversation's user messages into belief events, chunk by chunk.

    ``model`` should already be pinned through ``resolver``; establishing entities is
    pinned through ``resolver`` too. ``after_chunk`` is called once a chunk's model call
    has returned and its entities are minted, before its events are appended: a live run
    commits its pin ledger there, so every pin the chunk drew lands in the log ahead of
    the beliefs it produced.
    """

    model: Model
    resolver: PinResolver
    types: EventTypeRegistry
    instructions: str = EXTRACTOR_INSTRUCTIONS
    #: Roughly how much message text goes to the model per call.
    chunk_chars: int = 12_000
    #: Each message is cut to this length; facts are in the prose, not the long code.
    message_chars: int = 3_000
    after_chunk: Callable[[], object] | None = None
    settings: ModelSettings | None = None

    async def extract(self, store: SQLiteEventStore, usage: RunUsage) -> ExtractionStats:
        """Extract every user message in ``store``'s message index into ``store``."""
        registry = predicates()
        events = BeliefEvents(self.types, registry)
        turns = _turn_event_ids(store, self.types)
        catalog = _Catalog()
        stats = ExtractionStats()
        agent = Agent(
            model=self.model,
            deps_type=type(None),
            output_type=Extraction,
            instructions=self.instructions,
            model_settings=self.settings,
        )
        for chunk in _chunks(_user_messages(store.connection), self.chunk_chars):
            prompt = _prompt(chunk, catalog, self.message_chars)
            result = await agent.run(prompt, usage=usage)
            stats.chunks += 1
            stats.messages += len(chunk)
            allowed = {message.seq for message in chunk}
            batch: list[PendingEvent] = []
            for fact in result.output.facts():
                built = self._build(fact, allowed, turns, catalog, events, stats)
                if built is None:
                    stats.dropped += 1
                    continue
                batch.extend(built)
                stats.facts += 1
            # After _build, which mints the chunk's new entities: their pins too.
            if self.after_chunk is not None:
                self.after_chunk()
            if batch:
                store.append(batch)
        stats.entities = len(catalog.ids)
        return stats

    def _build(
        self,
        fact: AttrFact | DidFact,
        allowed: set[int],
        turns: dict[int, UUID],
        catalog: _Catalog,
        events: BeliefEvents,
        stats: ExtractionStats,
    ) -> list[PendingEvent] | None:
        if fact.seq not in allowed:
            return None
        batch: list[PendingEvent] = []
        if isinstance(fact, AttrFact):
            if not (fact.subject.strip() and fact.attribute.strip() and fact.value.strip()):
                return None
            subject = self._entity("subject", fact.subject, catalog, batch)
            attribute = self._entity("attribute", fact.attribute, catalog, batch)
            catalog.attributes.setdefault(_key(fact.subject), set()).add(
                catalog.names[("attribute", _key(fact.attribute))]
            )
            value: dict[str, object] = {
                "value": fact.value.strip(),
                "seq": fact.seq,
                "update": fact.update,
            }
            batch.append(
                events.revise(
                    SCOPE, "attr", (subject, attribute), value, causation_id=turns[fact.seq]
                )
            )
        else:
            if not fact.activity.strip():
                return None
            activity = self._entity("activity", fact.activity, catalog, batch)
            value = {"value": fact.done, "seq": fact.seq, "update": False}
            batch.append(
                events.revise(SCOPE, "did", (activity,), value, causation_id=turns[fact.seq])
            )
        return batch

    def _entity(self, kind: Kind, name: str, catalog: _Catalog, batch: list[PendingEvent]) -> UUID:
        key = (kind, _key(name))
        found = catalog.ids.get(key)
        if found is not None:
            return found
        entity_id, event = establish(
            self.types,
            name.strip(),
            provenance=kind,
            material={"kind": kind, "name": key[1]},
            resolver=self.resolver,
        )
        batch.append(event)
        catalog.ids[key] = entity_id
        catalog.names[key] = name.strip()
        return entity_id


@dataclass(frozen=True)
class Statement:
    """One statement of a belief: what was said, where, and whether it was a change."""

    value: str | bool
    seq: int
    update: bool


@dataclass(frozen=True)
class Belief:
    """A belief and every statement of it, oldest first."""

    predicate: Literal["attr", "did"]
    #: ``(subject, attribute)`` for ``attr``, ``(activity,)`` for ``did``.
    names: tuple[str, ...]
    chain: tuple[Statement, ...]

    @property
    def current(self) -> Statement:
        """The latest statement."""
        return self.chain[-1]

    @property
    def contradicted(self) -> bool:
        """For ``did``: the user has said both that they did and that they did not."""
        return self.predicate == "did" and len({s.value for s in self.chain}) > 1


def read_beliefs(store: SQLiteEventStore, types: EventTypeRegistry) -> list[Belief]:
    """
    Fold ``store``'s belief events into a fresh doxastica store and read every chain.

    Nothing is written to ``store``: the fold's index and the identity names live in a
    private in-memory database, so a read-only log reads the same.
    """
    scratch = sqlite3.connect(":memory:")
    try:
        index = SQLiteBeliefIndexStore(scratch)
        core = MemoryCore(InMemoryBackend())
        fold = BeliefFold(core, predicates(), index, types, durable=False)
        reader = EventReader(store, UpcastRegistry(), types)
        names: dict[UUID, str] = {}
        for _, decoded in reader.read():
            if isinstance(decoded, Established):
                names[decoded.entity_id] = decoded.first_surface_form
        Projector(store, reader, [fold]).catch_up()
        beliefs: list[Belief] = []
        for predicate in ("attr", "did"):
            for row in index.beliefs_of(predicate):
                chain = tuple(
                    Statement(
                        value=state.value["value"],
                        seq=int(state.value["seq"]),
                        update=bool(state.value["update"]),
                    )
                    for state in core.get_revision_chain(row.belief_id)
                )
                beliefs.append(
                    Belief(
                        predicate=predicate,
                        names=tuple(names[e] for e in row.entity_ids),
                        chain=chain,
                    )
                )
        return beliefs
    finally:
        scratch.close()


def _key(name: str) -> str:
    return " ".join(normalize_surface_form(name).casefold().split())


def _turn_event_ids(store: SQLiteEventStore, types: EventTypeRegistry) -> dict[int, UUID]:
    """The event id of every ``TurnObserved``, by ``seq``."""
    reader = EventReader(store, UpcastRegistry(), types)
    return {
        stored.seq: stored.envelope.event_id
        for stored, decoded in reader.read()
        if isinstance(decoded, TurnObserved)
    }


def _user_messages(conn: sqlite3.Connection) -> list[_Message]:
    rows = conn.execute(
        "SELECT seq, started_at, content FROM memory_messages WHERE role = 'user' ORDER BY seq"
    ).fetchall()
    return [_Message(int(r[0]), str(r[1])[:10], str(r[2])) for r in rows]


def _chunks(messages: Sequence[_Message], size: int) -> Iterable[list[_Message]]:
    """Consecutive messages of one session, about ``size`` characters at a time."""
    chunk: list[_Message] = []
    chars = 0
    for message in messages:
        if chunk and (message.session_date != chunk[0].session_date or chars >= size):
            yield chunk
            chunk, chars = [], 0
        chunk.append(message)
        chars += len(message.content)
    if chunk:
        yield chunk


def _prompt(chunk: Sequence[_Message], catalog: _Catalog, limit: int) -> str:
    def cut(text: str) -> str:
        return text if len(text) <= limit else text[:limit] + " […]"

    messages = "\n\n".join(f"[seq {m.seq}]\n{cut(m.content)}" for m in chunk)
    return (
        f"{catalog.render()}\n\nSession date: {chunk[0].session_date}\n\n"
        f"The user's messages:\n\n{messages}"
    )
