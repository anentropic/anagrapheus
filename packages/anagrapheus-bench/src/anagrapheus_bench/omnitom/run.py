"""
Running an arm over stories, live or batched, and replaying it offline.

Each story gets a log with every model call pinned, and a result.

A run directory holds ``config.json``, ``logs/<story>.db`` and ``results/<story>.json``,
and in batch mode the book, ``batch.db``. Like the BEAM harness, a run resumes: a story
with a result is skipped.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.models import infer_model
from pydantic_ai.usage import RunUsage

from anagrapheus.provider import PinnedModel
from anagrapheus.timeline import PinLedger, ReplayPins, SQLiteEventStore
from anagrapheus_bench.batch import BatchBook, OpenRouterBatches, batch_models, drive
from anagrapheus_bench.omnitom.arms import Arm, label_a, label_b, label_c, label_h
from anagrapheus_bench.omnitom.data import Labels, Story, split
from anagrapheus_bench.omnitom.fold import omnitom_types
from anagrapheus_bench.omnitom.score import StoryScore, score_story
from anagrapheus_bench.prices import Price, Usage

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence
    from pathlib import Path

    from pydantic_ai.models import Model
    from pydantic_ai.settings import ModelSettings

    from anagrapheus.timeline import PinResolver

__all__ = [
    "OmniConfig",
    "StoryResult",
    "record_story",
    "replay_run",
    "rescore_run",
    "run",
    "select",
]

_log = logging.getLogger("anagrapheus_bench.omnitom")

#: How many times a live story is tried, and the provider answers worth trying again.
_ATTEMPTS = 6
_TRANSIENT = frozenset({408, 425, 429, 500, 502, 503, 504, 529})

type Split = Literal["dev", "test", "all"]
type ModelFactory = Callable[[str], Model]

_ARMS: dict[Arm, Callable[..., Awaitable[list[Labels | None]]]] = {
    "A": label_a,
    "B": label_b,
    "C": label_c,
    "H": label_h,
}


class OmniConfig(BaseModel, frozen=True):
    """Everything that decides a run's results, kept with them."""

    arm: Arm
    model: str
    split: Split
    seed: str = "omnitom"
    #: Stories per category in the development split; the rest are the test split.
    dev_per_category: int = 15
    #: Only the first this-many stories per category of the split (a pilot), or all.
    per_category: int | None = None
    #: Settings passed to every call, e.g. ``{"max_tokens": 4000}``. Part of each pin key.
    settings: dict[str, object] | None = None
    prices: dict[str, Price]
    batch: bool = False
    created: str

    @classmethod
    def new(cls, **fields: object) -> OmniConfig:
        """A config stamped with the current time."""
        return cls.model_validate(
            {**fields, "created": datetime.now(UTC).isoformat(timespec="seconds")}
        )


class StoryResult(BaseModel, frozen=True):
    """One story's labels, score and cost."""

    story_id: int
    category: str
    arm: Arm
    labels: list[Labels | None]
    score: StoryScore
    usage: Usage


def select(stories: Sequence[Story], config: OmniConfig) -> list[Story]:
    """The stories ``config`` runs on: its split, cut to ``per_category`` if set."""
    dev, test = split(list(stories), dev_per_category=config.dev_per_category, seed=config.seed)
    chosen = {"dev": dev, "test": test, "all": sorted(stories, key=lambda s: s.story_id)}[
        config.split
    ]
    if config.per_category is None:
        return chosen
    dev_cut, _ = split(chosen, dev_per_category=config.per_category, seed=config.seed + ":cut")
    return dev_cut


async def label_story(
    story: Story, config: OmniConfig, resolver: PinResolver, models: ModelFactory
) -> StoryResult:
    """Run ``config``'s arm on ``story`` with its model calls resolved by ``resolver``."""
    usage = RunUsage()
    model = PinnedModel(models(config.model), resolver)
    settings = _settings(config)
    labels = await _ARMS[config.arm](story, model, usage, settings)
    return StoryResult(
        story_id=story.story_id,
        category=story.story_category,
        arm=config.arm,
        labels=labels,
        score=score_story(story, labels),
        usage=Usage.of(usage, config.prices.get(config.model)),
    )


def _settings(config: OmniConfig) -> ModelSettings | None:
    if config.settings is None:
        return None
    return config.settings  # pyright: ignore[reportReturnType] -- a ModelSettings dict


async def record_story(
    story: Story, config: OmniConfig, log: Path, *, models: ModelFactory = infer_model
) -> StoryResult:
    """Label ``story`` live, committing every pin to a new log at ``log``."""
    log.unlink(missing_ok=True)
    store = SQLiteEventStore(log)
    try:
        ledger = PinLedger(store, omnitom_types())
        result = await label_story(story, config, ledger, models)
        ledger.commit()
    except BaseException:
        store.close()
        log.unlink(missing_ok=True)
        raise
    store.close()
    return result


async def run(
    config: OmniConfig,
    stories: Sequence[Story],
    out: Path,
    *,
    concurrency: int = 4,
    models: ModelFactory = infer_model,
    batches: OpenRouterBatches | None = None,
    poll_seconds: float = 60.0,
    retry_seconds: float = 20.0,
) -> list[StoryResult]:
    """
    Label every selected story without a result; return the new results.

    Live, a story the provider refuses for the moment (rate limit, overload, a server
    error) is tried again, ``retry_seconds`` times its attempt number later, up to
    :data:`_ATTEMPTS` times. Every pin of a failed attempt is discarded with its log.
    """
    (out / "logs").mkdir(parents=True, exist_ok=True)
    (out / "results").mkdir(parents=True, exist_ok=True)
    chosen = select(stories, config)
    todo = {s.story_id: s for s in chosen if not _result_path(out, s.story_id).exists()}
    _log.info("%d selected, %d to label", len(chosen), len(todo))
    done: list[StoryResult] = []

    async def one(story_id: int, factory: ModelFactory) -> StoryResult:
        story = todo[story_id]
        result = await record_story(story, config, _log_path(out, story_id), models=factory)
        _result_path(out, story_id).write_text(result.model_dump_json(indent=1))
        done.append(result)
        _log.info(
            "story %d %s overall %.2f $%.4f",
            story_id,
            story.story_category,
            result.score.overall,
            result.usage.cost_usd,
        )
        return result

    if config.batch:
        book = BatchBook(out / "batch.db")
        client = batches if batches is not None else OpenRouterBatches()
        try:
            factory = batch_models(book)
            outcome = await drive(
                list(todo),
                lambda story_id: one(story_id, factory),
                book=book,
                batches=client,
                concurrency=concurrency,
                poll_seconds=poll_seconds,
            )
        finally:
            if batches is None:
                await client.aclose()
            book.close()
        for story_id, error in outcome.failed.items():
            _log.error("story %d failed: %r", story_id, error)
        return done

    gate = asyncio.Semaphore(concurrency)

    async def live(story_id: int) -> None:
        async with gate:
            for attempt in range(1, _ATTEMPTS + 1):
                try:
                    await one(story_id, models)
                    return
                except ModelHTTPError as error:
                    if error.status_code not in _TRANSIENT or attempt == _ATTEMPTS:
                        _log.error("story %d failed: %r", story_id, error)
                        return
                    wait = retry_seconds * attempt
                    _log.info(
                        "story %d: %d from the provider; retrying in %.0fs",
                        story_id,
                        error.status_code,
                        wait,
                    )
                    await asyncio.sleep(wait)
                except Exception as error:  # noqa: BLE001 -- a provider can fail any way
                    _log.error("story %d failed: %r", story_id, error)
                    return

    await asyncio.gather(*(live(story_id) for story_id in todo))
    return done


async def replay_run(
    stories: Sequence[Story], out: Path, *, models: ModelFactory = infer_model
) -> tuple[int, list[int]]:
    """Replay every recorded story offline; how many, and the ids whose result differs."""
    os.environ.setdefault("OPENROUTER_API_KEY", "unused-in-replay")
    config = load_config(out)
    by_id = {s.story_id: s for s in stories}
    differ: list[int] = []
    results = load_results(out)
    for recorded in results:
        store = SQLiteEventStore(_log_path(out, recorded.story_id))
        events = list(store.read())
        store.close()
        pins = ReplayPins.from_events(events, omnitom_types(), on_miss="strict")
        again = await label_story(by_id[recorded.story_id], config, pins, models)
        if again != recorded:
            differ.append(recorded.story_id)
    return len(results), differ


async def rescore_run(
    stories: Sequence[Story], src: Path, dest: Path, *, models: ModelFactory = infer_model
) -> list[StoryResult]:
    """
    Label ``src``'s stories again from their logs into ``dest``, reaching no model.

    Every model call is answered from its pin, so only the code after the calls runs
    afresh: for arm B, the derivation through the belief store. A change to it is scored
    this way at no cost. ``dest`` gets ``src``'s config and logs and the new results.
    """
    os.environ.setdefault("OPENROUTER_API_KEY", "unused-in-replay")
    config = load_config(src)
    (dest / "logs").mkdir(parents=True, exist_ok=True)
    (dest / "results").mkdir(parents=True, exist_ok=True)
    (dest / "config.json").write_text(config.model_dump_json(indent=1))
    by_id = {s.story_id: s for s in stories}
    rescored: list[StoryResult] = []
    for recorded in load_results(src):
        log = _log_path(src, recorded.story_id)
        shutil.copy2(log, _log_path(dest, recorded.story_id))
        store = SQLiteEventStore(log)
        events = list(store.read())
        store.close()
        pins = ReplayPins.from_events(events, omnitom_types(), on_miss="strict")
        result = await label_story(by_id[recorded.story_id], config, pins, models)
        _result_path(dest, recorded.story_id).write_text(result.model_dump_json(indent=1))
        rescored.append(result)
    return rescored


def load_config(out: Path) -> OmniConfig:
    """The config a run in ``out`` was started with."""
    return OmniConfig.model_validate_json((out / "config.json").read_text())


def load_results(out: Path) -> list[StoryResult]:
    """Every story result in ``out``, in story order."""
    paths = sorted((out / "results").glob("*.json"), key=lambda p: int(p.stem))
    return [StoryResult.model_validate_json(p.read_text()) for p in paths]


def _result_path(out: Path, story_id: int) -> Path:
    return out / "results" / f"{story_id}.json"


def _log_path(out: Path, story_id: int) -> Path:
    return out / "logs" / f"{story_id}.db"
