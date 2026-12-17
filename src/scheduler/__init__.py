"""Agentic Scheduler."""

import logging

# Our own log lines (a failed LLM call, for example) must reach the console on any host.
_log = logging.getLogger(__name__)
if not _log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    _log.addHandler(_handler)
    _log.setLevel(logging.INFO)
    _log.propagate = False  # otherwise a configured root logger would print each line twice
