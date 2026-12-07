"""
L0 as pydantic-ai tools: search the extracted beliefs, and read where each came from.

The beliefs are a shortcut, not the record (_design/08 §16): one belief can mix
different things the user called by one name, and facts can be missing. So the tools
never collapse a belief to a "current value". :meth:`BeliefTools.search_beliefs` shows
every value a belief has held, in order, each with the date it was stated, and
:meth:`BeliefTools.read_belief` quotes the message behind each statement, so the agent
can see a mixed belief for what it is and open the session it came from.

Like :class:`~anagrapheus_memory.tools.MemoryTools`, the tools are deterministic reads
and are not pinned, and they add every ``seq`` they show to a shared ``seen`` set. They
are coroutines for the same reason: the SQLite connections live on the event loop's
thread.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel
from pydantic_ai import ModelRetry
from pydantic_ai.toolsets import FunctionToolset

if TYPE_CHECKING:
    from collections.abc import Sequence

    from anagrapheus_memory.beliefs import Belief

__all__ = [
    "BeliefHit",
    "BeliefSources",
    "BeliefTools",
    "Source",
    "Stated",
]

#: The most statements of one value, by ``seq``, a search hit lists.
_SEQS_SHOWN = 5
#: Characters of a source message quoted around the value.
_QUOTE_CHARS = 320


class Stated(BaseModel, frozen=True):
    """One value of a belief, and when it was stated: a run of identical statements."""

    value: str | bool
    #: The session date of the first and the last statement of this value in the run.
    first_date: str
    last_date: str
    #: How many messages stated it, in a row.
    times: int
    #: The ``seq`` of the messages that stated it (the first few).
    seqs: list[int]
    #: Whether the user said the value changed when stating it.
    update: bool


class BeliefHit(BaseModel, frozen=True):
    """A belief a search found, with every value it has held, oldest first."""

    belief_id: int
    kind: Literal["attr", "did"]
    #: ``[subject, attribute]`` for ``attr``; ``[activity]`` for ``did``.
    names: list[str]
    values: list[Stated]
    #: For ``did``: the user has said both that they did and that they did not.
    contradicted: bool


class Source(BaseModel, frozen=True):
    """One statement of a belief, quoted from the message it came from."""

    value: str | bool
    seq: int
    session_id: str
    session_date: str
    update: bool
    quote: str


class BeliefSources(BaseModel, frozen=True):
    """Every statement of one belief, oldest first, each with its quote."""

    belief_id: int
    kind: Literal["attr", "did"]
    names: list[str]
    sources: list[Source]


@dataclass(frozen=True)
class _Message:
    session_id: str
    session_date: str
    content: str


@dataclass
class BeliefTools:
    """Search and source-reading over one log's extracted beliefs."""

    beliefs: Sequence[Belief]
    messages: dict[int, _Message]
    #: Every turn ``seq`` a tool has shown; share it with the log tools' set.
    seen: set[int] = field(default_factory=set[int])
    _index: sqlite3.Connection = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._index = sqlite3.connect(":memory:")
        self._index.execute(
            "CREATE VIRTUAL TABLE beliefs USING fts5(names, belief_values, "
            "tokenize = 'unicode61 remove_diacritics 2')"
        )
        self._index.executemany(
            "INSERT INTO beliefs (rowid, names, belief_values) VALUES (?, ?, ?)",
            [
                (
                    number,
                    " / ".join(belief.names),
                    " ; ".join(str(statement.value) for statement in belief.chain),
                )
                for number, belief in enumerate(self.beliefs, start=1)
            ],
        )

    @classmethod
    def over(
        cls, beliefs: Sequence[Belief], conn: sqlite3.Connection, *, seen: set[int] | None = None
    ) -> BeliefTools:
        """Tools over ``beliefs``, quoting from the message index in ``conn``."""
        cited = {s.seq for belief in beliefs for s in belief.chain}
        messages = {
            int(seq): _Message(str(session), str(started)[:10], str(content))
            for seq, session, started, content in conn.execute(
                "SELECT seq, session_id, started_at, content FROM memory_messages"
            )
            if int(seq) in cited
        }
        return cls(beliefs, messages, seen if seen is not None else set[int]())

    def close(self) -> None:
        """Close the search index."""
        self._index.close()

    def toolset(self, *, max_retries: int = 3) -> FunctionToolset[None]:
        """The two tools, as one toolset for an agent."""
        toolset = FunctionToolset[None](max_retries=max_retries)
        toolset.add_function(self.search_beliefs, name="search_beliefs")
        toolset.add_function(self.read_belief, name="read_belief")
        return toolset

    async def search_beliefs(self, query: str, limit: int = 10) -> list[BeliefHit]:
        """
        Search the facts extracted ahead of time from what the user said, best first.

        Two kinds of fact: a value of an attribute of a thing ("attr": names are
        [subject, attribute], e.g. a deadline, a version, a setting, the date of a
        meeting), and whether the user did something ("did": names are [activity],
        values true or false). Each hit lists every value the belief has held, oldest
        first, with the session dates it was stated on and the seqs of those messages.

        These are a shortcut, not the record. One belief can mix different things that
        share a name (several meetings, several caches), and facts can be missing.
        Check a belief with read_belief before relying on it, and search the
        conversations when the beliefs do not settle the question.

        Args:
            query: An SQLite FTS5 query over the names and values. Bare words are ANDed;
                use OR between alternatives, "double quotes" for a phrase, and a trailing
                * for a prefix (e.g. `deadline OR due`). Punctuation must be in quotes.
            limit: How many beliefs to return, at most 30.
        """
        try:
            rows = self._index.execute(
                "SELECT rowid FROM beliefs WHERE beliefs MATCH ? ORDER BY rank LIMIT ?",
                (query, max(1, min(limit, 30))),
            ).fetchall()
        except sqlite3.OperationalError as error:
            raise ModelRetry(
                f"bad search query ({error}). Use plain words, OR, quotes for phrases."
            ) from None
        hits = [self._hit(int(row[0])) for row in rows]
        for hit in hits:
            for stated in hit.values:
                self.seen.update(stated.seqs)
        return hits

    async def read_belief(self, belief_id: int) -> BeliefSources:
        """
        Every statement of one belief, oldest first, each quoted from its message.

        Use it to see what each value really referred to: a belief that mixes several
        things shows it here. Each source gives the session id and date, so
        read_session can open the conversation around it.
        """
        belief = self._belief(belief_id)
        sources = [
            Source(
                value=statement.value,
                seq=statement.seq,
                session_id=message.session_id,
                session_date=message.session_date,
                update=statement.update,
                quote=_quote(message.content, statement.value, belief.names),
            )
            for statement in belief.chain
            if (message := self.messages.get(statement.seq)) is not None
        ]
        self.seen.update(source.seq for source in sources)
        return BeliefSources(
            belief_id=belief_id, kind=belief.predicate, names=list(belief.names), sources=sources
        )

    def _belief(self, belief_id: int) -> Belief:
        if not 1 <= belief_id <= len(self.beliefs):
            raise ModelRetry(f"no belief {belief_id}; use an id search_beliefs returned")
        return self.beliefs[belief_id - 1]

    def _hit(self, belief_id: int) -> BeliefHit:
        belief = self._belief(belief_id)
        runs: list[list[int]] = []  # indexes into the chain, one list per run of a value
        for index, statement in enumerate(belief.chain):
            if runs and _same(belief.chain[runs[-1][0]].value, statement.value):
                runs[-1].append(index)
            else:
                runs.append([index])
        values: list[Stated] = []
        for run in runs:
            chain = [belief.chain[i] for i in run]
            dates = [self._date(s.seq) for s in chain]
            values.append(
                Stated(
                    value=chain[0].value,
                    first_date=dates[0],
                    last_date=dates[-1],
                    times=len(chain),
                    seqs=[s.seq for s in chain][:_SEQS_SHOWN],
                    update=any(s.update for s in chain),
                )
            )
        return BeliefHit(
            belief_id=belief_id,
            kind=belief.predicate,
            names=list(belief.names),
            values=values,
            contradicted=belief.contradicted,
        )

    def _date(self, seq: int) -> str:
        message = self.messages.get(seq)
        return message.session_date if message is not None else ""


def _same(a: str | bool, b: str | bool) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    return "".join(a.casefold().split()) == "".join(b.casefold().split())


def _quote(content: str, value: str | bool, names: Sequence[str]) -> str:
    """The part of ``content`` around the first of the value or the names it contains."""
    text = " ".join(content.split())
    if len(text) <= _QUOTE_CHARS:
        return text
    lowered = text.casefold()
    needles = [value] if isinstance(value, str) else []
    needles += list(names)
    needles += sorted({w for name in names for w in name.split() if len(w) > 4}, key=len)[::-1]
    for needle in needles:
        at = lowered.find(needle.casefold())
        if at >= 0:
            start = max(0, at - _QUOTE_CHARS // 2)
            end = min(len(text), start + _QUOTE_CHARS)
            start = max(0, end - _QUOTE_CHARS)
            return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")
    return text[:_QUOTE_CHARS] + "…"
