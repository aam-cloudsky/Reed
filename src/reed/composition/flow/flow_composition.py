"""
Flow (Slice 1F, remainder of Priority 11 -- `Flow.add(...)`; Slice 2A,
part of Priority 11/12 -- `Flow.session()` / `Session` separation; Slice 2B,
part of Priority 13 -- adds a read-only `flow_nodes` accessor so
`Session.node_session(...)` can resolve a node function to its
`FlowNode`).

Slice 1F connected the composition collaborators already built in
Slices 1A-1E into the target composition surface
(docs/history/flow_composition_implementation_basis.md, "Move `@flow` Out
Of The Main API Path", "`Flow.add(...)`"; docs/history/refactor_priority_order.md,
Priority 11):

    NodeDefinition
        v
    Flow.add(...)
        v
    FlowNode
        v
    ArtifactDependencyGraph

`Flow` is an explicit composition object (docs/refactor/architectural_decision.md,
"Flow Composition"; docs/history/refactor_priority_order.md, Priority 11 target):
it owns `FlowNode` registrations and validates topology (unique producer,
self-flow) through one `ArtifactDependencyGraph` per `Flow` instance. It
owns no Session-specific execution state (architectural_invariants.md #4, #6:
`Flow != Session`).

`add(...)`'s `trigger_policy` and `on_output` are keyword-only (matching
`flow_composition_implementation_basis.md`'s recommended shape and
rejecting the positional-ambiguity forms it warns against). Both are
stored on the returned `FlowNode` as Flow-local composition metadata
only -- this slice does not evaluate `trigger_policy` or invoke
`on_output` (architectural_invariants.md #18-20: dirty state does not
imply execution, `TriggerPolicy` decides eligibility but nothing here
evaluates that eligibility, and `TriggerPolicy != on_output`).

Slice 2A (docs/refactor/architectural_decision.md, "Session"; architectural_invariants.md
#4, #6 -- `Flow != Session`, `Flow` owns no Session-specific execution state) adds
`Flow.session()`, which creates and returns a new `Session`
(`reed.execution.session.Session`) associated with this `Flow`. `Flow` itself
stores nothing about the `Session`s it has created -- no list, no counter,
no last-created reference -- so it remains a plain, reusable composition
object no matter how many times `session()` is called. `Session` owns a
distinct, `ArtifactRepository`-backed repository instance per `Session` (Slice 2A
follow-up) and a distinct `NodeSession` per materialized node (Slice
2B, `session.node_session(...)`) -- `Flow` and `FlowNode` acquire none of
that state; see `reed/execution/session.py`'s and
`reed/execution/node_session.py`'s module docstrings for the exact
scope of each.

Explicitly out of scope for this slice (Milestone 2, later slices):

    - `NodeSession` exists as of Slice 2B, but only as an
      ownership boundary owned by `Session` (`session.node_session(...)`);
      `Flow` itself gains no new capability from it beyond exposing
      `flow_nodes` for `Session` to resolve against. `NodeExecution`
      (2E) does not exist yet.
    - No `ArtifactRecord` wrapping/unwrapping (2C), no `NodeMemory`
      (2D), no `ctx.memory`/`ctx.last_output` runtime behavior (2D/2E).
    - `on_output` is never called; `trigger_policy` is never read for
      eligibility decisions. Both are inert metadata here.
    - No `.publish(...)`, no commit semantics, no callback dispatch
      (sync or async, 2F), no `callback_failures` (2F), no
      stateful-firing serialization (2G), no `ArtifactRepository`
      migration.
    - No `Flow.connect(...)` (docs/history/non-goals.md, "Manual Topology
      Connection"): topology is inferred from producer/consumer artifact
      types via `ArtifactDependencyGraph`, not from an explicit connect
      step.
    - No new node-participation identity semantics
      (docs/history/non-goals.md, "Multiple Registrations of the Same Node
      Definition") -- unchanged from Slice 1C.

This class is unrelated to the old, decorator-bound
`reed.composition.flow.flow.Flow` (current-behavior, regression-protected,
`Generic[P, R]`, owns `_nodes`/materialization/execution) -- that class is
never imported by `reed/__init__.py` and is left untouched. The two
happen to share a class name in different modules; only this one is
exposed as the top-level `reed.Flow`.
"""

from __future__ import annotations

import inspect
import hashlib
import sys
from typing import Callable, TypeVar

from reed.composition.flow.artifact_dependency_graph import ArtifactDependencyGraph
from reed.composition.flow.flow_node import FlowNode
from reed.composition.flow.input_policy import InputPolicy
from reed.composition.flow.trigger_policy import TriggerPolicy
from reed.composition.node.domain_node_description import DomainNodeDescriptionBuilder
from reed.execution.session import Session
from reed.observability.presentation import PresentationPolicy


OutputT = TypeVar("OutputT")


class Flow:
    """
    Explicit Flow composition object (target architecture, Slices 1F,
    2A, and 2B).

    See module docstring for the exact scope. Owns `FlowNode`
    registrations and one `ArtifactDependencyGraph` for topology
    validation; owns no Session-specific execution state, including after
    `session()` is called any number of times. `flow_nodes` (Slice 2B) is
    a read-only view of those registrations, added so `Session` can
    resolve a node function to its `FlowNode` without reaching into
    `Flow`'s private internals.
    """

    def __init__(self) -> None:
        self._flow_nodes: list[FlowNode] = []
        self._dependency_graph = ArtifactDependencyGraph()
        self._input_policies: dict[type, InputPolicy] = {}

    def set_input_policy(self, domain_type: type, policy: InputPolicy) -> None:
        """
        Declare the policy of `domain_type` as an input (Reed 3; the
        contract, Section 5): what a push of that type meets when the chain
        it reaches is busy. Types without a declaration are LATEST_WINS.
        Applies to the sessions created afterwards and to those already
        running, from their next push.
        """
        if not isinstance(policy, InputPolicy):
            raise TypeError(f"policy must be an InputPolicy, got {policy!r}")
        self._input_policies[domain_type] = policy

    def input_policy(self, domain_type: type) -> InputPolicy:
        """The policy declared for `domain_type`, LATEST_WINS by default."""
        return self._input_policies.get(domain_type, InputPolicy.LATEST_WINS)

    @property
    def input_policies(self) -> "dict[type, InputPolicy]":
        """The declared policies, by type (a copy)."""
        return dict(self._input_policies)

    @property
    def flow_nodes(self) -> tuple[FlowNode, ...]:
        """
        This `Flow`'s registered `FlowNode` participations, in
        registration order (Slice 2B).

        A read-only snapshot -- mutating the returned tuple is not
        possible, and mutating it would not affect `Flow`'s own
        registrations either way. Added so `Session.node_session(...)`
        can resolve a node function to its `FlowNode` without
        reaching into `Flow`'s private internals.
        """
        return tuple(self._flow_nodes)

    @property
    def flow_id(self) -> str:
        """
        This `Flow`'s stable observability identity (Milestone O1, Slice
        O1a/O1b; docs/refactor/observability_design.md Section 18 -- `flow_id`/
        `node_id` cross-session stability).

        Deterministically derived from the ordered tuple of this Flow's
        registered `FlowNode.node_id` values: a SHA-256 digest (first 16
        hex characters -- short enough to be usable in a path/filename,
        long enough that accidental collision is not a practical
        concern) of those ids joined by `"|"`, in registration order.

        This is computed fresh from `self._flow_nodes` on every access,
        never cached: `flow_id` is a pure function of "which FlowNodes
        are registered, in what order" at the moment it is read, so a
        Flow that is still being composed (nodes added after an earlier
        read) is never stuck with a stale value.

        Two consequences, both intentional (docs/refactor/observability_design.md
        Section 17.1/17.2 and Section 18):

        1. Running the same script twice (the same sequence of
           `Flow.add(...)` calls) in two separate OS processes produces
           the same `flow_id` both times -- no user-supplied name or
           identifier is required (docs/refactor/observability_non_goals.md
           Section 8: no `name=` parameter on `Flow.add(...)`).
        2. A code change to the Flow's composition (a node added,
           removed, or reordered) changes `flow_id` automatically, as a
           direct consequence of this deterministic derivation -- there
           is no separate "should this force a new flow_id" mechanism
           to design, because `flow_id` was never an independent,
           storable value in the first place.

        Known, accepted limitation: two independently authored Flows
        that happen to register the exact same sequence of node
        functions (same modules, same qualified names, same order)
        collide on `flow_id`. This is considered acceptable given how
        narrow and low-stakes that coincidence is in practice; it is not
        the "some UUID will do" shortcut `observability_non_goals.md`
        Section 10 warns against; it is a documented trade-off of a
        specific, deterministic derivation.
        """
        joined = "|".join(flow_node.node_id for flow_node in self._flow_nodes)
        digest = hashlib.sha256(joined.encode("utf-8")).hexdigest()
        return digest[:16]

    @property
    def dependency_graph(self) -> ArtifactDependencyGraph:
        """
        This `Flow`'s `ArtifactDependencyGraph` (Slice 2H).

        A minimal, read-only accessor mirroring the `flow_nodes`
        property's exact precedent above -- added so `Session.push()`
        can query `consumers_of(...)` to discover cascade-eligible
        FlowNodes without reaching into `Flow`'s private state or
        `Session` duplicating a second producer/consumer index of its own.
        The graph instance itself is the same one `add(...)` already
        registers every `FlowNode` against; this property does not
        construct a new one or copy it.
        """
        return self._dependency_graph

    def add(
        self,
        function: Callable[..., OutputT],
        *,
        trigger_policy: TriggerPolicy = TriggerPolicy.ALL_INPUTS_CHANGED,
        on_output: Callable[[OutputT], object] | None = None,
        timeout: float | None = None,
        require_current: bool = False,
    ) -> FlowNode:
        """
        Register `function` as a Flow-local node participation.

        Builds a `DomainNodeDefinition` (Slice 1B, via Slice 1A's
        signature parser -- this is where self-flow and `NodeContext`
        output-type validation happen), wraps it in a `FlowNode` (Slice
        1C) carrying `trigger_policy`/`on_output` as composition
        metadata, registers it against this Flow's
        `ArtifactDependencyGraph` (Slice 1D -- unique-producer and
        self-flow validation at the composition level), and returns the
        `FlowNode`.

        `timeout` (Reed 3) is the time limit, in seconds, of a task of an
        `async def` node; it is refused for a def node, which cannot be
        interrupted (I-10). `require_current` (Reed 3; the rule of the
        correction F2) is the policy of the
        node as a consumer: by default it fires with the last committed
        values of its inputs, even if no longer current; with True it waits
        while, anywhere up the chain of one of its inputs (for the instance
        it reads), a call is in progress or the last call failed or was
        cancelled, and fires with current, consistent inputs once the chain
        settles. A producer that simply did not fire does not block it.
        Availability is not affected: the previous values stay readable in
        snapshots either way.

        `trigger_policy` and `on_output` are keyword-only: this is what
        makes `flow.add(my_node, callback, policy)` a `TypeError` rather
        than an ambiguous positional call.

        Annotation resolution: normal `typing.get_type_hints`
        resolution (via `function`'s own defining module globals) is
        always the primary path. Only if that raises `NameError` does
        this method retry once using its own immediate caller's local
        namespace, as a narrow, best-effort compatibility fallback for
        a node function defined and registered inline -- see
        `domain_signature.py`'s module docstring for the full
        rationale and limits.
        """

        try:
            definition = DomainNodeDescriptionBuilder(function).build_definition()
        except NameError:
            # Slice 1F follow-up (maintenance, not a new architectural
            # slice): normal resolution above already failed. Retry
            # exactly once using this method's own immediate caller's
            # local namespace -- a best-effort compatibility fallback,
            # not general lexical-scope resolution -- so a node
            # function defined and registered immediately inline (for
            # example `def node(...): ...; flow.add(node)`) can still
            # reference a name (such as NodeContext) imported only in
            # that caller's local scope. This does not generalize to
            # functions returned through wrapper/factory scopes -- only
            # the direct caller of `add(...)` is inspected, and only
            # once. If frame introspection itself is unavailable
            # (non-CPython interpreters), `caller_globalns` stays
            # `None` and the retry fails the same way the first
            # attempt did, propagating the original `NameError`.
            try:
                caller_globalns = dict(sys._getframe(1).f_locals)
            except (AttributeError, ValueError):
                caller_globalns = None

            definition = DomainNodeDescriptionBuilder(
                function, extra_globalns=caller_globalns
            ).build_definition()

        if timeout is not None:
            if not inspect.iscoroutinefunction(function):
                raise ValueError(
                    "timeout applies only to an async def node: a def node runs "
                    "inline and cannot be interrupted (Reed 3, I-10)."
                )
            if timeout <= 0:
                raise ValueError("timeout must be a positive number of seconds.")

        flow_node = FlowNode(
            definition=definition,
            trigger_policy=trigger_policy,
            on_output=on_output,
            timeout=timeout,
            require_current=require_current,
        )

        self._dependency_graph.register(flow_node)
        self._flow_nodes.append(flow_node)

        return flow_node

    def session(
        self,
        *,
        storage_root: str | None = None,
        observability: "str | PresentationPolicy | None" = None,
        queue_size: int = 1000,
        slow_firing_limit: float = 0.05,
    ) -> Session:
        """
        Create a new `Session` -- one concrete execution instance of this
        `Flow` (Slice 2A; docs/refactor/architectural_decision.md, "Session").

        Each call returns a distinct `Session`. `Flow` records nothing
        about the `Session`s it creates, so it remains a reusable
        composition object -- `add(...)` can still be called, and
        `session()` can be called again, after any number of prior
        `session()` calls.

        Reed 3: the session starts its own thread and event loop, and its
        dispatcher of notifications; it is quiescent and empty when it is
        returned, and `close()` ends it. `queue_size` bounds the events
        waiting in its queue (a push beyond it returns False);
        `slow_firing_limit`, in seconds, is the duration above which a
        firing of a def node is reported (I-10). See
        `reed/execution/session.py` for the contract.
        """
        return Session(
            self,
            storage_root=storage_root,
            observability=observability,
            queue_size=queue_size,
            slow_firing_limit=slow_firing_limit,
        )
