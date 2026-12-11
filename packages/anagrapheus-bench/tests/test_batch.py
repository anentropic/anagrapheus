"""
Batch mode, offline, against a fake OpenRouter that serves both the sync and Batch APIs.

The fake answers a request the same way whichever API it comes through, so a batched run
and a live one can be compared call for call: same answers, same pin keys, and a batched
log that replays offline like a live one.
"""

from __future__ import annotations

import itertools
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

import httpx2
import pytest
from pydantic_ai import Agent
from pydantic_ai.models import override_allow_model_requests
from pydantic_ai.models.openrouter import OpenRouterModel
from pydantic_ai.providers.openrouter import OpenRouterProvider

from anagrapheus import register_builtin_events
from anagrapheus.provider import PinnedModel
from anagrapheus.timeline import (
    EventTypeRegistry,
    PinLedger,
    PinMiss,
    ReplayPins,
    SQLiteEventStore,
)
from anagrapheus_bench.batch import (
    BatchAPIError,
    BatchBook,
    BatchTransport,
    OpenRouterBatches,
    batch_models,
    drive,
    is_deferred,
    request_id,
)
from anagrapheus_bench.cli import regrade, replay_regrades, replay_run, run
from anagrapheus_bench.dataset import prepare
from anagrapheus_bench.prices import Price
from anagrapheus_bench.regrade import RegradeConfig
from anagrapheus_bench.run import RunConfig

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from pydantic_ai.models import Model

    from anagrapheus.timeline import PinResolver

MODEL = "openrouter:vendor/cheap-model"

type Json = dict[str, Any]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def mocked_transports_only(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """
    Lift the suite's no-live-model guard for this module, which cannot reach a provider.

    The models here are pydantic-ai's real OpenRouter models, which the guard refuses,
    but every one sends through a mock transport: the batch transport, which never
    sends, or the fake OpenRouter. The key is a dummy all the same, so a mistake here
    fails on authentication instead of spending, and the replays use
    :func:`offline_models`, which fails the test if it is ever asked to send.
    """
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    with override_allow_model_requests(allow_model_requests=True):
        yield


def _refuse(request: httpx2.Request) -> httpx2.Response:
    raise AssertionError(f"a replay tried to reach {request.url}")


def offline_models(name: str) -> Model:
    """A live run's models, over a transport that refuses to send anything."""
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(_refuse))
    provider = OpenRouterProvider(api_key="test-key", http_client=client)
    return OpenRouterModel(name.removeprefix("openrouter:"), provider=provider)


def completion(body: Json) -> Json:
    """The fake model: look something up first, then answer with what it found."""
    messages = cast("list[Json]", body["messages"])
    tool_results = [m["content"] for m in messages if m["role"] == "tool"]
    question = next(m["content"] for m in messages if m["role"] == "user")
    if tool_results:
        message: Json = {"role": "assistant", "content": f"{question} -> {tool_results[-1]}"}
        finish = "stop"
    else:
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "lookup", "arguments": json.dumps({"q": question})},
                }
            ],
        }
        finish = "tool_calls"
    return {
        "id": "gen-1",
        "object": "chat.completion",
        "created": 1,
        "model": body["model"],
        "choices": [{"index": 0, "finish_reason": finish, "message": message}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13},
    }


@dataclass
class FakeOpenRouter:
    """OpenRouter's sync chat endpoint and Batch API, answering with :func:`completion`."""

    #: How a request is answered, whichever API it comes through.
    respond: Callable[[Json], Json] = completion
    max_requests: int | None = None
    #: A model the provider refuses each request for, in batch.
    refused: str | None = None
    batches: dict[str, Json] = field(default_factory=dict[str, Json])
    submitted: list[list[str]] = field(default_factory=list[list[str]])
    sync_calls: int = 0
    polls: int = 0
    #: How many reads of a new batch (status or results) answer 404 before it shows up.
    hidden_reads: int = 0
    _ids: itertools.count[int] = field(default_factory=itertools.count)

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if path.endswith("/chat/completions"):
            self.sync_calls += 1
            reply = self.respond(json.loads(request.content))
            return httpx2.Response(200, json={**reply, "provider": "Fake"})
        if path == "/api/v1/batches" and request.method == "POST":
            return self._submit(json.loads(request.content))
        batch_id = path.split("/")[4]
        batch = self.batches[batch_id]
        if batch.get("hidden", 0) < self.hidden_reads:
            batch["hidden"] = batch.get("hidden", 0) + 1
            return httpx2.Response(
                404, json={"error": {"message": f"Batch job {batch_id} not found"}}
            )
        if path.endswith("/results"):
            return self._results(batch_id, request)
        return self._get(batch_id)

    def _submit(self, payload: Json) -> httpx2.Response:
        assert list(payload)[:2] == ["endpoint", "model"], "fields must precede requests"
        requests = cast("list[Json]", payload["requests"])
        if self.max_requests is not None and len(requests) > self.max_requests:
            return httpx2.Response(413, json={"error": {"message": "too many requests"}})
        batch_id = f"batch_{next(self._ids)}"
        self.batches[batch_id] = {"payload": payload, "polls": 0}
        self.submitted.append([r["custom_id"] for r in requests])
        return httpx2.Response(202, json=self._object(batch_id, "validating"))

    def _object(self, batch_id: str, status: str) -> Json:
        payload = cast("Json", self.batches[batch_id]["payload"])
        return {
            "id": batch_id,
            "object": "batch",
            "endpoint": payload["endpoint"],
            "model": payload["model"],
            "status": status,
            "provider": "Fake",
            "usage": {"cost": 0.001} if status == "completed" else None,
            "results": None,
            "error": None,
        }

    def _get(self, batch_id: str) -> httpx2.Response:
        self.polls += 1
        batch = self.batches[batch_id]
        batch["polls"] += 1
        status = "in_progress" if batch["polls"] < 2 else "completed"
        return httpx2.Response(200, json=self._object(batch_id, status))

    def _results(self, batch_id: str, request: httpx2.Request) -> httpx2.Response:
        payload = cast("Json", self.batches[batch_id]["payload"])
        rows: list[Json] = []
        for entry in cast("list[Json]", payload["requests"]):
            if payload["model"] == self.refused:
                rows.append({"custom_id": entry["custom_id"], "error": {"message": "refused"}})
                continue
            # A batch body without the `provider` field the sync API adds.
            body = self.respond({**entry["body"], "model": payload["model"]})
            rows.append(
                {"custom_id": entry["custom_id"], "response": {"status_code": 200, "body": body}}
            )
        rows.reverse()  # results are not in input order
        # Two rows a page, to exercise the cursor.
        start = int(request.url.params.get("cursor", "0"))
        page = rows[start : start + 2]
        more = start + 2 < len(rows)
        return httpx2.Response(
            200,
            json={"data": page, "has_more": more, "next_cursor": str(start + 2) if more else None},
        )


def types() -> EventTypeRegistry:
    registry = EventTypeRegistry()
    register_builtin_events(registry)
    return registry


async def ask(model: Model, resolver: PinResolver, question: str) -> tuple[str, list[str]]:
    """One unit of work: a pinned agent with a tool, as the bench's agents are built."""
    keys: list[str] = []
    agent = Agent(PinnedModel(model, resolver, on_key=keys.append))

    @agent.tool_plain
    def lookup(q: str) -> str:
        return f"found {q}"

    result = await agent.run(question)
    return result.output, keys


async def ask_recorded(model: Model, log: Path, question: str) -> tuple[str, list[str]]:
    """:func:`ask` committed to a fresh log, as ``record_question`` does."""
    log.unlink(missing_ok=True)
    store = SQLiteEventStore(log)
    try:
        ledger = PinLedger(store, types())
        answer = await ask(model, ledger, question)
        ledger.commit()
    except BaseException:
        store.close()
        log.unlink(missing_ok=True)
        raise
    store.close()
    return answer


def batches_for(fake: FakeOpenRouter, *, not_found_attempts: int = 10) -> OpenRouterBatches:
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(fake))
    return OpenRouterBatches(
        "test-key",
        base_url="https://openrouter.ai/api/v1",
        client=client,
        wait_seconds=0,
        not_found_attempts=not_found_attempts,
        not_found_seconds=0,
    )


def live_model(fake: FakeOpenRouter) -> Model:
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(fake))
    provider = OpenRouterProvider(api_key="test-key", http_client=client)
    return OpenRouterModel(MODEL.removeprefix("openrouter:"), provider=provider)


def test_request_id_ignores_key_order() -> None:
    assert request_id({"a": 1, "b": [1, 2]}) == request_id({"b": [1, 2], "a": 1})
    assert request_id({"a": 1}) != request_id({"a": 2})


@pytest.mark.anyio
async def test_transport_queues_then_answers(tmp_path: Path) -> None:
    book = BatchBook(tmp_path / "book.db")
    client = httpx2.AsyncClient(transport=BatchTransport(book))
    body = {"model": "vendor/cheap-model", "messages": [{"role": "user", "content": "hi"}]}
    url = "https://openrouter.ai/api/v1/chat/completions"

    first = await client.post(url, json=body)
    again = await client.post(url, json=body)
    assert first.status_code == again.status_code == 425
    assert first.headers["x-should-retry"] == "false"
    assert {k: len(v) for k, v in book.queued().items()} == {
        ("vendor/cheap-model", "/v1/chat/completions", ""): 1
    }

    with pytest.raises(ValueError, match="model calls only"):
        await client.get("https://openrouter.ai/api/v1/models")
    with pytest.raises(ValueError, match="does not stream"):
        await client.post(url, json={**body, "stream": True})


@pytest.mark.anyio
async def test_a_deferred_call_surfaces_as_deferred(tmp_path: Path) -> None:
    book = BatchBook(tmp_path / "book.db")
    model = batch_models(book)(MODEL)
    with pytest.raises(Exception) as caught:  # noqa: PT011 -- whatever pydantic-ai wraps it in
        await ask(model, PinLedger(SQLiteEventStore(tmp_path / "x.db"), types()), "q?")
    assert is_deferred(caught.value)
    assert not is_deferred(ValueError("other"))


@pytest.mark.anyio
async def test_lockstep_rounds_finish_every_unit(tmp_path: Path) -> None:
    fake = FakeOpenRouter()
    book = BatchBook(tmp_path / "book.db")
    models = batch_models(book)
    questions = ["one?", "two?", "three?"]

    outcome = await drive(
        questions,
        lambda q: ask_recorded(models(MODEL), tmp_path / f"{q}.db", q),
        book=book,
        batches=batches_for(fake),
        poll_seconds=0,
    )

    assert {q: out for q, (out, _) in outcome.done.items()} == {
        q: f"{q} -> found {q}" for q in questions
    }
    assert not outcome.failed
    # Two model calls each (the tool call, then the answer): two batches, a third round
    # that finds every answer in the book, and no sync call at all.
    assert outcome.rounds == 3
    assert [len(ids) for ids in fake.submitted] == [3, 3]
    assert fake.sync_calls == 0
    assert book.counts() == {"queued": 0, "submitted": 0, "answered": 6, "errors": 0}
    assert book.cost_usd() == pytest.approx(0.002)


@pytest.mark.anyio
async def test_a_batched_run_pins_as_a_live_run_and_replays(tmp_path: Path) -> None:
    fake = FakeOpenRouter()
    book = BatchBook(tmp_path / "book.db")
    models = batch_models(book)
    log = tmp_path / "batched.db"

    outcome = await drive(
        ["q?"],
        lambda q: ask_recorded(models(MODEL), log, q),
        book=book,
        batches=batches_for(fake),
        poll_seconds=0,
    )
    batched_answer, batched_keys = outcome.done["q?"]
    live_answer, live_keys = await ask_recorded(live_model(fake), tmp_path / "live.db", "q?")

    assert batched_answer == live_answer
    assert batched_keys == live_keys

    store = SQLiteEventStore(log)
    pins = ReplayPins.from_events(list(store.read()), types(), on_miss="strict")
    store.close()
    offline = await ask(batch_models(BatchBook(tmp_path / "empty.db"))(MODEL), pins, "q?")
    assert offline == (batched_answer, batched_keys)
    with pytest.raises(PinMiss):
        await ask(models(MODEL), pins, "another question?")


@pytest.mark.anyio
async def test_units_asking_the_same_share_one_request(tmp_path: Path) -> None:
    fake = FakeOpenRouter()
    book = BatchBook(tmp_path / "book.db")
    models = batch_models(book)

    outcome = await drive(
        ["a", "b"],
        lambda unit: ask_recorded(models(MODEL), tmp_path / f"{unit}.db", "same?"),
        book=book,
        batches=batches_for(fake),
        poll_seconds=0,
    )

    assert set(outcome.done) == {"a", "b"}
    assert [len(ids) for ids in fake.submitted] == [1, 1]


@pytest.mark.anyio
async def test_an_oversized_batch_is_split(tmp_path: Path) -> None:
    fake = FakeOpenRouter(max_requests=2)
    book = BatchBook(tmp_path / "book.db")
    models = batch_models(book)
    questions = [f"q{i}?" for i in range(5)]

    outcome = await drive(
        questions,
        lambda q: ask_recorded(models(MODEL), tmp_path / f"{q}.db", q),
        book=book,
        batches=batches_for(fake),
        poll_seconds=0,
    )

    assert len(outcome.done) == 5
    assert all(len(ids) <= 2 for ids in fake.submitted)
    assert sum(len(ids) for ids in fake.submitted) == 10


@pytest.mark.anyio
async def test_a_refused_request_fails_its_unit_until_forgotten(tmp_path: Path) -> None:
    fake = FakeOpenRouter(refused="vendor/cheap-model")
    book = BatchBook(tmp_path / "book.db")
    models = batch_models(book)

    def attempt(q: str) -> Any:  # noqa: ANN401 -- the unit's own result
        return ask_recorded(models(MODEL), tmp_path / "q.db", q)

    outcome = await drive(["q?"], attempt, book=book, batches=batches_for(fake), poll_seconds=0)
    assert "q?" in outcome.failed
    assert not is_deferred(outcome.failed["q?"])
    assert outcome.rounds == 2
    assert book.counts()["errors"] == 1

    # Running again answers from the book the same way, without submitting.
    again = await drive(["q?"], attempt, book=book, batches=batches_for(fake), poll_seconds=0)
    assert "q?" in again.failed
    assert len(fake.submitted) == 1

    fake.refused = None
    assert book.forget_errors() == 1
    fixed = await drive(["q?"], attempt, book=book, batches=batches_for(fake), poll_seconds=0)
    assert fixed.done["q?"][0] == "q? -> found q?"


@pytest.mark.anyio
async def test_a_driver_resumes_a_batch_left_open(tmp_path: Path) -> None:
    fake = FakeOpenRouter()
    path = tmp_path / "book.db"
    book = BatchBook(path)
    models = batch_models(book)
    batches = batches_for(fake)

    # A first driver submits and stops before the batch finishes.
    with pytest.raises(Exception):  # noqa: B017, PT011 -- the deferral, whatever its type
        await ask_recorded(models(MODEL), tmp_path / "q.db", "q?")
    for (model, endpoint, _), requests in book.queued().items():
        for batch, ids in await batches.submit(model, endpoint, requests):
            book.submitted(batch, ids)
    book.close()

    reopened = BatchBook(path)
    assert len(reopened.open_batches()) == 1
    resumed_models = batch_models(reopened)
    outcome = await drive(
        ["q?"],
        lambda q: ask_recorded(resumed_models(MODEL), tmp_path / "q.db", q),
        book=reopened,
        batches=batches,
        poll_seconds=0,
    )
    assert outcome.done["q?"][0] == "q? -> found q?"
    assert len(fake.submitted) == 2  # the first call's batch was not resubmitted


# --- The BEAM harness in batch mode --------------------------------------------------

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
        [{"role": "user", "content": "My commute is 25 minutes by bus."}],
        [{"role": "user", "content": "I moved; my commute is 40 minutes now.", "has_answer": True}],
    ],
}


def harness_model(body: Json) -> Json:
    """The answerer searches, then answers; the judge says yes."""
    messages = cast("list[Json]", body["messages"])
    if body["model"] == "vendor/judge":
        message: Json = {"role": "assistant", "content": "yes"}
    elif any(m["role"] == "tool" for m in messages):
        message = {"role": "assistant", "content": "Your commute is 40 minutes."}
    else:
        arguments = json.dumps({"query": "commute"})
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "search", "arguments": arguments},
                }
            ],
        }
    return {
        "id": "gen-1",
        "object": "chat.completion",
        "created": 1,
        "model": body["model"],
        "choices": [{"index": 0, "finish_reason": "stop", "message": message}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110},
    }


def batch_config() -> RunConfig:
    return RunConfig.new(
        arm="A",
        model="openrouter:vendor/answerer",
        retriever=None,
        judge="openrouter:vendor/judge",
        types=["knowledge-update"],
        per_type=None,
        seed="test",
        prices={"openrouter:vendor/answerer": Price(input=1e-6, output=2e-6)},
        batch=True,
    )


@pytest.mark.anyio
async def test_run_and_regrade_in_batch_mode_then_replay(tmp_path: Path) -> None:
    source = tmp_path / "source.json"
    source.write_text(json.dumps([RAW]))
    data, out = tmp_path / "data", tmp_path / "out"
    prepare(source, data)
    out.mkdir()
    config = batch_config()
    (out / "config.json").write_text(config.model_dump_json())
    fake = FakeOpenRouter(respond=harness_model)

    results = await run(config, data, out, batches=batches_for(fake), poll_seconds=0)

    assert [(r.question_id, r.response, r.score) for r in results] == [
        ("q_ku", "Your commute is 40 minutes.", 1.0)
    ]
    # Answer (search, answer), then the judge: three batches, and no sync call.
    assert [len(ids) for ids in fake.submitted] == [1, 1, 1]
    assert fake.sync_calls == 0
    assert results[0].answerer.cost_usd == pytest.approx(200 * 1e-6 + 20 * 2e-6)
    assert await run(config, data, out, batches=batches_for(fake), poll_seconds=0) == []
    # The standard replay, with live models, reaches no model at all.
    assert await replay_run(data, out, models=offline_models) == (1, [])

    second = RegradeConfig.new("openrouter:vendor/judge", {}, judge_input="flat", batch=True)
    regraded = await regrade(second, data, out, batches=batches_for(fake), poll_seconds=0)
    assert [r.score for r in regraded] == [1.0]
    # The regrade asks the judge exactly what the run's grade did: answered from its own
    # book, in a new batch.
    assert len(fake.submitted) == 4
    assert await replay_regrades(
        data, out, "openrouter:vendor/judge", "flat", models=offline_models
    ) == (1, [])


@pytest.mark.anyio
async def test_a_batch_not_found_just_after_submit_is_waited_for(tmp_path: Path) -> None:
    fake = FakeOpenRouter(hidden_reads=3)
    book = BatchBook(tmp_path / "book.db")
    models = batch_models(book)

    outcome = await drive(
        ["q?"],
        lambda q: ask_recorded(models(MODEL), tmp_path / "q.db", q),
        book=book,
        batches=batches_for(fake),
        poll_seconds=0,
    )
    assert outcome.done["q?"][0] == "q? -> found q?"


@pytest.mark.anyio
async def test_a_batch_that_never_shows_up_fails_loudly(tmp_path: Path) -> None:
    fake = FakeOpenRouter(hidden_reads=100)
    book = BatchBook(tmp_path / "book.db")
    models = batch_models(book)

    with pytest.raises(BatchAPIError, match="404"):
        await drive(
            ["q?"],
            lambda q: ask_recorded(models(MODEL), tmp_path / "q.db", q),
            book=book,
            batches=batches_for(fake, not_found_attempts=2),
            poll_seconds=0,
        )
    # Still open in the book, so a later run polls it again rather than resubmitting.
    assert len(book.open_batches()) == 1


# --- OmniToM in batch mode -------------------------------------------------------------


@pytest.mark.anyio
async def test_omnitom_runs_in_batch_mode_then_replays(tmp_path: Path) -> None:
    from anagrapheus_bench.omnitom.data import DIMENSIONS, GoldBelief, Labels, Story
    from anagrapheus_bench.omnitom.run import OmniConfig
    from anagrapheus_bench.omnitom.run import replay_run as replay_omnitom
    from anagrapheus_bench.omnitom.run import run as run_omnitom

    gold = Labels(
        order="0",
        truth_status="True",
        knowledge_access="Public",
        representation="Explicit",
        content_type="Location",
        mental_source="Narration",
        context="Neutral",
    )
    story = Story(
        story_id=1,
        story_category="False Belief Task",
        story="The ball is in the box.",
        beliefs=[GoldBelief(actor="world", belief="The ball is in the box", labels=gold)],
    )

    def labeller(body: Json) -> Json:
        row = "| world | The ball is in the box | " + " | ".join(gold.get(d) for d in DIMENSIONS)
        return {
            "id": "gen-1",
            "object": "chat.completion",
            "created": 1,
            "model": body["model"],
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": row},
                }
            ],
            "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
        }

    fake = FakeOpenRouter(respond=labeller)
    config = OmniConfig.new(
        arm="A", model=MODEL, split="dev", dev_per_category=1, prices={}, batch=True
    )
    out = tmp_path / "omnitom"
    out.mkdir()
    (out / "config.json").write_text(config.model_dump_json())

    results = await run_omnitom(config, [story], out, batches=batches_for(fake), poll_seconds=0)

    assert [r.score.overall for r in results] == [1.0]
    assert [len(ids) for ids in fake.submitted] == [1]
    assert fake.sync_calls == 0
    assert await replay_omnitom([story], out, models=offline_models) == (1, [])

    # Arm H: the reading, then the linking and labelling calls together in one round.
    reading: Json = {
        "actors": [],
        "present_at_end": [],
        "events": [
            {"number": 1, "what": "The ball is in the box", "kind": "state", "perceived_by": []}
        ],
    }
    link = {
        "index": 0,
        "holders": [],
        "world_row": None,
        "sources": [1],
        "representation": "Explicit",
        "content_type": "Location",
    }
    judged = {"index": 0, **gold.model_dump()}

    def structured(body: Json) -> Json:
        system = json.dumps(body["messages"][0])
        payload: Json = (
            reading
            if "read a short story into the events" in system
            else {"beliefs": [link]}
            if "Do not judge whether beliefs are true" in system
            else {"beliefs": [judged]}
        )
        tool = cast("list[Json]", body["tools"])[0]
        name = cast("Json", tool["function"])["name"]
        call = {
            "id": "call-1",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(payload)},
        }
        return {
            "id": "gen-1",
            "object": "chat.completion",
            "created": 1,
            "model": body["model"],
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {"role": "assistant", "content": None, "tool_calls": [call]},
                }
            ],
            "usage": {"prompt_tokens": 50, "completion_tokens": 20, "total_tokens": 70},
        }

    fake = FakeOpenRouter(respond=structured)
    config = OmniConfig.new(
        arm="H", model=MODEL, split="dev", dev_per_category=1, prices={}, batch=True
    )
    out = tmp_path / "omnitom-h"
    out.mkdir()
    (out / "config.json").write_text(config.model_dump_json())

    results = await run_omnitom(config, [story], out, batches=batches_for(fake), poll_seconds=0)

    assert [r.score.overall for r in results] == [1.0]
    assert [len(ids) for ids in fake.submitted] == [1, 2]
    assert await replay_omnitom([story], out, models=offline_models) == (1, [])


@pytest.mark.anyio
async def test_a_provider_pin_is_lifted_to_its_own_batch(tmp_path: Path) -> None:
    fake = FakeOpenRouter()
    book = BatchBook(tmp_path / "book.db")
    client = httpx2.AsyncClient(transport=BatchTransport(book))
    url = "https://openrouter.ai/api/v1/chat/completions"
    base = {"model": "vendor/cheap-model", "messages": [{"role": "user", "content": "hi"}]}
    pinned = {**base, "provider": {"order": ["deepinfra/fp8"]}, "service_tier": "flex"}
    await client.post(url, json=base)
    await client.post(url, json=pinned)
    for (model, endpoint, _), requests in book.queued().items():
        for batch, ids in await batches_for(fake).submit(model, endpoint, requests):
            book.submitted(batch, ids)

    payloads = [cast("Json", b["payload"]) for b in fake.batches.values()]
    assert [p.get("provider") for p in payloads] == [
        None,
        {"allow_fallbacks": False, "only": ["deepinfra/fp8"]},
    ]
    assert list(payloads[1])[:3] == ["endpoint", "model", "provider"]
    sent = cast("list[Json]", payloads[1]["requests"])[0]["body"]
    assert "provider" not in sent and "service_tier" not in sent

    with pytest.raises(ValueError, match="routes by"):
        await client.post(url, json={**base, "provider": {"quantizations": ["fp8"]}})
