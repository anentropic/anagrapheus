"""
LongMemEval, read and cut down to the questions a run needs.

The source file (``longmemeval_s_cleaned.json``, 277 MB) is one JSON array of 500
instances. :func:`prepare` reads it once and writes each kept instance to its own file
plus an index, so a run loads only the questions it asks.

The turn-level ``has_answer`` labels stay on the instance. They are evaluation data:
ingest keeps them out of the log, so no tool can show them to an agent.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from pathlib import Path

__all__ = [
    "MAIN_TYPES",
    "IndexEntry",
    "Instance",
    "Turn",
    "load",
    "parse_date",
    "prepare",
    "read_index",
    "select",
]

#: The question types the main experiment runs on (_design/08 §4).
MAIN_TYPES = ("knowledge-update", "temporal-reasoning")

_DATE_FORMAT = "%Y/%m/%d (%a) %H:%M"


def parse_date(text: str) -> datetime:
    """Parse LongMemEval's ``2023/05/30 (Tue) 23:40``."""
    return datetime.strptime(text, _DATE_FORMAT)  # noqa: DTZ007 -- the source has no zone


class Turn(BaseModel, frozen=True):
    """One turn of a haystack session."""

    model_config = ConfigDict(extra="ignore")

    role: Literal["user", "assistant"]
    content: str
    has_answer: bool = False


class Instance(BaseModel, frozen=True):
    """One question with its haystack, as LongMemEval ships it."""

    model_config = ConfigDict(extra="ignore")

    question_id: str
    question_type: str
    question: str
    question_date: str
    #: Some answers are numbers in the source; they are compared as text.
    answer: Annotated[str, BeforeValidator(str)]
    answer_session_ids: list[str]
    haystack_session_ids: list[str]
    haystack_dates: list[str]
    haystack_sessions: list[list[Turn]]

    @property
    def abstention(self) -> bool:
        """Whether the question is unanswerable by design (its id ends ``_abs``)."""
        return self.question_id.endswith("_abs")


class IndexEntry(BaseModel, frozen=True):
    """What the index says about one prepared instance."""

    question_id: str
    question_type: str
    abstention: bool
    #: The conversation a question is asked of, where several share one (BEAM).
    conversation_id: str | None = None


def prepare(source: Path, out: Path, *, types: Iterable[str] = MAIN_TYPES) -> list[IndexEntry]:
    """Split ``source`` into one file per instance of ``types`` under ``out``, with an index."""
    wanted = set(types)
    raw = json.loads(source.read_text())
    out.mkdir(parents=True, exist_ok=True)
    entries: list[IndexEntry] = []
    for item in raw:
        instance = Instance.model_validate(item)
        if instance.question_type not in wanted:
            continue
        (out / f"{instance.question_id}.json").write_text(instance.model_dump_json())
        entries.append(
            IndexEntry(
                question_id=instance.question_id,
                question_type=instance.question_type,
                abstention=instance.abstention,
            )
        )
    (out / "index.json").write_text(
        json.dumps([entry.model_dump(exclude_none=True) for entry in entries], indent=1)
    )
    return entries


def read_index(data: Path) -> list[IndexEntry]:
    """The entries :func:`prepare` wrote under ``data``."""
    items: list[dict[str, object]] = json.loads((data / "index.json").read_text())
    return [IndexEntry.model_validate(item) for item in items]


def select(
    entries: Sequence[IndexEntry],
    *,
    types: Iterable[str] = MAIN_TYPES,
    per_type: int | None = None,
    seed: str = "m0",
    conversations: Iterable[str] | None = None,
) -> list[IndexEntry]:
    """
    A deterministic sample: up to ``per_type`` questions of each type, in a seeded order.

    ``conversations`` (BEAM) keeps only questions on those conversations, e.g. the
    development set; ``"1"`` and ``"01"`` name the same one.

    The order is a hash of the seed and the question id, so the same seed always picks
    the same questions and a larger ``per_type`` extends a smaller one's sample.
    """
    wanted = None if conversations is None else {c.lstrip("0") for c in conversations}
    chosen: list[IndexEntry] = []
    for question_type in types:
        of_type = [
            entry
            for entry in entries
            if entry.question_type == question_type
            and (wanted is None or (entry.conversation_id or "").lstrip("0") in wanted)
        ]
        of_type.sort(key=lambda entry: _rank(seed, entry.question_id))
        chosen.extend(of_type if per_type is None else of_type[:per_type])
    return chosen


def load(data: Path, question_id: str) -> Instance:
    """Load one prepared instance."""
    return Instance.model_validate_json((data / f"{question_id}.json").read_text())


def _rank(seed: str, question_id: str) -> str:
    return hashlib.sha256(f"{seed}:{question_id}".encode()).hexdigest()
