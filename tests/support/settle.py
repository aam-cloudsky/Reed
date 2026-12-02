"""
The helper with which the tests wait for Reed. Used by the tests only; it
is not part of the interface of Reed and must not become one.

In Reed 3, `push()` returns at once (True if Reed took the submission) and
the propagation runs on the thread of Reed. A test that reads the state
after a push must wait until the work of that push is done. This helper
waits using only events of the public contract:

- it subscribes once per session to `on_state_change`, before the first
  push, so that no event is missed;
- after the push, it reads the number of the submission from the
  execution trace (the `submitted` event that push records before it
  returns) and waits for the announcement of quiescence that follows that
  number;
- it raises the first error of a node reported in the meantime, so that
  `pytest.raises` around a push keeps working.

On Reed 2 (no `on_state_change`), push is synchronous and raises by
itself, so the helper only calls it.
"""

from __future__ import annotations

import threading
import weakref

DEFAULT_TIMEOUT = 5.0


class _Waiter:
    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._changes: list = []

    def listen(self, change) -> None:
        with self._condition:
            self._changes.append(change)
            self._condition.notify_all()

    def mark(self) -> int:
        with self._condition:
            return len(self._changes)

    def wait(self, start: int, submission: int, timeout: float, raise_errors: bool = True) -> None:
        def settled() -> bool:
            return any(
                change.kind == "quiescent" and change.submission >= submission
                for change in self._changes[start:]
            )

        with self._condition:
            if not self._condition.wait_for(settled, timeout):
                raise TimeoutError(
                    f"Reed did not become quiescent after submission {submission} "
                    f"within {timeout} s"
                )
            for change in self._changes[start:]:
                if change.kind == "quiescent" and change.submission >= submission:
                    break
                if raise_errors and change.error is not None:
                    raise change.error


_waiters: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_lock = threading.Lock()


def _waiter_for(session) -> _Waiter:
    with _lock:
        waiter = _waiters.get(session)
        if waiter is None:
            waiter = _waiters[session] = _Waiter()
            session.on_state_change(waiter.listen)
        return waiter


def _last_submission(session) -> int:
    for event in reversed(session.trace.events):
        if event.event_type == "submitted":
            return event.submission
    raise AssertionError("push() returned True but recorded no submission")


def push_and_settle(session, timeout: float = DEFAULT_TIMEOUT) -> None:
    """Push, then wait until the work of this submission is done.

    Raises the first error of a node reported while waiting, so that
    `pytest.raises` around a push keeps working.
    """
    if not hasattr(session, "on_state_change"):  # Reed 2: push is synchronous and raises
        session.push()
        return
    waiter = _waiter_for(session)  # subscribed before the push: no event is missed
    start = waiter.mark()
    assert session.push() is True, "push refused"
    waiter.wait(start, _last_submission(session), timeout)


def settle(session, timeout: float = DEFAULT_TIMEOUT) -> None:
    """Wait until the session is quiescent after every submission made so far.

    For tests that push from another thread or from a callback and then
    need the result. Uses the same events as push_and_settle, and relies on
    the subscription made when the session was created (tests/conftest.py),
    so that no announcement is missed. Errors are not raised here.
    """
    if not hasattr(session, "on_state_change"):
        return
    waiter = _waiter_for(session)
    submitted = [e.submission for e in session.trace.events if e.event_type == "submitted"]
    if not submitted:
        return
    waiter.wait(0, submitted[-1], timeout, raise_errors=False)
