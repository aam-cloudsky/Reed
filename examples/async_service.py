"""
Async def nodes, policies of inputs, and the states of a session (Reed 3).

`plan_route` asks a (fake) remote service for a route: it is an `async def`
node, run as a task on the loop of Reed, so the session keeps answering while
it waits. `estimate_cost` is a fast def node on another branch of the same
input. `summary` joins both and requires current inputs, so it never mixes a
new cost with an old route.

`Command` is declared REJECT_WHILE_RUNNING: a second command is refused while
the first one runs. Every other type keeps the default, LATEST_WINS.
"""

import asyncio
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from reed_wait import Waiter  # noqa: E402

from reed import Flow, InputPolicy, NodeState, TriggerPolicy  # noqa: E402

ANY = TriggerPolicy.ANY_INPUT_CHANGED


@dataclass(frozen=True)
class Destination:
    name: str


@dataclass(frozen=True)
class Route:
    stops: tuple[str, ...]


@dataclass(frozen=True)
class Cost:
    value: float


@dataclass(frozen=True)
class Summary:
    text: str


@dataclass(frozen=True)
class Command:
    action: str


@dataclass(frozen=True)
class Reply:
    accepted: bool
    detail: str


async def plan_route(destination: Destination) -> Route:
    await asyncio.sleep(0.2)  # the remote service thinks
    return Route(("base", destination.name))


def estimate_cost(destination: Destination) -> Cost:
    return Cost(10.0 * len(destination.name))


def summary(route: Route, cost: Cost) -> Summary:
    return Summary(f"{' -> '.join(route.stops)} for {cost.value:.0f}")


async def send(command: Command) -> Reply:
    await asyncio.sleep(0.2)
    return Reply(accepted=command.action == "start", detail=command.action)


flow = Flow()
flow.add(plan_route, trigger_policy=ANY, timeout=2.0)
flow.add(estimate_cost, trigger_policy=ANY)
flow.add(summary, trigger_policy=ANY, require_current=True)
flow.add(send, trigger_policy=ANY)
flow.set_input_policy(Command, InputPolicy.REJECT_WHILE_RUNNING)


if __name__ == "__main__":
    with flow.session(observability="silent") as session:
        waiter = Waiter(session)
        session.on_change(Summary, lambda s: print("summary:", s.text))
        readmitted = threading.Event()
        session.on_state_change(
            lambda c: c.kind == "admission" and c.domain_type is Command and c.admitted and readmitted.set()
        )

        started = threading.Event()
        session.on_state_change(
            lambda c: c.kind == "node" and c.node is plan_route and c.state is NodeState.RUNNING and started.set()
        )

        session.feed(Destination("north"))
        session.push()  # returns at once
        assert started.wait(5)  # reported by an event when the task starts
        print("plan_route is", session.state(plan_route).state.value)
        print("summary is", session.state(summary).state.value)
        print("Route pending:", session.artifact_state(Route).pending)
        waiter.push()  # nothing new staged: waits for the quiescence after both

        session.feed(Command("start"))
        print("first command admitted:", session.push())
        session.feed(Command("start"))
        admission = session.can_push(Command)
        print("second command:", "admitted" if admission.admitted else f"refused ({admission.reason})")
        print("push returns:", session.push())  # False: the first one is still running
        assert readmitted.wait(5)  # the admission of Command changes when it ends
        waiter.push()  # the staged command, still staged, is pushed now
        print("reply:", session.snapshot().get(Reply))
        print("send is", session.state(send).state.value)

        assert session.snapshot().get(Summary) == Summary("base -> north for 50")
        assert session.state(send).state is NodeState.RETURNED
