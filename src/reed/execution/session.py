"""
Session: one concrete execution of a `Flow` (Reed 3, the asynchronous engine).

    flow = Flow()
    flow.add(...)
    session = flow.session()             # starts the thread and the loop of Reed
    session.on_change(Result, show)      # subscribe first
    session.feed(value)                  # stage a value
    session.push()                       # True at once: the event is in the queue
    snapshot = session.snapshot()        # the state of the last completed propagation
    session.close()

A `Session` owns everything specific to one execution, never shared with
another `Session` of the same `Flow`: its repository (`ArtifactRepository`,
the single source of truth for committed values), one `NodeSession` per
node (node memory and last output), the freshness bookkeeping that decides
which nodes fire, the staged operations, its queue of events, the record of
the states of its nodes, its subscriptions, and its observability state
(trace, recordings, provenance). It owns two threads: the thread of Reed,
`reed-<execution id>`, which runs an asyncio event loop with the queue and
its consumer, and the dispatcher of notifications, `reed-notify-<execution
id>`. Both start with the session and end with `close()`.

Contract (docs/refactor/architectural_invariants.md, I-1 to I-20)
-----------------------------------------------------------------
- **Staged input.** `feed()`, `feed_instances()` and `remove_instance()`
  only stage an operation keyed by (domain type, instance); the last
  operation on a key wins. Each call is atomic; the staging is shared by
  all threads (I-19).
- **Push.** `push()` takes the staged operations and admits them as one
  event of the queue, atomically, and returns True at once; it returns
  False, leaving them staged, if the session is closed or the queue is full
  (I-4). Every admitted push gets a submission number, carried by every
  event it causes (I-18). push may be called from any thread, a node or a
  callback included.
- **Consumer.** One consumer on the thread of Reed takes one event at a
  time and runs one propagation for it; it is the only writer of the
  repository, and propagations never overlap (I-1, I-2).
- **Supersteps.** A propagation runs the affected nodes in supersteps until
  no node has pending freshness, as a push of Reed 2. Workers of one
  superstep read the state committed before it; their outputs are committed
  together at the superstep barrier. A node runs at most once per
  propagation.
- **Failure.** If a worker raises, or returns a value whose type is not its
  declared output type, nothing from that superstep is committed and the
  node memories touched by it are restored. Supersteps committed earlier in
  the same propagation stay committed. The node is recorded as failed with
  its error, reported by events; the error never leaves the thread of Reed,
  and the consumer goes on (I-11).
- **Triggering and sampled inputs.** A `Sampled` input is required to call
  the node but its arrival never fires the node by itself; `TriggerPolicy`
  decides eligibility over triggering inputs only.
- **Snapshot.** `snapshot()` returns the state published at the end of the
  last completed propagation, never a partial one (I-6).
- **Notifications.** Every commit is notified to the `on_output` of its
  producer and to the subscribers of `on_change`, and every change of state
  to the subscribers of `on_state_change`, by one dispatcher, in order,
  outside the path of propagation; a failing callback is recorded in
  `callback_failures` (I-7, I-8). The notifications of a propagation are
  handed to the dispatcher after its snapshot is published, so a callback
  finds in `snapshot()` at least the state that notified it.
- **Quiescence.** When the queue is empty and no node is running, Reed
  announces quiescence with the number of the last submission processed
  (I-11). Quiescence says nothing about success.
- **Duration.** A def node must be fast; a firing above `slow_firing_limit`
  is reported, never interrupted (I-10).
- **Closing.** `close()` refuses new pushes, drops the events still queued,
  cancels the tasks, ends the loop and its threads (I-12). A session is a
  context manager: `with flow.session() as session:` closes it at the end of
  the block. The threads hold no reference to the session; one collected
  without `close()` emits a `ResourceWarning` and ends its threads.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable

import asyncio
import functools
import logging
import threading
import time
import types
import typing
import uuid
import warnings
import weakref
from pathlib import Path

from reed.composition.flow.trigger_policy import TriggerPolicy
from reed.composition.node.artifact_descriptor import InputRole
from reed.execution.node_session import NodeSession
from reed.execution.propagation import PropagationPlan
from reed.execution.notifications import Dispatcher
from reed.execution.runtime import ReedThread
from reed.composition.flow.input_policy import InputPolicy
from reed.execution.states import (
    ArtifactState,
    NodeRecord,
    NodeState,
    PushAdmission,
    StateChange,
)
from reed.execution.snapshot import Snapshot
from reed.observability.identity import NodeExecutionIdentity
from reed.observability.provenance import ProvenanceEvent
from reed.observability.trace import ExecutionTrace, TraceEvent, TraceEventType
from reed.observability.presentation import (
    PresentationPolicy,
    resolve_presentation_policy,
)
from reed.observability.presenter import build_presenter
from reed.observability.storage import (
    CSVProvenanceStore,
    CSVRecordingStore,
    ProvenanceStore,
    RecordingStore,
    merge_discovered_instruments,
    write_manifest,
)
from reed.execution.artifact_record import ArtifactOrigin, ArtifactRecord, ArtifactVersion
from collections import deque
from collections.abc import Mapping
from reed.execution.instance_key import InstanceKey
from reed.synchronization.artifact_repository import ArtifactRepository
from reed.transportation.bus import Bus

_logger = logging.getLogger("reed")

if TYPE_CHECKING:
    from reed.composition.flow.flow_composition import Flow
    from reed.composition.flow.flow_node import FlowNode
    from reed.composition.node.artifact_descriptor import ArtifactDescriptor


def _runtime_classes(declared: object) -> "tuple[type, ...] | None":
    """
    The classes a value of the annotation `declared` may have at run time,
    or `None` when the annotation cannot be checked (issue #34). Generic
    aliases check their origin (`list[int]` -> `list`); unions check each
    member; `None` stands for `NoneType`.
    """
    if declared is None:
        return (type(None),)
    origin = typing.get_origin(declared)
    if origin in (typing.Union, types.UnionType):
        classes: list[type] = []
        for member in typing.get_args(declared):
            member_classes = _runtime_classes(member)
            if member_classes is None:
                return None
            classes.extend(member_classes)
        return tuple(classes)
    if origin is typing.Annotated:
        return _runtime_classes(typing.get_args(declared)[0])
    candidate = origin if origin is not None else declared
    return (candidate,) if isinstance(candidate, type) else None


def _check_output_type(flow_node: "FlowNode", value: object) -> None:
    """
    Reject a node result whose type is not the declared output type
    (issue #34). Reed stores a value under its exact type, so a value of
    another type, a subclass included, would be committed where no
    consumer looks for it. The check is exact for the same reason.
    """
    declared = flow_node.produced_artifact.domain_type
    classes = _runtime_classes(declared)
    if classes is None or type(value) in classes:
        return
    raise TypeError(
        f"Node {flow_node.definition.function.__qualname__!r} is declared to "
        f"return {getattr(declared, '__name__', declared)!s} but returned a "
        f"value of type {type(value).__name__!r}: {value!r}"
    )


@dataclass(frozen=True)
class _StagedFiring:
    """One worker's result, held until the superstep barrier (issue #31)."""

    flow_node: "FlowNode"
    instance: InstanceKey
    identity: NodeExecutionIdentity
    value: object
    used_events: "tuple[ProvenanceEvent, ...]"
    dependencies: "dict[type, ArtifactVersion] | None" = None
    dependency_instances: "dict[type, InstanceKey] | None" = None


@dataclass(frozen=True)
class _TaskStart:
    """
    The firing of an async def node, decided in a superstep and started at
    its barrier (Reed 3, S11): the task is created only if the superstep
    commits, with the values of the inputs of that moment.
    """

    flow_node: "FlowNode"
    instance: InstanceKey
    identity: NodeExecutionIdentity
    call_kwargs: "dict[str, object]"
    used_events: "tuple[ProvenanceEvent, ...]"
    depth: int
    dependencies: "dict[type, ArtifactVersion] | None" = None
    dependency_instances: "dict[type, InstanceKey] | None" = None


@dataclass(eq=False)
class _Firing:
    """One running task of an async def node, numbered per (node, instance)."""

    flow_node: "FlowNode"
    instance: InstanceKey
    number: int
    identity: NodeExecutionIdentity
    used_events: "tuple[ProvenanceEvent, ...]"
    submission: "int | None"
    cancellable: bool
    depth: int
    start_time: float
    dependencies: "dict[type, ArtifactVersion] | None" = None
    dependency_instances: "dict[type, InstanceKey] | None" = None
    task: "asyncio.Task | None" = None
    overtaken: bool = False


@dataclass(frozen=True)
class _ResultEvent:
    """
    The end of a task, as an event of the queue (Reed 3, I-3): a value, an
    error, or a cancellation. It carries the submission that started the
    task (I-18).
    """

    firing: _Firing
    outcome: str  # "value", "failed" or "cancelled"
    value: object = None
    error: "BaseException | None" = None
    duration: float = 0.0

    @property
    def submission(self) -> "int | None":
        return self.firing.submission


async def _run_task(start: _TaskStart) -> object:
    """
    The task of one firing of an async def node: call the node with the
    values it was started with (I-3), within the time limit of the node, if
    it has one (stage 3). When the limit passes, the call is cancelled and
    the task fails with `TimeoutError`. A module function, so that a running
    task holds no reference to its session (correction F3).
    """
    call = start.flow_node.definition.function(**start.call_kwargs)
    limit = start.flow_node.timeout
    if limit is None:
        return await call
    try:
        return await asyncio.wait_for(call, limit)
    except TimeoutError:
        raise TimeoutError(
            f"{start.flow_node.node_id} passed its time limit of {limit} s"
        ) from None


def _drain_session(session_ref: "weakref.ref[Session]") -> None:
    """Run the consumer of a session, if it still exists (correction F3)."""
    session = session_ref()
    if session is not None:
        session._drain()


def _task_done(session_ref: "weakref.ref[Session]", firing: "_Firing", task: "asyncio.Task") -> None:
    """Hand the end of a task to its session, if it still exists (correction F3)."""
    session = session_ref()
    if session is not None:
        session._on_task_done(firing, task)


def _finalize_session(reed_thread: ReedThread, dispatcher: Dispatcher, execution_id: str) -> None:
    """
    Called when a session is collected without close() (correction F3): warn,
    as Python does for an unclosed file, and end its threads. It never waits
    for them, since it may run on one of them; the loop cancels its tasks as
    it ends.
    """
    warnings.warn(
        f"unclosed Session {execution_id}: use 'with flow.session() as session:' "
        "or call session.close()",
        ResourceWarning,
        stacklevel=2,
    )
    reed_thread.stop(wait=False)
    dispatcher.stop(wait=False)


@dataclass(frozen=True)
class _InputEvent:
    """
    One admitted push: its submission number, the operations it took, and
    what the policies of its types allow (Reed 3, stage 3): `mergeable` if
    every type is LATEST_WINS (a later push of the same types may be merged
    into it while it waits), `cancellable` if no type is PRESERVE_ALL (its
    firings may overtake, and be overtaken by, other latest-wins firings).
    """

    submission: int
    operations: "dict[tuple[type, InstanceKey], tuple[str, object]]"
    types: frozenset = frozenset()
    mergeable: bool = False
    cancellable: bool = True


class Session:
    """
    One concrete execution of a `Flow`; see the module docstring for the
    contract. Created by `Flow.session()`.
    """

    def __init__(
        self,
        flow: Flow,
        *,
        storage_root: str | None = None,
        observability: "str | PresentationPolicy | None" = None,
        queue_size: int = 1000,
        slow_firing_limit: float = 0.05,
    ) -> None:
        if queue_size < 1:
            raise ValueError("queue_size must be a positive integer.")
        if slow_firing_limit <= 0:
            raise ValueError("slow_firing_limit must be a positive number of seconds.")
        # Reed 3 (I-10): a def node runs inline on the thread of Reed and
        # must be fast. Every firing is measured; one above this limit, in
        # seconds, is reported (a warning on the logger "reed" and a "slow"
        # event in the trace), never interrupted.
        self._slow_firing_limit = slow_firing_limit
        self._flow = flow
        self._repository = ArtifactRepository(bus=Bus.create())
        self._node_sessions: dict[FlowNode, NodeSession] = {}
        # Milestone O1, Slice O1b/O1e: observability identity. `execution_id`
        # is minted once per Session instance; `_execution_seq_counter` is
        # incremented once per node_execution_id minted (Section 13.1 --
        # deterministic observation order, never causality), scoped to
        # this one execution_id.
        self._execution_id: str = str(uuid.uuid4())
        self._execution_seq_counter: int = 0

        # Milestone O3: durable storage is opt-in via `storage_root`
        # (docs/refactor/observability_implementation_state.md's O3a-e entry
        # records this as a deliberate default -- omitting `storage_root`
        # keeps Recordings in-memory only, exactly as Milestone O2 left
        # them, so every existing caller of `Flow.session()`/`Session(flow)` is
        # completely unaffected and no test or script silently starts
        # writing files to disk).
        self._recording_store: RecordingStore | None = None
        self._provenance_store: ProvenanceStore | None = None
        self._storage_root: Path | None = None
        if storage_root is not None:
            root = Path(storage_root)
            self._storage_root = root
            write_manifest(
                root, execution_id=self._execution_id, flow_id=flow.flow_id
            )
            # Milestone O7, Slice O7i: instruments.json is no longer
            # written up front from prospectively declared Instruments --
            # there is nothing to write yet at Session-construction time.
            # `.record_discovered_instruments(...)` merges bindings in as
            # NodeSessions discover them during execution.
            run_dir = root / "runs" / self._execution_id
            self._recording_store = CSVRecordingStore(run_dir / "recordings.csv")
            self._provenance_store = CSVProvenanceStore(run_dir / "provenance.csv")
        self.callback_failures: list[BaseException] = []
        # Slice 2I: per-(Session, FlowNode) join-state bookkeeping for the
        # cascade's TriggerPolicy eligibility check -- see module
        # docstring's "Multi-input joins" section. `_last_known_values`
        # holds the last committed value observed for each consumed
        # domain type ever seen for a FlowNode (needed to build a join's
        # full call-argument set once eligible); `_fresh_since_last_firing`
        # holds the subset of consumed types that have received a value
        # since that FlowNode's last firing (used only to evaluate
        # ALL_INPUTS_CHANGED's "every input is fresh" condition, and reset
        # after each firing).
        self._last_known_values: dict[FlowNode, dict[InstanceKey, dict[type, object]]] = {}
        self._fresh_since_last_firing: dict[FlowNode, dict[InstanceKey, set[type]]] = {}

        # Milestone O5, Slice O5a: Level 1 Execution Trace -- an
        # in-memory ring buffer, not required to be durable (design
        # record Section 11.1). Always constructed (unlike
        # recording_store/provenance_store, which are opt-in via
        # `storage_root`): Level 1 has no durability contract to opt in
        # to, so there is no existing-caller behavior to protect by
        # defaulting it off.
        self._trace = ExecutionTrace()
        # Issue #34: feed()/feed_instances()/remove_instance() only stage an
        # operation here, keyed by (domain type, instance); the last
        # operation on a key wins. Reed 3 (I-4, I-19): push() takes the whole
        # dictionary and admits it as one event of the queue, in one atomic
        # step under `_pending_lock`; the same lock guards the queue, the
        # submission counter and the closing flag. Each call of feed and
        # push is atomic; the staging is shared by all threads.
        self._pending: dict[tuple[type, InstanceKey], tuple[str, object]] = {}
        self._pending_lock = threading.Lock()
        # Reed 3: the queue of events, consumed one at a time on the thread
        # of Reed by `_drain` (I-1, I-2). `_submission_counter` numbers the
        # admitted pushes (I-18); `_current_submission` is the number of the
        # event being processed, carried by every event it causes.
        self._queue_size = queue_size
        # Correction F4: the bound counts only the pushes waiting in the
        # queue; the results of tasks cannot be refused and do not count.
        self._queued_inputs = 0
        self._events: deque[_InputEvent] = deque()
        self._submission_counter = 0
        self._current_submission: int | None = None
        self._last_processed = 0
        self._drain_scheduled = False
        self._closed = False
        # Reed 3: the record of node states (`state(node)`) and the
        # subscriptions. The records are immutable and replaced whole, so
        # they can be read from any thread; the tuples of subscribers are
        # replaced whole under `_subscribe_lock`.
        self._node_records: dict[FlowNode, NodeRecord] = {}
        # Reed 3, stage 2: tasks of async def nodes. Every firing of a
        # (node, instance) gets the next number; results are committed in
        # that order (I-20), a result arriving before its turn is held.
        # `_displayed` is the last state reported per node: RUNNING while a
        # task of the node runs, WAITING while a task upstream of it runs,
        # else the state of its last call.
        self._firing_numbers: dict[tuple[FlowNode, InstanceKey], int] = {}
        self._next_to_commit: dict[tuple[FlowNode, InstanceKey], int] = {}
        self._held_results: dict[tuple[FlowNode, InstanceKey], dict[int, _ResultEvent]] = {}
        self._open_firings: dict[tuple[FlowNode, InstanceKey], dict[int, _Firing]] = {}
        self._running_tasks: dict[FlowNode, int] = {}
        # Tasks started whose end has not been processed yet, per node: the
        # chain stays busy for admission until the result is committed.
        self._unfinished: dict[FlowNode, int] = {}
        self._unfinished_keys: dict[tuple[FlowNode, InstanceKey], int] = {}
        # Correction F2: the outcome of the last call of each (node,
        # instance), and the consumers that require current inputs and are
        # blocked now, with the reason.
        self._last_outcome: dict[tuple[FlowNode, InstanceKey], NodeState] = {}
        self._blocked: dict[tuple[FlowNode, InstanceKey], str] = {}
        self._tasks_running = 0
        self._displayed: dict[FlowNode, tuple[NodeState, str | None]] = {}
        self._ancestors: dict[FlowNode, frozenset] = {}
        self._ancestors_size = -1
        # Stage 3: whether the event being processed lets a newer firing
        # cancel an older task (latest wins); the types of the input event
        # being processed (for admission); the last admission reported per
        # type with a declared policy; the chains of the types.
        self._current_cancellable = True
        self._processing_types: frozenset = frozenset()
        self._admissions: dict[type, bool] = {}
        self._admission_lock = threading.Lock()
        self._chains: dict[type, tuple] = {}
        self._chains_size = -1
        # Reed 3 (I-6): the snapshot published at the end of the last
        # completed propagation. Replacing one reference is atomic, so
        # snapshot() can return it from any thread.
        self._published: Snapshot = Snapshot({})
        # Reed 3 (correction F1): the notifications produced by a propagation
        # are held until its snapshot is published.
        self._holding_notifications = False
        self._held_notifications: list = []
        self._reported_error: BaseException | None = None
        self._subscribe_lock = threading.Lock()
        self._state_subscribers: tuple[Callable[[StateChange], object], ...] = ()
        self._change_subscribers: dict[type, tuple[Callable[[Any], object], ...]] = {}

        # Milestone O7, Slice O7d: the terminal presentation layer is a
        # pure *consumer* of the identity/trace/recording data above --
        # constructing it here, after `self._trace` exists, changes
        # nothing about what Reed observes or persists (Recordings/
        # Provenance/Execution Trace collection above is entirely
        # unaffected by `observability=`). `resolve_presentation_policy`
        # compiles a preset name / PresentationPolicy / None into one
        # `PresentationPolicy`; `build_presenter` turns that into a
        # renderer (or `NullPresenter`, a total no-op, for `silent`).
        self._presentation_policy = resolve_presentation_policy(observability)
        self._presenter = build_presenter(self._presentation_policy)

        # Reed 3: the session owns a thread running an asyncio event loop
        # for its whole life (docs/refactor/architectural_invariants.md, I-1
        # to I-3, I-12), and a dispatcher of notifications with a thread of
        # its own (I-7, I-8). Both are started here and ended by close().
        self._dispatcher = Dispatcher(
            f"reed-notify-{self._execution_id[:8]}", self.callback_failures
        )
        self._reed_thread = ReedThread(f"reed-{self._execution_id[:8]}")
        # Correction F3: the threads hold no reference to the session, so an
        # abandoned session can be collected; this finalizer then warns and
        # ends them. close() detaches it.
        self._finalizer = weakref.finalize(
            self, _finalize_session, self._reed_thread, self._dispatcher, self._execution_id
        )
        self._finalizer.atexit = False

    @property
    def flow(self) -> Flow:
        """The `Flow` that created this `Session` via `Flow.session()`."""
        return self._flow

    @property
    def execution_id(self) -> str:
        """
        This `Session`'s observability identity (Milestone O1, Slice O1b;
        docs/refactor/observability_goals.md Section 3): a uuid4 minted once in
        `__init__`, identifying this one concrete execution instance.
        Distinct from `flow_id`, which identifies the logical `Flow`
        definition this `Session` was created from, not this particular
        execution of it.
        """
        return self._execution_id

    @property
    def recording_store(self) -> "RecordingStore | None":
        """
        This `Session`'s `RecordingStore` (Milestone O3), or `None` if this
        `Session` was created with no `storage_root` -- Recordings then stay
        in-memory only (`NodeSession.recordings`), exactly as Milestone
        O2 left them.
        """
        return self._recording_store

    @property
    def provenance_store(self) -> "ProvenanceStore | None":
        """This `Session`'s `ProvenanceStore` (Milestone O4), or `None` -- see `.recording_store`."""
        return self._provenance_store

    def record_discovered_instruments(
        self,
        *,
        node_id: str,
        node_name: str,
        instruments: "list[type]",
    ) -> None:
        """
        Merge newly-discovered Instrument bindings for `node_id` into
        this Flow's `instruments.json` manifest (Milestone O7, Slice
        O7i). Called from `NodeSession.flush_recordings(...)` -- see
        that method's docstring for why this stays proportional to
        genuinely new bindings, not once per `ctx.record(...)` call.
        A no-op if this Session has no `storage_root` configured.
        """
        if self._storage_root is None:
            return
        merge_discovered_instruments(
            self._storage_root,
            flow_id=self._flow.flow_id,
            node_id=node_id,
            node_name=node_name,
            instruments=[
                (
                    instrument.instrument_name(),
                    instrument.kind.value,
                    instrument.unit,
                    instrument.description,
                )
                for instrument in instruments
            ],
        )

    @property
    def presenter(self):
        """This `Session`'s terminal `Presenter` (Milestone O7, Slice O7d)."""
        return self._presenter

    @property
    def presentation_policy(self) -> PresentationPolicy:
        """
        This `Session`'s compiled terminal `PresentationPolicy` (Milestone O7,
        Slice O7d) -- read-only; set once via `Flow.session(observability=...)`.
        """
        return self._presentation_policy

    @property
    def trace(self) -> ExecutionTrace:
        """
        This `Session`'s Level 1 Execution Trace (Milestone O5, Slice O5a): an
        in-memory ring buffer of `TraceEvent`s recording which Node fired,
        in what order, correlated by the same identity Recordings/
        Provenance use. Not durable -- see `docs/refactor/observability_design.md`
        Section 11.1 and `reed.observability.trace.ExecutionTrace`.
        """
        return self._trace

    @property
    def flow_id(self) -> str:
        """
        The observability identity of the `Flow` that created this `Session`
        (Milestone O1, Slice O1b) -- a passthrough to `self.flow.flow_id`.
        See `Flow.flow_id` for the derivation and its stability
        guarantees.
        """
        return self._flow.flow_id

    @property
    def repository(self) -> ArtifactRepository:
        """
        This `Session`'s own repository instance.

        Backed directly by `ArtifactRepository` for this migration stage (Slice 2A
        follow-up; docs/history/refactor_priority_order.md's Slice 2A row).
        Every `Session` constructs its own `Bus` + `ArtifactRepository` pair, so two
        `Session`s -- even from the same `Flow` -- never share repository
        state or repository identity.
        """
        return self._repository

    def _commit(
        self,
        value: object,
        *,
        origin: "ArtifactOrigin",
        producer: "NodeSession | None" = None,
        instance: "InstanceKey | None" = None,
        dependencies: "dict[type, ArtifactVersion] | None" = None,
        dependency_instances: "dict[type, InstanceKey] | None" = None,
    ) -> "ArtifactRecord":
        """
        The one shared commit operation (Slice 22D,
        docs/refactor/session_snapshot_decision.md section 6 "Unified
        versioning and ArtifactOrigin"; architectural invariants #10,
        #27, #28).

        Both real commit paths route through here instead of two
        parallel implementations: `NodeSession.wrap()` (this slice)
        calls it with `origin=ArtifactOrigin.NODE, producer=<that
        NodeSession>`; the not-yet-implemented `Session.feed()` (Slice
        22E) will call it with `origin=ArtifactOrigin.EXTERNAL,
        producer=None`.

        Reads `self.repository.get_artifact_record(type(value))`. If a
        record already exists for that domain type, advances it in
        place (`ArtifactRecord.advance(...)`, Slice 22C) and returns
        that *same* object -- so the next version for a type is always
        derived from that type's *current* `ArtifactRecord` in the
        repository (invariant #28), never from a private, per-node or
        per-type running counter. If absent, constructs a fresh
        `ArtifactRecord` holding `value` and advances its (freshly
        default-constructed, pending) provenance exactly once --
        `ArtifactVersion.pending()` (0) -> `.next()` == `.initial()`
        (1) -- via the same `ArtifactProvenance.advance(...)` mechanic
        `ArtifactRecord.advance()` itself uses, so a first commit here
        is byte-identical to a first commit via the in-place path: same
        version (`ArtifactVersion.initial()`), same `origin`, same
        `producer`, same empty `dependencies`. Stores the new record via
        `self.repository.set_artifact_record(...)` and returns it.
        """
        # Reed 3, S17: an external value records no dependencies; a value of
        # a node records the revisions of the inputs it used.
        if origin is ArtifactOrigin.EXTERNAL:
            dependencies, dependency_instances = {}, {}
        existing = self._repository.get_artifact_record(type(value), instance=instance)
        if existing is not None:
            existing.advance(
                value,
                origin=origin,
                producer=producer,
                dependencies=dependencies,
                dependency_instances=dependency_instances,
            )
            return existing

        record = ArtifactRecord(value=value)
        record.provenance.advance(
            origin=origin,
            producer=producer,
            dependencies=dependencies,
            dependency_instances=dependency_instances,
        )
        self._repository.set_artifact_record(record, instance=instance)
        return record

    def feed(self, value: object) -> None:
        """
        Stage an externally supplied domain value for the next `push()`
        (issue #34).

        Nothing is committed here: the value is held, keyed by its domain
        type, until the next `push()` applies it (see `_apply_feed`).
        Feeding the same type again before that `push()` replaces the
        staged value: the last value wins and there is no queue. A value fed
        while a `push()` is running (from a node function, from an
        `on_output` callback or from another thread) is not seen by that
        `push()`; the next `push()` propagates it. `snapshot()` does not show
        staged values.
        """
        self._stage((type(value), InstanceKey.singleton()), ("feed", value))

    def _stage(self, key: "tuple[type, InstanceKey]", operation: "tuple[str, object]") -> None:
        """Record `operation` for `key`; the last operation on a key wins."""
        with self._pending_lock:
            self._pending.pop(key, None)
            self._pending[key] = operation

    def _apply_pending(self) -> None:
        """
        Take the staged operations and apply them on the calling thread,
        without propagating. Used only by tests of the staging (issue #34);
        it must never be called while the session processes an event.
        """
        with self._pending_lock:
            pending, self._pending = self._pending, {}
        self._apply_operations(pending)

    def _apply_operations(
        self, pending: "dict[tuple[type, InstanceKey], tuple[str, object]]"
    ) -> None:
        """Apply the operations of one input event, in staging order (issue #34)."""
        for (domain_type, instance), (kind, value) in pending.items():
            if kind == "feed":
                self._apply_feed(value)
            elif kind == "feed_instance":
                self._apply_feed_instance(instance, value)
            else:
                self._apply_remove(domain_type, instance)

    def _apply_feed(self, value: object) -> None:
        """
        Commit one staged `feed()` value; called by `push()` before it
        plans propagation (issue #34).

        `feed` is modeled as a node whose function is the identity: the
        value is recorded as an arrival at every consuming `FlowNode`
        (`_record_input`; a `Sampled` consumer gets the value but no
        freshness), committed with `ArtifactOrigin.EXTERNAL`, traced, given
        a `generated` provenance event, and dispatched to the `on_output` of
        the type's declared producer, if any. It never fires a node itself.
        """
        domain_type = type(value)

        for flow_node in self._flow.dependency_graph.ordered_consumers_of(domain_type):
            self._record_input(flow_node, domain_type, value)

        record = self._commit(value, origin=ArtifactOrigin.EXTERNAL, producer=None)

        self._execution_seq_counter += 1
        identity = NodeExecutionIdentity(
            execution_id=self._execution_id,
            flow_id=self.flow_id,
            node_id=self._artifact_id(domain_type),
            node_execution_id=str(uuid.uuid4()),
            execution_seq=self._execution_seq_counter,
        )

        self._record_trace_event("node_finished", identity)
        self._emit_generated_provenance_event(record, identity)

        self._notify_commit(record.value)

    def feed_instances(self, values: "Mapping[InstanceKey, object]") -> None:
        """
        Stage several instances of the same domain type for the next
        `push()` (issues #31, #34).

        `values` maps each `InstanceKey` to its value. Every value must have
        the same domain type; otherwise `TypeError` is raised immediately and
        nothing is staged. An empty mapping is a no-op. Each instance is
        staged like `feed()` stages a single value: the last operation on a
        (type, instance) key wins, and the next `push()` commits it (see
        `_apply_feed_instance`).
        """
        if not values:
            return

        domain_types = {type(value) for value in values.values()}
        if len(domain_types) > 1:
            raise TypeError(
                "feed_instances() commits exactly one domain type per "
                f"call, got {sorted(t.__name__ for t in domain_types)}. "
                "Call feed_instances() once per domain type instead."
            )
        domain_type = next(iter(domain_types))

        # One call is atomic (I-19): every instance is staged under one lock.
        with self._pending_lock:
            for instance, value in values.items():
                key = (domain_type, instance)
                self._pending.pop(key, None)
                self._pending[key] = ("feed_instance", value)

    def _apply_feed_instance(self, instance: "InstanceKey", value: object) -> None:
        """Commit one staged `feed_instances` value (see `feed_instances`)."""
        domain_type = type(value)
        for flow_node in self._flow.dependency_graph.ordered_consumers_of(domain_type):
            self._record_input(flow_node, domain_type, value, instance=instance)

        record = self._commit(
            value, origin=ArtifactOrigin.EXTERNAL, producer=None, instance=instance
        )

        self._execution_seq_counter += 1
        identity = NodeExecutionIdentity(
            execution_id=self._execution_id,
            flow_id=self.flow_id,
            node_id=self._artifact_id(domain_type),
            node_execution_id=str(uuid.uuid4()),
            execution_seq=self._execution_seq_counter,
            instance_id=self._instance_identifier(instance),
        )

        self._record_trace_event("node_finished", identity)
        self._emit_generated_provenance_event(record, identity, instance=instance)

        self._notify_commit(record.value)

    def push(self) -> bool:
        """
        Offer the operations staged so far to the queue of Reed as one input
        event (Reed 3; the contract, Sections 3 to 5; invariants I-4, I-18,
        I-19).

        Taking the staged operations and admitting the event are one atomic
        step. If the event is admitted, it gets the next submission number,
        a `submitted` event is recorded in the trace with that number, and
        `True` is returned at once: the propagation runs later, on the thread
        of Reed, and what follows is reported by events (`on_change`,
        `on_state_change`, the trace). If it is refused (the session is
        closed, or the queue holds `queue_size` events), a `refused` event is
        recorded, the staged operations stay staged for a later push, and
        `False` is returned. push never waits, and may be called from any
        thread, a node or a callback included.

        The processing of one event is a push of Reed 2, unchanged: the
        staged operations are applied in staging order, then every pending
        change is driven to quiescence in supersteps (issues #31, #34;
        docs/refactor/architectural_invariants.md #18, #19, #34-#37):

        1. Every `FlowNode` with pending freshness seeds a `PropagationPlan`
           (`reed.execution.propagation`), which also marks as *affected*
           every node downstream of a seed.
        2. Each superstep runs the nodes the plan reports as ready: affected,
           not yet settled, and with every affected producer of their inputs
           already settled (#35). For each such node, every instance with
           pending freshness that is covered and eligible runs as a worker.
           Workers read the state committed before the superstep.
        3. At the barrier that closes the superstep, the workers' outputs are
           committed together, in registration order and then fan-out order
           (#36, #37); only then are provenance events emitted, downstream
           arrivals recorded and notifications queued. If any worker raises,
           or returns a value that is not of its declared output type
           (`TypeError`), nothing from that superstep is committed, the node
           memories it touched are restored, the node is recorded as failed
           with its error, and the propagation ends. Earlier supersteps of
           the same event stay committed. The error never leaves the thread
           of Reed: it is reported by events, and the queue goes on (I-11).
        4. A node runs at most once per event (#34): an arrival at a node
           that already ran is recorded and takes effect in the next event.
           Along a feedback loop this is an implicit unit delay.
        """
        with self._pending_lock:
            types = frozenset(domain_type for domain_type, _ in self._pending)
            policies = {t: self._flow.input_policy(t) for t in types}
            reason = None
            if self._closed:
                reason = "closed"
            else:
                for domain_type, policy in policies.items():
                    if policy is InputPolicy.REJECT_WHILE_RUNNING and self._busy(domain_type):
                        reason = "busy"
                        break
            mergeable = bool(types) and all(
                policy is InputPolicy.LATEST_WINS for policy in policies.values()
            )
            tail = self._events[-1] if self._events else None
            merge = (
                reason is None
                and mergeable
                and isinstance(tail, _InputEvent)
                and tail.mergeable
                and tail.types == types
            )
            if reason is None and not merge and self._queued_inputs >= self._queue_size:
                reason = "queue full"
            if reason is not None:
                names = ", ".join(sorted(f"{t.__module__}.{t.__qualname__}" for t in types))
                self._record_session_trace("refused", None, detail=f"{reason}: {names}")
                return False
            operations, self._pending = self._pending, {}
            self._submission_counter += 1
            submission = self._submission_counter
            self._record_session_trace("submitted", submission)
            if merge:
                # I-5: merged with the push of the same types still waiting
                # at the end of the queue; the last operation on a key wins,
                # as in feed. The waiting submission is not processed on its
                # own: its intermediate state is never computed nor notified.
                merged_operations = dict(tail.operations)
                for key, operation in operations.items():
                    merged_operations.pop(key, None)
                    merged_operations[key] = operation
                self._events[-1] = _InputEvent(
                    submission, merged_operations, types, mergeable=True, cancellable=True
                )
                self._record_session_trace(
                    "merged", tail.submission, detail=f"merged into submission {submission}"
                )
                self._post_state_change(
                    StateChange(
                        kind="dropped",
                        submission=tail.submission,
                        detail=f"merged into submission {submission}",
                    )
                )
            else:
                cancellable = all(
                    policy is not InputPolicy.PRESERVE_ALL for policy in policies.values()
                )
                self._events.append(
                    _InputEvent(submission, operations, types, mergeable, cancellable)
                )
                self._queued_inputs += 1
            schedule = not self._drain_scheduled
            self._drain_scheduled = True
        self._check_admissions()
        if schedule:
            self._schedule_drain()
        return True

    # ------------------------------------------------------------------
    # Reed 3, stage 3: admission
    # ------------------------------------------------------------------

    def _chain_of(self, domain_type: type) -> tuple:
        """The nodes potentially affected by `domain_type`: its consumers and everything downstream."""
        if self._chains_size != len(self._flow.flow_nodes):
            self._chains = {}
            self._chains_size = len(self._flow.flow_nodes)
        chain = self._chains.get(domain_type)
        if chain is None:
            graph = self._flow.dependency_graph
            order: list = []
            seen: set = set()
            frontier = list(graph.ordered_consumers_of(domain_type))
            while frontier:
                node = frontier.pop(0)
                if node in seen:
                    continue
                seen.add(node)
                order.append(node)
                frontier.extend(graph.ordered_consumers_of(node.produced_artifact.domain_type))
            chain = self._chains[domain_type] = tuple(order)
        return chain

    def _running_in_chain(self, domain_type: type) -> tuple:
        """The nodes of the chain with a task started and not yet processed."""
        return tuple(
            node for node in self._chain_of(domain_type) if self._unfinished.get(node, 0) > 0
        )

    def _busy(self, domain_type: type) -> bool:
        """
        Whether the chain of `domain_type` is busy, for REJECT_WHILE_RUNNING:
        a task of a node of the chain runs, or a push of the type waits in
        the queue or is being processed. Called under `_pending_lock`.
        """
        if self._running_in_chain(domain_type):
            return True
        if domain_type in self._processing_types:
            return True
        return any(
            isinstance(event, _InputEvent) and domain_type in event.types
            for event in self._events
        )

    def _admission(self, domain_type: type) -> PushAdmission:
        """What a push of `domain_type` alone would meet now. Called under `_pending_lock`."""
        policy = self._flow.input_policy(domain_type)
        affected = self._chain_of(domain_type)
        running = self._running_in_chain(domain_type)
        reason = None
        if self._closed:
            reason = "closed"
        elif policy is InputPolicy.REJECT_WHILE_RUNNING and self._busy(domain_type):
            reason = "busy"
        else:
            tail = self._events[-1] if self._events else None
            would_merge = (
                policy is InputPolicy.LATEST_WINS
                and isinstance(tail, _InputEvent)
                and tail.mergeable
                and tail.types == frozenset({domain_type})
            )
            if not would_merge and self._queued_inputs >= self._queue_size:
                reason = "queue full"
        return PushAdmission(
            domain_type=domain_type,
            policy=policy,
            affected=tuple(node.definition.function for node in affected),
            running=tuple(node.definition.function for node in running),
            admitted=reason is None,
            reason=reason,
        )

    def artifact_state(
        self, domain_type: type, instance: "InstanceKey | None" = None
    ) -> ArtifactState:
        """
        The state of the artifact `domain_type` (of `instance`, the
        singleton by default): committed, current, pending, its revision
        and the revisions of the inputs it used (Reed 3; the contract,
        Section 8; I-15). Read from any thread; a picture of the moment,
        possibly taken while a propagation runs.
        """
        key = instance if instance is not None else InstanceKey.singleton()
        record = self._repository.get_artifact_record(domain_type, instance=key)
        producer = self._flow.dependency_graph.producer_of(domain_type)
        with self._pending_lock:
            pending = producer is not None and self._unfinished_keys.get((producer, key), 0) > 0
        if record is None:
            return ArtifactState(domain_type, committed=False, current=False, pending=pending)
        dependencies = dict(record.dependencies)
        dependency_instances = dict(record.provenance.dependency_instances)
        current = True
        for dependency, version in dependencies.items():
            source = self._repository.get_artifact_record(
                dependency, instance=dependency_instances.get(dependency, InstanceKey.singleton())
            )
            if source is None or source.version != version:
                current = False
                break
        return ArtifactState(
            domain_type,
            committed=True,
            current=current,
            pending=pending,
            revision=record.version.number,
            inputs={dependency: version.number for dependency, version in dependencies.items()},
        )

    def can_push(self, domain_type: type) -> PushAdmission:
        """
        Describe what a push of `domain_type` would meet now (Reed 3; the
        contract, Section 3; I-14): the nodes potentially affected, those
        running, the policy of the type and whether it would be admitted.
        Advisory: the state may change before the push; the decision that
        counts is the one taken by `push()`.
        """
        with self._pending_lock:
            return self._admission(domain_type)

    def _check_admissions(self) -> None:
        """
        Report every change of admission of a type with a declared policy
        (an event of kind "admission"; advisory, I-14).
        """
        policies = self._flow.input_policies
        if not policies:
            return
        # Checks run from the thread of Reed and from the threads that push;
        # one at a time, so that the reported sequence follows the state.
        with self._admission_lock:
            self._report_admissions(policies)

    def _report_admissions(self, policies: "dict[type, InputPolicy]") -> None:
        with self._pending_lock:
            current = {t: self._admission(t).admitted for t in policies}
        for domain_type, admitted in current.items():
            if self._admissions.get(domain_type, True) is admitted:
                continue
            self._admissions[domain_type] = admitted
            self._post_state_change(
                StateChange(
                    kind="admission",
                    submission=self._current_submission,
                    domain_type=domain_type,
                    admitted=admitted,
                )
            )

    def _schedule_drain(self) -> None:
        try:
            self._reed_thread.call_soon(functools.partial(_drain_session, weakref.ref(self)))
        except RuntimeError:  # the loop was closed by close(); the event was dropped
            pass

    def _drain(self) -> None:
        """
        The consumer (I-1, I-2): take one event from the queue and process
        it, on the thread of Reed. Runs as a callback of the loop and
        reschedules itself while events remain, so that the loop can run
        other work between two events.
        """
        with self._pending_lock:
            if self._closed or not self._events:
                self._drain_scheduled = False
                return
            event = self._events.popleft()
            if isinstance(event, _InputEvent):
                self._processing_types = event.types
                self._queued_inputs -= 1
        if isinstance(event, _ResultEvent):
            self._process_result(event)
        else:
            self._process(event)
        with self._pending_lock:
            self._processing_types = frozenset()
            more = bool(self._events) and not self._closed
            if not more:
                self._drain_scheduled = False
        self._check_admissions()
        if more:
            self._reed_thread.loop.call_soon(functools.partial(_drain_session, weakref.ref(self)))
        else:
            self._announce_quiescence_if_idle()

    def _process(self, event: "_InputEvent") -> None:
        """One propagation for one input event; never raises (I-11)."""
        self._current_submission = event.submission
        self._current_cancellable = event.cancellable
        self._hold_notifications()
        try:
            self._apply_operations(event.operations)
            self._run_plan(self._propagation_plan())
        except BaseException as exc:  # noqa: BLE001 -- reported by events; the consumer survives
            if exc is not self._reported_error:
                self._record_session_trace("failed", event.submission)
                self._post_state_change(
                    StateChange(kind="error", submission=event.submission, error=exc)
                )
        finally:
            self._reported_error = None
            self._current_cancellable = True
            self._last_processed = max(self._last_processed, event.submission)
            self._after_propagation()

    def _after_propagation(self) -> None:
        """
        Publish the state of the completed propagation (I-6), then hand its
        notifications to the dispatcher, in the order they were produced
        (I-7, I-8). A callback therefore finds in `snapshot()` at least the
        state that the propagation notifying it committed.
        """
        self._published = Snapshot.from_repository(self._repository)
        held, self._held_notifications = self._held_notifications, []
        self._holding_notifications = False
        for callback, argument in held:
            self._dispatcher.post(callback, argument)

    def _hold_notifications(self) -> None:
        """Start a propagation: its notifications wait for its snapshot."""
        self._holding_notifications = True

    def _notify(self, callback: "Callable[[Any], object]", argument: object) -> None:
        """
        Queue one notification. During a propagation, on the thread of Reed,
        it is held until the snapshot of that propagation is published;
        otherwise (a push from another thread, closing) it goes to the
        dispatcher at once.
        """
        if self._holding_notifications and self._reed_thread.is_current:
            self._held_notifications.append((callback, argument))
        else:
            self._dispatcher.post(callback, argument)

    def _announce_quiescence_if_idle(self) -> None:
        """Announce quiescence if the queue is empty and no node is running (I-11)."""
        with self._pending_lock:
            if self._events or self._closed or self._tasks_running:
                return
        submission = self._last_processed
        self._record_session_trace("quiescent", submission)
        self._post_state_change(StateChange(kind="quiescent", submission=submission))

    def _propagation_plan(self) -> "PropagationPlan[FlowNode]":
        """Seed a plan with every node that has pending freshness."""
        graph = self._flow.dependency_graph
        flow_nodes = self._flow.flow_nodes
        seeds = [
            flow_node
            for flow_node in flow_nodes
            if any(self._fresh_since_last_firing.get(flow_node, {}).values())
        ]
        return PropagationPlan(
            flow_nodes,
            seeds,
            downstream_of=lambda node: graph.ordered_consumers_of(
                node.produced_artifact.domain_type
            ),
            upstream_of=self._input_producers,
            delay_upstream_of=self._delay_input_producers,
        )

    def _run_plan(self, plan: "PropagationPlan[FlowNode]") -> None:
        """Run supersteps until the plan reaches quiescence."""
        depth = 0
        while True:
            nodes = plan.next_superstep()
            if not nodes:
                return
            staged = self._run_superstep(nodes, depth=depth)
            self._commit_superstep(staged)
            plan.settle(nodes)
            depth += 1

    def snapshot(self) -> Snapshot:
        """
        The state committed by the last completed propagation, as plain
        domain values (Slice 22G; Reed 3, I-6).

        At the end of every propagation the thread of Reed builds an
        immutable `Snapshot` of the whole repository -- not only what that
        propagation touched -- and publishes it by replacing one reference.
        `snapshot()` returns that reference, from any thread: never a state
        in the middle of a propagation, and possibly not yet including an
        event already submitted. Staged values are never in it. A later
        propagation never changes a `Snapshot` already returned.
        `self.repository` remains the lower-level escape hatch, read without
        that guarantee.
        """
        return self._published

    def remove_instance(self, domain_type: type, instance: "InstanceKey") -> bool:
        """
        Stage the removal of one (`domain_type`, `instance`) pair for the
        next `push()` (issue #34).

        Like `feed()`, nothing changes until the next `push()` applies the
        removal (see `_apply_remove`). A removal replaces a value staged for
        the same pair, and a later feed of the pair replaces the removal --
        the last operation wins.

        Returns whether the pair will be removed: `True` if it is committed
        now or a value is staged for it, `False` otherwise.
        """
        key = (domain_type, instance)
        with self._pending_lock:
            staged = self._pending.get(key)
            will_remove = (
                staged is not None and staged[0] != "remove"
            ) or self._repository.get_artifact_record(
                domain_type, instance=instance
            ) is not None
        self._stage(key, ("remove", None))
        return will_remove

    def _apply_remove(self, domain_type: type, instance: "InstanceKey") -> bool:
        """
        Remove one (`domain_type`, `instance`) pair's committed artifact
        from this `Session` (Slice MI-I, Lifecycle -- docs/refactor/
        multi_instance_execution_plan.md, Section 5 item 9).

        Deletes the repository's committed record for this pair
        (`ArtifactRepository.remove_artifact_record`) and clears this
        pair's entries from `_last_known_values` /
        `_fresh_since_last_firing` for every `FlowNode` on this
        `Session`'s `Flow` -- so a removed instance neither lingers as a
        stale last-known value for a future firing of that instance nor
        appears in a later `get_all_artifact_records` read (a Collective
        dependency, MI-H, correctly shrinks once this returns).

        Scoped to exactly this one (`domain_type`, `instance`) pair, not
        a cross-type "entity removal" -- if the caller uses the same
        `instance` value across several domain types to represent one
        real-world thing (e.g. `AircraftState<A>` and `Pilot<A>` both
        keyed by the same `InstanceKey`), removing one of those types'
        instances does not remove the others; Reed's own instance model
        (Slice MI-A) has no built-in concept binding them together, the
        same scoping decision Alignment (Slice MI-C) already accepted.

        Returns whether anything was actually removed from the
        repository (tolerant of "already unknown" -- see
        `ArtifactRepository.remove_artifact_record`'s own docstring).
        Session-side bookkeeping is cleared unconditionally either way
        (there is nothing to clear if the repository already had
        nothing, so this is never observably different from a no-op in
        that case).
        """
        removed = self._repository.remove_artifact_record(
            domain_type, instance=instance
        )

        for by_instance in self._last_known_values.values():
            known_for_instance = by_instance.get(instance)
            if known_for_instance is not None:
                known_for_instance.pop(domain_type, None)

        for by_instance in self._fresh_since_last_firing.values():
            fresh_for_instance = by_instance.get(instance)
            if fresh_for_instance is not None:
                fresh_for_instance.discard(domain_type)

        # The set of instances of `domain_type` changed: a Collective consumer
        # sees that as one arrival (issue #31).
        if removed:
            for flow_node in self._flow.dependency_graph.ordered_consumers_of(domain_type):
                if domain_type in self._collective_types(flow_node):
                    self._fresh_since_last_firing.setdefault(flow_node, {}).setdefault(
                        InstanceKey.singleton(), set()
                    ).add(domain_type)

        # Correction F2: a consumer blocked for this instance is not any more,
        # once its pending inputs of this type are gone.
        for flow_node, key in [k for k in self._blocked if k[1] == instance]:
            if not any(self._fresh_since_last_firing.get(flow_node, {}).get(key, ())):
                self._set_blocked(flow_node, key, None)

        return removed

    def node_session(self, node: Callable) -> NodeSession:
        """
        This `Session`'s `NodeSession` for the `FlowNode` wrapping `node`
        (Slice 2B).

        `node` is the original callable passed to `Flow.add(...)`,
        matched by identity against each of this `Session`'s `Flow`'s
        registered `FlowNode`s. Get-or-create and memoized per `Session`:
        calling this twice for the same node returns the same
        `NodeSession`; calling it on a different `Session` never does, even
        for the same node.

        Raises `ValueError` if `node` was never registered on this
        `Session`'s `Flow` via `Flow.add(...)`.
        """
        flow_node = self._find_flow_node(node)

        if flow_node not in self._node_sessions:
            self._node_sessions[flow_node] = NodeSession(self, flow_node)

        return self._node_sessions[flow_node]

    def _consumed_types(self, flow_node: "FlowNode") -> set[type]:
        return {
            descriptor.domain_type for descriptor in flow_node.consumed_artifacts
        }

    def _non_collective_consumed_types(self, flow_node: "FlowNode") -> set[type]:
        """
        The subset of `flow_node`'s consumed types whose
        `ArtifactDescriptor.is_collective` is `False` (Slice MI-H,
        Collective dependencies) -- the set `_is_fully_covered` actually
        requires a known value for. A `Collective`-marked consumed type
        (`reed.composition.node.collective.Collective`) resolves to the
        currently known collection of instances at firing time
        (`_build_call_kwargs`), which is always a valid value, including
        an empty one -- it never blocks coverage the way an ordinary
        consumed type's absence does.
        """
        return {
            descriptor.domain_type
            for descriptor in flow_node.consumed_artifacts
            if not descriptor.is_collective
        }

    def _collective_types(self, flow_node: "FlowNode") -> set[type]:
        """
        Types `flow_node` consumes as a triggering `Collective[T]`. A
        `Sampled` collective (`Annotated[Collective[T], Sampled]`) is left
        out: like any Sampled input it never enters the freshness map
        (issue #29).
        """
        return {
            descriptor.domain_type
            for descriptor in flow_node.consumed_artifacts
            if descriptor.is_collective
            and descriptor.input_role is InputRole.TRIGGERING
        }

    def _triggering_types(self, flow_node: "FlowNode") -> set[type]:
        """
        The subset of `flow_node`'s consumed types whose
        `ArtifactDescriptor.input_role` is `InputRole.TRIGGERING` (Slice
        21C) -- the only types whose arrival can ever mark `flow_node`
        fresh (`_record_input`) or, under `ANY_INPUT_CHANGED`, fire it
        by itself (`_is_eligible_to_fire`). Coverage
        (`_is_fully_covered`) is unaffected by this distinction and
        still requires every consumed type, TRIGGERING and SAMPLED
        alike.
        """
        return {
            descriptor.domain_type
            for descriptor in flow_node.consumed_artifacts
            if descriptor.input_role is InputRole.TRIGGERING
        }

    def _record_input(
        self,
        flow_node: "FlowNode",
        domain_type: type,
        value: object,
        *,
        instance: "InstanceKey | None" = None,
    ) -> None:
        """
        Record `value` as the last-known committed value for
        `domain_type` on `flow_node` (Slice 2I), and -- only when
        `domain_type` is one of `flow_node`'s TRIGGERING-role consumed
        types (Slice 21C) -- mark it fresh since `flow_node`'s last
        firing. A SAMPLED-role arrival still updates
        `_last_known_values` unconditionally (so a later TRIGGERING
        firing can use its latest value), but never enters
        `_fresh_since_last_firing`: it must never by itself cause
        `ALL_INPUTS_CHANGED` to consider every input fresh, nor (via
        `_is_eligible_to_fire`'s `arrived_domain_type` check)
        `ANY_INPUT_CHANGED` to fire.

        Populated as commits are observed by the cascade's existing
        find-consumers loop -- no new traversal, no new index.
        """
        if domain_type in self._collective_types(flow_node):
            # Issue #31: a Collective input receives the whole set of
            # instances at once. Every instance committed at one barrier
            # (or in one feed_instances() call) marks the same single,
            # instance-independent arrival; the value itself is read from
            # the repository when the node fires (`_build_call_kwargs`).
            self._fresh_since_last_firing.setdefault(flow_node, {}).setdefault(
                InstanceKey.singleton(), set()
            ).add(domain_type)
            return

        key = instance if instance is not None else InstanceKey.singleton()
        self._last_known_values.setdefault(flow_node, {}).setdefault(key, {})[
            domain_type
        ] = value

        if domain_type in self._triggering_types(flow_node):
            self._fresh_since_last_firing.setdefault(flow_node, {}).setdefault(
                key, set()
            ).add(domain_type)

    def _effective_known_values(
        self, flow_node: "FlowNode", *, instance: "InstanceKey | None" = None
    ) -> dict[type, object]:
        """
        `instance`'s last-known values, with the singleton scope's
        last-known values merged in underneath (Slice MI-G, Broadcasting
        -- docs/refactor/multi_instance_execution_plan.md Section 5 item
        7): a type never fed or committed for `instance` specifically,
        but available at `InstanceKey.singleton()` (a singleton artifact
        with no instance dimension of its own, such as a shared `DeltaT`
        fed once via plain `feed()`), is still visible to `instance`'s own
        coverage/call-argument resolution. A type known under BOTH scopes
        prefers `instance`'s own value (instance-specific overrides the
        broadcast default for the same type).

        For `instance == InstanceKey.singleton()` itself this returns
        exactly the singleton scope's own dict, unchanged from before
        this slice -- there is nothing to merge underneath the singleton
        scope itself.
        """
        key = instance if instance is not None else InstanceKey.singleton()
        singleton_key = InstanceKey.singleton()
        per_flow_node = self._last_known_values.get(flow_node, {})

        if key == singleton_key:
            return per_flow_node.get(singleton_key, {})

        merged = dict(per_flow_node.get(singleton_key, {}))
        merged.update(per_flow_node.get(key, {}))
        return merged

    def _effective_fresh_types(
        self, flow_node: "FlowNode", *, instance: "InstanceKey | None" = None
    ) -> set[type]:
        """
        `instance`'s own fresh-since-last-firing types, unioned with the
        singleton scope's fresh-since-last-firing types (Slice MI-G,
        Broadcasting -- same rationale as `_effective_known_values`): a
        broadcast type that just arrived at singleton scope counts as
        fresh for `ALL_INPUTS_CHANGED` purposes on every other instance
        too, since that instance's own effective coverage now includes
        it.

        For `instance == InstanceKey.singleton()` itself this returns
        exactly the singleton scope's own fresh set, unchanged from
        before this slice.
        """
        key = instance if instance is not None else InstanceKey.singleton()
        singleton_key = InstanceKey.singleton()
        per_flow_node = self._fresh_since_last_firing.get(flow_node, {})

        if key == singleton_key:
            return per_flow_node.get(singleton_key, set())

        return per_flow_node.get(singleton_key, set()) | per_flow_node.get(key, set())

    def _is_fully_covered(
        self, flow_node: "FlowNode", *, instance: "InstanceKey | None" = None
    ) -> bool:
        """
        Whether every one of `flow_node`'s non-collective consumed types
        has at least one last-known value for `instance` -- required
        before it can ever be called, regardless of TriggerPolicy (Slice
        2I; instance dimension added Slice MI-E; broadcasting a
        singleton-scoped dependency into this coverage check added Slice
        MI-G, via `_effective_known_values`; a `Collective`-marked
        consumed type excluded from this requirement entirely at Slice
        MI-H, via `_non_collective_consumed_types` -- it always resolves
        to a valid value, including an empty collection). `instance`
        defaults to `InstanceKey.singleton()`, matching every other
        instance-aware method in this class.
        """
        known = self._effective_known_values(flow_node, instance=instance)
        return self._non_collective_consumed_types(flow_node) <= known.keys()

    def _is_eligible_to_fire(
        self,
        flow_node: "FlowNode",
        arrived_domain_type: type,
        *,
        instance: "InstanceKey | None" = None,
    ) -> bool:
        """
        TriggerPolicy eligibility check, given `flow_node` is already
        fully covered (Slice 2I; extended by Slice 21C to distinguish
        TRIGGERING from SAMPLED consumed types --
        architectural_invariants.md #18-20).

        - MANUAL: never eligible via the cascade.
        - ALL_INPUTS_CHANGED: eligible once every TRIGGERING-role
          consumed type is fresh since the last firing (or since ever,
          before the first firing). A SAMPLED type's freshness is never
          tracked (`_record_input`), so it can neither block nor force
          this condition.
        - ANY_INPUT_CHANGED: eligible once full coverage is reached
          (already guaranteed by the caller) *and* the arrival that
          triggered this evaluation is itself TRIGGERING-role. A
          SAMPLED arrival that happens to complete or refresh coverage
          must not, by itself, fire the node (reed-sampled-inputs-
          proposal.md acceptance criterion 4) -- the node still fires
          on the next TRIGGERING arrival, using that SAMPLED value's
          latest last-known value (`_build_call_kwargs`).

        This originally read `self._consumed_types(flow_node) <= fresh`
        for ALL_INPUTS_CHANGED, which would be permanently unsatisfiable
        for a node with any SAMPLED consumed type once Slice 21C's
        `_record_input` stopped marking SAMPLED arrivals fresh -- fixed
        here rather than assumed correct, per this slice's own
        SliceContract stop_condition ("confirm this by test, don't
        assume it"); see
        tests/test_slice_21c_run_eligibility_sampled.py.
        """
        policy = flow_node.trigger_policy

        if policy is TriggerPolicy.MANUAL:
            return False

        if policy is TriggerPolicy.ALL_INPUTS_CHANGED:
            # Slice MI-G, Broadcasting: a singleton-scoped dependency's
            # freshness counts toward `instance`'s own coverage too, via
            # `_effective_fresh_types` -- see its docstring.
            fresh = self._effective_fresh_types(flow_node, instance=instance)
            return self._triggering_types(flow_node) <= fresh

        # TriggerPolicy.ANY_INPUT_CHANGED
        return arrived_domain_type in self._triggering_types(flow_node)

    def _build_call_kwargs(
        self,
        flow_node: "FlowNode",
        identity: NodeExecutionIdentity,
        *,
        instance: "InstanceKey | None" = None,
    ) -> dict[str, object]:
        """
        Build `flow_node`'s full call-argument set from its last-known
        values (Slice 2I) -- one value per consumed parameter, using
        each type's most recently observed value (substituting the
        just-arrived value for its own type, since `_record_input` is
        always called before this). Since Slice MI-H, a `Collective`-
        marked consumed parameter (`descriptor.is_collective`) is
        resolved differently: not from the last-known-value slot at all,
        but as a fresh `tuple` of every currently known instance's value
        for that domain type, straight from the repository.
        """
        # Slice MI-G, Broadcasting: reads through `_effective_known_values`
        # so a singleton-scoped dependency fed once via plain `feed()` is
        # visible to every instance's own call-argument resolution.
        known = self._effective_known_values(flow_node, instance=instance)

        def _resolve(descriptor: "ArtifactDescriptor") -> object:
            if descriptor.is_collective:
                # Slice MI-H, Collective dependencies: the currently
                # known collection of instances of this domain type,
                # across every InstanceKey ever committed for it
                # (ArtifactRepository.get_all_artifact_records, Slice
                # MI-B) -- not scoped to `instance` at all, since a
                # collective dependency has no single instance of its
                # own to align with (same-instance alignment, Slice
                # MI-E, applies only to scalar consumed types).
                records = self._repository.get_all_artifact_records(
                    descriptor.domain_type
                )
                return tuple(record.value for record in records.values())

            return known[descriptor.domain_type]

        call_kwargs: dict[str, object] = {
            descriptor.name: _resolve(descriptor)
            for descriptor in flow_node.consumed_artifacts
        }

        if flow_node.context is not None:
            node_session = self.node_session(flow_node.definition.function)
            recorder = functools.partial(node_session.accept_recording, identity)
            call_kwargs[flow_node.context.parameter_name] = (
                node_session.build_context(identity, recorder, instance=instance)
            )

        return call_kwargs

    def _begin_node_execution(
        self, flow_node: "FlowNode", *, instance: "InstanceKey | None" = None
    ) -> NodeExecutionIdentity:
        """
        Mint the observability identity for one Node firing (Milestone
        O1, Slice O1d/O1e/O1f).

        Called once per firing, from `Session._run_superstep(...)`,
        before `._build_call_kwargs(...)` -- every firing gets an
        identity, whether or not its Node declares a `NodeContext`
        parameter, so Milestone O4's provenance events have a
        `node_execution_id`/`execution_seq` to attach to regardless
        (docs/refactor/observability_design.md Section 18/21).

        `node_execution_id` is a fresh uuid4 per call (one per firing,
        never reused). `execution_seq` is this `Session`'s own monotonic
        counter, incremented once per call -- a deterministic
        observation order scoped to this `execution_id`, never a
        causality claim (Section 13.1; docs/refactor/observability_invariants.md
        #7-9).

        Slice MI-J: `instance` (defaulting to `InstanceKey.singleton()`,
        exactly like every other per-instance parameter across this
        issue) becomes the minted identity's own `instance_id`
        (`._instance_identifier(instance)`), so a "generated" provenance
        event emitted for this firing already carries the firing's own
        instance correctly.
        """
        self._execution_seq_counter += 1
        return NodeExecutionIdentity(
            execution_id=self._execution_id,
            flow_id=self.flow_id,
            node_id=flow_node.node_id,
            node_execution_id=str(uuid.uuid4()),
            execution_seq=self._execution_seq_counter,
            instance_id=self._instance_identifier(instance),
        )

    def _input_producers(self, flow_node: "FlowNode") -> tuple["FlowNode", ...]:
        """Declared producers of `flow_node`'s consumed types, deduplicated."""
        graph = self._flow.dependency_graph
        candidates = (
            graph.producer_of(descriptor.domain_type)
            for descriptor in flow_node.consumed_artifacts
        )
        return tuple(dict.fromkeys(p for p in candidates if p is not None))

    def _delay_input_producers(self, flow_node: "FlowNode") -> tuple["FlowNode", ...]:
        """
        Producers connected to `flow_node` only through `Sampled` (non-
        Collective) inputs: the delay edges where a feedback loop is broken
        first (`PropagationPlan`).
        """
        graph = self._flow.dependency_graph
        delay: dict[FlowNode, bool] = {}
        for descriptor in flow_node.consumed_artifacts:
            producer = graph.producer_of(descriptor.domain_type)
            if producer is None:
                continue
            is_delay = (
                descriptor.input_role is InputRole.SAMPLED and not descriptor.is_collective
            )
            delay[producer] = delay.get(producer, True) and is_delay
        return tuple(producer for producer, only_delay in delay.items() if only_delay)

    def _candidate_instances(self, flow_node: "FlowNode") -> tuple[InstanceKey, ...]:
        """Instances of `flow_node` with pending freshness, in fan-out order."""
        return tuple(
            instance
            for instance, fresh in self._fresh_since_last_firing.get(flow_node, {}).items()
            if fresh
        )

    def _is_ready_worker(self, flow_node: "FlowNode", instance: InstanceKey) -> bool:
        """Coverage and `TriggerPolicy` eligibility for one (node, instance)."""
        if not self._is_fully_covered(flow_node, instance=instance):
            return False
        if flow_node.require_current:
            # Reed 3, S19 and correction F2: the consumer requires current
            # inputs; while one is blocked its freshness is kept, and it
            # fires once the chain above it settles.
            reason = self._input_blocked(flow_node, instance)
            if reason is not None:
                self._set_blocked(flow_node, instance, reason)
                return False
            self._set_blocked(flow_node, instance, None)
        # Freshness only ever holds TRIGGERING-role types (`_record_input`),
        # so any fresh type is a valid "arrived" type for the policy check.
        fresh = self._effective_fresh_types(flow_node, instance=instance)
        arrived = next(
            (d.domain_type for d in flow_node.consumed_artifacts if d.domain_type in fresh),
            None,
        )
        if arrived is None:
            return False
        return self._is_eligible_to_fire(flow_node, arrived, instance=instance)

    def _run_superstep(
        self, flow_nodes: "tuple[FlowNode, ...]", *, depth: int
    ) -> "list[_StagedFiring]":
        """
        Run every ready worker of `flow_nodes` against the state committed
        before this superstep. Nothing is committed here; if a worker raises,
        the exception propagates and the staged results are dropped.
        """
        staged: list[_StagedFiring] = []
        # Issue #34: node memory follows the superstep. Each worker's memory
        # is copied before it runs; if any worker raises, every copy is put
        # back, so a failed superstep leaves no memory transition behind
        # ("failed firing -> no committed memory transition and no committed
        # output", NodeSession.commit).
        checkpoints: list[tuple[NodeSession, InstanceKey, object]] = []
        current: "FlowNode | None" = None
        current_instance: "InstanceKey | None" = None
        try:
            for flow_node in flow_nodes:
                for instance in self._candidate_instances(flow_node):
                    if not self._is_ready_worker(flow_node, instance):
                        continue
                    current = flow_node
                    current_instance = instance
                    if flow_node.is_async:
                        # Reed 3, S11: an async def node is started as a task
                        # at the barrier, with the values of this moment.
                        identity = self._begin_node_execution(flow_node, instance=instance)
                        call_kwargs = self._build_call_kwargs(flow_node, identity, instance=instance)
                        used = self._used_provenance_events(flow_node, identity, instance=instance)
                        dependencies, dependency_instances = self._input_revisions(
                            flow_node, instance
                        )
                        staged.append(
                            _TaskStart(
                                flow_node,
                                instance,
                                identity,
                                call_kwargs,
                                tuple(used),
                                depth,
                                dependencies,
                                dependency_instances,
                            )
                        )
                        continue
                    if flow_node.context is not None:
                        node_session = self.node_session(flow_node.definition.function)
                        checkpoints.append(
                            (node_session, instance, node_session._memory_checkpoint(instance))
                        )
                    identity = self._begin_node_execution(flow_node, instance=instance)
                    call_kwargs = self._build_call_kwargs(flow_node, identity, instance=instance)
                    staged.append(
                        self._run_worker(
                            flow_node, call_kwargs, identity, depth=depth, instance=instance
                        )
                    )
        except BaseException as exc:
            for node_session, instance, checkpoint in reversed(checkpoints):
                node_session._restore_memory(instance, checkpoint)
            # Reed 3: the failing node is recorded as failed with its error;
            # the siblings that ran in this superstep had their results
            # rolled back with it, so their calls count as cancelled.
            if current is not None:
                self._last_outcome[(current, current_instance)] = NodeState.FAILED
                self._report_failure(current, exc)
                for firing in staged:
                    if isinstance(firing, _StagedFiring) and firing.flow_node is not current:
                        self._last_outcome[(firing.flow_node, firing.instance)] = NodeState.CANCELLED
                        self._set_node_state(firing.flow_node, NodeState.CANCELLED)
            raise
        return staged

    def _run_worker(
        self,
        flow_node: "FlowNode",
        call_kwargs: dict[str, object],
        identity: NodeExecutionIdentity,
        *,
        depth: int,
        instance: InstanceKey,
    ) -> "_StagedFiring":
        """
        Call the node function for one (node, instance). The result is staged,
        not committed: it becomes visible only at the superstep barrier
        (`_commit_superstep`).

        Trace events (`node_started`, `node_finished`), presenter calls and
        instrument recordings are emitted when the worker exits, normally or
        not: they describe the attempt itself (the recording durability
        boundary is the NodeExecution exit, docs/refactor/observability_goals.md
        Section 5). Provenance describes committed artifacts, so its events
        wait for the barrier.
        """
        node_session = self.node_session(flow_node.definition.function)
        used_events = self._used_provenance_events(flow_node, identity, instance=instance)
        dependencies, dependency_instances = self._input_revisions(flow_node, instance)
        self._record_trace_event("node_started", identity)
        self._set_node_state(flow_node, NodeState.RUNNING)
        self._safe_presenter_call(self._presenter.on_node_started, identity, depth=depth)
        firing_lock = node_session.firing_lock
        start_time = time.monotonic()
        if firing_lock is not None:
            firing_lock.acquire()
        try:
            try:
                result = flow_node.definition.function(**call_kwargs)
                _check_output_type(flow_node, result)
            except BaseException as exc:
                self._safe_presenter_call(
                    self._presenter.on_node_error,
                    identity,
                    exc,
                    duration=time.monotonic() - start_time,
                )
                raise
            finally:
                node_session.flush_recordings(identity.node_execution_id)
        finally:
            if firing_lock is not None:
                firing_lock.release()
        duration = time.monotonic() - start_time
        if duration > self._slow_firing_limit:
            self._report_slow_firing(flow_node, duration)
        self._record_trace_event("node_finished", identity)
        self._safe_presenter_call(
            self._presenter.on_node_finished, identity, depth=depth, duration=duration
        )
        return _StagedFiring(
            flow_node=flow_node,
            instance=instance,
            identity=identity,
            value=result,
            used_events=tuple(used_events),
            dependencies=dependencies,
            dependency_instances=dependency_instances,
        )

    def _commit_superstep(self, staged: "list[_StagedFiring]") -> None:
        """
        The barrier: commit every staged output, spend the freshness the
        workers consumed, then notify observers and record the new values at
        their consumers (issue #31; invariants #21, #36, #37).
        """
        starts = [item for item in staged if isinstance(item, _TaskStart)]
        firings = [item for item in staged if isinstance(item, _StagedFiring)]
        committed: list[tuple[_StagedFiring, ArtifactRecord]] = []
        for firing in firings:
            node_session = self.node_session(firing.flow_node.definition.function)
            record = node_session.wrap(
                firing.value,
                instance=firing.instance,
                dependencies=firing.dependencies,
                dependency_instances=firing.dependency_instances,
            )
            node_session.commit(record, instance=firing.instance)
            committed.append((firing, record))
            self._last_outcome[(firing.flow_node, firing.instance)] = NodeState.RETURNED
            self._set_node_state(
                firing.flow_node, NodeState.RETURNED, revision=record.version.number
            )

        singleton_key = InstanceKey.singleton()
        for firing in staged:
            # A staged firing always comes from a candidate instance, which by
            # definition has an entry here (`_candidate_instances`).
            by_instance = self._fresh_since_last_firing[firing.flow_node]
            by_instance[firing.instance] = set()
            if singleton_key in by_instance:
                by_instance[singleton_key] = set()

        graph = self._flow.dependency_graph
        for firing, record in committed:
            if self._provenance_store is not None:
                for event in firing.used_events:
                    self._provenance_store.append(event)
            self._emit_generated_provenance_event(record, firing.identity, instance=firing.instance)
            domain_type = type(record.value)
            for consumer in graph.ordered_consumers_of(domain_type):
                self._record_input(consumer, domain_type, record.value, instance=firing.instance)
            self._notify_commit(record.value, producer=firing.flow_node)

        for start in starts:
            self._start_task(start)

    # ------------------------------------------------------------------
    # Reed 3, stage 2: tasks of async def nodes
    # ------------------------------------------------------------------

    def _start_task(self, start: _TaskStart) -> None:
        """
        Start the task of one firing of an async def node on the loop of
        Reed (S11). The propagation goes on without it; its end comes back
        as a `_ResultEvent`. A newer firing overtakes the older tasks of the
        same node and instance: they are cancelled locally and their results
        dropped (I-9), when both firings come from inputs declared latest
        wins.
        """
        key = (start.flow_node, start.instance)
        number = self._firing_numbers.get(key, 0) + 1
        self._firing_numbers[key] = number
        self._next_to_commit.setdefault(key, 1)
        open_firings = self._open_firings.setdefault(key, {})
        for older in open_firings.values():
            if older.overtaken or not (older.cancellable and self._current_cancellable):
                continue
            older.overtaken = True
            self._record_session_trace("cancelled", older.submission, start.flow_node.node_id)
            if older.task is not None and not older.task.done():
                older.task.cancel()
        firing = _Firing(
            flow_node=start.flow_node,
            instance=start.instance,
            number=number,
            identity=start.identity,
            used_events=start.used_events,
            submission=self._current_submission,
            cancellable=self._current_cancellable,
            depth=start.depth,
            start_time=time.monotonic(),
            dependencies=start.dependencies,
            dependency_instances=start.dependency_instances,
        )
        open_firings[number] = firing
        self._record_trace_event("node_started", start.identity)
        self._safe_presenter_call(
            self._presenter.on_node_started, start.identity, depth=start.depth
        )
        with self._pending_lock:
            self._running_tasks[start.flow_node] = self._running_tasks.get(start.flow_node, 0) + 1
            self._unfinished[start.flow_node] = self._unfinished.get(start.flow_node, 0) + 1
            self._unfinished_keys[key] = self._unfinished_keys.get(key, 0) + 1
            self._tasks_running += 1
        firing.task = self._reed_thread.loop.create_task(
            _run_task(start), name=f"reed-task-{start.flow_node.node_id}-{number}"
        )
        firing.task.add_done_callback(
            functools.partial(_task_done, weakref.ref(self), firing)
        )
        self._refresh_node_states()

    def _on_task_done(self, firing: _Firing, task: "asyncio.Task") -> None:
        """Turn the end of a task into an event of the queue (I-3)."""
        duration = time.monotonic() - firing.start_time
        if task.cancelled():
            event = _ResultEvent(firing, "cancelled", duration=duration)
        elif task.exception() is not None:
            event = _ResultEvent(firing, "failed", error=task.exception(), duration=duration)
        else:
            value = task.result()
            try:
                _check_output_type(firing.flow_node, value)
            except TypeError as exc:
                event = _ResultEvent(firing, "failed", error=exc, duration=duration)
            else:
                event = _ResultEvent(firing, "value", value=value, duration=duration)
        # The task stops counting as running and its result enters the queue
        # in one step, so that no push sees the chain idle before the result
        # is queued.
        with self._pending_lock:
            self._running_tasks[firing.flow_node] -= 1
            self._tasks_running -= 1
            closed = self._closed
            if not closed:
                self._events.append(event)
                schedule = not self._drain_scheduled
                self._drain_scheduled = True
        if closed:
            # close() cancelled the task: nothing reaches the session (I-12).
            self._current_submission = firing.submission
            self._record_session_trace("cancelled", firing.submission, firing.flow_node.node_id)
            self._set_node_state(firing.flow_node, NodeState.CANCELLED)
            return
        if schedule:
            self._schedule_drain()

    def _process_result(self, event: _ResultEvent) -> None:
        """
        One propagation for the end of a task; never raises (I-11). Results
        of one node and instance are committed in the order of the firings
        (I-20): a result whose turn has not come is held until the firings
        before it end, and an overtaken one is dropped (I-9).
        """
        firing = event.firing
        key = (firing.flow_node, firing.instance)
        self._current_submission = event.submission
        self._current_cancellable = firing.cancellable
        self._hold_notifications()
        try:
            self._held_results.setdefault(key, {})[firing.number] = event
            held = self._held_results[key]
            while self._next_to_commit[key] in held:
                ready = held.pop(self._next_to_commit[key])
                self._next_to_commit[key] += 1
                self._open_firings[key].pop(ready.firing.number, None)
                with self._pending_lock:
                    self._unfinished[ready.firing.flow_node] -= 1
                    self._unfinished_keys[key] -= 1
                self._current_submission = ready.submission
                self._finish_firing(ready)
            self._refresh_node_states()
            self._run_plan(self._propagation_plan())
        except BaseException as exc:  # noqa: BLE001 -- reported by events; the consumer survives
            if exc is not self._reported_error:
                self._record_session_trace("failed", event.submission)
                self._post_state_change(
                    StateChange(kind="error", submission=event.submission, error=exc)
                )
        finally:
            self._reported_error = None
            self._current_cancellable = True
            self._last_processed = max(self._last_processed, event.submission or 0)
            self._after_propagation()

    def _finish_firing(self, event: _ResultEvent) -> None:
        """Commit, fail, cancel or drop one ended firing, in its turn."""
        firing = event.firing
        flow_node = firing.flow_node
        key = (flow_node, firing.instance)
        self._last_outcome[key] = (
            NodeState.CANCELLED
            if firing.overtaken or event.outcome == "cancelled"
            else NodeState.FAILED
            if event.outcome == "failed"
            else NodeState.RETURNED
        )
        if firing.overtaken:
            if event.outcome == "value":
                self._record_session_trace("dropped", firing.submission, flow_node.node_id)
                self._post_state_change(
                    StateChange(
                        kind="dropped",
                        submission=firing.submission,
                        node=flow_node.definition.function,
                        detail="overtaken",
                    )
                )
            self._set_node_state(flow_node, NodeState.CANCELLED)
            return
        if event.outcome == "failed":
            self._safe_presenter_call(
                self._presenter.on_node_error, firing.identity, event.error, duration=event.duration
            )
            self._record_session_trace("failed", firing.submission, flow_node.node_id)
            self._set_node_state(flow_node, NodeState.FAILED, error=event.error)
            return
        if event.outcome == "cancelled":
            self._record_session_trace("cancelled", firing.submission, flow_node.node_id)
            self._set_node_state(flow_node, NodeState.CANCELLED)
            return
        node_session = self.node_session(flow_node.definition.function)
        record = node_session.wrap(
            event.value,
            instance=firing.instance,
            dependencies=firing.dependencies,
            dependency_instances=firing.dependency_instances,
        )
        node_session.commit(record, instance=firing.instance)
        self._set_node_state(flow_node, NodeState.RETURNED, revision=record.version.number)
        self._record_trace_event("node_finished", firing.identity)
        self._safe_presenter_call(
            self._presenter.on_node_finished,
            firing.identity,
            depth=firing.depth,
            duration=event.duration,
        )
        if self._provenance_store is not None:
            for used in firing.used_events:
                self._provenance_store.append(used)
        self._emit_generated_provenance_event(record, firing.identity, instance=firing.instance)
        domain_type = type(record.value)
        for consumer in self._flow.dependency_graph.ordered_consumers_of(domain_type):
            self._record_input(consumer, domain_type, record.value, instance=firing.instance)
        self._notify_commit(record.value, producer=flow_node)

    def _ancestors_of(self, flow_node: "FlowNode") -> frozenset:
        """The nodes upstream of `flow_node`, transitively (for WAITING)."""
        if self._ancestors_size != len(self._flow.flow_nodes):
            self._ancestors = {}
            self._ancestors_size = len(self._flow.flow_nodes)
        cached = self._ancestors.get(flow_node)
        if cached is None:
            seen: set = set()
            frontier = list(self._input_producers(flow_node))
            while frontier:
                node = frontier.pop()
                if node in seen:
                    continue
                seen.add(node)
                frontier.extend(self._input_producers(node))
            cached = self._ancestors[flow_node] = frozenset(seen)
        return cached

    def _input_blocked(self, flow_node: "FlowNode", instance: InstanceKey) -> "str | None":
        """
        Why `flow_node`, which requires current inputs, may not fire for
        `instance` now, or None (correction F2, the rule recommended on
        2026-11-28).

        Each input it reads -- the instance it resolves to, or every instance
        of a Collective input -- is followed up its chain through the
        revisions its record keeps (`dependencies`, `dependency_instances`,
        S17). An input blocks if, anywhere on that chain, the producer has a
        call started and not yet processed for that instance ("input
        pending"), or its last call for that instance did not commit a value,
        having failed or been cancelled ("input not current"). A producer
        that simply did not fire (its own trigger policy declined) does not
        block. The node's own type, read as a Sampled self-input, is a unit
        delay and is not followed.
        """
        singleton = InstanceKey.singleton()
        own_type = flow_node.produced_artifact.domain_type
        seen: set = set()
        for descriptor in flow_node.consumed_artifacts:
            domain_type = descriptor.domain_type
            if domain_type is own_type:
                continue
            producer = self._flow.dependency_graph.producer_of(domain_type)
            if descriptor.is_collective:
                # Every instance committed, and every instance whose first
                # value is still being produced.
                keys = list(self._repository.get_all_artifact_records(domain_type).keys())
                with self._pending_lock:
                    keys += [
                        key
                        for (node, key), count in self._unfinished_keys.items()
                        if node is producer and count > 0 and key not in keys
                    ]
            elif (
                instance != singleton
                and self._repository.get_artifact_record(domain_type, instance=instance) is None
            ):
                # Not yet committed for this instance: it may come for this
                # instance, or be read from the singleton (broadcast).
                keys = [instance, singleton]
            else:
                keys = [instance]
            for key in keys:
                reason = self._chain_blocked(domain_type, key, seen)
                if reason is not None:
                    return reason
        return None

    def _chain_blocked(self, domain_type: type, instance: InstanceKey, seen: set) -> "str | None":
        if (domain_type, instance) in seen:
            return None
        seen.add((domain_type, instance))
        producer = self._flow.dependency_graph.producer_of(domain_type)
        if producer is not None:
            with self._pending_lock:
                pending = self._unfinished_keys.get((producer, instance), 0) > 0
            if pending:
                return "input pending"
            if self._last_outcome.get((producer, instance)) in (
                NodeState.FAILED,
                NodeState.CANCELLED,
            ):
                return "input not current"
        record = self._repository.get_artifact_record(domain_type, instance=instance)
        if record is None:
            return None
        singleton = InstanceKey.singleton()
        for dependency in record.dependencies:
            if dependency is domain_type:
                continue
            reason = self._chain_blocked(
                dependency,
                record.provenance.dependency_instances.get(dependency, singleton),
                seen,
            )
            if reason is not None:
                return reason
        return None

    def _set_blocked(
        self, flow_node: "FlowNode", instance: InstanceKey, reason: "str | None"
    ) -> None:
        """Record whether a consumer is blocked for `instance`; report the change."""
        key = (flow_node, instance)
        if reason is None:
            if self._blocked.pop(key, None) is not None:
                self._report_state(flow_node)
            return
        if self._blocked.get(key) != reason:
            self._blocked[key] = reason
            self._report_state(flow_node)

    def _blocked_reason(self, flow_node: "FlowNode") -> "str | None":
        for (node, _), reason in self._blocked.items():
            if node is flow_node:
                return reason
        return None

    def _displayed_state(self, flow_node: "FlowNode") -> NodeState:
        if self._running_tasks.get(flow_node, 0) > 0:
            return NodeState.RUNNING
        if self._tasks_running and any(
            self._running_tasks.get(ancestor, 0) > 0 for ancestor in self._ancestors_of(flow_node)
        ):
            return NodeState.WAITING
        if self._blocked and self._blocked_reason(flow_node) is not None:
            return NodeState.WAITING
        record = self._node_records.get(flow_node)
        return record.state if record is not None else NodeState.IDLE

    def _refresh_node_states(self) -> None:
        """Report every node whose displayed state changed (RUNNING, WAITING)."""
        for flow_node in self._flow.flow_nodes:
            self._report_state(flow_node)

    def _report_state(self, flow_node: "FlowNode", error: "BaseException | None" = None) -> None:
        state = self._displayed_state(flow_node)
        detail = None
        if state is NodeState.WAITING:
            detail = self._blocked_reason(flow_node) or "upstream task running"
        previous = self._displayed.get(flow_node, (NodeState.IDLE, None))
        if previous == (state, detail) and error is None:
            return
        self._displayed[flow_node] = (state, detail)
        self._post_state_change(
            StateChange(
                kind="node",
                submission=self._current_submission,
                node=flow_node.definition.function,
                state=state,
                error=error,
                detail=detail,
            )
        )

    async def _cancel_tasks(self) -> None:
        """Cancel every running task and wait until none is left (I-12)."""
        tasks = [
            firing.task
            for by_number in self._open_firings.values()
            for firing in by_number.values()
            if firing.task is not None and not firing.task.done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    def _artifact_id(domain_type: type) -> str:
        """
        Milestone O4: an Artifact type's provenance identity --
        deliberately the same `module.qualname` derivation
        `FlowNode.node_id` uses (Section 18), for the same reason: stable
        across process runs, no user-supplied identifier required.

        Slice MI-J: deliberately NOT extended to include an instance
        dimension, despite the plan document's own literal phrasing
        ("extending `_artifact_id` to include an instance key"). This
        stays a pure type identifier; the instance dimension is carried
        as a new, separate, additive `instance_id` field on
        `NodeExecutionIdentity`/`ProvenanceEvent` instead
        (`._instance_identifier`) -- the same "orthogonal, additive"
        pattern this whole issue has used consistently since Slice MI-A.
        """
        return f"{domain_type.__module__}.{domain_type.__qualname__}"

    @staticmethod
    def _instance_identifier(instance: "InstanceKey | None") -> str:
        """
        Slice MI-J: a stable string identifying `instance` for
        observability purposes (`NodeExecutionIdentity.instance_id`,
        `ProvenanceEvent.instance_id`) -- `repr(key.key)` for the
        resolved `InstanceKey` (`instance`, or `InstanceKey.singleton()`
        when `instance` is `None`), uniform for the singleton and for a
        real instance alike: `InstanceKey.singleton()`'s own private
        sentinel already `repr()`s to exactly the reserved default string
        `NodeExecutionIdentity`/`ProvenanceEvent` give `instance_id`
        (`reed.execution.instance_key._InstanceKeySingletonSentinel.
        __repr__`), so no special-casing is needed here for the
        singleton case.
        """
        key = instance if instance is not None else InstanceKey.singleton()
        return repr(key.key)

    def _input_revisions(
        self, flow_node: "FlowNode", instance: "InstanceKey"
    ) -> "tuple[dict[type, ArtifactVersion], dict[type, InstanceKey]]":
        """
        The revisions of the inputs a firing uses, read when it starts (Reed
        3, S17): for each non-collective consumed type, the version of the
        record it reads (its own instance first, else the singleton, as
        `_used_provenance_events` resolves it) and that instance.
        """
        singleton_key = InstanceKey.singleton()
        dependencies: dict[type, ArtifactVersion] = {}
        dependency_instances: dict[type, InstanceKey] = {}
        for descriptor in flow_node.consumed_artifacts:
            if descriptor.is_collective:
                continue
            resolved = instance
            record = self._repository.get_artifact_record(descriptor.domain_type, instance=instance)
            if record is None and instance != singleton_key:
                resolved = singleton_key
                record = self._repository.get_artifact_record(
                    descriptor.domain_type, instance=singleton_key
                )
            if record is None:
                continue
            dependencies[descriptor.domain_type] = record.version
            dependency_instances[descriptor.domain_type] = resolved
        return dependencies, dependency_instances

    def _used_provenance_events(
        self,
        flow_node: "FlowNode",
        identity: NodeExecutionIdentity,
        *,
        instance: "InstanceKey | None" = None,
    ) -> "list[ProvenanceEvent]":
        """
        Emits a durable `"used"` `ProvenanceEvent` per consumed Artifact type
        with a prior producer (only when `self._provenance_store` is
        configured -- Milestone O3/O4's own opt-in), and -- independently,
        Milestone O8, Slice O8b -- reports the same fact to the terminal
        `Presenter` via `on_artifact_consumed`, regardless of whether durable
        storage is configured. Presentation must never depend on the durable
        storage opt-in (docs/refactor/observability_invariants.md #35): a `Session` with no
        `storage_root` still renders `propagation` terminal output.

        Slice MI-J (fixing a genuine pre-existing bug, this slice's own
        SliceContract): looks up each consumed type's committed record
        under `instance` first (the firing's own instance), falling back
        to the singleton-scoped record if none exists there -- broadcast
        dependency precedence, mirroring `_effective_known_values`'s own
        precedence (Slice MI-G) exactly. The emitted event's own
        `instance_id` is the DEPENDENCY's resolved instance (whichever
        record was actually found), not necessarily `instance` itself, so
        it correctly matches that dependency's own "generated" event's
        group-by key even across a broadcast dependency. A
        `Collective`-marked consumed descriptor (Slice MI-H) is skipped
        entirely: it resolves to potentially many records across many
        instances at once, not a single (artifact, version, instance)
        triple a "used" event can cleanly attribute (disclosed scope
        decision, this slice's own SliceContract).
        """
        key = instance if instance is not None else InstanceKey.singleton()
        singleton_key = InstanceKey.singleton()
        events: list[ProvenanceEvent] = []

        for descriptor in flow_node.consumed_artifacts:
            if descriptor.is_collective:
                continue

            existing = self._repository.get_artifact_record(
                descriptor.domain_type, instance=key
            )
            resolved_instance = key
            if existing is None and key != singleton_key:
                existing = self._repository.get_artifact_record(
                    descriptor.domain_type, instance=singleton_key
                )
                resolved_instance = singleton_key

            if existing is None:
                # Nothing produced this type yet, for this instance or
                # for the singleton fallback -- no "used" event to emit
                # (there is no artifact_version to report).
                continue

            events.append(
                ProvenanceEvent(
                    event_type="used",
                    artifact_id=self._artifact_id(descriptor.domain_type),
                    artifact_version=existing.version.number,
                    node_execution_id=identity.node_execution_id,
                    node_id=identity.node_id,
                    execution_seq=identity.execution_seq,
                    instance_id=self._instance_identifier(resolved_instance),
                )
            )

            self._safe_presenter_call(
                self._presenter.on_artifact_consumed,
                identity,
                artifact_type=descriptor.domain_type.__name__,
                artifact_version=existing.version.number,
            )

        return events

    def _emit_generated_provenance_event(
        self,
        record: "ArtifactRecord",
        identity: NodeExecutionIdentity,
        *,
        instance: "InstanceKey | None" = None,
    ) -> None:
        """
        Emits a durable `"generated"` `ProvenanceEvent` (only when
        `self._provenance_store` is configured), and -- independently,
        Milestone O8, Slice O8b -- reports the same fact to the terminal
        `Presenter` via `on_artifact_generated`, regardless of durable
        storage configuration (see `_used_provenance_events` docstring).

        Slice MI-J: the emitted event's own `instance_id` is the firing's
        own `instance` (`._instance_identifier(instance)`) -- a produced
        artifact is never `Collective`-marked (Slice MI-H's marker
        applies only to consumed parameters), so this is always exactly
        correct, unlike `_used_provenance_events` there is no
        dependency-resolution ambiguity here.
        """
        if self._provenance_store is not None:
            self._provenance_store.append(
                ProvenanceEvent(
                    event_type="generated",
                    artifact_id=self._artifact_id(type(record.value)),
                    artifact_version=record.version.number,
                    node_execution_id=identity.node_execution_id,
                    node_id=identity.node_id,
                    execution_seq=identity.execution_seq,
                    instance_id=self._instance_identifier(instance),
                )
            )

        self._safe_presenter_call(
            self._presenter.on_artifact_generated,
            identity,
            artifact_type=type(record.value).__name__,
            artifact_version=record.version.number,
        )

    def _safe_presenter_call(self, hook, *args, **kwargs) -> None:
        """
        Milestone O7, Slice O7g (final invariant audit finding): call a
        `Presenter` hook, isolating any exception it raises so that a
        rendering failure (a broken terminal, a Rich/Console error, a
        custom `Presenter` subclass with a bug) can never change
        application semantics -- architectural invariant #25 ("Observability
        failures must never change application semantics"), extended here
        explicitly to the O7d/O7e Presenter hooks. `Presenter` is a pure
        observer of data Reed has already committed (Trace/Provenance/
        Recording); nothing a Presenter does can undo or affect that
        already-committed state, so a Presenter exception is swallowed
        rather than isolated into a reportable list (unlike
        `callback_failures`, which reports user-authored `on_output`
        callback failures because those are part of the Flow's declared
        behavior) -- there is no equivalent public surface for terminal
        rendering errors, and inventing one would risk becoming a second,
        competing observability channel.
        """
        try:
            hook(*args, **kwargs)
        except BaseException:  # noqa: BLE001 -- isolate any presenter/rendering failure
            pass

    def _record_trace_event(
        self, event_type: TraceEventType, identity: NodeExecutionIdentity
    ) -> None:
        """
        Milestone O5, Slice O5a: append one `TraceEvent` to `self.trace`
        (Level 1 Execution Trace, design record Section 11.1).
        Unconditional -- unlike Recordings/Provenance (Milestone O2-O4),
        Level 1 has no `storage_root` opt-in and no store to be `None`.
        """
        self._trace.record(
            TraceEvent(
                event_type=event_type,
                execution_id=identity.execution_id,
                flow_id=identity.flow_id,
                node_id=identity.node_id,
                node_execution_id=identity.node_execution_id,
                execution_seq=identity.execution_seq,
                timestamp=time.time(),
                submission=self._current_submission,
            )
        )

    def _record_session_trace(
        self,
        event_type: TraceEventType,
        submission: "int | None",
        node_id: str = "",
        *,
        detail: "str | None" = None,
    ) -> None:
        """Record one event of the session itself in the trace (Reed 3, I-18)."""
        self._trace.record(
            TraceEvent(
                event_type=event_type,
                execution_id=self._execution_id,
                flow_id=self.flow_id,
                node_id=node_id,
                node_execution_id="",
                execution_seq=0,
                timestamp=time.time(),
                submission=submission,
                detail=detail,
            )
        )

    # ------------------------------------------------------------------
    # Reed 3: states of nodes and their subscribers
    # ------------------------------------------------------------------

    def on_state_change(self, fn: "Callable[[StateChange], object]") -> None:
        """
        Subscribe `fn` to the changes of state of this session (Reed 3; the
        contract, Section 3; I-7, I-8, I-11).

        `fn(change)` receives a `StateChange` for every transition of the
        state of a node, every drop, every error that no node can be held
        for, and every announcement of quiescence made after the
        subscription, in the order in which the thread of Reed produced
        them. Calls are made by the dispatcher of notifications, one at a
        time, outside the path of propagation; an exception raised by `fn`
        is appended to `callback_failures`. `fn` may call feed and push.
        """
        with self._subscribe_lock:
            self._state_subscribers = (*self._state_subscribers, fn)

    def state(self, node: Callable) -> NodeRecord:
        """
        The record of `node` in this session: its state, the revision of
        its last committed value and the error of its last call, if it
        failed (Reed 3; the contract, Section 8). Immutable; consistent with
        some completed transition.
        """
        flow_node = self._find_flow_node(node)
        record = self._node_records.get(flow_node)
        state = self._displayed_state(flow_node)
        if record is None:
            return NodeRecord(node=node, state=state)
        if record.state is not state:
            return NodeRecord(
                node=record.node,
                state=state,
                revision=record.revision,
                error=record.error,
                submission=record.submission,
            )
        return record

    def _post_state_change(self, change: StateChange) -> None:
        for subscriber in self._state_subscribers:
            self._notify(subscriber, change)

    def _set_node_state(
        self,
        flow_node: "FlowNode",
        state: NodeState,
        *,
        revision: "int | None" = None,
        error: "BaseException | None" = None,
    ) -> None:
        """Record a transition of `flow_node`; report it if the state changed."""
        previous = self._node_records.get(flow_node)
        if revision is None and previous is not None:
            revision = previous.revision
        record = NodeRecord(
            node=flow_node.definition.function,
            state=state,
            revision=revision,
            error=error,
            submission=self._current_submission,
        )
        self._node_records[flow_node] = record
        self._report_state(flow_node, error)

    def _report_slow_firing(self, flow_node: "FlowNode", duration: float) -> None:
        """Report a def node above the limit of the session (I-10); never interrupts it."""
        self._record_session_trace("slow", self._current_submission, flow_node.node_id)
        _logger.warning(
            "Reed: the def node %s took %.1f ms, above the limit of %.1f ms of "
            "its session (a slow firing delays every event behind it; move long "
            "work to an async def node).",
            flow_node.node_id,
            duration * 1000,
            self._slow_firing_limit * 1000,
        )

    def _report_failure(self, flow_node: "FlowNode", exc: BaseException) -> None:
        """Record `flow_node` as failed with `exc` and report it (I-11, I-16)."""
        self._reported_error = exc
        self._record_session_trace("failed", self._current_submission, flow_node.node_id)
        self._set_node_state(flow_node, NodeState.FAILED, error=exc)

    def on_change(self, domain_type: type, fn: "Callable[[Any], object]") -> None:
        """
        Subscribe `fn` to the commits of `domain_type` (Reed 3; the contract,
        Section 3; I-7, I-8).

        `fn(value)` is called once for each commit of `domain_type` made
        after the subscription -- an external value applied by a push or a
        value returned by its producer, of any instance -- in the order of
        the commits, with the domain value. Calls are made by the dispatcher
        of notifications, one at a time, outside the path of propagation: a
        slow `fn` delays only the notifications after it, never the queue
        of events. An `async def` `fn` is run to its end before the next
        notification. An exception raised by `fn` is appended to
        `callback_failures` and delivery goes on. `fn` may call feed and
        push: that only submits new events.
        """
        with self._subscribe_lock:
            current = self._change_subscribers.get(domain_type, ())
            self._change_subscribers = {
                **self._change_subscribers,
                domain_type: (*current, fn),
            }

    def _notify_commit(self, value: object, *, producer: "FlowNode | None" = None) -> None:
        """
        Queue the notifications of one commit, strictly after it (Slice 2F;
        architectural_invariants.md #21-#23; Reed 3, I-7, I-8): first the
        `on_output` declared with the producer of the type, then every
        subscriber of `on_change` for the type, in the order of subscription.
        Nothing here runs a callback: the dispatcher does, on its own thread,
        so nothing a callback does can affect the commit or delay the queue.

        For an external value (`producer=None`), the `on_output` of the
        declared producer of the type, if any, is notified as well, as in
        Reed 2.
        """
        domain_type = type(value)
        if producer is None:
            producer = self._flow.dependency_graph.producer_of(domain_type)
        if producer is not None and producer.on_output is not None:
            self._notify(producer.on_output, value)
        for subscriber in self._change_subscribers.get(domain_type, ()):
            self._notify(subscriber, value)

    def __enter__(self) -> "Session":
        """A session is a context manager: `with flow.session() as session:` (correction F3)."""
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        """Close the session; an exception raised in the block is not suppressed."""
        self.close()

    def close(self) -> None:
        """
        Stop the session (Reed 3; the contract, Section 10, I-12).

        From then on push returns False. The events still in the queue are
        dropped (each drop is recorded and reported); the propagation in
        progress, if any, ends; whatever is still on the loop of Reed is
        cancelled and awaited, so that nothing of the session keeps running;
        the notifications already queued are delivered. Idempotent. Returns
        once the threads of the session have ended.
        """
        with self._pending_lock:
            if self._closed:
                return
            self._closed = True
            self._finalizer.detach()
            dropped = list(self._events)
            self._events.clear()
            self._queued_inputs = 0
        for event in dropped:
            self._record_session_trace("dropped", event.submission)
            self._post_state_change(
                StateChange(kind="dropped", submission=event.submission, detail="closed")
            )
        if not self._reed_thread.is_current and self._reed_thread.thread.is_alive():
            try:
                asyncio.run_coroutine_threadsafe(
                    self._cancel_tasks(), self._reed_thread.loop
                ).result(10)
            except RuntimeError:  # the loop is already closed
                pass
        self._reed_thread.stop()
        self._dispatcher.stop()

    def _find_flow_node(self, node: Callable) -> FlowNode:
        for flow_node in self._flow.flow_nodes:
            if flow_node.definition.function is node:
                return flow_node

        raise ValueError(
            f"{node!r} is not registered on this Session's Flow via "
            "Flow.add(...)"
        )
