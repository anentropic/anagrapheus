"""
OmniToM (Bawatneh et al., NeurIPS 2026; arXiv 2605.26322) on anagrapheus: Plan B.

The benchmark scores the belief structure a model builds from a short story: who holds
which belief, and seven labels on each (order, truth status, knowledge access,
representation, content type, mental source, context). Stage 2, which this package runs,
gives the story and its gold belief propositions and asks for the labels, and scores
them by exact match, with no judge.

Three arms, on the same model:

- **A**, the paper's method: its zero-shot Level 3 prompt, one call per story.
- **C**, the matched-effort control: the model first reads the story into events (who
  did what, and who saw or heard it), then labels the beliefs itself from those events.
- **B**, anagrapheus: the same two calls, but the second only *links* each belief to its
  holder, its source events and its claim. The events go on an anagrapheus timeline, the
  beliefs fold into a scope per holder, and the structural labels are read off the store:
  truth status by divergence from the reference scope, knowledge access and mental
  source from who perceived the source events, order from the holder's nesting.

B against C is the claim under test: the same model, the same reading of the story, and
only the derivation of the structural labels differs.
"""
