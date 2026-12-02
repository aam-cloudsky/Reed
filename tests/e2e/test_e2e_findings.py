"""
End-to-end and exploratory tests of Reed 3: several features at once, as an
application would use them. Written to look for bugs; see the report.
"""

from __future__ import annotations

import asyncio
import gc
import threading
import time
from dataclasses import dataclass
from typing import Annotated

import pytest

import reed
from reed import Collective, Flow, InputPolicy, InstanceKey, NodeContext, Sampled, TriggerPolicy
from support.settle import push_and_settle, settle

ANY = TriggerPolicy.ANY_INPUT_CHANGED


def wait_until(predicate, timeout=5.0):
    end = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > end:
            raise TimeoutError("condition not met")
        time.sleep(0.001)


@dataclass(frozen=True)
class Sites:
    n: int


@dataclass(frozen=True)
class Plan:
    n: int


@dataclass(frozen=True)
class Cost:
    n: int


@dataclass(frozen=True)
class View:
    plan: int
    cost: int


@dataclass(frozen=True)
class Command:
    seq: int


@dataclass(frozen=True)
class Ack:
    seq: int


# --- 1. A scenario like the simulator and the dashboard ---------------------

def test_e2e_dashboard_with_optimizer_commands_and_ui_threads():
    """Map edits (latest wins) feed a slow optimizer; commands to a service
    (preserve all) are ordered; the UI reads snapshots from other threads;
    every snapshot is consistent; at the end the state is the last edit."""
    log: list[int] = []

    async def optimize(sites: Sites) -> Plan:
        await asyncio.sleep(0.02)
        return Plan(sites.n)

    def cost(sites: Sites) -> Cost:
        return Cost(sites.n * 10)

    def view(plan: Plan, cost: Cost) -> View:
        return View(plan.n, cost.n)

    async def command(cmd: Command) -> Ack:
        await asyncio.sleep(0.001 * (cmd.seq % 3))
        log.append(cmd.seq)
        return Ack(cmd.seq)

    flow = Flow()
    flow.add(optimize, trigger_policy=ANY)
    flow.add(cost, trigger_policy=ANY)
    flow.add(view, trigger_policy=ANY, require_current=True)
    flow.add(command, trigger_policy=ANY)
    flow.set_input_policy(Command, InputPolicy.PRESERVE_ALL)
    session = flow.session(observability="silent")
    acks: list[int] = []
    views: list[View] = []
    session.on_change(Ack, lambda a: acks.append(a.seq))
    session.on_change(View, views.append)
    stop = threading.Event()
    bad: list = []

    def ui():
        while not stop.is_set():
            snap = session.snapshot()
            v = snap.get(View)
            if v is not None and v.cost != v.plan * 10:
                bad.append(v)

    def editor():
        for i in range(1, 40):
            session.feed(Sites(i))
            assert session.push()
            time.sleep(0.002)

    def operator():
        for i in range(1, 30):
            session.feed(Command(i))
            assert session.push()

    threads = [threading.Thread(target=f) for f in (ui, editor, operator)]
    for t in threads:
        t.start()
    threads[1].join(10)
    threads[2].join(10)
    settle(session, timeout=10)
    stop.set()
    threads[0].join(5)

    assert bad == []
    assert all(v.cost == v.plan * 10 for v in views)  # require_current: never mixed
    assert session.snapshot().get(View) == View(39, 390)
    assert acks == list(range(1, 30))  # preserve all: every command, in order
    assert session.callback_failures == []


# --- 2. Multi-instance with async workers and a collective fan-in ----------

@dataclass(frozen=True)
class Reading:
    v: int


@dataclass(frozen=True)
class Calibrated:
    v: int


@dataclass(frozen=True)
class Total:
    v: int


def test_e2e_async_workers_per_instance_and_collective_fan_in():
    async def calibrate(r: Reading) -> Calibrated:
        await asyncio.sleep(0.001 * (5 - r.v % 5))
        return Calibrated(r.v * 2)

    def total(parts: Collective[Calibrated]) -> Total:
        return Total(sum(p.v for p in parts))

    flow = Flow()
    flow.add(calibrate, trigger_policy=ANY)
    flow.add(total, trigger_policy=ANY)
    session = flow.session(observability="silent")
    session.feed_instances({InstanceKey(k): Reading(k) for k in range(5)})
    push_and_settle(session)
    assert session.snapshot().get(Total) == Total(sum(k * 2 for k in range(5)))
    assert all(
        session.artifact_state(Calibrated, InstanceKey(k)).current for k in range(5)
    )


def test_require_current_blocks_only_on_its_own_instance():
    """A consumer of instance A should not wait for a task of instance B."""
    gate = threading.Event()

    async def calibrate(r: Reading) -> Calibrated:
        if r.v == 2:
            while not gate.is_set():
                await asyncio.sleep(0.001)
        return Calibrated(r.v)

    @dataclass(frozen=True)
    class Out:
        v: int

    def consume(c: Calibrated) -> Out:
        return Out(c.v)

    flow = Flow()
    flow.add(calibrate, trigger_policy=ANY)
    flow.add(consume, trigger_policy=ANY, require_current=True)
    session = flow.session(observability="silent")
    session.feed_instances({InstanceKey("a"): Reading(1), InstanceKey("b"): Reading(2)})
    session.push()
    try:
        wait_until(lambda: session.snapshot().instances(Out).get(InstanceKey("a")) == Out(1), 1.0)
    finally:
        gate.set()
        settle(session)


# --- 3. Notifications and snapshot -----------------------------------------

def test_a_callback_of_on_change_sees_its_value_in_the_snapshot():
    """In Reed 2 an on_output could read snapshot() and find the value just
    committed. In Reed 3 the notification may be delivered before the
    propagation publishes its snapshot."""
    @dataclass(frozen=True)
    class X:
        v: int

    @dataclass(frozen=True)
    class Y:
        v: int

    @dataclass(frozen=True)
    class Z:
        v: int

    def y(x: X) -> Y:
        return Y(x.v)

    def z(yv: Y) -> Z:
        time.sleep(0.02)  # the propagation goes on after Y is committed
        return Z(yv.v)

    flow = Flow()
    flow.add(y, trigger_policy=ANY)
    flow.add(z, trigger_policy=ANY)
    session = flow.session(observability="silent", slow_firing_limit=1)
    mismatches: list = []

    def check(value: Y) -> None:
        if session.snapshot().get(Y) != value:
            mismatches.append((value, session.snapshot().get(Y)))

    session.on_change(Y, check)
    for i in range(5):
        session.feed(X(i))
        push_and_settle(session)
    assert mismatches == []


# --- 4. Failures and policies ------------------------------------------------

def test_require_current_after_an_upstream_failure():
    """When the task upstream fails, is the consumer fired with a stale input?"""
    calls: list = []

    async def remote(s: Sites) -> Plan:
        if s.n == 2:
            raise ConnectionError("down")
        return Plan(s.n)

    def local(s: Sites) -> Cost:
        return Cost(s.n)

    def join(p: Plan, c: Cost) -> View:
        calls.append((p.n, c.n))
        return View(p.n, c.n)

    flow = Flow()
    flow.add(remote, trigger_policy=ANY)
    flow.add(local, trigger_policy=ANY)
    flow.add(join, trigger_policy=ANY, require_current=True)
    session = flow.session(observability="silent")
    session.feed(Sites(1))
    push_and_settle(session)
    calls.clear()
    session.feed(Sites(2))
    with pytest.raises(ConnectionError):
        push_and_settle(session)
    # Plan is not current (it records Sites v1, Sites is now v2).
    assert session.artifact_state(Plan).current is False
    assert calls == [], f"fired with a stale input: {calls}"


def test_timeout_and_overtaking_together():
    async def remote(s: Sites) -> Plan:
        await asyncio.sleep(0.05 if s.n < 3 else 0.001)
        return Plan(s.n)

    flow = Flow()
    flow.add(remote, trigger_policy=ANY, timeout=0.5)
    session = flow.session(observability="silent")
    seen: list = []
    session.on_change(Plan, seen.append)
    for i in (1, 2, 3):
        session.feed(Sites(i))
        session.push()
        time.sleep(0.005)
    settle(session)
    assert seen == [Plan(3)]
    assert session.state(remote).state is reed.NodeState.RETURNED


def test_merge_keeps_a_removal_and_a_feed_in_order():
    gate = threading.Event()

    @dataclass(frozen=True)
    class Hold:
        v: int

    def hold(h: Hold) -> Cost:
        assert gate.wait(5)
        return Cost(h.v)

    flow = Flow()
    flow.add(hold, trigger_policy=ANY)
    session = flow.session(observability="silent")
    session.feed(Hold(0))
    session.push()
    session.feed_instances({InstanceKey("a"): Reading(1)})
    session.push()
    session.remove_instance(Reading, InstanceKey("a"))
    session.push()  # merged with the waiting push
    gate.set()
    settle(session)
    assert session.snapshot().instances(Reading) == {}


# --- 5. Life cycle ------------------------------------------------------------

def test_close_from_a_callback_does_not_hang():
    flow = Flow()

    def node(s: Sites) -> Plan:
        return Plan(s.n)

    flow.add(node, trigger_policy=ANY)
    session = flow.session(observability="silent")
    session.on_change(Plan, lambda p: session.close())
    session.feed(Sites(1))
    session.push()
    wait_until(lambda: not session._reed_thread.thread.is_alive(), 5)
    assert session.push() is False


def test_close_from_inside_a_node_does_not_hang():
    holder = {}

    def node(s: Sites) -> Plan:
        holder["s"].close()
        return Plan(s.n)

    flow = Flow()
    flow.add(node, trigger_policy=ANY)
    session = flow.session(observability="silent")
    holder["s"] = session
    session.feed(Sites(1))
    session.push()
    wait_until(lambda: not session._reed_thread.thread.is_alive(), 5)


def test_close_from_inside_an_async_node_does_not_hang():
    holder = {}

    async def node(s: Sites) -> Plan:
        holder["s"].close()
        return Plan(s.n)

    flow = Flow()
    flow.add(node, trigger_policy=ANY)
    session = flow.session(observability="silent")
    holder["s"] = session
    session.feed(Sites(1))
    session.push()
    wait_until(lambda: not session._reed_thread.thread.is_alive(), 5)


def test_a_session_dropped_without_close_leaves_its_threads():
    from conftest import untrack

    before = {t for t in threading.enumerate() if t.name.startswith("reed")}
    with pytest.warns(ResourceWarning, match="unclosed"):
        for _ in range(20):
            flow = Flow()
            untrack(flow.session(observability="silent"))
        gc.collect()

    def leftover():
        return {t for t in threading.enumerate() if t.name.startswith("reed") and t.is_alive()} - before

    try:
        wait_until(lambda: not leftover(), 5)
    except TimeoutError:
        pass
    # Each forgotten session used to keep two threads alive for the life of the process.
    assert len(leftover()) == 0, f"{len(leftover())} threads of forgotten sessions"


# --- 6. Other shapes of flows ---------------------------------------------

def test_async_node_with_a_sampled_self_input():
    @dataclass(frozen=True)
    class Dep:
        v: int

    @dataclass(frozen=True)
    class Acc:
        v: int

    async def acc(d: Dep, prev: Annotated[Acc, Sampled]) -> Acc:
        return Acc(prev.v + d.v)

    flow = Flow()
    flow.add(acc, trigger_policy=ANY)
    session = flow.session(observability="silent")
    session.feed(Acc(0))
    push_and_settle(session)
    for v in (1, 2, 3):
        session.feed(Dep(v))
        push_and_settle(session)
    assert session.snapshot().get(Acc) == Acc(6)


def test_stateful_def_node_downstream_of_an_async_node():
    @dataclass
    class Mem:
        count: int = 0

    async def remote(s: Sites) -> Plan:
        await asyncio.sleep(0.001)
        return Plan(s.n)

    def counter(p: Plan, ctx: NodeContext[Mem, Cost]) -> Cost:
        ctx.memory.count += 1
        return Cost(ctx.memory.count)

    flow = Flow()
    flow.add(remote, trigger_policy=ANY)
    flow.add(counter, trigger_policy=ANY)
    flow.set_input_policy(Sites, InputPolicy.PRESERVE_ALL)
    session = flow.session(observability="silent")
    for i in range(5):
        session.feed(Sites(i))
        session.push()
    settle(session)
    assert session.snapshot().get(Cost) == Cost(5)


def test_default_presentation_with_async_nodes_does_not_break(capsys):
    async def remote(s: Sites) -> Plan:
        await asyncio.sleep(0.001)
        return Plan(s.n)

    def after(p: Plan) -> Cost:
        return Cost(p.n)

    flow = Flow()
    flow.add(remote, trigger_policy=ANY)
    flow.add(after, trigger_policy=ANY)
    session = flow.session(observability="verbose")
    session.feed(Sites(1))
    push_and_settle(session)
    out = capsys.readouterr().out
    assert "remote" in out and "after" in out
    assert session.snapshot().get(Cost) == Cost(1)


def test_storage_root_provenance_with_async_nodes(tmp_path):
    from reed.observability.storage import CSVProvenanceStore  # noqa: F401

    async def remote(s: Sites) -> Plan:
        return Plan(s.n)

    flow = Flow()
    flow.add(remote, trigger_policy=ANY)
    session = flow.session(observability="silent", storage_root=str(tmp_path))
    session.feed(Sites(1))
    push_and_settle(session)
    text = (tmp_path / "runs" / session.execution_id / "provenance.csv").read_text()
    assert "Plan" in text and "used" in text and "generated" in text


def test_push_from_inside_an_async_task():
    holder = {}

    @dataclass(frozen=True)
    class Next:
        v: int

    async def remote(s: Sites) -> Plan:
        if s.n < 3:
            holder["s"].feed(Sites(s.n + 1))
            assert holder["s"].push() is True
        return Plan(s.n)

    flow = Flow()
    flow.add(remote, trigger_policy=ANY)
    flow.set_input_policy(Sites, InputPolicy.PRESERVE_ALL)
    session = flow.session(observability="silent")
    holder["s"] = session
    seen: list = []
    session.on_change(Plan, seen.append)
    session.feed(Sites(1))
    push_and_settle(session)
    settle(session)
    wait_until(lambda: len(seen) == 3)
    assert seen == [Plan(1), Plan(2), Plan(3)]


def test_many_submissions_with_the_ring_buffer_of_the_trace():
    """The helper reads the number of a submission from the trace, a ring
    buffer of 1000 events; a long run must not break it."""
    def node(s: Sites) -> Plan:
        return Plan(s.n)

    flow = Flow()
    flow.add(node, trigger_policy=ANY)
    session = flow.session(observability="silent")
    for i in range(600):
        session.feed(Sites(i))
        push_and_settle(session)
    assert session.snapshot().get(Plan) == Plan(599)


def test_an_abandoned_session_in_a_cycle_with_its_callbacks_is_collected():
    """A callback that refers to its own session makes a cycle; the garbage
    collector must still collect it, since no thread holds the session."""
    from conftest import untrack

    def node(s: Sites) -> Plan:
        return Plan(s.n)

    flow = Flow()
    flow.add(node, trigger_policy=ANY)
    session = flow.session(observability="silent")
    untrack(session)
    box = {"session": session}  # the callback refers to its own session: a cycle
    session.on_change(Plan, lambda p: box["session"].snapshot())
    session.feed(Sites(1))
    push_and_settle(session)
    threads = [session._reed_thread.thread, session._dispatcher.thread]
    with pytest.warns(ResourceWarning, match="unclosed"):
        session = box = None  # drop the last references
        gc.collect()
    wait_until(lambda: not any(t.is_alive() for t in threads))


def test_a_session_used_as_a_context_emits_no_warning(recwarn):
    def node(s: Sites) -> Plan:
        return Plan(s.n)

    flow = Flow()
    flow.add(node, trigger_policy=ANY)
    with flow.session(observability="silent") as session:
        session.feed(Sites(1))
        push_and_settle(session)
        assert session.snapshot().get(Plan) == Plan(1)
    del session
    gc.collect()
    assert not [w for w in recwarn if issubclass(w.category, ResourceWarning)]
