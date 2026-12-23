"""BEAM offline: prepare, the conversation log, rubric grading, record and replay."""

from __future__ import annotations

import json
import sqlite3
from typing import TYPE_CHECKING

import pytest
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.settings import ModelSettings

from anagrapheus.timeline import SQLiteEventStore
from anagrapheus_bench import beam
from anagrapheus_bench.cli import load_regrades, regrade, replay_regrades, replay_run, run
from anagrapheus_bench.dataset import read_index, select
from anagrapheus_bench.extract import (
    beliefs_dir,
    coverage,
    extract,
    load_extracted,
    replay_extraction,
)
from anagrapheus_bench.judge import OFFICIAL_JUDGE
from anagrapheus_bench.prices import Price
from anagrapheus_bench.regrade import RegradeConfig, agreement, regrade_dir
from anagrapheus_bench.report import load_results
from anagrapheus_bench.run import (
    QuestionResult,
    RunConfig,
    build_types,
    record_question,
    replay_question,
)
from anagrapheus_bench.tasks import (
    ANSWER_INSTRUCTIONS,
    MIN_THINKING_TOKENS,
    BeamTask,
    judge_input,
    judge_settings,
    load_task,
)

if TYPE_CHECKING:
    from pathlib import Path

    from pydantic_ai.models import Model


def message(id_: int, role: str, content: str, anchor: str | None = None) -> dict[str, object]:
    return {
        "id": id_,
        "role": role,
        "content": content,
        "index": None,
        "question_type": None,
        "time_anchor": anchor,
    }


PROBING = {
    "knowledge_update": [
        {
            "question": "What is the deadline for my language detection module?",
            "answer": "March 18, 2024",
            "source_chat_ids": {"original_info": [0], "updated_info": [2]},
            "rubric": ["LLM response should state: March 18, 2024"],
        }
    ],
    "temporal_reasoning": [
        {
            "question": "How many days between the API deadline and the sprint review?",
            "answer": "7 days",
            "source_chat_ids": {"first_event": [2], "second_event": [99]},
            "rubric": ["LLM response should state: 7 days", "LLM response should state: dates"],
        }
    ],
    "abstention": [
        {
            "question": "What did my manager say about it?",
            "ideal_response": "There is no information about that.",
            "rubric": ["Based on the provided chat, there is no information"],
        }
    ],
}

ROW: dict[str, object] = {
    "conversation_id": "3",
    "chat": [
        [
            message(0, "user", "The module is due March 15, 2024. ->-> 1,1", "March-01-2024"),
            message(1, "assistant", "Noted: March 15."),
        ],
        [
            message(
                2,
                "user",
                "Moved the deadline to March 18, 2024 ->-> 2,(N/A, but)\nThanks",
                "March-10-2024",
            ),
            message(3, "assistant", "Updated."),
        ],
    ],
    "probing_questions": repr(PROBING),
}

#: Batch 1 is seqs 1-3 (session start, two messages), batch 2 is seqs 4-6.
SEQ = {0: 2, 1: 3, 2: 5, 3: 6}

calls: dict[str, int] = {}


def _returned(messages: list[ModelMessage]) -> bool:
    last = messages[-1]
    return isinstance(last, ModelRequest) and any(isinstance(p, ToolReturnPart) for p in last.parts)


def answerer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    calls["answerer"] = calls.get("answerer", 0) + 1
    if _returned(messages):
        return ModelResponse(parts=[TextPart("March 18, 2024 (updated on 2024-03-10).")])
    return ModelResponse(parts=[ToolCallPart("search", {"query": "deadline"})])


def judge(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    calls["judge"] = calls.get("judge", 0) + 1
    first = messages[0]
    assert isinstance(first, ModelRequest)
    prompt = next(str(p.content) for p in first.parts if isinstance(p, UserPromptPart))
    score = 1.0 if "March 18" in prompt.split("RESPONSE TO EVALUATE")[0] else 0.5
    return ModelResponse(parts=[TextPart(f'```json\n{{"score": {score}, "reason": "x"}}\n```')])


FUNCTIONS = {"answerer": answerer, "judge": judge}


def models(name: str) -> Model:
    return FunctionModel(FUNCTIONS[name])


def config(**changes: object) -> RunConfig:
    fields: dict[str, object] = {
        "benchmark": "beam",
        "arm": "A",
        "model": "answerer",
        "retriever": None,
        "judge": "judge",
        "types": list(beam.MAIN_TYPES),
        "per_type": None,
        "seed": "test",
        "prices": {"answerer": Price(input=1e-6, output=2e-6)},
    }
    fields.update(changes)
    return RunConfig.new(**fields)  # pyright: ignore[reportArgumentType]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def data(tmp_path: Path) -> Path:
    out = tmp_path / "beam"
    beam.prepare([ROW], out, build_types(), tier="t")
    return out


def test_conversation_is_dated_by_batch_and_loses_markers() -> None:
    conversation = beam.conversation_of(ROW)
    assert [b.date.date().isoformat() for b in conversation.batches] == [
        "2024-03-01",
        "2024-03-10",
    ]
    texts = [m.content for b in conversation.batches for m in b.messages]
    assert texts[0] == "The module is due March 15, 2024."
    assert texts[2] == "Moved the deadline to March 18, 2024\nThanks"
    assert not any("->->" in text for text in texts)


def test_prepare_maps_evidence_to_seqs(data: Path) -> None:
    entries = read_index(data)
    assert {e.question_id for e in entries} == {
        "t-c03-knowledge_update-0",
        "t-c03-temporal_reasoning-0",
        "t-c03-abstention-0",
    }
    assert {e.conversation_id for e in entries} == {"3"}
    assert [e.question_id for e in select(entries, types=["abstention"])] == ["t-c03-abstention-0"]
    update = beam.load_question(data, "t-c03-knowledge_update-0")
    assert update.evidence == [SEQ[0], SEQ[2]]
    assert update.answer == "March 18, 2024"
    # An id the chat does not hold maps to nothing.
    assert beam.load_question(data, "t-c03-temporal_reasoning-0").evidence == [SEQ[2]]
    abstention = beam.load_question(data, "t-c03-abstention-0")
    assert abstention.abstention
    assert abstention.evidence == []


def test_conversation_log_opens_read_only(data: Path) -> None:
    path = beam.conversation_path(data, "3")
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT seq, session_id FROM memory_messages ORDER BY seq").fetchall()
        assert [tuple(r) for r in rows] == [(2, "s001"), (3, "s001"), (5, "s002"), (6, "s002")]
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("DELETE FROM memory_messages")
    finally:
        conn.close()


def test_judge_template_is_beams() -> None:
    prompt = beam.judge_prompt("LLM response should state: 7 days", "It is 7 days.")
    assert "RUBRIC CRITERION (what to check): LLM response should state: 7 days" in prompt
    assert "RESPONSE TO EVALUATE: It is 7 days." in prompt
    assert prompt.startswith("\nYou are an expert evaluator")


@pytest.mark.parametrize(
    ("reply", "score"),
    [
        ('{"score": 1.0, "reason": "ok"}', 1.0),
        ('```json\n{\n  "score": 0.5,\n  "reason": "partly"\n}\n```', 0.5),
        ('{"score": "0.0", "reason": "no"}', 0.0),
    ],
)
def test_score_of(reply: str, score: float) -> None:
    assert beam.score_of(reply) == score


def test_score_of_refuses_nonsense() -> None:
    with pytest.raises(ValueError, match="no score"):
        beam.score_of("I think it is fine")
    with pytest.raises(ValueError, match="not 0, 0.5 or 1"):
        beam.score_of('{"score": 0.7}')


@pytest.mark.anyio
async def test_record_then_replay_offline(data: Path, tmp_path: Path) -> None:
    task = load_task("beam", data, "t-c03-temporal_reasoning-0")
    assert isinstance(task, BeamTask)
    assert task.prompt() == f"Question: {PROBING['temporal_reasoning'][0]['question']}"
    log = tmp_path / "q.db"
    calls.clear()
    recorded = await record_question(task, config(), log, models=models)
    # The judge saw two rubric items; the second scores 0.5 in this fake.
    assert recorded.rubric_scores == [0.5, 0.5]
    assert recorded.score == 0.5
    assert not recorded.correct
    assert recorded.judge.requests == 2
    assert recorded.evidence == [SEQ[2]]
    assert recorded.trajectory_recall

    store = SQLiteEventStore(log)
    events = list(store.read())
    store.close()
    # The log holds pins, not the conversation.
    assert {e.envelope.namespace for e in events}.isdisjoint({"memory"})
    calls.clear()
    replayed = await replay_question(task, config(), events, models=models)
    assert calls == {}
    assert replayed.model_dump(exclude={"seconds"}) == recorded.model_dump(exclude={"seconds"})


@pytest.mark.anyio
async def test_full_marks_count_as_correct(data: Path, tmp_path: Path) -> None:
    task = load_task("beam", data, "t-c03-knowledge_update-0")
    result = await record_question(task, config(), tmp_path / "q.db", models=models)
    assert result.rubric_scores == [1.0]
    assert result.correct


def test_results_from_before_scores_still_load() -> None:
    raw: dict[str, object] = {
        "question_id": "q",
        "question_type": "knowledge-update",
        "abstention": False,
        "arm": "A",
        "response": "x",
        "correct": True,
        "judge_reply": "yes",
        "answerer": {},
        "judge": {},
        "evidence": [],
        "seen": [],
        "seconds": 1.0,
    }
    assert QuestionResult.model_validate(raw).score == 1.0


def strict_judge(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    calls["strict_judge"] = calls.get("strict_judge", 0) + 1
    return ModelResponse(parts=[TextPart('{"score": 0.0, "reason": "strict"}')])


FUNCTIONS["strict_judge"] = strict_judge


@pytest.mark.anyio
async def test_regrade_grades_the_same_answers_and_replays(data: Path, tmp_path: Path) -> None:
    out = tmp_path / "run"
    out.mkdir()
    run_config = config(types=["knowledge_update", "temporal_reasoning"])
    (out / "config.json").write_text(run_config.model_dump_json())
    await run(run_config, data, out, models=models)

    second = RegradeConfig.new("strict_judge", {"strict_judge": Price(input=1e-6, output=1e-6)})
    calls.clear()
    regraded = await regrade(second, data, out, models=models)
    # Only the second judge was asked: one call per rubric item (1 + 2), no answering.
    assert calls == {"strict_judge": 3}
    assert {r.question_id: r.rubric_scores for r in regraded} == {
        "t-c03-knowledge_update-0": [0.0],
        "t-c03-temporal_reasoning-0": [0.0, 0.0],
    }
    assert all(r.judge.cost_usd > 0 for r in regraded)
    assert await regrade(second, data, out, models=models) == []  # resumes

    where = regrade_dir(out, "strict_judge", "flat")
    assert where.name == "strict_judge-flat"
    report = agreement(
        load_results(out), load_regrades(where), first="judge", second="strict_judge"
    )
    assert "2 answer(s) graded by both" in report
    assert "Exact agreement 0/3" in report
    assert "| t-c03-knowledge_update-0 | 1.00 | 0.00 |" in report

    calls.clear()
    assert await replay_regrades(data, out, "strict_judge", "flat", models=models) == (2, [])
    assert calls == {}


def test_judge_settings_suit_claude() -> None:
    lme = ModelSettings(temperature=0, max_tokens=10)
    assert judge_settings("openrouter:openai/gpt-4o-2024-08-06", lme) == lme
    assert judge_settings("openrouter:anthropic/claude-sonnet-5.5", lme) == {
        "max_tokens": MIN_THINKING_TOKENS
    }
    assert judge_settings("anthropic:claude-opus-5-5", beam.JUDGE_SETTINGS) == {}


def test_kappa_and_agreement_on_nothing() -> None:
    assert "Nothing to compare yet" in agreement([], [], first="a", second="b")


def extractor(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    calls["extractor"] = calls.get("extractor", 0) + 1
    request = messages[-1]
    assert isinstance(request, ModelRequest)
    prompt = next(str(p.content) for p in request.parts if isinstance(p, UserPromptPart))
    facts: list[dict[str, object]] = []
    for seq, value in ((SEQ[0], "2024-03-15"), (SEQ[2], "2024-03-18")):
        if f"[seq {seq}]" in prompt:
            facts.append(
                {
                    "seq": seq,
                    "subject": "module",
                    "attribute": "deadline",
                    "value": value,
                    "update": seq == SEQ[2],
                }
            )
    return ModelResponse(
        parts=[ToolCallPart(info.output_tools[0].name, {"attrs": facts, "dids": []})]
    )


FUNCTIONS["extractor"] = extractor


@pytest.mark.anyio
async def test_extract_copies_the_conversation_and_replays(data: Path, tmp_path: Path) -> None:
    original = beam.conversation_path(data, "3").read_bytes()
    calls.clear()
    done = await extract(data, "3", "extractor", Price(input=1e-6, output=1e-6), models=models)
    assert calls == {"extractor": 2}  # one chunk per session
    assert (done.messages, done.facts, done.beliefs, done.entities) == (2, 2, 1, 2)
    assert done.usage.cost_usd > 0
    assert beam.conversation_path(data, "3").read_bytes() == original
    assert load_extracted(data, "extractor", "3") == done

    page = coverage(data, "extractor", "3", beam.MAIN_TYPES)
    assert "2/2 question(s) have a belief" in page
    assert "attr(module, deadline): '2024-03-15'@2 → '2024-03-18'@5 (update)" in page
    assert "uncovered" not in page
    assert "abstention" not in page

    calls.clear()
    assert await replay_extraction(data, "3", "extractor", tmp_path / "r.db", models=models)
    assert calls == {}


def answerer_b(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    calls["answerer_b"] = calls.get("answerer_b", 0) + 1
    assert {t.name for t in info.function_tools} == {
        "search_beliefs",
        "read_belief",
        "search",
        "read_session",
        "sql",
    }
    if _returned(messages):
        last = messages[-1]
        assert isinstance(last, ModelRequest)
        returned = next(p for p in last.parts if isinstance(p, ToolReturnPart))
        assert "2024-03-18" in returned.model_response_str()
        return ModelResponse(parts=[TextPart("March 18, 2024 (updated on 2024-03-10).")])
    return ModelResponse(parts=[ToolCallPart("search_beliefs", {"query": "deadline"})])


FUNCTIONS["answerer_b"] = answerer_b


@pytest.mark.anyio
async def test_arm_b_reads_the_extraction_and_replays(data: Path, tmp_path: Path) -> None:
    await extract(data, "3", "extractor", Price(input=1e-6, output=1e-6), models=models)
    extraction = beliefs_dir(data, "extractor") / "03.db"
    before = extraction.read_bytes()
    b = config(arm="B", model="answerer_b", extractor="extractor", instructions="v2")
    task = load_task("beam", data, "t-c03-knowledge_update-0")
    log = tmp_path / "q.db"
    calls.clear()
    recorded = await record_question(task, b, log, models=models)
    assert calls == {"answerer_b": 2, "judge": 1}
    assert recorded.arm == "B"
    assert recorded.correct
    # The belief tools showed both statements' messages: both evidence turns were seen.
    assert {SEQ[0], SEQ[2]} <= set(recorded.seen)
    assert extraction.read_bytes() == before

    store = SQLiteEventStore(log)
    events = list(store.read())
    store.close()
    calls.clear()
    replayed = await replay_question(task, b, events, models=models)
    assert calls == {}
    assert replayed.model_dump(exclude={"seconds"}) == recorded.model_dump(exclude={"seconds"})


def test_arm_b_is_configured_for_beam_only() -> None:
    with pytest.raises(ValueError, match="arm B needs an extractor"):
        config(arm="B")
    with pytest.raises(ValueError, match="BEAM only"):
        config(arm="B", benchmark="longmemeval", extractor="extractor", instructions="v2")
    with pytest.raises(ValueError, match="only it takes them"):
        config(extractor="extractor", instructions="v2")


def test_select_by_conversation(data: Path) -> None:
    entries = read_index(data)
    assert len(select(entries, types=["knowledge_update"], conversations=["03"])) == 1
    assert select(entries, types=["knowledge_update"], conversations=["4"]) == []


def test_judge_input() -> None:
    answer = "**What the record shows**\n\n- 120ms first\n- then  95ms\n\nAnswer: 95ms"
    assert judge_input(answer, "verbatim") == answer
    assert (
        judge_input(answer, "flat")
        == "**What the record shows** - 120ms first - then 95ms Answer: 95ms"
    )


def multiline_answerer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    return ModelResponse(parts=[TextPart("Checked.\n\n**Answer:**\n\nMarch 18, 2024")])


def line_judge(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    first = messages[0]
    assert isinstance(first, ModelRequest)
    prompt = next(str(p.content) for p in first.parts if isinstance(p, UserPromptPart))
    shown = prompt.split("RESPONSE TO EVALUATE: ")[1].split("\n")[0]
    # Full marks only if the whole answer is on the response's own line.
    score = 1.0 if "March 18" in shown else 0.0
    return ModelResponse(parts=[TextPart(f'{{"score": {score}, "reason": "x"}}')])


FUNCTIONS["multiline_answerer"] = multiline_answerer
FUNCTIONS["line_judge"] = line_judge


@pytest.mark.anyio
@pytest.mark.parametrize(("shown", "score"), [("flat", 1.0), ("verbatim", 0.0)])
async def test_the_judge_is_shown_the_answer_as_configured(
    data: Path, tmp_path: Path, shown: str, score: float
) -> None:
    task = load_task("beam", data, "t-c03-knowledge_update-0")
    run_config = config(model="multiline_answerer", judge="line_judge", judge_input=shown)
    result = await record_question(task, run_config, tmp_path / "q.db", models=models)
    assert result.score == score
    # The stored response is the answer as written, whatever the judge was shown.
    assert result.response == "Checked.\n\n**Answer:**\n\nMarch 18, 2024"


def test_configs_from_before_judge_input_are_verbatim() -> None:
    raw = json.loads(config().model_dump_json())
    del raw["judge_input"]
    assert RunConfig.model_validate(raw).judge_input == "verbatim"
    assert config().judge_input == "flat"
    old: dict[str, object] = {"judge": "j", "prices": {}, "created": "x"}
    assert RegradeConfig.model_validate(old).judge_input == "verbatim"


def test_context_adds_question_and_reference_only() -> None:
    plain = beam.judge_prompt("LLM response should state: 7 days", "It is 7 days.")
    context = beam.JudgeContext("How many days between them?", "7 days")
    shown = beam.judge_prompt("LLM response should state: 7 days", "It is 7 days.", context)
    added = [line for line in shown.splitlines() if line not in plain.splitlines()]
    assert added == [
        "- QUESTION: How many days between them?",
        "- REFERENCE ANSWER (context for reading the criterion; score the criterion only): 7 days",
    ]
    assert [line for line in plain.splitlines() if line not in shown.splitlines()] == []


@pytest.mark.anyio
async def test_context_regrade_shows_the_judge_the_question(data: Path, tmp_path: Path) -> None:
    seen: list[str] = []

    def peeking_judge(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        first = messages[0]
        assert isinstance(first, ModelRequest)
        seen.append(next(str(p.content) for p in first.parts if isinstance(p, UserPromptPart)))
        return ModelResponse(parts=[TextPart('{"score": 1.0, "reason": "x"}')])

    FUNCTIONS["peeking_judge"] = peeking_judge
    task = load_task("beam", data, "t-c03-knowledge_update-0")
    run_config = config(judge="peeking_judge", judge_input="context")
    await record_question(task, run_config, tmp_path / "q.db", models=models)
    assert "- QUESTION: What is the deadline for my language detection module?" in seen[0]
    assert "score the criterion only): March 18, 2024" in seen[0]
    assert "RESPONSE TO EVALUATE: March 18, 2024 (updated on 2024-03-10)." in seen[0]
    assert regrade_dir(tmp_path, "j", "context").name == "j-context"


def test_run_defaults_to_the_primary_judge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from anagrapheus_bench import cli

    def no_prices(models: list[str], *, batch: bool = False) -> dict[str, Price]:
        return {}

    monkeypatch.setattr(cli, "fetch_prices", no_prices)

    def configured(*argv: str) -> RunConfig:
        out = tmp_path / str(len(list(tmp_path.iterdir())))
        args = cli._parser().parse_args(["run", str(out), "--arm", "A", "--model", "m", *argv])  # pyright: ignore[reportPrivateUsage]
        return cli._config(args, out)  # pyright: ignore[reportPrivateUsage]

    beam_run = configured("--benchmark", "beam")
    assert (beam_run.judge, beam_run.judge_input) == (beam.PRIMARY_JUDGE, "context")
    lme = configured()
    assert (lme.judge, lme.judge_input) == (OFFICIAL_JUDGE, "flat")
    secondary = configured(
        "--benchmark", "beam", "--judge", beam.JUDGE, "--judge-input", "verbatim"
    )
    assert (secondary.judge, secondary.judge_input) == (beam.JUDGE, "verbatim")


def test_anthropic_answerers_cache_only_in_new_runs() -> None:
    from anagrapheus_bench.run import answerer_settings

    sonnet = config(model="openrouter:anthropic/claude-sonnet-5.5")
    assert sonnet.cache
    assert answerer_settings(sonnet) == {"cache": True}
    # Other models cache by themselves; their requests (and pin keys) are unchanged.
    assert answerer_settings(config(model="openrouter:deepseek/deepseek-v4.1-flash")) is None
    # A config from before the setting loads without it, so its pins still match.
    raw = json.loads(sonnet.model_dump_json())
    del raw["cache"]
    assert answerer_settings(RunConfig.model_validate(raw)) is None


def test_cache_reads_and_writes_are_priced_at_their_own_rates() -> None:
    from pydantic_ai.usage import RunUsage

    from anagrapheus_bench.prices import Usage

    used = RunUsage(input_tokens=1000, cache_read_tokens=600, cache_write_tokens=300)
    used.output_tokens = 10
    price = Price(input=2.0, output=10.0, cache_read=0.1, cache_write=2.5)
    priced = Usage.of(used, price)
    assert priced.cache_write_tokens == 300
    assert priced.cost_usd == pytest.approx(100 * 2.0 + 600 * 0.1 + 300 * 2.5 + 10 * 10.0)
    # A snapshot without a write price charges writes as plain input, as before.
    before = Price(input=2.0, output=10.0, cache_read=0.1)
    assert Usage.of(used, before).cost_usd == pytest.approx(400 * 2.0 + 600 * 0.1 + 100.0)


def answerer_without_tools(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    calls["answerer_without_tools"] = calls.get("answerer_without_tools", 0) + 1
    assert info.function_tools == []
    asked = "".join(str(part) for message in messages for part in message.parts)
    for content in ("March 15", "March 18", "Noted", "Moved the deadline"):
        assert content not in asked + (info.instructions or "")
    return ModelResponse(parts=[TextPart("I don't know.")])


FUNCTIONS["answerer_without_tools"] = answerer_without_tools


@pytest.mark.anyio
async def test_the_control_gets_no_tools_and_no_conversation(data: Path, tmp_path: Path) -> None:
    control = config(arm="none", model="answerer_without_tools")
    out = tmp_path / "run"
    out.mkdir()
    (out / "config.json").write_text(control.model_dump_json())
    calls.clear()
    results = await run(control, data, out, models=models)
    assert results
    assert calls["answerer_without_tools"] == len(results)
    for result in results:
        assert result.error is None
        assert result.answerer.requests == 1
        assert result.answerer.tool_calls == 0
        assert result.seen == []
    calls.clear()
    assert await replay_run(data, out, models=models) == (len(results), [])
    assert calls == {}  # no model was reached


def test_the_control_is_told_what_the_arms_are_less_the_tools() -> None:
    control = ANSWER_INSTRUCTIONS["beam"]["none"]
    assert "{" not in control
    for word in ("search", "recall", "belief", "cannot see"):
        assert word not in control
    opening, rules = control.split("\n\n", 1)
    assert "Each session in the log has a date." in opening
    for arm in ("A", "A-sub", "B"):
        assert rules in ANSWER_INSTRUCTIONS["beam"][arm]


def test_the_control_is_configured_for_beam_only() -> None:
    with pytest.raises(ValueError, match="BEAM only"):
        config(arm="none", benchmark="longmemeval")
