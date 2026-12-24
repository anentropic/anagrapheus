"""Forking a log: a verbatim copy of a prefix, its lineage, and checking both sides."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from anagrapheus import register_builtin_events
from anagrapheus.timeline import (
    ChainBroken,
    ConcurrencyError,
    DomainEvent,
    EventReader,
    EventTypeRegistry,
    ForkDiverged,
    Forked,
    ForkOutOfRange,
    ForkSchemeUnknown,
    SQLiteEventStore,
    UpcastRegistry,
    fork,
    lineage,
    verify_chain,
    verify_fork,
)

if TYPE_CHECKING:
    from pathlib import Path


class StepTaken(DomainEvent, frozen=True):
    n: int


@pytest.fixture
def types() -> EventTypeRegistry:
    reg = EventTypeRegistry()
    register_builtin_events(reg)
    reg.event("demo", "StepTaken")(StepTaken)
    return reg


def _store(tmp_path: Path, name: str) -> SQLiteEventStore:
    return SQLiteEventStore(tmp_path / f"{name}.db")


@pytest.fixture
def source(tmp_path: Path, types: EventTypeRegistry) -> SQLiteEventStore:
    store = _store(tmp_path, "source")
    store.append([types.pending(StepTaken(n=n)) for n in range(1, 6)])
    return store


def _ns(store: SQLiteEventStore, types: EventTypeRegistry) -> list[int]:
    reader = EventReader(store, UpcastRegistry(), types)
    return [e.n for _, e in reader.read() if isinstance(e, StepTaken)]


class TestFork:
    def test_copies_the_prefix_verbatim_then_records_lineage(
        self, tmp_path: Path, source: SQLiteEventStore
    ) -> None:
        """The copy keeps event ids and hashes; the Forked after it names the cut and head."""
        target = _store(tmp_path, "target")
        forked = fork(source, target, parent="src", through_seq=3)
        copied = list(target.read())
        original = list(source.read(limit=3))
        assert [(e.envelope, e.payload, e.hash) for e in copied[:3]] == [
            (e.envelope, e.payload, e.hash) for e in original
        ]
        assert forked == Forked(parent="src", through_seq=3, parent_head=original[-1].hash)
        assert lineage(target) == ((4, forked),)
        assert target.last_seq() == 4

    def test_leaves_the_source_unchanged(self, tmp_path: Path, source: SQLiteEventStore) -> None:
        """Forking only reads the source."""
        before = list(source.read())
        fork(source, _store(tmp_path, "target"), parent="src", through_seq=2)
        assert list(source.read()) == before

    def test_whole_log_by_default(self, tmp_path: Path, source: SQLiteEventStore) -> None:
        """No cut copies everything the source holds."""
        forked = fork(source, _store(tmp_path, "target"), parent="src")
        assert forked.through_seq == 5
        assert forked.parent_head == verify_chain(source.read())

    def test_cut_at_zero_records_lineage_only(
        self, tmp_path: Path, source: SQLiteEventStore
    ) -> None:
        """A cut at 0 copies nothing but still writes the Forked."""
        target = _store(tmp_path, "target")
        forked = fork(source, target, parent="src", through_seq=0)
        assert forked == Forked(parent="src", through_seq=0, parent_head=None)
        assert target.last_seq() == 1

    def test_then_events_follow_in_the_same_batch(
        self, tmp_path: Path, source: SQLiteEventStore, types: EventTypeRegistry
    ) -> None:
        """The caller's own events land after the Forked, and the fork reads as one log."""
        target = _store(tmp_path, "target")
        fork(source, target, parent="src", through_seq=2, then=[types.pending(StepTaken(n=99))])
        assert _ns(target, types) == [1, 2, 99]
        assert [e.envelope.type for e in target.read()][-2:] == ["Forked", "StepTaken"]

    @pytest.mark.parametrize("cut", [6, -1])
    def test_cut_out_of_range_writes_nothing(
        self, tmp_path: Path, source: SQLiteEventStore, cut: int
    ) -> None:
        """A cut past the end, or before the start, is refused before anything is written."""
        target = _store(tmp_path, "target")
        with pytest.raises(ForkOutOfRange):
            fork(source, target, parent="src", through_seq=cut)
        assert target.last_seq() == 0

    def test_refuses_a_target_that_holds_events(
        self, tmp_path: Path, source: SQLiteEventStore, types: EventTypeRegistry
    ) -> None:
        """A fork never lands on top of another log."""
        target = _store(tmp_path, "target")
        target.append([types.pending(StepTaken(n=0))])
        with pytest.raises(ConcurrencyError):
            fork(source, target, parent="src")
        assert target.last_seq() == 1

    def test_refuses_a_source_whose_chain_is_broken_within_the_copy(
        self, tmp_path: Path, source: SQLiteEventStore
    ) -> None:
        """An edited source is not copied: its copy would carry the edit on a clean chain."""
        source.connection.execute("UPDATE events SET payload = '{\"n\": 42}' WHERE seq = 2")
        target = _store(tmp_path, "target")
        with pytest.raises(ChainBroken) as caught:
            fork(source, target, parent="src", through_seq=3)
        assert caught.value.seq == 2
        assert target.last_seq() == 0

    def test_the_fork_continues_its_own_chain(
        self, tmp_path: Path, source: SQLiteEventStore, types: EventTypeRegistry
    ) -> None:
        """Events appended to the fork afterwards chain on from the copy and the Forked."""
        target = _store(tmp_path, "target")
        fork(source, target, parent="src", through_seq=2)
        target.append([types.pending(StepTaken(n=7))])
        verify_chain(target.read())
        assert _ns(target, types) == [1, 2, 7]


class TestForked:
    @pytest.mark.parametrize(("cut", "head"), [(3, None), (0, "abc")])
    def test_a_head_exactly_when_something_was_copied(self, cut: int, head: str | None) -> None:
        """A Forked can't claim a cut with no head, or a head with nothing copied."""
        with pytest.raises(ValueError, match="parent_head"):
            Forked(parent="src", through_seq=cut, parent_head=head)


class TestVerifyFork:
    def test_a_fresh_fork_verifies_against_its_source(
        self, tmp_path: Path, source: SQLiteEventStore
    ) -> None:
        """An untouched fork and source agree at the cut."""
        target = _store(tmp_path, "target")
        forked = fork(source, target, parent="src", through_seq=3)
        assert verify_fork(target, parent=source) == (forked,)

    def test_source_may_grow_after_the_cut(
        self, tmp_path: Path, source: SQLiteEventStore, types: EventTypeRegistry
    ) -> None:
        """Appending to the source after the fork changes nothing the fork copied."""
        target = _store(tmp_path, "target")
        fork(source, target, parent="src", through_seq=3)
        source.append([types.pending(StepTaken(n=6))])
        verify_fork(target, parent=source)

    def test_an_edit_inside_the_source_prefix_shows(
        self, tmp_path: Path, source: SQLiteEventStore
    ) -> None:
        """An edit to the source anywhere before the cut is a divergence on the source's side."""
        target = _store(tmp_path, "target")
        fork(source, target, parent="src", through_seq=3)
        source.connection.execute("UPDATE events SET payload = '{\"n\": 42}' WHERE seq = 1")
        with pytest.raises(ForkDiverged) as caught:
            verify_fork(target, parent=source)
        assert caught.value.in_parent
        assert caught.value.found is None

    def test_a_rewritten_copy_with_a_consistent_chain_shows(
        self, tmp_path: Path, source: SQLiteEventStore, types: EventTypeRegistry
    ) -> None:
        """A copy rebuilt with a valid chain of its own still fails the recorded head."""
        forked = fork(source, _store(tmp_path, "honest"), parent="src", through_seq=2)
        forged = _store(tmp_path, "forged")
        forged.append([types.pending(StepTaken(n=n)) for n in (1, 2)])
        forged.append(
            [
                types.pending(
                    Forked(parent="src", through_seq=2, parent_head=forked.parent_head),
                )
            ]
        )
        with pytest.raises(ForkDiverged) as caught:
            verify_fork(forged)
        assert not caught.value.in_parent
        assert caught.value.seq == 2

    def test_an_edit_inside_the_fork_breaks_its_chain(
        self, tmp_path: Path, source: SQLiteEventStore
    ) -> None:
        """An in-place edit of the fork's own rows is a broken chain."""
        target = _store(tmp_path, "target")
        fork(source, target, parent="src", through_seq=3)
        target.connection.execute("UPDATE events SET payload = '{\"n\": 42}' WHERE seq = 2")
        with pytest.raises(ChainBroken):
            verify_fork(target)

    def test_a_fork_of_a_fork_carries_both_lineages(
        self, tmp_path: Path, source: SQLiteEventStore, types: EventTypeRegistry
    ) -> None:
        """The older Forked is part of the copy; the last one names the direct source."""
        middle = _store(tmp_path, "middle")
        first = fork(source, middle, parent="src", through_seq=2)
        middle.append([types.pending(StepTaken(n=3))])
        last = _store(tmp_path, "last")
        second = fork(middle, last, parent="middle")
        assert verify_fork(last, parent=middle) == (first, second)
        assert [seq for seq, _ in lineage(last)] == [3, 5]

    def test_a_source_for_an_unforked_log_is_refused(
        self, tmp_path: Path, source: SQLiteEventStore
    ) -> None:
        """Naming a source for a log with no lineage is a caller mistake."""
        with pytest.raises(ValueError, match="never forked"):
            verify_fork(source, parent=_store(tmp_path, "other"))

    def test_a_head_under_another_scheme_is_refused_not_called_tampering(
        self, tmp_path: Path, source: SQLiteEventStore, types: EventTypeRegistry
    ) -> None:
        """A head recorded under a hash scheme this code doesn't compute is its own error."""
        log = _store(tmp_path, "log")
        log.append([types.pending(StepTaken(n=1))])
        head = verify_chain(log.read())
        log.append(
            [types.pending(Forked(parent="src", through_seq=1, parent_head=head, scheme="h0"))]
        )
        with pytest.raises(ForkSchemeUnknown):
            verify_fork(log)

    def test_an_unforked_log_verifies_with_no_lineage(self, source: SQLiteEventStore) -> None:
        """Without a Forked, verify_fork is only the chain check."""
        assert verify_fork(source) == ()
