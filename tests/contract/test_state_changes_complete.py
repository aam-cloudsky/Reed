"""
Contract of Reed 3, S20: on_state_change reports every kind of change, and
every invariant of the contract has a test in tests/contract.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import reed
from _flows import A, B, C, FakeService, wait_until
from reed import Flow, InputPolicy, TriggerPolicy
from support.settle import settle

ANY = TriggerPolicy.ANY_INPUT_CHANGED
HERE = Path(__file__).resolve().parent


def test_on_state_change_reports_every_kind_of_change():
    service = FakeService()

    async def remote(a: A) -> B:
        return await service.call(B(a.value))

    def after(b: B) -> C:
        if b.value < 0:
            raise ValueError("negative")
        return C(b.value)

    flow = Flow()
    flow.add(remote, trigger_policy=ANY)
    flow.add(after, trigger_policy=ANY)
    flow.set_input_policy(A, InputPolicy.REJECT_WHILE_RUNNING)
    session = flow.session(observability="silent")
    changes: list = []
    session.on_state_change(changes.append)

    session.feed(A(-1))
    session.push()
    service.wait_started(1)
    wait_until(lambda: session.state(after).state is reed.NodeState.WAITING)
    service.release(1)
    settle(session)

    kinds = {c.kind for c in changes}
    states = {c.state for c in changes if c.kind == "node"}
    assert {"node", "admission", "quiescent"} <= kinds
    assert {
        reed.NodeState.RUNNING,
        reed.NodeState.WAITING,
        reed.NodeState.RETURNED,
        reed.NodeState.FAILED,
    } <= states
    failed = [c for c in changes if c.kind == "node" and c.state is reed.NodeState.FAILED]
    assert failed[0].node is after and str(failed[0].error) == "negative"
    session.close()


INVARIANT_TESTS = {
    "I-1": "test_i1_every_commit_is_made_by_the_thread_of_reed",
    "I-2": "test_i2_tasks_ending_in_every_order_never_overlap_propagations",
    "I-3": "test_i3_a_task_receives_values_and_its_result_enters_as_an_event",
    "I-4": "test_push_returns_at_once_while_a_node_is_blocked",
    "I-5": "test_i5_latest_wins_merges_with_a_push_still_waiting",
    "I-6": "test_every_snapshot_is_a_complete_state_while_threads_push",
    "I-7": "test_i7_notifications_follow_the_order_of_the_commits",
    "I-8": "test_i8_a_slow_callback_does_not_delay_the_next_propagation",
    "I-9": "test_i9_a_result_overtaken_by_a_newer_call_is_never_committed",
    "I-10": "test_a_def_node_above_the_limit_is_reported",
    "I-11": "test_quiescence_follows_a_failure_and_the_consumer_survives",
    "I-12": "test_i12_close_cancels_a_running_task",
    "I-13": "test_i13_an_async_def_node_with_node_context_is_refused",
    "I-14": "test_i14_reject_while_running_and_can_push",
    "I-15": "test_i15_the_four_dimensions_are_independent",
    "I-16": "test_i16_a_refusal_is_a_value_and_a_technical_failure_keeps_the_previous_value",
    "I-18": "test_i18_submission_numbers_increase_and_travel_on_the_events",
    "I-19": "test_i19_values_fed_and_pushed_from_two_threads_are_never_lost",
    "I-20": "test_i20_preserve_all_commits_in_the_order_of_the_firings",
}
"""I-17 (Reed knows no rule of the business) is a rule of design, checked by review."""


@pytest.mark.parametrize("invariant", sorted(INVARIANT_TESTS, key=lambda i: int(i[2:])))
def test_every_invariant_has_a_test_without_marks(invariant):
    name = INVARIANT_TESTS[invariant]
    sources = {path: path.read_text() for path in HERE.glob("test_*.py")}
    found = [path for path, text in sources.items() if re.search(rf"\ndef {name}\(", text)]
    assert found, f"{invariant}: {name} not found"
    text = sources[found[0]]
    before = text[: text.index(f"def {name}(")].rstrip().splitlines()[-1]
    assert "xfail" not in before, f"{invariant}: {name} is still marked xfail"


def test_the_documented_invariants_are_all_implemented():
    doc = (HERE.parent.parent / "docs" / "refactor" / "architectural_invariants.md").read_text()
    rows = re.findall(r"^\| (I-\d+) \|.*\| ([^|]+) \|$", doc, re.M)
    assert [r[0] for r in rows] == [f"I-{n}" for n in range(1, 21)]
    for invariant, state in rows:
        assert state.strip().startswith(("Implemented", "Design rule")), (invariant, state)
