"""
All or nothing: a failing worker commits nothing from its superstep.

`calibrate` runs once per sensor. One sensor sends a negative reading and its
worker raises. None of the three calibrated values is committed. After the
fault is fixed, the next push() retries the same pending work. In Reed 3 the
error does not leave the thread of Reed: the node is recorded as failed, and
the error is reported by events.
"""

from dataclasses import dataclass

from reed import Flow, InstanceKey
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from reed_wait import Waiter  # noqa: E402


@dataclass(frozen=True)
class Reading:
    value: float


@dataclass(frozen=True)
class Calibrated:
    value: float


faulty = True


def calibrate(reading: Reading) -> Calibrated:
    if faulty and reading.value < 0:
        raise ValueError("negative reading")
    return Calibrated(abs(reading.value))


flow = Flow()
flow.add(calibrate)


if __name__ == "__main__":
    with flow.session(observability="silent") as session:
        session_waiter = Waiter(session)
        session.feed_instances(
            {
                InstanceKey(key="north"): Reading(1.0),
                InstanceKey(key="south"): Reading(-2.0),
                InstanceKey(key="east"): Reading(3.0),
            }
        )

        # Reed 3: the error stays on the thread of Reed; it is reported by
        # events and kept in the record of the node.
        for error in session_waiter.push():
            print("the propagation failed:", error)
        print("state of calibrate:", session.state(calibrate).state.value)
        committed = session.repository.get_all_artifact_records(Calibrated)
        print("committed after the failure:", len(committed))
        assert len(committed) == 0

        faulty = False
        session_waiter.push()
        committed = session.repository.get_all_artifact_records(Calibrated)
        print("committed after the retry:", len(committed))
        assert len(committed) == 3
