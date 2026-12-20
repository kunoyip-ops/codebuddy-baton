"""Strict automatic-approval policy for CB_BATON_APPROVAL=hybrid.

Only real ACP ``session/request_permission`` calls whose current request
explicitly identifies ``Read`` or ``Write`` via
``_meta["codebuddy.ai/toolName"]`` can be auto-approved, and only for ordinary
non-sensitive txt/md/rst documents inside the active session's cwd:

* Read: existing ordinary regular file, single link, no symlink in the path.
* Write: brand-new small plain-text file (parents must already exist).
* Everything else goes to human review (form elicitation or native dialog).

The helpers are pure/synchronous filesystem checks and are intentionally
fail-closed; they never execute commands or touch paths outside the session
cwd.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Any

ALLOWED_EXTENSIONS = frozenset({".txt", ".md", ".rst"})
READ_KEYS = frozenset({"file_path"})
WRITE_KEYS = frozenset({"file_path", "content"})
MAX_AUTO_WRITE_BYTES = 64 * 1024
MAX_PATH_CHARS = 4096
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_FILE_ATTRIBUTE_HIDDEN = getattr(stat, "FILE_ATTRIBUTE_HIDDEN", 0x2)

_SENSITIVE_EXACT = frozenset(
    {
        "env",
        "netrc",
        "npmrc",
        "pypirc",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        "authorized_keys",
        "known_hosts",
        "credentials",
        "credential",
        "secrets",
        "secret",
        "tokens",
        "token",
        "password",
        "passwd",
        "config",
        "settings",
        "preferences",
        "profile",
        "agents",
        "claude",
        "codex",
        "gemini",
        "copilot",
    }
)
_SENSITIVE_SUBSTRINGS = (
    "credential",
    "secret",
    "token",
    "password",
    "passwd",
    "apikey",
    "api_key",
    "api-key",
    "privatekey",
    "private_key",
    "private-key",
    "accesskey",
    "access_key",
    "access-key",
    "auth",
    "cookie",
    "oauth",
    "netrc",
    "npmrc",
    "pypirc",
    "config",
    "setting",
    "preference",
    "profile",
    "instruction",
    "prompt",
    "agent",
    "claude",
    "codex",
    "gemini",
    "copilot",
    "cursor",
    "system",
    "memory",
    "soul",
    "identity",
    "bootstrap",
    "key",
    "ssh",
    "gpg",
    "aws",
    "kube",
    "docker",
    "security",
)
_TRAVERSAL_RE = re.compile(r"(?:^|[/\\])\.\.(?:[/\\]|$)")


def request_tool_name(params_meta: Any, tool_call: Any) -> str | None:
    """Return the explicit current-request toolName, or None if absent/conflicting."""
    names: list[str] = []
    metas: list[Any] = [params_meta]
    if isinstance(tool_call, dict):
        metas.append(tool_call.get("_meta"))
    for meta in metas:
        if not isinstance(meta, dict):
            continue
        value = meta.get("codebuddy.ai/toolName")
        if isinstance(value, str) and value.strip():
            names.append(value)
    unique = set(names)
    if len(unique) != 1:
        return None
    return names[0]


def _has_control(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _safe_part(part: str) -> bool:
    if not part or part in (".", "..") or part.startswith("."):
        return False
    low = part.casefold()
    if low in _SENSITIVE_EXACT:
        return False
    if any(word in low for word in _SENSITIVE_SUBSTRINGS):
        return False
    return True


def _is_link_or_reparse(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)


def _content_ok(content: Any) -> bool:
    if not isinstance(content, str):
        return False
    try:
        encoded = content.encode("utf-8")
    except UnicodeError:
        return False
    if len(encoded) > MAX_AUTO_WRITE_BYTES:
        return False
    if "\x00" in content:
        return False
    for ch in content:
        code = ord(ch)
        if code < 32 and ch not in "\t\n\r":
            return False
    return True


def evaluate_hybrid_auto(
    tool_name: Any, raw_input: Any, cwd: str
) -> tuple[bool, str]:
    """Return ``(auto_allowed, reason)`` for a hybrid permission request.

    Denied cases return ``(False, reason)`` and must be sent to human review.
    """
    if tool_name not in ("Read", "Write"):
        return False, "unsupported_tool"
    if not isinstance(raw_input, dict):
        return False, "raw_input_not_object"
    keys = set(raw_input.keys())
    if tool_name == "Read":
        if keys != READ_KEYS:
            return False, "unexpected_arguments"
    else:
        if keys != WRITE_KEYS:
            return False, "unexpected_arguments"
        if not _content_ok(raw_input.get("content")):
            return False, "unsafe_write_content"

    file_path = raw_input.get("file_path")
    if not isinstance(file_path, str) or not file_path:
        return False, "invalid_path"
    if file_path != file_path.strip() or len(file_path) > MAX_PATH_CHARS or _has_control(file_path):
        return False, "invalid_path"
    if _TRAVERSAL_RE.search(file_path):
        return False, "path_traversal"
    candidate = Path(file_path)
    cwd_path = Path(cwd) if isinstance(cwd, str) and cwd else None
    if cwd_path is None or not cwd_path.is_absolute() or not candidate.is_absolute():
        return False, "path_not_absolute"
    try:
        relative = candidate.relative_to(cwd_path)
    except ValueError:
        return False, "outside_cwd"
    parts = relative.parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        return False, "invalid_path"
    if candidate.suffix.casefold() not in ALLOWED_EXTENSIONS:
        return False, "unsupported_extension"
    for part in parts:
        if not _safe_part(part):
            return False, "hidden_or_sensitive_path"

    try:
        cwd_st = os.lstat(cwd_path)
    except OSError:
        return False, "cwd_unavailable"
    if _is_link_or_reparse(cwd_st) or not stat.S_ISDIR(cwd_st.st_mode):
        return False, "cwd_invalid"

    current = cwd_path
    for index, part in enumerate(parts):
        current = current / part
        is_last = index == len(parts) - 1
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            if is_last and tool_name == "Write":
                return True, "new_safe_document"
            return False, "missing_path"
        except OSError:
            return False, "stat_failed"
        if _is_link_or_reparse(st):
            return False, "link_or_reparse_point"
        if getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_HIDDEN:
            return False, "hidden_path"
        if is_last:
            if tool_name == "Read":
                if not stat.S_ISREG(st.st_mode):
                    return False, "not_regular_file"
                if st.st_nlink > 1:
                    return False, "hardlink"
                return True, "safe_read_document"
            return False, "overwrite_existing"
        if not stat.S_ISDIR(st.st_mode):
            return False, "parent_not_directory"
    return False, "internal_error"
