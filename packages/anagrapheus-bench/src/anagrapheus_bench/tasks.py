"""
What the runner needs from a benchmark question, for LongMemEval and for BEAM.

A :class:`Task` says what the answering agent is told and asked, provides the haystack
its tools search (with where the evidence is), and grades a response through a judge
model. The runner (:mod:`anagrapheus_bench.run`) does the rest the same way for both.

The haystack is not part of a question's log. A LongMemEval haystack is rebuilt in
memory for every question, live and replayed alike; a BEAM conversation was built once
by ``prepare`` and is opened read-only. Arm B's haystack is a conversation's extraction
(the conversation plus the beliefs an extractor wrote into a copy of it, see
:mod:`anagrapheus_bench.extract`), copied for the question so the extraction is never
written, with its beliefs folded. Either way it is the same every time, so a log need
only hold the pins.
"""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, NamedTuple, Protocol, cast

from pydantic_ai import Agent

from anagrapheus.timeline import SQLiteEventStore
from anagrapheus_bench import beam
from anagrapheus_bench.batch import is_deferred
from anagrapheus_bench.dataset import load, parse_date
from anagrapheus_bench.ingest import ingest
from anagrapheus_bench.judge import JUDGE_SETTINGS, judge_prompt, label_of
from anagrapheus_memory.beliefs import read_beliefs

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence
    from contextlib import AbstractContextManager
    from pathlib import Path

    from pydantic_ai.models import Model
    from pydantic_ai.settings import ModelSettings
    from pydantic_ai.usage import RunUsage

    from anagrapheus.timeline import EventTypeRegistry
    from anagrapheus_bench.dataset import Instance
    from anagrapheus_memory.beliefs import Belief

__all__ = [
    "ANSWER_INSTRUCTIONS",
    "Arm",
    "BeamTask",
    "BeliefSource",
    "Benchmark",
    "Grade",
    "Haystack",
    "JudgeInput",
    "LongMemEvalTask",
    "Task",
    "judge_input",
    "judge_settings",
    "load_task",
]

#: ``published`` marks another system's answers, imported to be graded; it is never run.
type Arm = Literal["A", "A-sub", "B", "none", "published"]
type Benchmark = Literal["longmemeval", "beam"]

#: How an answer is put in front of the judge (_design/08 §16, steps 9-11): as written;
#: with its whitespace collapsed into one paragraph; or collapsed, with the question and
#: the reference answer shown beside the rubric item.
type JudgeInput = Literal["verbatim", "flat", "context"]

_ACCESS: dict[Arm, str] = {
    "A": "search it",
    "A-sub": "call recall",
    "B": "search it or look up the facts extracted from it",
}
_HOW: dict[Arm, str] = {
    "A": "\n\nSearch several ways (different words, names, synonyms) and read the sessions "
    "around good hits before answering.",
    "A-sub": "\n\nThe recall tool searches the log for you and returns quoted excerpts with "
    "their dates. Call it once before answering.",
    "B": "\n\nStart with search_beliefs: facts extracted ahead of time from what the user "
    "said, each value listed with the date it was stated. They are a shortcut, not the "
    "record. One belief can mix different things that share a name, and facts can be "
    "missing, so check a belief's sources with read_belief before relying on it, and "
    "search the conversations (several ways, reading the sessions around good hits) "
    "when the beliefs do not settle the question.",
}

# LongMemEval asks each question on a date, given with it. Unchanged since M0: the
# instructions are part of every pin key, so changing them would break M0's replays.
_LONGMEMEVAL = """\
You answer a question about a user's past conversations with an AI assistant. The \
conversations are stored in a log you cannot see until you {access}. Today's date, \
when the question is asked, is given with the question.

- Answer from what the conversations say, not from general knowledge.
- Facts change over time: when the user said different things at different times, the \
most recent statement is the current one. Mention the dates you relied on.
- For questions about time (how long ago, in what order, how many days between), work \
it out from the session dates and today's date.
- If the conversations do not contain the information, say that you don't know rather \
than guessing.

End with a short, direct answer."""

# BEAM asks questions undated, and tests contradiction resolution apart from knowledge
# update: an update replaces a fact, a contradiction is two claims neither replaces.
_BEAM = """\
You answer a question about a user's past conversations with an AI assistant. The \
conversations are stored in a log you cannot see until you {access}. Each session in \
the log has a date.

- Answer from what the conversations say, not from general knowledge.
- Facts change over time: when the user updated something they said earlier, the most \
recent statement is the current one. Mention the dates you relied on.
- If the user said things that contradict each other, and nothing shows that one \
replaced the other, point out the contradiction and ask which is correct rather than \
picking one.
- For questions about time (in what order, how many days between), work it out from \
the dates the conversations mention and the session dates.
- If the conversations do not contain the information, say that you don't know rather \
than guessing.

End with a short, direct answer."""

#: The sentence of the BEAM instructions that is about reaching the log with tools.
_REACH = "The conversations are stored in a log you cannot see until you {access}. "

#: The answering agent's instructions, by benchmark and arm.
ANSWER_INSTRUCTIONS: dict[Benchmark, dict[Arm, str]] = {
    # No arm B for LongMemEval: it has no extraction to hold beliefs.
    "longmemeval": {
        arm: _LONGMEMEVAL.format(access=_ACCESS[arm]) + _HOW[arm] for arm in ("A", "A-sub")
    },
    # The no-tools control is told the same, less the one sentence about reaching the log.
    "beam": {
        "none": _BEAM.replace(_REACH, ""),
        **{arm: _BEAM.format(access=_ACCESS[arm]) + _HOW[arm] for arm in _HOW},
    },
}


@dataclass(frozen=True)
class Haystack:
    """What the search tools read, and the ``seq`` of every evidence turn in it."""

    connection: sqlite3.Connection
    evidence: frozenset[int]
    #: The extracted beliefs, folded from the log, when the haystack is an extraction.
    beliefs: Sequence[Belief] | None = None


class BeliefSource(NamedTuple):
    """Which extraction arm B reads: the extractor's model and its instructions' version."""

    extractor: str
    instructions: str


class Grade(NamedTuple):
    """A judge's verdict on one response."""

    #: From 0 to 1. LongMemEval's is 0 or 1; BEAM's is the mean of its rubric scores.
    score: float
    #: Each rubric item's score (BEAM), or ``None``.
    rubric_scores: list[float] | None
    #: What the judge said, every reply in order.
    reply: str


class Task(Protocol):
    """One question, as the runner asks it."""

    @property
    def question_id(self) -> str: ...
    @property
    def question_type(self) -> str: ...
    @property
    def abstention(self) -> bool: ...

    def instructions(self, arm: Arm) -> str:
        """The answering agent's instructions."""
        ...

    def prompt(self) -> str:
        """What the answering agent is asked."""
        ...

    def haystack(
        self, types: EventTypeRegistry, *, beliefs: BeliefSource | None = None
    ) -> AbstractContextManager[Haystack]:
        """
        Open the haystack for the length of the ``with`` block.

        With ``beliefs``, open that extraction instead, its beliefs folded (arm B).
        """
        ...

    async def grade(
        self,
        response: str,
        judge: Model,
        usage: RunUsage,
        *,
        judge_name: str,
        shown: JudgeInput = "verbatim",
    ) -> Grade:
        """
        Grade ``response`` with ``judge``, adding its use to ``usage``.

        ``judge_name`` is the judge's model string, which decides its settings
        (:func:`judge_settings`); ``shown`` is how the judge is shown the response
        (:func:`judge_input`).
        """
        ...


@dataclass(frozen=True)
class LongMemEvalTask:
    """A LongMemEval question: dated, its own haystack, graded yes or no."""

    instance: Instance

    @property
    def question_id(self) -> str:
        return self.instance.question_id

    @property
    def question_type(self) -> str:
        return self.instance.question_type

    @property
    def abstention(self) -> bool:
        return self.instance.abstention

    def instructions(self, arm: Arm) -> str:
        return ANSWER_INSTRUCTIONS["longmemeval"][arm]

    def prompt(self) -> str:
        today = parse_date(self.instance.question_date)
        return f"Today is {today:%A %Y-%m-%d %H:%M}.\n\nQuestion: {self.instance.question}"

    @contextmanager
    def haystack(
        self, types: EventTypeRegistry, *, beliefs: BeliefSource | None = None
    ) -> Generator[Haystack]:
        if beliefs is not None:
            raise ValueError("LongMemEval has no extractions; arm B is BEAM only")
        store = SQLiteEventStore(":memory:")
        try:
            evidence = ingest(self.instance, store, types)
            yield Haystack(store.connection, frozenset(evidence))
        finally:
            store.close()

    async def grade(
        self,
        response: str,
        judge: Model,
        usage: RunUsage,
        *,
        judge_name: str,
        shown: JudgeInput = "verbatim",
    ) -> Grade:
        # LongMemEval's judge already sees the question and the answer: context is flat.
        response = judge_input(response, shown)
        instance = self.instance
        prompt = judge_prompt(
            instance.question_type,
            instance.question,
            instance.answer,
            response,
            abstention=instance.abstention,
        )
        settings = judge_settings(judge_name, JUDGE_SETTINGS)
        result = await Agent(model=judge, model_settings=settings).run(prompt, usage=usage)
        reply = result.output
        return Grade(1.0 if label_of(reply) else 0.0, None, reply)


@dataclass(frozen=True)
class BeamTask:
    """A BEAM probing question: undated, a shared conversation, graded by rubric."""

    question: beam.Question
    #: The prepared tier's directory, holding the conversation's log.
    data: Path

    @property
    def question_id(self) -> str:
        return self.question.question_id

    @property
    def question_type(self) -> str:
        return self.question.question_type

    @property
    def abstention(self) -> bool:
        return self.question.abstention

    def instructions(self, arm: Arm) -> str:
        return ANSWER_INSTRUCTIONS["beam"][arm]

    def prompt(self) -> str:
        return f"Question: {self.question.question}"

    @contextmanager
    def haystack(
        self, types: EventTypeRegistry, *, beliefs: BeliefSource | None = None
    ) -> Generator[Haystack]:
        if beliefs is not None:
            with self._extraction(types, beliefs) as haystack:
                yield haystack
            return
        path = beam.conversation_path(self.data, self.question.conversation_id)
        if not path.exists():
            raise FileNotFoundError(f"{path} is missing; run prepare --benchmark beam")
        connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            yield Haystack(connection, frozenset(self.question.evidence))
        finally:
            connection.close()

    @contextmanager
    def _extraction(self, types: EventTypeRegistry, source: BeliefSource) -> Generator[Haystack]:
        where = beam.beliefs_dir(self.data, source.extractor, source.instructions)
        path = where / f"{self.question.conversation_id.zfill(2)}.db"
        if not path.exists():
            raise FileNotFoundError(f"{path} is missing; run extract")
        # A copy: an event store opens its file read-write, and the extraction is shared.
        with tempfile.TemporaryDirectory(prefix="anagrapheus-bench-") as scratch:
            copy = shutil.copyfile(path, f"{scratch}/haystack.db")
            store = SQLiteEventStore(copy)
            try:
                folded = read_beliefs(store, types)
                yield Haystack(store.connection, frozenset(self.question.evidence), folded)
            finally:
                store.close()

    async def grade(
        self,
        response: str,
        judge: Model,
        usage: RunUsage,
        *,
        judge_name: str,
        shown: JudgeInput = "verbatim",
    ) -> Grade:
        rubric = self.question.rubric
        if not rubric:
            raise ValueError(f"{self.question_id} has no rubric to grade by")
        agent = Agent(model=judge, model_settings=judge_settings(judge_name, beam.JUDGE_SETTINGS))
        response = judge_input(response, shown)
        context = (
            beam.JudgeContext(self.question.question, self.question.answer)
            if shown == "context"
            else None
        )
        scores: list[float] = []
        replies: list[str] = []
        deferred: Exception | None = None
        for item in rubric:
            try:
                result = await agent.run(beam.judge_prompt(item, response, context), usage=usage)
            except Exception as error:
                # Queued for a batch: ask the other items too, so they share its round.
                if not is_deferred(error):
                    raise
                deferred = deferred or error
                continue
            replies.append(result.output)
            scores.append(beam.score_of(result.output))
        if deferred is not None:
            raise deferred
        return Grade(sum(scores) / len(scores), scores, "\n---\n".join(replies))


def judge_input(response: str, mode: JudgeInput) -> str:
    """
    ``response`` as the judge is shown it.

    ``flat`` and ``context`` collapse every run of whitespace, line breaks included,
    into one space.
    The words are unchanged. BEAM's template inlines the answer into one bullet line,
    and gpt-4.1-mini reads a multi-paragraph markdown answer's later lines as part of
    the prompt, so it missed answers that were there. ``verbatim`` is BEAM's own
    protocol, and what every run before the setting existed used.
    """
    return response if mode == "verbatim" else " ".join(response.split())


def judge_settings(judge: str, settings: ModelSettings) -> ModelSettings:
    """
    A benchmark's judge settings, as ``judge`` can take them.

    Unchanged for every judge but Anthropic's. Claude Sonnet 5.5 and Opus 5.5 refuse a
    non-default ``temperature`` (and the Anthropic API refuses any from version
    2026-10-21), so it is dropped; they think before answering, so an output cap below
    :data:`MIN_THINKING_TOKENS` (LongMemEval's is 10) is raised to it. A Claude judge's
    grade is therefore not drawn at temperature 0: run to run it can vary, which the
    pins make moot for a recorded regrade.
    """
    if not _is_anthropic(judge):
        return settings
    kept: dict[str, object] = {k: v for k, v in settings.items() if k not in _SAMPLING}
    cap = kept.get("max_tokens")
    if isinstance(cap, int) and cap < MIN_THINKING_TOKENS:
        kept["max_tokens"] = MIN_THINKING_TOKENS
    return cast("ModelSettings", kept)


#: The smallest output cap given to a judge that thinks before it answers.
MIN_THINKING_TOKENS = 4096

_SAMPLING = frozenset({"temperature", "top_p", "top_k"})


def _is_anthropic(model: str) -> bool:
    provider, _, name = model.partition(":")
    return provider == "anthropic" or name.startswith("anthropic/")


def load_task(benchmark: Benchmark, data: Path, question_id: str) -> Task:
    """Load one prepared question of ``benchmark`` from ``data``."""
    if benchmark == "beam":
        return BeamTask(beam.load_question(data, question_id), data)
    return LongMemEvalTask(load(data, question_id))
