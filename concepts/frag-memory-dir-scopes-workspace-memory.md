---
type: belief
id: frag-memory-dir-scopes-workspace-memory
provenance: 2026-12-11 — production QA: every solo turn env carries AGENTS_MEMORY_DIR/PATH, yet split hosts resolved user_plane=None and loaded zero user rules
ts: 2026-12-11
---

`AGENTS_MEMORY_DIR` / `AGENTS_MEMORY_PATH` scope the workspace memory root.
They never mean "do not resolve the user plane". In a real turn those
variables are resolver-owned exports present on every workspace; treating
their presence as a human-written standalone override turns an ordinary
correct env into a permanent identity failure — not an escape hatch.

Suppression must be stated by a fact about the user plane, not by a
workspace path: shared or multi-member workspaces suppress it, an
uninitialized or missing user plane resolves to `None`, and explicit
test/debug storage-root patches remain test-only overrides. The legacy
standalone override needs no special kill switch: on an unmigrated host
there is no `<host>/users/<uid>/user.json`, so the fallback is already the
old behavior. On a migrated host the override may relocate workspace memory
while the user plane remains the canonical personal store.

No competing production opt-out was added: a memory location cannot
simultaneously be a location and a privacy verb. The user identity surface
already carries the negative case inside turns: `Workspace.env()` omits
`AGENTS_USER`/`AGENTS_USER_DIR` for user-less roles such as containers, and
their absence there means no user plane was granted. The host-owner fallback
belongs to standalone IDE/CLI use only; it must not smuggle private memory
into a turn merely because the host directory is visible. If a future runtime
needs another user-less execution mode, that contract must be specified in
agents-workspace's identity/membership surface, never inferred from a memory
path.

One legacy write-side edge remains explicit: when a non-shared turn has no
resolvable user plane, `scope="user"` still follows the unsplit legacy
fallback and therefore uses workspace memory. That cannot disclose the
hidden user plane, but it can place newly written user-intended facts in
the room. agents-memory cannot distinguish "no user plane was ever
initialized" from "a plane exists but was not granted" without a resolver
marker, and this fix does not invent one. User-less roles should omit
`scope="user"`; if strict failure is desired, that distinction belongs in
the agents-workspace identity contract.
