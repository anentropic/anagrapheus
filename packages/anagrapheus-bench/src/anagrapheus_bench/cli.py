"""
The ``anagrapheus-bench`` command: prepare the data, run an arm, report, replay.

    anagrapheus-bench prepare --source longmemeval_s_cleaned.json
    anagrapheus-bench prepare --benchmark beam --source 1M.parquet --tier 1m
    anagrapheus-bench run bench-runs/a-deepseek --arm A \
        --model openrouter:deepseek/deepseek-v4.1-flash --per-type 10
    anagrapheus-bench run bench-runs/beam-a-deepseek --benchmark beam --arm A \
        --model openrouter:deepseek/deepseek-v4.1-flash --per-type 10
    anagrapheus-bench run bench-runs/beam-b-deepseek-dev --benchmark beam --arm B \
        --model openrouter:deepseek/deepseek-v4.1-flash --conversations 1,5,20
    anagrapheus-bench report bench-runs/a-deepseek
    anagrapheus-bench replay bench-runs/a-deepseek
    anagrapheus-bench regrade bench-runs/a-deepseek \
        --judge openrouter:anthropic/claude-sonnet-5.5
    anagrapheus-bench regrade bench-runs/beam-b-deepseek-dev \
        --judge openrouter:openai/gpt-4.1-mini --judge-input verbatim
    anagrapheus-bench regrade bench-runs/a-deepseek --batch \
        --judge openrouter:openai/gpt-5.6-luna
    anagrapheus-bench analyze --write bench-runs/m3-analysis.md
    anagrapheus-bench handcheck draw bench-runs/m3-handcheck
    anagrapheus-bench extract --conversations 1,5 \
        --extractor openrouter:anthropic/claude-haiku-5.5

A run directory holds ``config.json``, one log per question under ``logs/`` (every pin;
M0's logs also hold the haystack) and one result per question under ``results/``.
``run`` resumes: a question with a result is skipped, so a run that stopped part-way is
finished by running it again.

``run --batch`` and ``regrade --batch`` make every model call through OpenRouter's Batch
API, at its batch prices, in lockstep rounds (:mod:`anagrapheus_bench.batch`). The pins and
logs are the same as a live run's, and replay the same way. The book of requests and
answers is ``batch.db`` in the run (or regrade) directory; running the command again
resumes, waiting for any batch still open first.

BEAM runs grade with :data:`~anagrapheus_bench.beam.PRIMARY_JUDGE`, shown the question and
reference answer; the secondary grade, BEAM's own judge and protocol, is a ``regrade``
with ``--judge openrouter:openai/gpt-4.1-mini --judge-input verbatim`` (_design/08 §16).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, cast

from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.models import infer_model

from anagrapheus.timeline import SQLiteEventStore
from anagrapheus_bench import analysis, beam, dataset
from anagrapheus_bench.batch import (
    BatchAPIError,
    BatchBook,
    OpenRouterBatches,
    batch_models,
    drive,
)
from anagrapheus_bench.dataset import read_index, select
from anagrapheus_bench.extract import (
    DEFAULT_EXTRACTOR,
    LATEST,
    beliefs_dir,
    coverage,
    extract,
    load_extracted,
    replay_extraction,
)
from anagrapheus_bench.handmark import Key, draw_sheet, read_marks, score_marks
from anagrapheus_bench.judge import OFFICIAL_JUDGE
from anagrapheus_bench.prices import fetch_prices
from anagrapheus_bench.published import VENDORS, import_run, read_published
from anagrapheus_bench.regrade import (
    RegradeConfig,
    Regraded,
    agreement,
    record_regrade,
    regrade_dir,
    replay_regrade,
)
from anagrapheus_bench.rejudge import rejudge_report
from anagrapheus_bench.report import load_config, load_results, summarize
from anagrapheus_bench.run import RunConfig, build_types, record_question, replay_question
from anagrapheus_bench.tasks import Arm, Benchmark, JudgeInput, load_task
from anagrapheus_memory.beliefs import INSTRUCTIONS

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Sequence

    from anagrapheus.timeline import StoredEvent
    from anagrapheus_bench.batch import Outcome
    from anagrapheus_bench.dataset import IndexEntry
    from anagrapheus_bench.published import Vendor
    from anagrapheus_bench.run import ModelFactory, QuestionResult

__all__ = [
    "RunStopped",
    "load_regrade_config",
    "load_regrades",
    "main",
    "regrade",
    "replay_regrades",
    "replay_run",
    "run",
]

_log = logging.getLogger("anagrapheus_bench")

#: How many times a question is tried before the run moves on without it.
ATTEMPTS = 3

#: Provider answers that no retry will change: a bad or expired key, no credit.
_FATAL_STATUS = frozenset({401, 402, 403})


class RunStopped(RuntimeError):
    """The provider refused in a way that stops the whole run (see :data:`_FATAL_STATUS`)."""


async def run(
    config: RunConfig,
    data: Path,
    out: Path,
    *,
    concurrency: int = 4,
    models: ModelFactory = infer_model,
    batches: OpenRouterBatches | None = None,
    retry_errors: bool = False,
    poll_seconds: float = 60.0,
) -> list[QuestionResult]:
    """
    Answer every selected question that has no result yet; return the new results.

    A run whose config says ``batch`` makes its model calls through OpenRouter's Batch
    API in lockstep rounds (see :mod:`anagrapheus_bench.batch`), keeping its book in
    ``out/batch.db``. ``models`` is then unused; ``batches`` is the API client (tests pass
    a fake), polled every ``poll_seconds``. ``retry_errors`` queues afresh the requests a
    batch answered with an error, which otherwise fail their questions the same way every
    time.
    """
    (out / "logs").mkdir(parents=True, exist_ok=True)
    (out / "results").mkdir(parents=True, exist_ok=True)
    entries = _selected(config, data)
    todo = [entry for entry in entries if not _result_path(out, entry.question_id).exists()]
    _log.info("%d selected, %d to run", len(entries), len(todo))
    done: list[QuestionResult] = []

    async def answer(entry: IndexEntry, models: ModelFactory) -> QuestionResult:
        task = load_task(config.benchmark, data, entry.question_id)
        log = out / "logs" / f"{entry.question_id}.db"
        result = await record_question(task, config, log, models=models)
        _result_path(out, entry.question_id).write_text(result.model_dump_json(indent=1))
        done.append(result)
        _log.info(
            "%s %s score %.2f $%.4f",
            entry.question_id,
            entry.question_type,
            result.score,
            result.cost_usd,
        )
        return result

    if config.batch:
        by_id = {entry.question_id: entry for entry in todo}
        await _batched(
            list(by_id),
            lambda question_id, batch_models: answer(by_id[question_id], batch_models),
            out,
            concurrency=concurrency,
            batches=batches,
            retry_errors=retry_errors,
            poll_seconds=poll_seconds,
        )
        return done

    gate = asyncio.Semaphore(concurrency)

    async def one(entry: IndexEntry) -> None:
        async with gate:
            await _attempt(entry.question_id, lambda: answer(entry, models))

    await asyncio.gather(*(one(entry) for entry in todo))
    return done


async def _batched[T](
    units: Sequence[str],
    attempt: Callable[[str, ModelFactory], Awaitable[T]],
    where: Path,
    *,
    concurrency: int,
    batches: OpenRouterBatches | None,
    retry_errors: bool,
    poll_seconds: float,
) -> Outcome[str, T]:
    """
    Run ``attempt`` over ``units`` through the Batch API, with the book in ``where``.

    A unit that fails is logged and left without a result, as a live run leaves one that
    failed every attempt; the next run tries it again. A refusal that stops a live run
    (no credit, a bad key) stops this one too.
    """
    book = BatchBook(where / "batch.db")
    client = batches if batches is not None else OpenRouterBatches()
    try:
        if retry_errors:
            _log.info("queued %d errored request(s) afresh", book.forget_errors())
        models = batch_models(book)
        outcome = await drive(
            units,
            lambda unit: attempt(unit, models),
            book=book,
            batches=client,
            concurrency=concurrency,
            poll_seconds=poll_seconds,
        )
    finally:
        if batches is None:
            await client.aclose()
        counts = book.counts()
        cost = book.cost_usd()
        book.close()
    for unit, error in outcome.failed.items():
        if isinstance(error, ModelHTTPError) and error.status_code in _FATAL_STATUS:
            raise RunStopped(f"{error.status_code}: {error.body}") from error
        _log.error("%s failed: %r", unit, error)
    _log.info(
        "batch mode: %d done, %d failed in %d round(s); book %s; batches cost $%.4f",
        len(outcome.done),
        len(outcome.failed),
        outcome.rounds,
        counts,
        cost,
    )
    return outcome


async def replay_run(
    data: Path, out: Path, *, models: ModelFactory = infer_model
) -> tuple[int, list[str]]:
    """
    Replay every recorded question offline; return how many, and the ids that differ.

    Each question runs over its haystack again with every model call answered from its
    log, strictly, so finishing at all means no model was reached.
    """
    config = load_config(out)
    recorded = load_results(out)
    differ: list[str] = []
    for result in recorded:
        events = _events(out / "logs" / f"{result.question_id}.db")
        task = load_task(config.benchmark, data, result.question_id)
        again = await replay_question(task, config, events, models=models)
        if again.model_dump(exclude={"seconds"}) != result.model_dump(exclude={"seconds"}):
            differ.append(result.question_id)
    return len(recorded), differ


async def regrade(
    config: RegradeConfig,
    data: Path,
    out: Path,
    *,
    concurrency: int = 4,
    models: ModelFactory = infer_model,
    batches: OpenRouterBatches | None = None,
    retry_errors: bool = False,
    poll_seconds: float = 60.0,
    only: Collection[str] | None = None,
) -> list[Regraded]:
    """
    Grade every answer in the run under ``out`` again with ``config``'s judge.

    With ``only``, just those questions; the rest can be graded later by another call.
    Answers cut short are skipped: they were never graded. Resumes like :func:`run`, and
    batches like it too when ``config`` says ``batch``, keeping its book beside the
    regrade's logs.
    """
    run_config = load_config(out)
    where = regrade_dir(out, config.judge, config.judge_input)
    (where / "logs").mkdir(parents=True, exist_ok=True)
    (where / "results").mkdir(parents=True, exist_ok=True)
    if not (where / "config.json").exists():
        (where / "config.json").write_text(config.model_dump_json(indent=1))
    results = load_results(out)
    if only is not None and (unknown := set(only) - {r.question_id for r in results}):
        raise ValueError(f"not in {out}: {sorted(unknown)[:5]}")
    answered = [r for r in results if r.error is None and (only is None or r.question_id in only)]
    todo = [r for r in answered if not _result_path(where, r.question_id).exists()]
    _log.info("%d answered, %d to regrade with %s", len(answered), len(todo), config.judge)
    done: list[Regraded] = []

    async def grade(result: QuestionResult, models: ModelFactory) -> Regraded:
        task = load_task(run_config.benchmark, data, result.question_id)
        log = where / "logs" / f"{result.question_id}.db"
        regraded = await record_regrade(task, result, config, log, models=models)
        _result_path(where, result.question_id).write_text(regraded.model_dump_json(indent=1))
        done.append(regraded)
        _log.info(
            "%s score %.2f -> %.2f $%.4f",
            result.question_id,
            result.score,
            regraded.score,
            regraded.judge.cost_usd,
        )
        return regraded

    if config.batch:
        by_id = {result.question_id: result for result in todo}
        await _batched(
            list(by_id),
            lambda question_id, batch_models: grade(by_id[question_id], batch_models),
            where,
            concurrency=concurrency,
            batches=batches,
            retry_errors=retry_errors,
            poll_seconds=poll_seconds,
        )
        return done

    gate = asyncio.Semaphore(concurrency)

    async def one(result: QuestionResult) -> None:
        async with gate:
            await _attempt(result.question_id, lambda: grade(result, models))

    await asyncio.gather(*(one(result) for result in todo))
    return done


async def replay_regrades(
    data: Path,
    out: Path,
    judge: str,
    judge_input: JudgeInput = "verbatim",
    *,
    models: ModelFactory = infer_model,
) -> tuple[int, list[str]]:
    """Replay a regrade offline from its logs; return how many, and the ids that differ."""
    run_config = load_config(out)
    where = regrade_dir(out, judge, judge_input)
    config = load_regrade_config(where)
    answers = {r.question_id: r for r in load_results(out)}
    recorded = load_regrades(where)
    differ: list[str] = []
    for regraded in recorded:
        events = _events(where / "logs" / f"{regraded.question_id}.db")
        task = load_task(run_config.benchmark, data, regraded.question_id)
        again = await replay_regrade(
            task, answers[regraded.question_id], config, events, models=models
        )
        if again.model_dump(exclude={"seconds"}) != regraded.model_dump(exclude={"seconds"}):
            differ.append(regraded.question_id)
    return len(recorded), differ


def load_regrade_config(where: Path) -> RegradeConfig:
    """The config a regrade in ``where`` was started with."""
    return RegradeConfig.model_validate_json((where / "config.json").read_text())


def load_regrades(where: Path) -> list[Regraded]:
    """Every regraded answer in ``where``, in question-id order."""
    paths = sorted((where / "results").glob("*.json"))
    return [Regraded.model_validate_json(path.read_text()) for path in paths]


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point."""
    args = _parser().parse_args(argv)
    os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    command = cast("str", args.command)
    benchmark = cast("Benchmark", getattr(args, "benchmark", "longmemeval"))
    if command == "prepare":
        data = _data(args, benchmark)
        if benchmark == "beam":
            rows = beam.read_parquet(Path(args.source))
            entries = beam.prepare(rows, data, build_types(), tier=cast("str", args.tier))
        else:
            entries = dataset.prepare(Path(args.source), data, types=_types(args.types, benchmark))
        print(f"prepared {len(entries)} question(s) in {data}")
    elif command == "run":
        out = Path(args.out)
        config = _config(args, out)
        try:
            asyncio.run(
                run(
                    config,
                    _data(args, benchmark),
                    out,
                    concurrency=args.concurrency,
                    retry_errors=args.retry_errors,
                )
            )
        except (RunStopped, BatchAPIError) as stopped:
            print(f"run stopped, the provider refused: {stopped}", file=sys.stderr)
            return 2
        print(summarize(config, load_results(out)))
    elif command == "report":
        out = Path(args.out)
        print(summarize(load_config(out), load_results(out)))
    elif command == "analyze":
        return _analyze_command(args)
    elif command == "rejudge":
        page = rejudge_report(
            Path(args.runs), Path(args.sample).read_text().split(), third=args.third
        )
        if args.write:
            Path(args.write).write_text(page)
        print(page)
    elif command == "handmark":
        key_path = Path(args.key) / "key.json"
        if args.marks:
            key = Key.model_validate_json(key_path.read_text())
            print(score_marks(key, read_marks(Path(args.marks), key)))
        else:
            sample = Path(args.sample).read_text().split()
            key = draw_sheet(
                Path(args.runs), _data(args, "beam"), sample, Path(args.dir), Path(args.key)
            )
            print(f"{len(key.items)} items of {key.pool} in {args.dir}/sheet.html; key: {key_path}")
    elif command == "handcheck":
        return _handcheck_command(args)
    elif command == "regrade":
        return _regrade_command(args)
    elif command == "import-published":
        vendor = cast("Vendor", args.vendor)
        answers = read_published(vendor, Path(args.source))
        count = import_run(
            vendor,
            answers,
            _data(args, "beam"),
            Path(args.out),
            answerer=args.answerer,
            judge=args.judge,
        )
        print(f"imported {count} {vendor} answer(s) into {args.out}")
    elif command == "extract":
        return _extract_command(args)
    else:
        out = Path(args.out)
        data = _data(args, load_config(out).benchmark)
        count, differ = asyncio.run(replay_run(data, out))
        print(f"replayed {count} question(s) offline; {len(differ)} differ")
        for question_id in differ:
            print(f"  differs: {question_id}")
        return 1 if differ else 0
    return 0


def _regrade_command(args: argparse.Namespace) -> int:
    out = Path(args.out)
    judge = cast("str", args.judge)
    shown = cast("JudgeInput", args.judge_input)
    data = _data(args, load_config(out).benchmark)
    where = regrade_dir(out, judge, shown)
    if args.replay:
        count, differ = asyncio.run(replay_regrades(data, out, judge, shown))
        print(f"replayed {count} regrade(s) offline; {len(differ)} differ")
        for question_id in differ:
            print(f"  differs: {question_id}")
        return 1 if differ else 0
    batch = cast("bool", args.batch)
    if (where / "config.json").exists():
        config = load_regrade_config(where)
        if config.batch != batch:
            sys.exit(f"{where} was started {'with' if config.batch else 'without'} --batch")
    else:
        config = RegradeConfig.new(
            judge, fetch_prices([judge], batch=batch), judge_input=shown, batch=batch
        )
    try:
        asyncio.run(
            regrade(
                config,
                data,
                out,
                concurrency=args.concurrency,
                retry_errors=args.retry_errors,
                only=Path(args.questions).read_text().split() if args.questions else None,
            )
        )
    except (RunStopped, BatchAPIError) as stopped:
        print(f"regrade stopped, the provider refused: {stopped}", file=sys.stderr)
        return 2
    first = load_config(out)
    report = agreement(
        load_results(out),
        load_regrades(where),
        first=f"{first.judge} ({first.judge_input})",
        second=f"{judge} ({shown})",
    )
    (where / "agreement.md").write_text(report)
    print(report)
    return 0


def _extract_command(args: argparse.Namespace) -> int:
    data = _data(args, "beam")
    extractor = cast("str", args.extractor)
    conversations = [c.strip() for c in cast("str", args.conversations).split(",") if c.strip()]
    version = cast("str", args.instructions)
    where = beliefs_dir(data, extractor, version)
    if args.replay:
        differ = [
            c
            for c in conversations
            if not asyncio.run(
                replay_extraction(
                    data, c, extractor, where / f"replay-{c}.db", instructions=version
                )
            )
        ]
        print(f"replayed {len(conversations)} extraction(s) offline; {len(differ)} differ")
        for conversation_id in differ:
            print(f"  differs: {conversation_id}")
        return 1 if differ else 0
    price = fetch_prices([extractor])[extractor]
    todo = [c for c in conversations if load_extracted(data, extractor, c, version) is None]

    async def one(conversation_id: str, limit: asyncio.Semaphore) -> None:
        async with limit:
            done = await _attempt(
                f"conversation {conversation_id}",
                lambda: extract(data, conversation_id, extractor, price, instructions=version),
            )
            if done is not None:
                _log.info(
                    "conversation %s: %d chunk(s), %d fact(s), %d belief(s), $%.4f",
                    conversation_id,
                    done.chunks,
                    done.facts,
                    done.beliefs,
                    done.usage.cost_usd,
                )

    async def every() -> None:
        limit = asyncio.Semaphore(cast("int", args.concurrency))
        await asyncio.gather(*(one(c, limit) for c in todo))

    try:
        asyncio.run(every())
    except RunStopped as stopped:
        print(f"extraction stopped, the provider refused: {stopped}", file=sys.stderr)
        return 2
    for conversation_id in conversations:
        done = load_extracted(data, extractor, conversation_id, version)
        if done is None:
            print(f"conversation {conversation_id}: not extracted")
            continue
        summary = (
            f"conversation {conversation_id}: {done.messages} message(s) in {done.chunks} "
            f"chunk(s), {done.facts} fact(s) ({done.dropped} dropped), {done.beliefs} "
            f"belief(s), {done.entities} entities, ${done.usage.cost_usd:.4f}, "
            f"{done.seconds:.0f}s"
        )
        if args.no_coverage:
            print(summary)
            continue
        page = coverage(data, extractor, conversation_id, beam.MAIN_TYPES, version)
        (where / f"coverage-{conversation_id.zfill(2)}.md").write_text(page)
        print(f"{summary}; {page.splitlines()[2]}")
    return 0


def _analyze_command(args: argparse.Namespace) -> int:
    design = analysis.DEV if args.dev else analysis.M3
    try:
        if args.floor:
            floor = analysis.FLOOR_DEV if args.dev else analysis.FLOOR
            page = analysis.floor_report(floor, Path(args.runs), _data(args, "beam"))
        else:
            page = analysis.analyze(design, Path(args.runs), _data(args, "beam"))
    except analysis.AnalysisError as error:
        print(f"cannot analyse: {error}", file=sys.stderr)
        return 1
    if args.write:
        Path(args.write).write_text(page)
    print(page)
    return 0


def _handcheck_command(args: argparse.Namespace) -> int:
    design = analysis.DEV if args.dev else analysis.M3
    out = Path(args.dir)
    try:
        if args.step == "draw":
            drawn = analysis.draw_handcheck(design, Path(args.runs), _data(args, "beam"), out)
            print(f"drew {drawn} answer(s) into {out}: fill in grades.csv from sheet.md")
        else:
            print(analysis.score_handcheck(out))
    except analysis.AnalysisError as error:
        print(f"cannot hand-check: {error}", file=sys.stderr)
        return 1
    return 0


async def _attempt[T](label: str, make: Callable[[], Awaitable[T]]) -> T | None:
    """
    Await ``make()`` up to :data:`ATTEMPTS` times; ``None`` if every attempt failed.

    A provider refusal in :data:`_FATAL_STATUS` stops the whole run instead.
    """
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return await make()
        except ModelHTTPError as error:
            if error.status_code in _FATAL_STATUS:
                raise RunStopped(f"{error.status_code}: {error.body}") from error
            _log.warning("%s attempt %d failed: %r", label, attempt, error)
        except Exception as error:  # noqa: BLE001 -- a provider can fail any way
            _log.warning("%s attempt %d failed: %r", label, attempt, error)
        await asyncio.sleep(5 * attempt)
    _log.error("%s gave up after %d attempts", label, ATTEMPTS)
    return None


def _events(path: Path) -> list[StoredEvent]:
    store = SQLiteEventStore(path)
    try:
        return list(store.read())
    finally:
        store.close()


def _config(args: argparse.Namespace, out: Path) -> RunConfig:
    """A new run's config, or the existing one if ``out`` holds a compatible run."""
    benchmark = cast("Benchmark", args.benchmark)
    arm = cast("Arm", args.arm)
    model, retriever, judge = (
        cast("str", args.model),
        cast("str | None", args.retriever),
        cast("str | None", args.judge)
        or (beam.PRIMARY_JUDGE if benchmark == "beam" else OFFICIAL_JUDGE),
    )
    types, per_type, seed = (
        _types(args.types, benchmark),
        cast("int | None", args.per_type),
        cast("str", args.seed),
    )
    extractor, instructions = (
        (cast("str", args.extractor), cast("str", args.instructions))
        if arm == "B"
        else (None, None)
    )
    shown = cast("JudgeInput | None", args.judge_input) or (
        beam.PRIMARY_JUDGE_INPUT if benchmark == "beam" else "flat"
    )
    given = cast("str | None", args.conversations)
    conversations = [c.strip() for c in given.split(",") if c.strip()] if given else None
    batch = cast("bool", args.batch)
    path = out / "config.json"
    if path.exists():
        existing = load_config(out)
        same = (
            existing.benchmark,
            existing.arm,
            existing.model,
            existing.retriever,
            existing.judge,
            existing.types,
            existing.extractor,
            existing.instructions,
            existing.conversations,
            existing.judge_input,
            existing.batch,
        )
        wanted = (
            benchmark,
            arm,
            model,
            retriever,
            judge,
            types,
            extractor,
            instructions,
            conversations,
            shown,
            batch,
        )
        if same != wanted or existing.seed != seed:
            sys.exit(f"{out} holds a different run; choose another directory")
        if existing.per_type == per_type:
            return existing
        config = existing.model_copy(update={"per_type": per_type})
    else:
        models = [m for m in (model, retriever, judge) if m is not None]
        config = RunConfig.new(
            benchmark=benchmark,
            arm=arm,
            model=model,
            retriever=retriever,
            judge=judge,
            types=types,
            per_type=per_type,
            seed=seed,
            prices=fetch_prices(models, batch=batch),
            extractor=extractor,
            instructions=instructions,
            conversations=conversations,
            judge_input=shown,
            batch=batch,
        )
    out.mkdir(parents=True, exist_ok=True)
    path.write_text(config.model_dump_json(indent=1))
    return config


def _selected(config: RunConfig, data: Path) -> list[IndexEntry]:
    return select(
        read_index(data),
        types=config.types,
        per_type=config.per_type,
        seed=config.seed,
        conversations=config.conversations,
    )


def _result_path(out: Path, question_id: str) -> Path:
    return out / "results" / f"{question_id}.json"


def _types(text: str | None, benchmark: Benchmark) -> list[str]:
    if text is None:
        return list(beam.MAIN_TYPES if benchmark == "beam" else dataset.MAIN_TYPES)
    return [part.strip() for part in text.split(",") if part.strip()]


def _data(args: argparse.Namespace, benchmark: Benchmark) -> Path:
    """The prepared data's directory: ``--data``, or the benchmark's default."""
    given = cast("str | None", args.data)
    if given is not None:
        return Path(given)
    return Path("bench-data/beam-1m" if benchmark == "beam" else "bench-data")


_SHOWN = (
    "how answers are shown to the judge: flat (whitespace collapsed), "
    "context (flat, plus the question and reference answer beside the rubric item; BEAM "
    "only) or verbatim (BEAM's protocol, and every run before the setting)"
)
_SHOWN_CHOICES = ["flat", "context", "verbatim"]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="anagrapheus-bench",
        description="Benchmark anagrapheus-memory on LongMemEval and BEAM.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    benchmarks = ["longmemeval", "beam"]
    data_help = "prepared data (default: bench-data, or bench-data/beam-1m for BEAM)"
    types_help = "comma-separated question types (default: the benchmark's main set)"

    p = commands.add_parser("prepare", help="split a benchmark into per-question files")
    p.add_argument("--benchmark", choices=benchmarks, default="longmemeval")
    p.add_argument("--source", required=True, help="longmemeval_s_cleaned.json or BEAM parquet")
    p.add_argument("--tier", default="1m", help="BEAM tier, used in question ids")
    p.add_argument("--data", help=data_help)
    p.add_argument("--types", help=types_help + " (LongMemEval only)")

    r = commands.add_parser("run", help="answer the selected questions with one arm")
    r.add_argument("out", help="run directory, e.g. bench-runs/a-deepseek")
    r.add_argument("--benchmark", choices=benchmarks, default="longmemeval")
    r.add_argument("--data", help=data_help)
    r.add_argument("--arm", choices=["A", "A-sub", "B", "none"], required=True)
    r.add_argument("--model", required=True, help="e.g. openrouter:deepseek/deepseek-v4.1-flash")
    r.add_argument("--retriever", help="the retriever's model (arm A-sub only)")
    r.add_argument(
        "--judge",
        help=f"default: {beam.PRIMARY_JUDGE} for BEAM, the official judge for LongMemEval",
    )
    r.add_argument(
        "--judge-input",
        choices=_SHOWN_CHOICES,
        help=_SHOWN + f" (default: {beam.PRIMARY_JUDGE_INPUT} for BEAM, flat for LongMemEval)",
    )
    r.add_argument("--types", help=types_help)
    r.add_argument("--per-type", type=int, help="questions per type (default: all)")
    r.add_argument("--seed", default="m0")
    r.add_argument("--conversations", help="BEAM: only these conversations, e.g. 1,5,20")
    r.add_argument("--extractor", default=DEFAULT_EXTRACTOR, help="arm B's extraction model")
    r.add_argument(
        "--instructions",
        choices=list(INSTRUCTIONS),
        default=LATEST,
        help=f"arm B's extraction instructions (default: {LATEST})",
    )
    r.add_argument("--concurrency", type=int, default=4)
    r.add_argument(
        "--batch",
        action="store_true",
        help="make every model call through OpenRouter's Batch API, at its batch prices",
    )
    r.add_argument(
        "--retry-errors",
        action="store_true",
        help="queue afresh the requests a batch answered with an error (with --batch)",
    )

    s = commands.add_parser("report", help="summarise a run")
    s.add_argument("out")

    g = commands.add_parser("regrade", help="grade a run's answers again with another judge")
    g.add_argument("out", help="the run directory whose answers to grade")
    g.add_argument("--judge", required=True, help="e.g. openrouter:anthropic/claude-sonnet-5.5")
    g.add_argument(
        "--judge-input", choices=_SHOWN_CHOICES, default="flat", help=_SHOWN + " (default: flat)"
    )
    g.add_argument("--data", help=data_help)
    g.add_argument("--concurrency", type=int, default=4)
    g.add_argument("--questions", help="only the question ids listed in this file")
    g.add_argument("--replay", action="store_true", help="replay the regrade offline and compare")
    g.add_argument(
        "--batch",
        action="store_true",
        help="make every model call through OpenRouter's Batch API, at its batch prices",
    )
    g.add_argument(
        "--retry-errors",
        action="store_true",
        help="queue afresh the requests a batch answered with an error (with --batch)",
    )

    i = commands.add_parser("import-published", help="another system's BEAM answers, as a run")
    i.add_argument("vendor", choices=VENDORS)
    i.add_argument("source", help="the vendor's published results file")
    i.add_argument("out", help="run directory to write, e.g. bench-runs/pub-mem0")
    i.add_argument("--answerer", required=True, help="the vendor's answer model, for the record")
    i.add_argument("--judge", required=True, help="the vendor's judge, for the record")
    i.add_argument("--data", help=data_help)

    j = commands.add_parser("rejudge", help="published answers under two judges (§17)")
    j.add_argument("--runs", default="bench-runs", help="where the run directories are")
    j.add_argument("--sample", default="bench-runs/published-sample.txt", help="question ids")
    j.add_argument("--third", action="store_true", help="add the third judge's part")
    j.add_argument("--write", help="also write the report to this file")

    x = commands.add_parser("extract", help="extract L0 beliefs from BEAM conversations")
    x.add_argument("--conversations", required=True, help="comma-separated ids, e.g. 1,5,20")
    x.add_argument("--extractor", default=DEFAULT_EXTRACTOR, help="the extraction model")
    x.add_argument("--data", help=data_help)
    x.add_argument("--concurrency", type=int, default=3)
    x.add_argument(
        "--instructions",
        choices=list(INSTRUCTIONS),
        default=LATEST,
        help=f"the extractor's instructions (default: {LATEST})",
    )
    x.add_argument(
        "--no-coverage",
        action="store_true",
        help="write no coverage pages and print no coverage (held-out conversations)",
    )
    x.add_argument("--replay", action="store_true", help="replay the extractions offline")

    a = commands.add_parser("analyze", help="M3's pre-registered analysis (_design/08 §17)")
    a.add_argument("--runs", default="bench-runs", help="where the run directories are")
    a.add_argument("--data", help=data_help)
    a.add_argument("--dev", action="store_true", help="the development runs, to check the code")
    a.add_argument(
        "--floor", action="store_true", help="instead, the no-tools control (exploratory)"
    )
    a.add_argument("--write", help="also write the report to this file")

    h = commands.add_parser("handcheck", help="draw or score M3's blind hand check")
    h.add_argument("step", choices=["draw", "score"])
    h.add_argument("dir", help="e.g. bench-runs/m3-handcheck")
    h.add_argument("--runs", default="bench-runs", help="where the run directories are")
    h.add_argument("--data", help=data_help)
    h.add_argument("--dev", action="store_true", help="draw from the development runs")

    m = commands.add_parser("handmark", help="hand marks for the three judges (§17)")
    m.add_argument("--dir", default="bench-runs/handmark", help="where the sheet goes")
    m.add_argument("--key", default="bench-runs/handmark-key", help="where the key goes")
    m.add_argument("--marks", help="score this export instead of drawing a sheet")
    m.add_argument("--runs", default="bench-runs", help="where the run directories are")
    m.add_argument("--sample", default="bench-runs/published-sample.txt", help="question ids")
    m.add_argument("--data", help=data_help)

    y = commands.add_parser("replay", help="re-run a run offline from its logs and compare")
    y.add_argument("out")
    y.add_argument("--data", help=data_help)
    return parser
