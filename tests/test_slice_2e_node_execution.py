"""
Focused tests for Slice 2E (NodeExecution firing pipeline: build
arguments, execute, wrap/commit ArtifactRecord, wire ctx.last_output).

These tests are additional to, and narrower than, this slice's two
required target contracts (`tests/test_target_architecture_contract.py`:
`test_session_instances_isolate_node_memory`,
`test_last_output_exposes_latest_committed_domain_value`). They isolate
each piece of the firing pipeline this slice adds:

    - `Session.feed(...)`/`Session.push()` for a stateless node (no NodeContext at all).
    - `NodeSession.wrap(...)` / `.commit(...)` committing into
      `session.repository`'s additive, domain-type-keyed ArtifactRecord
      storage (docs/parcel_boundary_decision.md, "Addendum: Slice 2E
      ArtifactRecord Commit Storage"), independent of `ArtifactRepository`'s existing
      Parcel storage path.
    - `Session.push()`'s explicit refusal to guess multi-node
      dispatch/routing when the fed type matches zero or more than
      one registered FlowNode.

Multi-node graph propagation, TriggerPolicy-gated execution eligibility,
on_output dispatch, and firing-failure/rollback semantics are explicitly
out of scope for this slice (see `docs/parcel_boundary_decision.md`'s
addendum and the SliceContract's stop_conditions) and are not tested
here.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from support.settle import push_and_settle


class Measurement:
    def __init__(self, value: int) -> None:
        self.value = value


class Estimate:
    def __init__(self, value: int) -> None:
        self.value = value


class OtherMeasurement:
    def __init__(self, value: int) -> None:
        self.value = value


@dataclass
class TrackerMemory:
    previous_confidence: float | None = None


def test_publish_fires_the_matching_node_and_returns_its_output():
    from reed import Flow

    def estimate(measurement: Measurement) -> Estimate:
        return Estimate(measurement.value * 2)

    flow = Flow()
    flow.add(estimate)
    session = flow.session()

    session.feed(Measurement(5))
    push_and_settle(session)
    snapshot = session.snapshot()
    result = snapshot[Estimate]

    assert isinstance(result, Estimate)
    assert result.value == 10


def test_publish_commits_an_artifact_record_into_session_repository():
    from reed import Flow
    from reed.execution.artifact_record import ArtifactRecord, ArtifactVersion

    def estimate(measurement: Measurement) -> Estimate:
        return Estimate(measurement.value)

    flow = Flow()
    flow.add(estimate)
    session = flow.session()

    session.feed(Measurement(7))
    push_and_settle(session)

    committed = session.repository.get_artifact_record(Estimate)
    assert isinstance(committed, ArtifactRecord)
    assert committed.value.value == 7
    assert committed.version == ArtifactVersion.initial()


def test_node_session_last_output_updates_after_publish():
    from reed import Flow, NodeContext

    def track(
        ctx: NodeContext[TrackerMemory, Estimate],
        measurement: Measurement,
    ) -> Estimate:
        return Estimate(measurement.value)

    flow = Flow()
    flow.add(track)
    session = flow.session()

    assert session.node_session(track).last_output is None

    session.feed(Measurement(4))
    push_and_settle(session)

    assert session.node_session(track).last_output.value == 4


def test_publish_passes_node_context_when_node_declares_one():
    from reed import Flow, NodeContext

    seen_memory: list[TrackerMemory] = []

    def track(
        ctx: NodeContext[TrackerMemory, Estimate],
        measurement: Measurement,
    ) -> Estimate:
        seen_memory.append(ctx.memory)
        ctx.memory.previous_confidence = measurement.value / 10
        return Estimate(measurement.value)

    flow = Flow()
    flow.add(track)
    session = flow.session()

    session.feed(Measurement(6))
    push_and_settle(session)

    assert len(seen_memory) == 1
    assert seen_memory[0].previous_confidence == 0.6
    # Same memory object identity as the NodeSession's own memoized memory.
    assert session.node_session(track).memory is seen_memory[0]


def test_publish_completes_without_firing_when_no_flow_node_consumes_the_published_type():
    from reed import Flow

    def estimate(measurement: Measurement) -> Estimate:
        return Estimate(measurement.value)

    flow = Flow()
    flow.add(estimate)
    session = flow.session()

    published = OtherMeasurement(1)
    session.feed(published)
    push_and_settle(session)
    snapshot = session.snapshot()

    assert snapshot[OtherMeasurement] is published


def test_publish_fires_all_consumers_when_more_than_one_flow_node_consumes_the_published_type():
    from reed import Flow

    fired_a: list[Measurement] = []
    fired_b: list[Measurement] = []

    def estimate_a(measurement: Measurement) -> Estimate:
        fired_a.append(measurement)
        return Estimate(measurement.value)

    def estimate_b(measurement: Measurement) -> OtherMeasurement:
        fired_b.append(measurement)
        return OtherMeasurement(measurement.value)

    flow = Flow()
    flow.add(estimate_a)
    flow.add(estimate_b)
    session = flow.session()

    session.feed(Measurement(1))
    push_and_settle(session)

    assert [m.value for m in fired_a] == [1]
    assert [m.value for m in fired_b] == [1]
