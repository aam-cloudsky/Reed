"""
Settings shared by the tests of Reed.

Every session created during a test is subscribed at once to the helper of
the tests (tests/support/settle.py), so that no event is missed, and is
closed when the test ends, so that no thread of Reed outlives its test. On
Reed 2 (no thread, no close) both steps are skipped.
"""

from __future__ import annotations

import pytest

from reed.execution import session as session_module
from support import settle

_created: list = []
_original_init = session_module.Session.__init__


def _tracking_init(self, *args, **kwargs):
    _original_init(self, *args, **kwargs)
    if hasattr(self, "on_state_change"):
        settle._waiter_for(self)
    _created.append(self)


def untrack(session) -> None:
    """Stop holding `session`, so that a test can abandon it and let it be
    collected (the tests of the life cycle of a session)."""
    _created[:] = [s for s in _created if s is not session]


session_module.Session.__init__ = _tracking_init


@pytest.fixture(autouse=True)
def _close_sessions():
    yield
    sessions, _created[:] = list(_created), []
    for session in sessions:
        close = getattr(session, "close", None)
        if close is not None:
            close()
