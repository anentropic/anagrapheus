# Persona Report

**Generated:** 2026-12-15
**Audience:** Python developers building long-running, replayable LLM agents (advanced)
**Scenarios tested:** 6
**Results:** 6 PASS, 0 PARTIAL, 0 FAIL

## Summary

For this persona the documentation now works end to end. The new fork guide is a complete how-to: it turns "after round 2" into a seq (and says why the cut must fall after the round's committed pins), shows `then=`, rebuilds a generative fold on the fork with zero model calls, continues and strictly replays the branch, verifies it, and lists the real error messages. Both PARTIALs from the previous run are fixed: the assembly guide now builds a `ChronicleSlice` + `LogSlice.events(since_seq=...)` grant, and the schema guide now shows an application fold receiving upcast events. What remains is small friction, listed per scenario and under "Minor observations".

Method note: this run read the documentation only; no code was executed (the evaluator's tools were limited to reading files). Code examples were checked for completeness, internal consistency (imports, seq arithmetic, printed output against the code) and plausibility. S1 to S5 are the scenarios from the 2026-10-13 run, reused unchanged because the page set changed by one page; S6 was added to cover the new fork API. That brings this persona to six scenarios, one over the usual 3-5, to keep the earlier five comparable across runs.

---

## Scenario S1: Run the negotiation example offline, verify its replay, and locate each layer

**Verdict:** PASS

### Navigation Path

1. Started at: README.md
   - Found: the `examples/negotiation/` link and `uv run python -m examples.negotiation`, plus the documentation link.
   - Followed: Documentation, then Overview, then "Where to go next", then Tutorials, then "Touring the Negotiation Example".
2. Navigated to: tutorials/negotiation-example.md
   - Unchanged since the previous run, where every step ran and matched. Clone requirement, tour script, expected output and the "where each layer lives" table are all still present.
   - Next steps still link to the matching how-tos.

---

## Scenario S2: Record my own agent with a pinned tool and replay it offline in a test

**Verdict:** PASS

### Navigation Path

1. Started at: README.md, then Overview "A first taste".
   - Found: a complete, offline record-then-replay script with output.
   - Followed: Getting Started.
2. Navigated to: tutorials/getting-started.md
   - The `PinMiss` example output now shows `p1:model_call:…` instead of a concrete hash prefix, which is more honest for a reader whose key will differ.
   - Next steps now also offer "Fork a log".
   - Followed: "Record a run and replay it offline".
3. Navigated to: how-to/record-and-replay.md
   - Recording, strict replay, real provider with a placeholder key, record-mode branching with `into=`, troubleshooting. The UnknownEventType entry now says that `anagrapheus.timeline.register_builtin_events` covers only pin events and `Forked`.
   - Followed: "How to Pin Model and Tool Calls".
4. Navigated to: how-to/pin-model-and-tool-calls.md
   - New: the `TypeError` for a `repr` that names a memory address (warning + troubleshooting), the `PinInFlight` troubleshooting entry, and a DEBUG-level `CallDetail` logging example with its output. All useful for this persona: the `repr` rule explains a class of silent replay misses, and the DEBUG handler answers "what was this call shown?" directly.
   - Minor friction: the DEBUG section links `CallDetail`, `CallUsage` and `ShownMessage` as if they were classes, but the example reads them by subscript (`detail["kind"]`, `detail["usage"]`) and prints `usage` as a plain dict. One clause saying they are TypedDicts (JSON-shaped dicts) would remove the doubt about attribute vs key access.

---

## Scenario S3: Private beliefs per agent, then merge two names and re-key in every scope

**Verdict:** PASS

### Navigation Path

1. Started at: README.md, then Overview, then How-To Guides, then "How to Keep Per-Agent Beliefs as a Fold".
2. Navigated to: how-to/per-agent-beliefs.md
   - Now names doxastica's two backends (`InMemoryBackend`, `LadybugBackend` with the `doxastica[ladybug]` extra) and what `durable=` does on reopen. This closes the previous run's note about persistent backends.
   - Followed: Related, then "How to Resolve Identity and Re-key Beliefs After a Merge".
3. Navigated to: how-to/identity-and-rekey.md
   - New: reading the audit trail with typed `detail` records (`MergedDetail`, `AbsorbedDetail`), with code and output; troubleshooting for `MalformedRekeyBatch`, `MergeCycleInBatch` and `OutOfOrderDecision`, each saying the usual cause and the fix.
   - "After a split, choose the successor" now has a full example, including minting the products' ids through `mint_entity_id` with the run's resolver. This closes the previous run's note.

---

## Scenario S4: A long-context prompt with chronicle past and recent offers, granted, budgeted and pinned

**Verdict:** PASS (previously PARTIAL)

### Navigation Path

1. Started at: README.md, then How-To Guides, "Long contexts".
2. Navigated to: how-to/chronicle-sections.md
   - Step 4 now says plainly that `Brief` and `Brief.tail` are for inspection and are not slices, and links to "Put chronicle prose in a prompt".
3. Navigated to: how-to/assemble-prompts.md > Put chronicle prose in a prompt
   - Shows a grant with `past=ChronicleSlice(chronicle, upto_seq=...)` and `room=LogSlice(...)`, reads offers with `events(since_seq=through)` from the last section's `anchor.to_seq`, cites `SectionRef`/`EventRef`, budgets, renders and sends the prompt through `PinnedModel`. The rendered output shows the `SUMMARISED (advisory prose, not canon):` block, and `context.read` shows the split.
   - The paragraph after the example explains why the split cannot repeat or lose events. The previous gap is closed.

---

## Scenario S5: Evolve an event schema while old logs still read, fold and replay

**Verdict:** PASS (previously PARTIAL)

### Navigation Path

1. Started at: README.md, then How-To Guides, then "How to Evolve Event Schemas with Upcasters".
2. Navigated to: how-to/evolve-event-schemas.md
   - Step 3 now includes a complete application fold (`OffersByStock`, `name`, `fold = "deterministic"`, `apply(self, event: StoredEvent, txn)`), run through a `Projector`, with output showing the v1 offer counted under `mackerel`. It states that `apply` receives events already upcast.
   - The Recordings bullet now says that default replay decodes only library pin events, so a change to `OfferMade` cannot break a replay, and that upcasts matter for `promote_as=`/`extract=` types. The previous doubt is resolved.
3. Checked: explanation/event-log-and-projections.md > Folds and projections now says what `apply` receives and links to the how-to fold.

---

## Scenario S6: Fork a recorded negotiation after round 2, rebuild the branch, play a different round 3, and verify the fork

**Verdict:** PASS

### Navigation Path

1. Started at: README.md
   - Found: documentation link. No mention of forking (expected; README is short).
   - Followed: Documentation, then Overview.
2. Navigated to: index.md
   - Found: the `anagrapheus.timeline` row now mentions "forking a log with verifiable lineage", but it links to the reference index rather than the guide. "Where to go next" does not name forking.
   - Followed: How-To Guides tab.
3. Navigated to: how-to/index.md
   - Found: "How to Fork a Log and Verify Its Lineage" under "Pinning and replay", with a one-line abstract that matches the goal exactly. (Getting Started's Next steps also links to it.)
4. Navigated to: how-to/fork-a-log.md
   - Opening sentence says what a fork is and why ("what if the UK opens at 10% in round 3?"). "Before you start" defines seq, hash, head, fork, cut, lineage, projection, position, pin and replay, and links to the two explanation pages: Rule 5 is met for every never-assume term involved.
   - "Who decides what" table: where to cut, what `parent` means and which projections to rebuild are the application's; copying, recording lineage and checking are the library's. Clear.
   - The shared script is complete (imports, event types, summariser, chronicle fold, `play_round`) and self-consistent: four events per round gives `{1: 4, 2: 8, 3: 12}` and six model calls. The annotation explains why the cut is taken after `ledger.commit()`, not at `RoundClosed`. That is the sharp edge an advanced reader would otherwise hit.
   - Step 1 (`fork(..., through_seq=round_ends[2])`) and the special values `None` and `0` are explained. Step 2 shows `then=` and the all-or-nothing batch; the seq arithmetic (8 copied, `Forked` at 9, `BranchOpened` at 10) checks out.
   - Step 3 rebuilds the chronicle on the fork through `ReplayPins.from_events(what_if.read(), types)` with `model calls: 0`, and the warning says what happens with a `PinLedger` instead. It states that positions and the source's scratch are not copied.
   - Step 4 continues round 3 through a ledger on the fork (section `7-12`, explained) and replays the branch strictly with `model calls during replay: 0`. The collapsible "Fork, or replay in record mode?" helps the persona choose between this and `on_miss="record"`.
   - Step 5: `verify_fork(what_if, parent=talks)`, `lineage`, a fork of a fork (`[(9, 'talks.db'), (15, 'what-if.db')]`, consistent with 14 events before the second fork), and the event-id warning for cross-log indexes.
   - "Verify it worked" and Troubleshooting cover a non-empty target, an out-of-range cut, `ChainBroken`, `ForkDiverged` (with `in_parent`/`seq`/`expected`/`found`), `ForkSchemeUnknown`, swapped arguments and unregistered `Forked`.
5. Followed: Related, then explanation/event-log-and-projections.md > Forking a log, and "Every event is chained to the one before".
   - The chain's limits (tamper-evident, not a signature; cannot see truncation) are explained, and the forking section now matches the how-to on generative folds (ReplayPins vs a fresh ledger). The anchors `#forking-a-log`, `#every-event-is-chained-to-the-one-before`, `#3-rebuild-projections-on-the-fork`, `#continue-past-a-miss-instead-of-stopping` and `#rebuild-only-when-you-mean-it` all match headings on the target pages.

Minor friction, not verdict-affecting:
- Step 4 says "the branch replays strictly from its own log like any recorded run", but the replay loop re-runs only the offers, not the chronicle summaries. A reader who wants to replay the whole branch has to combine this with step 3. One sentence saying that the summaries replay the same way as step 3 would close it.
- "Verify it worked" says that a projection rebuilt on the fork matches the source's at the cut, but no snippet compares them. The step 3 output can be compared by eye with the source's sections, which were never printed for `talks`.
- Troubleshooting headings for `ConcurrencyError`, `ForkOutOfRange` and `ForkSchemeUnknown` are not linked to reference entries (Rule 4), while `ChainBroken` and `ForkDiverged` are. `CHAIN_SCHEME` links to the `chain` module page without an anchor.
- The `ForkOutOfRange` entry says "how you turned your own position (a turn, a round) into a seq", which reuses "position", the word the page just defined as a projection's seq. "Your own turn or round" would avoid the clash.
- `ChronicleFork` (a chronicle error about superseded sections, in how-to/chronicle-sections.md) shares the word "fork" with log forks but is unrelated. A reader moving between the two guides may assume a connection. One clause in the chronicle troubleshooting ("unrelated to forking a log") would help.

---

## Minor observations (not verdict-affecting)

- **Discoverability of forking from the Overview:** index.md mentions forking in the `timeline` table row but links only to the reference index, and "Where to go next" does not name the fork guide. Readers reach it through the How-To index or Getting Started's Next steps, which is enough.
- **Carried over from the previous run:** generated reference pages may still render docstrings that cite internal design IDs; the prose pages avoid them. This was not rechecked, because the reference is generated at build time.

---

## Revision Recommendations

### FAIL Issues (trigger revision)

None.

### PARTIAL Issues (for project author approval)

No revision needed. All scenarios passed.

Optional polish, for the project author's consideration:

| Scenario | Page | Gap | Suggested Fix |
|----------|------|-----|---------------|
| S6 | how-to/fork-a-log.md > 4. Replay or continue the run on the fork | The strict replay re-runs only offers, yet the text says the branch replays "like any recorded run". | In how-to/fork-a-log.md, section 4: add a sentence that the chronicle's summaries replay the same way, through a `ReplayPins` over the fork's log as in step 3. |
| S6 | how-to/fork-a-log.md > Troubleshooting | `ConcurrencyError`, `ForkOutOfRange`, `ForkSchemeUnknown` unlinked; `CHAIN_SCHEME` link has no anchor. | In how-to/fork-a-log.md, Troubleshooting: link each exception and `CHAIN_SCHEME` to its reference entry (Rule 4). |
| S6 | how-to/fork-a-log.md > Troubleshooting > ForkOutOfRange | "your own position (a turn, a round)" clashes with the page's definition of position. | Reword to "how you turned your own turn or round into a seq". |
| S6 | how-to/chronicle-sections.md > Troubleshooting > ChronicleFork | Name suggests a link to log forks. | Add "This is about the chronicle's sections, not about forking a log." |
| S6 | index.md > What is in the package / Where to go next | Forking is mentioned but not linked to its guide. | In index.md, "Where to go next": add the fork guide to the How-To bullet's examples, or link "forking a log" in the timeline row to how-to/fork-a-log.md. |
| S2 | how-to/pin-model-and-tool-calls.md > DEBUG logging section | `CallDetail`/`CallUsage`/`ShownMessage` are linked like classes but read by key. | In how-to/pin-model-and-tool-calls.md, the `CallDetail` paragraph: say they are TypedDicts (plain dicts), so `detail["kind"]`, not `detail.kind`. |
