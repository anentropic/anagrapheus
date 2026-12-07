"""The message index: fold, search, session reading, read-only SQL, and the tools."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Literal

import pytest
from pydantic_ai import ModelRetry

from anagrapheus import register_builtin_events
from anagrapheus.timeline import (
    EventReader,
    EventTypeRegistry,
    Projector,
    SQLiteEventStore,
    UpcastRegistry,
)
from anagrapheus_memory import (
    MemoryTools,
    MessageIndex,
    MessageSearch,
    QueryError,
    SessionStarted,
    TurnObserved,
    register_memory_events,
)

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterator

type Role = Literal["user", "assistant"]
type Indexed = tuple[SQLiteEventStore, EventTypeRegistry, MessageIndex, Projector]

SESSIONS: list[tuple[str, datetime, list[tuple[Role, str]]]] = [
    (
        "s1",
        datetime(2023, 3, 1, 9, 0),
        [
            ("user", "I just adopted a beagle called Biscuit."),
            ("assistant", "Congratulations on Biscuit! Beagles are lovely."),
        ],
    ),
    (
        "s2",
        datetime(2023, 4, 10, 18, 30),
        [
            ("user", "My commute is 40 minutes by train now."),
            ("assistant", "That is a long commute; podcasts help."),
            ("user", "Biscuit chewed my shoes again."),
        ],
    ),
]


def build_types() -> EventTypeRegistry:
    types = EventTypeRegistry()
    register_builtin_events(types)
    register_memory_events(types)
    return types


def append_sessions(store: SQLiteEventStore, types: EventTypeRegistry) -> None:
    for session_id, started_at, turns in SESSIONS:
        batch = [types.pending(SessionStarted(session_id=session_id, started_at=started_at))]
        batch += [
            types.pending(TurnObserved(session_id=session_id, turn=i, role=role, content=text))
            for i, (role, text) in enumerate(turns)
        ]
        store.append(batch)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def indexed() -> Iterator[Indexed]:
    store = SQLiteEventStore(":memory:")
    types = build_types()
    append_sessions(store, types)
    index = MessageIndex(store.connection, types)
    projector = Projector(store, EventReader(store, UpcastRegistry(), types), [index])
    projector.catch_up()
    yield store, types, index, projector
    store.close()


def dump(conn: sqlite3.Connection) -> list[tuple[object, ...]]:
    rows = conn.execute("SELECT * FROM memory_messages ORDER BY seq").fetchall()
    return [tuple(row) for row in rows]  # pyright: ignore[reportUnknownArgumentType, reportUnknownVariableType]


class TestFold:
    def test_each_turn_is_indexed_under_its_own_seq(self, indexed: Indexed) -> None:
        store, *_ = indexed
        rows = dump(store.connection)
        assert len(rows) == 5
        first = rows[0]
        # seq 1 is s1's SessionStarted, so its first turn is seq 2.
        assert first[:4] == (2, "s1", 0, "user")
        assert first[5] == "2023-03-01T09:00"

    def test_rebuild_equals_incremental(self, indexed: Indexed) -> None:
        store, _, index, projector = indexed
        before = dump(store.connection)
        hits = MessageSearch(store.connection).search("beagle")
        projector.rebuild(index.name, reset=index.reset, reset_in_transaction=True)
        assert dump(store.connection) == before
        assert MessageSearch(store.connection).search("beagle") == hits
        assert {hit.seq for hit in hits} == {2, 3}

    def test_events_from_other_namespaces_are_ignored(self, indexed: Indexed) -> None:
        store, *_ = indexed
        assert store.last_seq() == 7  # 2 sessions + 5 turns, nothing else indexed
        assert len(dump(store.connection)) == 5


class TestSearch:
    def test_ranked_hits_carry_seq_date_and_snippet(self, indexed: Indexed) -> None:
        store, *_ = indexed
        hits = MessageSearch(store.connection).search("Biscuit")
        assert {hit.session_id for hit in hits} == {"s1", "s2"}
        assert all("[Biscuit]" in hit.snippet for hit in hits)

    def test_stemming_matches_word_forms(self, indexed: Indexed) -> None:
        store, *_ = indexed
        hits = MessageSearch(store.connection).search("chewing")
        assert [hit.seq for hit in hits] == [7]

    def test_date_bounds_are_inclusive_days(self, indexed: Indexed) -> None:
        search = MessageSearch(indexed[0].connection)
        assert {h.session_id for h in search.search("Biscuit", after="2023-04-01")} == {"s2"}
        assert {h.session_id for h in search.search("Biscuit", before="2023-03-01")} == {"s1"}

    def test_an_unparseable_query_is_a_query_error(self, indexed: Indexed) -> None:
        with pytest.raises(QueryError, match="FTS5"):
            MessageSearch(indexed[0].connection).search('"unbalanced')


class TestReadSession:
    def test_reads_in_order_with_paging(self, indexed: Indexed) -> None:
        search = MessageSearch(indexed[0].connection)
        whole = search.read_session("s2")
        assert [t.turn for t in whole.turns] == [0, 1, 2]
        assert whole.next_turn is None
        assert whole.session_date == "2023-04-10T18:30"
        part = search.read_session("s2", max_chars=50)
        assert [t.turn for t in part.turns] == [0]
        assert part.next_turn == 1

    def test_unknown_session(self, indexed: Indexed) -> None:
        with pytest.raises(QueryError, match="no session"):
            MessageSearch(indexed[0].connection).read_session("nope")


class TestSql:
    def test_selects_over_memory_tables(self, indexed: Indexed) -> None:
        result = MessageSearch(indexed[0].connection).sql(
            "SELECT session_id, count(*) AS n FROM memory_messages GROUP BY session_id"
        )
        assert result.columns == ["session_id", "n"]
        assert result.rows == [["s1", 2], ["s2", 3]]

    @pytest.mark.parametrize(
        "query",
        [
            "SELECT * FROM events",
            "DELETE FROM memory_messages",
            "PRAGMA table_info(memory_messages)",
            "ATTACH DATABASE ':memory:' AS other",
        ],
    )
    def test_refuses_anything_else(self, indexed: Indexed, query: str) -> None:
        store = indexed[0]
        with pytest.raises(QueryError):
            MessageSearch(store.connection).sql(query)
        assert len(dump(store.connection)) == 5  # nothing was written

    def test_authorizer_is_removed_afterwards(self, indexed: Indexed) -> None:
        store = indexed[0]
        with pytest.raises(QueryError):
            MessageSearch(store.connection).sql("SELECT * FROM events")
        assert store.connection.execute("SELECT count(*) FROM events").fetchone()[0] == 7

    def test_rows_and_cells_are_capped(self, indexed: Indexed) -> None:
        result = MessageSearch(indexed[0].connection).sql(
            "SELECT content FROM memory_messages", max_rows=2, max_cell=10
        )
        assert result.truncated
        assert len(result.rows) == 2
        assert result.rows[0][0] == "I just ado …"


class TestTools:
    @pytest.mark.anyio
    async def test_tools_record_what_they_showed(self, indexed: Indexed) -> None:
        tools = MemoryTools.over(indexed[0].connection)
        await tools.search_messages("commute")
        assert tools.seen == {5, 6}
        await tools.read_session("s1")
        assert tools.seen == {2, 3, 5, 6}
        await tools.run_sql("SELECT seq FROM memory_messages WHERE role = 'user'")
        assert tools.seen == {2, 3, 5, 6, 7}

    @pytest.mark.anyio
    async def test_query_errors_ask_the_model_to_retry(self, indexed: Indexed) -> None:
        tools = MemoryTools.over(indexed[0].connection)
        with pytest.raises(ModelRetry):
            await tools.search_messages('"broken')
        with pytest.raises(ModelRetry):
            await tools.run_sql("SELECT * FROM events")
        with pytest.raises(ModelRetry):
            await tools.read_session("nope")

    def test_toolset_offers_three_tools(self, indexed: Indexed) -> None:
        toolset = MemoryTools.over(indexed[0].connection).toolset()
        assert set(toolset.tools) == {"search", "read_session", "sql"}
