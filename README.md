# SSR Minimal Runtime ✨

A **code-driven coding agent runtime**, built on [Google ADK](https://google.github.io/adk-docs/)
and Gemini. The interactive TUI, IM channels, plugins, robotics and cloud
pairing of the original SSR Agent are stripped away — what remains is the core
(agent loop, context pool, event bus, MCP client, memory, planning, sub-agents,
agent registry / srdb debugger) plus a Python **SDK** that is the *only* way to
create and run agents.

```
pip install -e .
```

Configure `~/.ssr/.env` (see `.env.example`): `GEMINI_API_KEY` is required for
model turns, `TAVILY_API_KEY` for the `web_search` tool.

## The 60-second tour

```python
from ssr.sdk import AgentRuntime, AgentSpec, BusSpec, SessionSpec, skill_text

spec = AgentSpec(
    # ---- extend the agent from code -------------------------------------
    tools=["mypkg.tools:weather"],           # python tools ("module:attr", or
                                             #  pass the function object itself)
    mcp_servers={                            # MCP servers, mcp.json shape
        "echo": {"command": "python", "args": ["echo_server.py"]},
        "sse":  {"url": "http://127.0.0.1:9000/sse"},
    },
    skills=[                                 # skills: inline text or directories
        skill_text("deploy", "# How to deploy\nRun `make deploy` …"),
        "/path/to/skill-dirs",
    ],
    context=[{"category": "refs",            # extra context-pool items
              "title": "api docs", "text": "the api lives at /v2"}],
    handlers=[{"event": "ci.failed",         # bus handlers registered at startup
               "kind": "subagent", "prompt": "Investigate the CI failure."}],
    hooks={"Stop": [{"command": "notify-send done"}]},
    rules="Always answer in English.",       # global rules text
    disabled_tools=["web", "filesystem"],    # switch off built-in tool groups
    auto_approve=False,                      # command approvals over the stream
    # ---- choose the bus -------------------------------------------------
    bus=BusSpec(port=8765),                  # self-host a bus server …
    # bus=BusSpec(url="ws://10.0.0.5:8765"), # … or join an existing one
)

with AgentRuntime.start(spec) as rt:         # ⇦ spawns ONE background process
    session = rt.create_session(SessionSpec( #    (agent + sub-agents + bus)
        cwd="/path/to/repo",                 # session working directory
        rules="Prefer small diffs.",         # session-level rules
        skills=[skill_text("style", "…")],   # extra skills for this session
        mcp_servers={"repo-tools": {"command": "python", "args": ["t.py"]}},
    ))

    # Tasks queue FIFO — one agent turn at a time, multimodal + files:
    t1 = session.add_task("Summarise the failing test",
                          files=["/tmp/pytest.log"],
                          images=["screenshot.png"])
    t2 = session.add_task("Now fix it")      # waits for t1

    # btw runs ALONGSIDE the current task (the classic /btw flow):
    side = session.add_btw("which model are you running?")

    # Stream everything the agent does, live:
    for ev in session.events(timeout=120):
        print(ev["type"], ev)                # turn_start / thinking / tool_call
        if ev["type"] == "approval_request": # tool_result / reply / task_done …
            session.approve("allow")         # or ("deny", reason="use ls")
        if ev["type"] == "task_done" and ev["task_id"] == t2.id:
            break

    print(t1.result(), side.result())
    session.stop()                           # interrupt a running turn
```

Everything in the spec is JSON-serialisable; the runtime is a separate
background process (`python -m ssr.sdk.host`) that the SDK talks to purely over
the **event bus**, so any other process connected to the same bus can observe
or drive the same sessions — `AgentRuntime.attach(bus_url, runtime_id)`
reconnects to a runtime left running with `rt.close(shutdown=False)`.

## What's inside

| Piece | What it does |
| --- | --- |
| `ssr/agent/` | `SSRAgent` (ADK/genai agent loop), `ToolKit` (filesystem, shell + background terminals, planning `update_plan`/`get_plan`, memory `remember`/`recall_memory`, `search_context`, `web_search`, `spawn_sub_agent`, bus tools), `MemoryStore` (`memory.md` + `past_chats.jsonl`), `SessionStore` (append-only transcripts in `~/.ssr/sessions/`) |
| `ssr/context_pool/` | Five categories — tools / configurations / skills / memory / refs — with classic grep + model2vec embedding retrieval; fed from disk (`claude.md`, `REFS.md`, skill dirs, memory) **and** from the SDK spec |
| `ssr/bus/` | In-process `MessageBus` per agent, WebSocket `BusServer`, sync `BusClient`, `RemoteBusBridge`; topic wildcards `*`/`**`; handler action kinds `subagent` / `mcp_tool` / `shell` / `python` |
| `ssr/srdb/` | Per-process debug server + **agent registry**: list live agents/sub-agents, edit sessions/handlers, `srdb.watch` real-time event stream, `srdb.eval` in the live runtime. Links print on stderr; `Session.srdb_link` carries them |
| `ssr/integrations/mcp_client.py` | MCP over stdio + SSE; `~/.ssr/mcp.json` merged with `AgentSpec.mcp_servers`; tools exposed as `mcp__<server>__<tool>` |
| `ssr/integrations/miloco.py` | [Miloco](https://github.com/XiaoMi/xiaomi-miloco) integration: smart-home persona + embedded device-type context (`apply_smart_home_scope`), the `miloco_im_push`/`miloco_notify_bind`/`miloco_notify_unbind`/`miloco_habit_suggest` tools, and `start_bus_bridge`/`MilocoAgentHandler` implementing Miloco's `/miloco/webhook` agent protocol so Miloco's perception/rule engine can drive an `SSRAgent` directly |
| `ssr/models.py`, `ssr/providers/` | `~/.ssr/models.json` multi-model config; gemini / anthropic / openai providers with retry + fallback |
| `ssr/hooks.py`, `ssr/rules.py`, `ssr/permissions.py`, `ssr/approval.py` | Claude-Code-style hooks, rules files + SDK rules text, command allow-list, auto/remote approval handlers |
| `ssr/sdk/` | `spec.py` (AgentSpec / SessionSpec / BusSpec + multimodal wire parts), `host.py` (the background process), `client.py` (`AgentRuntime`, `Session`, `TaskHandle`) |

### Built-in tool groups (disable any of them)

`filesystem` (read/write/list), `shell` (run_command + background terminals),
`plan`, `memory`, `context` (search/reindex), `web`, `subagent`, `bus` — pass
group names or individual tool names in `disabled_tools`.

### Session protocol (over the bus)

| Topic | Payloads |
| --- | --- |
| `ssr.rt.<rid>.control` | `create_session` / `close_session` / `ping` / `shutdown` (+ `reply_topic`) |
| `ssr.session.<sid>.in` | `task` (queued FIFO) / `btw` (concurrent) / `stop` / `approval` |
| `ssr.session.<sid>.event` | every agent event (`turn_start`, `thinking`, `tool_call`, `tool_result`, `reply`, `sub_agent`, `bus_event`, …) + `task_queued` / `task_started` / `task_done` / `btw_done` / `approval_request` / `session_closed` / `error` |

Task parts on the wire: `{"type": "text"}`, `{"type": "image"|"audio",
"mime_type", "data": base64}` (inline to the multimodal model), and
`{"type": "file", "path"| "name"+"data"}` — files land on disk (inline content
is written under `<cwd>/.ssr/uploads/<task>/`) and are referenced in the
prompt so the agent's filesystem tools operate on the real thing.

## Debugging a live runtime

Every agent prints `[srdb] debug this agent: tcp://127.0.0.1:<port>?key=…` on
stderr (the SDK host inherits stderr; `Session.srdb_link` has it too):

```python
from ssr.srdb import SrdbClient
c = SrdbClient(session.srdb_link).connect()
c.agents()                                   # every live agent in the process
c.eval("agent.models_config.get_primary().id")
for frame in c.stream():                     # real-time turn events
    print(frame)
```

Disable with `SSR_SRDB=0`. It binds to loopback and requires the key;
`srdb.eval` is full in-process Python — debug only.

## Miloco integration

Scope an agent to smart-home duty and embed
[Miloco](https://github.com/XiaoMi/xiaomi-miloco)'s device/perception/task/rule
data types as context:

```python
from ssr.config import load_settings
from ssr.agent.core import SSRAgent
from ssr.integrations.miloco import apply_smart_home_scope, start_bus_bridge

settings = load_settings()
apply_smart_home_scope(settings)          # butler persona + device-type reference doc
agent = SSRAgent(settings)
start_bus_bridge(agent)                   # /miloco/webhook receiver + connectivity heartbeat
```

`start_bus_bridge` starts a small stdlib HTTP server on Miloco's own default
agent-webhook port (`18789`), so a Miloco install pointed at its default
`agent.webhook_url` can drive this agent with **no extra config** — Miloco's
perception/rule engine calls `POST /miloco/webhook` with `{action, payload}`
and gets back `{code, message, data}`, exactly the contract Miloco's own
OpenClaw plugin implements (see `ssr/integrations/miloco_context.md` for the
full data-type reference). Each Miloco `sessionKey` gets its own persistent
`SSRAgent`, so concurrent lanes (main/rule/suggestion/…) don't race on shared
conversation history. `MilocoConfig` resolves `$MILOCO_HOME`
(`~/.openclaw/miloco` by default) the same way `miloco-cli` does — override
with `MILOCO_HOME` / `MILOCO_SERVER_URL` / `MILOCO_AGENT_WEBHOOK_PORT` /
`MILOCO_AGENT_AUTH_BEARER`.

## Docker

```
python scripts/docker_build.py                                            # plain build
python scripts/docker_build.py --pip-mirror tsinghua --apt-mirror aliyun \
    --registry-mirror daocloud                                            # CN mirrors
```

Builds the image from the root `Dockerfile` (`ENTRYPOINT python -m
ssr.sdk.host`) with a live, step-by-step progress view (parsed from
`docker build --progress=plain`), writing `docker-build.log` (full raw
output) and `docker-build-report.json` (per-step timing/status) alongside
it. `--pip-mirror` / `--apt-mirror` / `--registry-mirror` accept a preset
name (see `PIP_MIRRORS`/`APT_MIRRORS`/`REGISTRY_MIRRORS` in the script) or
any raw URL/hostname/registry-prefix — they map to the Dockerfile's
`PIP_INDEX_URL` / `APT_MIRROR` / `BASE_IMAGE` build args, so `docker build
--build-arg ...` directly works too if you'd rather skip the visualizer.

## Tests

```
python -m pytest
```

The suite covers the bus, context pool, MCP client, srdb, hooks/rules/
permissions, the toolkit (including tool disabling and import-spec tools),
the Miloco integration (webhook protocol, session pooling, habit-suggest
state machine) and the docker-build progress parser, plus the SDK
end-to-end: an in-process host with only the provider call stubbed, and a
real spawned host subprocess driven purely over the bus.
