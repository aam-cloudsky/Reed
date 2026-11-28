"""
The dispatcher of notifications of a Reed 3 session (I-7, I-8).

Every notification of a session (a commit for the subscribers of
`on_change` and for the `on_output` of the producer, a change of state for
the subscribers of `on_state_change`) is put in one thread-safe queue, in
the order in which the consumer produced it, and delivered by one thread of
its own, `reed-notify-<execution id>`, one callback at a time:

- the path of propagation never waits for a callback: a slow callback
  delays only the notifications after it, never the queue of events;
- a callback may call feed and push: that only submits new events;
- an `async def` callback is run to its end on the loop of the dispatcher
  before the next notification, so the order is kept;
- an exception raised by a callback is appended to the list given at
  construction (`Session.callback_failures`) and delivery goes on.
"""

from __future__ import annotations

import asyncio
import inspect
import queue
import threading
from typing import Callable

_STOP = object()


class Dispatcher:
    """One thread delivering callbacks in order, isolating their failures."""

    def __init__(self, name: str, failures: list) -> None:
        self._queue: queue.SimpleQueue = queue.SimpleQueue()
        self._failures = failures
        self._stopped = False
        self.thread = threading.Thread(target=self._run, name=name, daemon=True)
        self.thread.start()

    def post(self, callback: Callable[[object], object], argument: object) -> None:
        """Queue one call of `callback(argument)`; never waits."""
        self._queue.put((callback, argument))

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        try:
            while True:
                item = self._queue.get()
                if item is _STOP:
                    return
                callback, argument = item
                try:
                    result = callback(argument)
                    if inspect.isawaitable(result):
                        loop.run_until_complete(result)
                except BaseException as exc:  # noqa: BLE001 -- isolate any callback failure (I-8)
                    self._failures.append(exc)
        finally:
            loop.close()

    def stop(self, timeout: float = 10.0, *, wait: bool = True) -> None:
        """Deliver what is queued, then end the thread.

        Called from a callback (the thread itself), or with `wait=False`, the
        thread is asked to end after what is queued and is not joined.
        """
        if self._stopped:
            return
        self._stopped = True
        self._queue.put(_STOP)
        if threading.current_thread() is self.thread or not wait:
            return
        self.thread.join(timeout)
