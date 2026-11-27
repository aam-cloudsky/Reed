"""
Contract of Reed 3, stage 2: async def nodes (I-2, I-3, I-9, I-11, I-13, I-16,
I-20 for a single policy).

The external service is a fake whose calls end when the test releases them,
so that every order of ending can be produced on purpose.
"""

from __future__ import annotations

import itertools
import threading
from dataclasses import dataclass

import pytest

import reed
from _flows import A, B, C, D, FakeService, wait_until
from reed import Flow, NodeContext, TriggerPolicy
from support.settle import push_and_settle, settle

ANY = TriggerPolicy.ANY_INPUT_CHANGED


@pytest.mark.xfail(strict=True, reason="Reed 3, S10")
def test_i13_an_async_def_node_with_node_context_is_refused():
    @dataclass
    class Memory:
        n: int = 0

    async def remembering(a: A, ctx: NodeContext[Memory, B]) -> B:
        return B(a.value)

    with pytest.raises(TypeError, match="async def.*NodeContext"):
        Flow().add(remembering)


@pytest.mark.xfail(strict=True, reason="Reed 3, S10")
def test_an_async_def_node_is_accepted():
    async def remote(a: A) -> B:
        return B(a.value)

    flow_node = Flow().add(remote)
    assert flow_node.is_async


@pytest.mark.xfail(strict=True, reason="Reed 3, S11")
def test_i3_a_task_receives_values_and_its_result_enters_as_an_event():
    received: list = []

    async def remote(a: A) -> B:
        received.append(a)
        return B(a.value + 1)

    flow = Flow()
    flow.add(remote, trigger_policy=ANY)
    session = flow.session(observability="silent")
    session.feed(A(1))
    push_and_settle(session)

    assert received == [A(1)] and type(received[0]) is A
    assert session.snapshot().get(B) == B(2)
    record = session.repository.get_artifact_record(B)
    assert record.provenance.origin.name == "NODE"
    assert record.provenance.producer.flow_node.definition.function is remote


@pytest.mark.xfail(strict=True, reason="Reed 3, S11")
def test_the_propagation_goes_on_while_a_task_runs():
    service = FakeService()

    async def remote(a: A) -> B:
        return await service.call(B(a.value))

    def local(a: A) -> C:
        return C(a.value * 10)

    def after(b: B) -> D:
        return D(b.value + 100)

    flow = Flow()
    flow.add(remote, trigger_policy=ANY)
    flow.add(local, trigger_policy=ANY)
    flow.add(after, trigger_policy=ANY)
    session = flow.session(observability="silent")
    changes: list = []
    session.on_state_change(changes.append)

    session.feed(A(1))
    assert session.push() is True
    service.wait_started(1)
    wait_until(lambda: session.snapshot().get(C) == C(10))

    # The def branch committed; the async one is still running.
    assert session.snapshot().get(B) is None
    assert session.state(remote).state is reed.NodeState.RUNNING
    assert session.state(after).state is reed.NodeState.WAITING
    assert not [c for c in changes if c.kind == "quiescent"]

    service.release(1)
    settle(session)
    assert session.snapshot().get(B) == B(1)
    assert session.snapshot().get(D) == D(101)
    assert session.state(remote).state is reed.NodeState.RETURNED
    assert session.state(after).state is reed.NodeState.RETURNED
    quiescent = [c for c in changes if c.kind == "quiescent"]
    assert [c.submission for c in quiescent] == [1]


@pytest.mark.xfail(strict=True, reason="Reed 3, S11")
@pytest.mark.parametrize("order", list(itertools.permutations([1, 2, 3])))
def test_i2_tasks_ending_in_every_order_never_overlap_propagations(order):
    service = FakeService()
    active = 0
    most = 0
    guard = threading.Lock()

    @dataclass(frozen=True)
    class Out1:
        value: int

    @dataclass(frozen=True)
    class Out2:
        value: int

    @dataclass(frozen=True)
    class Out3:
        value: int

    async def r1(a: A) -> Out1:
        return await service.call(Out1(a.value))

    async def r2(a: A) -> Out2:
        return await service.call(Out2(a.value))

    async def r3(a: A) -> Out3:
        return await service.call(Out3(a.value))

    def join(x: Out1, y: Out2, z: Out3) -> D:
        nonlocal active, most
        with guard:
            active += 1
            most = max(most, active)
        with guard:
            active -= 1
        return D(x.value + y.value + z.value)

    flow = Flow()
    for node in (r1, r2, r3):
        flow.add(node, trigger_policy=ANY)
    flow.add(join, trigger_policy=TriggerPolicy.ALL_INPUTS_CHANGED)
    session = flow.session(observability="silent")
    session.feed(A(5))
    session.push()
    service.wait_started(3)
    for n in order:
        service.release(n)
    settle(session)

    assert session.snapshot().get(D) == D(15)
    assert most == 1


@pytest.mark.xfail(strict=True, reason="Reed 3, S12")
@pytest.mark.parametrize("first_to_end", [1, 2])
def test_i9_a_result_overtaken_by_a_newer_call_is_never_committed(first_to_end):
    service = FakeService()

    async def remote(a: A) -> B:
        return await service.call(B(a.value))

    flow = Flow()
    flow.add(remote, trigger_policy=ANY)
    session = flow.session(observability="silent")
    seen: list[B] = []
    session.on_change(B, seen.append)

    session.feed(A(1))
    session.push()
    service.wait_started(1)
    session.feed(A(2))
    session.push()
    service.wait_started(2)
    for n in ([1, 2] if first_to_end == 1 else [2, 1]):
        service.release(n)
    settle(session)

    assert seen == [B(2)]
    assert service.cancelled == [1]  # the older task was cancelled locally
    kinds = [e.event_type for e in session.trace.events]
    assert "cancelled" in kinds
    assert session.state(remote).state is reed.NodeState.RETURNED


@pytest.mark.xfail(strict=True, reason="Reed 3, S12")
def test_i16_a_refusal_is_a_value_and_a_technical_failure_keeps_the_previous_value():
    service = FakeService()

    @dataclass(frozen=True)
    class Reply:
        accepted: bool
        reason: str = ""

    async def command(a: A) -> Reply:
        return await service.call(Reply(True))

    flow = Flow()
    flow.add(command, trigger_policy=ANY)
    session = flow.session(observability="silent")

    session.feed(A(1))
    session.push()
    service.wait_started(1)
    service.release(1, value=Reply(False, "busy"))
    settle(session)
    assert session.snapshot().get(Reply) == Reply(False, "busy")
    assert session.state(command).state is reed.NodeState.RETURNED

    session.feed(A(2))
    session.push()
    service.wait_started(2)
    service.release(2, error=ConnectionError("service out of reach"))
    settle(session)
    assert session.snapshot().get(Reply) == Reply(False, "busy")  # kept
    record = session.state(command)
    assert record.state is reed.NodeState.FAILED
    assert isinstance(record.error, ConnectionError)


@pytest.mark.xfail(strict=True, reason="Reed 3, S12")
def test_i11_failure_of_a_task_ends_in_quiescence_and_helper_raises():
    async def remote(a: A) -> B:
        raise RuntimeError("remote failure")

    flow = Flow()
    flow.add(remote, trigger_policy=ANY)
    session = flow.session(observability="silent")
    session.feed(A(1))
    with pytest.raises(RuntimeError, match="remote failure"):
        push_and_settle(session)
    assert session.state(remote).state is reed.NodeState.FAILED


@pytest.mark.xfail(strict=True, reason="Reed 3, S12")
def test_i12_close_cancels_a_running_task():
    service = FakeService()

    async def remote(a: A) -> B:
        return await service.call(B(a.value))

    flow = Flow()
    flow.add(remote, trigger_policy=ANY)
    session = flow.session(observability="silent")
    session.feed(A(1))
    session.push()
    service.wait_started(1)
    session.close()
    assert service.cancelled == [1]
    assert session.state(remote).state is reed.NodeState.CANCELLED
