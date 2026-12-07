"""
The message index (L1): a deterministic fold, and the queries an agent runs over it.

:class:`MessageIndex` folds :class:`~anagrapheus_memory.events.SessionStarted` and
:class:`~anagrapheus_memory.events.TurnObserved` into a ``memory_messages`` table and an
FTS5 index over its text, in the log's own SQLite file. The tables are written inside the
projector's transaction, so the index and its position commit together, and dropping
them and replaying the log rebuilds them exactly.

:class:`MessageSearch` reads them: ranked full-text search, a whole session in order, and
read-only SQL confined to this package's tables. Every row it returns carries the
``seq`` of the event it came from, so an answer built on it can cite the log.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime  # noqa: TC003 -- pydantic resolves annotations at runtime
from typing import TYPE_CHECKING, Final, cast

from pydantic import BaseModel

from anagrapheus.timeline import EventKey
from anagrapheus.timeline.migrations import migrate
from anagrapheus_memory.events import NAMESPACE, SessionStarted, TurnObserved

if TYPE_CHECKING:
    from collections.abc import Callable

    from anagrapheus.timeline import EventTypeRegistry, FoldDeterminism, StoredEvent

__all__ = [
    "COMPONENT",
    "FOLD_NAME",
    "Hit",
    "MessageIndex",
    "MessageSearch",
    "QueryError",
    "SessionText",
    "SqlResult",
    "TurnText",
]

FOLD_NAME: Final = "anagrapheus_memory.messages"

#: This package's component in the database's ``schema_versions`` ledger.
COMPONENT: Final = "anagrapheus_memory.messages"

# v1: sessions, messages and the FTS5 index over message text.
_V1: Final = (
    """
    CREATE TABLE IF NOT EXISTS memory_sessions (
        session_id  TEXT    PRIMARY KEY,
        started_at  TEXT    NOT NULL,
        seq         INTEGER NOT NULL
    ) STRICT
    """,
    """
    CREATE TABLE IF NOT EXISTS memory_messages (
        seq         INTEGER PRIMARY KEY,
        session_id  TEXT    NOT NULL,
        turn        INTEGER NOT NULL,
        role        TEXT    NOT NULL,
        content     TEXT    NOT NULL,
        started_at  TEXT    NOT NULL
    ) STRICT
    """,
    "CREATE INDEX IF NOT EXISTS ix_memory_messages_session ON memory_messages (session_id, turn)",
    "CREATE INDEX IF NOT EXISTS ix_memory_messages_started ON memory_messages (started_at)",
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS memory_messages_fts USING fts5(
        content, content='memory_messages', content_rowid='seq', tokenize='porter unicode61'
    )
    """,
)
_MIGRATIONS: Final = (_V1,)

_SESSION_KEY: Final = EventKey(NAMESPACE, "SessionStarted", 1)
_TURN_KEY: Final = EventKey(NAMESPACE, "TurnObserved", 1)


class QueryError(ValueError):
    """A search or SQL query the index could not run; the message says why."""


class MessageIndex:
    """
    Folds sessions and turns into ``memory_messages`` and its FTS5 index.

    ``conn`` must be the event store's own connection, so the projector's transaction
    covers these tables too.
    """

    #: Deterministic: decode and insert, no draw anywhere.
    fold: FoldDeterminism = "deterministic"

    def __init__(
        self, conn: sqlite3.Connection, types: EventTypeRegistry, *, name: str = FOLD_NAME
    ) -> None:
        self._conn = conn
        self._types = types
        self._name = name
        migrate(conn, COMPONENT, _MIGRATIONS)

    @property
    def name(self) -> str:
        """The position key."""
        return self._name

    def apply(self, event: StoredEvent, txn: object) -> None:
        """Index one event, if it is a session or a turn."""
        envelope = event.envelope
        if envelope.namespace != NAMESPACE:
            return
        conn = txn if isinstance(txn, sqlite3.Connection) else self._conn
        key = EventKey(envelope.namespace, envelope.type, envelope.schema_version)
        if key == _SESSION_KEY:
            session = cast("SessionStarted", self._types.decode(key, event.payload))
            conn.execute(
                "INSERT INTO memory_sessions (session_id, started_at, seq) VALUES (?, ?, ?)",
                (session.session_id, _iso(session.started_at), event.seq),
            )
        elif key == _TURN_KEY:
            turn = cast("TurnObserved", self._types.decode(key, event.payload))
            row = cast(
                "tuple[str] | None",
                conn.execute(
                    "SELECT started_at FROM memory_sessions WHERE session_id = ?",
                    (turn.session_id,),
                ).fetchone(),
            )
            if row is None:
                raise ValueError(f"turn of unknown session {turn.session_id!r} at seq {event.seq}")
            conn.execute(
                "INSERT INTO memory_messages (seq, session_id, turn, role, content, started_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (event.seq, turn.session_id, turn.turn, turn.role, turn.content, row[0]),
            )
            conn.execute(
                "INSERT INTO memory_messages_fts (rowid, content) VALUES (?, ?)",
                (event.seq, turn.content),
            )

    def reset(self) -> None:
        """Drop everything indexed, for :meth:`~anagrapheus.timeline.Projector.rebuild`."""
        self._conn.execute(
            "INSERT INTO memory_messages_fts (memory_messages_fts) VALUES ('delete-all')"
        )
        self._conn.execute("DELETE FROM memory_messages")
        self._conn.execute("DELETE FROM memory_sessions")


class Hit(BaseModel, frozen=True):
    """One full-text match: where it is, and the matched words in context."""

    seq: int
    session_id: str
    session_date: str
    turn: int
    role: str
    snippet: str


class TurnText(BaseModel, frozen=True):
    """One turn of a session, possibly cut short."""

    seq: int
    turn: int
    role: str
    content: str


class SessionText(BaseModel, frozen=True):
    """A run of a session's turns, in order."""

    session_id: str
    session_date: str
    turns: list[TurnText]
    #: The turn to ask for next, or ``None`` if the session was read to its end.
    next_turn: int | None


class SqlResult(BaseModel, frozen=True):
    """The rows a read-only query returned, capped."""

    columns: list[str]
    rows: list[list[str | int | float | None]]
    truncated: bool


#: Tables a ``sql`` query may read. FTS5's shadow tables share the prefix.
_READABLE_PREFIX: Final = "memory_"
_ALLOWED_ACTIONS: Final = frozenset(
    {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE}
)
#: Virtual-machine steps a ``sql`` query may take before it is stopped.
_SQL_STEP_LIMIT: Final = 20_000_000


class MessageSearch:
    """
    Read-only queries over the index :class:`MessageIndex` keeps.

    ``conn`` is any connection to the same file; the event store's own is fine.
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def search(
        self,
        query: str,
        *,
        limit: int = 10,
        after: str | None = None,
        before: str | None = None,
    ) -> list[Hit]:
        """
        Rank turns by BM25 against an FTS5 ``query``.

        ``after`` and ``before`` bound the session date, inclusive, as ISO dates or
        datetimes. A query FTS5 cannot parse raises :class:`QueryError`.
        """
        clauses = ["memory_messages_fts MATCH ?"]
        params: list[object] = [query]
        if after is not None:
            clauses.append("m.started_at >= ?")
            params.append(after)
        if before is not None:
            clauses.append("m.started_at <= ?")
            params.append(_end_of(before))
        params.append(max(1, min(limit, 50)))
        sql = (
            "SELECT m.seq, m.session_id, m.started_at, m.turn, m.role,"
            " snippet(memory_messages_fts, 0, '[', ']', ' … ', 32)"
            " FROM memory_messages_fts JOIN memory_messages m ON m.seq = memory_messages_fts.rowid"
            f" WHERE {' AND '.join(clauses)}"
            " ORDER BY bm25(memory_messages_fts) LIMIT ?"
        )
        try:
            rows = cast(
                "list[tuple[int, str, str, int, str, str]]",
                self._conn.execute(sql, params).fetchall(),
            )
        except sqlite3.OperationalError as error:
            raise QueryError(f"FTS5 could not run {query!r}: {error}") from None
        return [
            Hit(
                seq=seq,
                session_id=session_id,
                session_date=started_at,
                turn=turn,
                role=role,
                snippet=snippet,
            )
            for seq, session_id, started_at, turn, role, snippet in rows
        ]

    def read_session(
        self, session_id: str, *, start_turn: int = 0, max_chars: int = 12_000
    ) -> SessionText:
        """
        Return a session's turns from ``start_turn``, up to about ``max_chars`` of text.

        A turn longer than what is left of the budget is cut, unless it is the first one
        returned, which is always returned whole so that a long turn can be read at all.
        """
        session = cast(
            "tuple[str] | None",
            self._conn.execute(
                "SELECT started_at FROM memory_sessions WHERE session_id = ?", (session_id,)
            ).fetchone(),
        )
        if session is None:
            raise QueryError(f"no session {session_id!r}")
        rows = cast(
            "list[tuple[int, int, str, str]]",
            self._conn.execute(
                "SELECT seq, turn, role, content FROM memory_messages"
                " WHERE session_id = ? AND turn >= ? ORDER BY turn",
                (session_id, start_turn),
            ).fetchall(),
        )
        turns: list[TurnText] = []
        used = 0
        next_turn: int | None = None
        for seq, turn, role, content in rows:
            if turns and used + len(content) > max_chars:
                next_turn = turn
                break
            turns.append(TurnText(seq=seq, turn=turn, role=role, content=content))
            used += len(content)
        return SessionText(
            session_id=session_id, session_date=session[0], turns=turns, next_turn=next_turn
        )

    def sql(self, query: str, *, max_rows: int = 50, max_cell: int = 500) -> SqlResult:
        """
        Run one read-only ``SELECT`` over this package's ``memory_*`` tables.

        Anything else (another table, a write, a pragma, an attach) is refused by an
        authorizer, and a query that runs too long is stopped; both raise
        :class:`QueryError`. Cells longer than ``max_cell`` characters are cut.
        """
        self._conn.set_authorizer(_authorize)
        self._conn.set_progress_handler(_step_counter(), 10_000)
        try:
            cursor = self._conn.execute(query)
            fetched = cast("list[tuple[object, ...]]", cursor.fetchmany(max_rows + 1))
            description = cast("tuple[tuple[str, ...], ...] | None", cursor.description)
        except (sqlite3.DatabaseError, sqlite3.Warning) as error:
            raise QueryError(f"SQL refused or failed: {error}") from None
        finally:
            self._conn.set_authorizer(None)
            self._conn.set_progress_handler(None, 0)
        columns = [column[0] for column in description] if description else []
        rows = [[_cell(value, max_cell) for value in row] for row in fetched[:max_rows]]
        return SqlResult(columns=columns, rows=rows, truncated=len(fetched) > max_rows)


def _authorize(
    action: int, arg1: str | None, arg2: str | None, db: str | None, trigger: str | None
) -> int:
    if action in _ALLOWED_ACTIONS:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ and arg1 is not None and arg1.startswith(_READABLE_PREFIX):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _step_counter() -> Callable[[], int]:
    steps = 0

    def tick() -> int:
        nonlocal steps
        steps += 10_000
        return 1 if steps > _SQL_STEP_LIMIT else 0

    return tick


def _cell(value: object, max_cell: int) -> str | int | float | None:
    if value is None or isinstance(value, int | float):
        return value
    text = value.decode(errors="replace") if isinstance(value, bytes) else str(value)
    return text if len(text) <= max_cell else text[:max_cell] + " …"


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="minutes")


def _end_of(bound: str) -> str:
    """A date-only upper bound covers the whole of that day."""
    return bound + "T23:59" if len(bound) == 10 else bound
