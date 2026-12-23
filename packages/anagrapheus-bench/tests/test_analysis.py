"""M3's pre-registered analysis: decisions, loading checks and the blind hand check."""

from __future__ import annotations

import csv
import json
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from anagrapheus_bench import analysis
from anagrapheus_bench.analysis import (
    AnalysisError,
    Design,
    Hypothesis,
    RunSpec,
    analyze,
    draw_handcheck,
    floor_report,
    score_handcheck,
)
from anagrapheus_bench.beam import Question
from anagrapheus_bench.extract import Extracted, beliefs_dir
from anagrapheus_bench.prices import Usage
from anagrapheus_bench.regrade import Regraded, regrade_dir
from anagrapheus_bench.run import QuestionResult, RunConfig

if TYPE_CHECKING:
    from pathlib import Path

CHEAP = "openrouter:deepseek/deepseek-v4.1-flash"
CONVERSATIONS = ("02", "03", "04", "06")
TYPES = ("knowledge_update", "temporal_reasoning")
PRIMARY = ("primary-judge", "context")
SECONDARY = ("secondary-judge", "verbatim")

DESIGN = Design(
    runs=(
        RunSpec("A-cheap", "a", "A", CHEAP),
        RunSpec("B-cheap", "b", "B", CHEAP),
        RunSpec("C-cheap", "c", "C", CHEAP),
    ),
    hypotheses=(
        Hypothesis(
            "H1",
            "B beats A",
            (("B-cheap", 1.0), ("A-cheap", -1.0)),
            "superiority",
            cost=analysis.CostClaim("B-cheap", 1.0, "A-cheap"),
        ),
        Hypothesis("H4", "A beats C", (("A-cheap", 1.0), ("C-cheap", -1.0)), "superiority"),
    ),
    conversations=CONVERSATIONS,
    types=TYPES,
    primary=PRIMARY,  # pyright: ignore[reportArgumentType]
    secondary=SECONDARY,  # pyright: ignore[reportArgumentType]
    extractor="extractor-model",
    resamples=500,
)


def question_ids() -> list[str]:
    return [f"1m-c{c}-{t}-{i}" for c in CONVERSATIONS for t in TYPES for i in (0, 1)]


def prepare_data(data: Path) -> None:
    (data / "questions").mkdir(parents=True)
    for qid in [*question_ids(), "1m-c01-knowledge_update-0", "1m-c02-abstention-0"]:
        conversation, kind = qid.split("-")[1][1:], qid.split("-")[2]
        question = Question(
            question_id=qid,
            conversation_id=conversation,
            question_type=kind,
            question=f"What about {qid}?",
            answer=f"reference for {qid}",
            rubric=["first criterion", "second criterion"],
            evidence=[1],
        )
        (data / "questions" / f"{qid}.json").write_text(question.model_dump_json())
    where = beliefs_dir(data, "extractor-model", "v2")
    where.mkdir(parents=True)
    for conversation in CONVERSATIONS:
        extracted = Extracted(
            conversation_id=conversation,
            extractor="extractor-model",
            instructions="v2",
            created="2026-12-07",
            chunks=1,
            messages=1,
            facts=1,
            dropped=0,
            entities=1,
            beliefs=1,
            usage=Usage(cost_usd=0.06),
            seconds=1.0,
        )
        (where / f"{conversation}.json").write_text(extracted.model_dump_json())


def write_run(
    root: Path,
    spec: RunSpec,
    primary: dict[str, list[float]],
    secondary: dict[str, list[float]] | None,
    **config: object,
) -> None:
    out = root / spec.directory
    (out / "results").mkdir(parents=True)
    fields: dict[str, object] = {
        "benchmark": "beam",
        "arm": spec.arm,
        "model": spec.model,
        "judge": PRIMARY[0],
        "judge_input": PRIMARY[1],
        "types": list(TYPES),
        "per_type": None,
        "seed": "m3",
        "conversations": [c.lstrip("0") for c in CONVERSATIONS],
        "prices": {},
        "created": "2026-12-07",
    }
    if spec.extracts:
        fields |= {"extractor": "extractor-model", "instructions": "v2"}
    fields |= config
    (out / "config.json").write_text(RunConfig.model_validate(fields).model_dump_json())
    for qid, items in primary.items():
        score = sum(items) / len(items)
        result = QuestionResult(
            question_id=qid,
            question_type=qid.split("-")[2],
            abstention=False,
            arm="A",
            response=f"An answer about {qid}\n\nin two paragraphs",
            score=score,
            correct=score == 1.0,
            rubric_scores=items,
            judge_reply="",
            answerer=Usage(cost_usd=0.005, input_tokens=1000, tool_calls=3),
            judge=Usage(),
            evidence=[1],
            seen=[1],
            seconds=1.0,
        )
        (out / "results" / f"{qid}.json").write_text(result.model_dump_json())
    if secondary is not None:
        where = regrade_dir(out, *SECONDARY)  # pyright: ignore[reportArgumentType]
        (where / "results").mkdir(parents=True)
        for qid, items in secondary.items():
            score = sum(items) / len(items)
            regraded = Regraded(
                question_id=qid,
                question_type=qid.split("-")[2],
                abstention=False,
                score=score,
                correct=score == 1.0,
                rubric_scores=items,
                judge_reply="",
                judge=Usage(),
                seconds=1.0,
            )
            (where / "results" / f"{qid}.json").write_text(regraded.model_dump_json())


def every(items: list[float]) -> dict[str, list[float]]:
    return dict.fromkeys(question_ids(), items)


@pytest.fixture
def dirs(tmp_path: Path) -> tuple[Path, Path]:
    data, root = tmp_path / "data", tmp_path / "runs"
    prepare_data(data)
    root.mkdir()
    return data, root


def test_a_clear_win_is_supported_and_missing_runs_are_not_run(dirs: tuple[Path, Path]) -> None:
    data, root = dirs
    a, b, _ = DESIGN.runs
    write_run(root, a, every([1.0, 0.0]), every([1.0, 0.0]))
    write_run(root, b, every([1.0, 1.0]), every([1.0, 1.0]))
    page = analyze(DESIGN, root, data)
    h1 = next(line for line in page.splitlines() if line.startswith("| H1 |"))
    assert "| 16 | +0.500 |" in h1
    assert "**supported**" in h1
    assert "| H4 | A beats C | | | | | | not run |" in page
    # B pays 0.06 / 6 for extraction on top of the same answering cost.
    assert "B-cheap $0.0150 vs A-cheap $0.0050: **not met**" in page
    assert "| B-cheap | 16 | 1.000 | 16 | 1.000 | 16 | $0.0150 | $0.0080 |" in page


def test_the_secondary_judge_can_hold_back_a_win(dirs: tuple[Path, Path]) -> None:
    data, root = dirs
    a, b, _ = DESIGN.runs
    write_run(root, a, every([1.0, 0.0]), every([1.0, 1.0]))
    write_run(root, b, every([1.0, 1.0]), every([1.0, 0.0]))
    h1 = next(line for line in analyze(DESIGN, root, data).splitlines() if "| H1 |" in line)
    assert "**inconclusive**" in h1
    # Without the secondary grades a primary win is incomplete, not supported.
    for spec in (a, b):
        target = regrade_dir(root / spec.directory, *SECONDARY)  # pyright: ignore[reportArgumentType]
        for path in (target / "results").iterdir():
            path.unlink()
    h1 = next(line for line in analyze(DESIGN, root, data).splitlines() if "| H1 |" in line)
    assert "**incomplete**" in h1


def test_a_loss_is_contradicted(dirs: tuple[Path, Path]) -> None:
    data, root = dirs
    a, b, _ = DESIGN.runs
    write_run(root, a, every([1.0, 1.0]), every([1.0, 1.0]))
    write_run(root, b, every([0.0, 0.0]), every([0.0, 0.0]))
    h1 = next(line for line in analyze(DESIGN, root, data).splitlines() if "| H1 |" in line)
    assert "**contradicted**" in h1


def test_runs_must_match_the_design(dirs: tuple[Path, Path]) -> None:
    data, root = dirs
    a, _, _ = DESIGN.runs
    write_run(root, a, every([1.0, 1.0]), None, model="openrouter:qwen/qwen3.7-flash")
    with pytest.raises(AnalysisError, match="model: 'openrouter:qwen/qwen3.7-flash'"):
        analyze(DESIGN, root, data)


def test_an_unfinished_run_is_refused(dirs: tuple[Path, Path]) -> None:
    data, root = dirs
    a, _, _ = DESIGN.runs
    answers = every([1.0, 1.0])
    del answers[question_ids()[0]]
    write_run(root, a, answers, None)
    with pytest.raises(AnalysisError, match="15/16 answered, 1 missing"):
        analyze(DESIGN, root, data)


def test_primary_grades_can_come_from_a_regrade(dirs: tuple[Path, Path]) -> None:
    data, root = dirs
    a, b, _ = DESIGN.runs
    # Runs graded by the secondary judge, with the primary judge as their regrade.
    flipped = replace(DESIGN, primary=SECONDARY, secondary=PRIMARY)  # pyright: ignore[reportArgumentType]
    write_run(root, a, every([1.0, 0.0]), every([1.0, 0.0]))
    write_run(root, b, every([1.0, 1.0]), every([1.0, 1.0]))
    h1 = next(line for line in analyze(flipped, root, data).splitlines() if "| H1 |" in line)
    assert "**supported**" in h1


def test_decisions() -> None:
    superiority = Hypothesis("H", "", (), "superiority")
    assert analysis._verdict(superiority, 0.01, 0.2, 0.1) == "supported"  # pyright: ignore[reportPrivateUsage]
    assert analysis._verdict(superiority, 0.01, 0.2, -0.1) == "inconclusive"  # pyright: ignore[reportPrivateUsage]
    assert analysis._verdict(superiority, -0.01, 0.2, 0.1) == "inconclusive"  # pyright: ignore[reportPrivateUsage]
    assert analysis._verdict(superiority, -0.2, -0.01, 0.1) == "contradicted"  # pyright: ignore[reportPrivateUsage]
    noninferior = Hypothesis("H", "", (), "non-inferiority", margin=0.05)
    assert analysis._verdict(noninferior, -0.04, 0.1, -0.02) == "supported"  # pyright: ignore[reportPrivateUsage]
    assert analysis._verdict(noninferior, -0.06, 0.1, 0.0) == "inconclusive"  # pyright: ignore[reportPrivateUsage]
    assert analysis._verdict(noninferior, -0.2, -0.06, 0.0) == "contradicted"  # pyright: ignore[reportPrivateUsage]
    equivalent = Hypothesis("H", "", (), "equivalence", margin=0.05)
    assert analysis._verdict(equivalent, -0.04, 0.04, None) == "supported"  # pyright: ignore[reportPrivateUsage]
    assert analysis._verdict(equivalent, -0.04, 0.06, None) == "inconclusive"  # pyright: ignore[reportPrivateUsage]
    assert analysis._verdict(equivalent, 0.06, 0.2, None) == "contradicted"  # pyright: ignore[reportPrivateUsage]


def test_statistics() -> None:
    assert analysis._mcnemar([True] * 5, [False] * 5) == (5, 0, 0.0625)  # pyright: ignore[reportPrivateUsage]
    assert analysis._mcnemar([True, False], [True, False]) == (0, 0, 1.0)  # pyright: ignore[reportPrivateUsage]
    low, high = analysis._wilson(8, 10)  # pyright: ignore[reportPrivateUsage]
    assert (round(low, 3), round(high, 3)) == (0.49, 0.943)
    clusters = [(1.0, 2), (3.0, 2)]
    draws = analysis._bootstrap(clusters, 1000, "seed")  # pyright: ignore[reportPrivateUsage]
    assert draws == analysis._bootstrap(clusters, 1000, "seed")  # pyright: ignore[reportPrivateUsage]
    assert set(draws) == {0.5, 1.0, 1.5}
    assert analysis._percentile([0.0, 1.0, 2.0], 0.25) == 0.5  # pyright: ignore[reportPrivateUsage]


def test_m3_design_is_the_registered_one() -> None:
    design = analysis.M3
    assert len(design.conversations) == 32
    assert not set(design.conversations) & set(analysis.DEV_CONVERSATIONS)
    assert design.alpha * len(design.hypotheses) == pytest.approx(0.05)
    assert [h.name for h in design.hypotheses] == ["H1", "H2", "H3", "H4", "H5"]
    labels = {spec.label for spec in design.runs}
    assert all(set(h.labels) <= labels for h in design.hypotheses)


def test_handcheck_is_blind_and_scores_both_judges(dirs: tuple[Path, Path], tmp_path: Path) -> None:
    data, root = dirs
    a, b, _ = DESIGN.runs
    ids = question_ids()
    # A: the judges disagree on full marks for the first four questions only.
    a_secondary = every([1.0, 1.0]) | dict.fromkeys(ids[:4], [1.0, 0.0])
    write_run(root, a, every([1.0, 1.0]), a_secondary)
    write_run(root, b, every([1.0, 0.0]), every([1.0, 0.0]))
    out = tmp_path / "handcheck"
    small = replace(DESIGN, handcheck_size=3)
    assert draw_handcheck(small, root, data, out) == 3
    with pytest.raises(AnalysisError, match="already holds a draw"):
        draw_handcheck(small, root, data, out)

    sheet = (out / "sheet.md").read_text()
    assert "## H01" in sheet
    assert "reference for 1m-c" in sheet
    for leak in ("A-cheap", "B-cheap", CHEAP, "primary-judge", "secondary-judge"):
        assert leak not in sheet
    key = json.loads((out / "key.json").read_text())
    assert key["frame"] == 4
    assert all(item["run"] == "A-cheap" for item in key["items"].values())

    # Grade every item full marks: the primary judge agrees on full marks every time.
    with (out / "grades.csv").open(newline="") as f:
        rows = list(csv.DictReader(f))
    for row in rows:
        row["score"] = "1"
    with (out / "grades.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["item", "rubric", "criterion", "score"])
        writer.writeheader()
        writer.writerows(rows)
    page = score_handcheck(out)
    assert "| primary | 3/3 " in page
    assert "| secondary | 0/3 " in page
    assert "Drawn per run: A-cheap 3" in page

    rows[0]["score"] = ""
    with (out / "grades.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["item", "rubric", "criterion", "score"])
        writer.writeheader()
        writer.writerows(rows)
    with pytest.raises(AnalysisError, match="score ''"):
        score_handcheck(out)


def test_a_cut_short_answer_scores_zero_without_a_secondary_grade(
    dirs: tuple[Path, Path],
) -> None:
    data, root = dirs
    a, b, _ = DESIGN.runs
    cut = question_ids()[0]
    write_run(root, a, every([1.0, 0.0]), every([1.0, 0.0]))
    write_run(root, b, every([1.0, 1.0]), every([1.0, 1.0]))
    # B's first answer was cut short: its result scores 0 and no regrade holds it.
    out = root / b.directory
    path = out / "results" / f"{cut}.json"
    result = QuestionResult.model_validate_json(path.read_text())
    cut_short = result.model_copy(
        update={"error": "cut short", "score": 0.0, "correct": False, "rubric_scores": None}
    )
    path.write_text(cut_short.model_dump_json())
    (regrade_dir(out, *SECONDARY) / "results" / f"{cut}.json").unlink()  # pyright: ignore[reportArgumentType]
    page = analyze(DESIGN, root, data)
    assert "| B-cheap | 16 | 0.938 | 15 | 0.938 | 15 |" in page
    assert "| 1 |" in next(line for line in page.splitlines() if line.startswith("| B-cheap | 16"))


def test_the_floor_report_gives_differences_and_no_verdict(dirs: tuple[Path, Path]) -> None:
    data, root = dirs
    control = RunSpec("no tools", "none", "none", CHEAP)
    a, b, _ = DESIGN.runs
    design = replace(DESIGN, runs=(control, a, b), hypotheses=())
    write_run(root, control, every([0.0, 0.0]), every([0.5, 0.0]))
    write_run(root, a, every([1.0, 0.0]), every([1.0, 0.0]))
    with pytest.raises(AnalysisError, match="has not been run"):
        floor_report(design, root, data)
    write_run(root, b, every([1.0, 1.0]), every([1.0, 1.0]))
    page = floor_report(design, root, data)
    first, second = page.split("## Secondary judge")
    assert "| no tools | 0.000 [0.000, 0.000] |" in first
    assert "| B-cheap − no tools | +1.000 [+1.000, +1.000] |" in first
    assert "| A-cheap − no tools | +0.250 [+0.250, +0.250] |" in second
    assert "supported" not in page
    assert analysis.FLOOR.conversations == analysis.M3.conversations
