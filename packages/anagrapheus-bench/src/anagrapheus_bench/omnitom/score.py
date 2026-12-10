"""
Stage 2 scoring, as the paper scores it (section 5 and table 3).

Accuracy per dimension within each story, then the mean over stories (story-macro). The
overall score is each story's mean over the seven dimensions, averaged over stories.
"""

from __future__ import annotations

from statistics import mean
from typing import TYPE_CHECKING

from pydantic import BaseModel

from anagrapheus_bench.omnitom.data import DIMENSIONS

if TYPE_CHECKING:
    from collections.abc import Sequence

    from anagrapheus_bench.omnitom.data import Labels, Story

__all__ = ["StoryScore", "score_story", "summarize"]


class StoryScore(BaseModel, frozen=True):
    """One story's accuracy on each dimension, and their mean."""

    by_dimension: dict[str, float]
    overall: float
    unlabelled: int


def score_story(story: Story, predicted: Sequence[Labels | None]) -> StoryScore:
    """Exact-match accuracy per dimension; a belief left unlabelled is wrong on every one."""
    if len(predicted) != len(story.beliefs):
        raise ValueError(
            f"story {story.story_id}: {len(predicted)} labels, {len(story.beliefs)} beliefs"
        )
    by_dimension: dict[str, float] = {}
    for dimension in DIMENSIONS:
        hits = [
            guess is not None and guess.get(dimension) == gold.labels.get(dimension)
            for guess, gold in zip(predicted, story.beliefs, strict=True)
        ]
        by_dimension[dimension] = sum(hits) / len(hits)
    return StoryScore(
        by_dimension=by_dimension,
        overall=mean(by_dimension.values()),
        unlabelled=sum(guess is None for guess in predicted),
    )


def summarize(scores: Sequence[StoryScore]) -> dict[str, float]:
    """Story-macro means, in percent, per dimension and overall."""
    if not scores:
        return {}
    table = {
        dimension: 100 * mean(score.by_dimension[dimension] for score in scores)
        for dimension in DIMENSIONS
    }
    table["overall"] = 100 * mean(score.overall for score in scores)
    return table
