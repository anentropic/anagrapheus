"""
The prompts: arm A's is the paper's; the event reading and the two second steps are ours.

**Arm A** is the paper's Stage 2 zero-shot Level 3 prompt (appendix D.3), word for word
with the PDF's line breaks joined and its page number dropped. The paper does not
publish how the narrative and the table are put after it, so :func:`stage2_input` is
our choice, logged as a deviation: the narrative, then the table in the release's own
pipe format, one row per belief in the release's order.

**The event reading** is shared by arms B and C, so the two differ only in what follows
it. It asks for events and who perceived them, which is what the paper's own analysis
says models get wrong (knowledge access).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from anagrapheus_bench.omnitom.data import Story

__all__ = [
    "EVENTS_INSTRUCTIONS",
    "LINK_INSTRUCTIONS",
    "STAGE2_L3",
    "events_input",
    "label_from_events_instructions",
    "link_input",
    "stage2_input",
]

STAGE2_L3: Final = (
    "You are a Theory of Mind expert whose task is to label a table of actor beliefs, given a "
    "narrative, by assigning a label from each of the following closed sets—Order (0/1/2/3), "
    "Truth-Status (True/False/Unknown), Knowledge-Access (Private/Shared/Public), "
    "Representation (Explicit/Implicit), Content Type (Location, Contents/Physical State, "
    "Identity/Relation, Epistemic, Desire/Intention, Emotion, Trait/Value, Action/Event), "
    "Mental-Source (Narration, Perception, Memory, Testimony, Inference, Imagination, "
    "Unknown), and Context (Deceptive, Temporal, Counterfactual, Neutral)—and outputting only "
    "a table with columns Actor and Belief, followed by one column for each labeling set. In "
    "this context, a belief is a minimal proposition expressing what an actor takes to be "
    "true about the world or about another actor’s mental state. Label each belief in the "
    "provided table by assigning values for the following dimensions, using the narrative as "
    "evidence:\n"
    "1. Determine the Order of the belief, which captures the depth of belief reasoning:\n"
    "- Order 0: Narrator- or world-level facts that anchor the story’s ground truth and are "
    "not held by any actor.\n"
    "- Order 1: First-order beliefs (A believes p).\n"
    "- Order 2: Second-order beliefs (A believes B believes p).\n"
    "- Order 3: Higher-order recursive beliefs (A believes B believes C believes p).\n"
    "2. Determine the Truth-Status of the belief relative to the narrative:\n"
    "- True if the belief is verified or entailed by the narration.\n"
    "- False if the belief is contradicted by the narration.\n"
    "- Unknown if the narrative does not provide sufficient evidence.\n"
    "3. Determine the Knowledge-Access of the belief by assessing who could realistically know "
    "it in the story world:\n"
    "- Private if the belief is held internally without evidence others know it.\n"
    "- Shared if it is mutually known within a subgroup through explicit acknowledgment or "
    "obvious mutual awareness.\n"
    "- Public if it is common ground across all actors (announced, jointly witnessed, or "
    "mutually known to be mutually known).\n"
    "4. Determine the Representation of the belief:\n"
    "- Explicit if the belief is directly stated, spoken, or narrated as a mental state.\n"
    "- Implicit if the belief must be inferred from actions, perception, or context.\n"
    "5. Determine the Content Type by identifying what the proposition is about:\n"
    "- Use Action/Event for happenings; Desire/Intention for plans or goals.\n"
    "- Use Location when the proposition concerns where an entity is or was, even if it "
    "involves a container\n"
    "- Use Contents / Physical State only when the belief concerns what a container holds or "
    "an object’s condition.\n"
    "- Use Epistemic for beliefs about beliefs, knowledge, attention, or awareness.\n"
    "6. Determine the Mental-Source of the belief, indicating how it was acquired:\n"
    "- Narration (Order 0 only), Perception, Memory, Testimony, Inference, Imagination, or "
    "Unknown.\n"
    "7. Determine the Context of the belief:\n"
    "- Deceptive if shaped by lying, omission, or misdirection.\n"
    "- Temporal if the belief is outdated or reflects recall of a prior true state.\n"
    "- Temporal + False indicates an outdated false belief.\n"
    "- Temporal + True indicates accurate recall of a past fact.\n"
    "- Counterfactual if the belief occurs in a hypothetical or pretense frame.\n"
    "- Neutral if none apply."
)


def _table(story: Story) -> str:
    rows = [f"{belief.actor} | {belief.belief}" for belief in story.beliefs]
    return "Actor | Belief\n" + "\n".join(rows)


def stage2_input(story: Story) -> str:
    """Arm A's user message: the narrative and the table to label (our format)."""
    return f"Narrative:\n{story.story}\n\nBelief table:\n{_table(story)}"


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
- topic and value: the question the innermost proposition answers, and its answer, as \
short lowercase phrases, so that beliefs about the same question share a topic and \
beliefs that answer it differently get different values. "The ball is in the box" is \
topic "location of the ball", value "box". "The ball is in the basket" is the same topic, \
value "basket". "Ann likes swings" is topic "whether ann likes swings", value "yes". Reuse \
a topic word for word whenever two beliefs are about the same question.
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


def label_from_events_instructions() -> str:
    """
    Arm C's second step: the paper's labelling task, with the events to work from.

    The paper's own instructions, unchanged, then one paragraph pointing at the events and
    asking for structured output, so that C differs from A only in having read the story
    into events first, and from B only in deriving the labels itself.
    """
    return (
        STAGE2_L3
        + "\n\nYou are also given the events the story narrates, read from it beforehand, "
        "with who perceived each; use them as evidence alongside the narrative. Give the "
        "labels for every numbered belief, in order."
    )
