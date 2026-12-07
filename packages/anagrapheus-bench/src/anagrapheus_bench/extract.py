"""
L0 extraction over prepared BEAM conversations, and what it found for the questions.

``extract`` copies a conversation's log to ``<data>/beliefs/<extractor>/<version>/<id>.db``
(``version`` names the extractor's instructions, from
:data:`~anagrapheus_memory.beliefs.INSTRUCTIONS`) and
runs :class:`~anagrapheus_memory.beliefs.Extractor` over the copy, so one log holds the
conversation, the extractor's pins, its entities and its beliefs. The conversation log
itself is never written. Beside it, ``<id>.json`` records what the extraction did and
cost. A copy replays offline: the same conversation, extracted again from the copy's
pins, folds to the same beliefs.

:func:`coverage` is for checking an extraction by hand (_design/08 §16): for each
question on the conversation, its evidence turns and every belief read from them.
"""

from __future__ import annotations

import os
import shutil
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from pydantic import BaseModel
from pydantic_ai.models import infer_model
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import RunUsage

from anagrapheus.provider import PinnedModel
from anagrapheus.timeline import PinLedger, ReplayPins, SQLiteEventStore
from anagrapheus_bench import beam
from anagrapheus_bench.prices import Price, Usage
from anagrapheus_bench.run import build_types
from anagrapheus_memory.beliefs import INSTRUCTIONS, Belief, Extractor, read_beliefs

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from pydantic_ai.models import Model

    from anagrapheus.timeline import PinResolver
    from anagrapheus_bench.run import ModelFactory

__all__ = [
    "DEFAULT_EXTRACTOR",
    "EXTRACTOR_SETTINGS",
    "LATEST",
    "Extracted",
    "beliefs_dir",
    "coverage",
    "extract",
    "load_extracted",
    "replay_extraction",
]

#: The extractor every arm-B run reads by default (_design/08 §16): fixed across arms.
DEFAULT_EXTRACTOR = "openrouter:anthropic/claude-haiku-5.5"

#: The extractor's current instructions.
LATEST = list(INSTRUCTIONS)[-1]

#: Room for a chunk's facts; nothing else is set.
EXTRACTOR_SETTINGS = ModelSettings(max_tokens=8192)


class Extracted(BaseModel, frozen=True):
    """What extracting one conversation did and cost."""

    conversation_id: str
    extractor: str
    #: Which of the extractor's instructions (``v1`` before they were versioned).
    instructions: str = "v1"
    created: str
    chunks: int
    messages: int
    facts: int
    dropped: int
    entities: int
    beliefs: int
    usage: Usage
    seconds: float


def beliefs_dir(data: Path, extractor: str, instructions: str = LATEST) -> Path:
    """Where ``extractor``'s extractions with ``instructions`` of the tier in ``data`` live."""
    return beam.beliefs_dir(data, extractor, instructions)


async def extract(
    data: Path,
    conversation_id: str,
    extractor: str,
    price: Price | None,
    *,
    instructions: str = LATEST,
    models: ModelFactory = infer_model,
) -> Extracted:
    """Extract one conversation live, writing ``<id>.db`` and ``<id>.json``."""
    where = beliefs_dir(data, extractor, instructions)
    where.mkdir(parents=True, exist_ok=True)
    final = where / f"{conversation_id.zfill(2)}.db"
    partial = final.with_suffix(".partial")
    shutil.copyfile(beam.conversation_path(data, conversation_id), partial)
    started = time.perf_counter()
    usage = RunUsage()
    store = SQLiteEventStore(partial)
    try:
        types = build_types()
        ledger = PinLedger(store, types)
        stats = await _extractor(models(extractor), ledger, instructions, after=ledger).extract(
            store, usage
        )
        count = len(read_beliefs(store, types))
    except BaseException:
        store.close()
        partial.unlink(missing_ok=True)
        raise
    store.close()
    partial.replace(final)
    extracted = Extracted(
        conversation_id=conversation_id,
        extractor=extractor,
        instructions=instructions,
        created=datetime.now(UTC).isoformat(timespec="seconds"),
        chunks=stats.chunks,
        messages=stats.messages,
        facts=stats.facts,
        dropped=stats.dropped,
        entities=stats.entities,
        beliefs=count,
        usage=Usage.of(usage, price),
        seconds=round(time.perf_counter() - started, 2),
    )
    final.with_suffix(".json").write_text(extracted.model_dump_json(indent=1))
    return extracted


def load_extracted(
    data: Path, extractor: str, conversation_id: str, instructions: str = LATEST
) -> Extracted | None:
    """An extraction's record, or ``None`` if it has not been made."""
    path = beliefs_dir(data, extractor, instructions) / f"{conversation_id.zfill(2)}.json"
    return Extracted.model_validate_json(path.read_text()) if path.exists() else None


async def replay_extraction(
    data: Path,
    conversation_id: str,
    extractor: str,
    scratch: Path,
    *,
    instructions: str = LATEST,
    models: ModelFactory = infer_model,
) -> bool:
    """Extract again offline from the copy's pins; whether the beliefs come out the same."""
    os.environ.setdefault("OPENROUTER_API_KEY", "unused-in-replay")
    types = build_types()
    where = beliefs_dir(data, extractor, instructions)
    recorded = SQLiteEventStore(where / f"{conversation_id.zfill(2)}.db")
    try:
        events = list(recorded.read())
        expected = _shape(read_beliefs(recorded, types))
    finally:
        recorded.close()
    shutil.copyfile(beam.conversation_path(data, conversation_id), scratch)
    store = SQLiteEventStore(scratch)
    try:
        pins = ReplayPins.from_events(events, types, on_miss="strict")
        await _extractor(models(extractor), pins, instructions).extract(store, RunUsage())
        return _shape(read_beliefs(store, types)) == expected
    finally:
        store.close()
        scratch.unlink(missing_ok=True)


def coverage(
    data: Path,
    extractor: str,
    conversation_id: str,
    types: Sequence[str],
    instructions: str = LATEST,
) -> str:
    """
    A Markdown page for checking one extraction against the questions by hand.

    For each question of ``types`` on the conversation: its reference answer, its
    evidence turns (user turns quoted, cut short), and every belief with a statement
    read from one of them. A question none of whose user evidence turns gave a belief is
    marked **uncovered**.
    """
    path = beliefs_dir(data, extractor, instructions) / f"{conversation_id.zfill(2)}.db"
    store = SQLiteEventStore(path)
    try:
        beliefs = read_beliefs(store, build_types())
        turns = {
            int(seq): (str(role), str(content))
            for seq, role, content in store.connection.execute(
                "SELECT seq, role, content FROM memory_messages"
            )
        }
    finally:
        store.close()
    by_seq: dict[int, list[Belief]] = {}
    for belief in beliefs:
        for seq in {s.seq for s in belief.chain}:
            by_seq.setdefault(seq, []).append(belief)

    prefix = f"-c{conversation_id.zfill(2)}-"
    questions = [
        beam.load_question(data, q.stem)
        for q in sorted((data / "questions").glob(f"*{prefix}*.json"))
    ]
    lines = [
        f"# Coverage: conversation {conversation_id}, {extractor}, instructions {instructions}",
        "",
    ]
    uncovered = 0
    shown = [q for q in questions if q.question_type in types]
    for question in shown:
        user_seqs = [seq for seq in question.evidence if turns.get(seq, ("", ""))[0] == "user"]
        found = sorted(
            {id(b): b for seq in user_seqs for b in by_seq.get(seq, [])}.values(),
            key=lambda b: (b.predicate, b.names),
        )
        mark = "" if found else " **uncovered**"
        uncovered += not found
        lines += [
            f"## {question.question_id}{mark}",
            "",
            f"Q: {question.question}",
            f"A: {question.answer}",
            "",
            "Evidence:",
            "",
        ]
        for seq in question.evidence:
            role, content = turns.get(seq, ("missing", ""))
            text = " ".join(content.split())
            lines.append(f"- seq {seq} ({role}): {text[:300]}{'…' if len(text) > 300 else ''}")
        lines += ["", "Beliefs from the user evidence:", ""]
        lines += [f"- {_render(b)}" for b in found] or ["- none"]
        lines.append("")
    lines[1:1] = [
        "",
        f"{len(beliefs)} belief(s) in all. {len(shown) - uncovered}/{len(shown)} question(s) "
        "have a belief from a user evidence turn.",
    ]
    return "\n".join(lines)


def _extractor(
    model: Model, resolver: PinResolver, instructions: str, *, after: PinLedger | None = None
) -> Extractor:
    return Extractor(
        model=PinnedModel(model, resolver),
        resolver=resolver,
        types=build_types(),
        instructions=INSTRUCTIONS[instructions],
        after_chunk=after.commit if after is not None else None,
        settings=EXTRACTOR_SETTINGS,
    )


def _render(belief: Belief) -> str:
    chain = " → ".join(
        f"{s.value!r}@{s.seq}{' (update)' if s.update else ''}" for s in belief.chain
    )
    return f"{belief.predicate}({', '.join(belief.names)}): {chain}"


def _shape(beliefs: Sequence[Belief]) -> list[str]:
    return sorted(_render(b) for b in beliefs)
