"""The index adapter: what it stores, what it answers, and what it costs to ask."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

import pytest

from anagrapheus.beliefs import BeliefRow
from anagrapheus.beliefs.migrations import COMPONENT, LATEST_VERSION
from anagrapheus.timeline.migrations import SchemaTooNew, component_version

from .conftest import Rig, build_rig

if TYPE_CHECKING:
    from pathlib import Path


def test_the_index_answers_the_question_neither_library_can(rig: Rig) -> None:
    """Doxastica filters *by* a belief id; identity knows entities. Only this joins them."""
    alice, bob = uuid.uuid7(), uuid.uuid7()
    rig.commit(
        rig.asserted("location", alice),
        rig.asserted("knows", alice, bob),
        rig.asserted("location", bob),
    )

    assert [r.predicate for r in rig.index.beliefs_for(alice)] == ["location", "knows"]
    assert [r.predicate for r in rig.index.beliefs_for(bob)] == ["knows", "location"]
    assert rig.index.beliefs_for(uuid.uuid7()) == []


def test_argument_order_survives_the_round_trip(rig: Rig) -> None:
    """
    The argument slot is kept, not just the set of entities.

    ``reports_to(a, b)`` is not ``reports_to(b, a)``, so the index keeps the slot. A
    set of entities could not tell the two apart, and a re-key would substitute blind.
    """
    a, b = uuid.uuid7(), uuid.uuid7()
    rig.commit(rig.asserted("knows", a, b))

    belief_id = rig.predicates.belief_id("knows", a, b)
    assert rig.index.entities_of(belief_id) == (a, b)


def test_a_belief_naming_one_entity_twice_appears_once(rig: Rig) -> None:
    a = uuid.uuid7()
    rig.commit(rig.asserted("sibling", a, a))

    assert len(rig.index.beliefs_for(a)) == 1


def test_an_unknown_belief_id_is_an_ordinary_answer(rig: Rig) -> None:
    """
    An id the index has not seen is an ordinary answer, not an error.

    The index is a fold over a range of the log: an id it has not seen may be above the
    position, or another application's entirely.
    """
    assert rig.index.entities_of("v1:crm:location(" + str(uuid.uuid7()) + ")") == ()


def test_beliefs_of_a_predicate(rig: Rig) -> None:
    a, b = uuid.uuid7(), uuid.uuid7()
    rig.commit(
        rig.asserted("location", a),
        rig.asserted("employer", a),
        rig.asserted("location", b),
    )

    assert [r.belief_id for r in rig.index.beliefs_of("location")] == [
        rig.predicates.belief_id("location", a),
        rig.predicates.belief_id("location", b),
    ]


def test_re_minting_at_a_shorter_arity_leaves_no_stale_slot(rig: Rig) -> None:
    """
    A shorter re-record leaves no orphaned argument slots.

    An id re-recorded with fewer entities would otherwise keep the extra slots, and
    they would travel into every re-key. Not reachable through the fold, which
    mints at the declared arity; the store does not rely on that.
    """
    a, b = uuid.uuid7(), uuid.uuid7()
    rig.index_store.minted(BeliefRow("v1:crm:knows(x)", "knows", (a, b), 1))
    rig.index_store.minted(BeliefRow("v1:crm:knows(x)", "knows", (a,), 2))

    assert rig.index.entities_of("v1:crm:knows(x)") == (a,)
    assert rig.index.beliefs_for(b) == []


def test_beliefs_for_an_entity_is_a_seek_not_a_scan(rig: Rig) -> None:
    """The index exists to be asked this on every merge; a scan would make it a cost."""
    plan = rig.store.connection.execute(
        """
        EXPLAIN QUERY PLAN
        SELECT b.* FROM belief_ids b
        JOIN belief_entities e ON e.belief_id = b.belief_id
        WHERE e.entity_id = ?
        GROUP BY b.belief_id
        ORDER BY b.seq, b.belief_id
        """,
        (str(uuid.uuid7()),),
    ).fetchall()

    assert any("ix_belief_entities_entity" in row["detail"] for row in plan), [
        row["detail"] for row in plan
    ]


def test_the_component_migrates_independently(tmp_path: Path) -> None:
    rig = build_rig(tmp_path / "beliefs.db")
    try:
        assert component_version(rig.store.connection, COMPONENT) == LATEST_VERSION
        assert component_version(rig.store.connection, "identity") == 0
    finally:
        rig.store.close()


def test_a_file_from_the_future_refuses_to_open(tmp_path: Path) -> None:
    path = tmp_path / "beliefs.db"
    rig = build_rig(path)
    rig.store.connection.execute(
        "UPDATE schema_versions SET version = ? WHERE component = ?",
        (LATEST_VERSION + 1, COMPONENT),
    )
    rig.store.connection.commit()
    rig.store.close()

    with pytest.raises(SchemaTooNew):
        build_rig(path)


def test_listing_beliefs_does_not_run_a_query_per_row(rig: Rig) -> None:
    """
    Listing beliefs is one query, not one per row.

    ``beliefs_for`` is asked on every merge, so 1+N queries is a cost that scales with
    how much is believed about the busiest entity — exactly the entity a merge is most
    likely to involve.
    """
    entity = uuid.uuid7()
    rig.commit(*[rig.asserted("knows", entity, uuid.uuid7()) for _ in range(20)])

    statements: list[str] = []
    rig.store.connection.set_trace_callback(statements.append)
    try:
        rows = rig.index.beliefs_for(entity)
    finally:
        rig.store.connection.set_trace_callback(None)

    assert len(rows) == 20
    assert all(len(r.entity_ids) == 2 for r in rows)
    assert len(statements) <= 2, statements
