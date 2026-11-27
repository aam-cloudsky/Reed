"""
Contract of Reed 3, I-18 and I-19: every admitted push gets a submission
number carried by the events it causes; each call of feed and push is atomic.
"""

from __future__ import annotations


import threading
from dataclasses import dataclass

from _flows import A, B
from reed import Flow, InputPolicy, TriggerPolicy
from support.settle import push_and_settle, settle


def node(a: A) -> B:
    return B(a.value)


def test_i18_submission_numbers_increase_and_travel_on_the_events():
    flow = Flow()
    flow.add(node, trigger_policy=TriggerPolicy.ANY_INPUT_CHANGED)
    session = flow.session(observability="silent")
    changes: list = []
    session.on_state_change(changes.append)
    for i in range(3):
        session.feed(A(i))
        push_and_settle(session)

    submitted = [e.submission for e in session.trace.events if e.event_type == "submitted"]
    assert submitted == [1, 2, 3]
    finished = [e.submission for e in session.trace.events if e.event_type == "node_finished"]
    assert finished == [1, 1, 2, 2, 3, 3]  # the external A and the node B, per submission
    node_changes = [(c.submission, c.state.value) for c in changes if c.kind == "node"]
    assert node_changes == [(1, "running"), (1, "returned"), (2, "running"), (2, "returned"), (3, "running"), (3, "returned")]


@dataclass(frozen=True)
class X:
    value: int


@dataclass(frozen=True)
class Y:
    value: int


def test_i19_values_fed_and_pushed_from_two_threads_are_never_lost():
    flow = Flow()
    # Every value must reach a propagation: no push may be merged (stage 3).
    flow.set_input_policy(X, InputPolicy.PRESERVE_ALL)
    flow.set_input_policy(Y, InputPolicy.PRESERVE_ALL)
    session = flow.session(observability="silent")
    xs: list[int] = []
    ys: list[int] = []
    session.on_change(X, lambda x: xs.append(x.value))
    session.on_change(Y, lambda y: ys.append(y.value))

    def client(kind) -> None:
        for i in range(200):
            session.feed(kind(i))
            assert session.push() is True

    threads = [threading.Thread(target=client, args=(kind,)) for kind in (X, Y)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    settle(session)

    assert xs == list(range(200))
    assert ys == list(range(200))
