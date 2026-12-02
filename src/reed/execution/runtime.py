"""
The thread and the event loop of a Reed 3 session.

Every `Session` owns one `ReedThread`: a daemon thread named
`reed-<first 8 characters of the execution id>` that runs an asyncio event
loop for the whole life of the session. The queue of events, the consumer
that runs the propagations, and the tasks of `async def` nodes all live on
this loop (docs/refactor/architectural_invariants.md, I-1 to I-3). The
application never touches the loop directly: it reaches the session through
`feed`, `push`, `snapshot`, the subscriptions and `close`, from any thread.

`stop()` ends the loop: the tasks still on it are cancelled and awaited, so
that none outlives the session (I-12), then the thread is joined.
"""

from __future__ import annotations

import asyncio
import threading
from typing import Callable


class ReedThread:
    """A daemon thread running one asyncio event loop until `stop()`."""

    def __init__(self, name: str) -> None:
        self.loop = asyncio.new_event_loop()
        self._started = threading.Event()
        self.thread = threading.Thread(target=self._run, name=name, daemon=True)
        self.thread.start()
        if not self._started.wait(10):
            raise RuntimeError("The thread of Reed did not start within 10 s.")

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.call_soon(self._started.set)
        try:
            self.loop.run_forever()
        finally:
            pending = [task for task in asyncio.all_tasks(self.loop) if not task.done()]
            for task in pending:
                task.cancel()
            if pending:
                self.loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            self.loop.run_until_complete(self.loop.shutdown_asyncgens())
            self.loop.close()

    @property
    def is_current(self) -> bool:
        """Whether the caller runs on this thread."""
        return threading.current_thread() is self.thread

    def call_soon(self, callback: Callable[[], object]) -> None:
        """Schedule `callback` on the loop, from any thread."""
        self.loop.call_soon_threadsafe(callback)

    def stop(self, timeout: float = 10.0, *, wait: bool = True) -> None:
        """Stop the loop, cancel what is left on it and join the thread.

        Called from the thread itself (a node or a task that closes its own
        session), or with `wait=False` (the finalizer of an abandoned
        session, which may run on any thread), the loop is asked to stop and
        the thread is not joined: it ends as soon as the current callback
        returns.
        """
        if not self.thread.is_alive():
            return
        if self.is_current or not wait:
            if not self.is_current:
                try:
                    self.loop.call_soon_threadsafe(self.loop.stop)
                except RuntimeError:  # the loop is already closed
                    pass
                return
            self.loop.stop()
            return
        try:
            self.loop.call_soon_threadsafe(self.loop.stop)
        except RuntimeError:  # the loop is already closed
            pass
        self.thread.join(timeout)
        if self.thread.is_alive():
            raise RuntimeError(f"The thread of Reed did not end within {timeout} s.")
