"""The OmniToM release: one JSONL file of stories, their gold beliefs and labels."""

from __future__ import annotations

import hashlib
import json
import urllib.request
from collections import defaultdict
from typing import TYPE_CHECKING, Final, Literal

from pydantic import BaseModel

if TYPE_CHECKING:
    from pathlib import Path

__all__ = [
    "DIMENSIONS",
    "SOURCE_URL",
    "VALUES",
    "GoldBelief",
    "Labels",
    "Story",
    "download",
    "load",
    "split",
]

#: The release, pinned to the revision this package was written against.
SOURCE_URL: Final = (
    "https://huggingface.co/datasets/omnitom/omnitom-benchmark-review/resolve/"
    "dcd556c082a12bdfebd03dbd9e08c9d1879e3780/benchmark_story_belief_labels.jsonl"
)
_FILE: Final = "omnitom.jsonl"

type Dimension = Literal[
    "order",
    "truth_status",
    "knowledge_access",
    "representation",
    "content_type",
    "mental_source",
    "context",
]

#: The seven label dimensions, in the release's order.
DIMENSIONS: Final[tuple[Dimension, ...]] = (
    "order",
    "truth_status",
    "knowledge_access",
    "representation",
    "content_type",
    "mental_source",
    "context",
)

#: Each dimension's closed set, as the paper's prompt names it (appendix D.3).
VALUES: Final[dict[Dimension, tuple[str, ...]]] = {
    "order": ("0", "1", "2", "3"),
    "truth_status": ("True", "False", "Unknown"),
    "knowledge_access": ("Private", "Shared", "Public"),
    "representation": ("Explicit", "Implicit"),
    "content_type": (
        "Location",
        "Contents/Physical State",
        "Identity/Relation",
        "Epistemic",
        "Desire/Intention",
        "Emotion",
        "Trait/Value",
        "Action/Event",
    ),
    "mental_source": (
        "Narration",
        "Perception",
        "Memory",
        "Testimony",
        "Inference",
        "Imagination",
        "Unknown",
    ),
    "context": ("Deceptive", "Temporal", "Counterfactual", "Neutral"),
}


class Labels(BaseModel, frozen=True):
    """One belief's seven labels."""

    order: str
    truth_status: str
    knowledge_access: str
    representation: str
    content_type: str
    mental_source: str
    context: str

    def get(self, dimension: Dimension) -> str:
        """The label on ``dimension``."""
        return str(getattr(self, dimension))


class GoldBelief(BaseModel, frozen=True):
    """A belief proposition, its holder (``world`` for narrated facts) and its labels."""

    actor: str
    belief: str
    labels: Labels


class Story(BaseModel, frozen=True):
    """One benchmark item."""

    story_id: int
    story_category: str
    story: str
    beliefs: list[GoldBelief]


def download(data: Path) -> Path:
    """Fetch the release into ``data`` unless it is there; its path."""
    data.mkdir(parents=True, exist_ok=True)
    path = data / _FILE
    if not path.exists():
        with urllib.request.urlopen(SOURCE_URL, timeout=120) as response:  # noqa: S310
            path.write_bytes(response.read())
    return path


def load(path: Path) -> list[Story]:
    """Every story in the release, in file order."""
    with path.open() as lines:
        return [Story.model_validate(json.loads(line)) for line in lines if line.strip()]


def split(
    stories: list[Story], *, dev_per_category: int, seed: str
) -> tuple[list[Story], list[Story]]:
    """
    A development set and a held-out test set, stratified by story category.

    Within each category, stories are ordered by a hash of the seed and the story id, and
    the first ``dev_per_category`` go to development, so the split is fixed by the seed
    and changes by no more than the stories added or removed.
    """
    by_category: dict[str, list[Story]] = defaultdict(list)
    for story in stories:
        by_category[story.story_category].append(story)
    dev: list[Story] = []
    test: list[Story] = []
    for category in sorted(by_category):
        ranked = sorted(by_category[category], key=lambda s: _rank(seed, s.story_id))
        dev.extend(ranked[:dev_per_category])
        test.extend(ranked[dev_per_category:])
    return sorted(dev, key=_story_id), sorted(test, key=_story_id)


def _story_id(story: Story) -> int:
    return story.story_id


def _rank(seed: str, story_id: int) -> str:
    return hashlib.sha256(f"{seed}:{story_id}".encode()).hexdigest()
