"""A run's results, summarised as a Markdown report."""

from __future__ import annotations

from statistics import mean, median
from typing import TYPE_CHECKING

from anagrapheus_bench.run import QuestionResult, RunConfig

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from anagrapheus_bench.prices import Usage

__all__ = ["load_config", "load_results", "summarize"]


def load_config(out: Path) -> RunConfig:
    """The config a run under ``out`` was started with."""
    return RunConfig.model_validate_json((out / "config.json").read_text())


def load_results(out: Path) -> list[QuestionResult]:
    """Every question result written under ``out``, in question-id order."""
    paths = sorted((out / "results").glob("*.json"))
    return [QuestionResult.model_validate_json(path.read_text()) for path in paths]


def summarize(config: RunConfig, results: Sequence[QuestionResult]) -> str:
    """A Markdown summary: accuracy by type, cost, effort and recall."""
    if not results:
        return f"# Run: {config.benchmark}, arm {config.arm}, {config.model}\n\nNo results yet.\n"
    lines = [
        f"# Run: {config.benchmark}, arm {config.arm}, {config.model}"
        + (f" with retriever {config.retriever}" if config.retriever else ""),
        "",
        f"Judge {config.judge}, shown answers {config.judge_input}. "
        f"Seed {config.seed!r}, {len(results)} question(s), "
        f"started {config.created}.",
        "",
        "## Accuracy",
        "",
        "Score is the judge's mark from 0 to 1 (BEAM: the mean of its rubric items); "
        "correct means full marks.",
        "",
        "| Type | n | Correct | Accuracy | Mean score |",
        "|---|---|---|---|---|",
    ]
    groups: dict[str, list[QuestionResult]] = {}
    for result in results:
        name = result.question_type + (" (abstention)" if result.abstention else "")
        groups.setdefault(name, []).append(result)
    for name in sorted(groups):
        lines.append(_accuracy_row(name, groups[name]))
    lines.append(_accuracy_row("**all**", results))

    answered = [r for r in results if r.error is None]
    lines += [
        "",
        "## Cost and effort, per question",
        "",
        "| | mean | median | total |",
        "|---|---|---|---|",
        _row("answer cost (USD)", results, lambda r: r.cost_usd, money=True),
        _row("judge cost (USD)", results, lambda r: r.judge.cost_usd, money=True),
        _row("answerer input tokens", results, lambda r: r.answerer.input_tokens),
        _row("answerer cached input tokens", results, lambda r: r.answerer.cache_read_tokens),
        _row("answerer output tokens", results, lambda r: r.answerer.output_tokens),
        _row("answerer requests", results, lambda r: r.answerer.requests),
        _row("answerer tool calls", results, lambda r: r.answerer.tool_calls),
    ]
    retrieved = [r for r in results if r.retriever is not None]
    if retrieved:
        lines += [
            _row("retriever input tokens", retrieved, lambda r: _retriever(r).input_tokens),
            _row("retriever output tokens", retrieved, lambda r: _retriever(r).output_tokens),
            _row("retriever requests", retrieved, lambda r: _retriever(r).requests),
            _row("retriever tool calls", retrieved, lambda r: _retriever(r).tool_calls),
        ]
    lines.append(_row("seconds", results, lambda r: r.seconds))

    lines += ["", "## Recall", ""]
    lines.append(_rate("trajectory recall", [r.trajectory_recall for r in results]))
    if retrieved:
        lines.append(_rate("output recall", [r.output_recall for r in results]))
    lines += [
        "",
        f"Errors (answer cut short): {len(results) - len(answered)}.",
        "",
    ]
    return "\n".join(lines)


def _accuracy_row(name: str, results: Sequence[QuestionResult]) -> str:
    correct = sum(r.correct for r in results)
    score = mean(r.score for r in results)
    return f"| {name} | {len(results)} | {correct} | {correct / len(results):.1%} | {score:.3f} |"


def _row(
    name: str,
    results: Sequence[QuestionResult],
    value: Callable[[QuestionResult], float],
    *,
    money: bool = False,
) -> str:
    values = [value(r) for r in results]
    if not values:
        return f"| {name} | — | — | — |"
    if money:
        return f"| {name} | ${mean(values):.4f} | ${median(values):.4f} | ${sum(values):.4f} |"
    return f"| {name} | {mean(values):,.0f} | {median(values):,.0f} | {sum(values):,.0f} |"


def _rate(name: str, flags: Sequence[bool | None]) -> str:
    known = [flag for flag in flags if flag is not None]
    if not known:
        return f"- {name}: no questions with evidence to find"
    return f"- {name}: {sum(known)}/{len(known)} ({sum(known) / len(known):.1%})"


def _retriever(result: QuestionResult) -> Usage:
    assert result.retriever is not None
    return result.retriever
