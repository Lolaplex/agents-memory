"""Write-time secret redaction adapter for memory writes.

The built-in credential engine is the canonical implementation in
``agents_workspace.redact``. This module owns only memory policy:
``<memory>/redact.json`` / ``AGENTS_MEMORY_REDACT_PATTERNS`` provenance,
config caching, canary and broad-pattern rejection, stderr notices, and the
success-line annotation helpers.

Secrets are replaced with ``[redacted]`` before a memory write. The rest of
the text stays, including markdown. Rejection was rejected: a write is usually
a durable fact that happens to contain one secret, and failing the whole write
drops the fact. The secret bytes are what must not reach disk.

Extra patterns are operator config, not product defaults. A pattern that does
not compile, matches the empty string, is shorter than 4 characters, is longer
than 200 characters, matches ordinary prose, or has nested or ambiguous
quantifiers is skipped and reported once on stderr without printing the
pattern. ``sync`` does not create the config file.

``MemoryReceipt.secrets_redacted`` is the count for that write. It is not part
of the receipt JSON schema. MCP and CLI append a notice only when the count
is non-zero.
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from agents_workspace.redact import REDACTED, Redaction
from agents_workspace.redact import Redactor as _WorkspaceRedactor
from agents_workspace.redact import _sub_extra as _workspace_sub_extra

try:
    import regex as _regex_mod
except ImportError:  # optional; stdlib re has no match timeout
    _regex_mod = None

try:
    from re import _parser as _re_parser
except ImportError:  # pragma: no cover - Python 3.10 keeps the public parser name
    import sre_parse as _re_parser  # type: ignore

CONFIG_NAME = "redact.json"
ENV_PATTERNS = "AGENTS_MEMORY_REDACT_PATTERNS"
ENV_CONFIG = "AGENTS_MEMORY_REDACT_CONFIG"
_MIN_EXTRA = 4
_MAX_EXTRA = 200
# Compatibility constants for the memory adapter contract. The canonical
# workspace engine owns the bounded scanning windows.
MAX_EXTRA_CHUNK = 8192
MAX_EXTRA_MATCH = _MAX_EXTRA
_EXTRA_TIMEOUT_SEC = 0.1
_REPEAT_OPS = frozenset({"MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"})

# Sentences extra patterns must not match. The canonical built-in engine is
# tested against the same memory canary corpus; this adapter guard is only for
# operator-supplied extras.
_CANARIES = (
    "Prefer dark mode and Tailwind CSS version 3.",
    "The token budget is 2000 characters.",
    "Password managers belong in the stack notes.",
    "kind=note name=preferences project=demo",
    "https://example.com/docs/api",
    "sha256 a1b2c3d4e5f6789012345678901234567890abcd",
    "Authorization model is role-based.",
    "Always run the linter before pushing.",
    "Rank-4 kernel survives a read-back check",
    "fragments plus app.css tokens only",
    "stack: typescript, python",
    "See the ghp_ prefix in the vendor docs.",
)

_lock = threading.Lock()
_cache: tuple | None = None
_warned: set[str] = set()
_core = _WorkspaceRedactor((), enabled=True, replacement=REDACTED)


def redaction_notice(count: int) -> str:
    """Short success-line suffix, or ``""`` when nothing was replaced."""
    n = int(count or 0)
    if n <= 0:
        return ""
    noun = "secret" if n == 1 else "secrets"
    return f"{n} {noun} replaced with {REDACTED}"


def annotate_success(message: str, count: int) -> str:
    """Append the redaction notice only when ``count`` is non-zero."""
    note = redaction_notice(count)
    if not note:
        return message
    return f"{message} ({note})"


def clear_redact_cache() -> None:
    """Drop the compiled extra-pattern cache. Tests call this between cases."""
    global _cache
    with _lock:
        _cache = None
        _warned.clear()


def redact_secrets(
    text: str,
    *,
    extra_patterns: Sequence[str] | None = None,
    use_config: bool = True,
) -> Redaction:
    """Replace secret spans in ``text``. Structure outside those spans stays.

    ``use_config`` loads ``redact.json`` and ``AGENTS_MEMORY_REDACT_PATTERNS``.
    ``extra_patterns`` are always applied on top of the built-ins (and on top
    of config when ``use_config`` is true). Pass ``use_config=False`` for a
    pure built-in pass.
    """
    if not isinstance(text, str):
        raise TypeError("redact_secrets expects str")
    if not text:
        return Redaction(text, 0)
    core = _core.redact(text)
    out = core.text
    count = core.count
    patterns: list[_ExtraPattern] = []
    if use_config:
        patterns.extend(_configured_patterns())
    if extra_patterns:
        patterns.extend(_compile_extra(extra_patterns))
    for pattern in patterns:
        out, n = _workspace_sub_extra(pattern, out, REDACTED)
        count += n
    return Redaction(out, count)


def _config_path() -> Path | None:
    override = os.environ.get(ENV_CONFIG, "").strip()
    if override:
        return Path(os.path.expanduser(override))
    try:
        from .store import _attr

        root = _attr("USER_MEMORY")
    except Exception:
        return None
    if not root:
        return None
    return Path(root) / CONFIG_NAME


def _parse_env_patterns(raw: str) -> list[str]:
    """``AGENTS_MEMORY_REDACT_PATTERNS`` is a JSON array of strings.

    The same shape as ``AGENTS_TRACE_REDACT_EXTRA``. A line list or ``;;``
    separator is not accepted.
    """
    text = (raw or "").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        _warn_once(
            "skipped extra patterns: AGENTS_MEMORY_REDACT_PATTERNS must be a JSON array of strings"
        )
        return []
    if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
        _warn_once(
            "skipped extra patterns: AGENTS_MEMORY_REDACT_PATTERNS must be a JSON array of strings"
        )
        return []
    return list(data)


def _patterns_from_file(path: Path | None) -> list[str]:
    if path is None or not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        _warn_once(f"skipped extra patterns: {path.name} is not valid JSON")
        return []
    if not isinstance(data, dict):
        _warn_once(f"skipped extra patterns: {path.name} must be a JSON object")
        return []
    extra = data.get("extra_patterns", [])
    if extra is None:
        return []
    if not isinstance(extra, list) or not all(isinstance(item, str) for item in extra):
        _warn_once(f"skipped extra patterns: {path.name} extra_patterns must be a list of strings")
        return []
    return [item for item in extra if isinstance(item, str)]


def _cache_key() -> tuple:
    env = os.environ.get(ENV_PATTERNS, "")
    path = _config_path()
    if path is None:
        return (env, "", None)
    try:
        stat = path.stat()
        stamp = (stat.st_mtime_ns, stat.st_size)
    except OSError:
        stamp = None
    return (env, str(path), stamp)


def _configured_patterns() -> list[_ExtraPattern]:
    global _cache
    key = _cache_key()
    with _lock:
        if _cache is not None and _cache[0] == key:
            return _cache[1]
    sources = _patterns_from_file(_config_path())
    sources.extend(_parse_env_patterns(os.environ.get(ENV_PATTERNS, "")))
    compiled = _compile_extra(sources)
    with _lock:
        _cache = (key, compiled)
    return compiled


def _warn_once(message: str) -> None:
    with _lock:
        if message in _warned:
            return
        _warned.add(message)
    print(f"agents-memory redact: {message}", file=sys.stderr)


def _matches_canary(pattern: re.Pattern[str]) -> bool:
    return any(pattern.search(sample) for sample in _CANARIES)


def _op_name(op: Any) -> str:
    return str(getattr(op, "name", op))


def _child_patterns(op: Any, av: Any) -> list[Any]:
    """Sub-patterns of one regex opcode. Repeats are not descended here."""
    name = _op_name(op)
    children: list[Any] = []
    if name == "SUBPATTERN":
        children.append(av[-1])
    elif name == "BRANCH":
        children.extend(av[1])
    elif name in {"ASSERT", "ASSERT_NOT"}:
        body = av[-1]
        if body is not None and not isinstance(body, int):
            children.append(body)
    elif name == "ATOMIC_GROUP":
        children.append(av)
    elif name == "GROUPREF_EXISTS":
        children.append(av[1])
        if av[2] is not None:
            children.append(av[2])
    return children


def _has_opcode(nodes: Any, wanted: str) -> bool:
    for op, av in nodes:
        if _op_name(op) == wanted:
            return True
        for child in _child_patterns(op, av):
            if _has_opcode(child, wanted):
                return True
        if _op_name(op) in _REPEAT_OPS and _has_opcode(av[2], wanted):
            return True
    return False


def _pattern_risk(nodes: Any, *, in_repeat: bool) -> str | None:
    """Reject nested quantifiers and quantified alternation.

    ``(a+)+`` is nested. ``(a|aa)+`` is one quantifier over an alternation
    that can match the same text two ways. Both are catastrophic on stdlib
    ``re``, which has no match deadline.
    """
    for op, av in nodes:
        name = _op_name(op)
        if name in _REPEAT_OPS:
            if in_repeat:
                return "nested quantifiers"
            sub = av[2]
            inner = _pattern_risk(sub, in_repeat=True)
            if inner:
                return inner
            if _has_opcode(sub, "BRANCH"):
                return "ambiguous quantifiers"
            continue
        for child in _child_patterns(op, av):
            found = _pattern_risk(child, in_repeat=in_repeat)
            if found:
                return found
    return None


def _lint_extra(source: str) -> str | None:
    try:
        parsed = _re_parser.parse(source)
    except re.error:
        return "does not compile"
    return _pattern_risk(parsed, in_repeat=False)


class _ExtraPattern:
    """Memory-validated pattern facade for the canonical bounded scanner."""

    def __init__(self, std: re.Pattern[str], rx: Any = None) -> None:
        self.std = std
        self.rx = rx

    def finditer(self, text: str) -> Any:
        return _finditer(self, text)

    def match(self, text: str, pos: int = 0) -> Any:
        return _match_at(self, text, pos)


def _timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if _regex_mod is None:
        return False
    timeout_type = getattr(_regex_mod, "TimeoutError", None)
    return bool(timeout_type) and isinstance(exc, timeout_type)


def _warn_timeout() -> None:
    _warn_once("extra pattern timed out; redacted through the end of the text")


def _finditer(pattern: _ExtraPattern, chunk: str) -> list[Any]:
    try:
        if pattern.rx is not None:
            try:
                return list(pattern.rx.finditer(chunk, timeout=_EXTRA_TIMEOUT_SEC))
            except TypeError:
                return list(pattern.std.finditer(chunk))
        return list(pattern.std.finditer(chunk))
    except Exception as exc:
        if _timeout_error(exc):
            _warn_timeout()
        raise


def _match_at(pattern: _ExtraPattern, text: str, pos: int) -> Any:
    """Match ``pattern`` at ``pos`` in the full text. Indexes are absolute."""
    try:
        if pattern.rx is not None:
            try:
                return pattern.rx.match(text, pos, timeout=_EXTRA_TIMEOUT_SEC)
            except TypeError:
                return pattern.std.match(text, pos)
        return pattern.std.match(text, pos)
    except Exception as exc:
        if _timeout_error(exc):
            _warn_timeout()
        raise


def _compile_extra(sources: Sequence[str]) -> list[_ExtraPattern]:
    compiled: list[_ExtraPattern] = []
    seen: set[str] = set()
    for raw in sources:
        source = (raw or "").strip()
        if not source or source.startswith("#"):
            continue
        if source in seen:
            continue
        seen.add(source)
        label = f"#{len(seen)}"
        if len(source) < _MIN_EXTRA:
            _warn_once(f"skipped extra pattern {label} (shorter than 4 characters)")
            continue
        if len(source) > _MAX_EXTRA:
            _warn_once(f"skipped extra pattern {label} (longer than 200 characters)")
            continue
        risk = _lint_extra(source)
        if risk:
            _warn_once(f"skipped extra pattern {label} ({risk})")
            continue
        try:
            std = re.compile(source)
        except re.error:
            _warn_once(f"skipped extra pattern {label} (does not compile)")
            continue
        if std.search("") is not None:
            _warn_once(f"skipped extra pattern {label} (matches empty string)")
            continue
        if _matches_canary(std):
            _warn_once(f"skipped extra pattern {label} (matches ordinary prose)")
            continue
        rx = None
        if _regex_mod is not None:
            try:
                rx = _regex_mod.compile(source)
            except Exception:
                rx = None
        compiled.append(_ExtraPattern(std=std, rx=rx))
    return compiled
