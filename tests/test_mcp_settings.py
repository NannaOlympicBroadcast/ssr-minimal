"""MCP server config loading: mcp.json merged with SDK-supplied servers."""

import json

from ssr.agent.core import _load_mcp_specs
from ssr.config import Settings
from ssr.integrations.mcp_client import MCPManager


def _settings(tmp_path):
    s = Settings(home=tmp_path / "home", project_dir=tmp_path / "project")
    s.ensure_dirs()
    return s


def test_mcp_manager_from_settings_merges_sdk_servers(tmp_path):
    settings = _settings(tmp_path)
    settings.mcp_config.write_text(json.dumps({
        "mcpServers": {
            "main-server": {"command": "echo", "args": ["hello"]},
            "shared": {"command": "from-json"},
        }
    }), encoding="utf-8")
    settings.mcp_servers = {
        "sdk-server": {"command": "python", "args": ["srv.py"]},
        "shared": {"command": "from-sdk"},
        "sdk-sse": {"url": "http://127.0.0.1:9/sse"},
    }

    manager = MCPManager.from_settings(settings)
    assert set(manager._servers) == {"main-server", "shared", "sdk-server", "sdk-sse"}
    # mcp.json wins on a name clash (user config is authoritative).
    assert manager._servers["shared"].command == "from-json"
    assert manager._servers["sdk-server"].args == ["srv.py"]

    specs = _load_mcp_specs(settings)
    names = {s["name"] for s in specs}
    assert {"mcp:main-server", "mcp:sdk-server", "mcp:sdk-sse", "mcp:shared"} <= names


def test_disabled_sdk_server_skipped(tmp_path):
    settings = _settings(tmp_path)
    settings.mcp_servers = {
        "on": {"command": "python"},
        "off": {"command": "python", "disabled": True},
    }
    manager = MCPManager.from_settings(settings)
    assert "on" in manager._servers and "off" not in manager._servers
