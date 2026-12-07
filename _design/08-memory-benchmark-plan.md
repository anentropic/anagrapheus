# Memory benchmark plan: a cited belief cache over an event log

**Created 2026-12-07.** Plan for a benchmarked memory layer built on anagrapheus,
aimed at a published result and a blog post. Nothing here is built yet. Prices,
dataset counts and sizes were checked on the date above; token and cost figures
marked *estimate* still need measuring (M0).

---

## 1. Why this experiment

[*The Bitter Lesson for Agent Memory*](https://hatchery.build/blog/the-bitter-lesson-for-agent-memory)
(hatchery.build, 2026-12-02) argues that write-time extraction and consolidation
(Mem0-style fact stores, summaries) throw away information a later query needs, and
that an agent running FTS5 and SQL over an immutable event log matches or beats
specialised memory systems on LongMemEval, BEAM and others. It then proposes, and
explicitly does not evaluate, a cache hierarchy over the log:

- **L0**: materialised values, zero hops, each keeping references to the source
  events, invalidated when a contradicting event arrives.
- **L1**: an index of pointers into the log (FTS5 snippets, summaries).
- **L2**: the lossless event log.

anagrapheus already has most of that shape. The log is the only authority; beliefs
are disposable projections, each recording the event it was folded from, with
revision chains and as-of reads in doxastica. What it lacks is L1: the chronicle's
retriever port has only a substring placeholder.

The article's own numbers suggest where a cache might pay: a consolidated "sleep-time
wiki" helped weaker models (+0.23 Sonnet 5.5, +0.13 Haiku 5.5 on its continual
learning task) and did nothing for the strongest. So the interesting question is not
"does the cache win" but **who it helps, at what cost**. Any outcome is reportable:
a positive result is a cost/accuracy Pareto gain, a null result is the first test of
the hierarchy and supports the article.

What anagrapheus contributes beyond the data structures:

- **Cheap iteration.** Extraction, answers and judging are all pinned. Ingest is paid
  for once; changing a fold, a projection or a grader replays for free; changing one
  arm's prompt re-draws only that arm's calls.
- **Verifiable results.** The recordings are published, and one command replays every
  number offline without reaching a model. Most memory-benchmark claims, the
  article's included, cannot be checked that way.

## 2. What gets built

Not an agent harness: pydantic-ai runs the loop, anagrapheus records it.

1. **A memory layer** (the reusable part: `anagrapheus-memory`, see the layout
   below). Everything is a projection over one log per conversation:
   - L2: every chat turn appended as an event, session date in the payload.
   - L1: a new fold building `messages(seq, session_id, session_date, role, content)`
     plus an FTS5 table, in the same SQLite file and transaction as the log's
     position.
   - L0: an extractor model reads each session and writes belief events through the
     identity and predicate layers: current values, revision history, cited events.
   - Tools over those layers: `search`, `sql` (read-only), `read_session`,
     `beliefs`, `read_event`, and `recall` for the sub-agent arm.
2. **A thin answering agent.** A pydantic-ai `Agent` whose model is wrapped in
   `PinnedModel`. Arms differ only in which tools it is given.
3. **An eval rig.** Loader (one LongMemEval question → one log), pinned judge, arm and
   model configs, metrics, paired statistics, and a replay command.
4. **Small anagrapheus changes**, listed in §8.

### Repository layout

Everything lives in this repo. The root becomes a uv workspace; the library stays
where it is, and the new code goes in two member packages:

```
anagrapheus/
├── pyproject.toml              # + [tool.uv.workspace] members = ["packages/*"]
├── src/anagrapheus/            # the library, unchanged apart from §8 items 2–4
└── packages/
    ├── anagrapheus-memory/     # import anagrapheus_memory: L1 projection, L0 extractor
    │                           #   and predicates, tools, the recall sub-agent
    └── anagrapheus-bench/      # import anagrapheus_bench: LongMemEval loader, arms,
                                #   judge, metrics, statistics, replay CLI
```

- **Separate import names, not `anagrapheus.memory`.** `anagrapheus` is a regular
  package with an `__init__.py`, so a second distribution cannot add a subpackage to
  it without turning it into a namespace package.
- **anagrapheus-memory** is written to be publishable later. It depends on
  anagrapheus; nothing in `src/anagrapheus` depends on it.
- **anagrapheus-bench** is never published. It depends on both, and is the only place
  that knows LongMemEval exists.
- **Release is unaffected:** `uv build` at the root builds only the root package.
- **Tooling to extend in M0:** basedpyright's `include`, ruff's `src`, pytest's test
  paths and CI, so the members are held to the same gates as the library.
- **Recordings stay out of git.** One log per question, pins included, is likely
  hundreds of MB in all (*estimate*); publish them as a HuggingFace dataset and have
  the replay command fetch them.

## 3. Hypotheses

**Superseded for the main benchmark by §17** (BEAM, registered 2026-12-07). Kept
as first written, for LongMemEval_S.

- **H1.** With a cheap model, the hierarchy (B) beats raw logs (A) on
  knowledge-update questions at equal or lower cost.
- **H2.** Cheap model + hierarchy closes at least half the gap to a strong model on
  raw logs, at roughly a tenth of the cost.
- **H3.** With a strong model, the cache adds about nothing (replicates the article).
- **H4.** Cache-only (C) is clearly worse on temporal-reasoning, testing the
  lossy-extraction critique directly.
- **H5.** A strong answerer with a cheap retrieval sub-agent (A-sub) lands within a
  few points of the strong model searching inline, at half the cost or less. Where it
  loses, the main failure is the hand-off (output recall well below trajectory
  recall) rather than search.

## 4. Dataset

**LongMemEval_S, cleaned release** (Sep 2025;
[HF](https://huggingface.co/datasets/xiaowu0162/longmemeval-cleaned),
`longmemeval_s_cleaned.json`, 277 MB, MIT). Counts as verified:

| question_type | count | of which abstention (`_abs`) |
|---|---|---|
| multi-session | 133 | 12 |
| temporal-reasoning | 133 | 6 |
| knowledge-update | 78 | 6 |
| single-session-user | 70 | 6 |
| single-session-assistant | 56 | 0 |
| single-session-preference | 30 | 0 |
| **total** | **500** | **30** |

- **Main set:** knowledge-update + temporal-reasoning, **211 questions**.
  Extension if results are ambiguous: multi-session (+133).
- **Haystacks:** median 48 sessions and ~490k characters (~120k tokens) per question.
  Sessions are almost entirely unique per question (19,195 unique across 500), so
  each question gets **its own log**; ingest is sequential within a question and
  parallel across questions. The main set covers ~9.5k sessions, ~98M characters.
- Each record carries `question_date`, `haystack_dates`, `answer_session_ids`, and
  turn-level `has_answer` labels.
- **Repeated sessions.** 5 of the 211 main-set haystacks hold the same session twice, at
  two dates. Each occurrence is its own haystack entry, so ingest logs the second as
  `<id>#2` (found in M0).
- **Schema work** uses `longmemeval_oracle.json` (evidence sessions only, 15 MB).
- **Later, optional:** BEAM-128K ([arXiv 2510.27246](https://arxiv.org/abs/2510.27246),
  [HF](https://huggingface.co/datasets/Mohammadta/BEAM)), 20 conversations, the
  knowledge update / contradiction resolution / temporal reasoning abilities
  (~120 questions), nugget-judged.

## 5. Arms

| Arm | Answerer sees | Purpose |
|---|---|---|
| **A: raw logs** | L2 + L1: `search` (FTS5), read-only `sql`, `read_session` | The article's baseline, reimplemented in Python |
| **B: hierarchy** | A + L0: `beliefs(query)` → current value, revision chain with session dates, cited event seqs | The test |
| **C: cache only** | L0 + `read_event(seq)` for citations only; no free search | Lossiness ablation |
| **O: oracle** | Evidence sessions in context | Ceiling |
| **A-sub: retrieval sub-agent** | One tool, `recall()`, returning a bundle of at most 8 ranked items, each an excerpt with event seq and session date | Sub-agent vs inline search |

**A-sub details**

- The retriever holds arm A's tools and receives the question verbatim plus its
  `question_date`. The answerer calls `recall()` with no argument, so the retriever
  never depends on the answerer's wording.
- The bundle is a pydantic model, so its size limit is enforced, not requested.
- The retriever's model calls go through `PinnedModel` and are keyed on the question
  alone. Swapping the answerer model then replays every retrieval call from the
  recording: "same retrieval, different answerer" costs only the answerer.
- `recall` itself is *not* wrapped with `pinned_tool` (changed in M0). Re-running the
  retriever from its pins reproduces the bundle *and* what the retriever saw; a pinned
  tool result would skip the retriever on replay and lose trajectory recall.
- Pairings: cheap answerer + cheap retriever; strong answerer + cheap retriever.
  The reference is arm A on the strong model. Use the best cheap model from arm A,
  not all three.
- **B-sub** (belief cache behind the sub-agent) only if B beats A.

## 6. Models

OpenRouter list prices on 2026-12-07, $ per million tokens, input / output.

| Role | Model | Price |
|---|---|---|
| Cheap answerer | `deepseek/deepseek-v4.1-flash` | 0.05 / 0.48 |
| Cheap answerer | `anthropic/claude-haiku-5.5` | 0.10 / 0.50 |
| Cheap answerer | `qwen/qwen3.7-flash` | 0.03 / 0.13 |
| Strong reference | `anthropic/claude-sonnet-5.5` | 2 / 10 (cache read 0.10) |
| Strong reference (spot checks) | `anthropic/claude-opus-5.5` | 4 / 20 (cache read 0.20) |
| Extractor (fixed across arms) | `anthropic/claude-haiku-5.5` | 0.10 / 0.50 |
| Judge (fixed, reported) | the official `evaluate_qa.py` prompts; that script uses gpt-4o | — |

- **Strong models are Anthropic, through OpenRouter's BYOK route** (decided
  2026-12-07): requests still go through OpenRouter, but the tokens are billed to an
  Anthropic API account, not to the OpenRouter credit. Whether OpenRouter adds a BYOK
  fee that counts against the OpenRouter cap is *to check* on the first probe run.
- `prices.py` snapshots OpenRouter's list prices, so a BYOK run reports what it would
  cost at list price. That is the right number for the write-up; the actual bill is on
  the Anthropic console.
- **Anthropic caching is explicit.** Anthropic caches only up to a `cache_control`
  breakpoint, unlike DeepSeek and Qwen, which cached automatically in M0. Without it a
  strong arm costs about twice as much (§10). Check `cache_read_tokens` on the probe
  run before a full run, and add the breakpoint through OpenRouter if it is zero.
- **Claude Sonnet 5.5 and Opus 5.5 reject a forced tool choice** (`tool_choice` "any"
  or a named tool returns 400). An agent whose output is structured (the A-sub
  retriever's `RecallBundle`) may make pydantic-ai send one, so a Claude retriever needs
  checking first; Claude as the plain-text answerer does not. Both models think by
  default (Opus 5.5 at effort medium, Sonnet 5.5 at high), and thinking is billed as
  output.
- Haiku 5.5's price holds for prompts up to 100K tokens ($0.50 / $2.50 beyond). The
  tool loop keeps prompts well under that; a long-context arm would not.
- The extractor's cost is charged to arms B and C.
- Pin exact model ids. They are part of every pin key anyway.
- Hand-grade ~50 answers to measure judge agreement. Prefer a judge from a different
  family to the answerer where possible.

## 7. The belief schema (the hard part)

anagrapheus predicates are declared schema over entity ids; LongMemEval facts are
open-domain ("where I keep my old sneakers"). Starting point, to be settled in the M1
spike on the oracle split:

- **Entities through the identity layer:** the user, plus the things they mention
  ("my Civic", "sister Emma"). The extractor resolves surface forms to candidates and
  then establishes or aliases, all pinned.
- **About three predicates:**
  - `attr(subject, attribute) → str`, functional. Revision supersedes; doxastica keeps
    the chain.
  - `occurred(event) → date`, functional.
  - `prefers(subject, topic) → str`.
- **Attribute names are entities too,** so merging "commute time" with "daily
  commute" goes through `plan_rekeys`. That gives the identity layer a real role in
  the result.

**Main risk:** a rigid schema plus extraction errors makes L0 worse than nothing.
Arm B therefore keeps L1/L2 and the citations, so the answerer can check a cached
value against its source.

## 8. Library and harness work

anagrapheus-memory:

1. **L1 search projection.** A fold building the messages table and FTS5 index on the
   log's own connection. It lives in `anagrapheus-memory`, not the library: the
   library keeps ranked retrieval behind a port, and this is one implementation of it.

anagrapheus (`src/anagrapheus`):

2. **Session dates.** `events.created_at` is wall-clock time, so domain dates go in
   the payload and the projection exposes them.
3. **k independent samples under pinning.** A sample index must reach the call key
   (via the call policy); without it, repeated runs replay one draw.
4. ~~**Token and cost capture per pinned call.**~~ *Not needed (M0):* a pinned
   response's usage replays exactly, so the bench prices recorded token counts with a
   snapshot of OpenRouter's prices kept in each run's `config.json`.

anagrapheus-bench:

5. **Keep `has_answer` labels out of the log.** They go in a side table only the
   evaluator reads; otherwise they leak to the agent.
6. **`recall` tool** running a nested pydantic-ai agent and returning the typed bundle
   (the tool itself belongs in anagrapheus-memory; the bench supplies its config).
7. **Pinned judge,** so regrading and judge changes are cheap to compare.

## 9. Metrics and statistics

- Accuracy per question type (official judge prompts); abstention reported apart.
- $ per question, tool calls per question, tokens; answerer context tokens for A-sub.
- **Trajectory recall:** did the agent (or retriever) open or search up a
  `has_answer` turn?
- **Output recall (A-sub):** did that turn make it into the bundle? Inline arms keep
  everything in context, so only trajectory recall applies to them.
- **L0 staleness (knowledge-update):** did the cache hold the latest value at
  question time? Separates extraction failures from retrieval failures.

**Statistics.** The design is paired (same questions in every arm): McNemar or a
paired bootstrap. At n = 211 one sample per arm cannot separate differences much below
~5 points, so run 3 samples per arm for the cheap models.

## 10. Budget

**Hard cap: $20** (the OpenRouter key's limit; the $150 first planned is withdrawn).

Measured in M0 (§14), arm A on LongMemEval_S, per question:

| Item | Measured |
|---|---|
| Answering, `deepseek/deepseek-v4.1-flash` | $0.0020 (47k input tokens, 74% cache hits; 1.5k output; 6 requests, 11 tool calls) |
| Answering, `qwen/qwen3.7-flash` | $0.0009 (47k input, 70% cache hits; 1.9k output; 6 requests, 6 tool calls) |
| Judging, `openai/gpt-4o-2024-08-06` | $0.0007 |

So a full 211-question run of a cheap arm costs about **$0.35–0.55 with judging**;
the judge is a third to a half of it. Two lines are still *estimates*:

- **A strong-model arm** (Sonnet 5.5) with the same token profile is ~$0.05/question
  with caching, ~$0.11 without: $10–23 for 211 questions. It runs on Anthropic
  models through OpenRouter BYOK (§6), so it is billed to the Anthropic account and
  **does not count against the $20 cap** (bar any BYOK fee, still to check). Thinking
  tokens may push it higher; the probe run measures that.
- **Belief extraction** (arms B and C) reads every haystack once: ~25M input tokens
  for the LongMemEval main set, ~$1 on Qwen 3.7 Flash, ~$3 on Haiku 5.5.

Development iterates on the oracle split and on 20-question samples, which cost cents.

## 11. Milestones

- **M0 (2–3 days): harness.** *Done 2026-12-07; results in §14.* Workspace and the
  two member packages, with the quality gates extended to them; loader, L1 projection,
  tools (including `recall`), pinned judge; arm A on 20 questions with a cheap model.
  Measure real token use and revise §10.
- **M1 (3–5 days): schema spike.** On BEAM (§15): extraction over a few
  conversations, knowledge update, contradiction resolution and temporal reasoning.
  Hand-check extraction on 30 sessions. BEAM loader, judge and probe done 2026-12-07.
- **M2: baseline calibration, before any claims.** The article's trajectories and
  grades are on HuggingFace (`clavia-labs/agent-memory-benchmarks`). Run arm A with
  the model they published on ~50 questions. If this baseline is several points
  weaker, a win for B means nothing.
- **M3: full runs.** Commit §3 and the analysis script first. Arms A/B/C on the cheap
  models, then the strong reference, then A-sub once arm A has picked the cheap model.
- **M4: write-up.** Results, the blog post, and the recordings published as a
  HuggingFace dataset, with a single replay command in anagrapheus-bench that fetches
  them and reproduces every number offline for $0.
- **M5 (optional):** BEAM-10M, or BEAM's other abilities (BEAM is the main benchmark
  since 2026-12-07, §15; LongMemEval_S is the calibration set).

## 12. Risks

- **Schema rigidity** (§7).
- **A weak baseline,** guarded by M2.
- **Judge noise,** guarded by hand-grading and a fixed, reported judge.
- **Model ids drifting on OpenRouter.** Pin exact ids.
- **The article's numbers** come from a vendor, on its own model choices, and several
  comparison systems are self-reported. Its benchmark repo has no licence: use the
  datasets from their original authors and treat its outputs as reference only.

## 13. References

- The Bitter Lesson for Agent Memory: https://hatchery.build/blog/the-bitter-lesson-for-agent-memory
- LongMemEval: https://github.com/xiaowu0162/LongMemEval ([arXiv 2410.10813](https://arxiv.org/abs/2410.10813))
- BEAM: https://github.com/mohammadtavakoli78/BEAM ([arXiv 2510.27246](https://arxiv.org/abs/2510.27246))
- Article benchmark outputs: https://github.com/clavia-labs/agent-memory-benchmarks
- Letta, sleep-time compute: [arXiv 2504.13171](https://arxiv.org/abs/2504.13171)
- Chroma Context-1 (retrieval as a sub-agent), the motivation for A-sub

## 14. M0 results (2026-12-07)

Arm A, 20 questions (10 knowledge-update, 10 temporal-reasoning, seed `m0`, 2 of them
abstention), judged by gpt-4o with the official prompts.

| Model | Correct | Answer cost | Trajectory recall | Replay |
|---|---|---|---|---|
| `deepseek/deepseek-v4.1-flash` | 19/20 | $0.040 | 19/19 | 20/20 identical, offline, no key |
| `qwen/qwen3.7-flash` | 19/20 | $0.018 | 19/19 | 20/20 identical, offline, no key |

Both models missed the same question, an abstention case (`031748ae_abs`), where each
answered from a nearby role instead of saying the asked-about role was never mentioned.

**Ceiling.** Two cheap models at 95% on the main set leaves almost no headroom: even
if the whole remaining 5% were won back, at n = 211 that is about the smallest
difference the design can detect (§9). The article reports 94.6% for raw logs on
LongMemEval_S, which agrees. **LongMemEval_S cannot test H1, H2 or H4.** It stays useful
as a replication and calibration set (arm A on all 211 questions costs well under $1).
The main experiment needs a harder benchmark; see the open decision below.

**Found and fixed while running:**

- **Session ids leaked the evidence.** LongMemEval names evidence sessions `answer_…`
  and filler `sharegpt_…` / `ultrachat_…`, and the agent could see ids (and list them
  with `sql`). The first run's agent read `answer_` sessions in 16 of 20 questions, in
  every case after search had found them, and never filtered on the prefix, but the
  run was discarded. Ingest now logs sessions as `s001`, `s002`… in date order.
- **A cut-short answer was graded.** An agent that hit its 30-request limit returned an
  empty answer, which the judge accepted as a correct refusal on an abstention
  question. An answer cut short is now wrong and not sent to the judge.
- **Repeated sessions** (5 of 211 haystacks) and **fatal provider errors** (401/402/403
  now stop the run instead of being retried).

**The main benchmark** (decided 2026-12-07: BEAM; see §15). The options were:

- **BEAM** (recommended to try next). Harder: the article reports raw logs at 53–67% on
  BEAM-10M. Its knowledge update and contradiction resolution abilities are exactly
  what an L0 cache is for. Twenty questions share each conversation, so belief
  extraction is paid once per conversation rather than per question: BEAM-1M is 35
  conversations, about 35M tokens to extract (*estimate*: $1–4). Needs a BEAM loader and
  its rubric judge.
- **LongMemEval_M.** Same questions, ~500 sessions per haystack. Harder retrieval, but
  extraction is per question and ~10× arm B's cost on S, which the $20 cap rules out.

## 15. BEAM, the main benchmark

Decided 2026-12-07, after M0 put LongMemEval_S at ceiling (§14). LongMemEval_S stays as
the calibration set.

**The data.** BEAM (Tavakoli et al., [arXiv 2510.27246](https://arxiv.org/abs/2510.27246);
HF `Mohammadta/BEAM`, data CC BY-SA 4.0, code MIT). The 1M tier, measured:

- 35 conversations, each ~1.1M tokens (~160M characters in all), in 10 dated batches of
  ~150–220 messages. Each batch has one time anchor; batches are in date order.
- 700 probing questions: 20 per conversation, 2 for each of 10 abilities. Each has a
  rubric and, except abstention, the ids of the messages it rests on (`source_chat_ids`).
  The labels are imperfect: some list only half the evidence (a knowledge-update question
  whose `updated_info` is empty), so evidence recall is a floor, not a measure.
- About 2% of user messages carry a generation marker, `->-> 2,3` (sometimes with a note,
  `->-> 2,(N/A, but …)`), indexing the generator's plan. Ingest strips them.
- Licence: share-alike. Publishing the recordings (M4) means CC BY-SA 4.0 for them too.

**Main set: knowledge update, contradiction resolution, temporal reasoning,** 70 each,
210 questions. That is the same size as the LongMemEval set, and these are the abilities
H1 and H2 are about. Contradiction resolution is new: BEAM plants "I have never done X"
against "I did X", with nothing to say which replaced which, and the right answer names
the contradiction and asks. That is the case a belief cache has to tell apart from an
update.

**Grading, as BEAM grades.** For each rubric item, `gpt-4.1-mini` at temperature 0
scores 0, 0.5 or 1 with BEAM's `unified_llm_judge_base_prompt` (copied verbatim), and
the question's score is the mean. Reports give the mean score and the share with full
marks. Event ordering's extra Kendall-tau metric is not reproduced. Statistics on the
score use a paired bootstrap; McNemar on full marks as a check.

**How it runs.**

- `prepare --benchmark beam` builds each conversation's log once, indexed, under
  `bench-data/beam-1m/conversations/`. A question opens its conversation read-only.
  Message ids map to log `seq` numbers at prepare time.
- **A question's log holds pins only,** for both benchmarks now. The haystack is rebuilt
  (LongMemEval) or reopened (BEAM), identically, live or replayed. M0's logs, which also
  hold their haystacks, still replay: 40/40 identical after the change.
- Questions are asked undated, as BEAM asks them. The answer instructions for BEAM drop
  "today's date" and add one line: when statements conflict and nothing shows one
  replaced the other, say so and ask which is right. The same for every arm, so arm
  differences stay fair; this does mean scores are not directly comparable with BEAM's
  published baselines, which got no instructions.

**Belief extraction gets cheaper per question.** Arms B and C extract once per
conversation and share the cache across its 20 questions (6 in the main set). ~40M
tokens for the tier: ~$1.20 on Qwen 3.7 Flash, ~$4 on Haiku 5.5 (*estimates*, before
prompt overhead). Extract only the 35 conversations once, whatever the arm count.

**Probe (2026-12-07).** Arm A, `deepseek/deepseek-v4.1-flash`, 12 questions (4 per
type, seed `m1`), BEAM's judge:

| Type | n | Full marks | Mean score |
|---|---|---|---|
| contradiction resolution | 4 | 2 | 0.69 |
| knowledge update | 4 | 4 | 1.00 |
| temporal reasoning | 4 | 1 | 0.50 |
| all | 12 | 7 | 0.73 |

- **Headroom, unlike LongMemEval_S** (95%). Trajectory recall was 12/12, so the losses are
  in reasoning and grading, not in finding the evidence.
- **Cost: $0.0049 to answer + $0.0016 to judge per question** (130k input tokens, 81%
  cached; 9 requests, 15 tool calls). A cheap arm on the 210-question main set is
  **~$1.40**. The strong arm (Sonnet 5.5, BYOK) at that token profile: ~$0.10/question
  cached, ~$20 for the main set.
- Replayed 12/12 identical, offline, with no key. Pins-only logs are ~140 KB a question.

**The judge is the noisiest part.** Reading the five answers short of full marks:

- Temporal-reasoning rubrics pair "should state: 8 days" with "should state: from
  February 12 till February 20". `gpt-4.1-mini` gave 0 on the second item to answers
  that gave both dates and the right count, apparently wanting the phrasing (2 of 4).
- A contradiction-resolution answer that said the two statements "directly contradict
  each other" and asked which was right scored 0.25. The judge, which sees only the
  response, read its markdown summary as merely restating the statements.
- One temporal question's reference may be wrong: the user rescheduled the first event
  (Feb 12 → Feb 14), the model used the update (6 days), and the reference did not
  (8 days). BEAM's labels do not always follow its own knowledge updates.

So hand-grading (§6) matters more here than on LongMemEval, and a second judge is worth
having: the official one stays primary, for comparability; a stronger one re-grades the
same answers to measure agreement. All arms share the judge, so its bias cancels in arm
comparisons more than its noise does.

**Regrade (built 2026-12-07).** `anagrapheus-bench regrade <run> --judge <model>` grades
a run's stored answers again, paying for the judge only, into `<run>/regrades/<judge>/`
with its own pin logs (`--replay` replays it offline) and an `agreement.md`: mean score
by type for both judges, full-marks agreement, item-level exact agreement with Cohen's
kappa, and every question they differ on. A Claude judge gets no `temperature` (Sonnet
5.5 and Opus 5.5 refuse a non-default one) and an output cap of at least 4096; other
judges keep the benchmark's settings.

The probe's 12 answers, regraded by `anthropic/claude-sonnet-5.5` (BYOK):

| Type | gpt-4.1-mini | Sonnet 5.5 |
|---|---|---|
| contradiction resolution | 0.69 | 0.78 |
| knowledge update | 1.00 | 0.63 |
| temporal reasoning | 0.50 | 0.75 |
| all | 0.73 | 0.72 |

- **The means agree; the grades do not.** Rubric items: 17/28 exact agreement, kappa
  0.19. Full marks: 6/12 agree.
- The disagreements run one way per type. Sonnet accepts the dates in any wording
  (temporal) and a plainly stated contradiction (contradiction resolution), where
  `gpt-4.1-mini` wanted the rubric's phrasing. On knowledge update it is stricter: it
  grades the answer given, where `gpt-4.1-mini` gave full marks to an answer of 7 km
  because "6 km" appeared in it as an earlier figure.
- Reading them, Sonnet's grades are the more defensible. The c31 case is also another
  label that may be stale (the answer cites a later 7 km statement).
- Cost: $0.013 a question (no cache hits; one ~1.6k-token prompt per rubric item), so a
  Sonnet regrade of a 210-question arm is ~$2.80, on the Anthropic account.

**Consequence for M3:** report both judges for every arm, with BEAM's own judge as the
headline number for comparability, and treat an arm difference as real only if it holds
under both. With kappa this low, per-question grades from one judge are not evidence on
their own. Hand-grading (§6) settles which judge to trust where they part.

## 16. M1 log: the belief schema spike on BEAM

Started 2026-12-07. Results are written here as each step finishes.

### Step 1: where the facts are (measured)

Across BEAM-1M's 35 conversations:

| | Messages | Characters | Share |
|---|---|---|---|
| user | 37,315 | 7.75M | 5% |
| assistant | 37,315 | 152.0M | 95% |

- **The evidence is in user messages:** 745 of the 747 evidence messages behind the main
  set (knowledge update 250/250, contradiction resolution 272/272, temporal reasoning
  223/225). The assistant's 95% is generated help (code, plans, explanations).
- **So extraction reads user messages only:** ~55k tokens per conversation, ~2M for the
  tier, about **$0.20 on Haiku 5.5**, ~20× below §15's estimate. Arms B and C can afford
  a stronger extractor than planned.
- **A caution for the comparison:** arm A's agent could find the same thing with `sql`
  (`WHERE role = 'user'`). If arm B wins, part of the win could be "only user text",
  which a one-line filter in arm A would also buy. Worth an arm-A variant whose search
  covers user messages only, as a control.

### Step 2: the schema, from what the questions ask (design)

Reading the main-set questions of two conversations (c01, c05) against their evidence:

- **Knowledge update and temporal reasoning ask for an attribute of a thing.** "The TTL
  of my Redis cache for recent translations" (15 → 20 minutes), "the deadline of my
  language detection module", "the start date of Sprint 2". Dates are attributes too,
  so §7's separate `occurred(event) → date` folds into `attr`.
- **Contradiction resolution asks whether the user did something:** "I've completed the
  translation microservice" against "I have never completed it". A past action cannot
  be undone, so a later "never" does not *replace* an earlier "I did"; the two conflict.
  An attribute's later value does replace an earlier one. That difference is the
  schema's job, so it gets its own predicate.
- `prefers` is not in the main set; left out of the spike.

So, two predicates (namespace `memory`), both functional, in one scope (`user`: what
the user has said):

| Predicate | Arguments (entities) | Value | Reading the chain |
|---|---|---|---|
| `attr/2` | subject, attribute | the value as stated | the latest is current; earlier ones are history |
| `did/1` | activity | yes or no | a yes and a no on one activity is a contradiction |

- **A value cites its source:** `{"value": …, "seq": n, "update": bool}`, where `seq` is
  the user message it came from (its session gives the date), and `update` says the user
  marked it as a change ("extended the TTL to 20 minutes", "moved the deadline"). The
  revision chain keeps every statement, so a restated value shows as corroboration.
- **Subjects, attributes and activities are identity entities,** established through
  the extractor's pin ledger so a replayed extraction mints the same ids. The extractor
  sees the names already in use and reuses them; merging near-duplicates through
  `plan_rekeys` is a later step, once there are real duplicates to look at.
- **Beliefs are caused by turns.** Each `BeliefRevised` carries the `TurnObserved` it
  came from as its `causation_id`. The extraction is appended to a copy of the
  conversation's log, so one log holds the conversation, the extractor's pins, the
  entities and the beliefs, and arm B folds beliefs from it at question time.
- **The extractor reads user messages only** (step 1), a session at a time in chunks,
  with the session date, so relative dates ("next Friday") resolve to absolute ones.
  The extractor is `anthropic/claude-haiku-5.5` (BYOK), fixed across arms.

**How the spike is judged:** extract three conversations, then (a) for each of their
18 main-set questions, does L0 hold what the answer needs: the current value
(knowledge update), both dates (temporal), both conflicting claims on one key
(contradiction)? (b) Sample 30 beliefs and check each against its cited message.

### Step 3: the extractor and the fold (built, tested offline)

- `anagrapheus_memory.beliefs`: the two predicates, the extractor's instructions and
  output models (`AttrFact`, `DidFact`), `Extractor` and `read_beliefs`. The extractor
  chunks user messages by session (about 12k characters a call, each message cut to
  3k), shows the model the names already in use with each subject's attributes, and
  refuses a fact that cites a message outside its chunk or has an empty name. Names
  are matched case- and space-insensitively before a new entity is established.
- `read_beliefs` folds the log through `BeliefFold` into a fresh doxastica store, with
  the index in a private in-memory database, so a read-only log reads the same. A
  `Belief` is its predicate, its names and its chain of statements; `did` beliefs whose
  chain holds both yes and no are flagged `contradicted`.
- Bench side, `anagrapheus-bench extract --conversations 1,5,20 --extractor …` writes
  `bench-data/beam-1m/beliefs/<extractor>/<id>.db` (a copy of the conversation plus the
  extraction), `<id>.json` (counts, tokens, cost) and `coverage-<id>.md`, the page for
  the hand check: each main-set question, its evidence turns, and every belief read from
  them. `--replay` extracts again from the copy's pins and compares.
- Tests: extraction into events, chains and causation, case-folded names, a chunk
  shown the earlier chunk's names, refused facts; replay from pins mints the same
  entities and folds the same beliefs; the bench command copies without touching the
  conversation log. 766 tests pass.

### Step 4: the first live extraction (2026-12-07)

- **The first attempt failed on every call:** Anthropic's structured output refuses
  `oneOf`, which the facts' tagged union put in the schema (`output_config.format.schema:
  Schema type 'oneOf' is not supported`). The output is now two lists, `attrs` and
  `dids`, merged in message order. A Claude extractor (or any Claude structured output)
  needs a schema without unions.
- **BYOK works.** The rejected requests' error bodies said `is_byok: false`, which
  looked like the Claude key was not in use, but it was. That field describes a
  request refused before any model ran, not how successful calls are billed. The
  OpenRouter dashboard shows BYOK usage for the Anthropic calls (the Sonnet regrade and
  this extraction). OpenRouter adds its fee to BYOK calls; routing everything through
  OpenRouter is kept anyway, for simplicity.

### Step 5: the hand check (measured, 2026-12-07)

**The run.** Haiku 5.5 extracted conversations 1, 5 and 20 with no retries: 44, 43 and
22 calls; 499, 490 and 421 facts (none refused); 231, 292 and 239 beliefs holding 1,410
statements in all; $0.076, $0.077 and $0.057, about 6.5 minutes each (sequential within
a conversation). The whole tier would cost about $2.50 and, three at a time, a little
over an hour.

**(a) Does L0 hold what each of the 18 main-set questions needs?** *Present* means the
values are somewhere in L0. *Read off* means one belief's chain, read by the schema's
rule (latest is current; a yes and a no on one `did` is a contradiction), gives BEAM's
answer.

| Question | Present | Read off | What happened |
|---|---|---|---|
| c01 KU-0 deadline | yes | yes | 03-15 → 03-18 (update); a stray 03-10 from another goal in between |
| c01 KU-1 TTL | yes | yes | 15 → 20 minutes, flagged as an update |
| c05 KU-0 log rotation | yes | yes | 12 hours; the earlier "daily" never became a fact |
| c05 KU-1 ping | yes | yes | 120 → 95 ms (not flagged, still latest) |
| c20 KU-0 repair cost | yes | yes | 8,000 → 7,500 TRY (update) |
| c20 KU-1 tour time | yes | no | 04-12 → 04-13 (update), then a different walk (05-03) on the same key |
| c01 TR-0 API vs review | yes | yes | both dates, under the user's own names |
| c01 TR-1 store vs fine-tune | yes | no* | the user later moved the store to 04-05; BEAM's answer keeps 04-10 |
| c05 TR-0 sprint starts | yes | yes | 03-04 and 03-20 |
| c05 TR-1 sprint end vs review | no | no | the mid-sprint review date is only in the assistant's plan |
| c20 TR-0 report vs lawyer | yes | no | the lawyer key also holds the June closing and a September review |
| c20 TR-1 inspection vs lawyer | yes | no | same, and a second inspection (05-05) on the inspection key |
| c01 CR-0 franc | no | no | "trying to implement… 93% accuracy" was not read as done; only "never" is |
| c01 CR-1 translation service | yes | yes | yes then no on one key, flagged contradicted |
| c05 CR-0 matchmaking | yes | no | "never developed any" and "implemented Elo pairing" on two keys |
| c05 CR-1 movement sync | yes | no | "never fixed" and "fixed the SyncManager desync" on two keys |
| c20 CR-0 met Samantha | yes | yes | no then yes on one key, flagged contradicted |
| c20 CR-1 inspection report | yes | no | "never reviewed" and "delivered 04-18": BEAM's contradiction is an inference |

Present 16/18. Read off 9/18 (knowledge update 5/6, temporal 2/6, contradiction 2/6).
*A stale label, not a miss (§15's label noise): L0 holds both values.

**(b) Precision, 30 statements sampled at random (seed `m1-precision`) and checked
against their cited messages:** 27 right in value and name; one misattributed (a
"95% accuracy by March 10" target stored as the module's deadline); two right in value
but badly named ("daily walks" for weekly walks; an attribute folded into a subject's
name). Restatements are common (React 18.2 is stated 25 times), so chains carry
corroboration as well as history.

**What it says about the schema.**

1. **Events recur, so a functional key on an event type conflates occurrences.**
   "Meeting with lawyer Ayşe" is several meetings; "latest is current" then answers
   with the wrong one. This is the main defect, and it costs most temporal questions.
   Fix: the extractor names an event by its occurrence (its purpose or what it is part
   of: "contract review with lawyer Ayşe", "closing with lawyer Ayşe"), and only a
   value for the *same* occurrence revises it.
2. **Contradictions arrive at different granularities.** "I've never developed any
   matchmaking algorithm" against "I implemented Elo pairing" lands on two keys, so no
   chain shows the conflict. Making the extractor also file the general claim is
   brittle. Better: arm B's tools let the answerer search `did` beliefs by text, so the
   two meet at question time. An answerer reading chains sees both.
3. **The update flag works on explicit cues** ("extended", "rescheduled", "adjusted")
   and is absent otherwise (120 → 95 ms). Recency, not the flag, has to decide
   "current"; the flag is a hint for the answerer.
4. **User-only extraction loses facts the assistant proposed and the user accepted**
   (1 of 18 here). Accepted for now: assistant text is four times the volume.

**Next:** fix 1 in the extractor's instructions, re-extract the same three
conversations (about $0.21), and check whether the read-off rate rises without the
precision falling.

### Step 6: occurrence-specific names (v2 instructions)

**What changed.** The extractor's instructions are now versioned
(`anagrapheus_memory.beliefs.INSTRUCTIONS`), because they are part of every pin key: an
extraction replays only with the version it was made with. Extractions live in
`beliefs/<extractor>/<version>/`; step 5's are under `v1/`. v2 differs from v1 in
three ways:

- **Events are named by occurrence.** A paragraph says meetings, appointments, tours,
  reviews, inspections and the like recur. Each occurrence gets its own subject, named
  by its purpose, who it is with, or what it is part of. A reschedule is a new value
  for the same subject; another occurrence gets a new one even when an existing name
  looks close. This is fix 1.
- **Two naming rules from the precision check:** never put an attribute in a subject's
  name, and attach a value to what it belongs to (a target's date is not the project's
  deadline).
- **New examples.** v1's examples (a cache TTL, a module deadline) were taken from
  conversation 1's own questions, which flatters conversation 1. v2's examples are not
  from BEAM. That confounds the v1-to-v2 comparison on conversation 1 slightly, against
  v2.

**A bug the v1 replay found.** The extractor committed its pin ledger right after each
chunk's model call, but minted that chunk's new entities after it, so their pins were
committed only with the next chunk. The last chunk's new-entity pins were never
committed, and replaying v1 stops there (`PinMiss` on an entity key after 292 hits).
The commit now comes after minting. The offline test now mints a new entity in the
last chunk and fails on the old ordering. v1's beliefs are as extracted, but its logs
cannot be strictly replayed.

**The v2 run (measured, 2026-12-07).** Same three conversations, no retries: 518, 427
and 472 facts; 246, 259 and 279 beliefs (784 in all, from v1's 762); $0.080, $0.076 and
$0.059. It replays offline: 3 of 3 extractions give the same beliefs from their pins.

| | v1 | v2 |
|---|---|---|
| Present (the answer's values are in L0) | 16/18 | 14/18 |
| Read off one belief | 9/18 | 7/18 |
| … knowledge update | 5/6 | 4/6 |
| … temporal | 2/6 | 3/6 |
| … contradiction | 2/6 | 0/6 |
| Precision, 30 statements (same seed) | 27/30 | 29/30 |

Question by question, what moved:

- **Gained, c20 TR-0:** "contract review meeting with lawyer Ayşe Yılmaz" now holds only
  the contract review (04-05 → 04-20). The closing and the September review went to
  their own subjects. Occurrence naming works when the user's words name a different
  purpose.
- **Gained, c05 KU-0 (already read off):** "daily" became a fact, so the chain shows the
  change, daily → every 12 hours.
- **Still conflated, c20 KU-1 and TR-1:** the April "neighborhood tour with Samantha" and
  a May 3 "neighborhood walk" share one subject, as do the April home inspection and the
  "final home inspection" on May 5. When the user's words for two occurrences are nearly
  the same, the extractor still merges them.
- **Lost, c01 KU-1:** the subject became plain "Redis cache", whose TTL chain now holds
  four different caches (translations 15 → 20 minutes, session metadata 5 minutes,
  session tokens 1 hour, permissions 30 minutes). Things recur as well as events. v1's
  hit here came from its example, which was this very cache.
- **Lost, c01 CR-1:** v2 names activities closer to the user's words, so "implement the
  translation microservice" (yes) and "complete the translation microservice supporting
  12 languages with 98% accuracy" (no) are two keys, and the contradiction v1 caught on
  one key is gone.
- **Lost, c05 CR-0, CR-1 and c20 CR-0:** the "yes" sides v1 had (Elo pairing implemented,
  the desync bug fixed, "Samantha visited") are not facts in v2 at all. Conversation 5
  gave 63 fewer facts.

**What it says.**

1. **One run per version cannot separate the instructions from sampling noise.** Some of
   the losses (c05's missing "yes" facts) have no plausible cause in the edit, and the
   18 questions are too few to tune against without overfitting them.
2. **Extraction-time naming is a weak lever on key identity.** It fixes a case when the
   text names a distinct purpose and fails when it does not, and pushing names toward
   specificity splits `did` keys, which breaks contradictions. Whatever the rule, some
   keys will conflate and some will split.
3. **So "read off one belief" is the wrong bar for arm B.** The answerer should see each
   chain with every statement's date and cited message, so a conflated key is visible
   (four TTLs, each quoted with its cache) instead of silently resolved by "latest is
   current". A split key needs search across beliefs (`did` by text), which arm B
   needs anyway for contradictions. The real test is BEAM's score with those tools,
   not this proxy.

**Decided 2026-12-07: stop tuning the extractor.** v2 is frozen for its precision, its
examples that are not from BEAM, and its full replay. Arm B's tools show chains with
quoted sources and search beliefs by text.

**Against overfitting generally:** conversations 1, 5 and 20 are the development set.
Their questions have been read closely and the extractor was adjusted on them, so they
are used for building and debugging arms only. Headline results (M3) are reported on
the other 32 conversations, which nobody looks at question by question until the
hypotheses (§3) and the analysis script are committed. Results on the development set
are reported apart and labelled as such. Any later change to an extractor, prompt or
tool made after looking at held-out results is logged here, with the result before
and after.

### Step 7: arm B's tools (built, tested offline)

- **`anagrapheus_memory.belief_tools.BeliefTools`**, two tools over the beliefs folded
  from an extraction:
  - `search_beliefs(query)`: FTS5 over each belief's names and values. A hit lists
    every value the belief has held, oldest first; consecutive restatements collapse
    into one entry with a count and a first and last session date. It also gives the
    seqs of the messages, and for `did`, whether it is contradicted. There is no
    "current value": a mixed belief shows all its values.
  - `read_belief(id)`: each statement with its session id and date and a quote of
    about 320 characters from its message, centred on the value or the names.
  Both add the seqs they show to the run's `seen` set, so trajectory recall counts
  evidence met through beliefs.
- **Arm B** gets both belief tools plus all of arm A's log tools (`search`,
  `read_session`, `sql`). Its instructions are BEAM's, with an added paragraph: start
  with `search_beliefs`; they are a shortcut, not the record; check sources with
  `read_belief`; search the conversations when the beliefs do not settle the question.
  Arms A and A-sub's instructions are unchanged, so their earlier runs still replay (M0
  20/20 and the BEAM probe 12/12 replayed identically after this change).
- **The haystack** for arm B is the conversation's extraction
  (`beliefs/<extractor>/<version>/<id>.db`), copied to a temporary file for each
  question. An event store opens its file read-write and the extraction is shared
  between questions, so the copy keeps it untouched (a test checks the bytes).
  `sql` still reads only `memory_*` tables, so the agent cannot see the extractor's
  events or pins.
- **Run config:** `--arm B` takes `--extractor` (default Haiku 5.5) and
  `--instructions` (default the latest, v2). `--conversations 1,5,20` restricts any
  BEAM run to some conversations: the development set now, the held-out 32 later.
  Arm B on LongMemEval is refused: there is no extraction.
- **Cost accounting:** a question's cost does not include the extraction, which is
  paid once per conversation (about $0.07, so about $0.012 per main-set question). The
  M3 report has to add it to arm B's cost per question.
- 771 tests pass, including arm B record and replay offline over an extraction.

### Step 8: arms A and B on the development set (measured, 2026-12-07)

The 18 main-set questions of conversations 1, 5 and 20, answered by DeepSeek V4.1 Flash
(seed `m1`), graded by BEAM's judge (gpt-4.1-mini) and regraded by Sonnet 5.5.
`bench-runs/dev-{a,b}-deepseek-flash`.

| | Arm A | Arm B |
|---|---|---|
| Mean score, gpt-4.1-mini | 0.917 | 0.819 |
| Mean score, Sonnet 5.5 | 0.771 | 0.806 |
| Full marks, gpt-4.1-mini | 16/18 | 13/18 |
| Answer cost per question (excl. extraction) | $0.0054 | $0.0050 |
| Answerer input tokens per question | 140k | 110k |
| Log searches / sessions read per question | 10.6 / 5.2 | 6.6 / 3.1 |
| Belief searches / belief reads per question | | 2.3 / 1.8 |
| Trajectory recall | 18/18 | 18/18 |

Grading cost $0.029 per run with gpt-4.1-mini and $0.23 per run with Sonnet.

**The two judges rank the arms in opposite orders,** so 18 questions say nothing about
A against B. Agreement between the judges is poor on both runs: they agree on full
marks for 10/18 (A) and 8/18 (B), with item-level kappa 0.09 and 0.14. Of the seven
questions where gpt-4.1-mini's scores for A and B differ, the answers themselves
differ on two:

- **c05 KU-0, B wrong:** B read the belief chain "daily → every 12 hours" and decided
  the 12-hour rotation was a plan never confirmed, answering "daily". A hedged between
  the two and got full marks for it.
- **c20 KU-0, B right:** B gave 7,500 TRY from the chain "8,000 → 7,500"; A answered
  8,000.

The other five differences are the judge. gpt-4.1-mini gave B zero on c05 KU-1 for
"not mentioning 95ms" when 95ms is B's answer. It gave zero to B's "Which is correct?"
on c01 CR-1, and it twice docked an answer that gave both dates and the gap but not
the phrase "from X till Y".

**How B used its tools:** every question began with `search_beliefs`, as instructed.
B then checked sources and still searched the log, but less than A. That is where its
20% fewer input tokens come from, and it was not cheaper once extraction is counted
(about $0.012 per main-set question).

**What it means for M3:**

1. **Judge noise is larger than the effect we are looking for.** At n = 18 the judges
   disagree on the ranking; even at n = 192 (the held-out main set) a few points of
   difference between arms would be within what the judges disagree about. Before M3,
   the grading protocol needs deciding: which judge is primary, whether both are
   reported, and whether disagreements are hand-graded (on held-out questions, after
   the runs, blind to the arm).
2. **The paired design helps.** Both arms answer the same questions, so the analysis
   compares per question (§9), which cancels question difficulty but not judge noise.
3. **Nothing here is evidence for or against H1.** These are development questions.
   They showed the tools work and are used as intended, and that B's failure mode is
   over-scepticism about values the user did not mark as changes.

### Step 9: does the answers' formatting fool the judge? (measured, 2026-12-07)

BEAM's template inlines the answer into a bullet (`- RESPONSE TO EVALUATE:
<llm_response>`), followed by the prompt's own `## EVALUATION RUBRIC` heading. Our
answers are multi-paragraph markdown with headings and bullets, so after the first line
an answer looks like part of the prompt. Two of gpt-4.1-mini's wrong verdicts described
an answer by its first line alone. Test: gpt-4.1-mini regraded the 36 dev answers, with
the template unchanged, under three conditions (a diagnostic script in the scratchpad,
not pinned; about $0.10).

| Per question, gpt-4.1-mini | A | B | Items changed vs recorded (of 84) |
|---|---|---|---|
| Recorded | 0.917 | 0.819 | |
| Repeat, answer unchanged | 0.917 | 0.847 | 1 |
| Flat: the answer as one paragraph | 0.917 | 0.972 | 4 |
| Answer first: last paragraph moved to the top | 0.833 | 0.931 | 9 |

- **The judge is consistent, not random:** re-grading unchanged answers flips 1 item
  in 84. Its wrong verdicts are repeatable misreadings.
- **Formatting is part of it.** Flattening fixes B's "95ms" and "Which is correct?"
  zeros and leaves A untouched. B's mean goes from 0.82 to 0.97, above A.
- **Flattening also exposes the judge's leniency (§15).** B's wrong Winston answer
  ("daily"; "every 12 hours" mentioned as unconfirmed) gets full marks once flat,
  because the right figure appears.
- **Where things sit in the answer moves verdicts both ways:** answer-first changes 9
  items, mostly "from X till Y" items that A loses.
- Sonnet already ranked B slightly above A (step 8). Read flat, gpt-4.1-mini now agrees
  in direction.

**What follows.** Part of A against B on the dev set was layout, not content. A grade
should not depend on markdown structure, and the fix belongs at grading time, applied
to every arm alike: collapse whitespace in the answer before inlining it. That changes
no words, only line breaks and indentation, and it would be logged as a deviation from
BEAM's protocol. Judge leniency, which credits a figure mentioned in passing, is a
separate problem that flattening does not fix.

### Step 10: flat judge input, built and regraded (measured, 2026-12-07)

**Built.** `--judge-input flat|verbatim` on `run` and `regrade`, default `flat` for
anything new. `RunConfig` and `RegradeConfig` record it. A config from before the
setting loads as `verbatim`, so every earlier run and regrade replays unchanged (M0
20/20, BEAM probe 12/12, the dev runs 18/18 each, the probe's Sonnet regrade 12/12).
Flat regrades go to `regrades/<judge>-flat/`. The stored response is always the answer
as written; only what the judge is shown changes. Logged as a deviation from BEAM's
grading protocol: whitespace collapsed, no word changed. 775 tests pass.

**The dev runs regraded flat** (gpt-4.1-mini $0.024 per run, Sonnet $0.235):

| Mean score (full marks) | Arm A | Arm B |
|---|---|---|
| gpt-4.1-mini, verbatim (recorded) | 0.917 (16) | 0.819 (13) |
| gpt-4.1-mini, flat | 0.917 (16) | 0.972 (17) |
| Sonnet 5.5, verbatim | 0.771 (10) | 0.806 (9) |
| Sonnet 5.5, flat | 0.806 (9) | 0.847 (10) |

The flat gpt-4.1-mini scores equal the diagnostic's (step 9) exactly. Both judges now
rank B a little above A. At n = 18 that is still no evidence either way.

**The judges still disagree item by item** (flat: full marks agree on 9/18 for each
arm, kappa 0.10 and -0.03). Each judge has its own systematic fault, and neither is
random:

- **gpt-4.1-mini is lenient:** it credits a figure mentioned anywhere. B's wrong
  Winston answer ("daily", with 12 hours mentioned as unconfirmed) gets full marks;
  Sonnet gives it 0.
- **Sonnet misreads one contradiction item:** "LLM response should mention: which
  statement is correct?" The reference answers *ask* the user which is correct; Sonnet
  reads the item as requiring the answer to *pick* one. That accounts for 10 of its 12
  deductions on contradiction questions. BEAM's template gives the judge only the
  rubric item and the answer, not the question or the reference answer, so an
  ambiguous item cannot be read in context.

**For the M3 grading protocol, the options now stand as:**
1. Report both judges, flat, and hand-grade where they disagree, blind to the arm.
   On the dev set that is about half the questions.
2. Additionally give each judge the question and the reference answer (a second
   deviation). That would likely fix Sonnet's misreading, and perhaps some of
   gpt-4.1-mini's leniency. It needs its own check on the dev set (about $0.50).
3. Keep BEAM's protocol as the comparable number and treat everything else as
   secondary.

### Step 11: showing the judge the question and reference answer (measured, 2026-12-07)

**Built.** `--judge-input context`: flat, plus two lines added to the inputs section of
BEAM's template, `- QUESTION:` and `- REFERENCE ANSWER (context for reading the
criterion; score the criterion only):`. Nothing else in the template changes; a test
checks that those are the only added lines. BEAM's template already tells the judge to
score 0 a response that "does not address the QUESTION" without ever showing the
question, so this also fills a gap. For LongMemEval, whose judge already sees both,
`context` is `flat`. Regrades go to `regrades/<judge>-context/`. 777 tests pass;
everything recorded before still replays.

**The dev runs regraded with context** ($0.024 per run with gpt-4.1-mini, $0.25 with
Sonnet):

| | Flat A | Flat B | Context A | Context B |
|---|---|---|---|---|
| gpt-4.1-mini mean | 0.917 | 0.972 | 0.889 | 1.000 |
| Sonnet 5.5 mean | 0.806 | 0.847 | 0.812 | 0.868 |
| Judges give the same score | 9/18 | 9/18 | 11/18 | 12/18 |
| Judges agree on full marks | 9/18 | 9/18 | 12/18 | 12/18 |
| Rubric items scored the same | 74% | 76% | 79% | 83% |

Kappa stays near 0 (0.19 and 0.00) because almost every item scores 1, which makes
kappa unstable; the raw agreement is the better measure here.

**Context fixed Sonnet's misreading.** It now reads "which statement is correct?" as
asking the user. Contradiction answers that asked get full marks, and one that picked
a side gets 0. gpt-4.1-mini's leniency survived the reference answer: it still gives
B's wrong Winston answer full marks, and still docks "2 days, April 18 → April 20"
for lacking "from X till Y".

Hand-checking the six remaining disagreements with something substantive at stake:
Sonnet is right on four (the side-picking contradiction, the wrong Winston answer, an
answer that led with another cache's TTL, the "from X till Y" item). Two are
debatable, and in both Sonnet docks hedging, which the template says not to penalise;
one of those is the stale-label question (§15), where hedging is arguably the best
answer.

Both judges rank B above A on the dev set under every input. Still n = 18.

**M3 grading protocol (proposed, then adopted 2026-12-07; see below):**

- **Primary: Sonnet 5.5 with `context` input.** It is the better reader once it sees
  the question. Its known bias is penalising hedges, and since the arms are scored the
  same way, that bias hits whichever arm hedges more, so it is reported.
- **Secondary: gpt-4.1-mini, `verbatim`:** BEAM's own protocol, the number comparable
  with published BEAM results, reported beside the primary with its known faults
  (layout, leniency, phrase-literal dates).
- **Hand-check a blind sample** of the questions where the two disagree on full marks:
  about a third of questions on the dev set. Score each as which judge was right, to
  put an error bar on the primary.
- **Cost:** Sonnet with context is about $0.014 per question, so about $2.70 per
  192-question held-out run, about $14 for five arms (Claude credit via BYOK).

**Decided 2026-12-07: the protocol above is how M3 is graded.** Fixed before any
held-out answer is seen. In the code:

- `anagrapheus-bench run --benchmark beam` now defaults to `beam.PRIMARY_JUDGE`
  (Sonnet 5.5) with `--judge-input context` (`beam.PRIMARY_JUDGE_INPUT`). LongMemEval
  runs keep the official judge with `flat` input. A test pins both defaults.
- The secondary grade is a regrade of each run:
  `anagrapheus-bench regrade <run> --judge openrouter:openai/gpt-4.1-mini --judge-input verbatim`.
- The dev runs keep the config they were recorded with (gpt-4.1-mini, verbatim) and
  still replay offline (18/18). Resuming them needs their judge given explicitly.
- Still to fix before M3, with the hypotheses and analysis script: how the hand-check
  sample is drawn (size, seed, blinding: which judge scored what hidden from the
  checker) and how its result is reported.


### Step 12: held-out extraction (measured, 2026-12-07)

All 32 held-out conversations (every one but 1, 5 and 20) extracted with the frozen
v2 instructions and Haiku 5.5, three at a time, in about an hour. The new
`extract --no-coverage` flag wrote no coverage pages and printed no coverage figure,
so nothing about how well the extraction covers the held-out questions has been seen.
Only aggregate counts were read:

| | total | mean per conversation | range |
|---|---|---|---|
| user messages | 34,380 | 1,074 | 778–1,504 |
| chunks | 732 | 22.9 | 12–43 |
| facts | 11,691 | 365 | 166–506 |
| facts dropped (bad seq) | 0 | 0 | 0 |
| beliefs | 7,337 | 229 | 85–322 |
| cost | $1.65 | $0.052 | $0.033–$0.077 |

No call failed or was retried. The dev conversations' v2 extractions cost $0.059–$0.080
each with 427–518 facts, so the held-out ones are a little sparser and cheaper, within
the same range. All 32 replay offline from their pins to the same beliefs
(`extract --replay`: 32/32).

Arm B's per-question cost in M3 should add the extraction spread over the
conversation's questions: about $0.052 / 6 ≈ $0.009 per main-set question.

## 17. M3 pre-registration (registered 2026-12-07)

**Status: registered 2026-12-07, before any M3 run** (first committed in `ed96b6e`).
Any later change to this section or to `M3` in `analysis.py` is logged here with its
date and reason, and reported as a deviation. It
replaces §3's hypotheses for the main benchmark: §3 was written for LongMemEval_S,
which M0 put at ceiling (§14). The analysis is code, `anagrapheus_bench/analysis.py`,
committed with this section; `anagrapheus-bench analyze` runs it and nothing else is
reported as a test of a hypothesis. Anything else is labelled exploratory.

### Data

- **BEAM-1M main set, held-out conversations only:** every conversation but 1, 5 and
  20 (the development set, §16 step 6), 3 types × 2 questions × 32 conversations =
  **192 questions**. Each run answers all of them; a run with a question missing is
  not analysed.
- **No exclusions.** An answer cut short scores 0 and stays in. Questions whose
  reference answer looks stale (§15) stay in: the error is the same for every arm.
  Hand-checking can report such questions but does not remove them.
- **One sample per arm.** The harness has no repeated-sample support (§8 item 3), and
  on the dev set the judges disagree far more than one answerer's draws differ.

### Runs

Each run is named in advance; the analysis checks every config (benchmark, arm,
model, held-out conversations, main types, primary judge with `context` input, and for
B and C the extractor and `v2` instructions).

| Label | Directory | Arm | Answerer | Needed for |
|---|---|---|---|---|
| A-cheap | `bench-runs/m3-a-deepseek-flash` | A | DeepSeek V4.1 Flash | H1, H2, H4 |
| B-cheap | `bench-runs/m3-b-deepseek-flash` | B | DeepSeek V4.1 Flash | H1, H2 |
| C-cheap | `bench-runs/m3-c-deepseek-flash` | C | DeepSeek V4.1 Flash | H4 |
| A-strong | `bench-runs/m3-a-sonnet` | A | Sonnet 5.5 | H2, H3, H5 |
| B-strong | `bench-runs/m3-b-sonnet` | B | Sonnet 5.5 | H3 |
| Asub-strong | `bench-runs/m3-asub-sonnet-deepseek` | A-sub | Sonnet 5.5, DeepSeek retriever | H5 |

DeepSeek V4.1 Flash is the cheap model (§14: it tied Qwen on LongMemEval and every dev
run used it). Arm C is not built yet; it gets built and tried on the dev set before
its held-out run. A hypothesis whose runs are missing is reported as "not run".

### Outcomes

- **Primary:** a question's score (the mean of its rubric items) from the primary
  judge, Sonnet 5.5 shown the question and reference answer (§16 step 11). It is the
  score each run records.
- **Secondary:** the same score from BEAM's judge and protocol (gpt-4.1-mini,
  `verbatim`), a regrade of every run, for comparison with published BEAM numbers.
- **Cost per question:** what answering cost (answerer, and retriever for A-sub), plus
  for B and C the conversation's extraction cost divided by its 6 main-set questions.
  The same with the extraction divided by all 20 of BEAM's questions is reported
  beside it, since a deployment would share it across every question. Judging is
  excluded: it is the same for every arm.

### Hypotheses

Each is one contrast between runs, a mean over questions of a weighted sum of their
scores. Accuracy decides the verdict; the cost claim is reported beside it as met or
not met.

- **H1. The cache helps a cheap model.** B-cheap − A-cheap > 0, all three types.
  Cost: B-cheap no dearer than A-cheap. (§3's H1 named knowledge update alone; with 64
  questions per type that test has little power, and the dev set showed B changing
  answers on knowledge update and contradiction resolution alike. Per-type
  differences are reported, as secondary.)
- **H2. The cache closes at least half the gap to a strong model.**
  B-cheap − (A-cheap + A-strong) / 2 > 0: the cheap model with the cache scores above
  the midpoint between the cheap and strong models on raw logs. Cost: B-cheap at most
  a tenth of A-strong. If A-strong does not score above A-cheap, there is no gap and
  H2 is reported as untestable.
- **H3. The cache adds nothing to a strong model.** B-strong − A-strong within
  ±0.05 (equivalence).
- **H4. Cache only loses on temporal reasoning.** A-cheap − C-cheap > 0 on temporal
  reasoning questions only (64).
- **H5. A cheap retriever serves a strong answerer.** Asub-strong − A-strong > −0.05
  (non-inferiority). Cost: Asub-strong at most half of A-strong. Where Asub-strong
  loses, output recall against trajectory recall (§9) is reported, as secondary.

### Statistics

- **Unit and pairing.** Every run answers the same questions, so each contrast is
  computed per question and averaged. The six questions of a conversation share its
  conversation (and, for B and C, its extraction), so they are not independent.
- **Paired cluster bootstrap over conversations:** 10,000 resamples of the 32
  conversations with replacement, seed `m3`. Each resample's statistic is the mean of
  the contrast over the questions of the conversations drawn.
- **Five hypotheses, Bonferroni:** each is decided at one-sided α = 0.01, using the
  1st and 99th percentiles of the bootstrap distribution (L and U).
  - Superiority (H1, H2, H4): **supported** if L > 0 and the secondary judge's point
    estimate is also above 0; **contradicted** if U < 0; otherwise **inconclusive**.
  - Non-inferiority (H5, margin 0.05): **supported** if L > −0.05 and the secondary
    estimate is above −0.05; **contradicted** if U < −0.05; otherwise
    **inconclusive**.
  - Equivalence (H3, margin 0.05): **supported** if −0.05 < L and U < 0.05;
    **contradicted** if L > 0.05 or U < −0.05; otherwise **inconclusive**.
- **Reported for every hypothesis whatever its verdict:** the point estimate, the 95%
  and 98% intervals, the secondary judge's estimate and interval, and the cost claim.
- **Also reported, as secondary:** per run, mean score and full marks by type for both
  judges, cost, tokens, tool calls, trajectory recall, cut-short answers, and the two
  judges' agreement (full marks, and item-level kappa); McNemar on full marks for each
  contrast between two runs.

- **Power** (*estimate*, from the dev runs: per-question SD of the B − A contrast 0.24
  under the primary judge). With 192 questions in 32 clusters of 6, the smallest
  difference detected with 80% power at one-sided α = 0.01 is about **0.055** if the
  questions of a conversation were independent, **0.07–0.08** at an intra-conversation
  correlation of 0.1–0.2. The dev estimate of B − A was +0.056, so H1 may well come
  out inconclusive; that is a reportable result, not a reason to add questions after
  seeing it.

### Hand check

To put an error bar on the primary judge, after all runs and regrades are done:

- **Frame:** every (run, question) pair from the runs above where the two judges
  disagree on full marks.
- **Draw:** 40 pairs at random, seed `m3-handcheck` (all of them if there are fewer).
- **Blind:** `handcheck draw` writes a sheet with, per item, the question, the
  reference answer, the rubric and the answer, labelled `H01`… in random order, with
  no run, arm, model or judge score; the key goes in a separate file. The grader
  scores every rubric item 0, 0.5 or 1 before the key is opened. Arm B's answers often
  name the beliefs they used, so blinding to the arm is imperfect; blinding to the
  judges is complete.
- **Reported:** for each judge, how often its full-marks call matches the hand grade,
  and item-level exact agreement with the hand grades, with a 95% interval. The hand
  grades do not replace any score in the hypothesis tests.

### Budget (*estimate*, from the dev runs)

| | OpenRouter credit | Claude credit (BYOK) |
|---|---|---|
| A-cheap, B-cheap, C-cheap answers | ~$3 | |
| Asub-strong's DeepSeek retriever | ~$1 | |
| A-strong, B-strong answers (~$0.10 a question) | | ~$38 |
| Asub-strong's answerer | | ~$10–15 |
| Primary judge, 6 runs (~$2.70 each) | | ~$16 |
| Secondary judge, 6 runs | ~$2 | |
| **Total** | **~$6** | **~$65–70** |

Extraction is already paid (§16 step 12). B-strong is the most expensive run and
serves only H3; dropping it saves about $22 of Claude credit.

### The code (written 2026-12-07)

- `anagrapheus_bench/analysis.py`: `M3` is this section as data (the runs, their
  required configs, the five contrasts, α, bootstrap size and seeds); `analyze` loads
  and checks the runs and writes the report; `draw_handcheck` and `score_handcheck`
  are the hand check. A run's grades come from its results if it was graded by the
  judge asked for, otherwise from its regrade by that judge.
- Commands: `anagrapheus-bench analyze [--write <file>]`,
  `anagrapheus-bench handcheck draw|score bench-runs/m3-handcheck`. `--dev` runs either
  over the development runs, as a check of the code.
- **Refuses rather than guesses:** a run whose config differs from the design (model,
  arm, conversations, types, extractor) or that is missing an answer or a primary
  grade stops the analysis. A run not started yet is reported "not run".
- Tested on synthetic runs (a clear win is supported, a secondary judge that
  disagrees holds a win back, a loss is contradicted, mismatched and unfinished runs
  are refused, the hand-check sheet leaks no run, model or judge) and on the dev runs,
  where it reproduces §16's numbers: Sonnet+context 0.812 (A) / 0.868 (B),
  gpt-4.1-mini verbatim 0.917 / 0.819; H1 on the dev set +0.056, 95% interval
  [−0.021, +0.188], inconclusive; the cost claim not met ($0.0169 vs $0.0054). A
  dev hand-check draw found 14 of 36 answers in the frame.
- Arm C is in the design but not in the harness: `Arm` gains `"C"` when it is built.


### Deviations

- **2026-12-07, code fix, no change to the design.** `analyze` required a secondary
  grade for every question, but a regrade never sends an answer cut short to the
  judge (it scores 0 by rule). With one cut-short answer in each of A-cheap and
  B-cheap, the first analysis dropped the secondary judge altogether. `load_run` now
  scores an answer cut short 0 for both judges, as this section already says, and a
  test covers it. Found after the primary results of the first analysis were seen;
  the primary numbers and the H1 verdict are unchanged by the fix.

### Results: A-cheap and B-cheap (2026-12-07)

`bench-runs/m3-{a,b}-deepseek-flash`, both configs checked against `M3` before the runs
went far; `bench-runs/m3-analysis.md` holds the full report.

| | A-cheap | B-cheap |
|---|---|---|
| Mean score, primary (Sonnet 5.5, context) | 0.710 | 0.677 |
| Full marks, primary | 109/192 | 106/192 |
| Mean score, secondary (gpt-4.1-mini, verbatim) | 0.743 | 0.710 |
| Cost per question (B: extraction over 6 / over 20) | $0.0066 | $0.0154 / $0.0094 |
| Answerer input tokens per question | 176k | 179k |
| Trajectory recall | 185/192 | 189/192 |
| Cut short | 1 | 1 |
| Judges agree on full marks / item kappa | 146/192 / 0.54 | 137/192 / 0.43 |

**H1: inconclusive.** B-cheap − A-cheap = **−0.033**, 95% interval [−0.066, +0.001],
decision bounds (L, U) = [−0.072, +0.008]. The secondary judge agrees exactly
(−0.033, [−0.091, +0.027]). Neither supported nor contradicted at the registered level,
but the estimate points the other way: the cache did not help the cheap model, and
probably hurt it slightly. **Cost claim not met:** B costs 2.3× A per question with
extraction split over the main set, 1.4× with it split over all 20 of BEAM's
questions. Unlike on the dev set, B did not save input tokens (179k vs 176k).

**Secondary, by type** (per-type intervals are not corrected for multiplicity):

| Type | B − A | 95% | Full marks, A only / B only |
|---|---|---|---|
| knowledge update | −0.051 | [−0.117, +0.020] | 2 / 4 |
| contradiction resolution | +0.033 | [−0.025, +0.096] | 9 / 3 |
| temporal reasoning | −0.082 | [−0.133, −0.039] | 0 / 7 (McNemar p = 0.016) |

Knowledge update, the type H1 was first written for (§3), is not where B gains. The
loss is concentrated in temporal reasoning, where B never earns full marks that A
misses. Contradiction resolution leans B's way. Why is a question for the hand check
and for reading the trajectories; it is exploratory from here on.

**The judges agree far better here than on the dev set** (kappa 0.43–0.54 against
about 0.1), and they agree on the direction and size of H1.

**Spent:** answers $1.26 (A) + $1.31 (B) of OpenRouter credit; Sonnet grading $2.62 per
run of Claude credit; gpt-4.1-mini regrades $0.30 + $0.31 of OpenRouter credit.

### Exploratory: arm A on all ten abilities (logged 2026-12-07, before the run)

Not part of H1–H5 and not decided by any rule above. Purpose: a number on the scale
every published BEAM result uses (the mean over all ten abilities), to check that arm
A is a credible baseline (M2's question) and to set the H1 result in context.

- `bench-runs/x-a-deepseek-flash-all-types`: arm A, DeepSeek V4.1 Flash, the 32
  held-out conversations, all ten abilities, 640 questions. The 192 main-set answers
  are A-cheap's, copied with their logs (same model, arm, instructions and judge), so
  only the 448 others are new.
- Graded as M3: Sonnet 5.5 with `context` input, regraded by gpt-4.1-mini `verbatim`.
  **The comparable number is gpt-4.1-mini verbatim** (BEAM's protocol); it is reported
  first, beside the published table.
- Known differences from published runs, reported with the number: the
  contradiction-resolution hint in our instructions (§15); event ordering graded by
  its rubric, not BEAM's Kendall tau; 32 of 35 conversations; a different answer
  model and judge from every published row, most of which name neither. `flat` and
  `context` collapse line breaks, which may cost instruction-following answers under
  the primary judge; the verbatim regrade does not.

### Prompt caching for Claude (2026-12-07, before any Sonnet answering run)

**Finding:** no Claude call so far had a single cache hit: 0 cache reads over ~2M input
tokens of Sonnet grading and 5.7M of Haiku extraction. Anthropic caches only up to a
`cache_control` breakpoint, and nothing asked for one. OpenRouter passes the breakpoints
on, and pydantic-ai's `OpenRouterModel` places them (instructions, tool definitions, the
growing conversation) when the `cache` model setting is set.

**Change, applying to new runs only:** `RunConfig.cache`, on for new runs, off for any
config written before it. With it on and an Anthropic answerer, the answerer gets
`cache=True`. Settings are part of a call's pin key, so every earlier run's requests,
and so its replay, are unchanged (A-cheap and B-cheap 192/192, a gpt-4.1-mini regrade
191/191, dev A 18/18). DeepSeek and Qwen cache by themselves, so their settings stay
empty. Judges are not cached: each rubric item is one standalone message, so there is
no prefix block to reuse, and splitting the message would change the registered grading
request.

**Cache writes are now priced.** Anthropic charges 1.25× input for a cache write
(Sonnet 5.5: $2.50 per million against $2). `Price.cache_write` and
`Usage.cache_write_tokens` are recorded; a price snapshot from before them charges
writes as plain input, as before, so earlier costs are unchanged.

**Probe** (`bench-runs/probe-sonnet-cache`: arm A, Sonnet 5.5, dev conversation 1,
the two knowledge-update questions): 50% and 60% of input read from cache, 3 and 4
requests, $0.0146 and $0.0376 a question at list price with writes priced (about 30%
and 43% below the same tokens uncached). Its recorded results predate the write-token
count, so its replay differs in `cache_write_tokens` only.

**For the registered runs:** A-strong, B-strong and Asub-strong's answerer run with
caching, as anyone deploying them would. The cost claims of H2 and H5 compare those
costs. Sonnet used far fewer tokens than DeepSeek on the probe (9k–30k input against
~140k), so the strong arms may cost well under §17's budget (~$0.10 a question); two
questions are too few to revise it.

**Result (2026-12-07).** 640 questions, 11 cut short (information extraction 4,
summarization 3, multi-session reasoning 2, temporal reasoning 1, event ordering 1),
scored 0. Intervals are a cluster bootstrap over the 32 conversations.

| Ability | BEAM's judge (gpt-4.1-mini, verbatim) | Sonnet 5.5, context |
|---|---|---|
| abstention | 0.906 | 0.621 |
| contradiction resolution | 0.863 | 0.779 |
| event ordering (rubric, not Kendall tau) | 0.793 | 0.548 |
| information extraction | 0.888 | 0.808 |
| instruction following | 0.891 | 0.826 |
| knowledge update | 0.766 | 0.676 |
| multi-session reasoning | 0.713 | 0.632 |
| preference following | 0.823 | 0.771 |
| summarization | 0.675 | 0.547 |
| temporal reasoning | 0.600 | 0.676 |
| **mean of the ten** | **0.792** [0.768, 0.816] | **0.688** [0.662, 0.714] |
| mean of nine, without contradiction resolution | 0.784 | 0.678 |

Against the published BEAM-1M numbers (all means over the ten abilities, all but the
paper's self-reported, models and judges differing by row): past.dev 90.65, Graphon
80.7, Hindsight 79.1, Exabase M-1 75.0, the article's raw logs 65.4 / 75.3, Mem0 64.1,
Honcho 63.1; the BEAM paper's best system 0.336.

- **Arm A is a credible baseline** (M2's question). Under BEAM's own judge and protocol,
  DeepSeek V4.1 Flash with FTS5 and SQL over the raw log scores 79.2, among the
  specialised memory systems' self-reported results and above the article's own
  raw-log runs, at $0.010 a question to answer.
- **The contradiction hint does not carry the mean:** without that ability the mean is
  78.4.
- **The judge moves the score as much as the systems differ.** The same answers score
  79.2 under BEAM's judge and 68.8 under Sonnet, a 10-point gap, about the spread
  between Hindsight and Mem0 on the leaderboard. Abstention (0.906 against 0.621) and
  event ordering (0.793 against 0.548) part most. A leaderboard row that does not name
  its judge cannot be placed to within that.
- The 192 main-set answers were regraded afresh by gpt-4.1-mini here; their means
  differ from the M3 regrade by up to 0.008 per ability (the judge is not deterministic
  at temperature 0).

**Cost.** Answers $6.47 (OpenRouter), $0.010 a question. **Sonnet grading $17.47**, far
over the ~$6 estimated: it scores each rubric item in its own call, and summarization
and event ordering average 6–8 items a question ($0.078 and $0.066 a question; $9.24
of the total). This run is what reached the $10 limit on the Anthropic workspace at
about 17:00. OpenRouter then fell back to its own capacity and billed Sonnet to the
OpenRouter key until that key's $20 limit stopped the run at 588/640 (resumed once both
limits were raised). The main-set types the registered runs grade cost $0.006–0.025 a
question, so §17's grading budget for them stands.
