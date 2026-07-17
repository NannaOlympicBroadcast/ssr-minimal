"""Declarative specs for building agents and sessions from code.

An :class:`AgentSpec` describes one agent runtime: its Python tools, MCP
servers, skills, context items, bus handlers, hooks, rules and how it joins the
event bus (connect to an existing server, or self-host one). A
:class:`SessionSpec` describes one session inside a runtime: its working
directory, global rules and the extra skills / MCP servers / tools it loads on
top of the agent's base configuration.

Both specs are plain JSON-serialisable dicts on the wire, so the host process
can be handed the whole configuration over stdin and per-session extensions
over the bus.

Python tools are carried as ``"module:attr"`` import specs (the contract the
plugin ``agent_tools`` mechanism used): the attr is a plain typed function, or
a class constructed with the ToolKit exposing ``callables()``. Passing an
actual function/class object resolves it to its import path — the object must
therefore be importable by the host process (defined at module top level, not
inside a function or ``__main__`` without an importable module path).
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

# Printed by the host process on stdout once it is serving (see ssr.sdk.host).
READY_MARKER = "SSR_RT_READY"


def resolve_tool_spec(obj: "str | Callable | type") -> str:
    """Normalise a tool declaration to a ``"module:attr"`` import spec.

    Accepts an import spec string (returned unchanged after a sanity check), or
    a module-level function / class, which is resolved to its import path.
    """
    if isinstance(obj, str):
        spec = obj.strip()
        if ":" not in spec:
            raise ValueError(f"tool spec {spec!r} must look like 'module:attr'")
        return spec
    if inspect.isfunction(obj) or inspect.isclass(obj):
        module = getattr(obj, "__module__", "") or ""
        qualname = getattr(obj, "__qualname__", "") or getattr(obj, "__name__", "")
        if not module or not qualname:
            raise ValueError(f"cannot resolve import path for tool {obj!r}")
        if module == "__main__":
            raise ValueError(
                f"tool {qualname!r} is defined in __main__ and cannot be imported by the "
                "host process; move it into an importable module"
            )
        if "." in qualname and "<locals>" in qualname:
            raise ValueError(
                f"tool {qualname!r} is defined inside a function; the host process can "
                "only import module-level functions/classes"
            )
        return f"{module}:{qualname}"
    raise TypeError(f"unsupported tool declaration: {obj!r}")


def skill_text(name: str, content: str, description: str = "") -> dict:
    """Declare an inline skill from text (name + markdown content)."""
    if not name.strip() or not content.strip():
        raise ValueError("skill_text requires a non-empty name and content")
    rec = {"name": name.strip(), "content": content}
    if description:
        rec["description"] = description
    return rec


def skill_dir(path: "str | Path") -> str:
    """Declare a skill directory to scan (contains SKILL.md skills)."""
    return str(Path(path).expanduser())


def _normalise_skills(skills) -> list:
    out: list = []
    for s in skills or ():
        if isinstance(s, (str, Path)):
            out.append(str(Path(s).expanduser()))
        elif isinstance(s, dict) and s.get("name") and s.get("content"):
            out.append({k: str(v) for k, v in s.items()})
        else:
            raise ValueError(
                f"invalid skill declaration {s!r}: expected a directory path or "
                "{'name': ..., 'content': ...}"
            )
    return out


def _normalise_tools(tools) -> list[str]:
    return [resolve_tool_spec(t) for t in (tools or ())]


@dataclass
class BusSpec:
    """How the runtime joins the event bus.

    * ``url`` set — connect to an existing bus server at that URL.
    * ``url`` unset — self-host: the host process starts a
      :class:`ssr.bus.server.BusServer` on ``host:port`` (reusing an already
      bound server on the port, exactly like the embedded-bus behaviour of the
      original main process).
    """

    url: str | None = None
    host: str = "127.0.0.1"
    port: int = 8765
    api_key: str | None = None

    @property
    def serve(self) -> bool:
        return not self.url

    def to_dict(self) -> dict:
        return {"url": self.url, "host": self.host, "port": self.port,
                "api_key": self.api_key}

    @classmethod
    def from_dict(cls, data: dict | None) -> "BusSpec":
        data = data or {}
        return cls(
            url=data.get("url") or None,
            host=data.get("host") or "127.0.0.1",
            port=int(data.get("port") or 8765),
            api_key=data.get("api_key") or None,
        )


@dataclass
class AgentSpec:
    """Base configuration for one agent runtime (host process)."""

    name: str = "ssr"
    project_dir: str | None = None      # default working dir (sessions override)
    home: str | None = None             # SSR_HOME override for the host process
    model: str | None = None            # default model id override
    tools: list = field(default_factory=list)          # "module:attr" | callable | class
    mcp_servers: dict = field(default_factory=dict)    # mcp.json "mcpServers" shape
    skills: list = field(default_factory=list)         # dir path | {"name","content"}
    context: list = field(default_factory=list)        # {"category","title","text"}
    handlers: list = field(default_factory=list)       # {event, kind, ...}
    hooks: dict = field(default_factory=dict)          # {event: [{"command", ...}]}
    rules: str = ""                                     # global rules text
    disabled_tools: list = field(default_factory=list)  # tool group / tool names
    auto_approve: bool = True
    approval_timeout: float = 120.0
    bus: BusSpec = field(default_factory=BusSpec)
    env: dict = field(default_factory=dict)             # extra env for the host

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "project_dir": str(self.project_dir) if self.project_dir else None,
            "home": str(self.home) if self.home else None,
            "model": self.model,
            "tools": _normalise_tools(self.tools),
            "mcp_servers": dict(self.mcp_servers or {}),
            "skills": _normalise_skills(self.skills),
            "context": [dict(c) for c in (self.context or ())],
            "handlers": [dict(h) for h in (self.handlers or ())],
            "hooks": dict(self.hooks or {}),
            "rules": self.rules or "",
            "disabled_tools": [str(t) for t in (self.disabled_tools or ())],
            "auto_approve": bool(self.auto_approve),
            "approval_timeout": float(self.approval_timeout),
            "bus": self.bus.to_dict(),
            "env": {str(k): str(v) for k, v in (self.env or {}).items()},
        }

    @classmethod
    def from_dict(cls, data: dict) -> "AgentSpec":
        return cls(
            name=data.get("name") or "ssr",
            project_dir=data.get("project_dir") or None,
            home=data.get("home") or None,
            model=data.get("model") or None,
            tools=list(data.get("tools") or []),
            mcp_servers=dict(data.get("mcp_servers") or {}),
            skills=list(data.get("skills") or []),
            context=list(data.get("context") or []),
            handlers=list(data.get("handlers") or []),
            hooks=dict(data.get("hooks") or {}),
            rules=data.get("rules") or "",
            disabled_tools=list(data.get("disabled_tools") or []),
            auto_approve=bool(data.get("auto_approve", True)),
            approval_timeout=float(data.get("approval_timeout", 120.0)),
            bus=BusSpec.from_dict(data.get("bus")),
            env=dict(data.get("env") or {}),
        )


@dataclass
class SessionSpec:
    """Configuration for one session inside a runtime.

    Everything here is layered on top of the :class:`AgentSpec` base: skills,
    MCP servers, tools, context, handlers and hooks are merged (session entries
    added to the agent's), rules are appended, and ``cwd`` / ``model`` /
    ``disabled_tools`` / ``auto_approve`` override the base when set.
    """

    cwd: str | None = None
    rules: str = ""
    skills: list = field(default_factory=list)
    mcp_servers: dict = field(default_factory=dict)
    tools: list = field(default_factory=list)
    context: list = field(default_factory=list)
    handlers: list = field(default_factory=list)
    hooks: dict = field(default_factory=dict)
    disabled_tools: list | None = None
    auto_approve: bool | None = None
    model: str | None = None

    def to_dict(self) -> dict:
        return {
            "cwd": str(self.cwd) if self.cwd else None,
            "rules": self.rules or "",
            "skills": _normalise_skills(self.skills),
            "mcp_servers": dict(self.mcp_servers or {}),
            "tools": _normalise_tools(self.tools),
            "context": [dict(c) for c in (self.context or ())],
            "handlers": [dict(h) for h in (self.handlers or ())],
            "hooks": dict(self.hooks or {}),
            "disabled_tools": (
                None if self.disabled_tools is None
                else [str(t) for t in self.disabled_tools]
            ),
            "auto_approve": self.auto_approve,
            "model": self.model,
        }

    @classmethod
    def from_dict(cls, data: dict | None) -> "SessionSpec":
        data = data or {}
        return cls(
            cwd=data.get("cwd") or None,
            rules=data.get("rules") or "",
            skills=list(data.get("skills") or []),
            mcp_servers=dict(data.get("mcp_servers") or {}),
            tools=list(data.get("tools") or []),
            context=list(data.get("context") or []),
            handlers=list(data.get("handlers") or []),
            hooks=dict(data.get("hooks") or {}),
            disabled_tools=(
                None if data.get("disabled_tools") is None
                else list(data.get("disabled_tools") or [])
            ),
            auto_approve=data.get("auto_approve"),
            model=data.get("model") or None,
        )


# ------------------------------------------------------------------ wire parts
def encode_parts(
    text: str | None = None,
    parts: "list[dict] | None" = None,
    images: "list | None" = None,
    audio: "list | None" = None,
    files: "list | None" = None,
) -> list[dict]:
    """Build the JSON-safe task parts sent over the bus.

    * ``text`` — a text part.
    * ``images`` / ``audio`` — each entry is a file path (bytes read from disk,
      mime guessed), raw ``bytes`` (mime defaulted), a ``(bytes, mime)`` tuple,
      or an already-encoded part dict.
    * ``files`` — each entry is a file path (referenced in place; the host and
      client share a filesystem since the host is a local subprocess), a
      ``(name, bytes)`` tuple (content shipped base64 and written into the
      session's upload dir by the host), or a part dict.
    * ``parts`` — pre-built part dicts appended verbatim (media ``data`` may be
      ``bytes``, which are base64-encoded here).

    The wire format mirrors the ACP content blocks the agent already consumes:
    media parts are ``{"type", "mime_type", "data": <base64>}``.
    """
    import base64
    import mimetypes

    out: list[dict] = []
    if text:
        out.append({"type": "text", "text": str(text)})

    def _media(kind: str, entry, default_mime: str) -> dict:
        if isinstance(entry, dict):
            data = entry.get("data")
            if isinstance(data, (bytes, bytearray)):
                entry = {**entry, "data": base64.b64encode(bytes(data)).decode()}
            return {"type": kind, "mime_type": entry.get("mime_type") or default_mime,
                    "data": entry.get("data") or ""}
        if isinstance(entry, tuple) and len(entry) == 2:
            blob, mime = entry
            return {"type": kind, "mime_type": mime or default_mime,
                    "data": base64.b64encode(bytes(blob)).decode()}
        if isinstance(entry, (bytes, bytearray)):
            return {"type": kind, "mime_type": default_mime,
                    "data": base64.b64encode(bytes(entry)).decode()}
        path = Path(entry).expanduser()
        blob = path.read_bytes()
        mime = mimetypes.guess_type(path.name)[0] or default_mime
        return {"type": kind, "mime_type": mime,
                "data": base64.b64encode(blob).decode()}

    for entry in images or ():
        out.append(_media("image", entry, "image/png"))
    for entry in audio or ():
        out.append(_media("audio", entry, "audio/wav"))

    for entry in files or ():
        if isinstance(entry, dict):
            data = entry.get("data")
            if isinstance(data, (bytes, bytearray)):
                entry = {**entry, "data": base64.b64encode(bytes(data)).decode()}
            out.append({"type": "file", **{k: v for k, v in entry.items() if k != "type"}})
        elif isinstance(entry, tuple) and len(entry) == 2:
            name, blob = entry
            out.append({"type": "file", "name": str(name),
                        "data": base64.b64encode(bytes(blob)).decode()})
        else:
            path = Path(entry).expanduser().resolve()
            if not path.is_file():
                raise FileNotFoundError(f"no such file: {path}")
            out.append({"type": "file", "path": str(path), "name": path.name})

    for p in parts or ():
        if not isinstance(p, dict) or not p.get("type"):
            raise ValueError(f"invalid part: {p!r}")
        data = p.get("data")
        if isinstance(data, (bytes, bytearray)):
            p = {**p, "data": base64.b64encode(bytes(data)).decode()}
        out.append(p)
    return out


def decode_parts(wire_parts: list[dict], upload_dir: Path) -> list[dict]:
    """Turn wire parts back into :meth:`SSRAgent.run_parts` content parts.

    Text passes through; image/audio parts are base64-decoded to bytes (the
    shape the multimodal model consumes); file parts become text parts that
    reference a real path — content shipped inline is first written under
    ``upload_dir`` so the agent's filesystem tools can operate on it.
    """
    import base64

    out: list[dict] = []
    for p in wire_parts or ():
        kind = p.get("type")
        if kind == "text" and p.get("text"):
            out.append({"type": "text", "text": p["text"]})
        elif kind in ("image", "audio") and p.get("data"):
            out.append({
                "type": kind,
                "mime_type": p.get("mime_type") or ("image/png" if kind == "image" else "audio/wav"),
                "data": base64.b64decode(p["data"]),
            })
        elif kind == "file":
            name = str(p.get("name") or "upload.bin")
            if p.get("data"):
                upload_dir.mkdir(parents=True, exist_ok=True)
                safe = "".join(c for c in name if c.isalnum() or c in "._-") or "upload.bin"
                dest = upload_dir / safe
                dest.write_bytes(base64.b64decode(p["data"]))
                out.append({"type": "text",
                            "text": f"[file] '{name}' was uploaded and saved to {dest}"})
            elif p.get("path"):
                out.append({"type": "text",
                            "text": f"[file] '{name}' is available at {p['path']}"})
    return out
