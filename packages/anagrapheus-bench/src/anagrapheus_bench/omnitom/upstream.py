# ruff: noqa: E501 -- vendored verbatim; the long lines are the authors' prompt text
"""
The authors' own Stage 2 prompt, parsing and scoring, vendored so arm A matches them.

From the OmniToM release, https://github.com/adam-12-0/omnitom-benchmark at commit
a1b9b0778b77148cf81f9cf33c35a62d47ac5f65: ``PROMPT`` and ``OUTRO`` from
``prompts_label.py`` byte for byte (including its typos), the user message
``build_label_messages`` builds, and ``LABEL_VALUE_ALIASES``, ``parse_label_rows`` and
``pair_indexed_rows`` from ``run_replication.py``, ported. A predicted row counts only if
its actor and belief text match a gold row's (case and whitespace aside, a final full
stop dropped from the belief), and its label columns are read by position, as theirs are.

Copyright (c) 2026 Adam Bawatneh, Sagar Sapkota, Amrit Singh Bedi, Santu Karmaker, and
Mubarak Shah. Released under the MIT License:

Permission is hereby granted, free of charge, to any person obtaining a copy of this
software and associated documentation files (the "Software"), to deal in the Software
without restriction, including without limitation the rights to use, copy, modify,
merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit
persons to whom the Software is furnished to do so, subject to the following conditions:
The above copyright notice and this permission notice shall be included in all copies or
substantial portions of the Software. THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY
OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF
MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL
THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY,
WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN
CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from anagrapheus_bench.omnitom.data import Story

__all__ = ["ALIASES", "OUTRO", "PROMPT", "label_messages", "parse_label_rows", "row_key"]

PROMPT: Final = "You are a Theory of Mind expert whose task is to label a table of actor beliefs, given a narrative, by assigning a label from each of the following closed sets—Order (0/1/2/3), Truth-Status (True/False/Unknown), Knowledge-Access (Private/Shared/Public), Representation (Explicit/Implicit), Content Type (Location, Contents/Physical State, Identity/Relation, Epistemic, Desire/Intention, Emotion, Trait/Value, Action/Event), Mental-Source (Narration, Perception, Memory, Testimony, Inference, Imagination, Unknown), and Context (Deceptive, Temporal, Counterfactual, Neutral)—and outputting only a table with columns Actor and Belief, followed by one column for each labeling set.\n\nIn this context, a belief is a minimal proposition expressing what an actor takes to be true about the world or about another actor’s mental state. Label each belief in the provided table by assigning values for the following dimensions, using the narrative as evidence:\n\n1. Determine the Order of the belief, which captures the depth of belief reasoning:\n   - Order 0: Narrator- or world-level facts that anchor the story’s ground truth and are not held by any actor.\n   - Order 1: First-order beliefs (A believes p).\n   - Order 2: Second-order beliefs (A believes B believes p).\n   - Order 3: Higher-order recursive beliefs (A believes B believes C believes p).\n\n2. Determine the Truth-Status of the belief relative to the narrative:\n   - True if the belief is verified or entailed by the narration.\n   - False if the belief is contradicted by the narration.\n   - Unknown if the narrative does not provide sufficient evidence.\n\n3. Determine the Knowledge-Access of the belief by assessing who could realistically know it in the story world:\n   - Private if the belief is held internally without evidence others know it.\n   - Shared if it is mutually known within a subgroup through explicit acknowledgment or obvious mutual awareness.\n   - Public if it is common ground across all actors (announced, jointly witnessed, or mutually known to be mutually known).\n\n4. Determine the Representation of the belief:\n   - Explicit if the belief is directly stated, spoken, or narrated as a mental state.\n   - Implicit if the belief must be inferred from actions, perception, or context.\n\n5. Determine the Content Type by identifying what the proposition is about:\n   - Use Action/Event for happenings; Desire/Intention for plans or goals.\n   - Use Location when the proposition concerns where an entity is or was, even if it involves a container\n   - Use Contents / Physical State only when the belief concerns what a container holds or an object’s condition.\n   - Use Epistemic for beliefs about beliefs, knowledge, attention, or awareness..\n\n6. Determine the Mental-Source of the belief, indicating how it was acquired:\n   - Narration (Order 0 only), Perception, Memory, Testimony, Inference, Imagination, or Unknown.\n\n7. Determine the Context of the belief:\n   - Deceptive if shaped by lying, omission, or misdirection.\n   - Temporal if the belief is outdated or reflects recall of a prior true state.\n     - Temporal + False indicates an outdated false belief.\n     - Temporal + True indicates accurate recall of a past fact.\n   - Counterfactual if the belief occurs in a hypothetical or pretense frame.\n   - Neutral if none apply."
OUTRO: Final = "Now output only the completed table for the provided story."
ALIASES: Final[dict[str, dict[str, str]]] = {
    "truth-status": {"true": "True", "false": "False", "unknown": "Unknown"},
    "knowledge-access": {
        "private": "Private",
        "shared": "Shared",
        "public": "Public",
        "unknown": "Unknown",
    },
    "representation": {"explicit": "Explicit", "implicit": "Implicit"},
    "content_type": {
        "location": "Location",
        "contents/physicalstate": "Contents/Physical State",
        "contentsphysicalstate": "Contents/Physical State",
        "contents / physical state": "Contents/Physical State",
        "physicalstatecontents": "Contents/Physical State",
        "physical state": "Contents/Physical State",
        "identity/relation": "Identity/Relation",
        "identityrelation": "Identity/Relation",
        "relation": "Identity/Relation",
        "identity": "Identity/Relation",
        "epistemic": "Epistemic",
        "desire/intention": "Desire/Intention",
        "desireintention": "Desire/Intention",
        "emotion": "Emotion",
        "trait/value": "Trait/Value",
        "traitvalue": "Trait/Value",
        "action/event": "Action/Event",
        "actionevent": "Action/Event",
        "action": "Action/Event",
        "event": "Action/Event",
    },
    "mental-source": {
        "narration": "Narration",
        "perception": "Perception",
        "memory": "Memory",
        "testimony": "Testimony",
        "inference": "Inference",
        "imagination": "Imagination",
        "unknown": "Unknown",
    },
    "context": {
        "deceptive": "Deceptive",
        "temporal": "Temporal",
        "counterfactual": "Counterfactual",
        "neutral": "Neutral",
    },
}


#: Their label columns, in the order their table puts them.
_COLUMNS: Final = (
    "order",
    "truth-status",
    "knowledge-access",
    "representation",
    "content_type",
    "mental-source",
    "context",
)


def label_messages(story: Story) -> tuple[str, str]:
    """Their system prompt and user message for ``story`` (``build_label_messages``)."""
    table = "\n".join(["Actor | Belief", *(f"{b.actor} | {b.belief}" for b in _rows(story))])
    user = (
        "Given the story narrative and the belief table below, label each belief and output "
        "only the completed pipe-separated labels table.\n\n"
        + "Story Narrative:\n"
        + story.story
        + "\n\n"
        + "Belief table:\n"
        + table
        + "\n\n"
        + OUTRO
    )
    return PROMPT, user


def _rows(story: Story) -> list[_Row]:
    """``actor_belief_rows``: beliefs with an actor and a belief, stripped."""
    return [
        _Row(b.actor.strip(), b.belief.strip())
        for b in story.beliefs
        if b.actor.strip() and b.belief.strip()
    ]


class _Row:
    def __init__(self, actor: str, belief: str) -> None:
        self.actor = actor
        self.belief = belief


def _space(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _key(value: str) -> str:
    return _space(value).lower().strip("\"'")


def _canonical(column: str, value: str) -> str:
    """``canonicalize_label_value``."""
    text = _space(value)
    if not text:
        return ""
    if column == "order":
        match = re.search(r"(\d+)", text)
        return match.group(1) if match else text
    lookup = ALIASES.get(column, {})
    key = re.sub(r"[^a-z0-9/ ]+", "", text.lower()).strip()
    key = re.sub(r"\s+", " ", key)
    if key in lookup:
        return lookup[key]
    squashed = key.replace(" ", "")
    return lookup.get(squashed, text)


def _cells(line: str) -> list[str]:
    cleaned = line.strip()
    cleaned = cleaned.removeprefix("|").removesuffix("|")
    return [cell.strip() for cell in cleaned.split("|")]


def _separator(cells: list[str]) -> bool:
    return bool(cells) and all(
        (not cell) or bool(re.fullmatch(r":?-{3,}:?", cell)) for cell in cells
    )


def row_key(actor: str, belief: str) -> tuple[str, str]:
    """The key a row is paired by: actor and belief, normalized as theirs are."""
    return _key(actor), _key(_space(belief).rstrip("."))


def parse_label_rows(text: str) -> list[tuple[tuple[str, str, int], dict[str, str]]]:
    """
    ``parse_label_rows`` then ``pair_indexed_rows``: each row's pairing key and labels.

    The key is the actor and belief with an occurrence count, so a belief listed twice
    pairs with the gold belief listed twice. Label columns are keyed as theirs are.
    """
    rows = [_cells(line) for line in (text or "").splitlines() if "|" in line]
    rows = [cells for cells in rows if not _separator(cells)]
    parsed: list[tuple[tuple[str, str], dict[str, str]]] = []
    for index, cells in enumerate(rows):
        if index == 0 and len(cells) >= 2 and _key(cells[0]) == "actor":
            continue
        if len(cells) < 9:
            continue
        labels = {column: _canonical(column, cells[2 + i]) for i, column in enumerate(_COLUMNS)}
        parsed.append((row_key(cells[0], cells[1]), labels))
    seen: Counter[tuple[str, str]] = Counter()
    keyed: list[tuple[tuple[str, str, int], dict[str, str]]] = []
    for base, labels in parsed:
        keyed.append(((base[0], base[1], seen[base]), labels))
        seen[base] += 1
    return keyed
