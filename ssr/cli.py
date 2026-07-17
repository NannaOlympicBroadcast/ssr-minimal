"""SSR Agent command-line entrypoint and interactive TUI."""

from __future__ import annotations

import argparse
import sys

from rich.console import Console
from rich.markup import escape

from . import __version__
from .banner import render_banner
from .config import Settings, load_settings, missing_required
from .skills.manager import install_builtin_skills
from .plugins import install_builtin_plugins


def _short(val, limit: int = 120) -> str:
    """One-line, length-capped, markup-safe rendering of a tool arg/result."""
    s = str(val).replace("\n", " ⏎ ")
    s = s[:limit] + ("…" if len(s) > limit else "")
    return escape(s)


def make_event_renderer(console: Console):
    """Return an on_event callback that prints agent thinking + tool activity."""

    def render(ev: dict) -> None:
        typ = ev.get("type")
        pad = "    " if ev.get("agent") == "sub" else ""
        if typ == "thinking":
            console.print(f"{pad}[dim italic]💭 {_short(ev.get('text', ''), 400)}[/dim italic]")
        elif typ == "sub_agent":
            console.print(f"[magenta]🤖 sub-agent[/magenta] [dim]{_short(ev.get('task', ''), 120)}[/dim]")
        elif typ == "tool_call":
            args = ev.get("args") or {}
            argstr = ", ".join(f"{k}={_short(v, 60)}" for k, v in args.items())
            console.print(f"{pad}[yellow]🔧 {escape(str(ev.get('name', '')))}[/yellow][dim]({argstr})[/dim]")
        elif typ == "tool_result":
            res = ev.get("result", "")
            style = "red" if str(res).startswith("ERROR") else "green"
            console.print(f"{pad}[dim]   ↳[/dim] [{style}]{_short(res, 200)}[/{style}]")
        elif typ == "terminal_completed":
            tid = ev.get("terminal_id")
            code = ev.get("exit_code")
            console.print(f"\n[bold green]🔔 Background terminal {tid} completed with exit code {code}[/bold green]")

    return render

ENV_TEMPLATE = """\
# SSR Agent configuration (~/.ssr/.env)
# Required:
GEMINI_API_KEY=
TAVILY_API_KEY=
DEFAULT_MODEL=gemini-3.1-flash-lite

# Event bus (optional). Every main process starts a non-blocking bus server so
# external scripts / other agents can connect; set an api key to require auth.
# SSR_BUS_API_KEY=
# SSR_BUS_HOST=127.0.0.1
# SSR_BUS_PORT=8765
# SSR_BUS_SERVE=1          # set 0 to disable the embedded server
# SSR_BUS_URL=             # bridge to an external bus server instead
"""

MCP_TEMPLATE = """\
{
  "mcpServers": {
  }
}
"""


def _first_run_setup(settings: Settings, console: Console) -> None:
    """Create ~/.ssr scaffolding, .env template, mcp.json and built-in skills."""
    settings.ensure_dirs()
    if not settings.env_file.exists():
        settings.env_file.write_text(ENV_TEMPLATE, "utf-8")
    if not settings.mcp_config.exists():
        settings.mcp_config.write_text(MCP_TEMPLATE, "utf-8")
    installed = install_builtin_skills(settings.skills_dir)
    if installed:
        console.print(f"[green]Installed built-in skills:[/green] {', '.join(installed)}")
    installed_plugins = install_builtin_plugins(settings.plugins_dir)
    if installed_plugins:
        console.print(f"[green]Installed built-in plugins:[/green] {', '.join(installed_plugins)}")


def cmd_init(args, settings: Settings, console: Console) -> int:
    _first_run_setup(settings, console)
    install_builtin_skills(settings.skills_dir, force=True)
    install_builtin_plugins(settings.plugins_dir, force=True)
    console.print(f"[green]✓[/green] SSR home ready at [bold]{settings.home}[/bold]")
    console.print(f"  Edit [bold]{settings.env_file}[/bold] to add GEMINI_API_KEY / TAVILY_API_KEY")
    return 0


def _merge_hosted_mcp(settings: Settings, url: str | None) -> None:
    """Add the persist-vault Hosted Tools SSE-MCP server to ~/.ssr/mcp.json."""
    if not url:
        return
    import json

    path = settings.mcp_config
    try:
        data = json.loads(path.read_text("utf-8")) if path.exists() else {}
    except Exception:
        data = {}
    servers = data.get("mcpServers") or data.get("servers") or {}
    servers["hosted-integrations"] = {"url": url, "description": "persist-vault Hosted Tools"}
    data["mcpServers"] = servers
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")


def cmd_login(args, settings: Settings, console: Console) -> int:
    """Pair this agent with a persist-vault cloud account (OAuth-style device flow).

    Opens the site's approval page in a browser; the user confirms, copies the
    authorization code shown there, and pastes it back here. We then store the
    account token + cloud-bus + Hosted-Tools URLs in ~/.ssr/cloud.json so every
    subsequent ``ssr`` run joins the cloud bus and loads the hosted tools.
    """
    import json
    import socket
    import webbrowser

    try:
        import httpx
    except Exception:
        console.print("[red]httpx not available — cannot run ssr login[/red]")
        return 1

    base = (getattr(args, "url", None) or "").strip().rstrip("/")
    if not base:
        base = console.input("persist-vault 站点地址 (如 https://vault.example.com): ").strip().rstrip("/")
    if not base:
        console.print("[red]需要提供 persist-vault 站点地址[/red]")
        return 1
    device = getattr(args, "device", None) or socket.gethostname()

    try:
        with httpx.Client(timeout=30) as c:
            r = c.post(f"{base}/api/pair/start", json={"device_label": device})
            r.raise_for_status()
            data = r.json()
    except Exception as e:
        console.print(f"[red]发起配对失败：{e}[/red]")
        return 1

    verify = data.get("verification_url")
    console.print("\n[bold]请在浏览器中打开并确认配对：[/bold]")
    console.print(f"  [cyan]{verify}[/cyan]")
    try:
        webbrowser.open(verify)
    except Exception:
        pass

    code = console.input("\n确认后，把网页上显示的授权码粘贴到这里: ").strip()
    if not code:
        console.print("[red]未输入授权码[/red]")
        return 1

    try:
        with httpx.Client(timeout=30) as c:
            r = c.post(f"{base}/api/pair/exchange", json={"code": code})
            if r.status_code != 200:
                try:
                    msg = r.json().get("error", r.text)
                except Exception:
                    msg = r.text
                console.print(f"[red]兑换失败：{msg}[/red]")
                return 1
            creds = r.json()
    except Exception as e:
        console.print(f"[red]兑换授权码失败：{e}[/red]")
        return 1

    settings.ensure_dirs()
    settings.cloud_config.write_text(json.dumps(creds, ensure_ascii=False, indent=2), "utf-8")
    _merge_hosted_mcp(settings, creds.get("hosted_mcp_url"))

    console.print(f"\n[green]✓[/green] 已与账号 [bold]{creds.get('username')}[/bold] 配对。")
    console.print(f"  云端总线: {creds.get('bus_url')}")
    console.print(f"  Hosted Tools: {creds.get('hosted_mcp_url')}")
    console.print("  下次启动 ssr 时将自动接入云端总线并加载 Hosted Tools。")
    return 0


def cmd_ask(args, settings: Settings, console: Console) -> int:
    from .agent.core import SSRAgent

    if args.cwd:
        settings = load_settings(args.cwd)
    missing = missing_required(settings)
    if "GEMINI_API_KEY" in missing:
        console.print("[red]GEMINI_API_KEY not set — configure ~/.ssr/.env[/red]")
        return 1
    agent = SSRAgent(settings)
    reply = agent.run(args.prompt)
    console.print(reply)

    # Async bus workflows (e.g. the openarm suspend -> completion-handler -> wake
    # loop) keep working only while the process is alive. A one-shot `ssr ask`
    # would otherwise exit the moment the first turn ends — before any bus reaction
    # can arrive — so --keep-alive idles here, draining bus events and running woken
    # handler turns, until there's been no bus activity for the given window.
    keep_alive = float(getattr(args, "keep_alive", 0.0) or 0.0)
    if keep_alive > 0:
        import time

        from .robotics import protocol as armp  # arm.task.success ends the wait early

        last = [time.time()]
        done = {"ok": False}
        agent.bus.subscribe("**", lambda ev: last.__setitem__(0, time.time()))
        agent.bus.subscribe(armp.TOPIC_TASK_SUCCESS, lambda ev: done.__setitem__("ok", True))
        console.print(f"[dim]keep-alive: awaiting bus activity (idle exit after "
                      f"{keep_alive:.0f}s)… Ctrl-C to stop[/dim]")
        try:
            while not done["ok"] and (time.time() - last[0]) < keep_alive:
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        agent.close()
    return 0


def cmd_index(args, settings: Settings, console: Console) -> int:
    from .context_pool.retrieval import Retriever

    retr = Retriever(settings)
    cats = [args.category] if args.category else None
    with console.status("[cyan]Building model2vec index…"):
        counts = retr.reindex(cats)
    console.print("[green]Indexed:[/green] " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    return 0


def cmd_task(args, settings: Settings, console: Console) -> int:
    from .integrations import pm2

    if args.task_action == "create":
        task = pm2.BackgroundTask(name=args.name, prompt=args.prompt, cwd=args.cwd or str(settings.project_dir), cron=args.cron)
        console.print(pm2.create_task(settings, task))
    elif args.task_action == "list":
        for name, t in pm2.list_tasks(settings).items():
            console.print(f"[bold]{name}[/bold] (cron={t.get('cron')}) cwd={t.get('cwd')}\n  {t.get('prompt')}")
    elif args.task_action == "delete":
        console.print(pm2.delete_task(settings, args.name))
    return 0


def cmd_task_run(args, settings: Settings, console: Console) -> int:
    from .integrations import pm2

    print(pm2.run_task(settings, args.task))
    return 0


def cmd_feishu(args, settings: Settings, console: Console) -> int:
    # Deprecated alias, mapping to channel command
    console.print("[yellow]WARNING: ssr feishu is deprecated, use ssr channel instead[/yellow]")
    args.channel_action = "config" if args.feishu_action == "configure" else "on"
    args.channel_name = "feishu"
    return cmd_channel(args, settings, console)


def cmd_channel(args, settings: Settings, console: Console) -> int:
    import ssr.channels  # trigger registration
    from ssr.channels.registry import registry
    import time
    
    action = args.channel_action
    if action == "configure":
        action = "config"
    elif action == "serve":
        action = "on"
    
    if action == "config":
        channel_name = args.channel_name
        channel = registry.get(channel_name)
        if not channel:
            console.print(f"[red]Channel '{channel_name}' not found.[/red]")
            return 1
        channel.configure(settings)
        return 0

    if action == "login":
        if args.channel_name == "xiaomi":
            from ssr.integrations.xiaomi import browser_login, interactive_login
            pass_token = getattr(args, "pass_token", None)
            user_id = getattr(args, "user_id", None)
            if getattr(args, "browser", False):
                console.print("[cyan]通过 Chrome DevTools 打开浏览器登录，登录后自动获取 token…[/cyan]")
                result = browser_login(settings, timeout=getattr(args, "timeout", 300.0))
            else:
                if pass_token:
                    console.print("[cyan]使用 passToken 登录（跳过密码与安全验证）…[/cyan]")
                else:
                    console.print("[cyan]开始小米登录（如需安全验证，请按提示在浏览器完成）…[/cyan]")
                result = interactive_login(settings, pass_token=pass_token, user_id=user_id)
            if result == "OK":
                console.print("[green]✓ 小米登录成功，登录态已缓存。现在可以启动网关：ssr gateway start <name>[/green]")
                return 0
            console.print(f"[red]{result}[/red]")
            return 1
        console.print(f"[yellow]'{args.channel_name}' 不支持 login 操作。[/yellow]")
        return 1

    elif action == "on":
        channel_name = args.channel_name
        if channel_name == "all":
            import threading
            threads = []
            for ch in registry.list_channels():
                try:
                    t = threading.Thread(target=ch.serve, args=(settings,), daemon=True)
                    t.start()
                    threads.append(t)
                    console.print(f"[green]Started channel '{ch.name}' listening.[/green]")
                except Exception as e:
                    console.print(f"[red]Failed to start channel '{ch.name}': {e}[/red]")
            
            if threads:
                try:
                    while True:
                        time.sleep(1)
                except (KeyboardInterrupt, SystemExit):
                    pass
            return 0
        else:
            channel = registry.get(channel_name)
            if not channel:
                console.print(f"[red]Channel '{channel_name}' not found.[/red]")
                return 1
            channel.serve(settings)
            return 0
            
    elif action == "list":
        console.print("Registered channels:")
        for ch in registry.list_channels():
            console.print(f"- [bold cyan]{ch.name}[/bold cyan]")
        return 0
        
    elif action == "status":
        for ch in registry.list_channels():
            has_config = False
            if ch.name == "feishu":
                from ssr.integrations.feishu import load_config
                has_config = load_config(settings) is not None
            elif ch.name == "wechat":
                has_config = (settings.home / "wechat.json").exists()
            elif ch.name == "xiaomi":
                from ssr.integrations.xiaomi import load_config as _load_xiaomi
                has_config = _load_xiaomi(settings) is not None
            status = "[green]configured[/green]" if has_config else "[yellow]not configured[/yellow]"
            console.print(f"Channel [bold cyan]{ch.name}[/bold cyan]: {status}")
        return 0
        
    return 0


def _render_stats_table(gw, settings, names: list[str], with_cpu: bool):
    from rich.table import Table

    mgr = gw.get_manager()
    table = Table(title=f"SSR Gateway resource usage ({mgr.backend})")
    table.add_column("Name", style="cyan")
    table.add_column("Status", style="bold")
    table.add_column("PID", justify="right", style="dim")
    table.add_column("Memory (RSS)", justify="right", style="magenta")
    table.add_column("Threads", justify="right")
    if with_cpu:
        table.add_column("CPU %", justify="right", style="yellow")
    table.add_column("Source", style="dim")
    for name in names:
        st = gw.gather_stats(settings, name, with_cpu=with_cpu)
        running = "[green]running[/green]" if st.get("running") else "[yellow]stopped[/yellow]"
        row = [
            name, running,
            str(st.get("pid") or "-"),
            gw.format_bytes(st.get("rss")),
            str(st.get("threads") or "-"),
        ]
        if with_cpu:
            cpu = st.get("cpu_percent")
            row.append(f"{cpu:.1f}" if cpu is not None else "-")
        row.append(st.get("source") or "-")
        table.add_row(*row)
    return table


def _gateway_stats(args, settings: Settings, console: Console) -> int:
    from .integrations import gateway as gw

    gateways = gw.load_gateways(settings)
    if args.name:
        if args.name not in gateways:
            console.print(f"[red]No gateway named '{args.name}'.[/red]")
            return 1
        names = [args.name]
    else:
        names = list(gateways)
    if not names:
        console.print("[yellow]No gateways installed. Create one with: ssr gateway install <name> --channel <channel>[/yellow]")
        return 0

    with_cpu = bool(getattr(args, "cpu", False))
    if not getattr(args, "watch", False):
        console.print(_render_stats_table(gw, settings, names, with_cpu))
        return 0

    # Live monitoring: refresh until interrupted.
    import time
    from rich.live import Live

    interval = max(0.5, float(getattr(args, "interval", 2.0)))
    try:
        with Live(_render_stats_table(gw, settings, names, with_cpu),
                  console=console, refresh_per_second=4) as live:
            while True:
                time.sleep(interval)
                live.update(_render_stats_table(gw, settings, names, with_cpu))
    except KeyboardInterrupt:
        console.print("[dim]stopped.[/dim]")
    return 0


def cmd_gateway(args, settings: Settings, console: Console) -> int:
    from .integrations import gateway as gw

    action = args.gateway_action

    if action == "run":
        # Foreground entrypoint used by the installed system service.
        return gw.run_gateway(settings, args.name)

    if action == "install":
        if args.channel not in gw.VALID_CHANNELS:
            console.print(f"[red]Unknown channel '{args.channel}'. Choose from: {', '.join(gw.VALID_CHANNELS)}[/red]")
            return 1
        record = gw.Gateway(name=args.name, channel=args.channel, cwd=args.cwd or "")
        gw.add_gateway(settings, record)
        mgr = gw.get_manager()
        console.print(f"[dim]service backend: {mgr.backend}[/dim]")
        msg = mgr.install(settings, record, start=not args.no_start)
        console.print(f"[green]✓[/green] Gateway [bold]{args.name}[/bold] → channel [cyan]{args.channel}[/cyan]")
        console.print(msg)
        return 0

    if action == "uninstall":
        mgr = gw.get_manager()
        console.print(mgr.uninstall(settings, args.name))
        if gw.remove_gateway(settings, args.name):
            console.print(f"[green]✓[/green] Gateway '{args.name}' removed.")
        else:
            console.print(f"[yellow]No gateway record named '{args.name}'.[/yellow]")
        return 0

    if action in ("start", "stop", "restart"):
        if gw.get_gateway(settings, args.name) is None:
            console.print(f"[red]No gateway named '{args.name}'. Install it first.[/red]")
            return 1
        mgr = gw.get_manager()
        console.print(getattr(mgr, action)(settings, args.name))
        return 0

    if action == "status":
        mgr = gw.get_manager()
        gateways = gw.load_gateways(settings)
        if args.name:
            gateways = {args.name: gateways[args.name]} if args.name in gateways else {}
            if not gateways:
                console.print(f"[red]No gateway named '{args.name}'.[/red]")
                return 1
        if not gateways:
            console.print("[yellow]No gateways installed. Create one with: ssr gateway install <name> --channel <channel>[/yellow]")
            return 0
        from rich.table import Table
        table = Table(title=f"SSR Gateways ({mgr.backend})")
        table.add_column("Name", style="cyan")
        table.add_column("Channel", style="green")
        table.add_column("Status", style="bold")
        table.add_column("Memory", style="magenta", justify="right")
        table.add_column("CWD", style="dim")
        for name, record in gateways.items():
            st = gw.gather_stats(settings, name)
            table.add_row(name, record.channel, mgr.status(settings, name),
                          gw.format_bytes(st.get("rss")), record.cwd or "-")
        console.print(table)
        return 0

    if action == "stats":
        return _gateway_stats(args, settings, console)

    if action == "list":
        gateways = gw.load_gateways(settings)
        if not gateways:
            console.print("[yellow]No gateways installed.[/yellow]")
            return 0
        for name, record in gateways.items():
            console.print(f"- [bold cyan]{name}[/bold cyan] → channel [green]{record.channel}[/green]"
                          + (f"  cwd={record.cwd}" if record.cwd else ""))
        return 0

    return 0


def cmd_miloco(args, settings: Settings, console: Console) -> int:
    """Inspect / sync the Xiaomi Miloco home integration and run the bus bridge."""
    from .integrations import miloco as ml

    action = args.miloco_action

    if action == "config":
        cfg = ml.load_config(settings)
        base = input(f"Miloco 服务地址 base_url [{cfg.base_url}]: ").strip() or cfg.base_url
        key = input(f"API key (可留空) [{'•' * 6 if cfg.api_key else ''}]: ").strip() or cfg.api_key
        cfg.base_url = base
        cfg.api_key = key
        path = ml.save_config(settings, cfg)
        console.print(f"[green]✓[/green] 已保存 {path}")
        if not ml.is_native_supported() and not ml.running_in_docker():
            console.print(f"[yellow]{ml.WINDOWS_DOCKER_HINT}[/yellow]")
        return 0

    if action == "status":
        try:
            client = ml.MilocoClient(settings=settings)
        except ml.MilocoUnavailable as e:
            console.print(f"[red]{e}[/red]")
            return 1
        p = client.probe()
        console.print(f"地址 base_url：{p['base_url']}  token：{'已配置' if p['has_token'] else '未配置'}")
        console.print("连通性 /health：" + ("[green]在线[/green]" if p["health"] else "[red]未响应[/red]"))
        if not p["health"]:
            console.print("[yellow]提示：容器内 base_url 应指向服务名（如 http://miloco:1810），"
                          "可用环境变量 MILOCO_BASE_URL 覆盖。[/yellow]")
            return 1
        if p["authed"] is False:
            console.print("[red]鉴权失败（401）[/red]：Miloco 的 server.token 未提供给 SSR。")
            console.print("[yellow]从 Miloco 读取 token： docker compose exec miloco cat /root/.miloco/config.json"
                          "  →  server.token，然后设 MILOCO_API_KEY，或让 MILOCO_CONFIG_FILE 指向该文件自动读取。[/yellow]")
            return 1
        console.print("鉴权：[green]通过[/green]")
        console.print(f"账号绑定：{client.bind_status()}")
        return 0

    if action == "sync":
        snap = ml.sync_snapshot(settings)
        if snap.get("error"):
            console.print(f"[red]{snap['error']}[/red]")
            return 1
        keys = ("homes", "devices", "cameras", "members", "automations", "tasks", "activities")
        counts = {k: len(snap.get(k) or []) for k in keys}
        counts["home_profile"] = bool(snap.get("home_profile"))
        console.print(f"[green]✓[/green] 已同步快照 → {ml.snapshot_path(settings)}")
        console.print(counts)
        return 0

    if action in ("devices", "family", "activities", "automations"):
        try:
            client = ml.MilocoClient(settings=settings)
        except ml.MilocoUnavailable as e:
            console.print(f"[red]{e}[/red]")
            return 1
        data = {
            "devices": client.devices,
            "family": client.members,
            "activities": client.activities,
            "automations": client.automations,
        }[action]()
        import json as _json
        console.print(_json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    if action == "bridge":
        bridge = ml.start_bridge_via_busclient(settings)
        if bridge is None:
            console.print("[red]Miloco 桥接未启动（未启用 / 平台不支持 / 总线不可达）。[/red]")
            return 1
        console.print("[green]Miloco 活动 → 总线 桥接已启动。Ctrl-C 退出。[/green]")
        import time as _time
        try:
            while True:
                _time.sleep(1)
        except KeyboardInterrupt:
            bridge.stop()
        return 0

    return 0


def cmd_acp(settings: Settings) -> int:
    from .integrations.acp import run_acp

    run_acp(settings)
    return 0


def cmd_rc(args, settings: Settings, console: Console) -> int:
    console.print(
        "[red]rc(dispatch) is deprecated, the new agent bus protocol will be "
        "implemented in next version.[/red]"
    )
    return 1


def is_actual_api_key(value: str) -> bool:
    """Detect if value is an actual API key rather than an environment variable name."""
    import re
    if not value:
        return False
    # If it starts with common API key prefixes, it's definitely an API key
    if value.startswith(("sk-", "AIza")):
        return True
    # If it contains lowercase letters and is longer than 20 characters
    if any(c.islower() for c in value) and len(value) > 20:
        return True
    # Env var names are typically uppercase alphanumeric plus underscores.
    # If it has characters that are not allowed in environment variables (like dots, hyphens, slashes, spaces)
    if not re.match(r"^[a-zA-Z0-9_]+$", value):
        return True
    return False


def cmd_models(args, settings: Settings, console: Console) -> int:
    from .models import ModelsConfig, ModelEntry

    cfg = ModelsConfig(settings)
    action = args.models_action
    if action in ("config", "configure"):
        while True:
            console.print("\n[bold cyan]=== SSR Models Configuration ===[/bold cyan]")
            from rich.table import Table
            table = Table(title="Configured Models")
            table.add_column("ID", style="cyan")
            table.add_column("Provider", style="green")
            table.add_column("Model Name", style="magenta")
            table.add_column("API Key Env", style="yellow")
            table.add_column("Direct Key", style="cyan")
            table.add_column("Base URL", style="blue")
            table.add_column("Type", style="bold red")

            for m in cfg.list_models():
                is_primary = "Primary" if m.id == cfg.primary else "Fallback"
                key = getattr(m, "api_key", None)
                masked_key = f"{key[:4]}...{key[-4:]}" if key and len(key) > 8 else ("****" if key else "-")
                table.add_row(
                    m.id,
                    m.provider,
                    m.model,
                    m.api_key_env,
                    masked_key,
                    m.base_url or "-",
                    is_primary
                )
            console.print(table)

            console.print("1. Add/Edit a model configuration")
            console.print("2. Set the primary model")
            console.print("3. Delete a model configuration")
            console.print("4. Save and Exit")

            try:
                choice = input("Select an option (1-4): ").strip()
            except (KeyboardInterrupt, EOFError):
                console.print("\n[yellow]Exit without saving changes.[/yellow]")
                break

            if choice == "1":
                try:
                    model_id = input("Enter unique model ID: ").strip()
                    if not model_id:
                        console.print("[red]ID cannot be empty.[/red]")
                        continue
                    provider = input("Enter provider (gemini, anthropic, openai): ").strip().lower()
                    if provider not in ("gemini", "anthropic", "openai"):
                        console.print("[red]Invalid provider. Must be gemini, anthropic, or openai.[/red]")
                        continue
                    model_name = input("Enter model name (e.g. gemini-1.5-flash, gpt-4o): ").strip()
                    if not model_name:
                        console.print("[red]Model name cannot be empty.[/red]")
                        continue
                    api_key_env = input("Enter API key environment variable name (e.g. GEMINI_API_KEY): ").strip()
                    if not api_key_env:
                        console.print("[red]API key environment variable name cannot be empty.[/red]")
                        continue

                    is_direct_key = False
                    api_key = None
                    if is_actual_api_key(api_key_env):
                        api_key = api_key_env
                        default_envs = {
                            "gemini": "GEMINI_API_KEY",
                            "anthropic": "ANTHROPIC_API_KEY",
                            "openai": "OPENAI_API_KEY"
                        }
                        env_name = default_envs.get(provider, "API_KEY")
                        console.print(f"[yellow]Detected that the input looks like an actual API key. Saving as direct API key and setting API key environment variable name to '{env_name}'.[/yellow]")
                        api_key_env = env_name
                        is_direct_key = True

                    if not is_direct_key:
                        api_key_input = input("Enter API key directly (optional, press Enter to use environment variable): ").strip()
                        api_key = api_key_input if api_key_input else None

                    base_url = input("Enter base URL (optional, press Enter to skip): ").strip()
                    base_url = base_url if base_url else None

                    entry = ModelEntry(
                        id=model_id,
                        provider=provider,
                        model=model_name,
                        api_key_env=api_key_env,
                        api_key=api_key,
                        base_url=base_url
                    )
                    cfg.add_model(entry)
                    console.print(f"[green]Added/Updated model {model_id} successfully.[/green]")
                except (KeyboardInterrupt, EOFError):
                    console.print("\n[yellow]Operation cancelled.[/yellow]")
            elif choice == "2":
                try:
                    model_id = input("Enter the ID of the model to set as primary: ").strip()
                    if cfg.switch_primary(model_id):
                        console.print(f"[green]Model {model_id} is now the primary model.[/green]")
                    else:
                        console.print(f"[red]Model {model_id} not found.[/red]")
                except (KeyboardInterrupt, EOFError):
                    console.print("\n[yellow]Operation cancelled.[/yellow]")
            elif choice == "3":
                try:
                    model_id = input("Enter the ID of the model to delete: ").strip()
                    if any(m.id == model_id for m in cfg.list_models()):
                        cfg.remove_model(model_id)
                        console.print(f"[green]Model {model_id} deleted successfully.[/green]")
                    else:
                        console.print(f"[red]Model {model_id} not found.[/red]")
                except (KeyboardInterrupt, EOFError):
                    console.print("\n[yellow]Operation cancelled.[/yellow]")
            elif choice == "4":
                cfg.save()
                console.print(f"[green]Configuration saved to {cfg.path}[/green]")
                break
            else:
                console.print("[red]Invalid choice. Please enter 1-4.[/red]")
    return 0


_EMBEDDED_BUS_SERVER = None  # keep a reference so the server thread isn't GC'd


def ensure_bus_server(settings: Settings, console: Console | None = None) -> None:
    """Start this main process's embedded, non-blocking bus server.

    Best-effort and idempotent. Honours ``settings.bus_serve`` (on by default).
    If the port is already bound — another ``ssr`` process owns the server — we
    just reuse it. Either way ``settings.bus_url`` is pointed at the server so
    the agent bridges its in-process bus to it (with api-key auth when set).
    """
    global _EMBEDDED_BUS_SERVER
    if not getattr(settings, "bus_serve", False):
        return
    if settings.bus_url:  # an explicit remote bus was configured; defer to it
        return
    if _EMBEDDED_BUS_SERVER is not None:
        return
    host, port = settings.bus_host, settings.bus_port
    url = f"ws://{host}:{port}"
    from .bus.server import serve_in_thread

    try:
        _EMBEDDED_BUS_SERVER, _ = serve_in_thread(host, port, api_key=settings.bus_api_key)
        if console:
            note = " (api-key required)" if settings.bus_api_key else ""
            console.print(f"[dim]bus server listening on {url}{note}[/dim]")
    except OSError:
        # Port already in use → an existing ssr bus server; bridge to it instead.
        if console:
            console.print(f"[dim]bus already running at {url}; bridging to it[/dim]")
    except Exception as e:  # never let bus setup break startup
        if console:
            console.print(f"[yellow]bus server could not start: {e}[/yellow]")
        return
    settings.bus_url = url


def cmd_srdb(args, settings: Settings, console: Console) -> int:
    """Connect to a running agent's srdb debug server over its tcp:// link."""
    import json

    from .srdb import SrdbClient, SrdbError

    action = args.srdb_action
    try:
        client = SrdbClient(args.url).connect()
    except Exception as e:
        console.print(f"[red]Could not connect to srdb: {e}[/red]")
        return 1
    try:
        if action == "agents":
            for a in client.agents():
                console.print(
                    f"[cyan]{a['agent_id']}[/cyan] "
                    f"channel={a.get('active_channel')} session={a.get('session_id')} "
                    f"busy={a.get('busy')} model={a.get('model_primary')} "
                    f"handlers={a.get('bus_handlers')} mcp={a.get('mcp_tools')}"
                )
            return 0
        if action == "call":
            params = {}
            if args.params:
                try:
                    params = json.loads(args.params)
                except json.JSONDecodeError:
                    console.print("[red]params must be a JSON object[/red]")
                    return 1
            # Default the agent target to the link's ?agent= when not specified.
            if client.agent_id and isinstance(params, dict) and "agent" not in params:
                params["agent"] = client.agent_id
            result = client.call(args.method, params)
            console.print_json(json.dumps(result, ensure_ascii=False))
            return 0
        if action == "eval":
            out = client.eval(args.code)
            if out.get("stdout"):
                console.print(out["stdout"], end="")
            if out.get("result") is not None:
                console.print(f"[green]{out['result']}[/green]")
            if out.get("error"):
                console.print(f"[red]{out['error']}[/red]")
            return 0
        if action == "send":
            client.channel_send(args.channel, args.target, args.text)
            console.print(f"[green]Sent[/green] to {args.channel}:{args.target}")
            return 0
        if action == "watch":
            from rich.markup import escape

            try:
                here = [a["agent_id"] for a in client.agents()]
                console.print(f"[dim]agents in this process: {', '.join(here) or '(none)'}[/dim]")
            except SrdbError:
                pass
            tgt = args.agent or client.agent_id or "(first)"
            console.print(
                f"[dim]watching [bold]{tgt}[/bold]; live events appear when the agent "
                f"is active (send it a message). Ctrl-C to stop.[/dim]"
            )
            try:
                for frame in client.stream(args.agent):
                    e = frame.get("event") or {}
                    extra = {k: v for k, v in e.items() if k not in ("type", "agent")}
                    detail = " ".join(f"{k}={str(v)[:160]}" for k, v in extra.items())
                    console.print(
                        f"[dim]{escape(frame.get('agent_id',''))}[/dim] "
                        f"[cyan]{escape(str(e.get('type')))}[/cyan]"
                        f"([magenta]{escape(str(e.get('agent')))}[/magenta]) {escape(detail)}"
                    )
            except KeyboardInterrupt:
                pass
            return 0
    except SrdbError as e:
        console.print(f"[red]srdb error {e.code}: {e.message}[/red]")
        return 1
    finally:
        client.close()
    return 0


def cmd_bus(args, settings: Settings, console: Console) -> int:
    """Run / interact with the SSR event bus."""
    action = args.bus_action

    api_key = getattr(args, "api_key", None) or settings.bus_api_key

    if action == "serve":
        from .bus.server import run_server as run_bus_server

        note = " [dim](api-key required)[/dim]" if api_key else ""
        console.print(f"[cyan]Starting SSR bus server on ws://{args.host}:{args.port}[/cyan]{note}")
        try:
            run_bus_server(host=args.host, port=args.port, api_key=api_key)
        except Exception as e:
            console.print(f"[red]Bus server error: {e}[/red]")
            return 1
        return 0

    url = getattr(args, "url", None) or settings.bus_url or "ws://127.0.0.1:8765"
    from .bus import BusClient

    if action == "send":
        import json

        raw = args.payload
        if not raw:
            payload = {}
        else:
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                # Not valid JSON: either a plain string, or the shell mangled the
                # quotes (common on Windows PowerShell, which strips the inner
                # double quotes of '{"k":"v"}'). Degrade gracefully by sending
                # the raw text as a {"text": ...} payload instead of erroring.
                console.print(
                    "[yellow]Payload is not valid JSON; sending it as "
                    '{"text": ...}.[/yellow]\n'
                    "[dim]Tip (PowerShell): wrap JSON in single quotes and escape "
                    'inner quotes, e.g. \'{\\"msg\\": \\"hi\\"}\', or use the '
                    "stop-parsing token: ssr bus send topic --% '{\"msg\":\"hi\"}'[/dim]"
                )
                payload = {"text": raw}
        if not isinstance(payload, dict):
            payload = {"value": payload}
        client = BusClient(url, source="ssr-cli", api_key=api_key)
        try:
            client.connect()
            event = client.publish(args.topic, payload)
            console.print(f"[green]Published[/green] {event.get('id', '')} on '{args.topic}'.")
        except Exception as e:
            console.print(f"[red]Could not send: {e}[/red]")
            if isinstance(e, OSError):
                console.print(
                    f"[dim]Is a bus server running at {url}? "
                    "Start one with [bold]ssr bus serve[/bold].[/dim]"
                )
            return 1
        finally:
            client.close()
        return 0

    if action == "listen":
        client = BusClient(url, source="ssr-cli", api_key=api_key)
        seen = {"n": 0}
        import threading

        stop = threading.Event()

        def _on(ev):
            console.print(f"[cyan]●[/cyan] [bold]{ev.topic}[/bold] [dim]({ev.source})[/dim] {ev.payload}")
            seen["n"] += 1
            if args.count and seen["n"] >= args.count:
                stop.set()

        try:
            client.connect()
            client.subscribe(args.pattern, _on)
            console.print(f"[dim]Listening on '{args.pattern}' at {url} (Ctrl-C to stop)…[/dim]")
            stop.wait()
        except KeyboardInterrupt:
            pass
        except Exception as e:
            console.print(f"[red]Could not listen: {e}[/red]")
            return 1
        finally:
            client.close()
        return 0

    if action == "status":
        client = BusClient(url, source="ssr-cli", api_key=api_key)
        try:
            client.connect()
            info = client.ping()
            console.print(f"[green]Bus online[/green] at {url}: {info.get('peers', 0)} peer(s).")
            events = client.history("**", 10)
            if events:
                console.print("[dim]Recent events:[/dim]")
                for e in events:
                    console.print(f"  - {e.topic} ({e.source})")
        except Exception as e:
            console.print(f"[red]Bus unreachable at {url}: {e}[/red]")
            return 1
        finally:
            client.close()
        return 0

    console.print("[yellow]Usage: ssr bus <serve|send|listen|status>[/yellow]")
    return 1


def cmd_serve(args, settings: Settings, console: Console) -> int:
    from .models import ModelsConfig
    cfg = ModelsConfig(settings)
    primary = cfg.get_primary()

    import os
    has_api_key = getattr(primary, "api_key", None) or os.environ.get(primary.api_key_env)
    if not has_api_key:
        console.print(f"[red]Error: Primary model '{primary.id}' requires either a direct API key or the environment variable '{primary.api_key_env}', but neither is set.[/red]")
        console.print(f"Please configure a direct API key using 'ssr models config' or set the environment variable in ~/.ssr/.env.")
        return 1

    from .serve import run_server
    run_server(settings, host=args.host, port=args.port)
    return 0


def cmd_plugin(args, settings: Settings, console: Console) -> int:
    """List / enable / disable plugins (MCP servers, in-process agent tools, bus
    handlers). Enabled state is recorded in ``~/.ssr/plugins.json``."""
    from . import plugins

    action = getattr(args, "plugin_action", None)
    if action == "list":
        rows = plugins.list_plugins(settings)
        if not rows:
            console.print("[yellow]No plugins found.[/yellow] Run `ssr init` to install bundled ones.")
            return 0
        for p in rows:
            status = "[green]enabled[/green]" if p["enabled"] else "[dim]disabled[/dim]"
            extras = []
            if p["mcp_servers"]:
                extras.append(f"mcp={','.join(p['mcp_servers'])}")
            if p["agent_tools"]:
                extras.append(f"tools={len(p['agent_tools'])}")
            if p["handlers"]:
                extras.append(f"handlers={len(p['handlers'])}")
            tail = f"  [dim]({'; '.join(extras)})[/dim]" if extras else ""
            console.print(f"{status}  [bold]{p['name']}[/bold] {p['version']}{tail}")
            if p["description"]:
                console.print(f"    [dim]{p['description'][:120]}[/dim]")
        return 0
    if action in ("enable", "disable"):
        names = {p["name"] for p in plugins.list_plugins(settings)}
        if args.name not in names:
            console.print(f"[red]No such plugin '{args.name}'.[/red] See `ssr plugin list`.")
            return 1
        plugins.set_plugin_enabled(settings, args.name, action == "enable")
        console.print(f"[green]Plugin '{args.name}' {action}d.[/green] "
                      "Restart the agent for it to take effect.")
        return 0
    if action == "info":
        for p in plugins.list_plugins(settings):
            if p["name"] == args.name:
                import json as _json
                console.print(_json.dumps(p, ensure_ascii=False, indent=2))
                return 0
        console.print(f"[red]No such plugin '{args.name}'.[/red]")
        return 1
    console.print("[red]unknown plugin action[/red]")
    return 2


class WindowsStdinReader:
    def __init__(self):
        self.buffer = []

    def poll_line(self) -> str | None:
        """Polls for a line of input. Returns the line (without newline) if complete, else None."""
        import msvcrt
        import sys
        while msvcrt.kbhit():
            ch = msvcrt.getwch()
            if ch in ('\x00', '\xe0'):
                # Read the next character which is the actual code of the special key
                if msvcrt.kbhit():
                    msvcrt.getwch()
                continue
            if ch == '\r' or ch == '\n':
                line = "".join(self.buffer)
                self.buffer = []
                print()  # print a newline to echo the enter key
                return line
            elif ch == '\b':
                if self.buffer:
                    self.buffer.pop()
                    sys.stdout.write('\b \b')
                    sys.stdout.flush()
            elif ch == '\x03':  # Ctrl+C
                raise KeyboardInterrupt
            elif ch == '\x04':  # Ctrl+D
                raise EOFError
            elif ord(ch) >= 32:
                self.buffer.append(ch)
                sys.stdout.write(ch)
                sys.stdout.flush()
        return None


def _run_turn_with_controls(agent, line: str, console: Console) -> str:
    """Run a main agent turn while accepting ``/stop`` and ``/btw`` concurrently.

    The turn runs on a worker thread; the main thread polls stdin (non-blocking
    on POSIX) so the user can interrupt the task (``/stop``) or ask a side
    question that the agent answers in parallel (``/btw <question>``) without
    racing the main turn's state.
    """
    import select
    import sys
    import threading

    holder: dict = {}

    def worker() -> None:
        try:
            holder["reply"] = agent.run(line)
        except Exception as e:  # pragma: no cover - defensive
            holder["reply"] = f"[agent error] {e}"

    t = threading.Thread(target=worker, daemon=True)
    t.start()

    is_win_tty = (sys.platform == "win32" and sys.stdin is not None and sys.stdin.isatty())
    can_poll = hasattr(select, "select") and sys.stdin is not None and sys.stdin.isatty()

    agent._is_polling_stdin = can_poll or is_win_tty

    win_reader = None
    if is_win_tty:
        win_reader = WindowsStdinReader()

    try:
        while t.is_alive():
            ctrl = None
            if win_reader:
                ctrl = win_reader.poll_line()
                if ctrl is None:
                    t.join(timeout=0.05)
                    continue
            elif can_poll:
                try:
                    ready, _, _ = select.select([sys.stdin], [], [], 0.2)
                except Exception:
                    can_poll = False
                    ready = []
                if ready:
                    ctrl = sys.stdin.readline().strip()
            else:
                t.join(timeout=0.2)
                continue

            if not ctrl:
                continue

            from .approval import get_active_approval, ApprovalDecision
            approval = get_active_approval()

            if approval:
                choice = ctrl.strip()
                if choice.startswith("/"):
                    cmd_parts = choice.split()
                    cmd_lower = cmd_parts[0].lower()
                    if cmd_lower in ("/approve", "/ok", "/yes"):
                        approval.decision = ApprovalDecision.ALLOW_ONCE
                        approval.event.set()
                        console.print("[green]Command approved (once).[/green]")
                    elif cmd_lower in ("/alwaysallow", "/always"):
                        approval.decision = ApprovalDecision.ALWAYS_ALLOW
                        approval.event.set()
                        console.print("[green]Command pattern always allowed.[/green]")
                    elif cmd_lower == "/disallow" or cmd_lower.startswith("/disallow"):
                        reason = " ".join(cmd_parts[1:]) if len(cmd_parts) > 1 else "Denied by user"
                        approval.decision = ApprovalDecision.DENY
                        approval.reason = reason
                        approval.event.set()
                        console.print(f"[red]Command disallowed: {reason}[/red]")
                    elif cmd_lower in ("/stop", "/cancel"):
                        agent.request_stop()
                        approval.decision = ApprovalDecision.DENY
                        approval.reason = "Stop requested"
                        approval.event.set()
                        console.print("[yellow]⏹ stop requested — finishing the current step…[/yellow]")
                    else:
                        from .slash import handle as handle_slash
                        if not handle_slash(choice, agent, agent.settings, console):
                            agent.request_stop()
                            approval.decision = ApprovalDecision.DENY
                            approval.event.set()
                            console.print("[dim]bye[/dim]")
                            import os
                            os._exit(0)
                else:
                    if choice == "1":
                        approval.decision = ApprovalDecision.ALLOW_ONCE
                        approval.event.set()
                        console.print("[green]Command approved (once).[/green]")
                    elif choice == "2":
                        approval.decision = ApprovalDecision.ALWAYS_ALLOW
                        approval.event.set()
                        console.print("[green]Command pattern always allowed.[/green]")
                    elif choice.startswith("3"):
                        reason = choice[1:].strip()
                        if not reason:
                            try:
                                reason = input("Reason / what to do instead (optional): ").strip()
                            except (KeyboardInterrupt, EOFError):
                                reason = ""
                        approval.decision = ApprovalDecision.DENY
                        approval.reason = reason or "Denied by user"
                        approval.event.set()
                        console.print(f"[red]Command disallowed: {approval.reason}[/red]")
                    else:
                        console.print("[yellow]Invalid choice. Please enter 1, 2, or 3, or type a slash command (e.g. /approve, /disallow).[/yellow]")
            else:
                low = ctrl.lower()
                if low in ("/stop", "/cancel"):
                    if agent.request_stop():
                        console.print("[yellow]⏹ stop requested — finishing the current step…[/yellow]")
                    else:
                        console.print("[dim]Nothing is running.[/dim]")
                elif low == "/btw" or low.startswith("/btw "):
                    question = ctrl[4:].strip()
                    if not question:
                        console.print("[yellow]Usage: /btw <question>[/yellow]")
                        continue

                    def side(q: str = question) -> None:
                        ans = agent.answer_side_question(q)
                        console.print(f"\n[bold cyan]btw ▸[/bold cyan] {ans}\n")

                    threading.Thread(target=side, daemon=True).start()
                    console.print("[dim cyan]↳ answering your side question…[/dim cyan]")
                elif ctrl.startswith("/"):
                    from .slash import handle as handle_slash
                    if not handle_slash(ctrl, agent, agent.settings, console):
                        agent.request_stop()
                        console.print("[dim]bye[/dim]")
                        import os
                        os._exit(0)
                else:
                    console.print(
                        "[dim](busy — use /stop to interrupt or /btw <question> to ask alongside)[/dim]"
                    )
    finally:
        agent._is_polling_stdin = False
    t.join()
    return holder.get("reply", "")


def repl(settings: Settings, console: Console, turbo_mode: bool = False) -> int:
    from .agent.core import SSRAgent
    from .slash import handle as handle_slash

    render_banner(console)

    missing = missing_required(settings)
    if missing:
        console.print(f"[yellow]⚠ Missing config in {settings.env_file}: {', '.join(missing)}[/yellow]")
    console.print(
        f"[dim]home={settings.home}  project={settings.project_dir}  model={settings.default_model}[/dim]"
    )
    console.print("[dim]Type /help for commands, /quit to exit.[/dim]\n")

    agent = SSRAgent(settings, on_event=make_event_renderer(console))
    if turbo_mode:
        agent.toolkit.permission_manager.turbo_mode = True

    try:
        from prompt_toolkit import PromptSession
        from prompt_toolkit.history import FileHistory

        session = PromptSession(history=FileHistory(str(settings.home / "history")))
        prompt_fn = lambda: session.prompt("ssr ❯ ")  # noqa: E731
    except Exception:
        prompt_fn = lambda: input("ssr ❯ ")  # noqa: E731

    while True:
        try:
            line = prompt_fn().strip()
        except (EOFError, KeyboardInterrupt):
            console.print("\n[dim]bye[/dim]")
            return 0
        if not line:
            continue
        if line.startswith("/"):
            if not handle_slash(line, agent, settings, console):
                console.print("[dim]bye[/dim]")
                return 0
            continue
        if "GEMINI_API_KEY" in missing_required(settings):
            console.print("[red]GEMINI_API_KEY not set — edit ~/.ssr/.env[/red]")
            continue
        console.print(
            "[dim magenta]thinking…[/dim magenta] "
            "[dim](type /stop to interrupt, or /btw <question> to ask alongside)[/dim]"
        )
        reply = _run_turn_with_controls(agent, line, console)
        console.print(f"\n[bold green]ssr ▸[/bold green] {reply}\n")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ssr", description="SSR Agent — CLI coding agent (Google ADK)")
    p.add_argument("--version", action="store_true", help="print version and exit")
    p.add_argument("--experimental-acp", action="store_true", help="run as an ACP server over stdio")
    p.add_argument("--turbo-mode", action="store_true", help="bypass command approval permissions")
    p.add_argument("-C", "--cwd", help="project working directory")

    sub = p.add_subparsers(dest="command")

    sub.add_parser("init", help="initialise ~/.ssr (env, mcp.json, built-in skills)")

    ask = sub.add_parser("ask", help="one-shot prompt")
    ask.add_argument("prompt")
    ask.add_argument("--cwd", help="project directory")
    ask.add_argument("--keep-alive", type=float, default=0.0, metavar="SECONDS",
                     help="after the turn, stay alive so async bus handlers can fire "
                          "(e.g. the openarm suspend->complete->wake loop); exit after "
                          "this many seconds with no bus activity. 0 = exit immediately.")

    login = sub.add_parser("login", help="pair this agent with a persist-vault cloud account (cloud bus + Hosted Tools)")
    login.add_argument("url", nargs="?", help="persist-vault site URL, e.g. https://vault.example.com")
    login.add_argument("--device", help="device label shown on the approval page")

    idx = sub.add_parser("index", help="(re)build the model2vec context index")
    idx.add_argument("category", nargs="?", help="tools|configurations|skills|memory")

    task = sub.add_parser("task", help="manage pm2 background agent tasks")
    tsub = task.add_subparsers(dest="task_action", required=True)
    tc = tsub.add_parser("create")
    tc.add_argument("name")
    tc.add_argument("prompt")
    tc.add_argument("--cwd")
    tc.add_argument("--cron", help="cron schedule, e.g. '*/30 * * * *'")
    tsub.add_parser("list")
    td = tsub.add_parser("delete")
    td.add_argument("name")

    tr = sub.add_parser("task-run", help="run a stored task once (used by pm2)")
    tr.add_argument("--task", required=True)

    fei = sub.add_parser("feishu", help="configure / serve the Feishu (Lark) bot")
    fsub = fei.add_subparsers(dest="feishu_action", required=True)
    fsub.add_parser("configure")
    fsub.add_parser("serve", help="run the bot over a WebSocket long connection")

    chan = sub.add_parser("channel", help="configure / run messaging channels (Feishu, WeChat, XiaoAI)")
    chsub = chan.add_subparsers(dest="channel_action", required=True)
    chcfg = chsub.add_parser("config", aliases=["configure"], help="configure a channel")
    chcfg.add_argument("channel_name", choices=["feishu", "wechat", "xiaomi"])
    chon = chsub.add_parser("on", aliases=["serve"], help="start listening on channel(s)")
    chon.add_argument("channel_name", choices=["feishu", "wechat", "xiaomi", "all"], nargs="?", default="all")
    chlogin = chsub.add_parser("login", help="interactively complete login (e.g. XiaoAI safety verification) and cache the token")
    chlogin.add_argument("channel_name", choices=["xiaomi"])
    chlogin.add_argument("--pass-token", dest="pass_token",
                         help="bypass password+verification: passToken cookie from a logged-in browser (i.mi.com)")
    chlogin.add_argument("--user-id", dest="user_id",
                         help="userId cookie from the same browser (required with --pass-token)")
    chlogin.add_argument("--browser", action="store_true",
                         help="open a real Chrome to log in, then auto-harvest the token via DevTools (headed env)")
    chlogin.add_argument("--timeout", type=float, default=300.0,
                         help="seconds to wait for browser login (with --browser)")
    chsub.add_parser("list", help="list registered channels")
    chsub.add_parser("status", help="show channels configuration status")

    # rc / remote dispatch was removed; keep the command so it prints a clear
    # deprecation notice instead of an "unknown command" error.
    rc = sub.add_parser("rc", help="(deprecated) remote dispatch — removed")
    rc.add_argument("rc_args", nargs="*", help=argparse.SUPPRESS)

    models = sub.add_parser("models", help="manage LLM models configuration")
    models_sub = models.add_subparsers(dest="models_action", required=True)
    models_sub.add_parser("config", aliases=["configure"], help="interactively configure models")

    serve = sub.add_parser("serve", help="start an OpenAI-compatible HTTP API server")
    serve.add_argument("--host", default="127.0.0.1", help="host to bind the server to")
    serve.add_argument("--port", type=int, default=8000, help="port to bind the server to")

    plugin = sub.add_parser("plugin", help="list / enable / disable plugins (MCP servers, agent tools, bus handlers)")
    plsub = plugin.add_subparsers(dest="plugin_action", required=True)
    plsub.add_parser("list", help="list discoverable plugins and their status")
    plen = plsub.add_parser("enable", help="enable a plugin")
    plen.add_argument("name")
    pldis = plsub.add_parser("disable", help="disable a plugin")
    pldis.add_argument("name")
    plinfo = plsub.add_parser("info", help="show a plugin's manifest details")
    plinfo.add_argument("name")

    bus = sub.add_parser("bus", help="run / talk to the async event bus (JSON-RPC over WebSocket)")
    bsub = bus.add_subparsers(dest="bus_action", required=True)
    bserve = bsub.add_parser("serve", help="run a remote bus server")
    bserve.add_argument("--host", default="127.0.0.1", help="host to bind")
    bserve.add_argument("--port", type=int, default=8765, help="port to bind")
    bserve.add_argument("--api-key", dest="api_key", help="require this api key (default: $SSR_BUS_API_KEY)")
    bsend = bsub.add_parser("send", help="publish an event to a bus server")
    bsend.add_argument("topic")
    bsend.add_argument("payload", nargs="?", default="", help="JSON object payload")
    bsend.add_argument("--url", help="bus server URL (default: $SSR_BUS_URL or ws://127.0.0.1:8765)")
    bsend.add_argument("--api-key", dest="api_key", help="bus api key (default: $SSR_BUS_API_KEY)")
    blisten = bsub.add_parser("listen", help="subscribe and print matching events")
    blisten.add_argument("pattern", nargs="?", default="**", help="topic pattern, e.g. 'task.*'")
    blisten.add_argument("--url", help="bus server URL")
    blisten.add_argument("--api-key", dest="api_key", help="bus api key (default: $SSR_BUS_API_KEY)")
    blisten.add_argument("--count", type=int, default=0, help="exit after N events (0 = forever)")
    bstatus = bsub.add_parser("status", help="ping a bus server and show recent events")
    bstatus.add_argument("--url", help="bus server URL")
    bstatus.add_argument("--api-key", dest="api_key", help="bus api key (default: $SSR_BUS_API_KEY)")

    gw = sub.add_parser("gateway", help="install a channel-bound SSR instance as a system service")
    gwsub = gw.add_subparsers(dest="gateway_action", required=True)
    gwi = gwsub.add_parser("install", help="install (and start) a gateway as a system service")
    gwi.add_argument("name")
    gwi.add_argument("--channel", required=True, choices=["feishu", "wechat", "xiaomi", "all"],
                     help="channel this gateway serves")
    gwi.add_argument("--cwd", help="starting working directory for the agent")
    gwi.add_argument("--no-start", action="store_true", help="install the service but do not start it")
    gwu = gwsub.add_parser("uninstall", help="stop and remove a gateway service")
    gwu.add_argument("name")
    gwst = gwsub.add_parser("start", help="start an installed gateway service")
    gwst.add_argument("name")
    gwsp = gwsub.add_parser("stop", help="stop a running gateway service")
    gwsp.add_argument("name")
    gwr = gwsub.add_parser("restart", help="restart a gateway service")
    gwr.add_argument("name")
    gwstat = gwsub.add_parser("status", help="show gateway service status")
    gwstat.add_argument("name", nargs="?")
    gwstats = gwsub.add_parser("stats", help="show live memory / resource usage of a gateway")
    gwstats.add_argument("name", nargs="?")
    gwstats.add_argument("--watch", action="store_true", help="refresh continuously until Ctrl-C")
    gwstats.add_argument("--interval", type=float, default=2.0, help="watch refresh interval in seconds")
    gwstats.add_argument("--cpu", action="store_true", help="also sample CPU%% (needs psutil)")
    gwsub.add_parser("list", help="list configured gateways")
    gwrun = gwsub.add_parser("run", help="run a gateway in the foreground (used by the system service)")
    gwrun.add_argument("name")

    # miloco — Xiaomi Mi Home integration (replaces the legacy miot plugin)
    mlc = sub.add_parser("miloco", help="Xiaomi Miloco home integration: status / sync / bridge")
    mlcsub = mlc.add_subparsers(dest="miloco_action", required=True)
    mlcsub.add_parser("config", help="set the Miloco service base_url / API key")
    mlcsub.add_parser("status", help="check whether Miloco is reachable and the Mi account is bound")
    mlcsub.add_parser("sync", help="refresh the cached home snapshot (devices/family/events/automations)")
    mlcsub.add_parser("devices", help="list Mi Home devices")
    mlcsub.add_parser("family", help="list recognised family members / persons")
    mlcsub.add_parser("activities", help="list recent home events/activities")
    mlcsub.add_parser("automations", help="list automation rules")
    mlcsub.add_parser("bridge", help="run the activity → bus bridge in the foreground")

    # srdb — connect to a running agent's debug server
    srdb = sub.add_parser("srdb", help="debug a running SSR agent via its tcp:// srdb link")
    srdbsub = srdb.add_subparsers(dest="srdb_action", required=True)
    srdb_ag = srdbsub.add_parser("agents", help="list agents on the srdb link")
    srdb_ag.add_argument("url", help="tcp://host:port?key=… link printed by the agent")
    srdb_call = srdbsub.add_parser("call", help="call an srdb method with JSON params")
    srdb_call.add_argument("url")
    srdb_call.add_argument("method", help="e.g. srdb.sessions, srdb.bus, srdb.channels")
    srdb_call.add_argument("params", nargs="?", default="", help="JSON params object")
    srdb_eval = srdbsub.add_parser("eval", help="run Python in the agent's runtime")
    srdb_eval.add_argument("url")
    srdb_eval.add_argument("code", help="Python expression or statements")
    srdb_send = srdbsub.add_parser("send", help="send a message straight to a channel")
    srdb_send.add_argument("url")
    srdb_send.add_argument("channel", help="feishu | wechat | xiaomi")
    srdb_send.add_argument("target", help="chat_id / user id / device id")
    srdb_send.add_argument("text")
    srdb_watch = srdbsub.add_parser("watch", help="stream a running agent's live activity (Ctrl-C to stop)")
    srdb_watch.add_argument("url")
    srdb_watch.add_argument("agent", nargs="?",
                            help="agent id, or 'all'; default: the link's agent")

    return p


def _make_output_encoding_safe() -> None:
    """Stop Unicode output from crashing on a legacy code page (e.g. Windows GBK).

    When stdout is a GBK console or a redirected pipe/file, printing characters
    like ``✓`` raises ``UnicodeEncodeError`` and aborts the command (seen when
    pm2 captures ``ssr gateway install`` output). Replacing un-encodable chars
    keeps the command working instead of crashing.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and getattr(stream, "encoding", "") and \
                    stream.encoding.lower() not in ("utf-8", "utf8"):
                stream.reconfigure(errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    _make_output_encoding_safe()
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    args = parser.parse_args(argv)
    console = Console()

    if args.version:
        console.print(f"ssr-agent {__version__}")
        return 0

    settings = load_settings(args.cwd)

    if args.experimental_acp:
        # ACP speaks pure JSON-RPC 2.0 on stdout — keep stdout clean and route
        # all setup/diagnostic output to stderr so the protocol isn't corrupted.
        err_console = Console(stderr=True)
        _first_run_setup(settings, err_console)
        ensure_bus_server(settings, err_console)
        return cmd_acp(settings)

    _first_run_setup(settings, console)
    # The main process hosts a non-blocking bus server so external scripts and
    # other agents can talk to this agent's bus. Skip it for commands that are
    # not running an agent (or are the bus server themselves).
    if args.command not in ("init", "index", "bus", "task", "models", "srdb", "login"):
        ensure_bus_server(settings, console)
    if args.command == "init":
        return cmd_init(args, settings, console)
    if args.command == "login":
        return cmd_login(args, settings, console)
    if args.command == "ask":
        return cmd_ask(args, settings, console)
    if args.command == "index":
        return cmd_index(args, settings, console)
    if args.command == "task":
        return cmd_task(args, settings, console)
    if args.command == "task-run":
        return cmd_task_run(args, settings, console)
    if args.command == "feishu":
        return cmd_feishu(args, settings, console)
    if args.command == "channel":
        return cmd_channel(args, settings, console)
    if args.command == "rc":
        return cmd_rc(args, settings, console)
    if args.command == "models":
        return cmd_models(args, settings, console)
    if args.command == "serve":
        return cmd_serve(args, settings, console)
    if args.command == "plugin":
        return cmd_plugin(args, settings, console)
    if args.command == "bus":
        return cmd_bus(args, settings, console)
    if args.command == "srdb":
        return cmd_srdb(args, settings, console)
    if args.command == "gateway":
        return cmd_gateway(args, settings, console)
    if args.command == "miloco":
        return cmd_miloco(args, settings, console)

    return repl(settings, console, turbo_mode=bool(getattr(args, "turbo_mode", False)))


if __name__ == "__main__":
    raise SystemExit(main())
