"""The blind hand-marking sheet: a fixed, weighted draw, nothing given away, and its scoring."""

from __future__ import annotations

import csv
import json
import re
from collections import Counter
from typing import TYPE_CHECKING

import pytest

from anagrapheus_bench import handmark
from anagrapheus_bench.analysis import M3, AnalysisError, estimate, weighted_estimate
from anagrapheus_bench.beam import Question
from anagrapheus_bench.handmark import JUDGES, Key, KeyItem, draw_sheet, read_marks, score_marks
from anagrapheus_bench.published import DISPUTED
from anagrapheus_bench.rejudge import Marks
from anagrapheus_bench.run import QuestionResult

if TYPE_CHECKING:
    from collections.abc import Collection
    from pathlib import Path

TYPES = ("abstention", "summarization")
QUESTIONS = [f"1m-c{c:02d}-{t}-{n}" for c in range(1, 7) for t in TYPES for n in (0, 1)]
SYSTEMS = (("Honcho", "h"), ("Mem0", "m"))
ANSWER = "Mem0 says </script><b>hi</b> from memory"


@pytest.fixture
def drawn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Key]:
    data = tmp_path / "data"
    (data / "questions").mkdir(parents=True)
    for q in QUESTIONS:
        question = Question(
            question_id=q,
            conversation_id=q[4:6],
            question_type=q.split("-")[2],
            question=f"question of {q[4:6]}",
            answer="reference",
            rubric=["first", "second", "third"],
            evidence=[],
        )
        (data / "questions" / f"{q}.json").write_text(question.model_dump_json())

    def marks(
        root: Path, label: str, directory: str, sample: Collection[str], *, third: bool
    ) -> Marks:
        same = dict.fromkeys(sample, (1.0, 0.0, 1.0))
        return Marks({}, same, dict.fromkeys(sample, (1.0, 0.5, 1.0)), {}, same)

    def results(out: Path) -> list[QuestionResult]:
        return [
            QuestionResult.model_construct(question_id=q, response=ANSWER, error=None)
            for q in QUESTIONS
        ]

    monkeypatch.setattr(handmark, "SYSTEMS", SYSTEMS)
    monkeypatch.setattr(handmark, "load_marks", marks)
    monkeypatch.setattr(handmark, "load_results", results)
    key = draw_sheet(tmp_path, data, QUESTIONS, tmp_path / "sheet", tmp_path / "key")
    again = draw_sheet(tmp_path, data, QUESTIONS, tmp_path / "sheet2", tmp_path / "key2")
    assert again == key
    with pytest.raises(AnalysisError, match="already"):
        draw_sheet(tmp_path, data, QUESTIONS, tmp_path / "sheet", tmp_path / "key")
    return tmp_path, key


def test_the_draw_is_balanced_and_its_weights_add_up_to_the_pool(drawn: tuple[Path, Key]) -> None:
    _, key = drawn
    strata = Counter((i.question_id.split("-")[2], i.split) for i in key.items)
    assert strata == {(t, s): 6 if s else 4 for t in TYPES for s in (True, False)}
    kept = [q for q in QUESTIONS if q not in DISPUTED]
    assert len(kept) < len(QUESTIONS)
    assert key.pool == 2 * len(kept) * 3
    assert {i.question_id for i in key.items} <= set(kept)
    assert sum(i.weight for i in key.items) == pytest.approx(key.pool)
    assert Counter(i.system for i in key.items) == {"Honcho": 10, "Mem0": 10}
    assert len({(i.system, i.question_id, i.rubric_item) for i in key.items}) == 20
    assert key.items[0].names == ["mem0"]
    assert key.items[0].hints == ["memory"]


def test_the_page_is_self_contained_and_gives_nothing_away(drawn: tuple[Path, Key]) -> None:
    root, key = drawn
    page = (root / "sheet" / "sheet.html").read_text()
    found = re.search(r'<script type="application/json" id="data">(.*?)</script>', page, re.DOTALL)
    assert found is not None
    held = json.loads(found[1])
    assert held["sheet"] == key.sheet
    assert held["items"][0]["answer"] == ANSWER
    assert {k for i in held["items"] for k in i} == {
        "id",
        "question",
        "reference",
        "criterion",
        "answer",
    }
    assert not re.search(r"https?://|<script src|<link|1m-c\d\d", page)
    for told in ("Honcho", "Sonnet", "DeepSeek", "gpt-4", "disagree"):
        assert told not in page
    assert not (root / "sheet" / "key.json").exists()


def test_both_exports_read_the_same_and_others_are_refused(drawn: tuple[Path, Key]) -> None:
    root, key = drawn
    rows = [{"id": i.id, "mark": "half", "note": 'a "note",\nof two lines'} for i in key.items]
    as_json, as_csv = root / "m.json", root / "m.csv"
    as_json.write_text(json.dumps({"sheet": key.sheet, "marks": rows}))
    with as_csv.open("w", newline="") as f:
        writer = csv.DictWriter(f, ["sheet", "id", "mark", "note"], quoting=csv.QUOTE_ALL)
        writer.writeheader()
        writer.writerows({"sheet": key.sheet, **r} for r in rows)
    assert read_marks(as_json, key) == read_marks(as_csv, key)
    for bad, message in (
        ({"sheet": "other", "marks": rows}, "not an export"),
        ({"sheet": key.sheet, "marks": rows[1:]}, "each item"),
        ({"sheet": key.sheet, "marks": [{**rows[0], "mark": "maybe"}, *rows[1:]]}, "unknown"),
    ):
        as_json.write_text(json.dumps(bad))
        with pytest.raises(AnalysisError, match=message):
            read_marks(as_json, key)


def test_judges_are_scored_by_weight_with_the_direction_of_their_errors() -> None:
    def item(n: int, scores: tuple[float, float, float], weight: float) -> KeyItem:
        return KeyItem(
            id=f"R{n}",
            system="Mem0",
            question_id=f"1m-c{n:02d}-abstention-0",
            rubric_item=0,
            scores=dict(zip(JUDGES, scores, strict=True)),
            split=len(set(scores)) > 1,
            weight=weight,
            names=[],
            hints=[],
        )

    # On the heavy items all agree with the hand mark; on the light ones only Sonnet does.
    items = [item(n, (1.0, 1.0, 1.0), 3.0) for n in range(1, 11)]
    items += [item(n, (1.0, 0.0, 0.5), 1.0) for n in range(11, 21)]
    key = Key(sheet="s", seed="s", pool=40, items=items)
    marks = {i.id: ("fail" if i.split else "pass", "") for i in items}
    page = score_marks(key, marks)
    every, split = page.split("## Only where the judges disagree (10 items)")
    assert "| gpt-4.1-mini | 0.750 [" in every
    assert "| Sonnet | 1.000 [1.000, 1.000] | 0.000 [0.000, 0.000]" in every
    assert "Sonnet is closer" in every
    assert "| +0.500 [+0.500, +0.500] | 0.500 [0.500, 0.500] |" in split
    assert "| gpt-4.1-mini | fail | 0 | 0 | 10 |" in split
    marks["R1"] = ("cant_tell", "")
    assert "1 can't tell" in score_marks(key, marks)
    marks["R1"] = ("", "")
    with pytest.raises(AnalysisError, match="not marked yet"):
        score_marks(key, marks)


def test_equal_weights_give_the_registered_estimate() -> None:
    values = [(str(n % 5), float(n % 3)) for n in range(40)]
    weighted = weighted_estimate([(c, v, 2.0) for c, v in values], M3, "s")
    plain = estimate(values, M3, "s")
    assert weighted.value == pytest.approx(plain.value)
    assert weighted.interval(0.95) == pytest.approx(plain.interval(0.95))
