"""
Final acceptance example for Reed's Flow composition and execution API.

This example represents the expected public API after Issue #4.

Acceptance requirements demonstrated here:

- Domain objects are ordinary Python types; they do not inherit from
  Reed infrastructure types.
- Nodes are ordinary typed Python functions.
- Flow composition is explicit through Flow.add(...).
- Dependencies are inferred from function annotations.
- A single external publication automatically propagates through the
  complete eligible graph.
- Branching and multi-input joins propagate automatically.
- TriggerPolicy controls node firing.
- NodeContext provides per-Session/per-NodeSession memory and last_output.
- on_output observes successfully committed domain outputs.
- Intermediate ArtifactRecords and repository operations are completely
  hidden from ordinary user code.
- Repeated publications propagate again through the graph while
  preserving NodeContext state within the same Session.

No manual retrieval or republication of intermediate artifacts is
allowed in this example.
"""

from dataclasses import dataclass

from reed import Flow, NodeContext, TriggerPolicy
from reed_wait import Waiter


# ============================================================================
# Domain types
# ============================================================================


@dataclass(frozen=True)
class RawText:
    text: str


@dataclass(frozen=True)
class NormalizedText:
    text: str


@dataclass(frozen=True)
class Tokens:
    words: list[str]


@dataclass(frozen=True)
class Statistics:
    word_count: int
    character_count: int


@dataclass(frozen=True)
class ContainsPython:
    value: bool


@dataclass(frozen=True)
class Analysis:
    word_count: int
    character_count: int
    contains_python: bool


@dataclass(frozen=True)
class Report:
    text: str


# ============================================================================
# Node memory
# ============================================================================


@dataclass
class AnalysisMemory:
    analyses_completed: int = 0


# ============================================================================
# Nodes
# ============================================================================


def tokenize(raw: RawText) -> Tokens:
    print("[tokenize]")

    return Tokens(
        words=raw.text.split(),
    )


def normalize(raw: RawText) -> NormalizedText:
    print("[normalize]")

    return NormalizedText(
        text=raw.text.lower(),
    )


def contains_python(normalized: NormalizedText) -> ContainsPython:
    print("[contains_python]")

    return ContainsPython(
        value="python" in normalized.text,
    )


def statistics(tokens: Tokens) -> Statistics:
    print("[statistics]")

    return Statistics(
        word_count=len(tokens.words),
        character_count=sum(len(word) for word in tokens.words),
    )


def merge(
    ctx: NodeContext[AnalysisMemory, Analysis],
    stats: Statistics,
    contains: ContainsPython,
) -> Analysis:
    print("[merge]")

    ctx.memory.analyses_completed += 1

    if ctx.last_output is not None:
        print(
            "[merge] previous analysis:",
            ctx.last_output,
        )

    return Analysis(
        word_count=stats.word_count,
        character_count=stats.character_count,
        contains_python=contains.value,
    )


def build_report(analysis: Analysis) -> Report:
    print("[build_report]")

    return Report(
        text=(
            f"Words: {analysis.word_count}\n"
            f"Characters: {analysis.character_count}\n"
            f"Contains 'Python': {analysis.contains_python}"
        )
    )


def save_report(report: Report) -> None:
    print("[save_report]")
    print(report.text)


# ============================================================================
# Observational callback
# ============================================================================


def show_analysis(analysis: Analysis) -> None:
    print("[analysis committed]")
    print(
        analysis.word_count,
        analysis.character_count,
        analysis.contains_python,
    )


# ============================================================================
# Flow composition
# ============================================================================


flow = Flow()

flow.add(tokenize)
flow.add(normalize)

flow.add(statistics)
flow.add(contains_python)

flow.add(
    merge,
    trigger_policy=TriggerPolicy.ALL_INPUTS_CHANGED,
    on_output=show_analysis,
)

flow.add(build_report)
flow.add(save_report)


# ============================================================================
# Execution
# ============================================================================


if __name__ == "__main__":

    print("=" * 72)
    print("Creating Session")
    print("=" * 72)

    with flow.session() as session:

        session_waiter = Waiter(session)

        print()

        print("=" * 72)
        print("First feed()+push()")
        print("=" * 72)

        session.feed(
            RawText(
                text="Python type annotations make reactive graphs elegant."
            )
        )
        session_waiter.push()

        print()

        print("=" * 72)
        print("Second feed()+push()")
        print("=" * 72)

        session.feed(
            RawText(
                text="Reed should propagate artifacts automatically."
            )
        )
        session_waiter.push()

        # Reed 3: the callbacks, async ones included, are run by the dispatcher
        # of the session before the quiescence that the waiter waits for.

        if session.callback_failures:
            print("Callback failures:", session.callback_failures)
