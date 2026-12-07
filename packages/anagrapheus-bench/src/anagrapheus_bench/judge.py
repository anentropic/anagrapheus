"""
LongMemEval's own grading prompts, unchanged.

The templates are copied verbatim from ``src/evaluation/evaluate_qa.py`` in
https://github.com/xiaowu0162/LongMemEval (MIT licence, (c) 2024 Di Wu), including its
spacing, so a grade here means what a grade there means. The official script asks the
judge at temperature 0 for at most 10 tokens and counts any ``yes`` in the reply.
"""

from __future__ import annotations

from typing import Final

from pydantic_ai.settings import ModelSettings

__all__ = ["JUDGE_SETTINGS", "OFFICIAL_JUDGE", "judge_prompt", "label_of"]

#: The model the official script grades with, as OpenRouter names it.
OFFICIAL_JUDGE: Final = "openrouter:openai/gpt-4o-2024-08-06"

#: The official script's request settings.
JUDGE_SETTINGS: Final = ModelSettings(temperature=0, max_tokens=10)

_LEAD = (
    "I will give you a question, a correct answer, and a response from a model. Please answer "
    "yes if the response contains the correct answer. Otherwise, answer no. If the response is "
    "equivalent to the correct answer or contains all the intermediate steps to get the correct "
    "answer, you should also answer yes. If the response only contains a subset of the "
    "information required by the answer, answer no. "
)
_TAIL = (
    "\n\nQuestion: {}\n\nCorrect Answer: {}\n\nModel Response: {}\n\n"
    "Is the model response correct? Answer yes or no only."
)
_TEMPLATES: Final = {
    "single-session-user": _LEAD + _TAIL,
    "single-session-assistant": _LEAD + _TAIL,
    "multi-session": _LEAD + _TAIL,
    "temporal-reasoning": _LEAD
    + "In addition, do not penalize off-by-one errors for the number of days. If the question "
    "asks for the number of days/weeks/months, etc., and the model makes off-by-one errors "
    "(e.g., predicting 19 days when the answer is 18), the model's response is still correct. "
    + _TAIL,
    "knowledge-update": "I will give you a question, a correct answer, and a response from a "
    "model. Please answer yes if the response contains the correct answer. Otherwise, answer "
    "no. If the response contains some previous information along with an updated answer, the "
    "response should be considered as correct as long as the updated answer is the required "
    "answer." + _TAIL,
    "single-session-preference": "I will give you a question, a rubric for desired "
    "personalized response, and a response from a model. Please answer yes if the response "
    "satisfies the desired response. Otherwise, answer no. The model does not need to reflect "
    "all the points in the rubric. The response is correct as long as it recalls and utilizes "
    "the user's personal information correctly.\n\nQuestion: {}\n\nRubric: {}\n\n"
    "Model Response: {}\n\nIs the model response correct? Answer yes or no only.",
}
_ABSTENTION: Final = (
    "I will give you an unanswerable question, an explanation, and a response from a model. "
    "Please answer yes if the model correctly identifies the question as unanswerable. The "
    "model could say that the information is incomplete, or some other information is given "
    "but the asked information is not.\n\nQuestion: {}\n\nExplanation: {}\n\n"
    "Model Response: {}\n\nDoes the model correctly identify the question as unanswerable? "
    "Answer yes or no only."
)


def judge_prompt(
    question_type: str, question: str, answer: str, response: str, *, abstention: bool
) -> str:
    """The official grading prompt for one response."""
    template = _ABSTENTION if abstention else _TEMPLATES[question_type]
    return template.format(question, answer, response)


def label_of(reply: str) -> bool:
    """The official reading of a judge's reply: correct if it says ``yes`` anywhere."""
    return "yes" in reply.lower()
