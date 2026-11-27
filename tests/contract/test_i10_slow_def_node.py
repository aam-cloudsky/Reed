"""Contract of Reed 3, I-10: a def node slower than the limit of the session is reported."""

from __future__ import annotations

import pytest

import logging
import time

from _flows import A, B
from reed import Flow, TriggerPolicy
from support.settle import push_and_settle


def slow(a: A) -> B:
    time.sleep(0.03)
    return B(a.value)


def fast(a: A) -> B:
    return B(a.value)


@pytest.mark.xfail(strict=True, reason="Reed 3, S7")
def test_a_def_node_above_the_limit_is_reported(caplog):
    flow = Flow()
    flow.add(slow, trigger_policy=TriggerPolicy.ANY_INPUT_CHANGED)
    session = flow.session(observability="silent", slow_firing_limit=0.01)
    with caplog.at_level(logging.WARNING, logger="reed"):
        session.feed(A(1))
        push_and_settle(session)

    assert [e.event_type for e in session.trace.events if e.event_type == "slow"] == ["slow"]
    assert any("slow" in r.getMessage() and r.levelno == logging.WARNING for r in caplog.records)
    assert session.snapshot().get(B) == B(1)  # reported, never interrupted


def test_a_fast_def_node_is_not_reported():
    flow = Flow()
    flow.add(fast, trigger_policy=TriggerPolicy.ANY_INPUT_CHANGED)
    session = flow.session(observability="silent")
    session.feed(A(1))
    push_and_settle(session)
    assert not [e for e in session.trace.events if e.event_type == "slow"]
