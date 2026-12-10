"""
Run pinned agents on OpenRouter's Batch API, at batch prices, with the agent code unchanged.

A batch answers a request hours (usually minutes) after it is submitted, and an agent
needs each answer before it can ask the next question. The two meet in **lockstep
rounds**, which pinning makes cheap:

1. Run every unit of work (a question, a story, a regrade). Each model request goes
   through :class:`BatchTransport`, beneath pydantic-ai's OpenRouter model. A request
   the book already has an answer for is answered from it at once; the first one it
   has not is *queued*, and answered with a "deferred" status that stops the unit.
2. Submit everything queued as batches, one per model and endpoint, and wait.
3. Store the answers in the book and run every stopped unit again from the start. Its
   earlier requests are answered from the book, byte for byte, so it gets one step
   further before it stops again, or finishes.

:func:`drive` runs the rounds. A unit is any async callable, so the BEAM harness and
any other harness use the same machinery.

**Pins are unaffected.** :class:`~anagrapheus.provider.PinnedModel` keys a call on what
the model is asked, before the request reaches any transport, and pydantic-ai builds
the request body and parses the response exactly as it does live. A batched run's log
therefore holds the same keys a live run's would, and replays offline the same way.

**The book is the only state.** It is a SQLite file of requests, the batches they went
in and the answers that came back, so a driver stopped mid-batch resumes by polling the
batches still open. A request is identified by the hash of its body, so two units that
ask the same thing share one answer.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import sqlite3
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Literal, cast

import httpx2
from pydantic import BaseModel, ConfigDict
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.models.openrouter import OpenRouterModel
from pydantic_ai.providers.openrouter import OpenRouterProvider

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Hashable, Iterable, Sequence
    from pathlib import Path

    from pydantic_ai.models import Model

__all__ = [
    "DEFERRED_STATUS",
    "Answer",
    "BatchBook",
    "BatchTransport",
    "OpenRouterBatches",
    "Outcome",
    "batch_models",
    "drive",
    "is_deferred",
    "request_id",
    "settle_open",
]

_log = logging.getLogger(__name__)

#: The status a queued request is answered with: 425 Too Early. Sent with
#: ``x-should-retry: false`` so the OpenAI SDK raises at once instead of retrying.
DEFERRED_STATUS: Final = 425

#: The metadata key that marks a 425 as ours, not a provider's.
_DEFERRED_KEY: Final = "anagrapheus_batch_deferred"

_PREFIX: Final = "openrouter:"
_API: Final = "https://openrouter.ai/api/v1"

#: The sync paths the Batch API takes, by the batch ``endpoint`` they belong to.
_ENDPOINTS: Final = {"/chat/completions": "/v1/chat/completions"}

#: Statuses a batch ends in.
_FINAL: Final = frozenset({"completed", "failed", "expired", "cancelled"})

type Json = dict[str, Any]


def request_id(body: Json) -> str:
    """
    The id a request goes by in the book and in its batch: a hash of its body.

    Canonical JSON (sorted keys, no spaces), so the id depends on what is asked and not on
    how a client happened to serialize it.
    """
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "r-" + hashlib.sha256(canonical.encode()).hexdigest()


def is_deferred(error: BaseException) -> bool:
    """
    Whether ``error`` is a unit stopping at a queued request, rather than failing.

    Looks through causes and exception groups, since a unit may wrap the error.
    """
    seen: set[int] = set()
    pending: list[BaseException] = [error]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, ModelHTTPError) and current.status_code == DEFERRED_STATUS:
            body = current.body
            if isinstance(body, dict):
                metadata = cast("dict[str, Any]", body).get("metadata")
                if isinstance(metadata, dict) and _DEFERRED_KEY in metadata:
                    return True
        if isinstance(current, BaseExceptionGroup):
            pending.extend(cast("BaseExceptionGroup[BaseException]", current).exceptions)
        for linked in (current.__cause__, current.__context__):
            if linked is not None:
                pending.append(linked)
    return False


# --- The book ------------------------------------------------------------------------


@dataclass(frozen=True)
class Answer:
    """What came back for a request: an HTTP status and the body to answer with."""

    status: int
    body: Json


@dataclass(frozen=True)
class _Queued:
    custom_id: str
    model: str
    endpoint: str
    body: str
    #: The batch-level provider pin the request asks for, as canonical JSON, or "".
    route: str = ""


#: The provider routing a batch takes, at batch level only (OpenRouter rejects ``order``,
#: so an ``order`` is sent as ``only``). Any other routing key cannot be honoured.
_BATCH_ROUTING: Final = frozenset({"only", "order", "allow_fallbacks"})

#: Body fields a batch takes at batch level or not at all: the provider pin is lifted to
#: the batch, and a service tier means nothing to a batch.
_LIFTED: Final = ("provider", "service_tier")


def _route(body: Json) -> str:
    """
    The batch-level provider pin ``body`` asks for, as canonical JSON ("" for none).

    A pinned request is batched only with requests pinned the same way. Fallbacks are off
    unless the request turns them on, so a pinned batch stays on its provider.
    """
    provider = body.get("provider")
    if not provider:
        return ""
    if not isinstance(provider, dict):
        raise ValueError(f"unreadable provider routing: {provider!r}")
    routing = cast("dict[str, Any]", provider)
    unsupported = set(routing) - _BATCH_ROUTING
    if unsupported:
        raise ValueError(
            f"the Batch API routes by `only` and `allow_fallbacks` alone, not {sorted(unsupported)}"
        )
    only = routing.get("only") or routing.get("order")
    pin: Json = {"allow_fallbacks": bool(routing.get("allow_fallbacks", False))}
    if only:
        pin["only"] = list(only)
    return json.dumps(pin, sort_keys=True)


_SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS requests (
    custom_id TEXT PRIMARY KEY,
    model TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    body TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('queued', 'submitted', 'answered')),
    batch_id TEXT,
    status INTEGER,
    answer TEXT,
    queued_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS batches (
    id TEXT PRIMARY KEY,
    model TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    status TEXT NOT NULL,
    provider TEXT,
    requests INTEGER NOT NULL,
    usage TEXT,
    error TEXT,
    submitted_at REAL NOT NULL,
    finished_at REAL
);
"""


class BatchBook:
    """
    Requests, the batches they went in, and the answers that came back, in one SQLite file.

    Each request is in one of three states: *queued* (waiting for the next submit),
    *submitted* (in an open batch) or *answered* (a response or an error came back).
    An answered error stays answered: running the unit again fails it the same way,
    until :meth:`forget_errors` queues the request afresh.
    """

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(_SCHEMA)

    def close(self) -> None:
        """Close the file."""
        self._db.close()

    def answer(self, custom_id: str) -> Answer | None:
        """The answer stored for ``custom_id``, or ``None`` if there is none yet."""
        row = self._db.execute(
            "SELECT status, answer FROM requests WHERE custom_id = ? AND state = 'answered'",
            (custom_id,),
        ).fetchone()
        if row is None:
            return None
        return Answer(int(row[0]), cast("Json", json.loads(row[1])))

    def queue(self, custom_id: str, *, model: str, endpoint: str, body: Json) -> bool:
        """
        Queue a request unless the book already holds it; whether it was new.

        A request already queued, submitted or answered is left as it is, so units that
        ask the same thing in the same round queue it once.
        """
        cursor = self._db.execute(
            "INSERT OR IGNORE INTO requests (custom_id, model, endpoint, body, state, queued_at)"
            " VALUES (?, ?, ?, ?, 'queued', ?)",
            (custom_id, model, endpoint, json.dumps(body, ensure_ascii=False), time.time()),
        )
        return cursor.rowcount == 1

    def queued(self) -> dict[tuple[str, str, str], list[_Queued]]:
        """The queued requests, by model, endpoint and provider pin, oldest first."""
        groups: dict[tuple[str, str, str], list[_Queued]] = {}
        for custom_id, model, endpoint, body in self._db.execute(
            "SELECT custom_id, model, endpoint, body FROM requests"
            " WHERE state = 'queued' ORDER BY queued_at, custom_id"
        ):
            route = _route(cast("Json", json.loads(body)))
            groups.setdefault((model, endpoint, route), []).append(
                _Queued(custom_id, model, endpoint, body, route)
            )
        return groups

    def submitted(self, batch: _BatchObject, custom_ids: Sequence[str]) -> None:
        """Record that ``batch`` was accepted holding ``custom_ids``."""
        with self._db:
            self._db.execute("BEGIN")
            self._db.execute(
                "INSERT INTO batches (id, model, endpoint, status, provider, requests,"
                " submitted_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    batch.id,
                    batch.model,
                    batch.endpoint,
                    batch.status,
                    batch.provider,
                    len(custom_ids),
                    time.time(),
                ),
            )
            self._db.executemany(
                "UPDATE requests SET state = 'submitted', batch_id = ? WHERE custom_id = ?",
                [(batch.id, custom_id) for custom_id in custom_ids],
            )

    def open_batches(self) -> list[str]:
        """The batches submitted and not yet settled."""
        return [
            row[0]
            for row in self._db.execute(
                "SELECT id FROM batches WHERE finished_at IS NULL ORDER BY submitted_at"
            )
        ]

    def settle(self, batch: _BatchObject, results: Iterable[_Result]) -> _Settled:
        """
        Store a finished batch's answers.

        A request the batch returned no result for, as a cancelled or expired batch may,
        goes back to the queue. A batch that failed as a whole (its requests were refused
        at validation) answers each of its requests with the batch's error, so the units
        fail visibly instead of being resubmitted forever.
        """
        answered = 0
        errors = 0
        with self._db:
            self._db.execute("BEGIN")
            for result in results:
                answer = _answer_of(result, batch.provider)
                errors += answer.status >= 400
                answered += self._db.execute(
                    "UPDATE requests SET state = 'answered', status = ?, answer = ?"
                    " WHERE custom_id = ? AND batch_id = ? AND state = 'submitted'",
                    (answer.status, json.dumps(answer.body), result.custom_id, batch.id),
                ).rowcount
            if batch.status == "failed" and batch.error is not None:
                body = {"error": {"message": f"batch {batch.id} failed: {batch.error.message}"}}
                errors += self._db.execute(
                    "UPDATE requests SET state = 'answered', status = 400, answer = ?"
                    " WHERE batch_id = ? AND state = 'submitted'",
                    (json.dumps(body), batch.id),
                ).rowcount
            requeued = self._db.execute(
                "UPDATE requests SET state = 'queued', batch_id = NULL"
                " WHERE batch_id = ? AND state = 'submitted'",
                (batch.id,),
            ).rowcount
            self._db.execute(
                "UPDATE batches SET status = ?, provider = ?, usage = ?, error = ?,"
                " finished_at = ? WHERE id = ?",
                (
                    batch.status,
                    batch.provider,
                    batch.usage.model_dump_json() if batch.usage is not None else None,
                    batch.error.message if batch.error is not None else None,
                    time.time(),
                    batch.id,
                ),
            )
        return _Settled(answered=answered, errors=errors, requeued=requeued)

    def forget_errors(self) -> int:
        """Queue every request answered with an error afresh; how many there were."""
        return self._db.execute(
            "UPDATE requests SET state = 'queued', batch_id = NULL, status = NULL,"
            " answer = NULL WHERE state = 'answered' AND status >= 400"
        ).rowcount

    def cost_usd(self) -> float:
        """What the settled batches cost, as OpenRouter reported it."""
        total = 0.0
        for (usage,) in self._db.execute("SELECT usage FROM batches WHERE usage IS NOT NULL"):
            total += _BatchUsage.model_validate_json(usage).cost or 0.0
        return total

    def counts(self) -> dict[str, int]:
        """How many requests are in each state, errors counted apart."""
        counts = {"queued": 0, "submitted": 0, "answered": 0, "errors": 0}
        for state, n in self._db.execute("SELECT state, COUNT(*) FROM requests GROUP BY state"):
            counts[state] = n
        (counts["errors"],) = self._db.execute(
            "SELECT COUNT(*) FROM requests WHERE state = 'answered' AND status >= 400"
        ).fetchone()
        return counts


def _answer_of(result: _Result, provider: str | None) -> Answer:
    """
    The answer a batch result gives its request.

    A batch result's body is the sync endpoint's body, but pydantic-ai's OpenRouter model
    requires the ``provider`` field the sync API adds; a batch body may leave it out, so
    it is filled from the batch, which names the provider that ran it.
    """
    if result.response is not None:
        body = dict(result.response.body)
        if result.response.status_code < 400 and "provider" not in body:
            body["provider"] = provider or "unknown"
        return Answer(result.response.status_code, body)
    error = result.error.model_dump() if result.error is not None else {"message": "no result"}
    return Answer(400, {"error": error})


@dataclass(frozen=True)
class _Settled:
    answered: int
    errors: int
    requeued: int


# --- The transport -------------------------------------------------------------------


class BatchTransport(httpx2.AsyncBaseTransport):
    """
    Answers model requests from the book, and queues the ones it cannot.

    Sits beneath pydantic-ai's OpenRouter model (see :func:`batch_models`), so the
    request it sees is the one that would have gone to OpenRouter's sync API. It never
    reaches the network: a request that is not a model call is refused.
    """

    def __init__(self, book: BatchBook) -> None:
        self._book = book

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        """Answer from the book, or queue and answer ``425 Too Early``."""
        endpoint = _endpoint(request)
        if endpoint is None:
            raise ValueError(
                f"batch mode takes model calls only, not {request.method} {request.url.path}"
            )
        body = cast("Json", json.loads(await request.aread()))
        if body.get("stream"):
            raise ValueError("the Batch API does not stream; run without streaming")
        custom_id = request_id(body)
        _route(body)  # refuse routing a batch cannot honour before queueing anything
        answer = self._book.answer(custom_id)
        if answer is not None:
            # An error answer must not be retried by the SDK: retrying would get the same.
            headers = {"x-should-retry": "false"} if answer.status >= 400 else None
            return httpx2.Response(
                answer.status, json=answer.body, headers=headers, request=request
            )
        if self._book.queue(custom_id, model=str(body["model"]), endpoint=endpoint, body=body):
            _log.debug("queued %s for %s", custom_id, body["model"])
        return httpx2.Response(
            DEFERRED_STATUS,
            headers={"x-should-retry": "false"},
            json={
                "error": {
                    "message": f"deferred to a batch as {custom_id}",
                    "code": DEFERRED_STATUS,
                    "metadata": {_DEFERRED_KEY: custom_id},
                }
            },
            request=request,
        )


def _endpoint(request: httpx2.Request) -> str | None:
    if request.method != "POST":
        return None
    path = request.url.path
    for suffix, endpoint in _ENDPOINTS.items():
        if path.endswith(suffix):
            return endpoint
    return None


def batch_models(book: BatchBook, *, api_key: str | None = None) -> Callable[[str], Model]:
    """
    A model factory whose OpenRouter models answer from ``book`` (see the module notes).

    Takes the same model strings a live run does (``openrouter:vendor/model``), and
    builds the same model a live run would, with only the transport swapped, so the pin
    keys match. Only OpenRouter models can be batched here.
    """
    client = httpx2.AsyncClient(transport=BatchTransport(book))
    # The transport never sends anything, so any key will do when none is set.
    key = api_key or os.environ.get("OPENROUTER_API_KEY") or "unused-in-batch-mode"
    provider = OpenRouterProvider(api_key=key, http_client=client)

    def make(name: str) -> Model:
        if not name.startswith(_PREFIX):
            raise ValueError(f"only OpenRouter models can be batched, not {name!r}")
        return OpenRouterModel(name.removeprefix(_PREFIX), provider=provider)

    return make


# --- OpenRouter's Batch API ----------------------------------------------------------


class _Loose(BaseModel):
    model_config = ConfigDict(extra="ignore")


class _BatchUsage(_Loose):
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cost: float | None = None
    is_byok: bool | None = None


class _BatchError(_Loose):
    message: str = ""
    type: str | None = None
    code: str | int | None = None


class _BatchObject(_Loose):
    id: str
    status: str
    model: str = ""
    endpoint: str = ""
    provider: str | None = None
    usage: _BatchUsage | None = None
    error: _BatchError | None = None
    results: list[_Result] | None = None


class _ResultResponse(_Loose):
    status_code: int
    body: Json


class _Result(_Loose):
    custom_id: str
    response: _ResultResponse | None = None
    error: _BatchError | None = None


class _ResultsPage(_Loose):
    data: list[_Result]
    has_more: bool = False
    next_cursor: str | None = None


_BatchObject.model_rebuild()


class BatchAPIError(RuntimeError):
    """OpenRouter refused a Batch API call in a way waiting will not fix."""


class OpenRouterBatches:
    """
    OpenRouter's Batch API: submit, poll, read results.

    ``max_requests`` caps a batch's size before submitting; OpenRouter's own limit varies
    by account and provider and is not published, so a ``413`` halves the batch and
    tries again. A ``429`` (too many batches or requests in progress) waits and retries.

    A batch can read as ``404`` for a while after it is accepted, before its job is
    visible (seen live: a second after submit), and OpenRouter's own example client
    retries it. Reading a batch or its results therefore retries a ``404`` up to
    ``not_found_attempts`` times, ``not_found_seconds`` apart, before giving up.
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        base_url: str = _API,
        client: httpx2.AsyncClient | None = None,
        max_requests: int = 5_000,
        wait_seconds: float = 60.0,
        not_found_attempts: int = 10,
        not_found_seconds: float = 15.0,
    ) -> None:
        key = api_key or os.environ.get("OPENROUTER_API_KEY")
        if not key:
            raise ValueError("the Batch API needs OPENROUTER_API_KEY")
        self._client = client or httpx2.AsyncClient(timeout=120.0)
        self._base = base_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {key}"}
        self._max = max_requests
        self._wait = wait_seconds
        self._not_found_attempts = not_found_attempts
        self._not_found_wait = not_found_seconds

    async def aclose(self) -> None:
        """Close the HTTP client."""
        await self._client.aclose()

    async def submit(
        self, model: str, endpoint: str, requests: Sequence[_Queued]
    ) -> list[tuple[_BatchObject, list[str]]]:
        """Submit ``requests`` as one batch or more; each accepted batch with its ids."""
        accepted: list[tuple[_BatchObject, list[str]]] = []
        chunks = [requests[i : i + self._max] for i in range(0, len(requests), self._max)]
        while chunks:
            chunk = chunks.pop(0)
            batch = await self._submit_one(model, endpoint, chunk)
            if batch is None:
                if len(chunk) == 1:
                    raise BatchAPIError(f"a single request is too large for a batch ({model})")
                half = len(chunk) // 2
                _log.info("batch of %d too large; splitting", len(chunk))
                chunks[:0] = [chunk[:half], chunk[half:]]
                continue
            accepted.append((batch, [request.custom_id for request in chunk]))
        return accepted

    async def _submit_one(
        self, model: str, endpoint: str, chunk: Sequence[_Queued]
    ) -> _BatchObject | None:
        # OpenRouter reads the body as a stream and needs every field before `requests`.
        payload: Json = {"endpoint": endpoint, "model": model}
        if chunk[0].route:
            payload["provider"] = json.loads(chunk[0].route)
        payload["completion_window"] = "24h"
        payload["requests"] = [
            {"custom_id": request.custom_id, "body": _batched_body(request.body)}
            for request in chunk
        ]
        while True:
            response = await self._client.post(
                f"{self._base}/batches", json=payload, headers=self._headers
            )
            if response.status_code == 413:
                return None
            if response.status_code == 429:
                _log.info("batch submit throttled (429); waiting %.0fs", self._wait)
                await asyncio.sleep(self._wait)
                continue
            _raise_for(response, "submit")
            batch = _BatchObject.model_validate_json(response.content)
            _log.info("submitted %s: %d %s requests", batch.id, len(chunk), model)
            return batch

    async def get(self, batch_id: str) -> _BatchObject:
        """The batch as it stands."""
        response = await self._read(f"/batches/{batch_id}", f"get {batch_id}")
        return _BatchObject.model_validate_json(response.content)

    async def results(self, batch_id: str) -> list[_Result]:
        """Every result of a finished batch, page by page."""
        results: list[_Result] = []
        cursor: str | None = None
        while True:
            params: dict[str, str | int] = {"limit": 500}
            if cursor is not None:
                params["cursor"] = cursor
            response = await self._read(
                f"/batches/{batch_id}/results", f"results of {batch_id}", params
            )
            page = _ResultsPage.model_validate_json(response.content)
            results.extend(page.data)
            if not page.has_more or page.next_cursor is None:
                return results
            cursor = page.next_cursor

    async def _read(
        self, path: str, what: str, params: dict[str, str | int] | None = None
    ) -> httpx2.Response:
        """
        GET ``path``, waiting out ``429``, server errors and an early ``404``.

        The ``404`` is retried a bounded number of times, since a batch that truly does
        not exist would otherwise be polled forever.
        """
        not_found = 0
        while True:
            response = await self._client.get(
                f"{self._base}{path}", params=params, headers=self._headers
            )
            if response.status_code == 429 or response.status_code >= 500:
                await asyncio.sleep(self._wait)
                continue
            if response.status_code == 404 and not_found < self._not_found_attempts:
                not_found += 1
                _log.info("%s: not found yet (%d); waiting", what, not_found)
                await asyncio.sleep(self._not_found_wait)
                continue
            _raise_for(response, what)
            return response


def _batched_body(body: str) -> Json:
    """A request's body as a batch takes it: the fields lifted to batch level removed."""
    parsed = cast("Json", json.loads(body))
    return {key: value for key, value in parsed.items() if key not in _LIFTED}


def _raise_for(response: httpx2.Response, what: str) -> None:
    if response.status_code >= 400:
        raise BatchAPIError(f"batch {what} refused: {response.status_code} {response.text}")


# --- Driving the rounds --------------------------------------------------------------


async def settle_open(
    book: BatchBook, batches: OpenRouterBatches, *, poll_seconds: float = 60.0
) -> None:
    """Wait for every open batch to finish, and store its answers."""
    waiting = book.open_batches()
    if waiting:
        _log.info("waiting for %d batch(es): %s", len(waiting), ", ".join(waiting))
    while waiting:
        still: list[str] = []
        for batch_id in waiting:
            batch = await batches.get(batch_id)
            if batch.status not in _FINAL:
                still.append(batch_id)
                continue
            results = (
                await batches.results(batch_id)
                if batch.status in ("completed", "cancelled")
                else []
            )
            settled = book.settle(batch, results)
            cost = batch.usage.cost if batch.usage is not None else None
            _log.info(
                "%s %s on %s: %d answered (%d errors), %d requeued, cost %s",
                batch_id,
                batch.status,
                batch.provider,
                settled.answered,
                settled.errors,
                settled.requeued,
                f"${cost:.4f}" if cost is not None else "unknown",
            )
        waiting = still
        if waiting:
            await asyncio.sleep(poll_seconds)


@dataclass
class Outcome[U, T]:
    """What :func:`drive` ended with: each unit's result, or why it failed."""

    done: dict[U, T] = field(default_factory=dict[U, T])
    failed: dict[U, BaseException] = field(default_factory=dict[U, BaseException])
    rounds: int = 0


type _Attempt[T] = (
    tuple[Literal["done"], T]
    | tuple[Literal["deferred"], None]
    | tuple[Literal["failed"], BaseException]
)


async def drive[U: Hashable, T](
    units: Iterable[U],
    attempt: Callable[[U], Awaitable[T]],
    *,
    book: BatchBook,
    batches: OpenRouterBatches,
    concurrency: int = 8,
    poll_seconds: float = 60.0,
    max_rounds: int = 200,
) -> Outcome[U, T]:
    """
    Run ``attempt`` over ``units`` in lockstep rounds until each finishes or fails.

    ``attempt`` must make the same model requests each time it is given the same answers
    (a pinned unit of work does), and should start afresh each time. Any exception that is
    not a deferral fails the unit; it is not retried, since the book would answer it
    the same way. Batches left open by an earlier run are waited for first.
    """
    outcome: Outcome[U, T] = Outcome()
    await settle_open(book, batches, poll_seconds=poll_seconds)
    remaining = list(dict.fromkeys(units))
    gate = asyncio.Semaphore(concurrency)

    async def one(unit: U) -> _Attempt[T]:
        async with gate:
            try:
                return ("done", await attempt(unit))
            except Exception as error:
                if is_deferred(error):
                    return ("deferred", None)
                return ("failed", error)

    while remaining:
        if outcome.rounds >= max_rounds:
            raise RuntimeError(f"{len(remaining)} unit(s) still deferred after {max_rounds} rounds")
        outcome.rounds += 1
        attempts = await asyncio.gather(*(one(unit) for unit in remaining))
        deferred: list[U] = []
        for unit, result in zip(remaining, attempts, strict=True):
            match result:
                case ("done", value):
                    outcome.done[unit] = value
                case ("failed", error):
                    outcome.failed[unit] = error
                    _log.warning("%s failed: %r", unit, error)
                case ("deferred", _):
                    deferred.append(unit)
        _log.info(
            "round %d: %d done, %d failed, %d waiting on a batch",
            outcome.rounds,
            len(outcome.done),
            len(outcome.failed),
            len(deferred),
        )
        if not deferred:
            break
        queued = book.queued()
        if not queued and not book.open_batches():
            raise RuntimeError("units were deferred but nothing is queued or open")
        for (model, endpoint, _), requests in queued.items():
            for batch, custom_ids in await batches.submit(model, endpoint, requests):
                book.submitted(batch, custom_ids)
        await settle_open(book, batches, poll_seconds=poll_seconds)
        remaining = deferred
    return outcome
