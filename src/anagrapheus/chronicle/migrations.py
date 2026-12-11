"""
The chronicle's own schema, versioned independently of the other components.

Same runner, same database file, its own component row — see
:mod:`anagrapheus.timeline.migrations`.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    import sqlite3

    from anagrapheus.timeline.migrations import Step

__all__ = ["COMPONENT", "LATEST_VERSION", "MIGRATIONS"]

COMPONENT: Final = "chronicle"


def _pins_to_json(conn: sqlite3.Connection) -> None:
    """Rewrite every row's newline-joined pins as a JSON array of the same keys."""
    rows = conn.execute("SELECT section_id, pins FROM chronicle_sections").fetchall()
    for section_id, raw in rows:
        text = str(raw)
        pins: list[str] = text.split("\n") if text else []
        conn.execute(
            "UPDATE chronicle_sections SET pins = ? WHERE section_id = ?",
            (json.dumps(pins), section_id),
        )


MIGRATIONS: Final[tuple[tuple[Step, ...], ...]] = (
    # v1 -- sections, append-only, with the covered range as the load-bearing column.
    (
        """
        CREATE TABLE chronicle_sections (
            section_id  TEXT    PRIMARY KEY,
            from_seq    INTEGER NOT NULL,
            to_seq      INTEGER NOT NULL,
            unit        INTEGER NOT NULL,
            supersedes  TEXT,
            prose       TEXT    NOT NULL,
            pins        TEXT    NOT NULL DEFAULT ''
        ) STRICT
        """,
        # Range lookup is the chronicle's whole read pattern: "what covers seq N", and
        # "what covers everything below the tail".
        "CREATE INDEX ix_chronicle_range ON chronicle_sections (from_seq, to_seq)",
        # Resolving a range to its current head walks the supersession chain backwards,
        # so the reverse direction is the one that needs the index.
        "CREATE INDEX ix_chronicle_supersedes ON chronicle_sections (supersedes)",
    ),
    # v2 -- pins as a JSON array. A pin key's kind is caller text, so no separator
    # character can be joined on safely.
    (_pins_to_json,),
)

LATEST_VERSION: Final = len(MIGRATIONS)
