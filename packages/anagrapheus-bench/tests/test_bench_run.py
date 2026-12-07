"""The benchmark rig end to end, offline: prepare, ingest, record, replay, resume."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from anagrapheus.timeline import PinMiss, SQLiteEventStore
from anagrapheus_bench.cli import replay_run, run
from anagrapheus_bench.dataset import Instance, load, parse_date, prepare, read_index, select
from anagrapheus_bench.ingest import ingest
from anagrapheus_bench.prices import Price
from anagrapheus_bench.run import (
    RunConfig,
    build_types,
    record_question,
    replay_question,
)
from anagrapheus_bench.tasks import LongMemEvalTask

if TYPE_CHECKING:
    from pathlib import Path

    from pydantic_ai.models import Model

RAW: dict[str, object] = {
    "question_id": "q_ku",
    "question_type": "knowledge-update",
    "question": "How long is my commute?",
    "question_date": "2023/05/01 (Mon) 10:00",
    "answer": "40 minutes",
    "answer_session_ids": ["s2"],
    "haystack_session_ids": ["s1", "s2"],
    "haystack_dates": ["2023/03/01 (Wed) 09:00", "2023/04/10 (Mon) 18:30"],
    "haystack_sessions": [
        [
            {"role": "user", "content": "My commute is 25 minutes by bus."},
            {"role": "assistant", "content": "Nice and short."},
        ],
        [
            {
                "role": "user",
                "content": "I moved; my commute is 40 minutes now.",
                "has_answer": True,
            },
            {"role": "assistant", "content": "That is longer."},
        ],
    ],
}
#: s1 is seqs 1-3, s2 is seqs 4-6, so the evidence turn is seq 5.
EVIDENCE = 5

calls: dict[str, int] = {}


def _returned(messages: list[ModelMessage]) -> bool:
    last = messages[-1]
    return isinstance(last, ModelRequest) and any(
        isinstance(part, ToolReturnPart) for part in last.parts
    )


def answerer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    calls["answerer"] = calls.get("answerer", 0) + 1
    if _returned(messages):
        return ModelResponse(parts=[TextPart("Your commute is 40 minutes (since 2023-04-10).")])
    return ModelResponse(parts=[ToolCallPart("search", {"query": "commute"})])


def reworded(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    return answerer(messages, info)


def sub_answerer(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    calls["sub_answerer"] = calls.get("sub_answerer", 0) + 1
    if _returned(messages):
        return ModelResponse(parts=[TextPart("40 minutes.")])
    return ModelResponse(parts=[ToolCallPart("recall", {})])


def retriever(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    calls["retriever"] = calls.get("retriever", 0) + 1
    if _returned(messages):
        bundle = {
            "items": [{"seq": EVIDENCE, "session_date": "2023-04-10", "excerpt": "40 minutes now"}]
        }
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, bundle)])
    return ModelResponse(parts=[ToolCallPart("search", {"query": "commute"})])


def judge(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    calls["judge"] = calls.get("judge", 0) + 1
    return ModelResponse(parts=[TextPart("yes")])


FUNCTIONS = {
    "answerer": answerer,
    "reworded": reworded,
    "sub_answerer": sub_answerer,
    "retriever": retriever,
    "judge": judge,
}


def models(name: str) -> Model:
    return FunctionModel(FUNCTIONS[name])


def config(**changes: object) -> RunConfig:
    fields: dict[str, object] = {
        "arm": "A",
        "model": "answerer",
        "retriever": None,
        "judge": "judge",
        "types": ["knowledge-update"],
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
def instance() -> Instance:
    return Instance.model_validate(RAW)


def test_parse_date() -> None:
    assert parse_date("2023/05/30 (Tue) 23:40").isoformat() == "2023-05-30T23:40:00"


def test_prepare_select_and_load(tmp_path: Path) -> None:
    other = dict(RAW, question_id="q_tr_abs", question_type="temporal-reasoning", answer=18)
    skipped = dict(RAW, question_id="q_ssu", question_type="single-session-user")
    source = tmp_path / "source.json"
    source.write_text(json.dumps([RAW, other, skipped]))
    entries = prepare(source, tmp_path / "data")
    assert [e.question_id for e in entries] == ["q_ku", "q_tr_abs"]
    assert entries[1].abstention
    assert read_index(tmp_path / "data") == entries
    assert len(select(entries, per_type=1)) == 2
    assert select(entries, types=["temporal-reasoning"])[0].question_id == "q_tr_abs"
    assert load(tmp_path / "data", "q_tr_abs").answer == "18"


def test_ingest_keeps_labels_out_of_the_log(instance: Instance) -> None:
    store = SQLiteEventStore(":memory:")
    evidence = ingest(instance, store, build_types())
    assert evidence == {EVIDENCE}
    payloads = [json.dumps(event.payload) for event in store.read()]
    assert "has_answer" not in "".join(payloads)
    assert "40 minutes" in payloads[EVIDENCE - 1]
    store.close()


def test_ingest_hides_source_session_ids(instance: Instance) -> None:
    store = SQLiteEventStore(":memory:")
    ingest(
        instance.model_copy(update={"haystack_session_ids": ["sharegpt_x", "answer_y"]}),
        store,
        build_types(),
    )
    rows = store.connection.execute("SELECT session_id FROM memory_sessions").fetchall()
    assert [row[0] for row in rows] == ["s001", "s002"]
    assert "answer_" not in "".join(json.dumps(event.payload) for event in store.read())
    store.close()


def test_ingest_keeps_a_repeated_session_as_its_own(instance: Instance) -> None:
    repeated = instance.model_copy(
        update={
            "haystack_session_ids": ["s1", "s1"],
            "haystack_dates": ["2023/03/01 (Wed) 09:00", "2023/03/02 (Thu) 09:00"],
            "haystack_sessions": [instance.haystack_sessions[1]] * 2,
        }
    )
    store = SQLiteEventStore(":memory:")
    evidence = ingest(repeated, store, build_types())
    sessions = store.connection.execute("SELECT session_id FROM memory_sessions").fetchall()
    assert sorted(row[0] for row in sessions) == ["s001", "s002"]
    assert evidence == {2, 5}
    store.close()


@pytest.mark.anyio
async def test_record_then_replay_offline(instance: Instance, tmp_path: Path) -> None:
    log = tmp_path / "q_ku.db"
    recorded = await record_question(LongMemEvalTask(instance), config(), log, models=models)
    assert recorded.correct
    assert recorded.score == 1.0
    assert recorded.trajectory_recall
    assert recorded.answerer.requests == 2
    assert recorded.answerer.tool_calls == 1
    assert recorded.answerer.cost_usd > 0
    assert recorded.judge.requests == 1

    store = SQLiteEventStore(log)
    events = list(store.read())
    store.close()
    calls.clear()
    replayed = await replay_question(LongMemEvalTask(instance), config(), events, models=models)
    assert calls == {}  # no model was reached
    assert replayed.model_dump(exclude={"seconds"}) == recorded.model_dump(exclude={"seconds"})


def endless(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    return ModelResponse(parts=[ToolCallPart("search", {"query": "commute"})])


FUNCTIONS["endless"] = endless


@pytest.mark.anyio
async def test_an_answer_cut_short_is_wrong_and_not_graded(
    instance: Instance, tmp_path: Path
) -> None:
    abstention = instance.model_copy(update={"question_id": "q_ku_abs"})
    calls.clear()
    result = await record_question(
        LongMemEvalTask(abstention), config(model="endless"), tmp_path / "q.db", models=models
    )
    assert result.error is not None
    assert result.response == ""
    assert not result.correct
    assert "judge" not in calls


@pytest.mark.anyio
async def test_replay_refuses_a_changed_question(instance: Instance, tmp_path: Path) -> None:
    log = tmp_path / "q_ku.db"
    await record_question(LongMemEvalTask(instance), config(), log, models=models)
    store = SQLiteEventStore(log)
    events = list(store.read())
    store.close()
    with pytest.raises(PinMiss):
        await replay_question(
            LongMemEvalTask(instance), config(model="reworded"), events, models=models
        )


@pytest.mark.anyio
async def test_recall_sub_agent_records_the_hand_off(instance: Instance, tmp_path: Path) -> None:
    sub = config(arm="A-sub", model="sub_answerer", retriever="retriever")
    result = await record_question(
        LongMemEvalTask(instance), sub, tmp_path / "q_ku.db", models=models
    )
    assert result.correct
    assert result.delivered == [EVIDENCE]
    assert result.output_recall
    assert result.trajectory_recall
    assert result.retriever is not None
    assert result.retriever.requests == 2
    assert result.answerer.tool_calls == 1


@pytest.mark.anyio
async def test_run_resumes_and_replays(tmp_path: Path) -> None:
    source = tmp_path / "source.json"
    source.write_text(json.dumps([RAW]))
    data, out = tmp_path / "data", tmp_path / "out"
    prepare(source, data)
    (out).mkdir()
    (out / "config.json").write_text(config().model_dump_json())
    first = await run(config(), data, out, models=models)
    assert [r.question_id for r in first] == ["q_ku"]
    assert await run(config(), data, out, models=models) == []
    count, differ = await replay_run(data, out, models=models)
    assert (count, differ) == (1, [])
