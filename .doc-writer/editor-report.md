# Editor Report

**Generated:** 2026-12-15
**Files reviewed:** 12 in full (1 new, 11 refreshed); terminology pass over all 21 pages in `docs/src/`
**Changes made:** 21
  - BLOCKING: 15
  - SUGGESTION: 6
  - NITPICK: 0

## Summary

The new fork how-to and the refreshed pages are accurate against 0.6.0. Every accuracy claim checked out, and the code examples on `fork-a-log.md`, `show_calls.py` and the identity page run with the printed output shown. Most of the edits add API reference links that were missing from the new prose, plus a few deslop rewrites on the new page. Edits to refreshed pages were limited to the text changed in this run.

---

## docs/src/how-to/fork-a-log.md (new)

### BLOCKING

| Section | Description | Fix |
|---------|-------------|-----|
| 3. Rebuild projections (warning) | `PinLedger` not linked | Linked to `[pin-ledger]` |
| Troubleshooting: UnknownEventType | `anagrapheus.register_builtin_events(types)` not linked | Linked to `reference/anagrapheus/index.md#anagrapheus.register_builtin_events` (new `[register-builtin-events]` def) |

### SUGGESTION

| Section | Description | Fix |
|---------|-------------|-----|
| Intro | Opening wrote about the guide ("This guide shows how to…") | Stated the task directly ("Branch a log at a chosen event…"). "all without touching the original" became "The original log is only read." |
| The run this guide forks | Importance announcement ("…rather than at `RoundClosed`, matters:") | "Record the seq after the commit, not at `RoundClosed`: …" |
| 2, 3, 4, record-mode box | Claude tells "carries on" / "carry" (3 instances) and "it is an ordinary log" | "continues", "does not copy", "continue from it", "append to it and read it as you would any other log" |

Post-processing: the `INTERNAL NOTES FOR EDITOR` block was removed.

---

## docs/src/explanation/event-log-and-projections.md (§ Forking a log)

### BLOCKING

| Section | Description | Fix |
|---------|-------------|-----|
| Forking a log | `ReplayPins` was linked to the how-to page instead of its API reference entry | Linked to `[replay-pins]` (`timeline/replay.md#…ReplayPins`). Added a cross-type link to the how-to's step 3 (`../how-to/fork-a-log.md#3-rebuild-projections-on-the-fork`) so the procedure stays reachable |

---

## docs/src/explanation/pinning-and-replay.md

### BLOCKING

| Section | Description | Fix |
|---------|-------------|-----|
| Draw/Reuse/Commit list, Reuse | `resolve_async`, `resolve_stream` and `resolve` not linked (3) | Linked to `PinLedger.resolve_async` / `.resolve_stream` / `.resolve` (new defs) |

### SUGGESTION

| Section | Description | Fix |
|---------|-------------|-----|
| Reuse | "rather than both calling the model" (flagged as a tell) | "…wait for the draw already in flight, so the model is called once." |

---

## docs/src/how-to/pin-model-and-tool-calls.md

### BLOCKING

| Section | Description | Fix |
|---------|-------------|-----|
| Troubleshooting: PinInFlight | `resolve`, `PinnedModel`, `pinned_tool`, `resolve_async`, `resolve_stream` not linked (5) | Linked (existing `[pinned-model]`/`[pinned-tool]` defs; new `[pin-ledger-resolve*]` defs) |

---

## docs/src/how-to/identity-and-rekey.md

### BLOCKING

| Section | Description | Fix |
|---------|-------------|-----|
| Troubleshooting: MalformedRekeyBatch | `plan_rekeys` and `registry.rekeys_since(seq)` not linked (2) | Linked to `[plan-rekeys]`, `[rekeys-since]` |
| Troubleshooting: OutOfOrderDecision | `IdentityFold` and `Projector` not linked (2) | Linked to `[identity-fold]` and a new `[projector]` def |

---

## docs/src/explanation/identity.md

### SUGGESTION

| Section | Description | Fix |
|---------|-------------|-----|
| Corrections / audit paragraph | Importance announcement "This matters for audit:" | "For audit, [`IdentityRegistry.history(entity_id)`] returns…" |

---

## docs/src/index.md, explanation/architecture.md, tutorials/getting-started.md, how-to/index.md, explanation/index.md, reference/index.md

No changes. The refreshed text is accurate and its links resolve. The scanner flags on these pages fall in prose this run did not touch, so they were left alone (see below).

---

## Flagged, not changed

- **`src/anagrapheus/timeline/fork.py` has an uncommitted docstring edit** in the working tree. It is outside the docs scope and was left as found. It matches what the docs now say (a fork's generative fold replays only through `ReplayPins` over the fork's log).
- **fork-a-log.md troubleshooting headings** name `ConcurrencyError`, `ForkOutOfRange`, `ChainBroken`, `ForkSchemeUnknown`, `ValueError` and `UnknownEventType` as error-message headings. Links in headings are not wanted, and the bodies for `ConcurrencyError`, `ForkOutOfRange` and `ForkSchemeUnknown` never name the symbol, so they have no reference link. If you want them, the Author could add a "See [`X`][x]." line to each.
- **`CHAIN_SCHEME`** links to the `chain` module page because mkdocstrings generates no anchor for the constant.
- **fork-a-log.md "Before you start"** defines eight terms inline, which leans towards explanation. It was kept because the persona's never-assume list covers these terms and each one links to the explanation pages.
- High LIKENESS on architecture.md (0.94), reference/index.md (0.89) and pinning-and-replay.md (0.87) comes from prose this run did not touch.

---

## Terminology Changes

No normalizations were needed. All 21 pages agree with `terminology.yaml`: "summariser" in prose and `Summarizer` in code; "re-key" in prose; "position", with "watermark" only in the contrast note; "scratch area" or "pin scratch"; SQLite. The British spellings in the new prose are correct (serialises, serialisable).

`terminology.yaml` gained these `project_terms`, which protect them from the scanner: hash chain, tamper-evident, fork of a fork, pin scratch, generative fold, pin ledger, record mode, strict replay, call policy, event log, re-key plan, audit trail.

| Term | Before | After | Authority |
|------|--------|-------|-----------|
| (none) | | | |

## Deslop Measurements

| Page | Likeness before | Likeness after | Fixed | Left on purpose |
|------|-----------------|----------------|-------|-----------------|
| how-to/fork-a-log.md | 0.69 | 0.54 | writing-about-the-doc opening, importance announcement, 'carries'/'carry'/'ordinary' tells | formatting (bold marks the defined terms), pronouns, dropped_that (in sentences that read naturally) |
| explanation/pinning-and-replay.md | 0.89 | 0.87 | 'rather than' tell in the changed Reuse bullet | remaining flags are in untouched prose |
| explanation/identity.md | 0.81 | 0.79 | "This matters" announcement | remaining flags are in untouched prose |
| how-to/pin-model-and-tool-calls.md | 0.79 | 0.79 | — (links only) | flags are in untouched prose |
| how-to/identity-and-rekey.md | 0.65 | 0.65 | — (links only) | flags are in untouched prose |
| explanation/event-log-and-projections.md | 0.79 | 0.79 | — (link retargeted on purpose; compare reports the old link target as dropped) | flags are in untouched prose |
| index.md | 0.76 | 0.76 | — | flags are in untouched prose |
| explanation/architecture.md | 0.94 | 0.94 | — | new Tamper evidence / Branching paragraphs read cleanly; the flags are in older prose |
| tutorials/getting-started.md | 0.57 | 0.57 | — | — |
| how-to/index.md | 0.16 | 0.16 | — | — |
| explanation/index.md | 0.79 | 0.79 | — | triad in the updated abstract is a real three-part list |
| reference/index.md | 0.89 | 0.89 | — | list of symbols, correct for reference |
