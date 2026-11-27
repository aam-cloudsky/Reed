"""
Contract of Reed 3, I-7 and I-8: every commit emits an event; notifications
follow the order of the commits and are delivered by one sequential
dispatcher, outside the path of propagation.
"""

from __future__ import annotations

import pytest

import threading
import time

from _flows import A, B, C
from reed import Flow, TriggerPolicy
from support.settle import push_and_settle, settle


def node(a: A) -> B:
    return B(a.value)


def _session():
    flow = Flow()
    flow.add(node, trigger_policy=TriggerPolicy.ANY_INPUT_CHANGED)
    return flow.session(observability="silent")


@pytest.mark.xfail(strict=True, reason="Reed 3, S6")
def test_i7_notifications_follow_the_order_of_the_commits():
    session = _session()
    seen: list[int] = []
    session.on_change(B, lambda b: seen.append(b.value))
    for i in range(30):
        session.feed(A(i))
        session.push()
    settle(session)
    commits = [e.execution_seq for e in session.trace.events if e.event_type == "node_finished" and e.node_id.endswith(".node")]
    assert seen == list(range(30))
    assert len(commits) == 30


@pytest.mark.xfail(strict=True, reason="Reed 3, S6")
def test_i7_a_subscriber_sees_only_the_commits_after_it_subscribed():
    session = _session()
    session.feed(A(1))
    push_and_settle(session)
    seen: list[B] = []
    session.on_change(B, seen.append)
    session.feed(A(2))
    push_and_settle(session)
    assert seen == [B(2)]


@pytest.mark.xfail(strict=True, reason="Reed 3, S6")
def test_i8_a_slow_callback_does_not_delay_the_next_propagation():
    session = _session()
    release = threading.Event()
    entered = threading.Event()

    def slow(b: B) -> None:
        entered.set()
        assert release.wait(5)

    session.on_change(B, slow)
    session.feed(A(1))
    session.push()
    assert entered.wait(5)

    begin = time.monotonic()
    session.feed(A(2))
    session.push()
    while session.snapshot().get(B) != B(2) and time.monotonic() - begin < 5:
        time.sleep(0.001)
    elapsed = time.monotonic() - begin
    release.set()
    settle(session)

    assert session.snapshot().get(B) == B(2)
    assert elapsed < 1.0


@pytest.mark.xfail(strict=True, reason="Reed 3, S6")
def test_i8_a_callback_may_push_and_that_makes_a_new_event():
    flow = Flow()
    flow.add(node, trigger_policy=TriggerPolicy.ANY_INPUT_CHANGED)
    session = flow.session(observability="silent")
    seen: list[int] = []
    done = threading.Event()

    def again(b: B) -> None:
        seen.append(b.value)
        if b.value < 3:
            session.feed(A(b.value + 1))
            assert session.push() is True
        else:
            done.set()

    session.on_change(B, again)
    session.feed(A(1))
    session.push()
    assert done.wait(5)
    settle(session)
    assert seen == [1, 2, 3]


@pytest.mark.xfail(strict=True, reason="Reed 3, S6")
def test_i8_an_exception_in_a_callback_is_recorded_and_delivery_goes_on():
    session = _session()
    seen: list[int] = []

    def fragile(b: B) -> None:
        if b.value == 1:
            raise ValueError("callback failure")
        seen.append(b.value)

    session.on_change(B, fragile)
    for i in (1, 2, 3):
        session.feed(A(i))
        session.push()
    settle(session)

    assert seen == [2, 3]
    assert [str(e) for e in session.callback_failures] == ["callback failure"]


def test_i8_on_output_is_delivered_by_the_dispatcher_in_order():
    seen: list[int] = []
    flow = Flow()
    flow.add(node, trigger_policy=TriggerPolicy.ANY_INPUT_CHANGED, on_output=lambda b: seen.append(b.value))
    session = flow.session(observability="silent")
    for i in range(10):
        session.feed(A(i))
        session.push()
    settle(session)
    assert seen == list(range(10))


@pytest.mark.xfail(strict=True, reason="Reed 3, S6")
def test_i8_an_async_callback_runs_to_its_end_in_order():
    import asyncio

    seen: list[int] = []

    async def later(b: B) -> None:
        await asyncio.sleep(0.001 * (5 - b.value))
        seen.append(b.value)

    session = _session()
    session.on_change(B, later)
    for i in range(5):
        session.feed(A(i))
        session.push()
    settle(session)
    assert seen == list(range(5))
