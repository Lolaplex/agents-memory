"""The suite must never see the developer's real home folder."""
import os
import tempfile
from pathlib import Path

from agents_memory import store


def test_all_agent_configs_resolve_inside_the_throwaway_home():
    home = Path.home()
    assert Path(tempfile.gettempdir()) in home.parents
    assert Path(os.environ["AGENTS_HOST_DIR"]).parent == home
    for path in [*store.known_host_mcp_paths(), store.zed_config_dir()]:
        assert home in path.parents, path
