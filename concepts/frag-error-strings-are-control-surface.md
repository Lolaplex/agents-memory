---
type: belief
id: frag-error-strings-are-control-surface
provenance: 2026-12-10 — live turn: deepseek-flash retried `mcp.memory.read` with the identical bare `file_id` 11 times; the dead-end 'Memory file not found' error named no correction path
ts: 2026-12-10
---

Tool error strings are agent-facing control surface, not human diagnostics.
A model reads the error as its only instruction for what to do next. A
dead-end error — one that names the failure but not the correction path —
invites the cheapest continuation a weak model can pick: retrying the
identical call. Observed cost of one such loop: 11 identical failing calls
inside a single turn, ~33k tokens, zero progress.

The ruling: every error a tool can return to an agent must carry the
correction, not just the failure. "Not found" names where valid ids are
discovered (search, listing) and the shape they take (namespaces, an
example). "Missing argument" names the valid arguments. "Refused" names
the authority that could grant it. An error that cannot name a correction
must at least name the irreversibility — "do not retry this unchanged" —
so the model escalates to the user instead of looping.

This is not verbosity for its own sake: the correction sentence is paid
once per failure, the retry loop is paid per attempt. Errors that fire in
hot successful paths do not exist — the cost only lands when something is
already wrong.

Open questions: whether the harness should additionally detect N identical
consecutive failing calls and break the loop loop-side (belt and braces —
the error string is the first line, not the only one).
