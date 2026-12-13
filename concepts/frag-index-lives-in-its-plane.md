---
type: belief
id: frag-index-lives-in-its-plane
provenance: 2026-12-12 — agents-board #273: on split solo hosts rebuild_index wrote the FTS index into the workspace tree while search_memory read it from the user plane; FTS fill silently absent
ts: 2026-12-13
---

An index lives in the plane of the tree it indexes. The write path, the
scan root, and the read path must resolve through one property — never
through independent path arithmetic that can drift apart. On split hosts
user memory is indexed into the user plane and searched there; workspace
memory is indexed in the workspace tree. A shared or multi-member workspace
resolves no ambient user plane, so an ambient shared turn builds no user
index at all. When execution explicitly declares a locally initialized actor
plane, that actor is the one user plane: it is indexed in its own tree while
every inactive user plane remains untouched. The privacy gate falls out of
the plane semantics, not out of a special case that someone must remember to
add.

Plane completeness does not license copying a corpus into another plane's
derived cache. The query choke point may merge ranked rows from separate
plane-local indexes, but the bytes of private user memory must never be
materialized in a workspace index. A missing or stale index is only a cache
miss: rebuild it from markdown on demand, and if the ranked lane cannot be
served, degradation must be loud rather than silent.

Projection copies (synced remote memory materialized as generated files)
are visibility, not authorship. Dedupe them by canonical identity at the
query choke point — the source representation beats the copy, and the copy
surfaces only when no source exists. Blind exclusion is wrong because the
copy is the sole visibility path for remote-only entities; indexing-time
exclusion is wrong because sync writes copies outside this package and
deletion of a source must let the copy surface immediately.
