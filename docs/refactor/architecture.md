# Reed Architecture

Reed is a computational framework for coordinating interdependent transformations through typed artifacts, explicit dependency structure, and reactive propagation. A user models a domain as a set of typed values and the transformations between them; Reed turns that model into an executable dataflow, decides what must recompute when something changes, and keeps a single authoritative record of every artifact it produces along the way.

A Flow defines the computation. A Session gives that computation state. `feed()` introduces change, `push()` propagates it to quiescence, and `snapshot()` captures the resulting state.

This document describes Reed's architecture at the level of concepts and mechanisms, independent of any particular class or data structure. Concrete names appear only for orientation.

---

## Architectural Overview

Reed's design rests on three ideas held apart on purpose:

1. **Composition and execution are separate.** Defining a computation, wiring it into a dataflow, and giving it a running, stateful context are three different scopes with three different lifetimes.
2. **Committing a value gives it identity.** The domain value a transformation returns becomes an artifact, carrying identity, version, and provenance, only once Reed commits it.
3. **Detecting a change and deciding to act on it are separate steps.** Change propagates through the dependency graph continuously. Whether that propagation causes a node to execute is a separate, explicit policy decision.

These three separations recur throughout the architecture and are the basis for the four layers below.

A fourth idea sits alongside the first three, orthogonally rather than sequentially:

4. **Executing a computation and understanding it are separate activities.** Running a reactive dataflow to completion tells an observer nothing, by itself, about which computational activities actually occurred, which versions of which data participated in them, or which domain-specific quantities were observed along the way. A runtime that only computes has already discarded the information a scientist, an operator, or a future version of the same system would need to reconstruct what happened.

This fourth idea is a second plane of concern, standing beside the first three rather than after them: a **computational plane**, which decides what is computed and when, and an **observation plane**, which decides what can be reconstructed about that computation after (or during) the fact. Every mechanism in the computational plane can, in principle, run with the observation plane silent; every mechanism in the observation plane exists only to describe activity the computational plane already decided to perform. Neither plane is allowed to alter the other's outcome: an observation is never permitted to change what was computed, and computation is never permitted to depend on whether anything is watching.

```mermaid
flowchart TB
    subgraph CP["Computational Plane"]
        direction TB
        DM["Dependency Management"]
        RP["Reactive Propagation"]
        SS["State Synchronization"]
        BC["Runtime Coordination"]
        DM --> RP --> SS --> BC
    end
    subgraph OP["Observation Plane"]
        direction TB
        ET["Execution Trace"]
        DP["Data Provenance"]
        IN["Instrumentation"]
        PR["Presentation / Export"]
        ET --> PR
        DP --> PR
        IN --> PR
    end
    CP -.->|"activity to observe"| OP
```

The computational plane is described first, in Sections 1 through 4, exactly as it was before this document incorporated the observation plane. The observation plane is described in Section 5. The two-plane framing itself is the more important structural fact: a reader who has understood Sections 1-4 has understood everything necessary for Reed to compute correctly; Section 5 answers a different question, about what can be known of that computation afterward, and depends on Sections 1-4 for its vocabulary (artifacts, versions, firings, commits) without changing any of their guarantees.

```mermaid
flowchart BT
    B["1. Bus Coordination"]
    S["2. Shared-State Synchronization"]
    D["3. Dependency Management"]
    P["4. Reactive Propagation"]

    B -->|"coordinates communication"| S
    S -->|"maintains authoritative artifacts"| D
    D -->|"defines producer/consumer structure"| P
```

**Computational Plane**

| Layer | Question it answers |
|---|---|
| Bus Coordination | How do components communicate? |
| Shared-State Synchronization | Where does authoritative truth live, and what is merely local? |
| Dependency Management | What depends on what? |
| Reactive Propagation | What must react when something changes, and when? |

**Observation Plane** (orthogonal to the above, not a fifth row appended to it; see Section 5)

| Concern | Question it answers |
|---|---|
| Execution Tracing | What happened? |
| Data Provenance | Why did this value exist? |
| Instrumentation | What domain-specific property did the application choose to observe? |

---

## Architectural Principles

### Composition and Execution Are Separate Lifecycle Scopes

Reed distinguishes five nested scopes, each strictly contained in the next:

```text
Computational Definition -> Flow Participation -> Session -> Propagation -> Individual Firing
```

- A **computational definition** is a reusable unit of computation: a typed transformation from declared inputs to a declared output. It carries no notion of any particular flow or session.
- **Participation in a Flow** is what happens when a definition is added to a composition boundary (a **Flow**). The same definition may participate in more than one Flow, or in principle more than once in the same Flow; participation gives it a place in a topology. The definition's logic itself is never duplicated.
- A **Session** is one concrete, long-lived, stateful context for a Flow. It persists across as many rounds of change as its caller introduces over its life, and owns its own authoritative artifact store and its own materialized runtime for every participating node. Two Sessions of the same Flow share no state: each gets its own artifact store. A session's characteristic shape is a sequence of `feed()` calls, each introducing change, interleaved with `push()` calls, each propagating that change to quiescence, and `snapshot()` calls that observe the resulting state, repeated as many times as the caller needs. This matches an established distinction in the literature between a stateless, single transmission and a session, defined as a temporary and interactive information interchange between two or more communicating devices: a stateful connection that persists and accumulates state across many such interchanges.
- A **propagation** is one bounded reactive cascade within a Session: everything that happens, hop after hop, seeded by the commits a single `push()` call is responsible for, until the graph reaches quiescence. A session may contain many propagations over its life, one per `push()` call. Eligibility within one propagation is decided independently of any other: each starts fresh from whichever artifacts are currently dirty.
- An **individual firing** is one execution attempt of one node's participation, inside one propagation. A node's participation may fire many times over the life of a single propagation, once per qualifying arrival of new data, and many more times over the life of the session that contains many propagations.

This separation exists so that a reusable computation never accidentally carries state across unrelated Flows or unrelated Sessions, so that concurrent or repeated Sessions of the same Flow are independent by construction rather than by convention, and so that any one `push()`'s cascade is bounded and analyzable on its own terms without being confused with everything else the same long-lived session will ever do.

```mermaid
flowchart LR
    D[Computational Definition] -->|added to a Flow| P[Flow Participation]
    P -->|Flow opens a session| S[Session]
    S -->|feed, then push| G1[Propagation 1]
    S -->|feed, then push| G2[Propagation 2]
    G1 -->|qualifying data arrives| F1[Firing 1]
    G1 -->|qualifying data arrives| F2[Firing 2]
    G2 -->|qualifying data arrives| F3[Firing N]
```

Two further identities complete the picture, and belong to the artifact side of the same hierarchy rather than the node side: an **artifact identity** is stable for as long as its producer's participation exists, and an **artifact version** is one committed value of that identity, changing every time its record is advanced, whether the commit originates from a node's own firing or from a value fed directly into the session (Section 2). Every one of these seven scopes has a distinct lifetime, and no scope's identity is ever reused to stand in for another's:

| Identity scope | Stable across | Changes when |
|---|---|---|
| Computational definition | every Flow it participates in, every Session of every such Flow | the definition itself is redefined |
| Flow participation | every Session of the same composition | the composition's topology changes |
| Session | every propagation and every firing that occurs during it | a new, independent session begins |
| Propagation | every firing that occurs during one `push()`-driven cascade | the next `push()` begins a new propagation |
| Firing | nothing beyond itself, it is the smallest unit | the same participation is asked to compute again |
| Artifact identity | every version committed during one Session | the producer's computational role changes |
| Artifact version | nothing beyond itself, it is one committed value | its record is advanced, by a producer's commit or by a fed value |

This table is what later grounds the observation plane's own vocabulary (Section 5) without needing to introduce anything new: an execution trace is a record of firings against one Session, attributable within it to the propagation each firing belonged to; provenance is a record of which artifact versions a firing consumed and which it produced; and an instrument binding, introduced in Section 5, is simply this same identity discipline applied to observation instead of computation. A system that needed distributed identifiers to correlate work across process or machine boundaries would derive them from exactly this hierarchy. A session's identity, extended with a propagation's identity and a firing's identity, is already sufficient to correlate any observation with the specific computational activity that produced it, with nothing further to invent.

### Producer-Consumer Organization

Reed models computation as a graph of typed artifacts flowing between producers and consumers. A node consumes some artifacts and produces one artifact. Execution order is never stated by the user; it is inferred from which artifacts exist and which nodes need them.

```text
Artifact A -> Node 1 -> Artifact B -> Node 2 -> Artifact C
```

### Unique Producer Responsibility

Within one Flow, each artifact has exactly one node responsible for producing it, and, over the life of a Session, maintaining it. This is what allows Reed to infer a dependency graph purely from a Flow's composition: if an artifact exists, there is exactly one place its next version can come from, among the Flow's declared nodes. A node may not both consume and produce the same artifact identity. A stage that appears to transform a value into more of the same must be expressed as a new, distinct downstream identity instead.

### Shared and Local State Separation

Reed distinguishes two notions of state that must never be confused:

| State | Meaning |
|---|---|
| Authoritative (shared) state | The current, committed value of every artifact in a Session. The only state other nodes, and the outside world, can observe. |
| Node-local state | Private computational continuity a node keeps for itself, and a synchronized view of its own most recent committed result. Never authoritative for anyone but that node. |

A node may consult and update its own local state freely; it can never make that state visible to, or authoritative for, any other node.

### Change Establishes Possibility, Trigger Policy Decides Execution

An artifact changing does not by itself mean anything should run. Change establishes that dependents *may* be out of date; a separate, explicit **trigger policy** decides whether that possibility becomes an actual execution. This is the architectural boundary between "something happened" and "this should now run."

### Selective, Reactive Recomputation

Reed does not recompute a whole Flow when one artifact changes. A change propagates only through the part of the dependency graph that is actually reachable from it, and only nodes whose trigger policy judges them eligible actually fire. Propagation continues, hop after hop, until no further node becomes eligible. That is a **quiescent** state.

---

## 1. Bus Coordination

### Purpose

Bus Coordination is the substrate of communication: how requests, responses, and updates move between components without components needing direct references to each other.

A naive alternative, in which components hold direct references to one another and call each other synchronously, makes the set of collaborators for any one component implicit in its code rather than visible in its wiring, and lets a reaction to one message recursively trigger another message before the first interaction has finished, so cause and effect become impossible to separate once a handler's own side effects start calling back into the system that invoked it. Routing every interaction through a bus with an explicit, deferred flush phase avoids both problems at once: components are addressable by topic rather than by reference, and no interaction can recursively reenter another before it completes.

### Core Concepts

| Concept | Meaning |
|---|---|
| Bus | The communication mechanism that routes messages between components. |
| Topic | A semantic channel associated with a kind of interaction (e.g. contract, retrieve, synchronize, commit). |
| Message | A payload describing an operation or carrying data, paired with communication context. |
| Communication Context | Metadata needed to route and causally order a message: sender, recipient, topic, trace identifier, reply-to. |

```mermaid
sequenceDiagram
    participant N as Node
    participant B as Bus
    participant R as Repository

    N->>B: request
    B->>R: dispatch request
    R-->>B: response references request
    B-->>N: dispatch response
```

### Split-Phase Execution and Causal Ordering

Every interaction has two phases: **processing**, in which a receiver computes a local result, and **flush**, in which any communication side effects that processing generated are actually emitted. Side effects produced while handling one message are deferred until that interaction completes, rather than emitted immediately and recursively.

```mermaid
sequenceDiagram
    participant N as Node
    participant B as Bus
    participant R as Repository

    N->>B: Request
    B->>R: Dispatch request
    Note over R: Processing
    R-->>B: Defer reply
    Note over B: Current interaction completes
    Note over B: Flush deferred actions
    B->>R: Execute deferred action
    R->>B: Response
    B->>N: Dispatch response
```

This keeps cause and effect distinguishable even when a reaction to one message would otherwise trigger another message inline, and it gives every interaction a traceable identity.

### Guarantees

- causal ordering between interactions;
- explicit, non-recursive interaction boundaries;
- deterministic message processing;
- traceable request/response chains.

---

## 2. Shared-State Synchronization

### Purpose

This layer establishes where authoritative truth lives, and how a node's private view of the world stays consistent with it.

A naive design would let any node read and write shared values directly, in whatever representation is convenient at the call site. That collapses the domain value a transformation computes into the same thing as its committed, versioned, provenance-carrying record. Two nodes can then disagree about which value is current, or overwrite each other's commits, with no way to reconstruct afterward who produced what from which inputs. Reed avoids this by making commitment to authoritative state the only way a value becomes visible to anyone but its producer, and by deriving identity, versioning, and provenance from the artifact model rather than leaving them to be reinvented ad hoc at each call site.

### The Artifact Model

Reed distinguishes several things that a less careful design would collapse into one:

| Concept | Meaning |
|---|---|
| Domain value | The plain value a transformation actually computes. What the user's code sees and returns. |
| Artifact identity | What role that value plays in the computation: which position in the dependency graph it occupies, and who is responsible for producing and maintaining it. In Reed, the domain **type** *is* the artifact's semantic identity; two values of the same type occupying different computational roles must be given different types. |
| Artifact record | The single, identity-stable record Reed holds for one artifact identity. Reed advances it in place on every commit, the way a database record's logical identity persists across its own updates. The record you look up is always the same object, holding whatever is currently its most recent committed version. |
| Artifact version | One committed instance of an artifact's value over time. Identity is stable across a Session; version changes every time the record is advanced, whether by the responsible node committing a new value, or by a value fed directly into the session (see Artifact Origin, below). |
| Artifact origin | Which of exactly two sources produced a given committed version: `NODE` (a participation's own firing) or `EXTERNAL` (a value introduced directly into the session, bypassing the dependency graph; see `feed()`, Section 4). Every commit records its origin explicitly; there is no default, and no third, unset value. |
| Provenance | Metadata recorded alongside a committed version: which node produced it (absent when the origin is `EXTERNAL`) and which versions of its own inputs it was produced from. |
| Authoritative artifact state | The current committed version of an artifact, held by the one place in a Session that is allowed to be authoritative for it. |

```mermaid
flowchart LR
    A[Input Artifact] --> N[Producer Node]
    N --> B[Domain Value]
    B --> W[Committed Artifact Version]
    W --> Prov[Provenance]

    Prov --> O[Producer]
    Prov --> V[Version]
    Prov --> Dep[Consumed Input Versions]
```

A user node never manipulates artifact identity, versions, or provenance directly. It consumes and returns plain domain values. Reed derives artifact identity from the value's type, wraps and unwraps it at the node boundary, and manages versioning and provenance entirely on its own. This lets application code stay purely about domain meaning while Reed's execution machinery remains free to evolve underneath it.

### Node Lifecycle

A node's participation in a Session moves through a small number of phases:

```mermaid
stateDiagram-v2
    [*] --> ContractRegistration
    ContractRegistration --> Retrieval
    Retrieval --> Idle

    Idle --> Synchronization: shared state updated
    Synchronization --> Idle

    Idle --> Transformation: execution requested
    Transformation --> Commit
    Commit --> Idle
```

| Phase | Meaning |
|---|---|
| Contract Registration | The node declares which artifact types it consumes and which it produces. |
| Retrieval | The node's participation is materialized and given whatever local state it needs to begin. |
| Idle | The node's participation waits for relevant artifact changes or an explicit execution request. |
| Synchronization | Newly arrived values relevant to this node are recorded. |
| Transformation | The node computes a new domain value from its currently available inputs. |
| Commit | The produced value advances its artifact's record and becomes authoritative, with provenance and origin `NODE`. |

### Guarantees

- exactly one authoritative store of committed artifact state per Session;
- a firm separation between authoritative and local state;
- every committed artifact carries provenance, or is explicitly originless (`EXTERNAL`) when fed directly into the session;
- commit is an explicit, observable boundary. Nothing becomes authoritative silently, whether it originates from a node or from an external feed.

---

## 3. Dependency Management

### Purpose

Dependency Management answers what depends on what, purely from a Flow's composition, never from a manually declared execution order.

A design that instead asked the user to declare execution order directly would work until the topology changed: every reordering, insertion, or removal of a node would require re-auditing every ordering statement by hand, and an order that quietly fell out of sync with the actual data dependencies would fail silently rather than being rejected. Inferring the graph from producer-consumer relationships instead means an order is never stated as a separate fact that can drift from the dependencies it is supposed to reflect. It is recomputed, correctly, every time the graph itself changes.

### Producer-Consumer Graph

Nodes are edges between artifact-typed nodes in a graph: each node consumes some artifact types and produces one. The graph may branch (one artifact feeding several independent consumers) and join (one node consuming several artifacts at once):

```mermaid
flowchart LR
    A[Artifact A] --> C[Node C]
    B[Artifact B] --> C
    C --> D[Artifact D]
    C --> E[Artifact E]
    D --> F[Node F]
    E --> F
    F --> G[Artifact G]
```

### Unique Producer Responsibility, Revisited

Because each artifact type has exactly one producer within a Flow, the dependency graph is unambiguous by construction: consuming an artifact of a given type always means consuming a value whose origin and maintenance responsibility are already known. A Flow that would introduce two producers for the same artifact type, or a node that would consume and produce the same type, is rejected when the Flow is composed, before any execution takes place.

`Session.feed()` sits outside this rule by design. It behaves like a node whose function is the identity transformation, triggered manually rather than by the eligibility cascade, in the same sense that a declared node under `TriggerPolicy.MANUAL` is never eligible via the cascade and fires only on explicit request. Because feeding produces nothing beyond what the caller already supplied, it never competes with a declared node's responsibility for that type, and Reed lets it commit a value for a type that already has a declared producer. `ArtifactOrigin` records the difference: `NODE` for a declared producer's own commit, `EXTERNAL` for a value fed this way.

```text
Artifact identity = value role + responsible producer + position in the computation
```

An artifact's full identity combines its data type with its role and position in the computation. Two values with the same shape but different roles must be modeled as different types, so that the graph Reed infers reflects the computation's actual structure.

### Flow Boundary

A Flow is the composition boundary within which Reed can answer: which artifacts exist, which node produces each, which nodes consume each, and, from that, what would be affected if any one artifact changed. None of this requires the user to state an execution order. Order is a consequence of the graph.

### Guarantees

- explicit, inferred artifact dependencies;
- unambiguous producer responsibility for every declared node, with `Session.feed()` deliberately outside the declared graph;
- rejection of ambiguous or self-referential producer relationships at composition time, before execution;
- a firm separation between an artifact's data type and its architectural identity.

---

## 4. Reactive Propagation

### Purpose

This layer determines what must react when an artifact changes, and governs the mechanism by which a single committed value can cause a cascade of further computation across the whole reachable dependency graph, until nothing more is eligible to run.

A naive reactive design collapses "an input changed" and "this node should now run" into the same event, firing eagerly on every arrival. That either recomputes a multi-input join once per input instead of once per meaningful update, wasting work and, worse, sometimes producing results from a partial, not-yet-complete set of inputs, or, if it waits for every input naively, it can deadlock a node whose inputs never all change together. Separating change detection from a node's own trigger policy avoids both failure modes: a node only fires once its declared inputs are covered, and only when its own policy judges the resulting pattern of changes eligible.

### Core Concepts

| Concept | Meaning |
|---|---|
| Change | A new committed version of an artifact becoming available. |
| Feed | `Session.feed()`. Behaves like a node whose function is the identity transformation, triggered manually rather than by the eligibility cascade. It commits a value with origin `EXTERNAL` and never itself evaluates eligibility for other nodes. |
| Input role | Whether a declared input is **triggering** (its arrival is what a node's trigger policy evaluates for eligibility) or **sampled** (its most recent value is read when the node fires, but its own arrival never by itself makes the node eligible). |
| Execution eligibility | Whether a node whose triggering inputs have changed is actually allowed to fire now. |
| Trigger policy | An execution-eligibility policy of a declared `FlowNode`. It decides eligibility from the pattern of which of its *triggering* inputs have changed. `MANUAL` is never eligible via the cascade; it fires only on explicit request. |
| Commit | The act of advancing an artifact's record to a new authoritative version, the same act whether its origin is `NODE` or `EXTERNAL` (Section 2). |
| Push | `Session.push()`. The act of driving every currently dirty node to quiescence: one bounded propagation. |
| Observation | External notice of a commit, strictly after it has happened. |
| Quiescence | The state reached when no further node is eligible to fire. A propagation has run to completion. |

### The Reactive Cycle

A single committed value is the seed of a cascade. It may arrive as a node's own output, or be fed directly into the session with `feed()`; either way, `push()` is what actually drives that cascade to completion. Each committed artifact is checked against every node that consumes its type. For each such node, Reed records the arriving value, checks whether every one of that node's declared inputs now has some known value (a node can never be called with a missing input), and only then consults that node's trigger policy to decide eligibility from the pattern of its *triggering* inputs. A **sampled** input's arrival is recorded the same way, but never itself drives eligibility (see below). An eligible node fires using the most recent known value for each of its inputs, triggering or sampled alike; its result is committed with origin `NODE`, and that commit in turn seeds the same check for its own consumers. The cascade continues, hop after hop, within the same `push()` call, until no pending value produces a newly eligible node. The propagation then reaches quiescence and `push()` returns.

```mermaid
flowchart LR
    A[Artifact commits] --> R[Record arrival at each consumer]
    R --> F{All inputs\ncovered?}
    F -- no --> Wait[Wait for remaining inputs]
    F -- yes --> T{Trigger policy\neligible?}
    T -- no --> Wait2[Hold until eligible]
    T -- yes --> X[Node fires]
    X --> C[New artifact committed]
    C --> R
```

This single mechanism accounts for everything the reactive model needs to support:

- **Automatic multi-hop propagation**: a commit at one node can cause a chain of further commits several hops downstream, without any of it being restated by the caller.
- **Branching / fan-out**: one committed artifact can make more than one downstream node eligible at once; each is considered independently.
- **Multi-input joins**: a node with several declared inputs is only ever fired once every one of them has a known value, and, depending on its policy, only once the relevant *triggering* inputs have changed since its last firing.
- **Repeated updates**: a node's participation can fire many times across a Session's life, once per qualifying new arrival within any of the session's propagations. Nothing about the mechanism assumes a single firing per node, or a single propagation per session.
- **Quiescence**: a propagation runs in supersteps until every node that may still fire has fired or has been found not eligible (see "Superstep Execution" below). Each node runs at most once per `push()`, so a propagation always terminates, feedback loops included. This gives the session a well-defined settled state after each `push()`.

### Triggering and Sampled Inputs

Not every declared input should be able to cause a node to fire. A node that adjusts a raw reading using the most recently known calibration factor wants the reading's arrival to drive its eligibility, but does not want a mere update to the calibration factor, which may change far less often, to fire the node on its own, using a stale reading. Reed makes this an explicit, per-input declaration rather than an emergent property of arrival order: a **triggering** input's arrival is exactly what a node's trigger policy evaluates; a **sampled** input's most recent known value is read whenever the node does fire, but its arrival is invisible to eligibility.

This refines coverage; it does not replace it. A node still cannot fire until every declared input, triggering or sampled, has some known value. Sampled inputs relax only which arrivals matter for *when* to fire. Whether a value is available to fire *with* stays governed by coverage alone.

### Snapshot Stands Outside the Execution Hierarchy

A **snapshot** is a read of a session's current authoritative state, taken at the moment it is requested. It answers what is true right now. It carries no history of the propagations or firings that produced that state, and taking one has no effect on the session: it does not feed, push, or otherwise participate in the dependency graph. A snapshot stands to one side of the Session → Propagation → Firing hierarchy above, the way an isolated, point-in-time read of a store's committed values stands apart from the transactions that produced that state. This is the same sense in which a transaction is said to observe a state of the data as of when the transaction started, except here there is no transaction at all, only an observer reading whatever the session's authoritative state currently is. `Session.invoke()` made this ordering explicit at the API boundary in Reed 2: it fed, then pushed, then took a snapshot in one call, so change was introduced, propagated to quiescence, and only then observed. Reed 3 removed it: a push returns at once, and a snapshot is the state published by the last completed propagation (I-6), so the application observes through events (`on_change`, `on_state_change`) and reads a snapshot whenever it wants.

### Trigger Policy Gates Execution

Full coverage of a node's inputs is necessary but not sufficient for it to fire. A trigger policy is the second, independent gate, evaluated only over a node's *triggering* inputs. A sampled input's value is read when the node fires, but it never gates whether the node fires.

- fire on *any* triggering input changing, once every input has at least some value;
- fire only once *every* triggering input has changed since the node's last firing (a true join semantics, reset after each firing);
- never fire automatically, only in response to an explicit request.

The trigger policy belongs to the node's participation in the Flow. It is the one place application-specific eligibility logic lives, keeping "did something change" and "should this run now" strictly separate concerns.

```mermaid
flowchart LR
    subgraph ChangeDetection["Change Detection"]
        A[Artifact commits] --> B[Consumers discovered]
        B --> C[Inputs recorded, coverage checked]
    end
    subgraph Boundary["Trigger Policy Boundary"]
        C --> D{Eligible?}
    end
    subgraph Execution["Execution"]
        D -- yes --> E[Node fires]
    end
    D -- no --> W[Remains pending]
```

### Superstep Execution

A `push()` proceeds in discrete **supersteps**, in the sense of the Bulk Synchronous Parallel model (Valiant, "A bridging model for parallel computation", CACM 33(8), 1990, doi:10.1145/79173.79181). Every node in a superstep reads the state committed before it; the outputs it produces are held in a staging buffer and become visible only at the **barrier** that closes the superstep. Pregel uses the same model (Malewicz et al., SIGMOD 2010, doi:10.1145/1807167.1807184), and LangGraph names it "super-steps" (LangGraph docs, "Graph API overview").

Four rules govern which nodes run in each superstep (architectural invariants #34-#37):

1. **At most one firing per node and instance per `push()`.** A later arrival is recorded and takes effect in the next `push()`.
2. **A node waits for its pending producers.** A node runs only after every producer of its inputs that may still fire in the current `push()` has fired or has been found not eligible. In a diamond `S0 → B`, `S0 → C`, `(B, C) → D`, nodes `B` and `C` share the first superstep and `D` runs once, in the second, with both inputs from the same version of `S0`. This holds under `ANY_INPUT_CHANGED` and `ALL_INPUTS_CHANGED` alike, so no node ever runs on inputs derived from different versions of the same source (a *glitch*; Cooper & Krishnamurthi, ESOP 2006, doi:10.1007/11693024_20).
3. **Feedback loops carry an implicit unit delay.** When no node is ready, some nodes wait on each other. Only a loop that waits on nothing outside itself is released (a sink strongly connected component of the wait-for graph; Tarjan, SIAM J. Comput. 1(2), 1972, doi:10.1137/0201010). Inside it, the released node is chosen in this order: a node that waits on the loop only through `Sampled` inputs (the loop's declared delay), then the node reached first by the change front, then registration order. Along the loop the released node reads the values committed before this `push()`, which is the semantics of Lustre's `pre` operator (Halbwachs et al., Proc. IEEE 79(9), 1991, doi:10.1109/5.97300). A closed-loop controller and its plant therefore advance one step per `push()`.
4. **All or nothing at the barrier.** If any worker of a superstep raises, nothing from that superstep is committed: values, versions, `last_output` and provenance stay as they were, and the exception propagates. Earlier supersteps of the same `push()` remain committed.

**Fan-out and fan-in.** A node consuming one instance of a multi-instance type runs as one worker per instance (fan-out). A node consuming `Collective[T]` (a parameter typed `tuple[T, ...]`) runs after every worker of `T`'s producer, and receives the complete set of instances of one epoch (fan-in). The `Collective` input is a triggering input whose arrival is the set as a whole: all instances committed at one barrier (or in one `feed_instances()` call) count as one change, so the fan-in fires once and needs no other trigger. Inside a feedback loop this holds when the loop's delay is a `Sampled` edge (for example, workers sampling the previous aggregate); a loop made only of triggering and collective edges is broken by rule 3, and the node released there reads the previous epoch. This is the Scatter-Gather pattern (Hohpe & Woolf, *Enterprise Integration Patterns*, 2003) and the map/reduce split of Dean & Ghemawat (CACM 51(1), 2008, doi:10.1145/1327452.1327492).

**Jacobi, not Gauss–Seidel.** Because workers of one superstep read only the state committed before it, the update is synchronous: every worker computes from the previous epoch (a Jacobi update). A sequential update, where each worker reads values already produced by the workers before it in the same round (a Gauss–Seidel update), makes the result depend on evaluation order (Saad, *Iterative Methods for Sparse Linear Systems*, 2nd ed., SIAM, 2003, ch. 4). The staging buffer is the double-buffer technique (Nystrom, *Game Programming Patterns*, "Double Buffer").

**What is not rolled back.** Execution trace events (`node_started`, `node_finished`), presenter output and instrument recordings describe the attempt itself and are emitted when each worker exits, whether or not its superstep commits. A worker's mutation of its own `ctx.memory` is node-local and is not undone when its superstep fails.

**One propagation at a time (Reed 3).** A session owns a thread running an asyncio event loop. `push()` admits the staged values as one event of a queue and returns at once; one consumer on that thread takes one event at a time and runs one propagation for it, with the supersteps and the barrier above, unchanged. Propagations therefore never overlap, and only the consumer writes the repository (I-1, I-2). A push from any thread, from a node or from a callback is allowed: it only submits a new event. In Reed 2, calls to `push()` were serialized by a lock and a push from inside a running push raised `RuntimeError` (invariant 38, replaced). Read "per `push()`" in the rules above as "per propagation", that is, per event.

**Tasks, policies and states (Reed 3).** An `async def` node is started as a task on the loop of the session, at the barrier of the superstep that fires it, with the values of its inputs at that moment; the propagation goes on without it, and its end (a value, an error, a cancellation) enters the queue as an event, committed by a later propagation with the node as producer (I-3). Every firing of a node and instance is numbered; results are committed in that order (I-20), and a newer firing triggered by an input declared latest wins cancels an older one locally and drops its result (I-9). Each type of input has a policy (`InputPolicy`): latest wins (the default; merges with a push still waiting), preserve all (every push kept, nothing cancelled), reject while running (refused while its chain is busy). Admission is decided atomically by `push()`; `can_push()` and the events of admission are advisory (I-14). A node reports its state, an artifact whether it is committed, current and pending, and the two are kept apart from admission and from the state of any external service (I-15). A consumer fires with the last committed values by default, or waits for current inputs with `require_current=True`: it does not fire while, up the chain of one of its inputs and for the instance it reads, a call is in progress or the last call failed or was cancelled; a producer that simply did not fire does not block it. Notifications of a propagation are delivered after its snapshot is published, so a callback finds in `snapshot()` at least the state that notified it. A session is a context manager (`with flow.session() as session:`); one collected without `close()` emits a `ResourceWarning` and ends its threads.

**Events and notifications (Reed 3).** Every admitted push has a submission number carried by every event it causes (I-18). Every commit is notified to the `on_output` of the producer and to the subscribers of `on_change`, and every change of state of a node to the subscribers of `on_state_change`, by one dispatcher with a thread of its own, in the order of the commits and outside the path of propagation (I-7, I-8). When the queue is empty and no node is running, the session announces quiescence (I-11); it says nothing about success, and an error of a node is recorded in its state and reported, never raised to the caller of `push()`. The contract is on the page "Reed 3: the execution contract" of the thesis atlas and in docs/refactor/architectural_invariants.md.

### Commit, Then Observation

A firing computes a plain domain result; Reed commits the corresponding artifact version to authoritative state; only after that commit succeeds does any external observer, such as a callback, a downstream log, or a UI, get to see the value. Observation never precedes or substitutes for commitment, and a failure in an observer cannot retroactively undo a commit that already happened: computation, commitment, and observation are three distinct, ordered stages, and a fault in the last never contaminates the first two.

```mermaid
sequenceDiagram
    participant Node
    participant Repository as Authoritative State
    participant Observer

    Node->>Node: compute domain result
    Node->>Repository: commit artifact version
    Repository-->>Node: commit succeeds
    Node->>Observer: notify (observation)
    Note over Observer: failure here does not undo the commit
```

### Guarantees

- localized reaction to change: only the reachable, eligible part of the graph is ever recomputed;
- automatic downstream propagation across arbitrarily many hops, including branches and joins;
- a strict separation between change detection, execution eligibility, and observation;
- a further separation, within eligibility itself, between a triggering input's arrival and a sampled input's arrival. Only the former is ever examined by a trigger policy;
- a well-defined, reachable quiescent state after every `push()`, whether the change that seeded it arrived from a node's own firing or from `feed()`;
- observation strictly follows successful commitment, and never the reverse;
- every node and instance runs at most once per `push()`, after every pending producer of its inputs, so propagation is glitch-free and terminates, feedback loops included;
- a superstep commits all of its outputs or none of them;
- identical inputs produce an identical firing sequence and an identical resulting state.

---

## 5. Execution Observability

### Purpose

Executing a reactive computation is insufficient for understanding it. A runtime must also preserve enough information to reconstruct which computational activities occurred, which data versions participated in them, and which domain-specific quantities were observed during execution. This is a distinct architectural problem from the one Sections 1-4 solve: those sections describe how Reed decides what to compute and when; this section describes what can be known about that computation after (or during) the fact, without ever feeding back into what was computed.

Three different questions arise from this problem, and a design that collapses them loses the ability to answer any of them precisely:

| View | Question it answers |
|---|---|
| Execution tracing | What happened? |
| Data provenance | Why did this value exist? |
| Instrumentation | What property of the computation did the application observe? |

```mermaid
flowchart LR
    E[Execution]
    E --> X[Computational Activity]
    E --> P[Artifact Lineage]
    E --> M[Domain Measurements]
    X --> T[Execution Trace]
    P --> V[Provenance]
    M --> R[Recordings]
    T --> O[Observation Layer]
    V --> O
    R --> O
```

These three views cannot be collapsed into one another. A firing raising an error belongs to execution tracing. A measured temperature belongs to instrumentation. The statement "artifact version B₂ was produced using artifact version A₃" belongs to provenance. Each view answers a question the other two structurally cannot.

### Causality Requires More Than Temporal Order

Temporal order alone is insufficient to reconstruct computational causality. Two activities may occur one after another without either contributing data to the other, while an artifact produced much earlier may remain causally relevant much later. Its most recent committed version may still be exactly what a firing much further downstream consumes. Knowing only that "activity 41" preceded "activity 42" preceded "activity 43" establishes nothing about which of them, if any, depended on which.

```mermaid
flowchart LR
    A1["Artifact A · version 1"] -->|used by| X1["Firing X1"]
    X1 -->|generated| B1["Artifact B · version 1"]
    A2["Artifact A · version 2"] -->|used by| X2["Firing X2"]
    X2 -->|generated| B2["Artifact B · version 2"]
```

Reed therefore represents causality explicitly, through generation and usage relationships between firings and versioned artifacts, never through the order in which activities were merely observed to occur. Every firing records which artifact versions it consumed and which artifact version it generated. That relationship, rather than sequence position, is what a reader traverses to answer "why did this value exist." Sequence position remains useful for reconstructing the order in which activities were observed to happen, a legitimate and separate question, but it is never treated as a substitute for lineage. A system built on this architecture must resist the temptation to infer causality from convenient temporal proximity.

### Execution Tracing

An execution trace answers "what happened": a chronologically ordered record of computational activities (which participation fired, when it started, when it finished, and whether it succeeded or failed), scoped to one Session and attributable, within that session, to the propagation each activity belonged to. Ordering here is deterministic *observation* order: it reconstructs the sequence in which the runtime became aware of each activity's start and completion. That is exactly the information needed to answer questions like "how many firings occurred," "how long did each take," "which propagation they belonged to," and "in what order did the runtime observe them." It is not the information needed to answer whether one firing's result depended on another's; that question belongs to provenance, described next.

### Data Provenance

Data provenance answers "why did this value exist": for every artifact version a firing generates, which firing generated it, and which versions of which other artifacts that firing consumed to do so. Because each artifact identity has exactly one responsible producer within a Flow (Section 3), and because commitment always advances an artifact's version cleanly (Section 2), a chain of generation and usage relationships can be followed indefinitely, forward from a version to everything it caused, or backward from a version to everything that caused it, independent of when any of those activities happened to occur relative to one another. This is what lets a reader reconstruct the full ancestry of any committed value, a capability temporal ordering alone could never provide.

### Instrumentation as a Semantic Model

Instrumentation answers a third, orthogonal question: what domain-specific property of the computation did the application itself choose to observe? Execution tracing and provenance are both maintained automatically by the runtime, as an unavoidable consequence of firing and committing. An instrumented observation exists only because application code explicitly decided to record it. A runtime error belongs to execution tracing. A temperature reading belongs to instrumentation.

Reed's instrumentation model distinguishes three concepts, each with a different lifetime and a different scope, mirroring the identity discipline established in Section 1:

An **instrument definition** gives semantic identity to a family of observations: what is being measured, the admissible value domain, its measurement semantics, and, when applicable, its unit. It exists independently of any particular computation. The same instrument definition (a temperature, a count of anomalies, a queue depth) is meaningful wherever that quantity might be measured, in this Flow or any other.

An **instrument binding** associates that semantic definition with a particular computational role in a Flow: a specific participation, in a specific composition. The binding is what gives a series of observations a consistent origin: it is the difference between "temperature, in general" and "the temperature this specific stage of this specific Flow measures."

A **recording** is one concrete observation produced by such a binding during an individual firing: one value, one timestamp, one place in the identity hierarchy it was produced from.

```mermaid
flowchart LR
    I[Instrument Definition]
    N[Computational Role]
    I --> B[Instrument Binding]
    N --> B
    B --> R1[Recording]
    B --> R2[Recording]
    B --> RN[Recording N]
```

This three-level structure is what allows the same semantic instrument to be reused across different computational roles without conflating their observational series. A recording's identity is the binding: the instrument definition together with the specific computational role that produced it. This mirrors how an artifact's identity combines its data type with the one producer responsible for it within a Flow (Section 3). Reusing an instrument definition across two different participations is therefore unproblematic by construction: each participation establishes its own binding, and each binding accumulates its own, uncontaminated series of recordings.

What matters architecturally is the three-level identity discipline itself: a definition, a binding, and a recording, each with a distinct lifetime, related the same way regardless of how any given implementation chooses to represent them.

### Instrumentation Is Discovered at Runtime

A further architectural decision governs how an instrument binding comes to exist. Instrumentation is discovered through actual execution. The computational topology requires no prospective knowledge of every quantity that may be observed during execution. A binding is established the first time a computational activity actually emits a typed observation during a real execution; composing the Flow never declares bindings ahead of time.

```mermaid
sequenceDiagram
    participant C as Computational Activity
    participant O as Observation Context
    participant R as Runtime
    C->>O: emit typed observation
    O->>R: associate observation with current activity
    R->>R: establish or reuse instrument binding
    R->>R: persist recording
```

This is a genuine trade-off. It is worth stating explicitly what each alternative buys:

```text
Prospective declaration
        ↓
what may be observed

Runtime discovery
        ↓
what was actually observed
```

Prospective declaration would let an observer inspect a composition and know, before any execution runs, the complete set of quantities it could ever measure. That is valuable for static documentation and validation, at the cost of a second declaration that must be kept in agreement with what the computational activity's own body actually does. This architecture treats that redundancy as a cost, not a safety net: an artifact's produced type is never declared a second time separately from the transformation that produces it, and the same discipline now applies to instruments.

Runtime discovery instead reports only what a computation has actually been observed to measure. That report is always accurate by construction, since it can never drift out of agreement with the computation's real behavior, being derived from that behavior directly. Its cost is being unable to answer, before any execution has occurred, what a computation *might* measure.

Reed chose runtime discovery. Recovering a prospective inventory of possible observations through static analysis of a computational activity's own definition, for instance by inspecting its source, was considered and rejected. It is fragile against any indirection between the activity and where the observation is actually emitted, and it would reintroduce, through a side door, exactly the kind of inference-from-structure that this architecture otherwise reserves only for the dependency graph itself (Section 3). The choice depends only on where the responsibility for discovering an observation is placed: at composition time, or at execution time.

### Observation Granularity: Logical Unit, Physical Boundary

An instrument is the logical unit of observation: the unit at which recordings are semantically comparable and analytically meaningful. This is deliberately a different concept from the boundary at which observations are physically isolated and made durable. A Session is a natural isolation boundary for persistence: everything a Session observes is self-contained, attributable to that one session, across however many propagations it lives through, and safe to persist or discard independently of every other Session of the same Flow. Aggregating across many Sessions of the same Flow, to compare how one instrument's values evolved session over session, is a different, later operation, layered on top of per-session isolation rather than replacing it.

```mermaid
flowchart TB
    F[Flow]
    F --> S1[Session 1]
    F --> S2[Session 2]
    S1 --> R1[Recordings]
    S1 --> P1[Provenance]
    S2 --> R2[Recordings]
    S2 --> P2[Provenance]
    R1 --> Q[Cross-Session Analysis]
    R2 --> Q
```

Collapsing these two concepts, treating the instrument itself as the unit of physical isolation, for instance by giving each instrument its own persistent, session-spanning store, would entangle a purely semantic distinction (what is being measured) with a purely operational one (what is safe to isolate and discard together), and would make it substantially harder to reason about what one Session is responsible for. Keeping them separate is what lets a single instrument's observations be persisted, queried, and reasoned about consistently whether they came from one session or many, without that consistency requiring any single Session to know about any other.

### Presentation Is a Consumer of Observation

The runtime's responsibility ends at producing an accurate, complete observation layer: an execution trace, a provenance record, a set of recordings. What a human operator sees in a terminal, what a machine consumer receives through an external telemetry protocol, and what an offline analysis tool reads back from storage are all downstream *consumers* of that same observation layer, never additional sources of it.

```mermaid
flowchart LR
    R[Runtime]
    R --> T[Execution Trace]
    R --> P[Provenance]
    R --> M[Measurements]
    T --> V[Presentation]
    P --> V
    M --> V
    V --> H[Human Interface]
    V --> E[External Telemetry]
    V --> A[Offline Analysis]
```

This boundary licenses a guarantee that would otherwise be impossible to state cleanly: suppressing human-facing output does not suppress observation. A caller free to choose how much is shown at a terminal, from nothing at all to a fully detailed rendering of every computational activity, every artifact version, and every recording, is choosing only how the already-complete observation layer is presented, never whether that layer is produced or preserved. Presentation is one consumer among several, standing entirely downstream of an observation layer that is indifferent to whether anything is watching it at all.

### Guarantees

- an execution trace, a provenance record, and a set of instrument recordings remain three structurally distinct views, never collapsible into one another;
- causality is always represented explicitly, through generation and usage relationships between firings and artifact versions; temporal observation order is never treated as a substitute for it;
- an instrument's semantic definition, its contextual binding to a computational role, and any one concrete recording are three identities with three different lifetimes, mirroring the same discipline Section 1 already establishes for computational definitions, participations, and firings;
- the same instrument definition may be reused across different computational roles without conflating their observational series;
- instrumentation is discovered through actual execution rather than declared prospectively as part of composition;
- the logical unit of observation (an instrument) is kept distinct from the physical boundary of isolation and persistence (a Session), with cross-session aggregation layered on top rather than replacing it;
- observation is never conflated with presentation: suppressing what is shown to a human never suppresses tracing, provenance, recording, persistence, or external telemetry, and no presentation failure can ever alter what was computed or what was observed.

---

## Architectural Boundaries

The distinctions that hold this design together, stated as boundaries that must never be collapsed. The first group governs the computational plane (Sections 1-4); the second governs the observation plane (Section 5) and its relationship to the first:

```text
Definition ≠ Composition ≠ Execution
Flow ≠ Session
Session ≠ Propagation ≠ Firing

Domain Value ≠ Artifact Record
Artifact Identity ≠ Artifact Version
Artifact Origin (Node) ≠ Artifact Origin (External Feed)

Shared State ≠ Node-local Memory
Memory ≠ Previous Output

Change Detection ≠ Execution Eligibility
Triggering Input ≠ Sampled Input
Trigger Policy ≠ Output Observation

Snapshot ≠ Session ≠ Propagation ≠ Firing

Temporal Order ≠ Causality
Execution Trace ≠ Provenance ≠ Instrumentation

Instrument Definition ≠ Instrument Binding ≠ Recording
Observation ≠ Presentation

Logical Observation Unit ≠ Physical Persistence Boundary
```

Each of these boundaries answers a question a reader might otherwise conflate:

- **Definition ≠ Composition ≠ Execution / Flow ≠ Session**: a computation, its place in a topology, and a concrete, long-lived stateful session of that topology are three different things with three different lifetimes. None of them owns state that belongs to another.
- **Session ≠ Propagation ≠ Firing**: a session persists across as many rounds of change as its caller introduces. Each `push()` bounds exactly one propagation within it, and a firing is the smallest unit, nested inside one propagation, inside one session. Collapsing a session into a single propagation would silently reintroduce the old assumption that a computation runs once and is done. Collapsing a propagation into its firings would lose the notion of a bounded cascade reaching quiescence as a unit.
- **Domain Value ≠ Artifact Record / Artifact Identity ≠ Artifact Version**: what a transformation computes is distinct from the identity-stable record Reed advances in place and tracks about it. An artifact's role in the computation is stable while its value changes version by version.
- **Artifact Origin (Node) ≠ Artifact Origin (External Feed)**: a version's origin is always one of exactly two values, recorded explicitly on every commit. A node's own output and a value fed directly into the session share the same commit path and the same versioning discipline, and remain distinguishable after the fact through that recorded origin.
- **Shared State ≠ Node-local Memory / Memory ≠ Previous Output**: only one store is authoritative for any artifact. A node's private continuity and its own last committed result are related but distinct, and neither is visible to any other node.
- **Change Detection ≠ Execution Eligibility / Triggering Input ≠ Sampled Input / Trigger Policy ≠ Output Observation**: noticing that something changed, deciding whether to act on it, and being notified after acting on it are three separate moments, each with its own rule. Among a node's declared inputs, only a triggering input's arrival is examined for eligibility; a sampled input's arrival is recorded but never itself causes a firing.
- **Snapshot ≠ Session ≠ Propagation ≠ Firing**: a snapshot is an immutable, point-in-time read of authoritative state, taken outside the execution hierarchy entirely. It observes a session without participating in it, the way an isolated, point-in-time read observes a store's current state without itself being one of the writes that produced it.
- **Temporal Order ≠ Causality / Execution Trace ≠ Provenance ≠ Instrumentation**: the order in which the runtime observed activities to occur is never a substitute for the explicit generation/usage relationships that establish why a value exists. The three observational views this architecture maintains, what happened, why a value exists, and what the application chose to measure, each answer a question the other two structurally cannot.
- **Instrument Definition ≠ Instrument Binding ≠ Recording / Observation ≠ Presentation**: a semantic measurement's identity, its association with a specific computational role, and one concrete observation are three distinct identities with three different lifetimes. What the observation plane produces is never conflated with how, or whether, any of it is shown to a particular consumer.
- **Logical Observation Unit ≠ Physical Persistence Boundary**: the unit at which observations are semantically meaningful (an instrument) is a different concept from the unit at which they are physically isolated and made durable (a Session). Conflating them would entangle a purely semantic distinction with a purely operational one.

(Issue #8) Structured logging and terminal rendering are both consumers of this same observation layer. A `LogEvent` (`reed.observability.logging`) is a stable-field projection of an already-observed Execution Trace / Provenance / Recording fact, and the terminal's compact/verbose visual grammar (`reed.observability.presenter`) renders the same facts for a human reader. See `docs/refactor/logging_design.md` for the full record.

---

## Summary

Reed rests on two orthogonal planes: a computational plane that decides what is computed and when, and an observation plane, standing beside it rather than after it, that decides what can be reconstructed about that computation without ever changing its outcome.

**Computational Plane**

| Layer | Responsibility |
|---|---|
| Bus Coordination | Structured, causally ordered communication between components. |
| Shared-State Synchronization | One authoritative store of versioned, provenance-carrying artifact records, kept distinct from every node's private local state. |
| Dependency Management | A dependency graph inferred from unambiguous producer-consumer relationships between typed artifacts. |
| Reactive Propagation | Automatic, selective, multi-hop propagation of change through that graph, with execution eligibility, commitment, and observation kept as three distinct, ordered concerns, running to a well-defined quiescent state each time it is driven by `push()`. |

**Observation Plane**

| Concern | Responsibility |
|---|---|
| Execution Tracing | A chronologically ordered record of computational activity, scoped to one Session and attributable within it to the propagation each activity belonged to. |
| Data Provenance | Explicit generation/usage relationships between firings and artifact versions, standing in for temporal order wherever causality is the real question. |
| Instrumentation | Domain-specific quantities the application chose to observe, discovered rather than declared, and consumed by presentation without ever influencing what was computed. |

Together, these layers let Reed coordinate interdependent computation the way a reader would want a dataflow system to work: composition stays separate from a session's own long-lived execution; artifacts carry a clear identity, version, origin, and provenance; state has exactly one authoritative home; a single change, whether it arrives from a firing or from `feed()`, can safely and predictably cascade, within one bounded propagation, through everything that actually depends on it and nothing else; a snapshot can observe the settled result at any moment without itself becoming part of that history; and everything the computational plane does can be observed, traced, and reconstructed afterward without that observation ever being able to feed back into what was computed.
