"""
The message index as pydantic-ai tools, with a record of what the agent was shown.

The tools are deterministic reads of a projection, so they are not pinned: replaying a
run re-executes them against the rebuilt index and gets the same rows. Pinning them would
store a second copy of what the log already holds.

:attr:`MemoryTools.seen` collects the ``seq`` of every turn a tool put in front of the
agent: search hits, turns read, and any ``seq`` column a SQL query returned. That is the
raw material for *trajectory recall*: did the agent ever encounter the evidence?

The tools are coroutines although nothing in them awaits: pydantic-ai runs a plain
function tool on a worker thread, and a SQLite connection may only be used by the thread
that opened it. A coroutine runs on the event loop, where the connection lives.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from pydantic_ai import ModelRetry
from pydantic_ai.toolsets import FunctionToolset

from anagrapheus_memory.search import (
    Hit,
    MessageSearch,
    QueryError,
    SessionText,
    SqlResult,
)

if TYPE_CHECKING:
    import sqlite3

__all__ = ["SCHEMA_NOTE", "MemoryTools"]

#: What ``sql`` may read, for the tool's description.
SCHEMA_NOTE = (
    "Tables: memory_sessions(session_id, started_at, seq); "
    "memory_messages(seq, session_id, turn, role, content, started_at); "
    "memory_messages_fts(content) an FTS5 index whose rowid is memory_messages.seq. "
    "started_at is an ISO datetime string (YYYY-MM-DDTHH:MM). role is 'user' or 'assistant'."
)


@dataclass
class MemoryTools:
    """Search, SQL and session reading over one log's message index."""

    search: MessageSearch
    #: Every turn ``seq`` a tool has returned to the agent.
    seen: set[int] = field(default_factory=set[int])

    @classmethod
    def over(cls, conn: sqlite3.Connection) -> MemoryTools:
        """Tools reading the index in the database ``conn`` is open on."""
        return cls(MessageSearch(conn))

    def toolset(self, *, max_retries: int = 3) -> FunctionToolset[None]:
        """The three tools, as one toolset for an agent."""
        toolset = FunctionToolset[None](max_retries=max_retries)
        toolset.add_function(self.search_messages, name="search")
        toolset.add_function(self.read_session, name="read_session")
        toolset.add_function(self.run_sql, name="sql", description=_SQL_DESCRIPTION)
        return toolset

    async def search_messages(
        self,
        query: str,
        limit: int = 10,
        after: str | None = None,
        before: str | None = None,
    ) -> list[Hit]:
        """
        Full-text search over every message in the user's past conversations, best first.

        Args:
            query: An SQLite FTS5 query. Bare words are ANDed; use OR between alternatives,
                "double quotes" for a phrase, and a trailing * for a prefix (e.g.
                `commute OR drive*`). Punctuation in a word must be inside quotes.
            limit: How many hits to return, at most 50.
            after: Only sessions on or after this date (YYYY-MM-DD).
            before: Only sessions on or before this date (YYYY-MM-DD).

        Each hit gives the session id and date, the turn and its role, and a snippet
        with the matched words in [brackets]. Read the session for the full text.
        """
        try:
            hits = self.search.search(query, limit=limit, after=after, before=before)
        except QueryError as error:
            raise ModelRetry(str(error)) from None
        self.seen.update(hit.seq for hit in hits)
        return hits

    async def read_session(self, session_id: str, start_turn: int = 0) -> SessionText:
        """
        Read a conversation session in order, starting at `start_turn`.

        Long sessions come back in parts: if `next_turn` is set, call again with
        `start_turn=next_turn` for the rest.
        """
        try:
            text = self.search.read_session(session_id, start_turn=start_turn)
        except QueryError as error:
            raise ModelRetry(str(error)) from None
        self.seen.update(turn.seq for turn in text.turns)
        return text

    async def run_sql(self, query: str) -> SqlResult:
        """Run a read-only SQL SELECT over the conversation tables."""
        try:
            result = self.search.sql(query)
        except QueryError as error:
            raise ModelRetry(str(error)) from None
        if "seq" in result.columns:
            column = result.columns.index("seq")
            for row in result.rows:
                seq = row[column]
                if isinstance(seq, int):
                    self.seen.add(seq)
        return result


_SQL_DESCRIPTION = (
    "Run one read-only SQL SELECT (SQLite dialect) over the user's past conversations, for "
    "what search cannot do: listing sessions by date, counting, filtering by role or "
    "session. At most 50 rows come back and long cells are cut, so select narrowly. " + SCHEMA_NOTE
)
