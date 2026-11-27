"""
Contract of Reed 3, stage 4: revisions, the properties of a value, the policy
of consumers, and the four dimensions kept apart (I-15).
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

import reed
from _flows import A, B, C, D, FakeService, wait_until
from reed import Flow, InputPolicy, TriggerPolicy
from reed.execution.artifact_record import ArtifactVersion
from support.settle import push_and_settle, settle

ANY = TriggerPolicy.ANY_INPUT_CHANGED


def test_a_value_records_the_revisions_of_the_inputs_it_used():
    def node(a: A) -> B:
        return B(a.value)

    flow = Flow()
    flow.add(node, trigger_policy=ANY)
    session = flow.session(observability="silent")
    session.feed(A(1))
    push_and_settle(session)
    assert session.repository.get_artifact_record(B).dependencies == {A: ArtifactVersion(1)}
    session.feed(A(2))
    push_and_settle(session)
    assert session.repository.get_artifact_record(B).dependencies == {A: ArtifactVersion(2)}
    assert session.repository.get_artifact_record(A).dependencies == {}  # external


@pytest.mark.xfail(strict=True, reason="Reed 3, S18")
def test_committed_current_and_pending_hold_together():
    service = FakeService()

    async def remote(a: A) -> B:
        return await service.call(B(a.value))

    flow = Flow()
    flow.add(remote, trigger_policy=ANY)
    session = flow.session(observability="silent")

    empty = session.artifact_state(B)
    assert (empty.committed, empty.current, empty.pending) == (False, False, False)

    session.feed(A(1))
    session.push()
    service.wait_started(1)
    wait_until(lambda: session.artifact_state(B).pending)
    service.release(1)
    settle(session)
    first = session.artifact_state(B)
    assert (first.committed, first.current, first.pending) == (True, True, False)
    assert first.revision == 1 and first.inputs == {A: 1}

    session.feed(A(2))
    session.push()
    service.wait_started(2)
    wait_until(lambda: session.artifact_state(B).pending)
    during = session.artifact_state(B)
    # The old value stays available while a newer one is pending.
    assert (during.committed, during.current, during.pending) == (True, False, True)
    assert session.snapshot().get(B) == B(1)
    service.release(2)
    settle(session)
    after = session.artifact_state(B)
    assert (after.committed, after.current, after.pending) == (True, True, False)


@pytest.mark.xfail(strict=True, reason="Reed 3, S18")
def test_i15_the_four_dimensions_are_independent():
    service = FakeService()

    @dataclass(frozen=True)
    class Start:
        pass

    @dataclass(frozen=True)
    class ServiceState:
        status: str

    async def control(start: Start) -> ServiceState:
        return await service.call(ServiceState("running"))

    flow = Flow()
    flow.add(control, trigger_policy=ANY)
    flow.set_input_policy(Start, InputPolicy.REJECT_WHILE_RUNNING)
    session = flow.session(observability="silent")
    session.feed(Start())
    session.push()
    service.wait_started(1)
    service.release(1)
    settle(session)

    # The node returned; the service it controls is running; the artifact is
    # committed and current; a new Start would be admitted. Four answers.
    assert session.state(control).state is reed.NodeState.RETURNED
    assert session.snapshot().get(ServiceState) == ServiceState("running")
    assert session.artifact_state(ServiceState).current is True
    assert session.can_push(Start).admitted is True


@pytest.mark.xfail(strict=True, reason="Reed 3, S19")
@pytest.mark.parametrize("require_current", [False, True])
def test_the_policy_of_consumers(require_current):
    service = FakeService()
    calls: list[tuple[int, int]] = []

    async def remote(a: A) -> B:
        return await service.call(B(a.value))

    def local(a: A) -> C:
        return C(a.value)

    def join(b: B, c: C) -> D:
        calls.append((b.value, c.value))
        return D(b.value + c.value)

    flow = Flow()
    flow.add(remote, trigger_policy=ANY)
    flow.add(local, trigger_policy=ANY)
    flow.add(join, trigger_policy=ANY, require_current=require_current)
    session = flow.session(observability="silent")

    session.feed(A(1))
    session.push()
    service.wait_started(1)
    service.release(1)
    settle(session)
    calls.clear()

    session.feed(A(2))
    session.push()
    service.wait_started(2)
    wait_until(lambda: session.snapshot().get(C) == C(2))
    service.release(2)
    settle(session)

    if require_current:
        # Waits while its input B is pending: fires once, with consistent inputs.
        assert calls == [(2, 2)]
    else:
        # Fires with the last committed B, then again when B arrives.
        assert calls == [(1, 2), (2, 2)]
