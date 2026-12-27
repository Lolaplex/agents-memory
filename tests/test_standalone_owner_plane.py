"""Without agents-workspace the owner's folder is used, never a second profile."""
from __future__ import annotations

import json

import pytest

from agents_memory import store


@pytest.fixture
def host(tmp_path, monkeypatch):
    for key in ("AGENTS_WORKSPACE", "AGENTS_WORKSPACE_ROOT", "AGENTS_USER",
                "AGENTS_USER_DIR", "AGENTS_MEMORY_DIR", "AGENTS_MEMORY_PATH"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("AGENTS_HOST_DIR", str(tmp_path))
    monkeypatch.setattr(store, "Workspace", None)
    return tmp_path


def _owner(host, uid="u_1"):
    (host / "agents.json").write_text(json.dumps({"owner_user": uid}))
    folder = host / "users" / uid
    (folder / "memory").mkdir(parents=True)
    (folder / "user.json").write_text("{}")
    (folder / "memory" / "USER.md").write_text("- Name: Ada\n")
    return folder


def test_owner_profile_is_used_and_no_second_one_is_created(host):
    folder = _owner(host)
    store.ensure_memory_layout()
    assert store.memory_store().user_md == folder / "memory" / "USER.md"
    assert not (host / "memory").exists()
    assert (folder / "memory" / "USER.md").read_text() == "- Name: Ada\n"


def test_host_without_user_folders_keeps_its_layout(host):
    assert store.memory_store().user_md == host / "memory" / "USER.md"


def test_owner_id_cannot_point_outside_the_users_folder(host):
    (host / "agents.json").write_text(json.dumps({"owner_user": "../x"}))
    assert store.memory_store().user_md == host / "memory" / "USER.md"
