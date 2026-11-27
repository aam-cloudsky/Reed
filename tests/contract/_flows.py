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
