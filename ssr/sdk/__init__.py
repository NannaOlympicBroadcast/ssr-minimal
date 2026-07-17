"""ssr.sdk — build and drive SSR agents entirely from Python code.

* :class:`AgentSpec` / :class:`SessionSpec` / :class:`BusSpec` — declarative
  configuration: Python tools, MCP servers, skills (text or directories),
  context items, bus handlers, hooks, rules, tool disabling, bus membership.
* :class:`AgentRuntime` — spawns the background host process (agent +
  sub-agents + bus server when self-hosted) and exposes the control plane.
* :class:`Session` — a working-directory-bound session: queued tasks
  (multimodal + files), concurrent ``btw`` side questions, live event
  streaming, stop and command-approval round-trips.
"""

from .client import AgentRuntime, SdkError, Session, TaskHandle
from .spec import (
    AgentSpec,
    BusSpec,
    SessionSpec,
    encode_parts,
    resolve_tool_spec,
    skill_dir,
    skill_text,
)

__all__ = [
    "AgentRuntime",
    "AgentSpec",
    "BusSpec",
    "SdkError",
    "Session",
    "SessionSpec",
    "TaskHandle",
    "encode_parts",
    "resolve_tool_spec",
    "skill_dir",
    "skill_text",
]
