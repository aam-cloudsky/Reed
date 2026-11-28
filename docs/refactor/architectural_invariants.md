# Reed Architectural Invariants

These invariants must remain true throughout the refactor.

They summarize established architectural decisions.
They do not introduce new architecture.

Numbering is stable and append-only: existing SliceContracts reference invariants by
number (`required_invariants: [...]`), so an existing item's number is never reused for
a different meaning, even when the item's wording is updated for a rename (e.g. `Run`
became `Session` in issue #22; the invariant numbers did not change).

## Lifecycle

1. `NodeDefinition != FlowNode`
2. `FlowNode != NodeSession` (was `NodeRuntime`, renamed in issue #22)
3. `NodeSession != NodeExecution`
4. `Flow != Session` (was `Run`, renamed in issue #22)
5. `NodeDefinition` owns no Session-specific state.
6. `Flow` owns no Session-specific execution state.

## Artifact Model

7. `Domain Value != ArtifactRecord`
8. Domain type defines artifact semantic identity.
9. Artifact identity != artifact version.
10. One artifact type has one *declared* producer per Flow (`DuplicateArtifactProducerError`).
    This governs `Flow.add(...)`-registered `FlowNode`s only — see invariant 30 for
    `Session.feed()`'s deliberate exemption.
11. A Node cannot consume and produce the same artifact type, except through a
    `Sampled` input (`Annotated[T, Sampled]`, issue #29). That input is a unit
    delay: it reads the value committed before the firing (the node's previous
    output, or a later `feed()`) and never triggers the node. A triggering
    self-input is rejected at `Flow.add(...)`.

## Context and State

12. `NodeContext != InputPort`
13. `NodeContext` exposes only `memory` and `last_output`.
14. `NodeMemory` belongs to `Session × NodeSession × InstanceKey` (updated at
    Slice MI-F, docs/refactor/multi_instance_execution_plan.md, R4 decision --
    per-instance is the resolved scope; the pre-multi-instance meaning, `Session
    × NodeSession` alone, is preserved exactly under `InstanceKey.singleton()`,
    so this is a wording update, not a behavior change, for every existing
    single-instance flow).
15. `NodeMemory != last_output`.
16. Different Sessions must not share NodeMemory.
17. Stateful NodeSession firings are serialized.

## Execution

18. Dirty state does not imply immediate execution.
19. `TriggerPolicy` decides execution eligibility.
20. `TriggerPolicy != on_output`.
21. `on_output` executes only after successful commit.
22. `on_output` receives domain values.
23. `on_output` failure does not undo a committed artifact.

## Public Boundary

24. User Nodes consume and produce domain values.
25. Reed owns wrapping and unwrapping of internal artifact records.
26. Internal runtime infrastructure must not leak through `NodeContext`.

## Versioning, Origin, and Feed/Push/Snapshot (issue #22)

27. `ArtifactRecord` is mutated in place on each commit (`ArtifactRecord.advance()`);
    the same object persists in the repository for a type's whole lifetime, it is not
    replaced by a new object per commit. (This reverses the pre-#22 invariant that a
    committed `ArtifactRecord` is never mutated after the fact; see
    `docs/refactor/session_snapshot_decision.md` §7 for why this was verified safe.)
28. An artifact's next version is always derived from that type's *current*
    `ArtifactRecord` in the repository (`.next()` if one exists, else
    `ArtifactVersion.initial()`) — never from a private, per-node or per-type running
    counter. This applies uniformly to both a node firing and `Session.feed()`.
29. `ArtifactOrigin` has exactly two values, `NODE` and `EXTERNAL`. Every commit path
    sets it explicitly and there is no default; a committed record's origin is never
    unset or a third "pending" value.
30. `Session.feed()` does not participate in the declared `Flow`/`ArtifactDependencyGraph`
    and is exempt from invariant 10: it may commit a value for a domain type that
    already has a declared producer node, without raising
    `DuplicateArtifactProducerError`.
31. `Session.feed()` never evaluates eligibility or fires a node. Only `Session.push()`
    does. *Reed 3: replaced by I-4; `push()` only submits an event, and the consumer
    fires the nodes for it.*
32. `Session.push()` returns `None`. *Reed 3: replaced by I-4 and I-18; `push()`
    returns `True` or `False`.*
33. `Session.snapshot()` returns the full current repository state as plain domain
    values only (never `ArtifactRecord`), reflecting the moment it is called; it
    retains no history of earlier snapshots or pushes.

## Superstep Execution (issue #31)

34. A `(FlowNode, instance)` pair fires at most once per `Session.push()`. An arrival at
    a node that already ran in the current `push()` is recorded and takes effect in the
    next `push()`. Along a feedback loop, this is an implicit unit delay.
35. A `FlowNode` runs only after every producer of its inputs (triggering, sampled or
    collective) that may still fire in the current `push()` has fired or has been found
    not eligible. When no node is ready, a loop that waits on nothing outside itself is
    released at one node, chosen by: waiting on the loop only through `Sampled` inputs,
    then first reached by the change front, then registration order.
36. Workers of one superstep read the state committed before the superstep. Their
    outputs are committed together at the barrier that closes it. If any worker raises,
    nothing from that superstep is committed (values, versions, `last_output`,
    provenance), the node memories it touched are restored, and the exception
    propagates. Supersteps committed earlier in the same `push()` stay committed.
37. Iteration order during a `push()` is a function of the `Flow`'s composition and the
    inputs: registration order for nodes, fan-out order for instances. It never depends
    on `id()`-based hashing.
38. `Session.push()` calls on one `Session` are serialized across threads; a call from
    inside a running `push()` on the same thread raises `RuntimeError`. *Reed 3: replaced
    by I-2 and I-8; propagations never overlap, and a push from a callback or a node
    submits a new event.*
39. A `Collective[T]` input is triggering. Its arrival is the set of
    instances of `T` as a whole: everything committed at one barrier, in one
    `feed_instances()` call, or removed by `remove_instance()` counts as one change.

## Staged Input and Output Typing (issue #34)

40. `Session.feed()`, `feed_instances()` and `remove_instance()` stage an operation
    keyed by (domain type, instance); the last operation on a key wins and there is no
    queue. `Session.push()` applies the staged operations when it starts, before
    planning. An operation staged during a `push()` takes effect in the next `push()`.
    `Session.snapshot()` never shows staged operations. *Reed 3: replaced by I-5 and
    I-19; the staging stays, a push admits it as one event, and each call is atomic.*
41. A node's result has exactly its declared output type (generic aliases by origin,
    unions by member). Otherwise the worker raises `TypeError` and invariant 36 applies.
42. Node memory transitions follow the superstep: a firing whose superstep fails leaves
    the node's memory as it was before the superstep.

## Reed 3: the asynchronous engine

Reed 3 gives every session a thread running an asyncio event loop, with one
queue of events and one consumer that runs one propagation per event. Invariants
1 to 30, 33 to 37, 39, 41 and 42 are kept, with "per `push()`" in 34 read as "per
propagation"; 31, 32, 38 and 40 are replaced as marked above. The contract was
written and approved before the code (thesis atlas, "Reed 3: the execution
contract"); the column State says in which stage each invariant was implemented. Each
has a test in tests/contract, listed in tests/contract/test_state_changes_complete.py,
which also checks this table. Release 3.0.0 implements all of them.

| # | Invariant | Replaces | State |
|---|---|---|---|
| I-1 | Only the consumer writes the repository. | New | Implemented (stage 1) |
| I-2 | Propagations never overlap. Each observes the state committed before it began, whatever tasks are running. | 38 | Implemented (stages 1, 2) |
| I-3 | Tasks never write the repository. A task reads only the inputs it was started with, and its result enters only as an event. | New | Implemented (stage 2) |
| I-4 | `feed` and `push` never wait. `push` returns `True` once its event is admitted, `False` if it is refused; on `False` the staged values stay staged. | 32, 31 | Implemented (stages 1, 3) |
| I-5 | An input is merged with another only when its type is declared latest wins and the other is a push of the same type still waiting; otherwise two pushes are two events. Reed never infers that two pushes are equivalent. | 40 | Implemented (stage 3) |
| I-6 | `snapshot` returns the state of a completed propagation, never a partial one. | 33, made explicit across threads | Implemented (stage 1) |
| I-7 | Every commit, and every change of state of a node, emits an event. Notifications follow the order of the commits for each subscriber. | New | Implemented (stage 1) |
| I-8 | Notifications are delivered by one sequential dispatcher, outside the path of propagation, in the order of the commits. No callback can block the queue; a slow callback delays only the notifications after it; an exception in a callback is recorded and does not stop the dispatcher. A callback may feed and push. | 21 extended | Implemented (stage 1) |
| I-9 | The result of a task is validated before it is committed: a result overtaken by a newer call of the same node is dropped, and the drop is recorded. | New | Implemented (stage 2) |
| I-10 | A def node must not block. Reed measures every firing and reports those that exceed a limit. | New | Implemented (stage 1) |
| I-11 | The session is quiescent if and only if the queue is empty and no node is running. Quiescence says nothing about success. | New | Implemented (stages 1, 2) |
| I-12 | After closing, no task of the session is running. Cancellation is local. | New | Implemented (stages 1, 2) |
| I-13 | An `async def` node has no memory of node (`NodeContext`). | 17 and 42, for async def nodes | Implemented (stage 2) |
| I-14 | Admission is decided atomically by `push`. `can_push` and the events of admission are advisory. | New | Implemented (stage 3) |
| I-15 | The four dimensions (node, artifact, admission, external service) are independent. | New | Implemented (stage 4) |
| I-16 | A refusal by a service is a value returned by its node; failure of a node is technical only. | New | Implemented (stage 2) |
| I-17 | Reed knows no rule of the business. It exposes the conditions of execution of its graph; the application decides what to do with them. | New | Design rule (checked by review) |
| I-18 | Every admitted push gets a submission number, increasing within the session; every event it causes carries that number. `push` returns only `True` or `False`. | New | Implemented (stage 1) |
| I-19 | Each call of `feed` and `push` is atomic. The staged values are shared by all threads; Reed does not isolate the staging of one thread from that of another. | 40, made explicit across threads | Implemented (stage 1) |
| I-20 | Under preserve all, the results of a node are committed in the order of its firings; failure, cancellation and time limit advance that order. | New | Implemented (stages 2, 3) |

### Decisions taken to implement stages 2 to 4 (provisional, for review)

These points were open in the contract. They were taken during the
implementation, within what the contract says, and are recorded here so that
they can be reviewed and changed.

- **Order under preserve all, for a node reached by inputs of different
  policies (I-20).** Every firing of a node and instance gets a number, and
  its results are committed in that order, whatever the policy of the input
  that triggered it. The policy of an input decides only admission (refuse,
  merge) and cancellation. A newer firing cancels an older task of the same
  node and instance only when both were triggered by inputs declared latest
  wins; a task triggered by a preserve-all input is never cancelled by a
  newer firing (only by its time limit or by close()).
- **A def node has no WAITING state of its own.** WAITING is reported for the
  nodes downstream of a running task. A def node runs inline inside one
  propagation, so the nodes after it are not reported as waiting.
- **Busy chain, for REJECT_WHILE_RUNNING.** The chain of a type is busy
  while a task of a node downstream of it has started and its end has not
  been processed, or while a push of the type waits in the queue or is
  being processed. The end of a task and its entry in the queue are one
  atomic step, so no push sees the chain idle in between.
- **Merging, for LATEST_WINS.** A push is merged only with the last event of
  the queue, when that event is a push still waiting with exactly the same
  types, all latest wins; merging with an earlier event would change the
  order of effects. The merged event takes the newer submission number; the
  older submission is reported as dropped ("merged into submission N") and
  traced as "merged".
- **Interface names.** `flow.set_input_policy(Type, InputPolicy.X)`,
  `flow.input_policy(Type)`, `session.can_push(Type) -> PushAdmission`,
  `flow.add(..., timeout=seconds)` (async def nodes only),
  `flow.session(queue_size=..., slow_firing_limit=...)`.
- **Siblings of a failing worker.** When a superstep fails, the node that
  raised becomes FAILED and the other nodes that ran in that superstep become
  CANCELLED: their results were rolled back with it.

### Corrections after the end-to-end tests (2026-11-28)

End-to-end tests (tests/e2e) found four defects; they were corrected with the
rules recommended to and approved by the maintainer:

- **I-6 and I-8: the snapshot seen by a callback.** The notifications of a
  propagation are held until its snapshot is published, then delivered in
  order; a callback finds in `snapshot()` at least the state that notified
  it (it may be newer, if another propagation has ended since).
- **`require_current`, per instance and after a failure.** A consumer that
  requires current inputs does not fire while, up the chain of one of its
  inputs and for the instance it reads (every instance for a Collective
  input), a call is in progress ("input pending") or the last call failed
  or was cancelled ("input not current"). A producer that simply did not
  fire, because of its own trigger policy, does not block it, so no
  consumer is stuck behind an ALL_INPUTS_CHANGED node; a Sampled self-input
  is a unit delay and is not followed. A blocked consumer is reported
  WAITING with the reason, keeps its freshness, and fires once the chain
  settles.
- **I-12: the life cycle of a session.** A session is a context manager. Its
  threads hold no reference to it; a session collected without `close()`
  emits `ResourceWarning` and ends its threads, cancelling its tasks. The
  test suite treats `ResourceWarning` as an error.
- **The bound of the queue** counts only pushes waiting in it; the results of
  tasks cannot be refused and do not count. Refusals and merges are traced
  with a detail.
