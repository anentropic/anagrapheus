"""
Published BEAM answers under two judges: the exploratory analysis (_design/08 §17).

:func:`rejudge_report` compares four systems (three vendors' published answers and our arm
A) as each vendor marked itself, as gpt-4.1-mini marks them and as Sonnet does on a fixed
sample, both judges reading BEAM's unmodified prompt. It was written before any of the
grades it reads existed. It decides no registered hypothesis.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from itertools import combinations
from statistics import mean
from typing import TYPE_CHECKING, Final

from anagrapheus_bench import beam
from anagrapheus_bench.analysis import M3, AnalysisError, Estimate, conversation_of, estimate
from anagrapheus_bench.published import DISPUTED
from anagrapheus_bench.regrade import Regraded, kappa, regrade_dir
from anagrapheus_bench.report import load_results

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence
    from pathlib import Path

    from anagrapheus_bench.run import QuestionResult

__all__ = ["SYSTEMS", "THIRD_JUDGE", "Marks", "load_marks", "rejudge_report"]

#: The judge added while the other two were marking.
THIRD_JUDGE: Final = "openrouter:deepseek/deepseek-v4.1-flash-1214"

#: The systems by run directory; the vendors' runs hold the vendors' own grades.
SYSTEMS: Final[tuple[tuple[str, str], ...]] = (
    ("Hindsight", "pub-hindsight"),
    ("Honcho", "pub-honcho"),
    ("Mem0", "pub-mem0"),
    ("Arm A", "x-a-deepseek-flash-all-types"),
)
ARM_A: Final = "Arm A"

#: The interval for a pair of systems: 0.05 over the six pairs.
PAIR_LEVEL: Final = 1 - 0.05 / 6

type Items = tuple[float, ...]
type Pairs = Sequence[tuple[str, float]]


@dataclass(frozen=True)
class Marks:
    """One system's rubric item scores by question id, from each judge."""

    #: The vendor's own score per question (it has no item scores for every answer).
    published: Mapping[str, float]
    mini: Mapping[str, Items]
    sonnet: Mapping[str, Items]
    #: Sonnet with the registered prompt (arm A only).
    registered: Mapping[str, Items]
    #: The third judge, when asked for.
    third: Mapping[str, Items]


def _score(items: Items) -> float:
    return mean(items) if items else 0.0


def _halves_dropped(question_id: str, items: Items) -> float:
    """The score under BEAM's evaluator before 2026-08-31, which cut 0.5 to 0 (int())."""
    if "-event_ordering-" in question_id:  # it never cut these
        return _score(items)
    return _score(tuple(float(int(s)) for s in items))


def load_marks(
    root: Path, label: str, directory: str, sample: Collection[str], *, third: bool = False
) -> Marks:
    """What each judge gave the answers in run ``directory``, checked to be complete."""
    out = root / directory
    results = {r.question_id: r for r in load_results(out)}

    def items(judge: str, wanted: Collection[str]) -> dict[str, Items]:
        where = regrade_dir(out, judge) / "results"
        found: dict[str, Items] = {}
        for question_id in wanted:
            # An answer cut short scores 0 and never reaches a judge.
            if results[question_id].error is not None:
                found[question_id] = ()
                continue
            path = where / f"{question_id}.json"
            if not path.exists():
                raise AnalysisError(f"{label}: {question_id} has no grade from {judge}")
            graded = Regraded.model_validate_json(path.read_text())
            found[question_id] = tuple(graded.rubric_scores or ())
        return found

    ours = label == ARM_A
    return Marks(
        published={} if ours else {q: r.score for q, r in results.items()},
        mini=items(beam.JUDGE, results),
        sonnet=items(beam.PRIMARY_JUDGE, sample),
        registered={q: _items(results[q]) for q in sample} if ours else {},
        third=items(THIRD_JUDGE, sample) if third else {},
    )


def _items(result: QuestionResult) -> Items:
    return () if result.error is not None else tuple(result.rubric_scores or ())


def _over(ids: Collection[str], value: Callable[[str], float], seed: str) -> Estimate:
    """The mean of ``value`` over ``ids``, bootstrapped over their conversations."""
    pairs: Pairs = [(conversation_of(q), value(q)) for q in sorted(ids)]
    return estimate(pairs, M3, f"rejudge:{seed}")


def _cell(e: Estimate, *, signed: bool = False, level: float = 0.95) -> str:
    sign = "+" if signed else ""
    low, high = e.interval(level)
    return f"{e.value:{sign}.3f} [{low:{sign}.3f}, {high:{sign}.3f}]"


def rejudge_report(root: Path, sample: Collection[str], *, third: bool = False) -> str:
    """
    The whole comparison, as Markdown, on ``sample`` and on every shared question.

    ``third`` adds :data:`THIRD_JUDGE`'s part of it.
    """
    systems = {
        label: load_marks(root, label, where, sample, third=third) for label, where in SYSTEMS
    }
    shared = sorted(systems[ARM_A].mini)
    kept = [q for q in sample if q not in DISPUTED]
    lines = [
        "# Published BEAM-1M answers under two judges (exploratory)",
        "",
        f"Both judges read BEAM's unmodified prompt. Sample: {len(sample)} questions, "
        f"{len(sample) // 10} per type. All: the {len(shared)} held-out questions arm A "
        "answered. 95% intervals, cluster bootstrap over conversations.",
        "",
        f"## The sample ({len(sample)} questions)",
        "",
        *_judges_table(systems, sample, "sample"),
        "",
        f"## All {len(shared)} shared questions, gpt-4.1-mini",
        "",
        *_mini_table(systems, shared),
        "",
        "## Pairs of systems",
        "",
        "The order of a pair is said to change only if the judges give the difference opposite",
        f"signs and the {PAIR_LEVEL:.1%} interval of their disagreement (0.05 over six pairs)",
        "excludes 0. Separated: that judge's own interval at the same level excludes 0.",
        "",
        *_pairs_table(systems, sample, shared),
        "",
        "## By type, the sample (published / gpt-4.1-mini / Sonnet)",
        "",
        *_types_table(systems, sample),
        "",
        "## The two judges, item by item, on the sample",
        "",
        *_agreement_table(systems, sample),
        "",
        "## BEAM's old rule, a half counted as 0 (sample)",
        "",
        *_halves_table(systems, sample),
        "",
        "## The prompt's effect, arm A, Sonnet (sample)",
        "",
        *_prompt_lines(systems[ARM_A], sample),
        "",
        f"## Without the disputed questions ({len(kept)} of {len(sample)})",
        "",
        "Less those on supermemory's list, which we have not verified.",
        "",
        *_judges_table(systems, kept, "kept"),
        "",
        *_pairs_table(systems, kept, [q for q in shared if q not in DISPUTED]),
    ]
    if third:
        lines += ["", "## A third judge, DeepSeek V4.1 Flash (sample)", ""]
        lines += _third_lines(systems, sample)
    return "\n".join([*lines, ""])


def _third_lines(systems: Mapping[str, Marks], ids: Collection[str]) -> list[str]:
    judges: dict[str, Callable[[Marks], Mapping[str, Items]]] = {
        "gpt-4.1-mini": lambda m: m.mini,
        "Sonnet": lambda m: m.sonnet,
        "DeepSeek": lambda m: m.third,
    }
    others = [(name, of) for name, of in judges.items() if name != "DeepSeek"]
    lines = ["| System | DeepSeek | − gpt-4.1-mini | − Sonnet |", "|---|---|---|---|"]
    for label, m in systems.items():
        cells = [_cell(_over(ids, lambda q, m=m: _score(m.third[q]), "third"))]
        for _, of in others:
            gap = _over(ids, lambda q, m=m, of=of: _score(m.third[q]) - _score(of(m)[q]), "third")
            cells.append(_cell(gap, signed=True))
        lines.append(f"| {label} | " + " | ".join(cells) + " |")

    lines += ["", "| Pair | DeepSeek | Signs: gpt-4.1-mini, Sonnet, DeepSeek |", "|---|---|---|"]
    for (a, x), (b, y) in combinations(systems.items(), 2):
        gaps = [
            _over(ids, lambda q, x=x, y=y, of=of: _score(of(x)[q]) - _score(of(y)[q]), "third")
            for of in judges.values()
        ]
        last = gaps[-1]
        lines.append(
            f"| {a} − {b} | {_cell(last, signed=True, level=PAIR_LEVEL)}"
            f"{' separated' if _separated(last) else ''} | "
            + " ".join("+" if g.value > 0 else "−" if g.value < 0 else "0" for g in gaps)
            + " |"
        )

    lines += ["", "| Judges | " + " | ".join(systems) + " | All |"]
    lines.append("|---|" + "---|" * (len(systems) + 1))
    met: dict[str, list[float]] = {name: [] for name in judges}
    for (a, of_a), (b, of_b) in combinations(judges.items(), 2):
        every: list[tuple[float, float]] = []
        cells: list[str] = []
        for m in systems.values():
            items = [p for q in ids for p in zip(of_a(m)[q], of_b(m)[q], strict=True)]
            every += items
            cells.append(_agreement(items))
        met[a].append(kappa(every))
        met[b].append(kappa(every))
        lines.append(f"| {a}, {b} | " + " | ".join([*cells, _agreement(every)]) + " |")
    outlier = min(met, key=lambda name: mean(met[name]))
    lines += ["", f"Agreement, then kappa. Lowest mean kappa with the other two: {outlier}.", ""]

    ours = systems[ARM_A]
    vendors = [m for label, m in systems.items() if label != ARM_A]

    def lead(of: Callable[[Marks], Mapping[str, Items]], q: str) -> float:
        return _score(of(ours)[q]) - mean(_score(of(m)[q]) for m in vendors)

    for name, of in others:
        gap = _over(ids, lambda q, of=of: lead(judges["DeepSeek"], q) - lead(of, q), "third")
        lines.append(
            f"- Arm A's lead over the vendors' mean, DeepSeek less {name}: "
            f"{_cell(gap, signed=True)}"
        )
    return lines


def _agreement(items: Sequence[tuple[float, float]]) -> str:
    same = sum(a == b for a, b in items) / len(items)
    return f"{same:.1%}, {kappa(items):.2f}"


def _judges_table(systems: Mapping[str, Marks], ids: Collection[str], seed: str) -> list[str]:
    lines = [
        "| System | Published | gpt-4.1-mini | Sonnet | Sonnet − gpt-4.1-mini |",
        "|---|---|---|---|---|",
    ]
    for label, m in systems.items():
        own = _cell(_over(ids, m.published.__getitem__, seed)) if m.published else "—"
        mini = _over(ids, lambda q, m=m: _score(m.mini[q]), seed)
        sonnet = _over(ids, lambda q, m=m: _score(m.sonnet[q]), seed)
        gap = _over(ids, lambda q, m=m: _score(m.sonnet[q]) - _score(m.mini[q]), seed)
        lines.append(
            f"| {label} | {own} | {_cell(mini)} | {_cell(sonnet)} | {_cell(gap, signed=True)} |"
        )
    return lines


def _mini_table(systems: Mapping[str, Marks], ids: Collection[str]) -> list[str]:
    lines = [
        "| System | Published | gpt-4.1-mini | gpt-4.1-mini − published | All 700, gpt-4.1-mini |",
        "|---|---|---|---|---|",
    ]
    for label, m in systems.items():
        mini = _cell(_over(ids, lambda q, m=m: _score(m.mini[q]), "all"))
        if not m.published:
            lines.append(f"| {label} | — | {mini} | — | — |")
            continue
        own = _cell(_over(ids, m.published.__getitem__, "all"))
        gap = _over(ids, lambda q, m=m: _score(m.mini[q]) - m.published[q], "all")
        every = mean(_score(items) for items in m.mini.values())
        lines.append(f"| {label} | {own} | {mini} | {_cell(gap, signed=True)} | {every:.3f} |")
    return lines


def _pairs_table(
    systems: Mapping[str, Marks], sample: Collection[str], shared: Collection[str]
) -> list[str]:
    lines = [
        f"| Pair | gpt-4.1-mini, all {len(shared)} | gpt-4.1-mini, sample | Sonnet, sample | "
        "Sonnet's difference − gpt-4.1-mini's | Order |",
        "|---|---|---|---|---|---|",
    ]
    for (a, x), (b, y) in combinations(systems.items(), 2):
        every = _over(shared, lambda q, x=x, y=y: _score(x.mini[q]) - _score(y.mini[q]), "p")
        mini = _over(sample, lambda q, x=x, y=y: _score(x.mini[q]) - _score(y.mini[q]), "p")
        sonnet = _over(sample, lambda q, x=x, y=y: _score(x.sonnet[q]) - _score(y.sonnet[q]), "p")
        moved = _over(
            sample,
            lambda q, x=x, y=y: (
                _score(x.sonnet[q]) - _score(y.sonnet[q]) - _score(x.mini[q]) + _score(y.mini[q])
            ),
            "p",
        )
        flips = mini.value * sonnet.value < 0
        order = "same"
        if flips:
            order = "**changes**" if _separated(moved) else "flips, within noise"
        cells = [
            _cell(e, signed=True, level=PAIR_LEVEL) + (" separated" if _separated(e) else "")
            for e in (every, mini, sonnet)
        ]
        lines.append(
            f"| {a} − {b} | "
            + " | ".join(cells)
            + f" | {_cell(moved, signed=True, level=PAIR_LEVEL)} | {order} |"
        )
    return lines


def _separated(e: Estimate) -> bool:
    low, high = e.interval(PAIR_LEVEL)
    return low > 0 or high < 0


def _types_table(systems: Mapping[str, Marks], ids: Collection[str]) -> list[str]:
    lines = ["| Type | " + " | ".join(systems) + " |", "|---|" + "---|" * len(systems)]
    for kind in sorted({q.split("-")[2] for q in ids}):
        these = [q for q in ids if q.split("-")[2] == kind]
        cells: list[str] = []
        for m in systems.values():
            own = f"{mean(m.published[q] for q in these):.2f}" if m.published else "—"
            mini = mean(_score(m.mini[q]) for q in these)
            sonnet = mean(_score(m.sonnet[q]) for q in these)
            cells.append(f"{own} / {mini:.2f} / {sonnet:.2f}")
        lines.append(f"| {kind} | " + " | ".join(cells) + " |")
    return lines


def _agreement_table(systems: Mapping[str, Marks], ids: Collection[str]) -> list[str]:
    lines = [
        "| System | Items | Same score | Kappa | gpt-4.1-mini higher | Sonnet higher | "
        "Halves, gpt-4.1-mini | Halves, Sonnet |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for label, m in systems.items():
        items = [p for q in ids for p in zip(m.mini[q], m.sonnet[q], strict=True)]
        n = len(items)
        mini, sonnet = Counter(a for a, _ in items), Counter(b for _, b in items)
        lines.append(
            f"| {label} | {n} | {sum(a == b for a, b in items) / n:.1%} | {kappa(items):.2f} | "
            f"{sum(a > b for a, b in items) / n:.1%} | {sum(b > a for a, b in items) / n:.1%} | "
            f"{mini[0.5] / n:.1%} | {sonnet[0.5] / n:.1%} |"
        )
    return lines


def _halves_table(systems: Mapping[str, Marks], ids: Collection[str]) -> list[str]:
    lines = [
        "| System | gpt-4.1-mini | Change | Sonnet | Change |",
        "|---|---|---|---|---|",
    ]
    for label, m in systems.items():
        cells: list[str] = []
        for marks in (m.mini, m.sonnet):
            old = mean(_halves_dropped(q, marks[q]) for q in ids)
            cells += [f"{old:.3f}", f"{old - mean(_score(marks[q]) for q in ids):+.3f}"]
        lines.append(f"| {label} | " + " | ".join(cells) + " |")
    return lines


def _prompt_lines(m: Marks, ids: Collection[str]) -> list[str]:
    shown = _over(ids, lambda q: _score(m.registered[q]), "prompt")
    plain = _over(ids, lambda q: _score(m.sonnet[q]), "prompt")
    gap = _over(ids, lambda q: _score(m.registered[q]) - _score(m.sonnet[q]), "prompt")
    return [
        f"- With the question and reference answer, whitespace collapsed: {_cell(shown)}",
        f"- BEAM's prompt, the answer as written: {_cell(plain)}",
        f"- Difference: {_cell(gap, signed=True)}",
    ]
