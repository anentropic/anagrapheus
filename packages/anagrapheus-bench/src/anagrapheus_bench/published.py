"""
Other systems' published BEAM answers, as runs that ``regrade`` can grade (_design/08 §17).

Three vendors publish the answers behind their BEAM-1M scores, each in its own JSON and
each marked by its own judge. :func:`read_published` reads one file into
:class:`PublishedAnswer`; :func:`import_run` matches the answers to the prepared questions
and writes them as a run directory whose recorded grade is the vendor's own. From there
``regrade`` grades them with any judge, exactly as it does our answers.

The files and the runs made from them hold other people's text and stay out of git.
"""

from __future__ import annotations

import gzip
import json
import random
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, Literal, NamedTuple, cast

from anagrapheus_bench import beam
from anagrapheus_bench.dataset import read_index
from anagrapheus_bench.prices import Usage
from anagrapheus_bench.run import QuestionResult, RunConfig

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence
    from pathlib import Path

__all__ = [
    "DISPUTED",
    "VENDORS",
    "PublishedAnswer",
    "Vendor",
    "draw_sample",
    "import_run",
    "read_published",
]

type Vendor = Literal["hindsight", "honcho", "mem0"]

VENDORS: Final[tuple[Vendor, ...]] = ("hindsight", "honcho", "mem0")

#: The 1M questions in supermemory's list of faulty BEAM questions (its audit of 2026-12-08,
#: ``beam-bugs-confirmed.csv``), matched by conversation and text. We have not checked them.
DISPUTED: Final[frozenset[str]] = frozenset(
    {
        "1m-c01-abstention-1",
        "1m-c03-abstention-1",
        "1m-c05-abstention-1",
        "1m-c06-knowledge_update-1",
        "1m-c12-knowledge_update-0",
        "1m-c12-temporal_reasoning-0",
        "1m-c13-abstention-1",
        "1m-c16-knowledge_update-0",
        "1m-c17-abstention-1",
        "1m-c18-temporal_reasoning-1",
        "1m-c21-knowledge_update-1",
        "1m-c24-knowledge_update-1",
        "1m-c24-temporal_reasoning-0",
        "1m-c25-abstention-1",
        "1m-c26-knowledge_update-1",
        "1m-c28-abstention-1",
        "1m-c28-knowledge_update-1",
        "1m-c29-abstention-0",
        "1m-c30-knowledge_update-1",
        "1m-c33-knowledge_update-0",
        "1m-c34-temporal_reasoning-0",
        "1m-c35-knowledge_update-0",
    }
)


class PublishedAnswer(NamedTuple):
    """One answer as a vendor published it, with the vendor's own grade."""

    conversation_id: str
    question: str
    rubric: list[str]
    response: str
    score: float
    #: Each rubric item's score, where the file gives one for every item.
    rubric_scores: list[float] | None


def read_published(vendor: Vendor, path: Path) -> list[PublishedAnswer]:
    """Every answer in ``vendor``'s file at ``path``, unchanged and in file order."""
    raw = gzip.decompress(path.read_bytes()) if path.suffix == ".gz" else path.read_bytes()
    data = cast("dict[str, Any]", json.loads(raw))
    if vendor == "hindsight":
        return [
            PublishedAnswer(
                r["meta"]["conversation_id"],
                r["query"],
                r["meta"]["rubric"],
                r["answer"],
                r["score"],
                None,
            )
            for r in data["results"]
        ]
    if vendor == "honcho":
        return [
            PublishedAnswer(
                c["conversation_id"],
                q["question"],
                q["rubric"],
                q["actual_response"],
                q["score"],
                _item_scores(q.get("nugget_scores"), len(q["rubric"])),
            )
            for c in data["detailed_results"]
            for q in c["question_results"]
        ]
    answers: list[PublishedAnswer] = []
    for e in data["evaluations"]:
        result = e["cutoff_results"]["top_200"]
        answers.append(
            PublishedAnswer(
                # Mem0 numbers conversations from 0, BEAM from 1.
                str(e["conversation_idx"] + 1),
                e["question"],
                e["rubric"],
                result["generated_answer"],
                result["score"],
                _item_scores(result.get("nugget_scores"), len(e["rubric"])),
            )
        )
    return answers


def _item_scores(raw: object, items: int) -> list[float] | None:
    """The scores in a list of graded rubric items; ``None`` unless there is one for each."""
    if not isinstance(raw, list):
        return None
    scores = [
        cast("dict[str, object]", entry).get("score")
        for entry in cast("list[object]", raw)
        if isinstance(entry, dict)
    ]
    kept = [float(s) for s in scores if isinstance(s, int | float)]
    return kept if len(kept) == items == len(cast("list[object]", raw)) else None


def _key(conversation_id: str, question: str) -> tuple[int, str]:
    return int(conversation_id), " ".join(question.split()).casefold()


def import_run(
    vendor: Vendor,
    answers: Sequence[PublishedAnswer],
    data: Path,
    out: Path,
    *,
    answerer: str,
    judge: str,
) -> int:
    """
    Write ``answers`` as a run in ``out``; return how many.

    ``answerer`` and ``judge`` name the vendor's own models, for the record. Every prepared
    question must have exactly one answer, on the same rubric; anything else is an error,
    since a partial match would compare systems on different questions.
    """
    if (out / "config.json").exists():
        raise FileExistsError(f"{out} already holds a run")
    questions = {
        _key(q.conversation_id, q.question): q
        for entry in read_index(data)
        for q in (beam.load_question(data, entry.question_id),)
    }
    matched: dict[str, tuple[beam.Question, PublishedAnswer]] = {}
    for answer in answers:
        question = questions.get(_key(answer.conversation_id, answer.question))
        if question is None:
            raise ValueError(f"{vendor}: no such question: {answer.question[:80]!r}")
        if question.question_id in matched:
            raise ValueError(f"{vendor}: two answers to {question.question_id}")
        if question.rubric != answer.rubric:
            raise ValueError(f"{vendor}: a different rubric for {question.question_id}")
        matched[question.question_id] = (question, answer)
    if len(matched) != len(questions):
        raise ValueError(f"{vendor}: {len(matched)} of {len(questions)} questions answered")
    config = RunConfig(
        benchmark="beam",
        arm="published",
        model=f"{vendor}:{answerer}",
        judge=judge,
        types=sorted({q.question_type for q in questions.values()}),
        per_type=None,
        seed="",
        prices={},
        created=datetime.now(UTC).isoformat(timespec="seconds"),
    )
    (out / "results").mkdir(parents=True)
    (out / "config.json").write_text(config.model_dump_json(indent=1))
    for question_id, (question, answer) in matched.items():
        result = QuestionResult(
            question_id=question_id,
            question_type=question.question_type,
            abstention=question.abstention,
            arm="published",
            response=answer.response,
            score=answer.score,
            correct=answer.score == 1.0,
            rubric_scores=answer.rubric_scores,
            judge_reply="",
            answerer=Usage(),
            judge=Usage(),
            evidence=question.evidence,
            seen=[],
            seconds=0.0,
        )
        (out / "results" / f"{question_id}.json").write_text(result.model_dump_json(indent=1))
    return len(matched)


def draw_sample(question_ids: Collection[str], per_type: int, seed: str) -> list[str]:
    """``per_type`` of ``question_ids`` from each type, by ``seed``; sorted."""
    by_type: dict[str, list[str]] = {}
    for question_id in sorted(question_ids):
        by_type.setdefault(question_id.split("-")[2], []).append(question_id)
    rng = random.Random(seed)
    return sorted(q for kind in sorted(by_type) for q in rng.sample(by_type[kind], per_type))
