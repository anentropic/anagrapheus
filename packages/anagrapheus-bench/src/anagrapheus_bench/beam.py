"""
BEAM, read, indexed once per conversation, and graded by its own rubric judge.

BEAM (https://github.com/mohammadtavakoli78/BEAM, arXiv 2510.27246; data CC BY-SA 4.0,
code MIT, (c) 2025 Mohammad Tavakoli) ships each tier as one parquet file: a row per
conversation, holding the chat (ten dated batches of user and assistant messages) and
twenty probing questions, two for each of ten abilities. Each question carries a rubric
and, for most abilities, the ids of the messages it rests on.

:func:`prepare` turns a tier into:

- ``conversations/<id>.db``: the conversation's log, indexed, built once. Every question
  on that conversation reads it; nothing writes to it again.
- ``questions/<question_id>.json``: one :class:`Question`, its evidence already mapped
  from message ids to log ``seq`` numbers.
- ``index.json``: the questions, for :func:`~anagrapheus_bench.dataset.select`.

**What the log holds.** A batch is a session, dated by its time anchor (BEAM gives one
date per batch). Message text is logged as BEAM has it, less the ``->-> 2,3`` markers its
generator left at the end of many user messages, which index the generation plan and
say nothing a user would. Sessions are ``s001``… as for LongMemEval; the question labels
and message ids stay out.

**Grading** follows BEAM's ``src/evaluation/compute_metrics.py``: the judge scores each
rubric item 0, 0.5 or 1 with :data:`JUDGE_TEMPLATE` (``beam_judge_prompt.txt``,
copied verbatim from its ``src/prompts.py``), and a question's score is their mean. BEAM grades with
``gpt-4.1-mini`` at temperature 0. Event ordering's extra Kendall-tau metric is not
reproduced; its rubric score is.
"""

from __future__ import annotations

import ast
import importlib
import json
import re
import sqlite3
from datetime import datetime
from importlib import resources
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple, cast

from pydantic import BaseModel
from pydantic_ai.settings import ModelSettings

from anagrapheus.timeline import EventReader, Projector, SQLiteEventStore, UpcastRegistry
from anagrapheus_bench.dataset import IndexEntry
from anagrapheus_memory import MessageIndex, SessionStarted, TurnObserved

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from pathlib import Path

    from anagrapheus.timeline import EventTypeRegistry, PendingEvent

__all__ = [
    "JUDGE",
    "JUDGE_SETTINGS",
    "JUDGE_TEMPLATE",
    "MAIN_TYPES",
    "Batch",
    "Conversation",
    "JudgeContext",
    "Message",
    "Question",
    "beliefs_dir",
    "conversation_path",
    "ingest_conversation",
    "judge_prompt",
    "load_question",
    "prepare",
    "read_parquet",
    "score_of",
]

#: The abilities the main experiment runs on (_design/08 §15).
MAIN_TYPES = ("knowledge_update", "contradiction_resolution", "temporal_reasoning")

#: The model BEAM grades with, as OpenRouter names it.
JUDGE: Final = "openrouter:openai/gpt-4.1-mini"

#: The judge this experiment's BEAM runs grade with (_design/08 §16, step 11): it reads
#: the answers better than :data:`JUDGE` once it is shown the question and reference
#: answer. :data:`JUDGE` with ``verbatim`` input is the secondary grade, for comparison
#: with published BEAM results.
PRIMARY_JUDGE: Final = "openrouter:anthropic/claude-sonnet-5.5"

#: How answers are shown to :data:`PRIMARY_JUDGE`.
PRIMARY_JUDGE_INPUT: Final = "context"

#: BEAM's judge settings: temperature 0, nothing else set.
JUDGE_SETTINGS: Final = ModelSettings(temperature=0)

#: BEAM's ``unified_llm_judge_base_prompt``, verbatim, from its ``src/prompts.py``.
JUDGE_TEMPLATE: Final = (
    resources.files("anagrapheus_bench").joinpath("beam_judge_prompt.txt").read_text("utf-8")
)

#: Where an answer lives in a probing question; the key differs by ability.
_ANSWER_KEYS = ("answer", "ideal_answer", "ideal_response", "ideal_summary", "expected_compliance")

#: A generation marker: ``->->`` and the rest of its line.
_MARKER = re.compile(r"[ \t]*->->[^\n]*")

_ANCHOR_FORMAT = "%B-%d-%Y"


class Message(BaseModel, frozen=True):
    """One chat message."""

    id: int
    role: Literal["user", "assistant"]
    content: str


class Batch(BaseModel, frozen=True):
    """One batch of the chat: a session, with the date it is anchored to."""

    date: datetime
    messages: list[Message]


class Conversation(BaseModel, frozen=True):
    """A BEAM conversation's chat, as it is logged."""

    conversation_id: str
    batches: list[Batch]


class Question(BaseModel, frozen=True):
    """One probing question, ready to run."""

    question_id: str
    conversation_id: str
    question_type: str
    question: str
    #: The reference answer, for reports; grading uses the rubric.
    answer: str
    rubric: list[str]
    #: The ``seq`` of every message the question's labels name as its source.
    evidence: list[int]

    @property
    def abstention(self) -> bool:
        """Whether the question is unanswerable by design."""
        return self.question_type == "abstention"


def read_parquet(path: Path) -> list[dict[str, object]]:
    """A BEAM tier's rows. Needs ``pyarrow``, which only preparing does."""
    # pyarrow ships no type stubs.
    parquet: Any = importlib.import_module("pyarrow.parquet")
    rows: list[dict[str, object]] = parquet.read_table(path).to_pylist()
    return rows


def conversation_of(row: Mapping[str, object]) -> Conversation:
    """The chat of one parquet row, markers removed."""
    batches: list[Batch] = []
    for raw in _list(row["chat"]):
        messages = [_dict(item) for item in _list(raw)]
        anchors = [m["time_anchor"] for m in messages if m.get("time_anchor")]
        if len(anchors) != 1:
            raise ValueError(f"batch has {len(anchors)} time anchors, expected one")
        batches.append(
            Batch(
                date=datetime.strptime(str(anchors[0]), _ANCHOR_FORMAT),  # noqa: DTZ007 -- no zone in the source
                messages=[
                    Message(
                        id=int(str(m["id"])),
                        role="user" if m["role"] == "user" else "assistant",
                        content=_MARKER.sub("", str(m["content"])),
                    )
                    for m in messages
                ],
            )
        )
    return Conversation(conversation_id=str(row["conversation_id"]), batches=batches)


def questions_of(
    row: Mapping[str, object], tier: str, seqs: Mapping[int, list[int]]
) -> list[Question]:
    """The probing questions of one parquet row, evidence mapped through ``seqs``."""
    conversation_id = str(row["conversation_id"])
    probing = _dict(ast.literal_eval(str(row["probing_questions"])))
    questions: list[Question] = []
    for question_type, items in probing.items():
        for number, raw in enumerate(_list(items)):
            item = _dict(raw)
            answer = next((item[key] for key in _ANSWER_KEYS if key in item), "")
            ids = _ids(item.get("source_chat_ids"))
            questions.append(
                Question(
                    question_id=f"{tier}-c{conversation_id.zfill(2)}-{question_type}-{number}",
                    conversation_id=conversation_id,
                    question_type=question_type,
                    question=str(item["question"]),
                    answer=str(answer),
                    rubric=[str(entry) for entry in _list(item.get("rubric", []))],
                    evidence=sorted({seq for i in ids for seq in seqs.get(i, [])}),
                )
            )
    return questions


def ingest_conversation(
    conversation: Conversation, store: SQLiteEventStore, types: EventTypeRegistry
) -> dict[int, list[int]]:
    """
    Append ``conversation`` to the empty ``store``, index it, and map message ids to seqs.

    A few conversations reuse a message id, so an id maps to every seq that carries it.
    """
    if store.last_seq() != 0:
        raise ValueError("ingest needs an empty log")
    seqs: dict[int, list[int]] = {}
    for number, batch in enumerate(conversation.batches, start=1):
        session_id = f"s{number:03d}"
        events: list[PendingEvent] = [
            types.pending(SessionStarted(session_id=session_id, started_at=batch.date))
        ]
        events.extend(
            types.pending(
                TurnObserved(
                    session_id=session_id, turn=index, role=message.role, content=message.content
                )
            )
            for index, message in enumerate(batch.messages)
        )
        last = store.append(events)
        first = last - len(batch.messages) + 1
        for index, message in enumerate(batch.messages):
            seqs.setdefault(message.id, []).append(first + index)
    index = MessageIndex(store.connection, types)
    Projector(store, EventReader(store, UpcastRegistry(), types), [index]).catch_up()
    return seqs


def prepare(
    rows: Iterable[Mapping[str, object]],
    out: Path,
    types: EventTypeRegistry,
    *,
    tier: str,
) -> list[IndexEntry]:
    """Build each conversation's log and write its questions and an index under ``out``."""
    (out / "conversations").mkdir(parents=True, exist_ok=True)
    (out / "questions").mkdir(parents=True, exist_ok=True)
    entries: list[IndexEntry] = []
    for row in rows:
        conversation = conversation_of(row)
        path = conversation_path(out, conversation.conversation_id)
        path.unlink(missing_ok=True)
        store = SQLiteEventStore(path)
        try:
            seqs = ingest_conversation(conversation, store, types)
        finally:
            store.close()
        _settle(path)
        for question in questions_of(row, tier, seqs):
            (out / "questions" / f"{question.question_id}.json").write_text(
                question.model_dump_json(indent=1)
            )
            entries.append(
                IndexEntry(
                    question_id=question.question_id,
                    question_type=question.question_type,
                    abstention=question.abstention,
                    conversation_id=question.conversation_id,
                )
            )
    (out / "index.json").write_text(json.dumps([e.model_dump() for e in entries], indent=1))
    return entries


def conversation_path(data: Path, conversation_id: str) -> Path:
    """Where :func:`prepare` put a conversation's log."""
    return data / "conversations" / f"{conversation_id.zfill(2)}.db"


def beliefs_dir(data: Path, extractor: str, instructions: str) -> Path:
    """Where ``extractor``'s extractions with ``instructions`` of the tier in ``data`` live."""
    return data / "beliefs" / re.sub(r"[^A-Za-z0-9.-]+", "_", extractor) / instructions


def load_question(data: Path, question_id: str) -> Question:
    """Load one prepared question."""
    return Question.model_validate_json((data / "questions" / f"{question_id}.json").read_text())


class JudgeContext(NamedTuple):
    """What the ``context`` judge input adds: the question and its reference answer."""

    question: str
    reference: str


#: The template's inputs, and the same with the question and the reference answer
#: added. BEAM's template tells the judge to score 0 a response that "does not address
#: the QUESTION" but never shows it the question.
_INPUTS: Final = "- RUBRIC CRITERION (what to check): <rubric_item>\n"
_INPUTS_WITH_CONTEXT: Final = (
    "- QUESTION: <question>\n"
    "- RUBRIC CRITERION (what to check): <rubric_item>\n"
    "- REFERENCE ANSWER (context for reading the criterion; score the criterion only): "
    "<reference>\n"
)


def judge_prompt(rubric_item: str, response: str, context: JudgeContext | None = None) -> str:
    """
    BEAM's prompt for grading one rubric item, verbatim unless ``context`` is given.

    With ``context``, the inputs also show the question and the reference answer, so an
    item like "should mention: which statement is correct?" can be read as the reference
    answer means it (asking the user, not picking a side). Nothing else changes.
    """
    template = JUDGE_TEMPLATE
    if context is not None:
        if template.count(_INPUTS) != 1:
            raise ValueError("BEAM's judge template no longer has the expected inputs")
        template = template.replace(_INPUTS, _INPUTS_WITH_CONTEXT)
        template = template.replace("<question>", context.question).replace(
            "<reference>", context.reference
        )
    return template.replace("<rubric_item>", rubric_item).replace("<llm_response>", response)


def score_of(reply: str) -> float:
    """
    The score in a judge's reply: 0.0, 0.5 or 1.0.

    BEAM parses the reply as JSON, from inside a code fence if there is one, and repairs
    it if that fails; a reply with a ``score`` field anywhere is read the same way here.
    """
    match = re.search(r'"score"\s*:\s*"?([0-9.]+)', reply)
    if match is None:
        raise ValueError(f"no score in judge reply: {reply[:200]!r}")
    score = float(match.group(1))
    if score not in (0.0, 0.5, 1.0):
        raise ValueError(f"score {score} is not 0, 0.5 or 1")
    return score


def _settle(path: Path) -> None:
    """Leave a finished log in rollback-journal mode, so it opens read-only cleanly."""
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
    conn.close()


def _ids(raw: object) -> list[int]:
    """Every message id in a ``source_chat_ids`` value: a list, or a dict of lists."""
    if isinstance(raw, dict):
        return [i for value in _dict(cast("object", raw)).values() for i in _ids(value)]
    if isinstance(raw, list):
        return [i for value in _list(cast("object", raw)) for i in _ids(value)]
    if isinstance(raw, int):
        return [raw]
    if isinstance(raw, str) and raw.strip().isdigit():
        return [int(raw)]
    return []


def _list(value: object) -> list[object]:
    if not isinstance(value, list):
        raise TypeError(f"expected a list, got {type(value).__name__}")
    return list(cast("list[object]", value))


def _dict(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise TypeError(f"expected a dict, got {type(value).__name__}")
    return {str(k): v for k, v in cast("dict[object, object]", value).items()}
