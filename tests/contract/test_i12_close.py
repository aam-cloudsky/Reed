"""Contract of Reed 3, I-12: after closing, nothing of the session keeps running."""

from __future__ import annotations

import pytest

import threading

from _flows import A, B, reed_threads
from reed import Flow, TriggerPolicy


def node(a: A) -> B:
    return B(a.value)


@pytest.mark.xfail(strict=True, reason="Reed 3, S3")
def test_a_session_starts_its_thread_and_close_ends_it():
    before = set(reed_threads())
    flow = Flow()
    flow.add(node, trigger_policy=TriggerPolicy.ANY_INPUT_CHANGED)
    session = flow.session(observability="silent")
    mine = set(reed_threads()) - before
    assert mine, "flow.session() starts the thread of Reed"
    session.close()
    assert not any(t.is_alive() for t in mine)


@pytest.mark.xfail(strict=True, reason="Reed 3, S4")
def test_close_is_idempotent_and_refuses_later_pushes():
    flow = Flow()
    flow.add(node, trigger_policy=TriggerPolicy.ANY_INPUT_CHANGED)
    session = flow.session(observability="silent")
    session.close()
    session.close()
    session.feed(A(1))
    assert session.push() is False


@pytest.mark.xfail(strict=True, reason="Reed 3, S4")
def test_close_drops_the_events_still_queued():
    release = threading.Event()
    started = threading.Event()
    ran: list[int] = []

    def held(a: A) -> B:
        ran.append(a.value)
        started.set()
        assert release.wait(5)
        return B(a.value)

    flow = Flow()
    flow.add(held, trigger_policy=TriggerPolicy.ANY_INPUT_CHANGED)
    session = flow.session(observability="silent")
    session.feed(A(1))
    session.push()
    assert started.wait(5)
    session.feed(A(2))
    assert session.push() is True
    closer = threading.Thread(target=session.close)
    closer.start()
    release.set()
    closer.join(5)
    assert not closer.is_alive()
    assert ran == [1]
    assert [e.event_type for e in session.trace.events if e.event_type == "dropped"] == ["dropped"]
