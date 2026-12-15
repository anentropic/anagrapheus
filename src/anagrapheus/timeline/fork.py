"""
Forking a log: a new log that begins as an exact copy of another's prefix.

An event-sourced log can be branched at any point because everything else is a
projection of it. :func:`fork` copies a source log's stored events, as stored and
through a given ``seq``, into an empty target, then appends a :class:`Forked` event
saying where the copy came from. The source is only read. The target's projections are
not copied: they rebuild from the copy as they would from any log. The copy holds the
source's pins, so a generative fold whose calls draw through a
:class:`~anagrapheus.timeline.replay.ReplayPins` built from the fork's log reproduces
what the source's folds made without calling a model; drawing through a fresh
:class:`~anagrapheus.timeline.pins.PinLedger` calls the model again.

**Why verbatim.** The copy keeps every envelope and raw payload, event ids included,
so it holds the same hashes as the source (the chain leaves ``seq`` out for this). The
:class:`Forked` event records the source's head at the cut, which is how
:func:`verify_fork` later shows that the copy is exact and that the source still agrees
with it. An upcast copy would carry no hashes and would freeze one reader's view of
schemas that may change again. A fork's events are read through the same registry and
upcasts as its source's.

**What a fork shares with its source.** Nothing, once written: each fork stores its own
copy, so forks are independent and the source can be deleted. Event ids repeat across a
source and its forks, so they are unique within one log, not across logs.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Final

from pydantic import Field, model_validator

from anagrapheus.timeline.chain import CHAIN_SCHEME, ChainBroken, verify_chain
from anagrapheus.timeline.envelope import DomainEvent, Envelope, PendingEvent
from anagrapheus.timeline.errors import ConcurrencyError, TimelineError
from anagrapheus.timeline.registry import RESERVED_NAMESPACE, EventKey

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from anagrapheus.timeline.envelope import StoredEvent
    from anagrapheus.timeline.store import EventStore

__all__ = [
    "FORKED",
    "ForkDiverged",
    "ForkOutOfRange",
    "ForkSchemeUnknown",
    "Forked",
    "fork",
    "lineage",
    "verify_fork",
]

_log = logging.getLogger(__name__)

#: The key :class:`Forked` is stored under.
FORKED: Final = EventKey(RESERVED_NAMESPACE, "Forked", 1)


class Forked(DomainEvent, frozen=True):
    """
    The event a fork writes right after its copy: which log it came from, and where.

    ``parent`` is whatever names the source log to its owner, opaque here.
    ``through_seq`` is the last source event copied, ``0`` for none. ``parent_head`` is
    that event's hash, the source's head at the cut, or ``None`` when nothing was
    copied. ``scheme`` is the hash scheme ``parent_head`` was computed under.
    """

    parent: str
    through_seq: int = Field(ge=0)
    parent_head: str | None
    scheme: str = CHAIN_SCHEME

    @model_validator(mode="after")
    def _head_iff_copied(self) -> Forked:
        if (self.parent_head is None) != (self.through_seq == 0):
            raise ValueError(
                "parent_head is None exactly when nothing was copied (through_seq 0); "
                f"got through_seq {self.through_seq} with parent_head {self.parent_head!r}"
            )
        return self


class ForkOutOfRange(TimelineError):
    """A fork asked for a cut past the end of its source log."""


class ForkSchemeUnknown(TimelineError):
    """A :class:`Forked` recorded its head under a hash scheme this code doesn't compute."""


class ForkDiverged(TimelineError):
    """
    A fork and the head it copied disagree at the cut.

    ``in_parent`` says which side: when false, the fork's own copy of the event at
    ``seq`` hashes to ``found`` rather than the recorded head ``expected``; when true,
    the source's chain, checked from its start through ``seq``, no longer ends at that
    head (``found`` is ``None`` when the source breaks first or is shorter).
    """

    def __init__(
        self, seq: int, expected: str | None, found: str | None, *, in_parent: bool = False
    ) -> None:
        self.seq = seq
        self.expected = expected
        self.found = found
        self.in_parent = in_parent
        if in_parent:
            message = (
                f"the source's chain through seq {seq} no longer ends at the head the "
                f"fork copied, {expected}"
                + (": it breaks before the cut, or is shorter" if found is None else "")
            )
        else:
            message = f"the copy at seq {seq} hashes to {found}, not the source's head {expected}"
        super().__init__(message)


def fork(
    source: EventStore,
    target: EventStore,
    *,
    parent: str,
    through_seq: int | None = None,
    then: Sequence[PendingEvent] = (),
) -> Forked:
    """
    Copy ``source``'s events through ``through_seq`` into the empty ``target``.

    The copy, a :class:`Forked` naming ``parent`` and the cut, and then ``then`` (the
    caller's own events about the fork, if any) are appended to ``target`` as one batch,
    so a fork is all there or not there at all. ``through_seq`` of ``None`` copies the
    whole source as it stands; ``0`` copies nothing, which still records the lineage.
    Returns the :class:`Forked` it wrote.

    The source is read once, so the cut and the copy are of the same log even while
    another writer appends to it. Only the log is copied: projection positions start
    from nothing in the target, and the source's pin scratch, which is never canon,
    stays where it is.

    Raises :class:`ForkOutOfRange` for a cut past the source's end,
    :class:`~anagrapheus.timeline.chain.ChainBroken` when the source's chain is broken
    within the copy (an exact copy of an edited log would hide the edit), and
    :class:`~anagrapheus.timeline.errors.ConcurrencyError` when ``target`` already
    holds events. Nothing is written to ``target`` in any of these cases.
    """
    if through_seq is not None and through_seq < 0:
        raise ForkOutOfRange(f"a fork cuts at seq 0 or later, not {through_seq}")
    if target.last_seq() != 0:
        raise ConcurrencyError(
            f"a fork's target must be empty; it holds events through seq {target.last_seq()}"
        )
    # Raw rows, not upcast ones: the copy is verbatim, so it keeps the source's hashes.
    copied = list(source.read(limit=through_seq))
    # A copy is only exact if the source is: the target's append rehashes every event,
    # so an edited source would yield a clean chain that misses the head recorded below.
    verify_chain(copied)
    cut = copied[-1].seq if copied else 0
    if through_seq is not None and cut != through_seq:
        raise ForkOutOfRange(
            f"the source holds events through seq {cut}, so it can't be cut at {through_seq}"
        )
    forked = Forked(parent=parent, through_seq=cut, parent_head=copied[-1].hash if copied else None)
    # Built here rather than through a registry, so a fork needs only the two stores:
    # the copy is raw rows, and Forked's key is fixed by this module.
    marker = PendingEvent(
        envelope=Envelope(
            namespace=FORKED.namespace, type=FORKED.type, schema_version=FORKED.schema_version
        ),
        payload=forked.model_dump(mode="json"),
    )
    batch = [
        *(PendingEvent(envelope=e.envelope, payload=e.payload) for e in copied),
        marker,
        *then,
    ]
    target.append(batch, expected_last_seq=0)
    _log.info(
        "forked %s through seq %d (head %s) with %d event(s) after",
        parent,
        cut,
        forked.parent_head,
        len(then),
    )
    return forked


def lineage(store: EventStore) -> tuple[tuple[int, Forked], ...]:
    """
    Every :class:`Forked` in ``store``, oldest first, each with its own ``seq``.

    A fork of a fork holds both: the older one sits inside the copy, and the last one
    names the log this one was copied from. A log that was never forked has none.
    """
    return _lineage(store.read())


def _lineage(events: Iterable[StoredEvent]) -> tuple[tuple[int, Forked], ...]:
    found: list[tuple[int, Forked]] = []
    for event in events:
        env = event.envelope
        if (env.namespace, env.type) == (FORKED.namespace, FORKED.type):
            found.append((event.seq, Forked.model_validate(event.payload)))
    return tuple(found)


def verify_fork(store: EventStore, *, parent: EventStore | None = None) -> tuple[Forked, ...]:
    """
    Check ``store``'s hash chain, and that every fork in it copied what it says it did.

    For each :class:`Forked` in the log, the copied event at its ``through_seq`` must
    hash to its ``parent_head``. With ``parent``, the source log the last
    :class:`Forked` names, the source's chain is also checked from its start through
    the cut, so an edit anywhere in the copied prefix of the source shows, not only one
    at the cut. Returns the log's :class:`Forked` events, oldest first.

    Raises :class:`~anagrapheus.timeline.chain.ChainBroken` at the first event whose
    hash is wrong, :class:`ForkSchemeUnknown` for a head recorded under another hash
    scheme, :class:`ForkDiverged` when a copy or the source disagrees with a recorded
    head, and :class:`ValueError` when ``parent`` is given for a log that was
    never forked. Like the chain, this is tamper-evident, not signed.
    """
    stored = list(store.read())  # one read, so the chain and the lineage are of one log
    verify_chain(stored)
    forks = _lineage(stored)
    for _, forked in forks:
        if forked.scheme != CHAIN_SCHEME:
            raise ForkSchemeUnknown(
                f"a fork recorded its head under hash scheme {forked.scheme!r}; "
                f"this code computes {CHAIN_SCHEME!r}"
            )
        cut = forked.through_seq
        if forked.parent_head is None:
            continue
        found = stored[cut - 1].hash if 0 < cut <= len(stored) else None
        if found != forked.parent_head:
            raise ForkDiverged(cut, forked.parent_head, found)
    if parent is not None:
        if not forks:
            raise ValueError("a source was given for a log that was never forked")
        last = forks[-1][1]
        head = _head_through(parent, last.through_seq)
        if head != last.parent_head:
            raise ForkDiverged(last.through_seq, last.parent_head, head, in_parent=True)
    return tuple(forked for _, forked in forks)


def _head_through(store: EventStore, seq: int) -> str | None:
    """``store``'s verified head through ``seq``, or ``None`` if it is shorter or breaks."""
    events = list(store.read(limit=seq))
    if len(events) < seq:
        return None
    try:
        return verify_chain(events)
    except ChainBroken as broken:
        _log.warning("source chain broken at seq %d, before the cut at %d", broken.seq, seq)
        return None
