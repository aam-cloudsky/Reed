"""
Contract of Reed 3, I-1 and I-2: only the consumer writes the repository, and
propagations never overlap; each observes the state committed before it began.
"""

from __future__ import annotations

import threading


from _flows import A, B, chain_and_fork
from reed import Flow, InputPolicy, TriggerPolicy
from reed.synchronization.artifact_repository import ArtifactRepository
from support.settle import settle



def test_i1_every_commit_is_made_by_the_thread_of_reed(monkeypatch):
    writers: set[str] = set()
    original = ArtifactRepository.set_artifact_record

    def recording(self, record, *, instance=None):
        writers.add(threading.current_thread().name)
        return original(self, record, instance=instance)

    monkeypatch.setattr(ArtifactRepository, "set_artifact_record", recording)
    session = chain_and_fork().session(observability="silent")

    def client(offset: int) -> None:
        for i in range(20):
            session.feed(A(offset + i))
            assert session.push() is True

    threads = [threading.Thread(target=client, args=(k * 100,)) for k in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    settle(session)

    assert writers and all(name.startswith("reed-") for name in writers), writers
    assert threading.main_thread().name not in writers


def test_i2_propagations_never_overlap():
    active = 0
    most = 0
    guard = threading.Lock()

    def slow(a: A) -> B:
        nonlocal active, most
        with guard:
            active += 1
            most = max(most, active)
        threading.Event().wait(0.002)
        with guard:
            active -= 1
        return B(a.value)

    flow = Flow()
    flow.add(slow, trigger_policy=TriggerPolicy.ANY_INPUT_CHANGED)
    session = flow.session(observability="silent")

    def client(offset: int) -> None:
        for i in range(10):
            session.feed(A(offset + i))
            session.push()

    threads = [threading.Thread(target=client, args=(k * 100,)) for k in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    settle(session)

    assert most == 1


def test_i2_a_propagation_sees_the_state_committed_before_it():
    seen: list[tuple[int, int | None]] = []
    holder: dict = {}

    def observe(a: A) -> B:
        before = holder["session"].repository.get_artifact_record(B)
        seen.append((a.value, before.value.value if before else None))
        return B(a.value)

    flow = Flow()
    flow.add(observe, trigger_policy=TriggerPolicy.ANY_INPUT_CHANGED)
    # Every push must be its own propagation: no merging (stage 3).
    flow.set_input_policy(A, InputPolicy.PRESERVE_ALL)
    session = flow.session(observability="silent")
    holder["session"] = session
    for i in range(5):
        session.feed(A(i))
        assert session.push() is True
    settle(session)

    assert seen == [(0, None), (1, 0), (2, 1), (3, 2), (4, 3)]
