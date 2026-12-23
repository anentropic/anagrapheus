"""
M3's pre-registered analysis (_design/08 §17): the hypotheses as code, and the hand check.

:data:`M3` fixes everything the analysis decides with: the runs and what each must
have been run with, the held-out conversations, the judges, the five hypotheses as
contrasts between runs, the bootstrap and the decision rule. :func:`analyze` loads the
runs, checks them against the design and writes the report; it never chooses
anything. Changing :data:`M3` after the runs is a change to the pre-registration and
belongs in the plan's log.

A run's grades come from its own results when the run was graded by the judge asked
for, and otherwise from its regrade by that judge, so the development runs (graded by
BEAM's judge, regraded by the primary one) go through the same code as M3's.

:func:`draw_handcheck` writes a blind sheet of answers the two judges disagree on, and
:func:`score_handcheck` scores the judges against the hand grades once it is filled in.
"""

from __future__ import annotations

import csv
import json
import math
import random
import re
from dataclasses import dataclass, replace
from statistics import mean
from typing import TYPE_CHECKING, Literal

from anagrapheus_bench import beam
from anagrapheus_bench.extract import DEFAULT_EXTRACTOR, load_extracted
from anagrapheus_bench.regrade import Regraded, kappa, regrade_dir
from anagrapheus_bench.report import load_config, load_results

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence
    from pathlib import Path

    from anagrapheus_bench.run import QuestionResult, RunConfig
    from anagrapheus_bench.tasks import JudgeInput

__all__ = [
    "DEV",
    "FLOOR",
    "FLOOR_DEV",
    "M3",
    "AnalysisError",
    "Design",
    "Hypothesis",
    "Estimate",
    "RunSpec",
    "analyze",
    "conversation_of",
    "draw_handcheck",
    "estimate",
    "floor_report",
    "score_handcheck",
    "weighted_estimate",
]

CHEAP = "openrouter:deepseek/deepseek-v4.1-flash"
STRONG = "openrouter:anthropic/claude-sonnet-5.5"

#: The development conversations (_design/08 §16 step 6); M3 uses every other one.
DEV_CONVERSATIONS = ("01", "05", "20")
HELD_OUT = tuple(f"{c:02d}" for c in range(1, 36) if f"{c:02d}" not in DEV_CONVERSATIONS)

type Kind = Literal["superiority", "non-inferiority", "equivalence"]
type Verdict = Literal[
    "supported", "contradicted", "inconclusive", "untestable", "not run", "incomplete"
]


class AnalysisError(Exception):
    """A run does not match the design, or is not finished."""


@dataclass(frozen=True)
class RunSpec:
    """One run the design names, and what it must have been run with."""

    label: str
    directory: str
    arm: str
    model: str
    retriever: str | None = None

    @property
    def extracts(self) -> bool:
        """Whether the arm reads the extracted beliefs (and pays for extraction)."""
        return self.arm in {"B", "C"}


@dataclass(frozen=True)
class CostClaim:
    """``label``'s mean cost per question is at most ``ratio`` times ``against``'s."""

    label: str
    ratio: float
    against: str


@dataclass(frozen=True)
class Hypothesis:
    """A contrast between runs and how it is decided."""

    name: str
    claim: str
    #: The contrast: per question, the sum of each run's score times its weight.
    weights: tuple[tuple[str, float], ...]
    kind: Kind
    margin: float = 0.0
    #: Only these question types; ``None`` for all the design's types.
    types: tuple[str, ...] | None = None
    cost: CostClaim | None = None
    #: The first run must score above the second, or the hypothesis is untestable.
    needs_gap: tuple[str, str] | None = None

    @property
    def labels(self) -> tuple[str, ...]:
        """The runs the contrast needs."""
        return tuple(label for label, _ in self.weights)


@dataclass(frozen=True)
class Design:
    """Everything the analysis decides with, fixed before the runs."""

    runs: tuple[RunSpec, ...]
    hypotheses: tuple[Hypothesis, ...]
    conversations: tuple[str, ...]
    types: tuple[str, ...] = beam.MAIN_TYPES
    primary: tuple[str, JudgeInput] = (beam.PRIMARY_JUDGE, beam.PRIMARY_JUDGE_INPUT)
    secondary: tuple[str, JudgeInput] = (beam.JUDGE, "verbatim")
    extractor: str = DEFAULT_EXTRACTOR
    instructions: str = "v2"
    #: One-sided, per hypothesis: 0.05 over five hypotheses (Bonferroni).
    alpha: float = 0.01
    resamples: int = 10_000
    seed: str = "m3"
    #: The main-set questions per conversation that share its extraction cost.
    shared_by: int = 6
    #: All of BEAM's questions per conversation, for the deployment view of the cost.
    shared_by_all: int = 20
    handcheck_size: int = 40
    handcheck_seed: str = "m3-handcheck"

    def run(self, label: str) -> RunSpec:
        """The run labelled ``label``."""
        return next(spec for spec in self.runs if spec.label == label)


M3 = Design(
    runs=(
        RunSpec("A-cheap", "m3-a-deepseek-flash", "A", CHEAP),
        RunSpec("B-cheap", "m3-b-deepseek-flash", "B", CHEAP),
        RunSpec("C-cheap", "m3-c-deepseek-flash", "C", CHEAP),
        RunSpec("A-strong", "m3-a-sonnet", "A", STRONG),
        RunSpec("B-strong", "m3-b-sonnet", "B", STRONG),
        RunSpec("Asub-strong", "m3-asub-sonnet-deepseek", "A-sub", STRONG, retriever=CHEAP),
    ),
    hypotheses=(
        Hypothesis(
            "H1",
            "the cache helps a cheap model: B-cheap − A-cheap > 0",
            (("B-cheap", 1.0), ("A-cheap", -1.0)),
            "superiority",
            cost=CostClaim("B-cheap", 1.0, "A-cheap"),
        ),
        Hypothesis(
            "H2",
            "the cache closes at least half the gap: B-cheap − (A-cheap + A-strong)/2 > 0",
            (("B-cheap", 1.0), ("A-cheap", -0.5), ("A-strong", -0.5)),
            "superiority",
            cost=CostClaim("B-cheap", 0.1, "A-strong"),
            needs_gap=("A-strong", "A-cheap"),
        ),
        Hypothesis(
            "H3",
            "the cache adds nothing to a strong model: B-strong − A-strong within ±0.05",
            (("B-strong", 1.0), ("A-strong", -1.0)),
            "equivalence",
            margin=0.05,
        ),
        Hypothesis(
            "H4",
            "cache only loses on temporal reasoning: A-cheap − C-cheap > 0",
            (("A-cheap", 1.0), ("C-cheap", -1.0)),
            "superiority",
            types=("temporal_reasoning",),
        ),
        Hypothesis(
            "H5",
            "a cheap retriever serves a strong answerer: Asub-strong − A-strong > −0.05",
            (("Asub-strong", 1.0), ("A-strong", -1.0)),
            "non-inferiority",
            margin=0.05,
            cost=CostClaim("Asub-strong", 0.5, "A-strong"),
        ),
    ),
    conversations=HELD_OUT,
)

#: The same analysis over the development runs: a check of the code, not a result.
DEV = replace(
    M3,
    runs=(
        RunSpec("A-cheap", "dev-a-deepseek-flash", "A", CHEAP),
        RunSpec("B-cheap", "dev-b-deepseek-flash", "B", CHEAP),
    ),
    conversations=DEV_CONVERSATIONS,
)

#: The no-tools control beside A-cheap and B-cheap (§17, exploratory): it tests nothing,
#: so :func:`floor_report` gives means and differences with intervals, and no verdict.
_CONTROL = RunSpec("no tools", "x-none-deepseek-flash", "none", CHEAP)
FLOOR = replace(M3, runs=(_CONTROL, M3.run("A-cheap"), M3.run("B-cheap")), hypotheses=())
FLOOR_DEV = replace(
    DEV, runs=(replace(_CONTROL, directory="dev-none-deepseek-flash"), *DEV.runs), hypotheses=()
)


@dataclass(frozen=True)
class Graded:
    """One question of one run, as the analysis uses it."""

    question_id: str
    conversation: str
    question_type: str
    primary: float
    primary_items: tuple[float, ...]
    secondary: float | None
    secondary_items: tuple[float, ...] | None
    #: Answering (and retrieving), plus the conversation's extraction split two ways.
    cost: float
    cost_all: float
    result: QuestionResult

    @property
    def primary_full(self) -> bool:
        """Full marks from the primary judge."""
        return self.primary == 1.0

    @property
    def secondary_full(self) -> bool | None:
        """Full marks from the secondary judge, if it graded the answer."""
        return None if self.secondary is None else self.secondary == 1.0


def conversation_of(question_id: str) -> str:
    """The zero-padded conversation id in a BEAM question id."""
    found = re.search(r"-c(\d+)-", question_id)
    if found is None:
        raise AnalysisError(f"not a BEAM question id: {question_id}")
    return found.group(1).zfill(2)


def _grades(
    out: Path, config: RunConfig, judge: tuple[str, JudgeInput]
) -> dict[str, QuestionResult | Regraded] | None:
    if (config.judge, config.judge_input) == judge:
        return {r.question_id: r for r in load_results(out)}
    where = regrade_dir(out, *judge)
    if not (where / "results").is_dir():
        return None
    return {
        r.question_id: r
        for r in (
            Regraded.model_validate_json(p.read_text())
            for p in sorted((where / "results").glob("*.json"))
        )
    }


def _check(design: Design, spec: RunSpec, config: RunConfig) -> None:
    wanted: dict[str, object] = {
        "benchmark": "beam",
        "arm": spec.arm,
        "model": spec.model,
        "retriever": spec.retriever,
        "types": sorted(design.types),
        "conversations": sorted(design.conversations),
        "per_type": None,
    }
    found: dict[str, object] = {
        "benchmark": config.benchmark,
        "arm": config.arm,
        "model": config.model,
        "retriever": config.retriever,
        "types": sorted(config.types),
        "conversations": sorted(c.zfill(2) for c in config.conversations or []),
        "per_type": config.per_type,
    }
    if spec.extracts:
        wanted |= {"extractor": design.extractor, "instructions": design.instructions}
        found |= {"extractor": config.extractor, "instructions": config.instructions}
    differ = [f"{k}: {found[k]!r}, not {v!r}" for k, v in wanted.items() if found[k] != v]
    if differ:
        raise AnalysisError(f"{spec.label} ({spec.directory}): " + "; ".join(differ))


def _graded(
    grades: Mapping[str, QuestionResult | Regraded], result: QuestionResult
) -> tuple[float, tuple[float, ...]]:
    """A judge's score and item scores for ``result``: 0 and none if it was cut short."""
    if result.error is not None:
        return 0.0, ()
    grade = grades[result.question_id]
    return grade.score, tuple(grade.rubric_scores or ())


def load_run(design: Design, spec: RunSpec, root: Path, data: Path) -> dict[str, Graded] | None:
    """A run's graded questions by id; ``None`` if it has not been started."""
    out = root / spec.directory
    if not (out / "config.json").exists():
        return None
    config = load_config(out)
    _check(design, spec, config)
    results = {r.question_id: r for r in load_results(out)}
    expected = {
        q.stem
        for q in (data / "questions").glob("*.json")
        if conversation_of(q.stem) in design.conversations
        and any(f"-{t}-" in q.stem for t in design.types)
    }
    if set(results) != expected:
        missing = len(expected - set(results))
        raise AnalysisError(
            f"{spec.label}: {len(set(results) & expected)}/{len(expected)} answered"
            + (f", {missing} missing" if missing else "")
            + (f", {len(set(results) - expected)} unexpected" if set(results) - expected else "")
        )
    # An answer cut short scores 0 and is never sent to a judge (§17), so a regrade
    # holds every other answer and need not hold it.
    judged = {q for q, r in results.items() if r.error is None}
    primary = _grades(out, config, design.primary)
    if primary is None or not judged <= set(primary):
        raise AnalysisError(f"{spec.label}: not every answer has the primary judge's grade")
    secondary = _grades(out, config, design.secondary)
    if secondary is not None and not judged <= set(secondary):
        secondary = None
    extraction: dict[str, float] = {}
    if spec.extracts:
        for conversation in design.conversations:
            done = load_extracted(data, design.extractor, conversation, design.instructions)
            if done is None:
                raise AnalysisError(f"{spec.label}: conversation {conversation} not extracted")
            extraction[conversation] = done.usage.cost_usd

    graded: dict[str, Graded] = {}
    for question_id, result in results.items():
        conversation = conversation_of(question_id)
        answering = result.answerer.cost_usd + (
            result.retriever.cost_usd if result.retriever is not None else 0.0
        )
        extract = extraction.get(conversation, 0.0)
        first = _graded(primary, result)
        second = _graded(secondary, result) if secondary is not None else None
        graded[question_id] = Graded(
            question_id=question_id,
            conversation=conversation,
            question_type=result.question_type,
            primary=first[0],
            primary_items=first[1],
            secondary=second[0] if second is not None else None,
            secondary_items=second[1] if second is not None else None,
            cost=answering + extract / design.shared_by,
            cost_all=answering + extract / design.shared_by_all,
            result=result,
        )
    return graded


# Statistics -------------------------------------------------------------------------


def _clusters(values: Iterable[tuple[str, float]]) -> list[tuple[float, int]]:
    """Per conversation: the sum of the values and how many there are, in id order."""
    sums: dict[str, list[float]] = {}
    for conversation, value in values:
        sums.setdefault(conversation, []).append(value)
    return [(sum(v), len(v)) for _, v in sorted(sums.items())]


def _bootstrap(clusters: Sequence[tuple[float, float]], resamples: int, seed: str) -> list[float]:
    """The contrast's mean over questions, for each resample of the clusters; sorted."""
    rng = random.Random(seed)
    k = len(clusters)
    draws: list[float] = []
    for _ in range(resamples):
        total, count = 0.0, 0.0
        for _ in range(k):
            s, n = clusters[rng.randrange(k)]
            total += s
            count += n
        draws.append(total / count)
    draws.sort()
    return draws


def _percentile(ordered: Sequence[float], q: float) -> float:
    """The ``q`` quantile (0–1) of sorted values, interpolated."""
    at = q * (len(ordered) - 1)
    low = math.floor(at)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (at - low)


@dataclass(frozen=True)
class Estimate:
    """A contrast's point estimate and bootstrap percentiles."""

    n: int
    value: float
    draws: tuple[float, ...]

    def interval(self, level: float) -> tuple[float, float]:
        """The central ``level`` interval."""
        tail = (1 - level) / 2
        return _percentile(self.draws, tail), _percentile(self.draws, 1 - tail)


def estimate(values: Sequence[tuple[str, float]], design: Design, seed: str) -> Estimate:
    clusters = _clusters(values)
    draws = _bootstrap(clusters, design.resamples, seed)
    return Estimate(len(values), mean(v for _, v in values), tuple(draws))


def weighted_estimate(
    values: Sequence[tuple[str, float, float]], design: Design, seed: str
) -> Estimate:
    """The weighted mean of (conversation, value, weight), bootstrapped the same way."""
    sums: dict[str, tuple[float, float]] = {}
    for conversation, value, weight in values:
        total, weights = sums.get(conversation, (0.0, 0.0))
        sums[conversation] = (total + weight * value, weights + weight)
    clusters = [pair for _, pair in sorted(sums.items())]
    point = sum(total for total, _ in clusters) / sum(weights for _, weights in clusters)
    return Estimate(len(values), point, tuple(_bootstrap(clusters, design.resamples, seed)))


def _contrast(
    hypothesis: Hypothesis,
    runs: Mapping[str, Mapping[str, Graded]],
    design: Design,
    judge: Literal["primary", "secondary"],
) -> list[tuple[str, float]] | None:
    """Per question, the conversation and the contrast's value; ``None`` without grades."""
    types = hypothesis.types or design.types
    first = runs[hypothesis.labels[0]]
    values: list[tuple[str, float]] = []
    for question_id in sorted(first):
        if first[question_id].question_type not in types:
            continue
        total = 0.0
        for label, weight in hypothesis.weights:
            graded = runs[label][question_id]
            score = graded.primary if judge == "primary" else graded.secondary
            if score is None:
                return None
            total += weight * score
        values.append((first[question_id].conversation, total))
    return values


def _verdict(hypothesis: Hypothesis, low: float, high: float, secondary: float | None) -> Verdict:
    m = hypothesis.margin
    if hypothesis.kind == "equivalence":
        if -m < low and high < m:
            return "supported"
        if low > m or high < -m:
            return "contradicted"
        return "inconclusive"
    bound = 0.0 if hypothesis.kind == "superiority" else -m
    if high < bound:
        return "contradicted"
    if low > bound:
        if secondary is None:
            return "incomplete"
        return "supported" if secondary > bound else "inconclusive"
    return "inconclusive"


@dataclass(frozen=True)
class Outcome:
    """What the analysis found for one hypothesis."""

    hypothesis: Hypothesis
    verdict: Verdict
    primary: Estimate | None = None
    secondary: Estimate | None = None
    #: The one-sided decision bounds (L, U) from the primary judge.
    bounds: tuple[float, float] | None = None
    cost: str = ""
    note: str = ""


def _decide(
    hypothesis: Hypothesis, runs: Mapping[str, Mapping[str, Graded]], design: Design
) -> Outcome:
    if any(label not in runs for label in hypothesis.labels):
        missing = ", ".join(label for label in hypothesis.labels if label not in runs)
        return Outcome(hypothesis, "not run", note=f"missing: {missing}")
    seed = f"{design.seed}:{hypothesis.name}"
    first = _contrast(hypothesis, runs, design, "primary")
    assert first is not None
    primary = estimate(first, design, seed)
    second = _contrast(hypothesis, runs, design, "secondary")
    secondary = estimate(second, design, seed) if second is not None else None
    low = _percentile(primary.draws, design.alpha)
    high = _percentile(primary.draws, 1 - design.alpha)
    cost = _cost_claim(hypothesis.cost, runs)
    if hypothesis.needs_gap is not None:
        above, below = hypothesis.needs_gap
        gap = mean(g.primary for g in runs[above].values()) - mean(
            g.primary for g in runs[below].values()
        )
        if gap <= 0:
            return Outcome(
                hypothesis,
                "untestable",
                primary,
                secondary,
                (low, high),
                cost,
                f"{above} does not score above {below} ({gap:+.3f}): no gap to close",
            )
    verdict = _verdict(hypothesis, low, high, secondary.value if secondary else None)
    return Outcome(hypothesis, verdict, primary, secondary, (low, high), cost)


def _mean_cost(run: Mapping[str, Graded], *, every: bool = False) -> float:
    return mean(g.cost_all if every else g.cost for g in run.values())


def _cost_claim(claim: CostClaim | None, runs: Mapping[str, Mapping[str, Graded]]) -> str:
    if claim is None:
        return ""
    mine, theirs = _mean_cost(runs[claim.label]), _mean_cost(runs[claim.against])
    met = "met" if mine <= claim.ratio * theirs else "not met"
    limit = (
        "" if claim.ratio == 1 else f", limit {claim.ratio:g} × that = ${claim.ratio * theirs:.4f}"
    )
    return f"{claim.label} ${mine:.4f} vs {claim.against} ${theirs:.4f}{limit}: **{met}**"


def _mcnemar(first: Sequence[bool], second: Sequence[bool]) -> tuple[int, int, float]:
    """Discordant pairs (first only, second only) and the exact two-sided p-value."""
    b = sum(x and not y for x, y in zip(first, second, strict=True))
    c = sum(y and not x for x, y in zip(first, second, strict=True))
    n = b + c
    if n == 0:
        return b, c, 1.0
    tail = sum(math.comb(n, i) for i in range(min(b, c) + 1)) / 2**n
    return b, c, min(1.0, 2 * tail)


def _wilson(hits: int, n: int) -> tuple[float, float]:
    """The 95% Wilson interval for a proportion."""
    if n == 0:
        return 0.0, 1.0
    z = 1.959964
    p = hits / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, centre - half), min(1.0, centre + half)


# The report -------------------------------------------------------------------------


def analyze(design: Design, root: Path, data: Path) -> str:
    """Load every run the design names under ``root`` and write the Markdown report."""
    runs: dict[str, dict[str, Graded]] = {}
    for spec in design.runs:
        loaded = load_run(design, spec, root, data)
        if loaded is not None:
            runs[spec.label] = loaded
    outcomes = [_decide(h, runs, design) for h in design.hypotheses]
    one_sided = f"{1 - 2 * design.alpha:.0%}"
    lines = [
        "# M3 analysis",
        "",
        f"Conversations: {len(design.conversations)} ({', '.join(design.conversations)}). "
        f"Types: {', '.join(design.types)}.",
        f"Primary judge {design.primary[0]} ({design.primary[1]}); secondary "
        f"{design.secondary[0]} ({design.secondary[1]}).",
        f"Paired cluster bootstrap over conversations, {design.resamples:,} resamples, seed "
        f"`{design.seed}`; each hypothesis decided at one-sided α = {design.alpha:g} "
        f"(L and U: the {one_sided} interval's ends).",
        "",
        "## Hypotheses",
        "",
        "| | Claim | n | Estimate | 95% | L, U | Secondary (95%) | Verdict |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for o in outcomes:
        lines.append(_outcome_row(o))
    notes = [
        f"- **{o.hypothesis.name}.** " + " ".join(extra)
        for o in outcomes
        if (extra := [x for x in (o.cost and f"Cost: {o.cost}.", o.note and f"{o.note}.") if x])
    ]
    if notes:
        lines += ["", *notes]

    lines += _runs_section(design, runs)
    lines += _secondary_section(design, runs)
    return "\n".join([*lines, ""])


def floor_report(design: Design, root: Path, data: Path) -> str:
    """
    The design's first run against each of the others, as Markdown: exploratory.

    Mean scores by type under both judges, and each other run's difference from the first,
    with 95% intervals from the same paired cluster bootstrap the hypotheses use.
    """
    runs: dict[str, dict[str, Graded]] = {}
    for spec in design.runs:
        loaded = load_run(design, spec, root, data)
        if loaded is None:
            raise AnalysisError(f"{spec.label} ({spec.directory}) has not been run")
        runs[spec.label] = loaded
    control = design.runs[0].label
    rows = [(label, ((label, 1.0),)) for label in runs] + [
        (f"{label} − {control}", ((label, 1.0), (control, -1.0)))
        for label in runs
        if label != control
    ]
    lines = [
        "# The no-tools control (exploratory)",
        "",
        f"{len(runs[control])} questions, {len(design.conversations)} conversations. Mean "
        "score, or difference in it, with its 95% interval (cluster bootstrap over",
        f"conversations, {design.resamples:,} resamples). No hypothesis is tested here.",
    ]
    judges: tuple[Literal["primary", "secondary"], ...] = ("primary", "secondary")
    for judge in judges:
        name, shown = design.primary if judge == "primary" else design.secondary
        lines += ["", f"## {judge.capitalize()} judge: {name} ({shown})", ""]
        lines += ["| | all | " + " | ".join(design.types) + " |"]
        lines += ["|---|---|" + "---|" * len(design.types)]
        for label, weights in rows:
            cells: list[str] = []
            for types in (None, *((t,) for t in design.types)):
                row = Hypothesis(label, "", weights, "superiority", types=types)
                values = _contrast(row, runs, design, judge)
                if values is None:
                    cells.append("—")
                    continue
                e = estimate(values, design, f"{design.seed}:floor:{label}:{types}")
                sign = "+" if len(weights) > 1 else ""
                low, high = e.interval(0.95)
                cells.append(f"{e.value:{sign}.3f} [{low:{sign}.3f}, {high:{sign}.3f}]")
            lines.append(f"| {label} | " + " | ".join(cells) + " |")
    lines += _runs_section(design, runs)
    return "\n".join([*lines, ""])


def _fmt(interval: tuple[float, float]) -> str:
    return f"[{interval[0]:+.3f}, {interval[1]:+.3f}]"


def _outcome_row(o: Outcome) -> str:
    h = o.hypothesis
    if o.primary is None:
        return f"| {h.name} | {h.claim} | | | | | | {o.verdict} |"
    second = f"{o.secondary.value:+.3f} {_fmt(o.secondary.interval(0.95))}" if o.secondary else "—"
    bounds = _fmt(o.bounds) if o.bounds else ""
    return (
        f"| {h.name} | {h.claim} | {o.primary.n} | {o.primary.value:+.3f} | "
        f"{_fmt(o.primary.interval(0.95))} | {bounds} | {second} | **{o.verdict}** |"
    )


def _runs_section(design: Design, runs: Mapping[str, Mapping[str, Graded]]) -> list[str]:
    lines = [
        "",
        "## Runs",
        "",
        "| Run | n | Primary mean | Full marks | Secondary mean | Full marks | "
        "$/question | $/question, extraction over 20 | Input tokens | Tool calls | "
        "Trajectory recall | Cut short |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for spec in design.runs:
        run = runs.get(spec.label)
        if run is None:
            lines.append(f"| {spec.label} | not run | | | | | | | | | | |")
            continue
        g = list(run.values())
        second = [x.secondary for x in g if x.secondary is not None]
        recall = [x.result.trajectory_recall for x in g if x.result.trajectory_recall is not None]
        lines.append(
            f"| {spec.label} | {len(g)} | {mean(x.primary for x in g):.3f} | "
            f"{sum(x.primary_full for x in g)} | "
            + (f"{mean(second):.3f} | {sum(s == 1.0 for s in second)} | " if second else "— | — | ")
            + f"${_mean_cost(run):.4f} | ${_mean_cost(run, every=True):.4f} | "
            f"{mean(x.result.answerer.input_tokens for x in g):,.0f} | "
            f"{mean(x.result.answerer.tool_calls for x in g):.1f} | "
            f"{sum(recall)}/{len(recall)} | {sum(x.result.error is not None for x in g)} |"
        )
    lines += ["", "### Mean score by type (primary / secondary)", ""]
    lines += ["| Run | " + " | ".join(design.types) + " |", "|---|" + "---|" * len(design.types)]
    for spec in design.runs:
        run = runs.get(spec.label)
        if run is None:
            continue
        cells: list[str] = []
        for t in design.types:
            g = [x for x in run.values() if x.question_type == t]
            second = [x.secondary for x in g if x.secondary is not None]
            two = f"{mean(second):.3f}" if second else "—"
            cells.append(f"{mean(x.primary for x in g):.3f} / {two}" if g else "")
        lines.append(f"| {spec.label} | " + " | ".join(cells) + " |")
    lines += [
        "",
        "### The judges' agreement",
        "",
        "| Run | Full marks agree | Item-level exact | Kappa |",
        "|---|---|---|---|",
    ]
    for spec in design.runs:
        run = runs.get(spec.label)
        if run is None or any(x.secondary is None for x in run.values()):
            continue
        g = list(run.values())
        agree = sum(x.primary_full == x.secondary_full for x in g)
        items = [
            (a, b)
            for x in g
            if x.secondary_items is not None and len(x.secondary_items) == len(x.primary_items)
            for a, b in zip(x.primary_items, x.secondary_items, strict=True)
        ]
        exact = sum(a == b for a, b in items)
        lines.append(
            f"| {spec.label} | {agree}/{len(g)} | {exact}/{len(items)} | "
            f"{kappa(items) if items else float('nan'):.2f} |"
        )
    return lines


def _secondary_section(design: Design, runs: Mapping[str, Mapping[str, Graded]]) -> list[str]:
    """Pre-registered secondary results: per-type contrasts and McNemar on full marks."""
    lines = [
        "",
        "## Secondary: by type, and full marks",
        "",
        "Not tests of the hypotheses: per-type estimates with 95% intervals (primary judge),",
        "and McNemar's exact test on full marks for each two-run contrast.",
        "",
        "| | Type | n | Estimate | 95% | McNemar (first only / second only, p) |",
        "|---|---|---|---|---|---|",
    ]
    for h in design.hypotheses:
        if any(label not in runs for label in h.labels):
            continue
        for t in h.types or design.types:
            one = replace(h, types=(t,))
            values = _contrast(one, runs, design, "primary")
            assert values is not None
            e = estimate(values, design, f"{design.seed}:{h.name}:{t}")
            test = ""
            if len(h.labels) == 2:
                x, y = (runs[label] for label in h.labels)
                ids = sorted(q for q in x if x[q].question_type == t)
                b, c, p = _mcnemar(
                    [x[q].primary_full for q in ids], [y[q].primary_full for q in ids]
                )
                test = f"{b} / {c}, p = {p:.3f}"
            lines.append(
                f"| {h.name} | {t} | {e.n} | {e.value:+.3f} | {_fmt(e.interval(0.95))} | {test} |"
            )
    return lines


# The hand check ---------------------------------------------------------------------


def draw_handcheck(design: Design, root: Path, data: Path, out: Path) -> int:
    """
    Draw the blind hand-check sample into ``out``: ``sheet.md``, ``grades.csv``, ``key.json``.

    The frame is every (run, question) where the two judges disagree on full marks;
    the draw is :attr:`Design.handcheck_size` of them, seeded, in random order. The
    sheet and the grades file name no run, arm, model or judge score; the key does,
    and is not to be opened until the grades are in. Returns how many were drawn.
    """
    if (out / "key.json").exists():
        raise AnalysisError(f"{out} already holds a draw")
    frame: list[tuple[str, Graded]] = []
    for spec in design.runs:
        run = load_run(design, spec, root, data)
        if run is None:
            continue
        if any(g.secondary is None for g in run.values()):
            raise AnalysisError(f"{spec.label}: the secondary judge has not graded every answer")
        frame += [
            (spec.label, g) for _, g in sorted(run.items()) if g.primary_full != g.secondary_full
        ]
    rng = random.Random(design.handcheck_seed)
    drawn = rng.sample(frame, min(design.handcheck_size, len(frame)))
    out.mkdir(parents=True, exist_ok=True)
    sheet = [
        "# Hand check",
        "",
        "Score every rubric item 0, 0.5 or 1 in `grades.csv`, as BEAM's rubric asks: does",
        "the answer meet the criterion? Do not open `key.json` until every score is in.",
        "",
    ]
    rows: list[list[str]] = []
    key: dict[str, dict[str, object]] = {}
    for number, (label, g) in enumerate(drawn, start=1):
        item = f"H{number:02d}"
        question = beam.load_question(data, g.question_id)
        sheet += [
            f"## {item}",
            "",
            f"**Question:** {question.question}",
            "",
            f"**Reference answer:** {question.answer}",
            "",
            "**Rubric:**",
            "",
            *(f"{i}. {criterion}" for i, criterion in enumerate(question.rubric, start=1)),
            "",
            "**Answer:**",
            "",
            *(f"> {line}" if line else ">" for line in g.result.response.splitlines()),
            "",
        ]
        rows += [[item, str(i), criterion, ""] for i, criterion in enumerate(question.rubric, 1)]
        key[item] = {
            "run": label,
            "question_id": g.question_id,
            "primary": list(g.primary_items),
            "secondary": list(g.secondary_items or ()),
        }
    (out / "sheet.md").write_text("\n".join(sheet))
    with (out / "grades.csv").open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["item", "rubric", "criterion", "score"])
        writer.writerows(rows)
    (out / "key.json").write_text(json.dumps({"frame": len(frame), "items": key}, indent=1))
    return len(drawn)


def score_handcheck(out: Path) -> str:
    """Score both judges against the filled-in ``grades.csv``, as Markdown."""
    key = json.loads((out / "key.json").read_text())
    items: dict[str, dict[str, object]] = key["items"]
    hand: dict[str, list[float]] = {}
    with (out / "grades.csv").open(newline="") as f:
        for row in csv.DictReader(f):
            text = row["score"].strip()
            if text not in {"0", "0.5", "1", "0.0", "1.0"}:
                raise AnalysisError(f"{row['item']} item {row['rubric']}: score {text!r}")
            hand.setdefault(row["item"], []).append(float(text))
    if set(hand) != set(items):
        raise AnalysisError("grades.csv does not cover the items in key.json")
    lines = [
        "# Hand check: the judges against the hand grades",
        "",
        f"{len(items)} answer(s) drawn from {key['frame']} where the judges disagree on "
        "full marks. Intervals are 95% (Wilson).",
        "",
        "| Judge | Full marks match hand | Rubric items match hand |",
        "|---|---|---|",
    ]
    for judge in ("primary", "secondary"):
        full = 0
        exact, total = 0, 0
        for name, entry in items.items():
            scores = [float(s) for s in entry[judge]]  # pyright: ignore[reportUnknownVariableType,reportUnknownArgumentType,reportGeneralTypeIssues]
            mine = hand[name]
            full += (all(s == 1.0 for s in scores)) == (all(s == 1.0 for s in mine))
            if len(scores) == len(mine):
                exact += sum(a == b for a, b in zip(scores, mine, strict=True))
                total += len(mine)
        f_low, f_high = _wilson(full, len(items))
        e_low, e_high = _wilson(exact, total)
        lines.append(
            f"| {judge} | {full}/{len(items)} [{f_low:.2f}, {f_high:.2f}] | "
            f"{exact}/{total} [{e_low:.2f}, {e_high:.2f}] |"
        )
    by_run: dict[str, int] = {}
    for entry in items.values():
        by_run[str(entry["run"])] = by_run.get(str(entry["run"]), 0) + 1
    lines += ["", "Drawn per run: " + ", ".join(f"{k} {v}" for k, v in sorted(by_run.items()))]
    return "\n".join([*lines, ""])
