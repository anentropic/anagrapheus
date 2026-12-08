"""
Grading a run's answers again with another judge, and how far the two judges agree.

A run grades each answer once, with its benchmark's own judge. A regrade takes the
answers a run already has (each result keeps its response) and grades them with a second
judge, so it pays for the judge alone. Each regraded question gets its own log of the
new judge's pins, beside the run in ``regrades/<judge>/``, so a regrade replays offline
like a run does.

:func:`agreement` compares the two judges on the same answers: mean scores by type, how
often they agree on full marks, and, where both graded by rubric, item by item, with
Cohen's kappa.
"""

from __future__ import annotations

import os
import re
import time
from collections import Counter
from datetime import UTC, datetime
from statistics import mean
from typing import TYPE_CHECKING

from pydantic import BaseModel
from pydantic_ai.models import infer_model
from pydantic_ai.usage import RunUsage

from anagrapheus.provider import PinnedModel
from anagrapheus.timeline import PinLedger, ReplayPins, SQLiteEventStore
from anagrapheus_bench.prices import Price, Usage
from anagrapheus_bench.run import build_types
from anagrapheus_bench.tasks import JudgeInput

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from pathlib import Path

    from anagrapheus.timeline import PinResolver, StoredEvent
    from anagrapheus_bench.run import ModelFactory, QuestionResult
    from anagrapheus_bench.tasks import Task

__all__ = [
    "RegradeConfig",
    "Regraded",
    "agreement",
    "kappa",
    "record_regrade",
    "regrade_dir",
    "regrade_question",
    "replay_regrade",
]


class RegradeConfig(BaseModel, frozen=True):
    """The second judge, how it is shown answers, and its price when the regrade started."""

    judge: str
    prices: dict[str, Price]
    created: str
    #: Regrades from before the setting were verbatim.
    judge_input: JudgeInput = "verbatim"
    #: Whether the judge's calls go through OpenRouter's Batch API, at its batch rates.
    batch: bool = False

    @classmethod
    def new(
        cls,
        judge: str,
        prices: dict[str, Price],
        *,
        judge_input: JudgeInput = "flat",
        batch: bool = False,
    ) -> RegradeConfig:
        """A config stamped with the current time."""
        return cls(
            judge=judge,
            prices=prices,
            judge_input=judge_input,
            batch=batch,
            created=datetime.now(UTC).isoformat(timespec="seconds"),
        )


class Regraded(BaseModel, frozen=True):
    """One answer's grade from the second judge."""

    question_id: str
    question_type: str
    abstention: bool
    score: float
    correct: bool
    rubric_scores: list[float] | None = None
    judge_reply: str
    judge: Usage
    seconds: float


def regrade_dir(out: Path, judge: str, judge_input: JudgeInput = "verbatim") -> Path:
    """Where a regrade of the run in ``out`` by ``judge`` lives, suffixed unless verbatim."""
    name = re.sub(r"[^A-Za-z0-9.-]+", "_", judge)
    return out / "regrades" / (name if judge_input == "verbatim" else f"{name}-{judge_input}")


async def regrade_question(
    task: Task,
    result: QuestionResult,
    config: RegradeConfig,
    resolver: PinResolver,
    *,
    after: Iterable[PinLedger] = (),
    models: ModelFactory = infer_model,
) -> Regraded:
    """Grade ``result``'s response to ``task`` with ``config``'s judge."""
    if result.question_id != task.question_id:
        raise ValueError(f"result {result.question_id} is not for {task.question_id}")
    if result.error is not None:
        raise ValueError(f"{result.question_id} was cut short and has no answer to grade")
    started = time.perf_counter()
    usage = RunUsage()
    judge = PinnedModel(models(config.judge), resolver)
    grade = await task.grade(
        result.response, judge, usage, judge_name=config.judge, shown=config.judge_input
    )
    for ledger in after:
        ledger.commit()
    return Regraded(
        question_id=task.question_id,
        question_type=task.question_type,
        abstention=task.abstention,
        score=grade.score,
        correct=grade.score == 1.0,
        rubric_scores=grade.rubric_scores,
        judge_reply=grade.reply,
        judge=Usage.of(usage, config.prices.get(config.judge)),
        seconds=round(time.perf_counter() - started, 2),
    )


async def record_regrade(
    task: Task,
    result: QuestionResult,
    config: RegradeConfig,
    log: Path,
    *,
    models: ModelFactory = infer_model,
) -> Regraded:
    """Regrade live, committing the judge's pins to a new log at ``log``."""
    log.unlink(missing_ok=True)
    store = SQLiteEventStore(log)
    try:
        ledger = PinLedger(store, build_types())
        regraded = await regrade_question(
            task, result, config, ledger, after=[ledger], models=models
        )
    except BaseException:
        store.close()
        log.unlink(missing_ok=True)
        raise
    store.close()
    return regraded


async def replay_regrade(
    task: Task,
    result: QuestionResult,
    config: RegradeConfig,
    recorded: Iterable[StoredEvent],
    *,
    models: ModelFactory = infer_model,
) -> Regraded:
    """Regrade again offline from ``recorded``, strictly: no model is reached."""
    os.environ.setdefault("OPENROUTER_API_KEY", "unused-in-replay")
    pins = ReplayPins.from_events(recorded, build_types(), on_miss="strict")
    return await regrade_question(task, result, config, pins, models=models)


def agreement(
    original: Sequence[QuestionResult],
    regraded: Sequence[Regraded],
    *,
    first: str,
    second: str,
) -> str:
    """A Markdown comparison of two judges' grades of the same answers."""
    by_id = {r.question_id: r for r in regraded}
    pairs = [(o, by_id[o.question_id]) for o in original if o.question_id in by_id]
    lines = [
        "# Judge agreement",
        "",
        f"First judge {first}; second judge {second}. {len(pairs)} answer(s) graded by both.",
        "",
    ]
    if not pairs:
        return "\n".join([*lines, "Nothing to compare yet.", ""])

    lines += [
        "## Mean score by type",
        "",
        "| Type | n | First | Second | Second − first |",
        "|---|---|---|---|---|",
    ]
    groups: dict[str, list[tuple[QuestionResult, Regraded]]] = {}
    for pair in pairs:
        groups.setdefault(pair[0].question_type, []).append(pair)
    for name in sorted(groups):
        lines.append(_mean_row(name, groups[name]))
    lines.append(_mean_row("**all**", pairs))

    both = sum(o.correct and r.correct for o, r in pairs)
    neither = sum(not o.correct and not r.correct for o, r in pairs)
    only_first = sum(o.correct and not r.correct for o, r in pairs)
    only_second = sum(not o.correct and r.correct for o, r in pairs)
    lines += [
        "",
        "## Full marks",
        "",
        f"- Agree on {both + neither}/{len(pairs)} ({(both + neither) / len(pairs):.1%}): "
        f"both full marks {both}, neither {neither}.",
        f"- Only the first gave full marks: {only_first}. Only the second: {only_second}.",
        f"- Mean absolute score difference: {mean(abs(o.score - r.score) for o, r in pairs):.3f}.",
    ]

    items = [
        (a, b)
        for o, r in pairs
        if o.rubric_scores is not None
        and r.rubric_scores is not None
        and len(o.rubric_scores) == len(r.rubric_scores)
        for a, b in zip(o.rubric_scores, r.rubric_scores, strict=True)
    ]
    if items:
        agree = sum(a == b for a, b in items)
        counts = Counter(items)
        levels = (0.0, 0.5, 1.0)
        lines += [
            "",
            "## Rubric items",
            "",
            f"{len(items)} item(s). Exact agreement {agree}/{len(items)} "
            f"({agree / len(items):.1%}); Cohen's kappa {kappa(items):.2f}.",
            "",
            "| First \\ second | 0 | 0.5 | 1 |",
            "|---|---|---|---|",
            *(
                f"| {a:g} | " + " | ".join(str(counts[(a, b)]) for b in levels) + " |"
                for a in levels
            ),
        ]

    differ = sorted(
        ((o, r) for o, r in pairs if o.score != r.score),
        key=lambda pair: (-abs(pair[0].score - pair[1].score), pair[0].question_id),
    )
    if differ:
        lines += ["", "## Where they differ", "", "| Question | First | Second |", "|---|---|---|"]
        lines += [f"| {o.question_id} | {o.score:.2f} | {r.score:.2f} |" for o, r in differ]
    return "\n".join([*lines, ""])


def _mean_row(name: str, pairs: Sequence[tuple[QuestionResult, Regraded]]) -> str:
    first = mean(o.score for o, _ in pairs)
    second = mean(r.score for _, r in pairs)
    return f"| {name} | {len(pairs)} | {first:.3f} | {second:.3f} | {second - first:+.3f} |"


def kappa(items: Sequence[tuple[float, float]]) -> float:
    """Cohen's kappa for two raters over the same items; 1.0 when chance agreement is 1."""
    n = len(items)
    observed = sum(a == b for a, b in items) / n
    first = Counter(a for a, _ in items)
    second = Counter(b for _, b in items)
    expected = sum(first[k] * second[k] for k in first) / (n * n)
    return 1.0 if expected == 1 else (observed - expected) / (1 - expected)
