---
title: How to Fork a Log and Verify Its Lineage
description: Branch a run at a chosen event into a new log that carries on by itself, rebuild its projections, and check later that the copy is exact
---

# How to Fork a Log and Verify Its Lineage

Branch a log at a chosen event: the new log starts as an exact copy of the old one up to that point, and later events go to the new log alone. Fork to try a different turn from the same starting point ("what if the UK opens at 10% in round 3?"), to keep a save point, or to hand a run to someone else. The original log is only read.

**Before you start**

- An application with its own registered event types, and model calls drawn through a [`PinLedger`][pin-ledger], as in [How to Record a Run and Replay It Offline](record-and-replay.md).
- The vocabulary used below:
    - each stored event has a **seq**, its position in the log, counting from 1;
    - each stored event also has a **hash** that covers the event before it, so the log forms a **hash chain**; the last event's hash is the log's **head**;
    - a **fork** is a new log that begins as a copy of another log's first events, and the seq it stops at is the **cut**; the forks a log descends from are its **lineage**;
    - a **projection** is state built by a **fold** that reads the log in order, and its **position** is the seq it has read up to; a projection can be thrown away and rebuilt from the log;
    - a **pin** records a model call's answer under a key built from what was asked, so **replay** can answer the same call from the log without calling the model.

    [The Event Log and Projections](../explanation/event-log-and-projections.md) explains the log terms, and [Pinning and Replay](../explanation/pinning-and-replay.md) the pin terms.

## Who decides what

| The application decides | The library does |
|---|---|
| Where to cut, as a seq (for example, "after round 2" becomes the seq where round 2's events end) | Copying every event through that seq exactly as stored, ids and hashes included |
| What to call the source log, passed as `parent`: a path, a game id, a URL | Storing `parent`, the cut and the source's head at the cut in a [`Forked`][forked] event, without interpreting `parent` |
| Where the new log lives, and which events to add about the branch | Writing the copy, the `Forked` event and your events in one batch, all or nothing |
| Which projections to rebuild on the fork, and how their model calls are answered | Starting the fork's positions from nothing, and leaving the source's uncommitted pins behind |
| When to check a fork, and what to do if the check fails | Checking the fork's chain, each copy against its recorded head and, if given, the source |

## The run this guide forks

The examples share one script. It records a three-round negotiation in `talks.db`. Each round, the UK delegation's agent makes an offer through a [`PinnedModel`][pinned-model], and a [`ChronicleFold`][chronicle-fold] consolidates the round into a section, as in [How to Consolidate History into Chronicle Sections](chronicle-sections.md). Both draw through one ledger, committed at the end of each round:

```python title="fork_a_log.py"
import tempfile
from collections.abc import Sequence
from pathlib import Path

from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from anagrapheus import register_builtin_events
from anagrapheus.chronicle import (
    Brief,
    ChronicleFold,
    Consolidation,
    EventTypes,
    SQLiteChronicleStore,
)
from anagrapheus.provider import PinnedModel
from anagrapheus.timeline import (
    DomainEvent,
    EventReader,
    EventStore,
    EventTypeRegistry,
    PinLedger,
    PinResolver,
    Projector,
    ReplayPins,
    SQLiteEventStore,
    StoredEvent,
    UpcastRegistry,
    fork,
    lineage,
    verify_fork,
)

work = Path(tempfile.mkdtemp())
model_calls = 0


class OfferMade(DomainEvent, frozen=True):
    party: str
    text: str


class RoundClosed(DomainEvent, frozen=True):
    round_number: int


class BranchOpened(DomainEvent, frozen=True):
    question: str


def build_types() -> EventTypeRegistry:
    types = EventTypeRegistry()
    register_builtin_events(types)  # (1)!
    types.event("fisheries", "OfferMade")(OfferMade)
    types.event("fisheries", "RoundClosed")(RoundClosed)
    types.event("fisheries", "BranchOpened")(BranchOpened)
    return types


def uk_negotiator(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    global model_calls
    model_calls += 1
    asked = str(messages[-1].parts[-1].content)
    text = "We open at 10%." if "10%" in asked else "We hold at 12%."
    return ModelResponse(parts=[TextPart(text)])


def summariser_model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    global model_calls
    model_calls += 1
    offer = str(messages[-1].parts[-1].content).splitlines()[-1]
    return ModelResponse(parts=[TextPart(f"The round ended on: {offer}")])


class RoundSummary:
    """The application's summariser: renders a round, draws through a pinned model."""

    def __init__(self, resolver: PinResolver) -> None:
        self._resolver = resolver

    def __call__(self, events: Sequence[StoredEvent]) -> Consolidation:
        lines = [
            f"{e.payload['party']}: {e.payload['text']}"
            for e in events
            if e.envelope.type == "OfferMade"
        ]
        keys: list[str] = []
        model = PinnedModel(FunctionModel(summariser_model), self._resolver, on_key=keys.append)
        result = Agent(model).run_sync("Summarise this round:\n" + "\n".join(lines))
        return Consolidation(prose=result.output, pins=tuple(keys))


def chronicle_fold(
    store: SQLiteEventStore, reader: EventReader, resolver: PinResolver
) -> ChronicleFold:
    return ChronicleFold(
        SQLiteChronicleStore(store.connection),
        reader,
        boundary=EventTypes(("fisheries", "RoundClosed")),
        summarize=RoundSummary(resolver),
    )


def play_round(
    store: EventStore,
    types: EventTypeRegistry,
    resolver: PinResolver,
    round_number: int,
    instruction: str = "",
) -> None:
    agent = Agent(PinnedModel(FunctionModel(uk_negotiator), resolver))
    asked = f"Round {round_number}. UK delegation, make your offer on mackerel.{instruction}"
    offer = agent.run_sync(asked).output
    store.append(
        [
            types.pending(OfferMade(party="UK", text=offer)),
            types.pending(RoundClosed(round_number=round_number)),
        ]
    )


types = build_types()
talks = SQLiteEventStore(work / "talks.db")
reader = EventReader(talks, UpcastRegistry(), types)
ledger = PinLedger(talks, types)
consolidate = Projector(talks, reader, [chronicle_fold(talks, reader, ledger)])

round_ends: dict[int, int] = {}
for n in (1, 2, 3):
    play_round(talks, types, ledger, n)
    consolidate.catch_up()
    ledger.commit()
    round_ends[n] = talks.last_seq()  # (2)!
print(round_ends, "model calls:", model_calls)
```

1. Registers every library event, including `Forked`, so a reader can decode a fork.
2. The application's own map from its turns to seqs. The library only knows seqs, so turning "after round 2" into a cut is your job.

```text
{1: 4, 2: 8, 3: 12} model calls: 6
```

Each round wrote four events: the offer, the `RoundClosed` boundary, and the two pins that `ledger.commit()` promoted into the log (the offer's and the summary's). Record the seq after the commit, not at `RoundClosed`: a cut at `RoundClosed` would leave the round's pins out of the fork, and nothing could replay that round's calls from the fork's log.

## 1. Fork at a seq

[`fork`][fork] copies the source's events through `through_seq` into an empty target store and returns the `Forked` event it wrote. Here it keeps a save point of the talks as they stood after round 2:

```python title="fork_a_log.py (continued)"
save_point = SQLiteEventStore(work / "after-round-2.db")
saved = fork(talks, save_point, parent="talks.db", through_seq=round_ends[2])
print(saved.parent, saved.through_seq, saved.parent_head is not None)
```

```text
talks.db 8 True
```

`through_seq` takes two special values:

- leave it out, or pass `None`, to copy the whole source as it stands;
- pass `0` to copy nothing and record only the lineage. `parent_head` is then `None`.

The source is only read, and read once, so the cut and the copy are of the same log even while another writer appends to it. `talks` is unchanged.

## 2. Add your own events in the same batch

Pass `then=` to append events of your own after the `Forked` event, in the same batch as the copy. Either the whole fork is written or none of it is, so a reader never sees a fork without the note that says why it exists. This fork is the branch the rest of the guide plays on:

```python title="fork_a_log.py (continued)" hl_lines="6"
what_if = SQLiteEventStore(work / "what-if.db")
forked = fork(
    talks,
    what_if,
    parent="talks.db",
    through_seq=round_ends[2],
    then=[types.pending(BranchOpened(question="What if the UK opens at 10% in round 3?"))],
)
print(forked.through_seq, what_if.last_seq())
```

```text
8 10
```

The fork holds the 8 copied events, the `Forked` event at seq 9 and `BranchOpened` at seq 10. From here on, append to it and read it as you would any other log.

## 3. Rebuild projections on the fork

Only the log is copied, never your projections. Every fold on the fork starts at position 0 and reads the copy from the start, exactly as on a new log. A deterministic fold, such as a belief or identity fold, rebuilds to the same state as the source's at the cut, with no further work.

The chronicle is a **generative** fold: its summariser calls a model. On the fork it reproduces the source's sections without model calls **only if** its summariser draws through a [`ReplayPins`][replay-pins] built from the fork's own log, which holds the copied pins:

```python title="fork_a_log.py (continued)"
fork_reader = EventReader(what_if, UpcastRegistry(), types)
copied_pins = ReplayPins.from_events(what_if.read(), types)
calls_before = model_calls
Projector(what_if, fork_reader, [chronicle_fold(what_if, fork_reader, copied_pins)]).catch_up()

brief = Brief(SQLiteChronicleStore(what_if.connection), fork_reader)
for section in brief.depth():
    print(section.anchor.section_id, section.prose)
print("model calls:", model_calls - calls_before)
```

```text
1-2 The round ended on: UK: We hold at 12%.
3-6 The round ended on: UK: We hold at 12%.
model calls: 0
```

!!! warning "A fork does not rebuild its chronicle for free"
    Give the fork's summariser a [`PinLedger`][pin-ledger] instead, and catching up draws every summary again: the ledger answers only from its own unit's pins, not from pins already in the log. The prose then comes back identical only if the model happens to answer the same way. The same holds for a chronicle whose summariser drew through something other than a pin ledger, or a cut that left a round's pins out. [Rebuild only when you mean it](chronicle-sections.md#rebuild-only-when-you-mean-it) covers the trade-off.

The fork does not copy two things:

- **Positions.** A projection stored in the source's database stays there. Rebuild each one you need on the fork; which ones is the application's choice.
- **The source's scratch area.** Pins drawn but not yet committed in the source were never part of its log, so they are not copied. Commit the unit of work before you fork if the fork should replay it.

## 4. Replay or continue the run on the fork

Continue the branch as a new run: draw new turns through a `PinLedger` on the fork, and hand the chronicle to a fold that draws through the same ledger. The new projector reads the chronicle's position from the fork's database, so it continues after the sections that step 3 rebuilt:

```python title="fork_a_log.py (continued)"
fork_ledger = PinLedger(what_if, types)
continue_fork = Projector(what_if, fork_reader, [chronicle_fold(what_if, fork_reader, fork_ledger)])

play_round(what_if, types, fork_ledger, 3, " Open at 10%.")
continue_fork.catch_up()
fork_ledger.commit()
for section in brief.depth():
    print(section.anchor.section_id, section.prose)
```

```text
1-2 The round ended on: UK: We hold at 12%.
3-6 The round ended on: UK: We hold at 12%.
7-12 The round ended on: UK: We open at 10%.
```

Round 3 on the fork made two model calls, one for the offer and one for its summary. Its section covers seq 7 to 12: the two pins round 2 committed, the `Forked` and `BranchOpened` events, and round 3's offer and boundary. The summariser renders only `OfferMade` events, so the prose is unaffected.

The fork's log now holds the copied pins and the new ones, so the branch replays strictly from its own log like any recorded run:

```python title="fork_a_log.py (continued)"
replay = ReplayPins.from_events(what_if.read(), types, on_miss="strict")
calls_before = model_calls
fresh = SQLiteEventStore(":memory:")
for n, instruction in [(1, ""), (2, ""), (3, " Open at 10%.")]:
    play_round(fresh, types, replay, n, instruction)
print("model calls during replay:", model_calls - calls_before)
```

```text
model calls during replay: 0
```

This loop replays the offers. The chronicle's summaries replay the same way: give its summariser a `ReplayPins` over the fork's log, as in step 3.

??? info "Fork, or replay in record mode?"
    Both start a new run from an old one, but they branch at different places.

    - [`ReplayPins(on_miss="record", into=...)`](record-and-replay.md#continue-past-a-miss-instead-of-stopping) branches at the **first changed call**. It replays the old run until the code asks something new, then draws from there on. The new log holds the pins and a `ReplayDiverged` event, and your own events come from running the code again.
    - `fork` branches at a **position you choose**, whether or not anything changed there. It copies the domain events as well as the pins, so the fork holds the run's history before you run any code against it.

    Use record mode to explore what a code or prompt change does to a run. Use `fork` to take a run's state at a known point and continue from it.

## 5. Verify the fork

[`verify_fork`][verify-fork] checks the fork's own hash chain, and that each copy hashes to the head its `Forked` event recorded. Pass the source as `parent=` to check, as well, that the source's chain from its start through the cut still ends at that head, so an edit anywhere in the source's copied events shows. It returns the log's `Forked` events, oldest first. [`lineage`][lineage] lists them with their seqs:

```python title="fork_a_log.py (continued)"
print(verify_fork(what_if, parent=talks) == (forked,))
for seq, entry in lineage(what_if):
    print(seq, entry.parent, entry.through_seq)
```

```text
True
9 talks.db 8
```

A fork of a fork holds both `Forked` events. The older one is part of the copy, and the last one names the log this one was copied from:

```python title="fork_a_log.py (continued)"
again = SQLiteEventStore(work / "again.db")
fork(what_if, again, parent="what-if.db")
print([(seq, entry.parent) for seq, entry in lineage(again)])
```

```text
[(9, 'talks.db'), (15, 'what-if.db')]
```

`parent=` in `verify_fork` always means that last source: check `again` against `what_if`, and `what_if` against `talks`.

!!! warning "Event ids repeat across a source and its forks"
    The copy keeps every event's id, so a source and its forks share ids up to the cut. Event ids are unique within one log, not across logs. Anything that indexes several logs together, such as a search index or an audit table, must key on the log as well as the id.

## Verify it worked

- `verify_fork(target, parent=source)` returns without raising.
- `lineage(target)` ends with a `Forked` whose `parent` and `through_seq` are the ones you passed.
- Right after the fork, `target.last_seq()` is the cut, plus one for the `Forked` event, plus the number of `then=` events.
- A projection rebuilt on the fork matches the source's at the cut; for a generative fold, that holds when it drew through `ReplayPins` over the fork's log and the count of model calls stayed at zero.

## Troubleshooting

### `ConcurrencyError: a fork's target must be empty; it holds events through seq 14`

The target already holds a log, and a fork never lands on top of another log. Nothing was written. See [`ConcurrencyError`][concurrency-error]. Create a new store for each fork.

### `ForkOutOfRange: the source holds events through seq 12, so it can't be cut at 99`

The cut is past the end of the source ([`ForkOutOfRange`][fork-out-of-range]). A negative cut raises `ForkOutOfRange: a fork cuts at seq 0 or later, not -1`. Nothing was written in either case. Check how you turned your own turn or round into a seq.

### `ChainBroken: hash chain broken at seq 5: expected …, found …` from `fork`

The source was edited after it was written, somewhere within the events you asked to copy. The fork refuses to copy it, because an exact copy of an edited log would carry the edit on a clean chain and hide it. Nothing was written. Find out how the source changed before you fork it. [`ChainBroken`][chain-broken] from `verify_fork` means the same thing about the fork's own log.

### `ForkDiverged: the copy at seq 8 hashes to …, not the source's head …`

The fork's copy no longer matches the head its `Forked` event recorded. With `parent=`, the message can instead read `the source's chain through seq 8 no longer ends at the head the fork copied, …`: the source changed within the copied events after the fork was made, or is now shorter than the cut.

[`ForkDiverged`][fork-diverged] carries the details. `in_parent` says which side changed, `seq` is the cut, `expected` is the recorded head and `found` is the hash actually there (`None` when the source breaks before the cut or is shorter). The chain is tamper-evident, not a signature: it shows that something changed, not who changed it.

### `ForkSchemeUnknown`

The fork recorded its head under a hash scheme this version of the library does not compute ([`ForkSchemeUnknown`][fork-scheme-unknown]). [`CHAIN_SCHEME`][chain-scheme] names the scheme the installed version uses. Verify the fork with the library version that wrote it.

### `ValueError: a source was given for a log that was never forked`

`verify_fork(store, parent=...)` was called on a log with no `Forked` event, often with the two stores swapped. Pass the fork first and its source as `parent=`.

### `UnknownEventType: no versions registered for ('anagrapheus', 'Forked')`

The registry that reads the fork lacks the library's events. Register them with [`anagrapheus.register_builtin_events(types)`][register-builtin-events], as in the first example.

## Related

- [The Event Log and Projections](../explanation/event-log-and-projections.md#forking-a-log): why a log can be branched, and what the [hash chain](../explanation/event-log-and-projections.md#every-event-is-chained-to-the-one-before) does and does not prove.
- [How to Record a Run and Replay It Offline](record-and-replay.md): strict replay, and continuing past a miss in record mode.
- [How to Consolidate History into Chronicle Sections](chronicle-sections.md): the summariser, and why a generative fold is rebuilt only on purpose.

[fork]: ../reference/anagrapheus/timeline/fork.md#anagrapheus.timeline.fork.fork
[forked]: ../reference/anagrapheus/timeline/fork.md#anagrapheus.timeline.fork.Forked
[verify-fork]: ../reference/anagrapheus/timeline/fork.md#anagrapheus.timeline.fork.verify_fork
[lineage]: ../reference/anagrapheus/timeline/fork.md#anagrapheus.timeline.fork.lineage
[fork-diverged]: ../reference/anagrapheus/timeline/fork.md#anagrapheus.timeline.fork.ForkDiverged
[chain-broken]: ../reference/anagrapheus/timeline/chain.md#anagrapheus.timeline.chain.ChainBroken
[chain-scheme]: ../reference/anagrapheus/timeline/chain.md
[concurrency-error]: ../reference/anagrapheus/timeline/errors.md#anagrapheus.timeline.errors.ConcurrencyError
[fork-out-of-range]: ../reference/anagrapheus/timeline/fork.md#anagrapheus.timeline.fork.ForkOutOfRange
[fork-scheme-unknown]: ../reference/anagrapheus/timeline/fork.md#anagrapheus.timeline.fork.ForkSchemeUnknown
[pin-ledger]: ../reference/anagrapheus/timeline/pins.md#anagrapheus.timeline.pins.PinLedger
[replay-pins]: ../reference/anagrapheus/timeline/replay.md#anagrapheus.timeline.replay.ReplayPins
[pinned-model]: ../reference/anagrapheus/provider/model.md#anagrapheus.provider.model.PinnedModel
[chronicle-fold]: ../reference/anagrapheus/chronicle/fold.md#anagrapheus.chronicle.fold.ChronicleFold
[register-builtin-events]: ../reference/anagrapheus/index.md#anagrapheus.register_builtin_events
