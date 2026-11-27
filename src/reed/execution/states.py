"""
The record of the states of a Reed 3 session, and the events that report it.

The contract of Reed 3 (Section 8) keeps four dimensions apart: the state of
a node, the state of an artifact, the admission of an input, and the state
of an external service (the last one is not Reed's: it is represented only
as artifacts that nodes commit). This module defines the values with which
a session reports the first three:

- `NodeState`, the state of a node;
- `NodeRecord`, what `Session.state(node)` returns;
- `StateChange`, the event delivered to the subscribers of
  `Session.on_state_change`: a transition of the state of a node, a change
  of admission of a type of input, the drop of an event or of a result, an
  error not attributable to a node, or the announcement of quiescence.

All of them are immutable, so they can be read from any thread.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Callable, Literal

from reed.composition.flow.input_policy import InputPolicy


class NodeState(Enum):
    """The state of a node in a session (the contract, Section 8)."""

    IDLE = "idle"
    """Never called in this session."""
    RUNNING = "running"
    """Called and not yet returned: a def node during its firing, an async def node while its task runs."""
    WAITING = "waiting"
    """Downstream of a node whose task is running: it may fire when its producers return."""
    RETURNED = "returned"
    """Its last call committed a value."""
    FAILED = "failed"
    """Its last call ended in an error or a time limit; its previous value, if any, stays."""
    CANCELLED = "cancelled"
    """Its last call was cancelled: overtaken by a newer call, rolled back with its superstep, or stopped by close()."""


@dataclass(frozen=True)
class NodeRecord:
    """
    The record of one node, as `Session.state(node)` returns it.

    `revision` is the version number of the last value the node committed
    (of any instance), or `None` if it never committed one. `error` is the
    error of its last call if that call failed, else `None`. `submission`
    is the number of the submission whose processing made the last
    transition.
    """

    node: Callable
    state: NodeState
    revision: int | None = None
    error: BaseException | None = None
    submission: int | None = None


StateChangeKind = Literal["node", "admission", "dropped", "error", "quiescent"]


@dataclass(frozen=True)
class StateChange:
    """
    One event delivered to the subscribers of `Session.on_state_change`.

    `kind` says what changed:

    - `"node"`: the state of `node` became `state` (with `error` when it
      failed);
    - `"admission"`: a push of `domain_type` would now be `admitted` or not
      (advisory, I-14);
    - `"dropped"`: an event or the result of a task was dropped (`detail`
      says why: overtaken, closed);
    - `"error"`: an error raised during a propagation that no node can be
      held for;
    - `"quiescent"`: the queue is empty and no node is running (I-11).

    `submission` is the number of the submission that caused the change
    (I-18); for `"quiescent"`, the number of the last submission processed.
    """

    kind: StateChangeKind
    submission: int | None = None
    node: Callable | None = None
    state: NodeState | None = None
    error: BaseException | None = None
    domain_type: type | None = None
    admitted: bool | None = None
    detail: str | None = None


@dataclass(frozen=True)
class PushAdmission:
    """
    What a push of `domain_type` would meet now, as `Session.can_push`
    returns it (Reed 3; the contract, Section 5; I-14).

    `affected` are the nodes potentially affected by the type: its consumers
    and every node downstream of them (what actually fires depends on
    values and eligibility). `running` are those of them with a task
    running now. `admitted` says whether a push would be admitted now, and
    `reason` why not ("closed", "busy", "queue full").

    Advisory: the state may change before the push; the decision that
    counts is taken atomically by `push()`.
    """

    domain_type: type
    policy: InputPolicy
    affected: tuple[Callable, ...]
    running: tuple[Callable, ...]
    admitted: bool
    reason: str | None = None


@dataclass(frozen=True)
class ArtifactState:
    """
    The state of one artifact, as `Session.artifact_state(Type)` returns it
    (Reed 3; the contract, Section 8; I-15).

    The three properties may hold together:

    - `committed`: the value is in the repository;
    - `current`: the revisions it records are the current revisions of its
      inputs (an external value, which records none, is current once
      committed);
    - `pending`: a call of its producer is running, or has ended and is not
      yet processed, to replace it.

    `revision` is its version number and `inputs` the revisions of the
    inputs it used, by type (empty for an external value).
    """

    domain_type: type
    committed: bool
    current: bool
    pending: bool
    revision: int | None = None
    inputs: "dict[type, int] | None" = None
