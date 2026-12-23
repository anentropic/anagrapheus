"""Building decisions, and the replay hazard in minting an entity id."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING
from uuid import UUID

import pytest

from anagrapheus import register_builtin_events
from anagrapheus.identity import (
    ENTITY_PIN_KIND,
    Established,
    alias,
    establish,
    merge,
    mint_entity_id,
    split,
)
from anagrapheus.timeline import EventTypeRegistry, PinLedger, ReplayPins, SQLiteEventStore
from anagrapheus.timeline.registry import RESERVED_NAMESPACE

if TYPE_CHECKING:
    from pathlib import Path

    from anagrapheus.timeline import PinResolver


@pytest.fixture
def types() -> EventTypeRegistry:
    registry = EventTypeRegistry()
    register_builtin_events(registry)
    return registry


def test_establish_returns_the_id_it_minted(types: EventTypeRegistry) -> None:
    entity_id, event = establish(types, "alice@corp", provenance="signup")
    assert event.envelope.namespace == RESERVED_NAMESPACE
    assert event.payload["entity_id"] == str(entity_id)
    assert event.payload["first_surface_form"] == "alice@corp"


def test_establish_accepts_an_id_you_already_hold(types: EventTypeRegistry) -> None:
    given = UUID(int=42)
    entity_id, _ = establish(types, "alice", provenance="x", entity_id=given)
    assert entity_id == given


def test_decisions_carry_a_correlation_id(types: EventTypeRegistry) -> None:
    run = uuid.uuid7()
    _, event = establish(types, "alice", provenance="x", correlation_id=run)
    assert event.envelope.correlation_id == run
    assert (
        merge(
            types, kept=UUID(int=1), absorbed=UUID(int=2), correlation_id=run
        ).envelope.correlation_id
        == run
    )


def test_alias_and_split_serialize_their_shapes(types: EventTypeRegistry) -> None:
    entity_id = UUID(int=1)
    aliased = alias(types, entity_id, "Alice", "suspected")
    assert aliased.payload["stance"] == "suspected"

    carved = UUID(int=2)
    carved_event = split(types, entity_id, [(carved, ["Alice"])])
    assert carved_event.payload["into"] == [{"entity_id": str(carved), "surface_forms": ["Alice"]}]


def test_unpinned_mint_draws_a_fresh_id_every_time() -> None:
    material = {"surface_form": "alice@corp"}
    assert mint_entity_id(material) != mint_entity_id(material)


def _establish_under(resolver: PinResolver) -> UUID:
    """One scripted unit of work: mint an entity id through whatever resolver."""
    return mint_entity_id({"surface_form": "alice@corp", "provenance": "signup"}, resolver=resolver)


def test_a_pinned_mint_replays_to_the_same_entity(tmp_path: Path, types: EventTypeRegistry) -> None:
    """
    The reason minting is pinnable at all.

    Establishing consumes entropy, so a generation-replay of an unpinned mint would
    invent a second entity and orphan everything keyed on the first.
    """
    store = SQLiteEventStore(tmp_path / "live.db")
    try:
        ledger = PinLedger(store, types)
        live = _establish_under(ledger)
        ledger.commit()
        recorded = list(store.read())
    finally:
        store.close()

    replay = ReplayPins.from_events(recorded, types, on_miss="strict")
    assert _establish_under(replay) == live


def test_an_unpinned_mint_does_not_agree_with_the_original(
    tmp_path: Path, types: EventTypeRegistry
) -> None:
    """The caveat, asserted rather than assumed."""
    store = SQLiteEventStore(tmp_path / "live.db")
    try:
        ledger = PinLedger(store, types)
        live = _establish_under(ledger)
        ledger.commit()
    finally:
        store.close()

    assert mint_entity_id({"surface_form": "alice@corp", "provenance": "signup"}) != live


def test_the_pin_key_is_scoped_to_entities(tmp_path: Path, types: EventTypeRegistry) -> None:
    store = SQLiteEventStore(tmp_path / "live.db")
    try:
        ledger = PinLedger(store, types)
        _establish_under(ledger)
        ledger.commit()
        promoted = [e for e in store.read() if e.envelope.type == "PinPromoted"]
    finally:
        store.close()

    assert len(promoted) == 1
    assert promoted[0].payload["kind"] == ENTITY_PIN_KIND


def test_different_material_mints_a_different_entity(
    tmp_path: Path, types: EventTypeRegistry
) -> None:
    """Two distinct entities established in one unit of work must not share an id."""
    store = SQLiteEventStore(tmp_path / "live.db")
    try:
        ledger = PinLedger(store, types)
        first = mint_entity_id({"surface_form": "alice@corp"}, resolver=ledger)
        second = mint_entity_id({"surface_form": "bob@corp"}, resolver=ledger)
    finally:
        store.close()

    assert first != second


def test_establish_threads_the_resolver_through(tmp_path: Path, types: EventTypeRegistry) -> None:
    store = SQLiteEventStore(tmp_path / "live.db")
    try:
        ledger = PinLedger(store, types)
        entity_id, event = establish(types, "alice@corp", provenance="signup", resolver=ledger)
        ledger.commit()
        recorded = list(store.read())
    finally:
        store.close()

    replayed, _ = establish(
        types,
        "alice@corp",
        provenance="signup",
        resolver=ReplayPins.from_events(recorded, types, on_miss="strict"),
    )
    assert replayed == entity_id
    assert Established.model_validate(event.payload).entity_id == entity_id


def test_two_records_sharing_a_form_and_provenance_collide_by_default(
    tmp_path: Path, types: EventTypeRegistry
) -> None:
    """
    A discriminator separates records that share a name and a source.

    The default pin material is (surface_form, provenance), so two genuinely distinct
    records sharing both would be minted as one entity — erasing exactly the ambiguity
    this layer exists to preserve.
    """
    store = SQLiteEventStore(tmp_path / "live.db")
    try:
        ledger = PinLedger(store, types)
        first, _ = establish(types, "J. Smith", provenance="crm", resolver=ledger)
        second, _ = establish(
            types,
            "J. Smith",
            provenance="crm",
            material={"record": "crm-4821"},
            resolver=ledger,
        )
        third, _ = establish(
            types,
            "J. Smith",
            provenance="crm",
            material={"record": "crm-9107"},
            resolver=ledger,
        )
    finally:
        store.close()

    assert second != third
    assert first not in (second, third)


def test_supplied_material_still_replays(tmp_path: Path, types: EventTypeRegistry) -> None:
    """A discriminator has to be stable across runs, so it must replay like any pin."""
    material = {"record": "crm-4821"}
    store = SQLiteEventStore(tmp_path / "live.db")
    try:
        ledger = PinLedger(store, types)
        live, _ = establish(types, "J. Smith", provenance="crm", material=material, resolver=ledger)
        ledger.commit()
        recorded = list(store.read())
    finally:
        store.close()

    replayed, _ = establish(
        types,
        "J. Smith",
        provenance="crm",
        material=material,
        resolver=ReplayPins.from_events(recorded, types, on_miss="strict"),
    )
    assert replayed == live
