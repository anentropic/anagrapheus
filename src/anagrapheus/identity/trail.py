"""
What each line of an entity's audit trail records, typed per kind of decision.

:meth:`~anagrapheus.identity.registry.IdentityRegistry.history` returns one
:class:`~anagrapheus.identity.store.DecisionRow` per decision that touched an entity, and
its ``detail`` is one of the records here. Each record names its own ``kind``, so the
kind and the fields it carries cannot disagree, and a reader narrows with ``isinstance``
rather than reading keys out of a dict by string.
"""

from __future__ import annotations

from typing import ClassVar, Literal, NamedTuple
from uuid import UUID  # noqa: TC003 -- pydantic resolves the field types at runtime

from pydantic import ConfigDict

from anagrapheus.typed import CheckedModel

__all__ = [
    "AbsorbedDetail",
    "AliasedDetail",
    "CarriedAlias",
    "DecisionDetail",
    "DecisionKind",
    "EstablishedDetail",
    "MergeIgnoredDetail",
    "MergedDetail",
    "SplitDetail",
    "SplitFromDetail",
    "UnmergeIgnoredDetail",
    "UnmergedDetail",
]

type DecisionKind = Literal[
    "established",
    "aliased",
    "absorbed",
    "merged",
    "merge_ignored",
    "unmerged",
    "unmerge_ignored",
    "split",
    "split_from",
]
"""The kinds of line an entity's audit trail holds."""


class _Detail(CheckedModel):
    """The shared shape: frozen, and strict about the fields a kind carries."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: ClassVar[DecisionKind]


class EstablishedDetail(_Detail):
    """The entity was established, under its first surface form."""

    kind: ClassVar[DecisionKind] = "established"

    form: str


class AliasedDetail(_Detail):
    """A surface form was recorded on the entity, at a stance."""

    kind: ClassVar[DecisionKind] = "aliased"

    form: str
    stance: str


class CarriedAlias(NamedTuple):
    """One row a merge took off the absorbed entity: the form, its stance and its ``seq``."""

    surface_form: str
    stance: str
    seq: int


class AbsorbedDetail(_Detail):
    """
    The entity yielded to ``kept``. On the absorbed entity's trail.

    ``moved`` holds the rows the survivor now shows; ``shared`` the rows the survivor
    already had one of its own for, so its own stays shown.
    """

    kind: ClassVar[DecisionKind] = "absorbed"

    kept: UUID
    absorbed: UUID
    moved: tuple[CarriedAlias, ...]
    shared: tuple[CarriedAlias, ...]


class MergedDetail(_Detail):
    """The entity absorbed ``absorbed``. On the survivor's trail."""

    kind: ClassVar[DecisionKind] = "merged"

    kept: UUID
    absorbed: UUID


class MergeIgnoredDetail(_Detail):
    """
    A merge that changed nothing. On the trails of both entities it named.

    Exactly one reason is set: ``unestablished`` lists the ids nothing had established;
    ``merged_into`` is where ``absorbed`` already stood merged; ``kept_merged_into`` is
    where ``kept`` had itself yielded.
    """

    kind: ClassVar[DecisionKind] = "merge_ignored"

    kept: UUID
    absorbed: UUID
    unestablished: tuple[UUID, ...] = ()
    merged_into: UUID | None = None
    kept_merged_into: UUID | None = None


class UnmergedDetail(_Detail):
    """
    The merge of ``absorbed`` into ``kept`` at ``merged_seq`` was withdrawn.

    ``restored`` lists the forms sent back, and is set on the absorbed entity's trail
    only: ``None`` on the survivor's.
    """

    kind: ClassVar[DecisionKind] = "unmerged"

    kept: UUID
    absorbed: UUID
    merged_seq: int | None
    restored: tuple[str, ...] | None = None


class UnmergeIgnoredDetail(_Detail):
    """
    An unmerge that changed nothing, since ``absorbed`` was not merged into ``kept``.

    ``merged_into`` is where ``absorbed`` stood instead, or ``None`` where it stood on
    its own or nothing had established it.
    """

    kind: ClassVar[DecisionKind] = "unmerge_ignored"

    kept: UUID
    absorbed: UUID
    merged_into: UUID | None


class SplitDetail(_Detail):
    """New entities were carved out of the entity."""

    kind: ClassVar[DecisionKind] = "split"

    into: tuple[UUID, ...]


class SplitFromDetail(_Detail):
    """The entity was carved out of ``original``."""

    kind: ClassVar[DecisionKind] = "split_from"

    original: UUID


type DecisionDetail = (
    EstablishedDetail
    | AliasedDetail
    | AbsorbedDetail
    | MergedDetail
    | MergeIgnoredDetail
    | UnmergedDetail
    | UnmergeIgnoredDetail
    | SplitDetail
    | SplitFromDetail
)
"""What one line of an entity's audit trail records; its type names its kind."""

#: The record each kind is read back as.
DETAILS: dict[DecisionKind, type[DecisionDetail]] = {
    detail.kind: detail
    for detail in (
        EstablishedDetail,
        AliasedDetail,
        AbsorbedDetail,
        MergedDetail,
        MergeIgnoredDetail,
        UnmergedDetail,
        UnmergeIgnoredDetail,
        SplitDetail,
        SplitFromDetail,
    )
}
