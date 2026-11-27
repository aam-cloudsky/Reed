"""
Contract of Reed 3, I-11: the session is quiescent if and only if the queue is
empty and no node is running; quiescence says nothing about success.
"""

from __future__ import annotations

import threading

import pytest

from _flows import A, B
import reed
from reed import Flow, TriggerPolicy
from support.settle import push_and_settle, settle


@pytest.mark.xfail(strict=True, reason="Reed 3, S4")
def test_quiescence_is_announced_once_the_queue_is_empty():
    changes: list = []
    release = threading.Event()

    def held(a: A) -> B:
        assert release.wait(5)
        return B(a.value)

    flow = Flow()
    flow.add(held, trigger_policy=TriggerPolicy.ANY_INPUT_CHANGED)
    session = flow.session(observability="silent")
    session.on_state_change(changes.append)
    for i in range(3):
        session.feed(A(i))
        session.push()
    release.set()
    settle(session)

    quiescent = [c for c in changes if c.kind == "quiescent"]
    assert quiescent, changes
    # Never announced while a later submission was still waiting.
    assert [c.submission for c in quiescent] == [3]


@pytest.mark.xfail(strict=True, reason="Reed 3, S4")
def test_quiescence_follows_a_failure_and_the_consumer_survives():
    def fragile(a: A) -> B:
        if a.value < 0:
            raise ValueError("negative")
        return B(a.value)

    flow = Flow()
    flow.add(fragile, trigger_policy=TriggerPolicy.ANY_INPUT_CHANGED)
    session = flow.session(observability="silent")
    changes: list = []
    session.on_state_change(changes.append)

    session.feed(A(-1))
    with pytest.raises(ValueError, match="negative"):
        push_and_settle(session)
    assert session.state(fragile).state is reed.NodeState.FAILED
    assert str(session.state(fragile).error) == "negative"
    assert any(c.kind == "quiescent" and c.submission == 1 for c in changes)

    session.feed(A(2))
    push_and_settle(session)
    assert session.snapshot().get(B) == B(2)
    assert session.state(fragile).state is reed.NodeState.RETURNED
