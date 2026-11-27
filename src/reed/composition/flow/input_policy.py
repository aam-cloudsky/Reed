"""
The policy of a type of input (Reed 3; the contract, Section 5).

Reed decides whether a push is admitted from the topology of the flow, the
states of its nodes and the policy of each type of input in the push. The
application declares the policy per type, on the flow:

    flow.set_input_policy(Command, InputPolicy.PRESERVE_ALL)

The policy is a mechanism of the graph, the same for any flow; the meaning
of an input for the business is not Reed's concern (I-17).
"""

from __future__ import annotations

from enum import Enum


class InputPolicy(Enum):
    """What a push of a type meets when the chain it reaches is busy."""

    REJECT_WHILE_RUNNING = "reject_while_running"
    """push returns False while a task of a node downstream of the type runs,
    or while a push of the type waits in the queue. For an expensive command
    that must not run twice at once."""

    LATEST_WINS = "latest_wins"
    """The default. Admitted; merged with a push of the same types still
    waiting at the end of the queue; an older task of a node it reaches is
    cancelled and its result dropped (I-5, I-9). For edits that supersede
    one another."""

    PRESERVE_ALL = "preserve_all"
    """Admitted and kept as its own event, in the order of submission;
    nothing is merged or cancelled, and results are committed in the order
    of the firings (I-20). For commands to a service, a battery of
    experiments."""
