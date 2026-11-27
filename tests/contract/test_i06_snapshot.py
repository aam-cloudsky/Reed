"""Contract of Reed 3, I-6: snapshot returns the state of a completed propagation."""

from __future__ import annotations

import threading

import pytest

from _flows import A, B, C, chain_and_fork
from support.settle import settle



@pytest.mark.xfail(strict=True, reason="Reed 3, S5")
def test_every_snapshot_is_a_complete_state_while_threads_push():
    session = chain_and_fork().session(observability="silent")
    stop = threading.Event()
    broken: list = []
    reads = 0

    def client(offset: int) -> None:
        for i in range(50):
            session.feed(A(offset + i))
            assert session.push() is True

    def reader() -> None:
        nonlocal reads
        while not stop.is_set():
            snap = session.snapshot()
            a, b, c = snap.get(A), snap.get(B), snap.get(C)
            reads += 1
            if a is None:
                continue
            if b != B(a.value + 1) or c != C(a.value * 2):
                broken.append((a, b, c))

    readers = [threading.Thread(target=reader) for _ in range(2)]
    clients = [threading.Thread(target=client, args=(k * 1000,)) for k in range(3)]
    for thread in readers + clients:
        thread.start()
    for thread in clients:
        thread.join(10)
    settle(session)
    stop.set()
    for thread in readers:
        thread.join(5)

    assert reads > 0
    assert broken == []


def test_snapshot_never_shows_staged_values():
    session = chain_and_fork().session(observability="silent")
    session.feed(A(1))
    assert session.snapshot().get(A) is None
