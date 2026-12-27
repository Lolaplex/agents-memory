"""Every test runs against a throwaway home.

The sync functions write into the MCP configs, rules and skills of all agents
found under the home folder. Without this a local test run rewrites the
developer's real Claude, Cursor, Zed and Gemini setup.
"""
import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path

_SRC = str(Path(__file__).resolve().parent.parent / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

# macOS reaches its temp folder through a symlink; code under test resolves it.
tempfile.tempdir = os.path.realpath(tempfile.gettempdir())
_HOME = tempfile.mkdtemp(prefix="agents-memory-home-")
atexit.register(shutil.rmtree, _HOME, ignore_errors=True)
for _key in [k for k in os.environ if k.startswith("AGENTS_") or k.startswith("XDG_")]:
    del os.environ[_key]
os.environ.update(
    HOME=_HOME,
    USERPROFILE=_HOME,
    APPDATA=os.path.join(_HOME, "AppData", "Roaming"),
    LOCALAPPDATA=os.path.join(_HOME, "AppData", "Local"),
    AGENTS_HOST_DIR=os.path.join(_HOME, ".agents"),
)
