"""
Arm B's derivation: a story's events and linked beliefs, folded through anagrapheus.

**The vocabulary is the story's own world rows.** A belief store compares beliefs by what
they are about, so it is only as good as the identities it is given. Rather than have
the model invent a topic name for every belief (and word the same topic two ways), the
model only points: each character's belief at the ``world`` row it states or contradicts,
each world row at the earlier world row it supersedes. A chain of world rows linked by
supersession is one topic; a row's value is the row itself.

Everything is written to an anagrapheus timeline: one :class:`Happened` per story event,
then a belief event per belief, its ``causation_id`` its last source event. A
:class:`~anagrapheus.beliefs.BeliefFold` folds the beliefs into doxastica, one scope per
holder chain (``world``, ``ann``, ``ann>bob``), and the structural labels are read off
the store and the log:

- **order**: the depth of the holder chain.
- **truth status**: the belief against its *reference scope*: ``world`` for a first-order
  belief, the inner holder's scope for a nested one, with
  :func:`~anagrapheus.beliefs.divergence` finding disagreement. Agreement is True; a
  difference is False unless the holder holds it as a recollection of what the reference
  once held (accurate recall, True); a belief tied to no world row is Unknown.
- **context**: Temporal when the belief is a recollection, or its value was later revised
  away in the reference scope; otherwise the model's frame (Deceptive, Counterfactual),
  else Neutral.
- **knowledge access**: a world fact by who perceived it (everyone Public, several Shared,
  one Private). A character's belief is Public or Shared only if it is a world fact that
  every one of them, or several, also hold in their own scopes (mutually known);
  otherwise, and for a nested or a false belief, Private.
- **mental source**: Narration for ``world``. A character's belief is Testimony if it is
  the world fact a speech addressed to them states; Perception if they perceived its
  events and its content is observable (Memory if they had left by the end, or it is
  backstory); otherwise Inference.

Representation and content type are about the proposition's wording and meaning, not
its structure, and come from the model.

The rules encode the paper's label definitions (appendix D.3), and are tuned on the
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
    "HybridLink",
    "HybridLinks",
    "Links",
    "Reading",
    "derive",
    "derive_hybrid",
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
    """One belief tied to its holders, a world row and its source events (arm B)."""

    index: int = Field(description="the belief's number in the table")
    holders: list[str]
    world_row: int | None = Field(
        default=None,
        description="a character's belief: the world row it states or contradicts, if any",
    )
    relation: Literal["same", "conflicts"] = "same"
    supersedes: int | None = Field(
        default=None, description="a world row: the earlier world row it makes no longer true"
    )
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


class HybridLink(Link, frozen=True):
    """A :class:`Link` with the model's own judgement on four labels (arm H)."""

    truth_status: Literal["True", "False", "Unknown"]
    knowledge_access: Literal["Private", "Shared", "Public"]
    mental_source: Literal[
        "Narration", "Perception", "Memory", "Testimony", "Inference", "Imagination", "Unknown"
    ]
    context: Literal["Deceptive", "Temporal", "Counterfactual", "Neutral"]


class HybridLinks(BaseModel, frozen=True):
    """Every belief of a story, linked and judged (the second call, arm H)."""

    beliefs: list[HybridLink]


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


# --- The derivation --------------------------------------------------------------------


class _Claim:
    """What a belief claims, in the store's terms: a topic and a value."""

    def __init__(self, topic: uuid.UUID, value: str) -> None:
        self.topic = topic
        self.value = value


def _topics(story: Story, links: dict[int, Link]) -> tuple[dict[int, uuid.UUID], dict[int, int]]:
    """
    Each world row's topic, and its depth in its supersession chain.

    Rows linked by ``supersedes`` share a topic; an unlinked world row is its own topic.
    A link to a row that is not a world row, or that would make a cycle, is ignored.
    """
    world = {i for i, b in enumerate(story.beliefs) if _norm(b.actor) == WORLD}
    parent: dict[int, int] = {}
    for i in sorted(world):
        link = links.get(i)
        earlier = link.supersedes if link is not None else None
        if earlier is not None and earlier in world and earlier != i:
            parent[i] = earlier

    def root(i: int) -> tuple[int, int]:
        seen = {i}
        depth = 0
        while i in parent and parent[i] not in seen:
            i = parent[i]
            seen.add(i)
            depth += 1
        return i, depth

    ids: dict[int, uuid.UUID] = {}
    topics: dict[int, uuid.UUID] = {}
    depths: dict[int, int] = {}
    for i in sorted(world):
        top, depth = root(i)
        topics[i] = ids.setdefault(top, uuid.uuid7())
        depths[i] = depth
    return topics, depths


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

        linked = {
            link.index: link for link in links.beliefs if 0 <= link.index < len(story.beliefs)
        }
        topics, depths = _topics(story, linked)
        claims: dict[int, _Claim] = {}
        for index, link in linked.items():
            if index in topics:
                claims[index] = _Claim(topics[index], f"row {index}")
            elif link.world_row is not None and link.world_row in topics:
                row = f"row {link.world_row}"
                value = row if link.relation == "same" else f"not {row}"
                claims[index] = _Claim(topics[link.world_row], value)
            else:
                claims[index] = _Claim(uuid.uuid7(), "unattested")

        # World facts first, each after the facts it supersedes; then the holders' beliefs
        # in story order of their last source, so a revision lands after what it revises.
        def order(index: int) -> tuple[int, int, int, int]:
            link = linked[index]
            world = index in topics
            return (0 if world else 1, depths.get(index, 0), _when(link, events), index)

        for index in sorted(linked, key=order):
            link = linked[index]
            last = max((n for n in link.sources if n in event_ids), default=None)
            claim = claims[index]
            scope = WORLD if index in topics else _scope(_holders(link))
            store.append(
                [
                    writer.revise(
                        scope,
                        "claim",
                        (claim.topic,),
                        claim.value,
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
            world_link = linked.get(link.world_row) if link.world_row is not None else None
            labels.append(
                _labels(
                    link,
                    claims[index],
                    world=index in topics,
                    world_link=world_link if link.relation == "same" else None,
                    fold=fold,
                    events=events,
                    everyone=everyone,
                    present=present,
                )
            )
        return labels
    finally:
        store.close()


def derive_hybrid(
    story: Story, reading: Reading, links: HybridLinks
) -> tuple[list[Labels], list[dict[str, str]]]:
    """
    Arm H: the store's label where it has explicit structure, the model's elsewhere.

    The cut-over is fixed, from the development split's comparison of arms B and C on
    both pilot models, and returned per belief as ``deciders`` (label to ``"store"`` or
    ``"model"``) so results can be split by who decided:

    - **order**: the store, always (the holder chain's depth).
    - **truth status**: the store for world facts and for beliefs linked to a world row
      (divergence from the reference scope); the model for the rest, whose truth rests
      on what the narration entails beyond its explicit facts.
    - **knowledge access**: the store for characters' beliefs (mutual knowledge across
      scopes); the model for world facts, where the store depends on the model's own
      witness lists.
    - **mental source, context, representation, content type**: the model. The store's
      mental-source and Temporal rules lost to the model even where they had a basis.
    """
    plain = Links(beliefs=[Link.model_validate(link.model_dump()) for link in links.beliefs])
    stored = derive(story, reading, plain)
    linked = {link.index: link for link in links.beliefs}
    world_rows = {i for i, b in enumerate(story.beliefs) if _norm(b.actor) == WORLD}
    labels: list[Labels] = []
    deciders: list[dict[str, str]] = []
    for index, store_labels in enumerate(stored):
        link = linked.get(index)
        if link is None:
            labels.append(store_labels)
            deciders.append(dict.fromkeys(_DIMENSIONS, "fallback"))
            continue
        world = index in world_rows
        anchored = world or (link.world_row is not None and link.world_row in world_rows)
        model = {
            "truth_status": link.truth_status,
            "knowledge_access": link.knowledge_access,
            "mental_source": link.mental_source,
            "context": link.context,
            "representation": link.representation,
            "content_type": link.content_type,
        }
        by_store = {"order"}
        if anchored:
            by_store.add("truth_status")
        if not world:
            by_store.add("knowledge_access")
        merged = {d: store_labels.get(d) if d in by_store else model[d] for d in _DIMENSIONS}
        labels.append(Labels.model_validate(merged))
        deciders.append({d: "store" if d in by_store else "model" for d in _DIMENSIONS})
    return labels, deciders


_DIMENSIONS: Final = (
    "order",
    "truth_status",
    "knowledge_access",
    "representation",
    "content_type",
    "mental_source",
    "context",
)


def _norm(name: str) -> str:
    return " ".join(name.lower().split())


def _holders(link: Link) -> list[str]:
    """The link's holder chain, normalized, with any stray ``world`` dropped."""
    return [_norm(h) for h in link.holders if _norm(h) not in ("", WORLD)]


def _scope(holders: list[str]) -> str:
    return ">".join(holders) if holders else WORLD


def _when(link: Link, events: dict[int, Event]) -> int:
    return max((n for n in link.sources if n in events), default=0)


def _history(fold: BeliefFold, scope: str, claim: _Claim) -> list[object]:
    belief_id = _PREDICATES.belief_id("claim", claim.topic)
    return [
        state.value for state in fold.store.get_revision_chain(belief_id) if state.scope_id == scope
    ]


def _current(fold: BeliefFold, scope: str, claim: _Claim) -> object | None:
    belief_id = _PREDICATES.belief_id("claim", claim.topic)
    for state in fold.store.query_scope(scope, BeliefFilter()):
        if state.belief_id == belief_id:
            return state.value
    return None


def _labels(
    link: Link,
    claim: _Claim,
    *,
    world: bool,
    world_link: Link | None,
    fold: BeliefFold,
    events: dict[int, Event],
    everyone: set[str],
    present: set[str],
) -> Labels:
    holders = [] if world else _holders(link)
    sources = [events[n] for n in link.sources if n in events]
    if world_link is not None:
        sources += [events[n] for n in world_link.sources if n in events]
    truth, outdated = _truth(link, claim, holders, fold)
    context = (
        "Temporal"
        if not link.current or outdated
        else {"deceptive": "Deceptive", "counterfactual": "Counterfactual"}.get(
            link.frame, "Neutral"
        )
    )
    return Labels(
        order=str(min(len(holders), 3)),
        truth_status=truth,
        knowledge_access=_access(holders, claim, truth, sources, fold, everyone),
        representation=link.representation,
        content_type=link.content_type,
        mental_source=_source(
            holders,
            sources,
            matched=world_link is not None,
            observable=link.content_type in _OBSERVABLE,
            present=present,
        ),
        context=context,
    )


def _truth(link: Link, claim: _Claim, holders: list[str], fold: BeliefFold) -> tuple[str, bool]:
    """
    Truth status, by divergence from the reference scope, and whether the belief is outdated.

    *Outdated* means the reference once held this value and has since revised it away:
    the cabbage was in the handbag, and now is not. The world's own facts are True by
    definition, since the narration is the ground truth, and outdated in the same sense.
    """
    scope, reference = _scope(holders), _scope(holders[1:])
    known = _current(fold, reference, claim)
    history = _history(fold, reference, claim)
    outdated = known is not None and known != claim.value and claim.value in history
    if not holders:
        return "True", outdated
    if known is None or _current(fold, scope, claim) is None:
        return "Unknown", False
    if not link.current:
        # A recollection: accurate if the reference ever held it.
        return ("True" if claim.value in history else "False"), True
    if _current(fold, scope, claim) == claim.value:
        belief_id = _PREDICATES.belief_id("claim", claim.topic)
        disagrees = any(d.belief_id == belief_id for d in divergence(fold.store, scope, reference))
    else:
        disagrees = claim.value != known
    return ("False" if disagrees else "True"), outdated


def _access(
    holders: list[str],
    claim: _Claim,
    truth: str,
    sources: list[Event],
    fold: BeliefFold,
    everyone: set[str],
) -> str:
    if not holders:
        perceivers = {_norm(actor) for event in sources for actor in event.perceived_by}
        if not perceivers or (everyone and everyone <= perceivers):
            return "Public"
        return "Shared" if len(perceivers) > 1 else "Private"
    if len(holders) >= 2 or truth == "False" or not claim.value.startswith("row "):
        return "Private"
    # Mutually known: every actor (or several) holds the same world fact in their own scope.
    sharing = {actor for actor in everyone if claim.value in _history(fold, actor, claim)}
    if everyone and len(everyone) > 1 and sharing >= everyone:
        return "Public"
    return "Shared" if len(sharing) > 1 else "Private"


#: Content a holder can see happen, as against a mind's contents (desires, beliefs,
#: traits, emotions), which are inferred (the paper's Perception vs Inference).
_OBSERVABLE: Final = frozenset({"Action/Event", "Location", "Contents/Physical State"})


def _source(
    holders: list[str],
    sources: list[Event],
    *,
    matched: bool,
    observable: bool,
    present: set[str],
) -> str:
    """
    How the holder came by the belief, from their relation to its source events.

    Testimony needs the belief to *be* what was said (a matched world fact); a conclusion
    drawn from what was said is Inference. Perception needs the holder to have seen it
    and its content to be observable: a desire or a belief is inferred even when the
    narration states it. A recollection, or what a holder saw before leaving, or
    backstory, is Memory.
    """
    if not holders:
        return "Narration"
    holder = holders[0]
    told = any(event.kind == "speech" and holder in _names(event.addressees) for event in sources)
    if len(holders) >= 2:
        return "Testimony" if told and matched else "Inference"
    if told and matched:
        return "Testimony"
    seen = [event for event in sources if holder in _names(event.perceived_by)]
    if seen and observable:
        left = bool(present) and holder not in present
        if left or any(event.backstory for event in seen):
            return "Memory"
        return "Perception"
    return "Inference"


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
