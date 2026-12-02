"""
Waiting for Reed in a script (Reed 3).

`session.push()` returns at once: Reed propagates on its own thread and
reports what happened by events. An application with a loop of its own (a
server, an interface) reacts to those events with `on_change` and
`on_state_change`. A script that reads the state right after a push waits
for the announcement of quiescence that follows it, as this helper does,
with the public events only:

- it subscribes to `on_state_change` once, before the first push, so that
  no announcement is missed;
- after a push, it reads the number of that submission from the execution
  trace (the `submitted` event that push records before it returns) and
  waits for a quiescence whose number is at least that one;
- it returns the errors of nodes reported in the meantime.

The examples use it to keep their narrative step by step. It is not part of
Reed.
"""

from __future__ import annotations

import threading


class Waiter:
    """Push and wait for the quiescence that follows, through events."""

    def __init__(self, session) -> None:
        self._session = session
        self._condition = threading.Condition()
        self._changes: list = []
        session.on_state_change(self._on_change)

    def _on_change(self, change) -> None:
        with self._condition:
            self._changes.append(change)
            self._condition.notify_all()

    def push(self, timeout: float = 5.0) -> list[BaseException]:
        """Push, wait until Reed is quiescent after it, return the errors reported."""
        with self._condition:
            start = len(self._changes)
        if not self._session.push():
            raise RuntimeError("push refused (the session is closed or its queue is full)")
        submission = next(
            event.submission
            for event in reversed(self._session.trace.events)
            if event.event_type == "submitted"
        )

        def quiescent() -> bool:
            return any(
                c.kind == "quiescent" and c.submission >= submission
                for c in self._changes[start:]
            )

        with self._condition:
            if not self._condition.wait_for(quiescent, timeout):
                raise TimeoutError(f"Reed was not quiescent within {timeout} s")
            errors = []
            for change in self._changes[start:]:
                if change.kind == "quiescent" and change.submission >= submission:
                    break
                if change.error is not None:
                    errors.append(change.error)
            return errors
