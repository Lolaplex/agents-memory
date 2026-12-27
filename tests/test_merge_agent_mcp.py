"""merge_agent_mcp registers the package in every installed agent app."""
import json
from pathlib import Path
from unittest import mock

from agents_memory.store import merge_agent_mcp


def test_merge_agent_mcp_registers_in_cursor(tmp_path):
    (tmp_path / ".cursor").mkdir()
    with mock.patch.object(Path, "home", classmethod(lambda cls: tmp_path)):
        result = merge_agent_mcp()
        data = json.loads((tmp_path / ".cursor" / "mcp.json").read_text(encoding="utf-8"))
    assert "agents-memory" in data["mcpServers"]
    assert any(line.startswith("OK Cursor") for line in result.splitlines()), result
