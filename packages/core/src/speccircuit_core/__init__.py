"""Platform core for the transparent AI-agent orchestration platform.

The core is in-house and never outsourced (see docs/architecture.md):
the event log (source of truth), validated replay and projections, agent runtime
and tool-call budgeting, attention/policy gate, cost meter, flow engine, caches,
and the blast-radius graph.
"""

__version__ = "0.0.1"
