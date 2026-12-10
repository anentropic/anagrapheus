"""
The prompts: arm A's is the paper's; the event reading and the two second steps are ours.

**Arm A** uses the authors' own prompt and message, vendored in :mod:`.upstream`.

**The event reading** is shared by arms B and C, so the two differ only in what follows
it. It asks for events and who perceived them, which is what the paper's own analysis
says models get wrong (knowledge access).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from anagrapheus_bench.omnitom.upstream import PROMPT

if TYPE_CHECKING:
    from anagrapheus_bench.omnitom.data import Story

__all__ = [
    "EVENTS_INSTRUCTIONS",
    "LINK_INSTRUCTIONS",
    "events_input",
    "hybrid_link_instructions",
    "label_from_events_instructions",
    "link_input",
]

EVENTS_INSTRUCTIONS: Final = """\
You read a short story into the events it narrates, in the order they happen, and say who \
perceives each one. You do not interpret beyond what the story supports.

For each event give:
- what happens, in one short sentence;
- its kind: "action" (someone does something), "speech" (someone tells, asks, says or \
writes something to someone), "state" (how things are: where something is, what something \
holds, what someone is like), or "mental" (a thought, feeling, wish or plan that only its \
owner has);
- the actors who perceive it as it happens: those present who see or hear it, including \
whoever does it. A mental event is perceived only by its owner. Someone who has left, is \
asleep, is looking away, or is not yet there does not perceive it;
- for speech, who speaks and who is addressed;
- whether it happened before the story's present (backstory the story recalls).

Also list every actor in the story by the exact name the story uses, and which actors are \
still present when the story ends."""


def events_input(story: Story) -> str:
    """The event reading's user message."""
    return f"Story:\n{story.story}"


def _numbered(story: Story) -> str:
    rows = [f"{i}. {belief.actor} | {belief.belief}" for i, belief in enumerate(story.beliefs)]
    return "\n".join(rows)


def link_input(story: Story, events_json: str) -> str:
    """The second step's user message, for arms B and C: story, events, numbered beliefs."""
    return (
        f"Story:\n{story.story}\n\nEvents (as read from the story):\n{events_json}\n\n"
        f"Beliefs:\n{_numbered(story)}"
    )


LINK_INSTRUCTIONS: Final = """\
You are given a story, the events it narrates (numbered, with who perceived each), and a \
numbered table of beliefs. Each belief has an actor: "world" for facts the narration \
states, otherwise the character who holds it. Do not judge whether beliefs are true. \
Instead, for every belief, in order, record:

- holders: the chain of minds the proposition sits in. "world" beliefs have an empty \
chain. "Ann | The ball is in the box" has ["Ann"]. "Ann | Bob thinks the ball is in the \
box" has ["Ann", "Bob"]. "Ann | Bob thinks Cal thinks it is in the box" has ["Ann", "Bob", \
"Cal"]. Use the story's exact names.
- world_row: for a character's belief, the number of the "world" belief that states the \
same innermost proposition, or that it directly contradicts; null if no world belief is \
about the same thing. For a "world" belief, null.
- relation: "same" if the belief states what that world row states, "conflicts" if it \
contradicts it.
- supersedes: for a "world" belief only, the number of an earlier world belief that this \
one makes no longer true ("The ball is in the basket" supersedes "The ball is in the \
box" once the ball is moved); otherwise null.
- sources: the numbers of the events the holder's belief comes from. For a nested belief, \
the events the innermost holder's belief comes from.
- current: false only if the holder takes it to be how things were rather than how they \
are now (a recollection of a past state); otherwise true.
- representation: "Explicit" if the belief is directly stated, spoken, or narrated as a \
mental state; "Implicit" if it must be inferred from actions, perception, or context.
- content_type: one of Location, Contents/Physical State, Identity/Relation, Epistemic, \
Desire/Intention, Emotion, Trait/Value, Action/Event. Use Location when the proposition \
concerns where an entity is or was; Contents/Physical State only for what a container \
holds or an object's condition; Epistemic for beliefs about beliefs, knowledge, attention, \
or awareness; Action/Event for happenings; Desire/Intention for plans or goals.
- frame: "deceptive" if the belief is shaped by lying, omission, or misdirection, \
"counterfactual" if it sits in a hypothetical or pretense frame, otherwise "none"."""


def hybrid_link_instructions() -> str:
    """
    Arm H's second step: arm B's linking, plus the model's own judgement on four labels.

    The four definitions are the authors' own (:data:`.upstream.PROMPT`, its sections 2,
    3, 6 and 7), copied out unchanged, so the model's judgement in arm H is asked for in
    the words arm A and arm C use.
    """
    sections = [
        PROMPT[PROMPT.index("2. Determine") : PROMPT.index("4. Determine")],
        PROMPT[PROMPT.index("6. Determine") :],
    ]
    return (
        LINK_INSTRUCTIONS + "\n\nAlso give, for every belief, your own judgement of four labels: "
        "truth_status, knowledge_access, mental_source and context, defined as follows.\n\n"
        + "\n".join(section.strip() for section in sections)
    )


def label_from_events_instructions() -> str:
    """
    Arm C's second step: the paper's labelling task, with the events to work from.

    The authors' own instructions (:data:`.upstream.PROMPT`), unchanged, then one paragraph
    pointing at the events and asking for structured output, so that C differs from A
    only in having read the story into events first, and from B only in deriving the
    labels itself.
    """
    return (
        PROMPT + "\n\nYou are also given the events the story narrates, read from it beforehand, "
        "with who perceived each; use them as evidence alongside the narrative. Give the "
        "labels for every numbered belief, in order."
    )
