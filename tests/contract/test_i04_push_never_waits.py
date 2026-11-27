"""Contract of Reed 3, I-4: feed and push never wait; push returns True or False."""

from __future__ import annotations

import threading
import time

import pytest

from _flows import A, B
from reed import Flow, TriggerPolicy
from support.settle import settle



@pytest.mark.xfail(strict=True, reason="Reed 3, S4")
def test_push_returns_at_once_while_a_node_is_blocked():
    release = threading.Event()
    started = threading.Event()

    def blocked(a: A) -> B:
        started.set()
        assert release.wait(5)
        return B(a.value)

    flow = Flow()
    flow.add(blocked, trigger_policy=TriggerPolicy.ANY_INPUT_CHANGED)
    session = flow.session(observability="silent")

    session.feed(A(1))
    assert session.push() is True
    assert started.wait(5)

    begin = time.monotonic()
    session.feed(A(2))
    second = session.push()
    elapsed = time.monotonic() - begin
    release.set()
    settle(session)

    assert second is True
    assert elapsed < 0.5
    assert session.snapshot().get(B) == B(2)


@pytest.mark.xfail(strict=True, reason="Reed 3, S4")
def test_push_returns_a_boolean_and_false_after_close():
    flow = Flow()
    flow.add(lambda_free_node, trigger_policy=TriggerPolicy.ANY_INPUT_CHANGED)
    session = flow.session(observability="silent")
    session.feed(A(1))
    assert session.push() is True
    session.close()
    session.feed(A(2))
    assert session.push() is False


def lambda_free_node(a: A) -> B:
    return B(a.value)
