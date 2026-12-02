# Reed
<p align="center">
  <img src="assets/reed-logo.svg" alt="Reed logo" width="320">
</p>

Reed is a reactive computation framework for coordinating interdependent transformations over ordinary, strongly typed Python values. Developers express computations as plain functions over domain types; Reed infers the dependencies between them, and automatically propagates change through the resulting graph until it settles, keeping every derived value consistent with minimal orchestration code.

Reed is named after the reed of a weaving loom—a comb-like structure that aligns, separates, and synchronizes warp threads as fabric is woven.

Likewise, Reed organizes strongly typed pieces of application state, automatically coordinating their dependencies and keeping the states synchronized.

---

## Installation

Reed requires Python 3.12 or later. It is not yet published on PyPI;
install it from a clone of this repository:

```bash
pip install .
```

The distribution name is `reed-sync`; the import name is `reed`.

---

## Quick Start

```python
import threading
from dataclasses import dataclass

from reed import Flow


@dataclass
class Text:
    value: str


@dataclass
class TextSize:
    value: int


def compute(text: Text) -> TextSize:
    return TextSize(len(text.value))


flow = Flow()
flow.add(compute)

shown = threading.Event()


def show(size: TextSize) -> None:
    print(size.value)
    shown.set()


with flow.session(observability="silent") as session:  # starts the thread of Reed
    session.on_change(TextSize, show)  # subscribe first
    session.feed(Text("Hello Reed"))   # staged
    session.push()                     # True at once; Reed propagates on its own thread
    shown.wait(5)
# the session is closed at the end of the block
```

Output:

```text
10
```

`Text` and `TextSize` are ordinary Python dataclasses -- Reed places no
base class or decorator requirement on domain types. A function's
parameter and return type annotations are enough for Reed to infer the
dependency between `compute`'s input and output.

A `Session` is one execution of a `Flow`, with a thread of its own that
runs Reed's event loop. `feed()` stages a value. `push()` offers the staged
values to the session's queue as one event and returns `True` at once (or
`False` if the session refuses it, for example after `close()`); Reed then
propagates the change through the eligible downstream nodes until the graph
settles. What happens is reported by events: `on_change(Type, fn)` calls
`fn` with every new value of `Type`, `on_state_change(fn)` reports the
states of the nodes, errors included, and the moment the session becomes
quiescent. `snapshot()` returns the state of the last completed
propagation, from any thread, and `state(node)` the record of one node.
`close()` stops the session; opening it with `with flow.session() as
session:` closes it at the end of the block, and a session collected
without being closed emits a `ResourceWarning` and ends its threads.
A callback finds in `snapshot()` at least the state of the propagation that
notified it. `observability="silent"` turns off the default
per-node terminal output.

A node written with `def` runs on Reed's thread and must be fast: Reed
reports a firing slower than 50 ms (`slow_firing_limit`). Long work goes to
an `async def` node: Reed starts it as a task with the values of its inputs
at that moment, keeps propagating, and commits its result when it ends.

```python
async def plan_route(destination: Destination) -> Route:
    return await route_service.plan(destination)   # the session keeps answering

flow.add(plan_route, timeout=2.0)                  # optional time limit
flow.set_input_policy(Command, InputPolicy.REJECT_WHILE_RUNNING)
```

What a push meets is decided by the policy of each type of input:
`LATEST_WINS` (the default) merges a push with one of the same types still
waiting and cancels an older task that a newer call overtakes;
`PRESERVE_ALL` keeps every push and commits results in the order of the
calls; `REJECT_WHILE_RUNNING` refuses a push while its chain is busy.
`can_push(Type)` tells in advance what a push would meet. A node reports
its state (`idle`, `running`, `waiting`, `returned`, `failed`, `cancelled`)
through `state(node)`; an artifact reports whether it is committed, current
and pending through `artifact_state(Type)`; a consumer declared with
`require_current=True` waits, instead of firing with the last committed
values, while a call above one of its inputs (for the same instance) is in
progress or its last call failed; it is reported as `waiting` with the
reason, and fires once the chain settles. See `docs/refactor/architectural_invariants.md` (I-1 to
I-20) for the contract of Reed 3.

---

## Examples

The `examples/` directory contains runnable scripts:

- `text_analysis_pipeline.py`: fan-out, a multi-input join gated by a
  `TriggerPolicy`, and multi-hop propagation through a full graph.
- `sampled_inputs.py`: non-triggering (`Sampled`) inputs.
- `multi_instance_fleet_example.py`: multiple instances of the same
  type (`InstanceKey`) and fan-in through `Collective[T]`.
- `self_flow/`: feedback through a `Sampled` self-input (unit delay).
- `superstep/`: fan-out/fan-in, diamond joins, feedback loops and
  the barrier commit of each superstep.
- `observability_example.py`: tracing, instruments and provenance.
- `async_service.py`: an `async def` node calling a service, the policies
  of inputs, `can_push`, the states of nodes and artifacts.
- `consistent_views.py`: a board that never mixes a new value with an old
  one while a remote planner fails and recovers (`require_current`), per
  instance, with the session opened as a context.

The examples are scripts that read the state step by step; they wait for
the quiescence after each push with a small helper of their own,
`examples/reed_wait.py`, which uses only the events of the session.

---

## Features

- Ordinary Python domain values -- no base class or decorator required.
- Explicit `Flow` composition (`flow.add(...)`) with dependencies
  inferred from type annotations.
- Automatic, multi-hop incremental propagation: fan-out, multi-input
  joins and repeated updates, driven by `session.feed(...)` and
  `session.push()`.
- An asynchronous engine: each session has its own thread and event loop,
  a queue of events and one consumer; `push()` never waits, propagations
  never overlap, and `snapshot()` is safe from any thread.
- Events: `on_change`, `on_state_change`, `state(node)`, submission
  numbers and announced quiescence.
- `async def` nodes run as tasks, with local cancellation of overtaken
  calls, time limits and ordered commits.
- Admission by policy of input (`InputPolicy`), `can_push`, and the states
  of artifacts (committed, current, pending).
- Per-node `TriggerPolicy` (`ANY_INPUT_CHANGED`, `ALL_INPUTS_CHANGED`,
  `MANUAL`) governing execution eligibility.
- `Sampled` inputs that are read but do not trigger a node.
- Multiple instances per type (`InstanceKey`) and collective inputs
  (`Collective[T]`).
- Superstep execution with a barrier commit.
- Optional `NodeContext` for node-local memory and access to the
  previous committed output.
- Post-commit `on_output` observation, isolated from execution and
  delivered in order by a dispatcher of its own.
- Observability: structured logging, execution traces, provenance and
  optional OpenTelemetry export (`pip install ".[otel]"`).

---

## Authors

- Davi Guanabara de Aragão
- Cesar Augusto Cavalheiro Marcondes
- Filipe Alves Neto Verri
- Marcos Ricardo Omena de Albuquerque Máximo

Autonomous Computational Systems Lab (LAB-SCA), Aeronautics Institute of
Technology (ITA).

---

## License

Reed is distributed under the Apache License 2.0.
