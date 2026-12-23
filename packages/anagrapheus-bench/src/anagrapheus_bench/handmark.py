"""
A person's marks for the three judges: a blind sheet, and its analysis (_design/08 §17).

:func:`draw_sheet` draws single rubric items from the answers three judges have marked,
taking more of those they disagree on, and writes one self-contained HTML page to mark
them in and, somewhere else, the key. :func:`score_marks` compares each judge with the
exported marks, weighting every item back to the pool it was drawn from. Both were
written before any item was marked.
"""

from __future__ import annotations

import csv
import hashlib
import json
import random
import re
from collections import Counter
from dataclasses import dataclass
from importlib import resources
from itertools import combinations
from typing import TYPE_CHECKING, Final

from pydantic import BaseModel

from anagrapheus_bench import beam
from anagrapheus_bench.analysis import (
    M3,
    AnalysisError,
    Estimate,
    conversation_of,
    weighted_estimate,
)
from anagrapheus_bench.published import DISPUTED
from anagrapheus_bench.rejudge import SYSTEMS, load_marks
from anagrapheus_bench.report import load_results

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence
    from pathlib import Path

__all__ = ["JUDGES", "Key", "KeyItem", "draw_sheet", "read_marks", "score_marks"]

JUDGES: Final = ("gpt-4.1-mini", "Sonnet", "DeepSeek")

#: Items per question type where the judges all agree, and where they do not.
AGREED: Final = 4
SPLIT: Final = 6
SEED: Final = "hand-marking"

#: The interval for a pair of judges: 0.05 over the three pairs.
PAIR_LEVEL: Final = 1 - 0.05 / 3

MARKS: Final[Mapping[str, float]] = {"pass": 1.0, "half": 0.5, "fail": 0.0}
CANT_TELL: Final = "cant_tell"

#: A system's or its maker's name; an answer that holds one is flagged in the key.
_NAMES: Final = re.compile(
    r"hindsight|honcho|mem0|vectorize|plastic labs|anagrapheus|supermemory", re.IGNORECASE
)
#: How the systems' prompts speak of their memory, which may hint at one of them.
_HINTS: Final = re.compile(
    r"\bobservations?\b|\bmemor(?:y|ies)\b|\bthe log\b|\bsession s\d+", re.IGNORECASE
)


class KeyItem(BaseModel):
    """What the sheet does not show about one item."""

    id: str
    system: str
    question_id: str
    #: Which of the question's rubric items, from 0.
    rubric_item: int
    #: Each judge's score, by the names in :data:`JUDGES`.
    scores: dict[str, float]
    split: bool
    #: How many items of the pool this one stands for.
    weight: float
    #: Wording in the answer that names, or may hint at, a system.
    names: list[str]
    hints: list[str]


class Key(BaseModel):
    """The answer key of one sheet."""

    sheet: str
    seed: str
    pool: int
    items: list[KeyItem]


@dataclass(frozen=True)
class _Candidate:
    system: str
    question_id: str
    rubric_item: int
    scores: tuple[float, ...]

    @property
    def split(self) -> bool:
        return len(set(self.scores)) > 1


def _systematic[T](ordered: Sequence[T], n: int, rng: random.Random) -> list[T]:
    """``n`` of ``ordered``, evenly spaced from a random start: each equally likely."""
    if n >= len(ordered):
        return list(ordered)
    step = len(ordered) / n
    start = rng.random() * step
    return [ordered[int(start + i * step)] for i in range(n)]


def draw_sheet(
    root: Path, data: Path, sample: Collection[str], out: Path, key_dir: Path, *, seed: str = SEED
) -> Key:
    """
    Draw the items and write ``out/sheet.html`` and ``key_dir/key.json``.

    The pool is every rubric item of ``sample`` that all three judges marked, without
    the questions on the disputed list. Its strata are question type by whether the
    judges agree; within one, the draw runs evenly through the systems and their
    questions, so an item's weight is its stratum's size over the number drawn.
    """
    sheet_path, key_path = out / "sheet.html", key_dir / "key.json"
    if sheet_path.exists() or key_path.exists():
        raise AnalysisError(f"{sheet_path} or {key_path} is already there")
    rng = random.Random(seed)
    answers: dict[tuple[str, str], str] = {}
    strata: dict[tuple[str, bool], list[_Candidate]] = {}
    kept = [q for q in sample if q not in DISPUTED]
    for label, directory in SYSTEMS:
        marks = load_marks(root, label, directory, sample, third=True)
        for r in load_results(root / directory):
            answers[label, r.question_id] = r.response
        order = sorted(kept)
        rng.shuffle(order)
        for q in order:
            scored = zip(marks.mini[q], marks.sonnet[q], marks.third[q], strict=True)
            for index, scores in enumerate(scored):
                c = _Candidate(label, q, index, scores)
                strata.setdefault((q.split("-")[2], c.split), []).append(c)

    drawn: list[tuple[_Candidate, float]] = []
    for (_, split), pool in sorted(strata.items()):
        chosen = _systematic(pool, SPLIT if split else AGREED, rng)
        drawn += [(c, len(pool) / len(chosen)) for c in chosen]
    rng.shuffle(drawn)

    shown: list[dict[str, str]] = []
    items: list[KeyItem] = []
    for number, (c, weight) in enumerate(drawn, start=1):
        question = beam.load_question(data, c.question_id)
        answer = answers[c.system, c.question_id]
        item = f"R{number:03d}"
        shown.append(
            {
                "id": item,
                "question": question.question,
                "reference": question.answer,
                "criterion": question.rubric[c.rubric_item],
                "answer": answer,
            }
        )
        items.append(
            KeyItem(
                id=item,
                system=c.system,
                question_id=c.question_id,
                rubric_item=c.rubric_item,
                scores=dict(zip(JUDGES, c.scores, strict=True)),
                split=c.split,
                weight=weight,
                names=sorted({m.lower() for m in _NAMES.findall(answer)}),
                hints=sorted({m.lower() for m in _HINTS.findall(answer)}),
            )
        )
    sheet = hashlib.sha256(json.dumps(shown).encode()).hexdigest()[:12]
    key = Key(sheet=sheet, seed=seed, pool=sum(map(len, strata.values())), items=items)
    page = resources.files("anagrapheus_bench").joinpath("handmark.html").read_text("utf-8")
    # "<" is escaped so that no answer can close the script element it sits in.
    payload = json.dumps({"sheet": sheet, "items": shown}).replace("<", "\\u003c")
    out.mkdir(parents=True, exist_ok=True)
    key_dir.mkdir(parents=True, exist_ok=True)
    sheet_path.write_text(page.replace("/*DATA*/", payload), "utf-8")
    key_path.write_text(key.model_dump_json(indent=1), "utf-8")
    return key


def read_marks(path: Path, key: Key) -> dict[str, tuple[str, str]]:
    """The page's export, JSON or CSV: each item's mark ("" if unmarked) and note."""
    if path.suffix == ".json":
        got = json.loads(path.read_text("utf-8"))
        rows = [{**row, "sheet": got["sheet"]} for row in got["marks"]]
    else:
        with path.open(newline="", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
    if {row["sheet"] for row in rows} != {key.sheet}:
        raise AnalysisError(f"{path} is not an export of sheet {key.sheet}")
    marks = {row["id"]: (row["mark"], row["note"]) for row in rows}
    if len(marks) != len(rows) or set(marks) != {i.id for i in key.items}:
        raise AnalysisError(f"{path} does not hold each item of the sheet once")
    if unknown := {m for m, _ in marks.values()} - {*MARKS, CANT_TELL, ""}:
        raise AnalysisError(f"{path} has unknown marks: {sorted(unknown)}")
    return marks


def score_marks(key: Key, marks: Mapping[str, tuple[str, str]]) -> str:
    """How far each judge agrees with the person who marked, as Markdown."""
    given = Counter(mark for mark, _ in marks.values())
    if given[""]:
        raise AnalysisError(f"{given['']} item(s) are not marked yet")
    pairs = [(i, MARKS[marks[i.id][0]]) for i in key.items if marks[i.id][0] in MARKS]
    if not pairs:
        raise AnalysisError("no item has a pass, half or fail")
    split = [(i, hand) for i, hand in pairs if i.split]
    lines = [
        "# The judges against hand marks",
        "",
        f"{len(key.items)} items from a pool of {key.pool}: {given['pass']} pass, "
        f"{given['half']} half, {given['fail']} fail, {given[CANT_TELL]} can't tell (left out). "
        "Every figure is weighted back to the pool. 95% intervals, cluster bootstrap over "
        "conversations, unless said otherwise.",
        "",
        "## Each judge",
        "",
        *_judges(pairs, "all"),
        "",
        "## Pairs of judges",
        "",
        "The difference in how often each gives the hand mark, at the "
        f"{PAIR_LEVEL:.1%} level (0.05 over three pairs). A judge is closer only if it excludes 0.",
        "",
        "| Pair | Difference | |",
        "|---|---|---|",
    ]
    for a, b in combinations(JUDGES, 2):
        gap = _over(
            pairs,
            lambda i, h, a=a, b=b: float(i.scores[a] == h) - float(i.scores[b] == h),
            "pairs",
        )
        low, high = gap.interval(PAIR_LEVEL)
        closer = f"{a} is closer" if low > 0 else f"{b} is closer" if high < 0 else "not separated"
        lines.append(f"| {a} − {b} | {_cell(gap, PAIR_LEVEL, signed=True)} | {closer} |")
    lines += ["", f"## Only where the judges disagree ({len(split)} items)", ""]
    lines += _judges(split, "split") if split else ["None."]
    lines += [
        "",
        "## Judge's mark by hand mark (items, unweighted)",
        "",
        "| Judge | Hand mark | Judge 0 | Judge 0.5 | Judge 1 |",
        "|---|---|---|---|---|",
    ]
    for judge in JUDGES:
        for name, value in MARKS.items():
            row = Counter(i.scores[judge] for i, hand in pairs if hand == value)
            lines.append(f"| {judge} | {name} | {row[0.0]} | {row[0.5]} | {row[1.0]} |")
    return "\n".join([*lines, ""])


type _Pairs = Sequence[tuple[KeyItem, float]]


def _over(pairs: _Pairs, value: Callable[[KeyItem, float], float], seed: str) -> Estimate:
    values = [(conversation_of(i.question_id), value(i, hand), i.weight) for i, hand in pairs]
    return weighted_estimate(values, M3, f"handmark:{seed}")


def _judges(pairs: _Pairs, seed: str) -> list[str]:
    lines = [
        "| Judge | Same as the hand mark | Judge higher | Judge lower | Mean of judge − hand | "
        "Mean distance |",
        "|---|---|---|---|---|---|",
    ]
    for judge in JUDGES:
        same = _over(pairs, lambda i, h, j=judge: float(i.scores[j] == h), seed)
        higher = _over(pairs, lambda i, h, j=judge: float(i.scores[j] > h), seed)
        lower = _over(pairs, lambda i, h, j=judge: float(i.scores[j] < h), seed)
        error = _over(pairs, lambda i, h, j=judge: i.scores[j] - h, seed)
        distance = _over(pairs, lambda i, h, j=judge: abs(i.scores[j] - h), seed)
        cells = [_cell(e) for e in (same, higher, lower)]
        cells += [_cell(error, signed=True), _cell(distance)]
        lines.append(f"| {judge} | " + " | ".join(cells) + " |")
    return lines


def _cell(e: Estimate, level: float = 0.95, *, signed: bool = False) -> str:
    sign = "+" if signed else ""
    low, high = e.interval(level)
    return f"{e.value:{sign}.3f} [{low:{sign}.3f}, {high:{sign}.3f}]"
