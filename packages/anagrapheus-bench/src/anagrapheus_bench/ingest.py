"""
One LongMemEval question becomes one log: its haystack, session by session, then indexed.

The ``has_answer`` labels never reach the log. :func:`ingest` returns where they point
(the ``seq`` of each evidence turn) for the evaluator alone.

**Session ids are replaced.** LongMemEval's ids say what a session is: evidence sessions
are ``answer_…``, filler is ``sharegpt_…`` or ``ultrachat_…``. An agent that can read ids
(and ``sql`` can list them all) could find the evidence by name. So each session is
logged under an opaque id, ``s001``, ``s002``…, in haystack (date) order. That also keeps
apart the few haystacks that hold one session twice, at two dates (5 of the 211 main-set
questions): each occurrence is its own entry, so each gets its own id.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from anagrapheus.timeline import EventReader, Projector, UpcastRegistry
from anagrapheus_bench.dataset import parse_date
from anagrapheus_memory import MessageIndex, SessionStarted, TurnObserved

if TYPE_CHECKING:
    from anagrapheus.timeline import EventTypeRegistry, PendingEvent, SQLiteEventStore
    from anagrapheus_bench.dataset import Instance

__all__ = ["ingest"]


def ingest(instance: Instance, store: SQLiteEventStore, types: EventTypeRegistry) -> set[int]:
    """
    Append ``instance``'s haystack to ``store``, index it, and return the evidence seqs.

    ``store`` must be empty. Each session is appended as one batch: its
    :class:`SessionStarted`, then its turns in order.
    """
    if store.last_seq() != 0:
        raise ValueError("ingest needs an empty log")
    evidence: set[int] = set()
    sessions = zip(instance.haystack_dates, instance.haystack_sessions, strict=True)
    for number, (date, turns) in enumerate(sessions, start=1):
        session_id = f"s{number:03d}"
        batch: list[PendingEvent] = [
            types.pending(SessionStarted(session_id=session_id, started_at=parse_date(date)))
        ]
        batch.extend(
            types.pending(
                TurnObserved(
                    session_id=session_id, turn=index, role=turn.role, content=turn.content
                )
            )
            for index, turn in enumerate(turns)
        )
        last = store.append(batch)
        first_turn = last - len(turns) + 1
        evidence.update(first_turn + index for index, turn in enumerate(turns) if turn.has_answer)
    index = MessageIndex(store.connection, types)
    Projector(store, EventReader(store, UpcastRegistry(), types), [index]).catch_up()
    return evidence
