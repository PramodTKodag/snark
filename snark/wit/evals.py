"""Humor-quality eval cases and a rule checker.

The checker is deterministic, so it is unit-tested in CI with fixed sample
outputs. The ``run_evals`` management command feeds it real generations to
measure how well the current prompts and model hold up against these rules.
"""

import re
from dataclasses import dataclass

# Stock "absurd metric" phrases the model reaches for regardless of the subject.
STOCK_FILLER = ("cosmic", "galactic", "pizza compatibility", "moon")

_SENTENCE_END = re.compile(r"[.!?]+(?:\s|$)")


@dataclass(frozen=True)
class EvalCase:
    persona: str
    user_input: str
    # Regex the response must start with (a persona's required format).
    must_start_with: str | None = None
    max_sentences: int | None = None
    # At least one of these must appear in the response, proving it is about
    # the subject rather than generic filler. Matched case-insensitively.
    must_mention: tuple[str, ...] = ()
    # Phrases that signal filler. A phrase is allowed when the user's own input
    # contains it, since then it is the subject, not filler.
    banned: tuple[str, ...] = ()


GOLDEN_CASES: tuple[EvalCase, ...] = (
    EvalCase(
        persona="roast",
        user_input="Dave",
        max_sentences=2,
        must_mention=("dave",),
        banned=("old school", "classic"),
    ),
    EvalCase(
        persona="rate-anything",
        user_input="pineapple on pizza",
        must_start_with=r"RATING: \d+(\.\d+)?/10",
        max_sentences=3,
        must_mention=("pineapple", "pizza"),
        banned=STOCK_FILLER,
    ),
    EvalCase(
        persona="rate-anything",
        user_input="my startup idea: Uber for dogs",
        must_start_with=r"RATING: \d+(\.\d+)?/10",
        max_sentences=3,
        must_mention=("dog", "paw", "tail", "pup", "uber", "ride", "startup"),
        banned=STOCK_FILLER,
    ),
    EvalCase(
        persona="worth-it",
        user_input="rewriting the app in Rust",
        must_start_with=r"VERDICT: (YES|NO)",
        max_sentences=3,
        must_mention=("rust", "rewrite", "rewriting"),
        banned=STOCK_FILLER,
    ),
    EvalCase(
        persona="worth-it",
        user_input="learning the ukulele",
        must_start_with=r"VERDICT: (YES|NO)",
        max_sentences=3,
        must_mention=("ukulele",),
        banned=STOCK_FILLER,
    ),
    EvalCase(
        persona="hot-take",
        user_input="tabs vs spaces",
        max_sentences=1,
        must_mention=("tab", "space"),
    ),
    EvalCase(
        persona="commit-message",
        user_input="fixed a typo in the README after three failed CI runs",
        must_start_with=r"(feat|fix|docs|chore|refactor|test)(\(.+\))?: ",
        max_sentences=1,
        must_mention=("typo", "readme", "ci"),
    ),
)


def _count_sentences(text: str) -> int:
    return len([part for part in _SENTENCE_END.split(text) if part.strip()])


def check_response(case: EvalCase, text: str) -> list[str]:
    """Return the rule violations for one response (empty list means pass)."""
    text = text.strip()
    if not text:
        return ["response is empty"]

    failures = []
    lowered = text.lower()
    input_lowered = case.user_input.lower()

    if case.must_start_with and not re.match(case.must_start_with, text):
        failures.append(f"does not start with {case.must_start_with!r}")

    if case.max_sentences is not None:
        count = _count_sentences(text)
        if count > case.max_sentences:
            failures.append(f"{count} sentences, max is {case.max_sentences}")

    if case.must_mention and not any(
        word.lower() in lowered for word in case.must_mention
    ):
        failures.append(f"does not mention any of {list(case.must_mention)}")

    for phrase in case.banned:
        if phrase in lowered and phrase not in input_lowered:
            failures.append(f"contains filler {phrase!r}")

    return failures
