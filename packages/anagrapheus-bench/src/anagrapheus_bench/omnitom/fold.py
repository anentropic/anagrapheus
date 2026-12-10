"""
Arm B's derivation: a story's events and linked beliefs, folded through anagrapheus.

Everything the model said is first written to an anagrapheus timeline as events: one
:class:`Happened` per story event, then a belief event per belief, its ``causation_id``
the last source event, so each belief's provenance is in the log. A
:class:`~anagrapheus.beliefs.BeliefFold` folds the beliefs into doxastica, one scope per
holder chain (``world``, ``Ann``, ``Ann>Bob``), and the structural labels are read off
the store and the log:

- **order**: the depth of the holder chain.
- **truth status**: the belief against its *reference scope*: ``world`` for a first-order
  belief, the inner holder's scope for a nested one (``Ann>Bob`` against ``Bob``), with
  :func:`~anagrapheus.beliefs.divergence` doing the comparing. Agreement is True; a
  difference is False unless the holder holds it as a recollection, which is accurate
  recall and True; a topic the reference never settles is Unknown.
- **context**: Temporal when the belief is a recollection, or when its topic was later
  revised in the reference scope; otherwise the model's frame (Deceptive,
  Counterfactual), else Neutral.
- **knowledge access**: from who perceived the belief's source events: everyone in the
  story is Public, more than one is Shared, one is Private. A nested belief, and a false
  one, is Private.
- **mental source**: Narration for ``world``; for a holder, Testimony if a source is
  speech addressed to them, Memory if they perceived it but had left by the end or it is
  backstory, Perception if they perceived it, otherwise Inference.

Representation and content type are about the proposition's wording and meaning, not
its structure, and come from the model.

These rules encode the paper's label definitions (appendix D.3), and are tuned on the
development split only.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Final, Literal

from doxastica import BeliefFilter, InMemoryBackend, MemoryCore
from pydantic import BaseModel, Field

from anagrapheus import register_builtin_events
from anagrapheus.beliefs import (
    BeliefEvents,
    BeliefFold,
    Predicate,
    PredicateKind,
    PredicateRegistry,
    SQLiteBeliefIndexStore,
    divergence,
)
from anagrapheus.timeline import (
    DomainEvent,
    EventReader,
    EventTypeRegistry,
    Projector,
    SQLiteEventStore,
    UpcastRegistry,
)
from anagrapheus_bench.omnitom.data import Labels

if TYPE_CHECKING:
    from anagrapheus_bench.omnitom.data import Story

__all__ = [
    "Event",
    "Happened",
    "Link",
    "Links",
    "Reading",
    "derive",
    "omnitom_types",
]

WORLD: Final = "world"
_NAMESPACE: Final = "omnitom"


# --- What the model returns ----------------------------------------------------------


class Event(BaseModel, frozen=True):
    """One narrated event, and who perceived it."""

    number: int = Field(description="1, 2, 3... in story order")
    what: str
    kind: Literal["action", "speech", "state", "mental"]
    perceived_by: list[str] = Field(description="actors who see or hear it as it happens")
    speaker: str | None = None
    addressees: list[str] = Field(default_factory=list[str])
    backstory: bool = False


class Reading(BaseModel, frozen=True):
    """A story read into events (the first call, arms B and C)."""

    actors: list[str]
    events: list[Event]
    present_at_end: list[str]


class Link(BaseModel, frozen=True):
    """One belief tied to its holders, its claim and its source events (arm B)."""

    index: int = Field(description="the belief's number in the table")
    holders: list[str]
    topic: str
    value: str
    sources: list[int] = Field(default_factory=list[int])
    current: bool = True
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
    frame: Literal["deceptive", "counterfactual", "none"] = "none"


class Links(BaseModel, frozen=True):
    """Every belief of a story, linked (the second call, arm B)."""

    beliefs: list[Link]


# --- The log ---------------------------------------------------------------------------


class Happened(DomainEvent, frozen=True):
    """A story event, as the model read it."""

    number: int
    what: str
    kind: str
    perceived_by: list[str]
    speaker: str | None = None
    addressees: list[str] = Field(default_factory=list[str])
    backstory: bool = False


def omnitom_types() -> EventTypeRegistry:
    """The event types a story's log holds."""
    types = EventTypeRegistry()
    register_builtin_events(types)
    types.event(_NAMESPACE, "Happened")(Happened)
    return types


#: One functional predicate: ``claim(topic)`` holds the topic's answer. Functional, so a
#: holder revising a topic (the ball moved) supersedes what they held before.
_PREDICATES: Final = PredicateRegistry(
    [Predicate("claim", 1, PredicateKind.FUNCTIONAL)], namespace=_NAMESPACE
)


def _norm(name: str) -> str:
    return " ".join(name.lower().split())


def _holders(link: Link) -> list[str]:
    """The link's holder chain, normalized, with any stray ``world`` dropped."""
    return [_norm(h) for h in link.holders if _norm(h) not in ("", WORLD)]


def _scope(holders: list[str]) -> str:
    return ">".join(holders) if holders else WORLD


# --- The derivation --------------------------------------------------------------------


def derive(story: Story, reading: Reading, links: Links) -> list[Labels]:
    """
    Labels for ``story``'s beliefs, in order, from the model's reading and links.

    A belief the model left unlinked gets the fallback labels of :func:`_fallback`, so
    every belief is scored.
    """
    types = omnitom_types()
    store = SQLiteEventStore(":memory:")
    try:
        fold = BeliefFold(
            MemoryCore(InMemoryBackend()),
            _PREDICATES,
            SQLiteBeliefIndexStore(store.connection),
            types,
            durable=False,
        )
        projector = Projector(store, EventReader(store, UpcastRegistry(), types), [fold])
        writer = BeliefEvents(types, _PREDICATES)
        events = {event.number: event for event in reading.events}

        # The events first, then the beliefs in story order of their last source, world
        # first, so a revision lands after what it revises.
        event_ids: dict[int, uuid.UUID] = {}
        for event in sorted(reading.events, key=lambda e: e.number):
            pending = types.pending(
                Happened(
                    number=event.number,
                    what=event.what,
                    kind=event.kind,
                    perceived_by=event.perceived_by,
                    speaker=event.speaker,
                    addressees=event.addressees,
                    backstory=event.backstory,
                )
            )
            store.append([pending])
            event_ids[event.number] = pending.envelope.event_id

        topics: dict[str, uuid.UUID] = {}
        linked = {
            link.index: link for link in links.beliefs if 0 <= link.index < len(story.beliefs)
        }
        ordered = sorted(
            linked.values(),
            key=lambda link: (len(_holders(link)) > 0, _when(link, events), link.index),
        )
        for link in ordered:
            topic = topics.setdefault(_norm(link.topic), uuid.uuid7())
            last = max((n for n in link.sources if n in event_ids), default=None)
            store.append(
                [
                    writer.revise(
                        _scope(_holders(link)),
                        "claim",
                        (topic,),
                        _norm(link.value),
                        causation_id=event_ids[last] if last is not None else None,
                    )
                ]
            )
        projector.catch_up()

        everyone = {_norm(actor) for actor in reading.actors}
        present = {_norm(actor) for actor in reading.present_at_end}
        labels: list[Labels] = []
        for index, belief in enumerate(story.beliefs):
            link = linked.get(index)
            if link is None:
                labels.append(_fallback(belief.actor))
                continue
            labels.append(_labels(link, fold, topics, events, everyone=everyone, present=present))
        return labels
    finally:
        store.close()


def _when(link: Link, events: dict[int, Event]) -> int:
    known = [n for n in link.sources if n in events]
    return max(known, default=0)


def _labels(
    link: Link,
    fold: BeliefFold,
    topics: dict[str, uuid.UUID],
    events: dict[int, Event],
    *,
    everyone: set[str],
    present: set[str],
) -> Labels:
    holders = _holders(link)
    order = min(len(holders), 3)
    sources = [events[n] for n in link.sources if n in events]
    truth, outdated = _truth(link, fold, topics)
    context = (
        "Temporal"
        if not link.current or outdated
        else {"deceptive": "Deceptive", "counterfactual": "Counterfactual"}.get(
            link.frame, "Neutral"
        )
    )
    return Labels(
        order=str(order),
        truth_status=truth,
        # A false belief is no longer common ground, whoever saw what it came from: the
        # paper's "held internally without evidence others know it".
        knowledge_access="Private" if truth == "False" else _access(holders, sources, everyone),
        representation=link.representation,
        content_type=link.content_type,
        mental_source=_source(holders, sources, present),
        context=context,
    )


def _truth(link: Link, fold: BeliefFold, topics: dict[str, uuid.UUID]) -> tuple[str, bool]:
    """
    Truth status, by divergence from the reference scope, and whether the belief is outdated.

    *Outdated* means the reference once held this value and has since revised it away:
    the cabbage was in the handbag, and now is not. The world's own facts are True by
    definition, since the narration is the ground truth, and outdated in the same sense.
    """
    holders = _holders(link)
    scope, reference = _scope(holders), _scope(holders[1:])
    belief_id = _PREDICATES.belief_id("claim", topics[_norm(link.topic)])
    value = _norm(link.value)
    history = [
        state.value
        for state in fold.store.get_revision_chain(belief_id)
        if state.scope_id == reference
    ]
    known = {s.belief_id: s.value for s in fold.store.query_scope(reference, BeliefFilter())}
    outdated = belief_id in known and known[belief_id] != value and value in history
    if not holders:
        return "True", outdated
    held = {s.belief_id for s in fold.store.query_scope(scope, BeliefFilter())}
    if belief_id not in held or belief_id not in known:
        return "Unknown", False
    if not link.current:
        # A recollection: accurate if the reference ever held it.
        return ("True" if value in history else "False"), True
    disagrees = any(d.belief_id == belief_id for d in divergence(fold.store, scope, reference))
    return ("False" if disagrees else "True"), outdated


def _access(holders: list[str], sources: list[Event], everyone: set[str]) -> str:
    if len(holders) >= 2:
        return "Private"
    perceivers = {_norm(actor) for event in sources for actor in event.perceived_by}
    if not perceivers:
        return "Private"
    if everyone and everyone <= perceivers:
        return "Public"
    return "Shared" if len(perceivers) > 1 else "Private"


def _source(holders: list[str], sources: list[Event], present: set[str]) -> str:
    if not holders:
        return "Narration"
    holder = holders[-1]
    if len(holders) >= 2:
        told = any(
            event.kind == "speech" and holder in _names(event.addressees) for event in sources
        )
        return "Testimony" if told else "Inference"
    if any(event.kind == "speech" and holder in _names(event.addressees) for event in sources):
        return "Testimony"
    seen = [event for event in sources if holder in _names(event.perceived_by)]
    if seen:
        if any(event.backstory for event in seen) or (present and holder not in present):
            return "Memory"
        return "Perception"
    return "Inference" if sources or holders else "Unknown"


def _names(names: list[str]) -> set[str]:
    return {_norm(name) for name in names}


def _fallback(actor: str) -> Labels:
    """The labels a belief the model did not link gets: the commonest for its holder."""
    world = _norm(actor) == WORLD
    return Labels(
        order="0" if world else "1",
        truth_status="True",
        knowledge_access="Public" if world else "Private",
        representation="Explicit" if world else "Implicit",
        content_type="Action/Event",
        mental_source="Narration" if world else "Inference",
        context="Neutral",
    )
