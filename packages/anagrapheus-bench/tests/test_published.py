"""Other systems' published answers: read, matched, imported, regraded and compared."""

from __future__ import annotations

import gzip
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

import pytest
from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from anagrapheus_bench import beam, rejudge
from anagrapheus_bench.analysis import AnalysisError
from anagrapheus_bench.beam import Question
from anagrapheus_bench.cli import load_regrades, regrade, replay_regrades
from anagrapheus_bench.dataset import IndexEntry
from anagrapheus_bench.prices import Usage
from anagrapheus_bench.published import (
    DISPUTED,
    VENDORS,
    PublishedAnswer,
    Vendor,
    draw_sample,
    import_run,
    read_published,
)
from anagrapheus_bench.regrade import RegradeConfig, Regraded, regrade_dir
from anagrapheus_bench.report import load_config, load_results
from anagrapheus_bench.run import answer_question

if TYPE_CHECKING:
    from pathlib import Path

    from pydantic_ai.messages import ModelMessage
    from pydantic_ai.models.function import AgentInfo

    from anagrapheus.timeline import PinResolver
    from anagrapheus_bench.tasks import Task

TEXT = "Two  lines,\n\n- *as published*"
RUBRIC = ["first", "second"]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def ask(conversation: int, n: int) -> str:
    return f"What was  number {n} in {conversation}?"


@pytest.fixture
def data(tmp_path: Path) -> Path:
    where = tmp_path / "data"
    (where / "questions").mkdir(parents=True)
    entries: list[IndexEntry] = []
    for c in (1, 2):
        for n in (0, 1):
            question = Question(
                question_id=f"1m-c{c:02d}-abstention-{n}",
                conversation_id=str(c),
                question_type="abstention",
                question=ask(c, n),
                answer="reference",
                rubric=RUBRIC,
                evidence=[],
            )
            path = where / "questions" / f"{question.question_id}.json"
            path.write_text(question.model_dump_json())
            entries.append(
                IndexEntry(
                    question_id=question.question_id,
                    question_type="abstention",
                    abstention=True,
                )
            )
    (where / "index.json").write_text(json.dumps([e.model_dump() for e in entries]))
    return where


def vendor_file(vendor: Vendor, tmp_path: Path) -> Path:
    asked = [(c, ask(c, n)) for c in (1, 2) for n in (0, 1)]
    nuggets = [{"score": 1.0}, {"score": 0.5}]
    if vendor == "hindsight":
        path = tmp_path / "h.json.gz"
        meta = {"rubric": RUBRIC, "question_category": "abstention"}
        results = [
            {"query": q, "answer": TEXT, "score": 0.75, "meta": {**meta, "conversation_id": str(c)}}
            for c, q in asked
        ]
        path.write_bytes(gzip.compress(json.dumps({"results": results}).encode()))
        return path
    path = tmp_path / f"{vendor}.json"
    if vendor == "honcho":
        rows = [
            {
                "conversation_id": str(c),
                "question_results": [
                    {
                        "question": q.replace("  ", " ").upper(),
                        "rubric": RUBRIC,
                        "actual_response": TEXT,
                        "score": 0.75,
                        # One answer's item scores are a string in the published file.
                        "nugget_scores": nuggets if c == 1 else "broken",
                    }
                ],
            }
            for c, q in asked
        ]
        path.write_text(json.dumps({"detailed_results": rows}))
        return path
    evaluations = [
        {
            "conversation_idx": c - 1,
            "question": q,
            "rubric": RUBRIC,
            "cutoff_results": {
                "top_200": {"generated_answer": TEXT, "score": 0.75, "nugget_scores": nuggets}
            },
        }
        for c, q in asked
    ]
    path.write_text(json.dumps({"evaluations": evaluations}))
    return path


@pytest.mark.parametrize("vendor", VENDORS)
def test_each_file_imports_with_the_answers_unchanged(
    vendor: Vendor, data: Path, tmp_path: Path
) -> None:
    answers = read_published(vendor, vendor_file(vendor, tmp_path))
    out = tmp_path / "run"
    assert import_run(vendor, answers, data, out, answerer="m", judge="j") == 4
    results = load_results(out)
    assert {r.response for r in results} == {TEXT}
    assert {r.score for r in results} == {0.75}
    assert load_config(out).model == f"{vendor}:m"
    if vendor == "honcho":
        assert [r.rubric_scores for r in results] == [[1.0, 0.5]] * 2 + [None] * 2
    with pytest.raises(FileExistsError):
        import_run(vendor, answers, data, out, answerer="m", judge="j")


def test_a_partial_or_mismatched_import_is_refused(data: Path, tmp_path: Path) -> None:
    answers = read_published("mem0", vendor_file("mem0", tmp_path))
    bad: list[tuple[list[PublishedAnswer], str]] = [
        (answers[:-1], "3 of 4"),
        ([*answers, answers[0]], "two answers"),
        ([answers[0]._replace(rubric=["other"]), *answers[1:]], "different rubric"),
        ([answers[0]._replace(conversation_id="9"), *answers[1:]], "no such question"),
    ]
    for given, message in bad:
        with pytest.raises(ValueError, match=message):
            import_run("mem0", given, data, tmp_path / "bad", answerer="m", judge="j")
    assert not (tmp_path / "bad").exists()


def test_the_sample_is_fixed_and_balanced() -> None:
    ids = [f"1m-c{c:02d}-{t}-{n}" for c in range(1, 9) for t in ("x", "y") for n in (0, 1)]
    drawn = draw_sample(ids, 5, "s")
    assert drawn == draw_sample(list(reversed(ids)), 5, "s")
    assert drawn != draw_sample(ids, 5, "t")
    assert [sum(f"-{t}-" in q for q in drawn) for t in ("x", "y")] == [5, 5]
    assert len(DISPUTED) == 22


@pytest.mark.anyio
async def test_a_subset_is_regraded_as_written_and_the_rest_later(
    data: Path, tmp_path: Path
) -> None:
    out = tmp_path / "run"
    answers = read_published("mem0", vendor_file("mem0", tmp_path))
    import_run("mem0", answers, data, out, answerer="m", judge="j")
    seen: list[str] = []

    def judge(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen.append("".join(str(p.content) for p in messages[0].parts))  # pyright: ignore[reportAttributeAccessIssue,reportUnknownMemberType,reportUnknownArgumentType]
        return ModelResponse(parts=[TextPart('{"score": 0.5}')])

    def models(name: str) -> FunctionModel:
        return FunctionModel(judge)

    config = RegradeConfig.new("judge", {}, judge_input="verbatim")
    first = ["1m-c01-abstention-0"]
    assert len(await regrade(config, data, out, models=models, only=first)) == 1
    assert len(seen) == 2
    assert all(TEXT in prompt for prompt in seen)
    assert len(await regrade(config, data, out, models=models)) == 3
    assert len(load_regrades(regrade_dir(out, "judge"))) == 4
    seen.clear()
    assert await replay_regrades(data, out, "judge", models=models) == (4, [])
    assert seen == []
    with pytest.raises(ValueError, match="not in"):
        await regrade(config, data, out, models=models, only=["nope"])


@pytest.mark.anyio
async def test_published_answers_are_never_run(data: Path, tmp_path: Path) -> None:
    out = tmp_path / "run"
    answers = read_published("mem0", vendor_file("mem0", tmp_path))
    import_run("mem0", answers, data, out, answerer="m", judge="j")
    nothing = cast("PinResolver", None)
    with pytest.raises(ValueError, match="regrade"):
        await answer_question(cast("Task", None), load_config(out), nothing, nothing)


@dataclass(frozen=True)
class Given:
    """What each judge gives every answer of a system."""

    mini: list[float]
    sonnet: list[float]
    third: list[float]


def test_the_report_tells_a_change_of_order_from_noise(
    data: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    systems = (("Hindsight", "h"), ("Mem0", "m"), ("Arm A", "a"))
    monkeypatch.setattr(rejudge, "SYSTEMS", systems)
    root = tmp_path / "runs"
    answers = read_published("mem0", vendor_file("mem0", tmp_path))
    given = {
        "h": Given([1.0, 1.0], [0.0, 0.5], [0.0, 0.5]),
        "m": Given([0.0, 1.0], [1.0, 0.5], [1.0, 0.5]),
        "a": Given([0.0, 1.0], [0.0, 1.0], [1.0, 1.0]),
    }
    for where, marks in given.items():
        out = root / where
        import_run("mem0", answers, data, out, answerer="m", judge="j")
        for judge, items in (
            (beam.JUDGE, marks.mini),
            (beam.PRIMARY_JUDGE, marks.sonnet),
            (rejudge.THIRD_JUDGE, marks.third),
        ):
            results = regrade_dir(out, judge) / "results"
            results.mkdir(parents=True)
            for r in load_results(out):
                graded = Regraded(
                    question_id=r.question_id,
                    question_type=r.question_type,
                    abstention=True,
                    score=sum(items) / 2,
                    correct=False,
                    rubric_scores=items,
                    judge_reply="",
                    judge=Usage(),
                    seconds=0,
                )
                (results / f"{r.question_id}.json").write_text(graded.model_dump_json())
    sample = [r.question_id for r in load_results(root / "a")]
    page = rejudge.rejudge_report(root, sample)
    rows = {line.split(" | ")[0]: line for line in page.split("## By type")[0].splitlines()}
    assert "**changes**" in rows["| Hindsight − Mem0"]  # +0.5 under one, −0.5 under the other
    assert rows["| Mem0 − Arm A"].endswith("| same |")
    assert "third judge" not in page
    third = rejudge.rejudge_report(root, sample, third=True).split("## A third judge")[1]
    assert "Lowest mean kappa with the other two: gpt-4.1-mini." in third
    assert "| Hindsight − Mem0 | -0.500 [-0.500, -0.500] separated | + − − |" in third
    assert "DeepSeek less Sonnet: +0.500 [+0.500, +0.500]" in third
    old = page.split("## BEAM's old rule")[1]
    assert "| Hindsight | 1.000 | +0.000 | 0.000 | -0.250 |" in old
    with pytest.raises(AnalysisError, match="no grade"):
        (regrade_dir(root / "m", beam.JUDGE) / "results" / f"{sample[0]}.json").unlink()
        rejudge.rejudge_report(root, sample)
