"""
Consistent views with an unreliable service (Reed 3).

A dispatch board shows, for each drone, its route and the battery it needs.
`plan_route` asks a remote planner (an async def node); the planner fails
once. `battery` is computed locally, at once. `board` joins both and is
declared `require_current=True`: it never shows a new battery next to an old
route. While the planner is out, the board keeps its last consistent line,
is reported as waiting with the reason, and is updated once the planner
answers again.

The session is opened with `with`, so it is closed at the end of the block.
A callback reads the snapshot: it finds at least the propagation that
notified it.
"""

import asyncio
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from reed_wait import Waiter  # noqa: E402

from reed import Flow, InstanceKey, NodeState, TriggerPolicy  # noqa: E402

ANY = TriggerPolicy.ANY_INPUT_CHANGED


@dataclass(frozen=True)
class Order:
    destination: str
    attempt: int


@dataclass(frozen=True)
class Route:
    destination: str
    attempt: int


@dataclass(frozen=True)
class Battery:
    percent: int
    attempt: int


@dataclass(frozen=True)
class BoardLine:
    text: str


planner_down = threading.Event()


async def plan_route(order: Order) -> Route:
    await asyncio.sleep(0.05)  # the remote planner
    if planner_down.is_set():
        raise ConnectionError("planner out of reach")
    return Route(order.destination, order.attempt)


def battery(order: Order) -> Battery:
    return Battery(20 + 10 * len(order.destination), order.attempt)


def board(route: Route, needed: Battery) -> BoardLine:
    assert route.attempt == needed.attempt, "a line never mixes two orders"
    return BoardLine(f"to {route.destination}, battery {needed.percent}% (order {route.attempt})")


flow = Flow()
flow.add(plan_route, trigger_policy=ANY, timeout=2.0)
flow.add(battery, trigger_policy=ANY)
flow.add(board, trigger_policy=ANY, require_current=True)


if __name__ == "__main__":
    drone_a, drone_b = InstanceKey("drone-a"), InstanceKey("drone-b")

    with flow.session(observability="silent") as session:
        waiter = Waiter(session)
        lines: list[str] = []

        def show(line: BoardLine) -> None:
            # The snapshot holds at least the propagation that notified us.
            on_board = session.snapshot().instances(BoardLine)
            assert line in on_board.values()
            lines.append(line.text)
            print("board:", line.text)

        session.on_change(BoardLine, show)

        print("1. Two orders, the planner answers")
        session.feed_instances({drone_a: Order("north", 1), drone_b: Order("east", 1)})
        waiter.push()

        print("2. A new order for drone-a while the planner is out")
        planner_down.set()
        session.feed_instances({drone_a: Order("harbor", 2)})
        errors = waiter.push()
        print("   reported:", [str(e) for e in errors])
        record = session.state(board)
        print("   board is", record.state.value, "- plan_route is", session.state(plan_route).state.value)
        print("   Route of drone-a current:", session.artifact_state(Route, drone_a).current)
        print("   the board still shows:", session.snapshot().instances(BoardLine)[drone_a].text)

        print("3. The planner is back; the order is sent again")
        planner_down.clear()
        session.feed_instances({drone_a: Order("harbor", 3)})
        waiter.push()

        assert record.state is NodeState.WAITING
        assert session.state(board).state is NodeState.RETURNED
        assert session.snapshot().instances(BoardLine)[drone_a] == BoardLine(
            "to harbor, battery 80% (order 3)"
        )
        assert len(lines) == 3  # never a line with a new battery and an old route

    print("session closed:", session.push() is False)
