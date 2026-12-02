"""Small flows shared by the contract tests of Reed 3 (tests/contract)."""

from __future__ import annotations

import threading
from dataclasses import dataclass

from reed import Flow, TriggerPolicy


@dataclass(frozen=True)
class A:
    value: int


@dataclass(frozen=True)
class B:
    value: int


@dataclass(frozen=True)
class C:
    value: int


@dataclass(frozen=True)
class D:
    value: int


def plus_one(a: A) -> B:
    return B(a.value + 1)


def double(a: A) -> C:
    return C(a.value * 2)


def chain_and_fork() -> Flow:
    """A -> B (A + 1) and A -> C (2 A): every complete state has B = A + 1 and C = 2 A."""
    flow = Flow()
    flow.add(plus_one, trigger_policy=TriggerPolicy.ANY_INPUT_CHANGED)
    flow.add(double, trigger_policy=TriggerPolicy.ANY_INPUT_CHANGED)
    return flow


def reed_threads() -> list[threading.Thread]:
    """The threads of Reed alive now (named reed-...)."""
    return [t for t in threading.enumerate() if t.name.startswith("reed-")]


class FakeService:
    """
    A fake external service for the tests of async def nodes: every call
    waits until the test releases it, by its number, with a value or an
    error. Calls are numbered from 1 in the order they start.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._gates: dict[int, threading.Event] = {}
        self._outcomes: dict[int, tuple[object, BaseException | None]] = {}
        self.started: list[int] = []
        self.cancelled: list[int] = []

    def _gate(self, n: int) -> threading.Event:
        with self._lock:
            return self._gates.setdefault(n, threading.Event())

    async def call(self, payload: object) -> object:
        import asyncio

        with self._lock:
            n = len(self.started) + 1
            self.started.append(n)
        gate = self._gate(n)
        try:
            while not gate.is_set():
                await asyncio.sleep(0.001)
        except asyncio.CancelledError:
            self.cancelled.append(n)
            raise
        value, error = self._outcomes[n]
        if error is not None:
            raise error
        return value if value is not None else payload

    def release(self, n: int, value: object = None, error: BaseException | None = None) -> None:
        self._outcomes[n] = (value, error)
        self._gate(n).set()

    def wait_started(self, count: int, timeout: float = 5.0) -> None:
        import time

        end = time.monotonic() + timeout
        while len(self.started) < count:
            if time.monotonic() > end:
                raise TimeoutError(f"only {len(self.started)} calls started")
            time.sleep(0.001)


def wait_until(predicate, timeout: float = 5.0) -> None:
    import time

    end = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > end:
            raise TimeoutError("condition not met")
        time.sleep(0.001)
