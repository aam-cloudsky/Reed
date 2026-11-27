"""
Contract of Reed 3, I-5 (stage 1, without merging): two pushes are two events,
two feeds before one push are one.
"""

from __future__ import annotations

import pytest

from _flows import A, B
from reed import Flow, TriggerPolicy
from support.settle import push_and_settle



def node(a: A) -> B:
    return B(a.value)


def _session():
    flow = Flow()
    flow.add(node, trigger_policy=TriggerPolicy.ANY_INPUT_CHANGED)
    return flow.session(observability="silent")


@pytest.mark.xfail(strict=True, reason="Reed 3, S6")
def test_two_pushes_of_the_same_type_are_two_propagations():
    session = _session()
    seen: list[B] = []
    session.on_change(B, seen.append)
    session.feed(A(1))
    session.push()
    session.feed(A(2))
    push_and_settle(session)
    assert seen == [B(1), B(2)]


@pytest.mark.xfail(strict=True, reason="Reed 3, S6")
def test_two_feeds_before_one_push_are_one_event():
    session = _session()
    seen: list[B] = []
    session.on_change(B, seen.append)
    session.feed(A(1))
    session.feed(A(2))
    push_and_settle(session)
    assert seen == [B(2)]
