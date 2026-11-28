"""
Contract of Reed 3, corrections found by the end-to-end tests (2026-11-28):
the snapshot seen by a callback (I-6, I-8), the policy of consumers that
require current inputs (per instance, after a failure), and the life cycle of
a session (I-12).
"""

from __future__ import annotations

import gc
import threading
from dataclasses import dataclass
from typing import Annotated

import pytest

import reed
from _flows import A, B, C, D, FakeService, wait_until
from reed import Collective, Flow, InstanceKey, Sampled, TriggerPolicy
from support.settle import push_and_settle, settle

ANY = TriggerPolicy.ANY_INPUT_CHANGED


# --- F1: the snapshot seen by a callback ------------------------------------

@pytest.mark.xfail(strict=True, reason="Reed 3 fixes, F1")
def test_a_callback_finds_in_the_snapshot_at_least_the_value_notified():
    import time

    def b(a: A) -> B:
        return B(a.value)

    def c(bv: B) -> C:
        time.sleep(0.01)
        return C(bv.value)

    flow = Flow()
    flow.add(b, trigger_policy=ANY)
    flow.add(c, trigger_policy=ANY)
    session = flow.session(observability="silent", slow_firing_limit=1)
    seen: list = []
    session.on_change(B, lambda v: seen.append((v, session.snapshot().get(B), session.snapshot().get(C))))
    for i in range(3):
        session.feed(A(i))
        push_and_settle(session)
    # The snapshot already holds B and also C: the whole propagation is published first.
    assert seen == [(B(i), B(i), C(i)) for i in range(3)]


# --- F2: consumers that require current inputs ----------------------------

def _chain_with_failing_task(service):
    calls: list = []

    async def b(a: A) -> B:
        return await service.call(B(a.value))

    def c(bv: B) -> C:
        return C(bv.value)

    def d(cv: C, a: A) -> D:
        calls.append((cv.value, a.value))
        return D(cv.value + a.value)

    flow = Flow()
    flow.add(b, trigger_policy=ANY)
    flow.add(c, trigger_policy=ANY)
    flow.add(d, trigger_policy=ANY, require_current=True)
    return flow, calls, d


@pytest.mark.xfail(strict=True, reason="Reed 3 fixes, F2")
def test_a_consumer_waits_behind_a_failed_call_and_recovers():
    service = FakeService()
    flow, calls, d = _chain_with_failing_task(service)
    session = flow.session(observability="silent")
    changes: list = []
    session.on_state_change(changes.append)

    session.feed(A(1))
    session.push()
    service.wait_started(1)
    service.release(1)
    settle(session)
    assert calls == [(1, 1)]

    session.feed(A(2))
    session.push()
    service.wait_started(2)
    service.release(2, error=ConnectionError("down"))
    settle(session)
    assert calls == [(1, 1)], "fired with an input that is not current"
    assert session.state(d).state is reed.NodeState.WAITING
    assert any(
        c.kind == "node" and c.node is d and c.state is reed.NodeState.WAITING
        and c.detail == "input not current"
        for c in changes
    )

    session.feed(A(3))
    session.push()
    service.wait_started(3)
    service.release(3)
    settle(session)
    assert calls == [(1, 1), (3, 3)]  # once, with consistent inputs
    assert session.state(d).state is reed.NodeState.RETURNED


@pytest.mark.xfail(strict=True, reason="Reed 3 fixes, F2")
def test_a_consumer_waits_only_for_the_tasks_of_its_own_instance():
    gate = threading.Event()

    async def b(a: A) -> B:
        if a.value == 2:
            while not gate.is_set():
                import asyncio

                await asyncio.sleep(0.001)
        return B(a.value)

    def c(bv: B) -> C:
        return C(bv.value)

    flow = Flow()
    flow.add(b, trigger_policy=ANY)
    flow.add(c, trigger_policy=ANY, require_current=True)
    session = flow.session(observability="silent")
    session.feed_instances({InstanceKey("x"): A(1), InstanceKey("y"): A(2)})
    session.push()
    try:
        wait_until(lambda: session.snapshot().instances(C).get(InstanceKey("x")) == C(1), 2)
    finally:
        gate.set()
        settle(session)
    assert session.snapshot().instances(C) == {InstanceKey("x"): C(1), InstanceKey("y"): C(2)}


def test_a_collective_consumer_waits_for_every_instance():
    service = FakeService()
    totals: list = []

    async def b(a: A) -> B:
        return await service.call(B(a.value))

    def total(parts: Collective[B]) -> D:
        totals.append(sorted(p.value for p in parts))
        return D(sum(p.value for p in parts))

    flow = Flow()
    flow.add(b, trigger_policy=ANY)
    flow.add(total, trigger_policy=ANY, require_current=True)
    session = flow.session(observability="silent")
    session.feed_instances({InstanceKey(k): A(k) for k in (1, 2, 3)})
    session.push()
    service.wait_started(3)
    for n in (2, 1, 3):
        service.release(n)
    settle(session)
    assert totals == [[1, 2, 3]]


def test_a_sampled_self_input_does_not_count_as_not_current():
    @dataclass(frozen=True)
    class Acc:
        v: int

    def acc(a: A, prev: Annotated[Acc, Sampled]) -> Acc:
        return Acc(prev.v + a.value)

    flow = Flow()
    flow.add(acc, trigger_policy=ANY, require_current=True)
    session = flow.session(observability="silent")
    session.feed(Acc(0))
    push_and_settle(session)
    for v in (1, 2, 3):
        session.feed(A(v))
        push_and_settle(session)
    assert session.snapshot().get(Acc) == Acc(6)


def test_a_producer_that_declines_to_fire_does_not_block_its_consumers():
    """B waits for both inputs (ALL_INPUTS_CHANGED); a new A alone does not
    fire it. Nothing is pending and nothing failed, so D fires with B as it
    is: the policy of B is not a fault (the intermediate rule)."""

    def b(a: A, c: C) -> B:
        return B(a.value + c.value)

    def d(bv: B, a: A) -> D:
        return D(bv.value * 100 + a.value)

    flow = Flow()
    flow.add(b, trigger_policy=TriggerPolicy.ALL_INPUTS_CHANGED)
    flow.add(d, trigger_policy=ANY, require_current=True)
    session = flow.session(observability="silent")
    session.feed(A(1))
    session.feed(C(1))
    push_and_settle(session)
    assert session.snapshot().get(D) == D(201)
    session.feed(A(5))
    push_and_settle(session)
    assert session.snapshot().get(D) == D(205)


# --- F3: the life cycle of a session ---------------------------------------

@pytest.mark.xfail(strict=True, reason="Reed 3 fixes, F3")
def test_a_session_is_a_context_manager_that_closes_on_error():
    def b(a: A) -> B:
        return B(a.value)

    flow = Flow()
    flow.add(b, trigger_policy=ANY)
    with pytest.raises(RuntimeError, match="boom"):
        with flow.session(observability="silent") as session:
            session.feed(A(1))
            push_and_settle(session)
            raise RuntimeError("boom")
    assert session.push() is False
    assert not session._reed_thread.thread.is_alive()


@pytest.mark.xfail(strict=True, reason="Reed 3 fixes, F3")
def test_an_abandoned_session_warns_and_ends_its_threads():
    from conftest import untrack

    def b(a: A) -> B:
        return B(a.value)

    flow = Flow()
    flow.add(b, trigger_policy=ANY)
    session = flow.session(observability="silent")
    untrack(session)
    session.feed(A(1))
    push_and_settle(session)
    threads = [session._reed_thread.thread, session._dispatcher.thread]
    with pytest.warns(ResourceWarning, match="unclosed"):
        del session
        gc.collect()
    wait_until(lambda: not any(t.is_alive() for t in threads))


@pytest.mark.xfail(strict=True, reason="Reed 3 fixes, F3")
def test_an_abandoned_session_with_a_running_task_ends_it():
    from conftest import untrack

    service = FakeService()

    async def b(a: A) -> B:
        return await service.call(B(a.value))

    flow = Flow()
    flow.add(b, trigger_policy=ANY)
    session = flow.session(observability="silent")
    untrack(session)
    session.feed(A(1))
    session.push()
    service.wait_started(1)
    thread = session._reed_thread.thread
    with pytest.warns(ResourceWarning, match="unclosed"):
        del session
        gc.collect()
    wait_until(lambda: not thread.is_alive())
    assert service.cancelled == [1]
