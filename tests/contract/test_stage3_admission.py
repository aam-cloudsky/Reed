"""
Contract of Reed 3, stage 3: admission and life cycle (I-4 by policy, I-5 with
merging, I-14, I-20, Section 5 of the contract, the time limit per node).

The policy of a type of input is declared on the flow with
flow.set_input_policy(Type, InputPolicy...) (provisional name, Section 12 of
the contract).
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

import pytest

import reed
from _flows import A, B, C, D, FakeService, wait_until
from reed import Flow, TriggerPolicy
from support.settle import push_and_settle, settle

ANY = TriggerPolicy.ANY_INPUT_CHANGED


def _blocking_flow(release: threading.Event, started: threading.Event):
    """A flow whose def node on D blocks the consumer until released."""

    def hold(d: D) -> C:
        started.set()
        assert release.wait(5)
        return C(d.value)

    def node(a: A) -> B:
        return B(a.value)

    flow = Flow()
    flow.add(hold, trigger_policy=ANY)
    flow.add(node, trigger_policy=ANY)
    return flow, node


def test_the_policy_of_a_type_is_declared_on_the_flow():
    flow = Flow()
    assert flow.input_policy(A) is reed.InputPolicy.LATEST_WINS  # the default
    flow.set_input_policy(A, reed.InputPolicy.PRESERVE_ALL)
    assert flow.input_policy(A) is reed.InputPolicy.PRESERVE_ALL


@pytest.mark.xfail(strict=True, reason="Reed 3, S14")
def test_i14_reject_while_running_and_can_push():
    service = FakeService()

    async def expensive(a: A) -> B:
        return await service.call(B(a.value))

    flow = Flow()
    flow.add(expensive, trigger_policy=ANY)
    flow.set_input_policy(A, reed.InputPolicy.REJECT_WHILE_RUNNING)
    session = flow.session(observability="silent")
    changes: list = []
    session.on_state_change(changes.append)

    before = session.can_push(A)
    assert before.admitted is True
    assert before.policy is reed.InputPolicy.REJECT_WHILE_RUNNING
    assert expensive in before.affected and before.running == ()

    session.feed(A(1))
    assert session.push() is True
    service.wait_started(1)
    wait_until(lambda: session.can_push(A).admitted is False)
    assert session.can_push(A).running == (expensive,)

    session.feed(A(2))
    assert session.push() is False  # refused: the chain is busy
    assert [e.event_type for e in session.trace.events].count("refused") == 1

    service.release(1)
    wait_until(lambda: session.can_push(A).admitted is True)
    assert session.push() is True  # the staged A(2) is still staged
    service.wait_started(2)
    service.release(2)
    settle(session)
    assert session.snapshot().get(B) == B(2)
    admissions = [(c.domain_type, c.admitted) for c in changes if c.kind == "admission"]
    assert admissions[:3] == [(A, False), (A, True), (A, False)]


@pytest.mark.xfail(strict=True, reason="Reed 3, S14")
def test_section5_a_running_chain_does_not_block_another_branch():
    service = FakeService()

    async def slow(a: A) -> B:
        return await service.call(B(a.value))

    def fast(a: A) -> C:
        return C(a.value)

    flow = Flow()
    flow.add(slow, trigger_policy=ANY)
    flow.add(fast, trigger_policy=ANY)
    session = flow.session(observability="silent")
    session.feed(A(1))
    session.push()
    service.wait_started(1)
    assert session.can_push(A).admitted is True  # latest wins: never blocked
    session.feed(A(2))
    assert session.push() is True
    wait_until(lambda: session.snapshot().get(C) == C(2))
    service.wait_started(2)
    service.release(1)
    service.release(2)
    settle(session)
    assert session.snapshot().get(B) == B(2)


@pytest.mark.xfail(strict=True, reason="Reed 3, S15")
def test_i5_latest_wins_merges_with_a_push_still_waiting():
    release, started = threading.Event(), threading.Event()
    flow, node = _blocking_flow(release, started)
    session = flow.session(observability="silent")
    seen: list[B] = []
    session.on_change(B, seen.append)

    session.feed(D(0))
    session.push()  # occupies the consumer
    assert started.wait(5)
    session.feed(A(1))
    assert session.push() is True  # waits in the queue
    session.feed(A(2))
    assert session.push() is True  # merged with the waiting one
    release.set()
    settle(session)

    assert seen == [B(2)]
    kinds = [e.event_type for e in session.trace.events]
    assert kinds.count("merged") == 1
    assert kinds.count("submitted") == 3


def test_i5_preserve_all_keeps_every_push_in_order():
    release, started = threading.Event(), threading.Event()
    flow, node = _blocking_flow(release, started)
    flow.set_input_policy(A, reed.InputPolicy.PRESERVE_ALL)
    session = flow.session(observability="silent")
    seen: list[B] = []
    session.on_change(B, seen.append)

    session.feed(D(0))
    session.push()
    assert started.wait(5)
    for i in (1, 2, 3):
        session.feed(A(i))
        assert session.push() is True
    release.set()
    settle(session)

    assert seen == [B(1), B(2), B(3)]
    assert "merged" not in [e.event_type for e in session.trace.events]


@pytest.mark.xfail(strict=True, reason="Reed 3, S15")
@pytest.mark.parametrize("first_fails", [False, True])
def test_i20_preserve_all_commits_in_the_order_of_the_firings(first_fails):
    service = FakeService()

    async def command(a: A) -> B:
        return await service.call(B(a.value))

    flow = Flow()
    flow.add(command, trigger_policy=ANY)
    flow.set_input_policy(A, reed.InputPolicy.PRESERVE_ALL)
    session = flow.session(observability="silent")
    seen: list[B] = []
    session.on_change(B, seen.append)

    session.feed(A(1))
    session.push()
    service.wait_started(1)
    session.feed(A(2))
    session.push()
    service.wait_started(2)
    service.release(2)  # the second ends first
    import time

    time.sleep(0.05)
    assert seen == []  # held: its turn has not come
    if first_fails:
        service.release(1, error=ConnectionError("lost"))
    else:
        service.release(1)
    settle(session)

    assert service.cancelled == []  # preserve all never cancels
    assert seen == ([B(2)] if first_fails else [B(1), B(2)])


@pytest.mark.xfail(strict=True, reason="Reed 3, S16")
def test_a_full_queue_refuses_and_keeps_the_staged_values():
    release, started = threading.Event(), threading.Event()
    flow, node = _blocking_flow(release, started)
    flow.set_input_policy(A, reed.InputPolicy.PRESERVE_ALL)
    session = flow.session(observability="silent", queue_size=1)
    session.feed(D(0))
    session.push()
    assert started.wait(5)
    session.feed(A(1))
    assert session.push() is True  # the one place of the queue
    session.feed(A(2))
    assert session.push() is False  # full
    assert session.can_push(A).admitted is False
    release.set()
    wait_until(lambda: session.can_push(A).admitted)
    assert session.push() is True  # A(2), still staged
    settle(session)
    assert session.snapshot().get(B) == B(2)


@pytest.mark.xfail(strict=True, reason="Reed 3, S16")
def test_the_time_limit_of_a_node_fails_it():
    import asyncio

    async def remote(a: A) -> B:
        await asyncio.sleep(5)
        return B(a.value)

    flow = Flow()
    flow.add(remote, trigger_policy=ANY, timeout=0.05)
    session = flow.session(observability="silent")
    session.feed(A(1))
    with pytest.raises(TimeoutError, match="time limit"):
        push_and_settle(session)
    assert session.state(remote).state is reed.NodeState.FAILED


@pytest.mark.xfail(strict=True, reason="Reed 3, S16")
def test_a_time_limit_is_refused_for_a_def_node():
    def local(a: A) -> B:
        return B(a.value)

    with pytest.raises(ValueError, match="async def"):
        Flow().add(local, timeout=1.0)
