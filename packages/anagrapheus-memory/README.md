# anagrapheus-memory

Agent memory built as projections over an [anagrapheus](https://github.com/anentropic/anagrapheus)
event log. The log holds every conversation turn verbatim; everything here is derived from it
and can be dropped and rebuilt.

- **Events**: `SessionStarted` and `TurnObserved`, the raw record (L2).
- **`MessageIndex`**: a deterministic fold that keeps a messages table and an FTS5 index in the
  log's own SQLite file (L1).
- **`MessageSearch` and `MemoryTools`**: full-text search, read-only SQL and session reading,
  exposed to a pydantic-ai agent as tools.
- **`Recall`**: a retrieval sub-agent that searches with those tools and hands back a bounded,
  cited bundle of excerpts.

Status: early. Built for the benchmark described in `_design/08-memory-benchmark-plan.md`.
