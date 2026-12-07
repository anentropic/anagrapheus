"""
The raw record: conversation sessions and their turns, appended verbatim.

These two events are the memory's L2, the lossless source everything else is folded
from. A session's date is *domain* time, the time the conversation happened, which is
why it is a payload field: the envelope's ``created_at`` is when the event reached the
log, and for an imported history those are unrelated.
"""

from __future__ import annotations

from datetime import datetime  # noqa: TC003 -- pydantic resolves annotations at runtime
from typing import TYPE_CHECKING, Literal

from anagrapheus.timeline import DomainEvent, EventKey

if TYPE_CHECKING:
    from anagrapheus.timeline import EventTypeRegistry

__all__ = ["NAMESPACE", "SessionStarted", "TurnObserved", "register_memory_events"]

#: The event namespace this package writes under.
NAMESPACE = "memory"

type Role = Literal["user", "assistant"]


class SessionStarted(DomainEvent, frozen=True):
    """A conversation session began; its turns follow it in the log."""

    session_id: str
    #: When the session happened, in the source's own (naive) local time.
    started_at: datetime


class TurnObserved(DomainEvent, frozen=True):
    """One turn of a session, verbatim."""

    session_id: str
    #: The turn's position in its session, from 0.
    turn: int
    role: Role
    content: str


def register_memory_events(types: EventTypeRegistry) -> None:
    """Register this package's events with ``types``."""
    types.register(EventKey(NAMESPACE, "SessionStarted", 1), SessionStarted)
    types.register(EventKey(NAMESPACE, "TurnObserved", 1), TurnObserved)
