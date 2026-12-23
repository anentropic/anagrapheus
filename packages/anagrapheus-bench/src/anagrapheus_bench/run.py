"""
Running one question, live or replayed, and the run around it.

A question is one log of pins: open its haystack, answer it through a pinned agent,
grade the answer through a pinned judge. Live, the two units of work commit their pins
into the log. Replayed, the same steps run with every model call answered from the
recorded log, strictly: a call the recording cannot answer raises instead of reaching a
model. The haystack is not logged: a :class:`~anagrapheus_bench.tasks.Task` rebuilds or
reopens the same one each time.

The arms differ only in the tools the answering agent holds (_design/08 §5):

- ``A``: the search tools itself (inline search).
- ``A-sub``: one ``recall`` tool, backed by a retriever agent holding the search tools.
- ``B``: the search tools and the belief tools, over an extraction (BEAM only).
- ``none``: no tools, and nothing from the conversation: the floor (BEAM only, _design/08
  §17, exploratory).
"""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, model_validator
from pydantic_ai import Agent
from pydantic_ai.exceptions import UsageLimitExceeded
from pydantic_ai.models import infer_model
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RunUsage, UsageLimits

from anagrapheus import register_builtin_events
from anagrapheus.provider import PinnedModel
from anagrapheus.timeline import (
    EventTypeRegistry,
    PinLedger,
    ReplayPins,
    SQLiteEventStore,
)
from anagrapheus_bench.judge import OFFICIAL_JUDGE
from anagrapheus_bench.prices import Price, Usage
from anagrapheus_bench.tasks import (
    ANSWER_INSTRUCTIONS,
    Arm,
    BeliefSource,
    Benchmark,
    JudgeInput,
)
from anagrapheus_memory import BeliefTools, MemoryTools, Recall, register_memory_events

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from pathlib import Path

    from pydantic_ai.models import Model
    from pydantic_ai.toolsets import FunctionToolset

    from anagrapheus.timeline import PinResolver, StoredEvent
    from anagrapheus_bench.tasks import Task

__all__ = [
    "ANSWER_INSTRUCTIONS",
    "Arm",
    "ModelFactory",
    "QuestionResult",
    "RunConfig",
    "answer_question",
    "answerer_settings",
    "build_types",
    "record_question",
    "replay_question",
]

#: Turns a model string from a config into a model.
type ModelFactory = Callable[[str], Model]

#: The most model requests an answering agent may make for one question.
REQUEST_LIMIT = 30


def answerer_settings(config: RunConfig) -> ModelSettings | None:
    """
    The answerer's model settings: prompt caching for an Anthropic model, if the run asks.

    Anthropic caches only up to a ``cache_control`` breakpoint, which OpenRouter passes
    on; pydantic-ai places them (on the instructions, the tools and the growing
    conversation) when ``cache`` is set. DeepSeek and Qwen cache by themselves, and the
    setting is left off for them so their requests, and so their pin keys, are as
    before. Settings are part of a call's pin key, so a run's config fixes this.
    """
    if config.cache and _is_anthropic(config.model):
        return ModelSettings(cache=True)
    return None


def _is_anthropic(model: str) -> bool:
    return model.removeprefix("openrouter:").startswith("anthropic/")


class RunConfig(BaseModel, frozen=True):
    """Everything that decides a run's results, kept with them."""

    benchmark: Benchmark = "longmemeval"
    arm: Arm
    model: str
    retriever: str | None = None
    judge: str = OFFICIAL_JUDGE
    #: How answers are shown to the judge; runs from before the setting were verbatim.
    judge_input: JudgeInput = "verbatim"
    #: Arm B's extraction: the extractor's model and its instructions' version.
    extractor: str | None = None
    instructions: str | None = None
    types: list[str]
    per_type: int | None
    seed: str
    #: Only questions on these conversations (BEAM), or all.
    conversations: list[str] | None = None
    #: OpenRouter's prices when the run started, by model string.
    prices: dict[str, Price]
    created: str
    #: Whether an Anthropic answerer marks its prompts for caching (see
    #: :func:`answerer_settings`). Runs from before the setting did not.
    cache: bool = False
    #: Whether the run's model calls go through OpenRouter's Batch API, priced at its
    #: batch rates (see :mod:`anagrapheus_bench.batch`). Runs from before were live.
    batch: bool = False

    @classmethod
    def new(
        cls,
        *,
        benchmark: Benchmark = "longmemeval",
        arm: Arm,
        model: str,
        retriever: str | None,
        judge: str,
        types: list[str],
        per_type: int | None,
        seed: str,
        prices: dict[str, Price],
        extractor: str | None = None,
        instructions: str | None = None,
        conversations: list[str] | None = None,
        judge_input: JudgeInput = "flat",
        cache: bool = True,
        batch: bool = False,
    ) -> RunConfig:
        """A config stamped with the current time."""
        if (arm == "A-sub") != (retriever is not None):
            raise ValueError("arm A-sub needs a retriever model, and only it takes one")
        if (arm == "B") != (extractor is not None and instructions is not None):
            raise ValueError(
                "arm B needs an extractor and its instructions, and only it takes them"
            )
        if arm == "B" and benchmark != "beam":
            raise ValueError("arm B runs on BEAM only")
        if arm == "none" and benchmark != "beam":
            raise ValueError("the no-tools control runs on BEAM only")
        return cls(
            benchmark=benchmark,
            arm=arm,
            model=model,
            retriever=retriever,
            judge=judge,
            judge_input=judge_input,
            extractor=extractor,
            instructions=instructions,
            types=types,
            per_type=per_type,
            seed=seed,
            conversations=conversations,
            cache=cache,
            batch=batch,
            prices=prices,
            created=datetime.now(UTC).isoformat(timespec="seconds"),
        )


class QuestionResult(BaseModel, frozen=True):
    """What one question produced, and what it cost."""

    question_id: str
    question_type: str
    abstention: bool
    arm: Arm
    response: str
    #: From 0 to 1: LongMemEval's grade is 0 or 1, BEAM's the mean of its rubric scores.
    score: float
    #: Whether the score is full marks.
    correct: bool
    #: Each rubric item's score (BEAM only).
    rubric_scores: list[float] | None = None
    judge_reply: str
    #: Why the answer is empty or cut short, if it is.
    error: str | None = None
    answerer: Usage
    retriever: Usage | None = None
    judge: Usage
    #: The ``seq`` of every turn the labels mark as evidence.
    evidence: list[int]
    #: Every turn ``seq`` the search tools returned (to the answerer, or the retriever).
    seen: list[int]
    #: Every ``seq`` the retriever handed back (A-sub only).
    delivered: list[int] | None = None
    seconds: float

    @model_validator(mode="before")
    @classmethod
    def _score_from_correct(cls, data: Any) -> Any:  # noqa: ANN401 -- pydantic's raw input
        """Results written before scores existed have only ``correct``."""
        if isinstance(data, dict) and "score" not in data and "correct" in data:
            return {**data, "score": 1.0 if data["correct"] else 0.0}  # pyright: ignore[reportUnknownVariableType]
        return data  # pyright: ignore[reportUnknownVariableType]

    @property
    def trajectory_recall(self) -> bool | None:
        """Whether any evidence turn was ever shown; ``None`` with no evidence to find."""
        return bool(set(self.evidence) & set(self.seen)) if self.evidence else None

    @property
    def output_recall(self) -> bool | None:
        """Whether any evidence turn reached the answerer through ``recall`` (A-sub)."""
        if self.delivered is None or not self.evidence:
            return None
        return bool(set(self.evidence) & set(self.delivered))

    @property
    def cost_usd(self) -> float:
        """What answering cost: answerer and retriever, not the judge or an extraction."""
        return self.answerer.cost_usd + (self.retriever.cost_usd if self.retriever else 0.0)


def build_types() -> EventTypeRegistry:
    """The registry every log in a run is written and read with."""
    types = EventTypeRegistry()
    register_builtin_events(types)
    register_memory_events(types)
    return types


async def answer_question(
    task: Task,
    config: RunConfig,
    resolver: PinResolver,
    judge_resolver: PinResolver,
    *,
    after_answer: Iterable[PinLedger] = (),
    after_judge: Iterable[PinLedger] = (),
    models: ModelFactory = infer_model,
) -> QuestionResult:
    """
    Answer and grade ``task`` over its haystack.

    ``resolver`` answers the agent's calls and ``judge_resolver`` the judge's. The
    ledgers in ``after_answer`` and ``after_judge`` are committed once each step ends, so a
    live run's pins reach the log in the same order a replay asks for them. ``models``
    turns a config's model strings into models; tests pass function models through it.
    """
    if config.arm == "published":
        raise ValueError("published answers are graded with regrade, not run")
    started = time.perf_counter()
    source = (
        BeliefSource(config.extractor, config.instructions)
        if config.extractor is not None and config.instructions is not None
        else None
    )
    with task.haystack(build_types(), beliefs=source) as haystack:
        tools = MemoryTools.over(haystack.connection)
        prompt = task.prompt()

        recall: Recall | None = None
        beliefs: BeliefTools | None = None
        toolsets: list[FunctionToolset[None]]
        if config.arm == "A":
            toolsets = [tools.toolset()]
        elif config.arm == "B":
            assert haystack.beliefs is not None
            beliefs = BeliefTools.over(haystack.beliefs, haystack.connection, seen=tools.seen)
            toolsets = [beliefs.toolset(), tools.toolset()]
        elif config.arm == "none":
            # The haystack is open only for the evidence labels kept with the result.
            toolsets = []
        else:
            assert config.retriever is not None
            recall = Recall(_pinned(models(config.retriever), resolver), tools, question=prompt)
            toolsets = [recall.toolset()]
        agent = Agent(
            model=_pinned(models(config.model), resolver),
            deps_type=type(None),
            instructions=task.instructions(config.arm),
            toolsets=toolsets,
            model_settings=answerer_settings(config),
        )
        usage = RunUsage()
        error: str | None = None
        try:
            result = await agent.run(
                prompt, usage=usage, usage_limits=UsageLimits(request_limit=REQUEST_LIMIT)
            )
            response = result.output
        except UsageLimitExceeded as exceeded:
            response, error = "", f"usage limit: {exceeded}"
        finally:
            if beliefs is not None:
                beliefs.close()
        evidence = haystack.evidence
    for ledger in after_answer:
        ledger.commit()

    # An answer cut short is wrong, and is not graded: an empty response to an
    # unanswerable question would otherwise pass as a correct refusal.
    judge_usage = RunUsage()
    score, rubric_scores, judge_reply = 0.0, None, ""
    if error is None:
        judge = _pinned(models(config.judge), judge_resolver)
        score, rubric_scores, judge_reply = await task.grade(
            response, judge, judge_usage, judge_name=config.judge, shown=config.judge_input
        )
    for ledger in after_judge:
        ledger.commit()

    prices = config.prices
    return QuestionResult(
        question_id=task.question_id,
        question_type=task.question_type,
        abstention=task.abstention,
        arm=config.arm,
        response=response,
        score=score,
        correct=score == 1.0,
        rubric_scores=rubric_scores,
        judge_reply=judge_reply,
        error=error,
        answerer=Usage.of(usage, prices.get(config.model)),
        retriever=Usage.of(recall.usage, prices.get(config.retriever or ""))
        if recall is not None
        else None,
        judge=Usage.of(judge_usage, prices.get(config.judge)),
        evidence=sorted(evidence),
        seen=sorted(tools.seen),
        delivered=sorted(recall.delivered) if recall is not None else None,
        seconds=round(time.perf_counter() - started, 2),
    )


async def record_question(
    task: Task, config: RunConfig, log: Path, *, models: ModelFactory = infer_model
) -> QuestionResult:
    """Answer ``task`` live, committing every pin to a new log at ``log``."""
    log.unlink(missing_ok=True)
    store = SQLiteEventStore(log)
    try:
        types = build_types()
        answering = PinLedger(store, types)
        judging = PinLedger(store, types)
        result = await answer_question(
            task,
            config,
            answering,
            judging,
            after_answer=[answering],
            after_judge=[judging],
            models=models,
        )
    except BaseException:
        store.close()
        log.unlink(missing_ok=True)
        raise
    store.close()
    return result


async def replay_question(
    task: Task,
    config: RunConfig,
    recorded: Iterable[StoredEvent],
    *,
    models: ModelFactory = infer_model,
) -> QuestionResult:
    """
    Answer ``task`` again offline from ``recorded``, a live run's log.

    Strict: a model call the recording has no pin for raises
    :class:`~anagrapheus.timeline.PinMiss`, so a replay that returns reached no model.
    """
    os.environ.setdefault("OPENROUTER_API_KEY", "unused-in-replay")
    pins = ReplayPins.from_events(recorded, build_types(), on_miss="strict")
    return await answer_question(task, config, pins, pins, models=models)


def _pinned(model: Model, resolver: PinResolver) -> Model:
    return PinnedModel(model, resolver)
