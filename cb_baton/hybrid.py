"""Strict automatic-approval policies for CB_BATON_APPROVAL=hybrid.

Baseline hybrid (default, ``CB_BATON_PREAUTH=off``) only auto-approves real ACP
``session/request_permission`` calls whose current request explicitly identifies
``Read`` or ``Write`` via ``_meta["codebuddy.ai/toolName"]`` and only for
ordinary non-sensitive txt/md/rst documents inside the active session's cwd.

Opt-in project pre-authorization (``CB_BATON_PREAUTH=project``, effective only
with ``CB_BATON_APPROVAL=hybrid`` and ``CB_BATON_APPROVAL_CHANNEL=client``)
extends that policy for ordinary non-sensitive source files inside the current
cwd:

* Read: existing ordinary regular source/document file, single link, no link
  or hidden/sensitive path component, bounded size.
* Write: brand-new small source/document file (parents must already exist).
* Edit: existing ordinary source file with strictly unique, non-empty
  ``old_string`` / ``new_string``; whole-file replacement and deletion are
  refused; bounded sizes.
* Bash: a tiny read-only grammar for ``ls``, ``find`` and ``head`` (plus a
  trailing ``| head`` and ``&&`` chaining), absolute ordinary paths strictly
  inside cwd, no symlink following, no dangerous flags, no expansion,
  substitution, injection, redirection or bare wildcard.  Git status/diff is
  intentionally NOT auto-approved because local config/attributes/hooks,
  fsmonitor, external diff/textconv/filter commands and pager behaviour cannot
  be reliably excluded in an external Bash tool; it stays for human review.

Everything else goes to human review (form elicitation or native dialog).  The
helpers are pure/synchronous filesystem checks and are intentionally
fail-closed; they never execute commands or write files.
"""

from __future__ import annotations

import errno
import json
import os
import re
import stat
import unicodedata
from pathlib import Path
from typing import Any

DOCUMENT_EXTENSIONS = frozenset({".txt", ".md", ".rst"})
ALLOWED_EXTENSIONS = DOCUMENT_EXTENSIONS
SOURCE_EXTENSIONS = frozenset(
    {
        ".c",
        ".cc",
        ".clj",
        ".cljs",
        ".cpp",
        ".cs",
        ".css",
        ".cxx",
        ".dart",
        ".erl",
        ".ex",
        ".exs",
        ".fs",
        ".fsx",
        ".go",
        ".gql",
        ".graphql",
        ".groovy",
        ".h",
        ".hh",
        ".hpp",
        ".hs",
        ".html",
        ".hxx",
        ".java",
        ".js",
        ".jsx",
        ".kt",
        ".kts",
        ".less",
        ".lua",
        ".m",
        ".mjs",
        ".ml",
        ".mli",
        ".mm",
        ".nim",
        ".php",
        ".pl",
        ".pm",
        ".proto",
        ".py",
        ".pyi",
        ".r",
        ".rb",
        ".rs",
        ".sass",
        ".scala",
        ".scss",
        ".sql",
        ".svelte",
        ".swift",
        ".ts",
        ".tsx",
        ".vue",
        ".cjs",
        ".zig",
    }
)
ALLOWED_READ_EXTENSIONS = DOCUMENT_EXTENSIONS | SOURCE_EXTENSIONS
ALLOWED_WRITE_EXTENSIONS = DOCUMENT_EXTENSIONS | SOURCE_EXTENSIONS
ALLOWED_EDIT_EXTENSIONS = SOURCE_EXTENSIONS
ALLOWED_HEAD_EXTENSIONS = ALLOWED_READ_EXTENSIONS
READ_KEYS = frozenset({"file_path"})
WRITE_KEYS = frozenset({"file_path", "content"})
EDIT_KEYS = frozenset({"file_path", "old_string", "new_string"})
BASH_KEYS = frozenset({"command"})
BASH_OPTIONAL_KEYS = frozenset({"description"})
MAX_AUTO_WRITE_BYTES = 64 * 1024
MAX_AUTO_READ_BYTES = 1024 * 1024
MAX_AUTO_EDIT_FILE_BYTES = 512 * 1024
MAX_AUTO_EDIT_OLD_BYTES = 64 * 1024
MAX_AUTO_EDIT_NEW_BYTES = 64 * 1024
MAX_PATH_CHARS = 4096
MAX_COMMAND_CHARS = 4096
MAX_COMMAND_TOKENS = 64
MAX_LS_PATHS = 8
MAX_FIND_DEPTH = 6
MAX_HEAD_LINES = 200
MAX_HEAD_FILES = 8
MAX_AUTO_BASH_DESCRIPTION_CHARS = 512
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
        "dockerfile",
        "makefile",
        "gnumakefile",
        "cmakelists.txt",
        "package.json",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "requirements.txt",
        "tox.ini",
        "procfile",
        "rakefile",
        "gemfile",
        "gemfile.lock",
        "podfile",
        "cargo.toml",
        "cargo.lock",
        "go.mod",
        "go.sum",
        "composer.json",
        "composer.lock",
        "tsconfig.json",
        "jsconfig.json",
        "manage.py",
        "wsgi.py",
        "asgi.py",
        "vite.config.js",
        "vite.config.ts",
        "webpack.config.js",
        "webpack.config.ts",
        "babel.config.js",
        "docker-compose.yml",
        "docker-compose.yaml",
        "compose.yml",
        "compose.yaml",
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
    "install",
    "setup",
    "startup",
    "launch",
    "deploy",
    "compose",
    "workflow",
    "makefile",
    "cmake",
    "gradle",
    "webpack",
    "rollup",
    "babel",
    "eslint",
    "prettier",
    "editorconfig",
    "tsconfig",
    "jsconfig",
    "package",
    "githook",
    "pre-commit",
    "postinstall",
    "preinstall",
    "prepush",
    "entrypoint",
    "procfile",
    "gemfile",
    "podfile",
    "rakefile",
    "vagrant",
    "ansible",
    "terraform",
    "jenkins",
)
_VENDOR_PARTS = frozenset(
    {
        "node_modules",
        "vendor",
        "dist",
        "build",
        "target",
        "coverage",
        "__pycache__",
        ".venv",
        "venv",
        "site-packages",
    }
)
_TRAVERSAL_RE = re.compile(r"(?:^|[/\\])\.\.(?:[/\\]|$)")


def request_tool_name(params_meta: Any, tool_call: Any) -> str | None:
    """Return the explicit current-request toolName, or None if absent/conflicting."""
    names: list[str] = []
    metas: list[Any] = [params_meta]
    if isinstance(tool_call, dict):
        metas.append(tool_call.get("_meta"))
    saw = False
    for meta in metas:
        if not isinstance(meta, dict):
            continue
        if "codebuddy.ai/toolName" not in meta:
            continue
        saw = True
        value = meta.get("codebuddy.ai/toolName")
        if not isinstance(value, str) or not value.strip():
            return None
        names.append(value)
    if not saw:
        return None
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
    if low in _SENSITIVE_EXACT or low in _VENDOR_PARTS:
        return False
    if any(word in low for word in _SENSITIVE_SUBSTRINGS):
        return False
    return True


def _is_link_or_reparse(st: os.stat_result) -> bool:
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT)


def _text_ok(content: Any, max_bytes: int) -> bool:
    if not isinstance(content, str):
        return False
    try:
        encoded = content.encode("utf-8")
    except UnicodeError:
        return False
    if len(encoded) > max_bytes:
        return False
    if "\x00" in content:
        return False
    for ch in content:
        code = ord(ch)
        if code < 32 and ch not in "\t\n\r":
            return False
    return True


def _content_ok(content: Any) -> bool:
    return _text_ok(content, MAX_AUTO_WRITE_BYTES)


def _validate_bash_description(description: Any) -> str | None:
    """Validate an optional Bash description; it is never used for policy."""
    if not isinstance(description, str) or not description.strip():
        return "invalid_bash_description"
    if len(description) > MAX_AUTO_BASH_DESCRIPTION_CHARS:
        return "bash_description_too_long"
    if any(unicodedata.category(ch).startswith("C") for ch in description):
        return "unsafe_bash_description"
    return None


def _validate_target_path(
    cwd: Any,
    raw_path: Any,
    *,
    allowed_extensions: frozenset[str],
    allow_missing_last: bool,
    allow_directory: bool = False,
    max_file_bytes: int | None = None,
    enforce_suffix: bool = True,
    allow_cwd_itself: bool = False,
) -> tuple[Path | None, os.stat_result | None, str | None]:
    """Validate one path strictly inside cwd without following any link.

    Returns ``(path, lstat, reason)``; reason is None on success.  A permitted
    missing final component (for new-file policy checks) returns stat=None.
    """
    if not isinstance(raw_path, str) or not raw_path:
        return None, None, "invalid_path"
    if (
        raw_path != raw_path.strip()
        or len(raw_path) > MAX_PATH_CHARS
        or _has_control(raw_path)
    ):
        return None, None, "invalid_path"
    if _TRAVERSAL_RE.search(raw_path):
        return None, None, "path_traversal"
    candidate = Path(raw_path)
    cwd_path = Path(cwd) if isinstance(cwd, str) and cwd else None
    if cwd_path is None or not cwd_path.is_absolute() or not candidate.is_absolute():
        return None, None, "path_not_absolute"
    try:
        relative = candidate.relative_to(cwd_path)
    except ValueError:
        return None, None, "outside_cwd"
    parts = relative.parts
    if not parts:
        if not allow_cwd_itself:
            return None, None, "invalid_path"
    elif any(part in ("", ".", "..") for part in parts):
        return None, None, "invalid_path"
    if enforce_suffix and candidate.suffix.casefold() not in allowed_extensions:
        return None, None, "unsupported_extension"
    try:
        cwd_st = os.lstat(cwd_path)
    except OSError:
        return None, None, "cwd_unavailable"
    if _is_link_or_reparse(cwd_st) or not stat.S_ISDIR(cwd_st.st_mode):
        return None, None, "cwd_invalid"
    if not parts:
        if allow_directory:
            return cwd_path, cwd_st, None
        return None, None, "not_regular_file"
    for part in parts:
        if not _safe_part(part):
            return None, None, "hidden_or_sensitive_path"

    current = cwd_path
    for index, part in enumerate(parts):
        current = current / part
        is_last = index == len(parts) - 1
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            if is_last and allow_missing_last:
                return current, None, None
            return None, None, "missing_path"
        except OSError:
            return None, None, "stat_failed"
        if _is_link_or_reparse(st):
            return None, None, "link_or_reparse_point"
        if getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_HIDDEN:
            return None, None, "hidden_path"
        if is_last:
            if stat.S_ISDIR(st.st_mode):
                if allow_directory:
                    return current, st, None
                return None, None, "not_regular_file"
            if not stat.S_ISREG(st.st_mode):
                return None, None, "not_regular_file"
            if st.st_nlink > 1 and not allow_missing_last:
                return None, None, "hardlink"
            if max_file_bytes is not None and st.st_size > max_file_bytes:
                return None, None, "file_too_large"
            return current, st, None
        if not stat.S_ISDIR(st.st_mode):
            return None, None, "parent_not_directory"
    return None, None, "internal_error"


def _read_regular_file(path: Path, max_bytes: int) -> tuple[bytes | None, str | None]:
    """Read a bounded regular single-link file without following symlinks."""
    try:
        before = os.lstat(path)
    except FileNotFoundError:
        return None, "missing_path"
    except OSError:
        return None, "stat_failed"
    if _is_link_or_reparse(before):
        return None, "link_or_reparse_point"
    if not stat.S_ISREG(before.st_mode):
        return None, "not_regular_file"
    if before.st_nlink > 1:
        return None, "hardlink"
    if before.st_size > max_bytes:
        return None, "file_too_large"
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            return None, "link_or_reparse_point"
        return None, "open_failed"
    try:
        after = os.fstat(fd)
        if not stat.S_ISREG(after.st_mode):
            return None, "not_regular_file"
        if after.st_nlink > 1:
            return None, "hardlink"
        if after.st_size > max_bytes:
            return None, "file_too_large"
        if (before.st_dev, before.st_ino) != (after.st_dev, after.st_ino) or (
            before.st_size != after.st_size
        ):
            return None, "file_changed"
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65536, max_bytes + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return None, "file_too_large"
            chunks.append(chunk)
        data = b"".join(chunks)
        if len(data) != after.st_size:
            return None, "file_changed"
        return data, None
    except OSError:
        return None, "read_failed"
    finally:
        os.close(fd)


def evaluate_hybrid_auto(
    tool_name: Any, raw_input: Any, cwd: str
) -> tuple[bool, str]:
    """Return ``(auto_allowed, reason)`` for the baseline hybrid policy.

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
    path, st, reason = _validate_target_path(
        cwd,
        file_path,
        allowed_extensions=ALLOWED_EXTENSIONS,
        allow_missing_last=(tool_name == "Write"),
    )
    if reason is not None:
        return False, reason
    if tool_name == "Read":
        return True, "safe_read_document"
    if st is not None:
        return False, "overwrite_existing"
    return True, "new_safe_document"


def _is_source_path(path: Path) -> bool:
    return path.suffix.casefold() in SOURCE_EXTENSIONS


def _find_pattern_ok(pattern: str) -> bool:
    if not isinstance(pattern, str) or not pattern or len(pattern) > 128:
        return False
    if pattern[0] in ".-" or ".." in pattern:
        return False
    if any(ch in pattern for ch in "/\\") or _has_control(pattern):
        return False
    allowed_extra = set("._*?+-")
    if not all(ch.isalnum() or ch in allowed_extra for ch in pattern):
        return False
    low = pattern.casefold()
    if low in _SENSITIVE_EXACT:
        return False
    if any(word in low for word in _SENSITIVE_SUBSTRINGS):
        return False
    return True


def _lex_command(command: str) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Minimal shell lexer for the read-only command grammar.

    Supports plain words, single quotes, double quotes (without expansion) and
    only ``&&`` / ``|`` operators.  Rejects control chars, redirection,
    substitution, expansion, escaping, parentheses, semicolons, background,
    comments and unquoted wildcards.
    """
    if not isinstance(command, str) or not command.strip():
        return None, "invalid_command"
    if len(command) > MAX_COMMAND_CHARS:
        return None, "command_too_long"
    if _has_control(command):
        return None, "command_control_char"
    tokens: list[dict[str, Any]] = []
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if ch in " \t":
            i += 1
            continue
        if ch == "&":
            if i + 1 < n and command[i + 1] == "&":
                tokens.append({"kind": "and"})
                i += 2
                continue
            return None, "command_operator_rejected"
        if ch == "|":
            if i + 1 < n and command[i + 1] == "|":
                return None, "command_operator_rejected"
            tokens.append({"kind": "pipe"})
            i += 1
            continue
        if ch in ";<>()`$~#!\\":
            return None, "command_metachar_rejected"
        if ch in "*?[]{}":
            return None, "bare_wildcard_rejected"
        parts: list[str] = []
        quoted = False
        started = False
        while i < n:
            ch = command[i]
            if ch in " \t&|":
                break
            if ch == "'":
                quoted = True
                started = True
                i += 1
                end = command.find("'", i)
                if end < 0:
                    return None, "unterminated_quote"
                parts.append(command[i:end])
                i = end + 1
                continue
            if ch == '"':
                quoted = True
                started = True
                i += 1
                buf: list[str] = []
                while True:
                    if i >= n:
                        return None, "unterminated_quote"
                    c = command[i]
                    if c == '"':
                        i += 1
                        break
                    if c in "$`\\":
                        return None, "command_metachar_rejected"
                    if ord(c) < 32 or ord(c) == 127:
                        return None, "command_control_char"
                    buf.append(c)
                    i += 1
                parts.append("".join(buf))
                continue
            if ch in ";<>()`$~#!\\":
                return None, "command_metachar_rejected"
            if ch in "*?[]{}":
                return None, "bare_wildcard_rejected"
            parts.append(ch)
            started = True
            i += 1
        if not started:
            return None, "invalid_command"
        value = "".join(parts)
        if not value:
            return None, "invalid_command"
        tokens.append({"kind": "word", "value": value, "quoted": quoted})
        if len(tokens) > MAX_COMMAND_TOKENS:
            return None, "command_too_long"
    if not tokens:
        return None, "invalid_command"
    return tokens, None


def _validate_ls_args(args: list[dict[str, Any]], cwd: str) -> tuple[bool, str]:
    paths: list[str] = []
    seen_path = False
    for tok in args:
        value = tok["value"]
        if value.startswith("-"):
            if seen_path or value == "--" or len(value) < 2:
                return False, "ls_invalid_option"
            for ch in value[1:]:
                if ch not in "la1h":
                    return False, "ls_unsupported_option"
            continue
        seen_path = True
        paths.append(value)
    if not paths:
        return False, "ls_missing_path"
    if len(paths) > MAX_LS_PATHS:
        return False, "too_many_paths"
    for raw_path in paths:
        if any(ch in raw_path for ch in "*?[]{}"):
            return False, "bare_wildcard_rejected"
        _path, _st, reason = _validate_target_path(
            cwd,
            raw_path,
            allowed_extensions=frozenset(),
            allow_missing_last=False,
            allow_directory=True,
            enforce_suffix=False,
            allow_cwd_itself=True,
        )
        if reason is not None:
            return False, reason
    return True, ""


def _validate_find_args(args: list[dict[str, Any]], cwd: str) -> tuple[bool, str]:
    if not args:
        return False, "find_missing_path"
    index = 0
    first = args[0]["value"]
    if first in ("-L", "-H"):
        return False, "find_dereference_option"
    if first == "-P":
        index = 1
    if index >= len(args):
        return False, "find_missing_path"
    raw_path = args[index]["value"]
    if raw_path.startswith("-"):
        return False, "find_missing_path"
    if any(ch in raw_path for ch in "*?[]{}"):
        return False, "bare_wildcard_rejected"
    _path, st, reason = _validate_target_path(
        cwd,
        raw_path,
        allowed_extensions=frozenset(),
        allow_missing_last=False,
        allow_directory=True,
        enforce_suffix=False,
        allow_cwd_itself=True,
    )
    if reason is not None:
        return False, reason
    if st is None or not stat.S_ISDIR(st.st_mode):
        return False, "find_root_not_directory"
    expr = args[index + 1 :]
    if not expr:
        return False, "find_missing_expression"
    if len(expr) > 32:
        return False, "find_expression_too_long"
    i = 0
    expect_primary = True
    saw_maxdepth = False
    maxdepth_val: int | None = None
    mindepth_val: int | None = None
    while i < len(expr):
        value = expr[i]["value"]
        if value in ("-o", "-or", "-a", "-and"):
            if expect_primary:
                return False, "find_invalid_expression"
            expect_primary = True
            i += 1
            continue
        if value in ("-L", "-H", "-follow"):
            return False, "find_dereference_option"
        if value in ("-maxdepth", "-mindepth"):
            if i + 1 >= len(expr):
                return False, "find_invalid_expression"
            num_token = expr[i + 1]
            num_raw = num_token["value"]
            if num_raw.startswith("-") or not num_raw.isdigit():
                return False, "find_invalid_depth"
            depth = int(num_raw)
            if depth < 0 or depth > MAX_FIND_DEPTH:
                return False, "find_depth_limit"
            if value == "-maxdepth":
                saw_maxdepth = True
                maxdepth_val = depth
            else:
                mindepth_val = depth
            i += 2
            expect_primary = False
            continue
        if value in ("-name", "-iname"):
            if i + 1 >= len(expr):
                return False, "find_invalid_expression"
            pat_token = expr[i + 1]
            pattern = pat_token["value"]
            if not _find_pattern_ok(pattern):
                return False, "find_invalid_name_pattern"
            if any(ch in pattern for ch in "*?") and not pat_token.get("quoted"):
                return False, "bare_wildcard_rejected"
            i += 2
            expect_primary = False
            continue
        if value == "-type":
            if i + 1 >= len(expr):
                return False, "find_invalid_expression"
            type_value = expr[i + 1]["value"]
            if type_value not in ("f", "d"):
                return False, "find_unsupported_type"
            i += 2
            expect_primary = False
            continue
        if value.startswith("-"):
            return False, "find_unsupported_or_dangerous_option"
        return False, "find_invalid_expression"
    if expect_primary:
        return False, "find_invalid_expression"
    if not saw_maxdepth:
        return False, "find_maxdepth_required"
    if (
        mindepth_val is not None
        and maxdepth_val is not None
        and mindepth_val > maxdepth_val
    ):
        return False, "find_invalid_depth"
    return True, ""


def _validate_head_args(
    args: list[dict[str, Any]], cwd: str, *, piped: bool
) -> tuple[bool, str]:
    lines = 10
    files: list[str] = []
    i = 0
    while i < len(args):
        value = args[i]["value"]
        if value == "-n":
            if i + 1 >= len(args):
                return False, "head_invalid_option"
            num_raw = args[i + 1]["value"]
            if not num_raw.isdigit():
                return False, "head_invalid_line_count"
            lines = int(num_raw)
            i += 2
            continue
        if re.fullmatch(r"-[0-9]+", value):
            lines = int(value[1:])
            i += 1
            continue
        if value.startswith("-"):
            return False, "head_unsupported_option"
        files.append(value)
        i += 1
    if lines < 1 or lines > MAX_HEAD_LINES:
        return False, "head_line_limit"
    if piped:
        if files:
            return False, "head_pipe_file_not_allowed"
        return True, ""
    if not files:
        return False, "head_missing_file"
    if len(files) > MAX_HEAD_FILES:
        return False, "too_many_paths"
    for raw_path in files:
        if any(ch in raw_path for ch in "*?[]{}"):
            return False, "bare_wildcard_rejected"
        _path, _st, reason = _validate_target_path(
            cwd,
            raw_path,
            allowed_extensions=ALLOWED_HEAD_EXTENSIONS,
            allow_missing_last=False,
            allow_directory=False,
            max_file_bytes=MAX_AUTO_READ_BYTES,
            enforce_suffix=True,
            allow_cwd_itself=True,
        )
        if reason is not None:
            return False, reason
    return True, ""


def _validate_readonly_command(command: Any, cwd: str) -> tuple[bool, str]:
    tokens, lex_error = _lex_command(command)
    if lex_error is not None or tokens is None:
        return False, lex_error or "invalid_command"
    chains: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for tok in tokens:
        if tok.get("kind") == "and":
            if not current:
                return False, "invalid_command_syntax"
            chains.append(current)
            current = []
        else:
            current.append(tok)
    if not current:
        return False, "invalid_command_syntax"
    chains.append(current)
    for chain in chains:
        stages: list[list[dict[str, Any]]] = []
        stage: list[dict[str, Any]] = []
        for tok in chain:
            if tok.get("kind") == "pipe":
                if not stage:
                    return False, "invalid_command_syntax"
                stages.append(stage)
                stage = []
            elif tok.get("kind") == "word":
                stage.append(tok)
            else:
                return False, "invalid_command_syntax"
        if not stage:
            return False, "invalid_command_syntax"
        stages.append(stage)
        if len(stages) > 2:
            return False, "command_pipeline_not_allowed"
        first = stages[0]
        name = first[0]["value"]
        if name == "git":
            return False, "git_requires_manual_review"
        if len(stages) == 2:
            second = stages[1]
            second_name = second[0]["value"]
            if second_name == "git":
                return False, "git_requires_manual_review"
            if name not in ("ls", "find") or second_name != "head":
                return False, "command_pipeline_not_allowed"
            if name == "ls":
                ok, reason = _validate_ls_args(first[1:], cwd)
            else:
                ok, reason = _validate_find_args(first[1:], cwd)
            if not ok:
                return False, reason
            ok, reason = _validate_head_args(second[1:], cwd, piped=True)
            if not ok:
                return False, reason
        else:
            if name == "ls":
                ok, reason = _validate_ls_args(first[1:], cwd)
            elif name == "find":
                ok, reason = _validate_find_args(first[1:], cwd)
            elif name == "head":
                ok, reason = _validate_head_args(first[1:], cwd, piped=False)
            else:
                return False, "unsupported_command"
            if not ok:
                return False, reason
    return True, "safe_readonly_command"


def evaluate_project_preauth(
    tool_name: Any, raw_input: Any, cwd: str
) -> tuple[bool, str]:
    """Return ``(auto_allowed, reason)`` for opt-in project pre-auth rules."""
    if tool_name not in ("Read", "Write", "Edit", "Bash"):
        return False, "unsupported_tool"
    if not isinstance(raw_input, dict):
        return False, "raw_input_not_object"
    keys = set(raw_input.keys())

    if tool_name == "Bash":
        if not BASH_KEYS.issubset(keys) or not keys.issubset(
            BASH_KEYS | BASH_OPTIONAL_KEYS
        ):
            return False, "unexpected_arguments"
        if "description" in raw_input:
            description_error = _validate_bash_description(
                raw_input.get("description")
            )
            if description_error is not None:
                return False, description_error
        return _validate_readonly_command(raw_input.get("command"), cwd)

    if tool_name == "Read":
        if keys != READ_KEYS:
            return False, "unexpected_arguments"
        path, _st, reason = _validate_target_path(
            cwd,
            raw_input.get("file_path"),
            allowed_extensions=ALLOWED_READ_EXTENSIONS,
            allow_missing_last=False,
            max_file_bytes=MAX_AUTO_READ_BYTES,
        )
        if reason is not None:
            return False, reason
        assert path is not None
        return (
            True,
            "safe_read_source" if _is_source_path(path) else "safe_read_document",
        )

    if tool_name == "Write":
        if keys != WRITE_KEYS:
            return False, "unexpected_arguments"
        if not _content_ok(raw_input.get("content")):
            return False, "unsafe_write_content"
        path, st, reason = _validate_target_path(
            cwd,
            raw_input.get("file_path"),
            allowed_extensions=ALLOWED_WRITE_EXTENSIONS,
            allow_missing_last=True,
        )
        if reason is not None:
            return False, reason
        if st is not None:
            return False, "overwrite_existing"
        assert path is not None
        return (
            True,
            "new_safe_source" if _is_source_path(path) else "new_safe_document",
        )

    if keys != EDIT_KEYS:
        return False, "unexpected_arguments"
    old_string = raw_input.get("old_string")
    new_string = raw_input.get("new_string")
    if not isinstance(old_string, str) or not isinstance(new_string, str):
        return False, "invalid_edit_string"
    if not old_string or not new_string:
        return False, "empty_edit_string"
    if not _text_ok(old_string, MAX_AUTO_EDIT_OLD_BYTES):
        return False, "unsafe_edit_old_string"
    if not _text_ok(new_string, MAX_AUTO_EDIT_NEW_BYTES):
        return False, "unsafe_edit_new_string"
    path, _st, reason = _validate_target_path(
        cwd,
        raw_input.get("file_path"),
        allowed_extensions=ALLOWED_EDIT_EXTENSIONS,
        allow_missing_last=False,
        max_file_bytes=MAX_AUTO_EDIT_FILE_BYTES,
    )
    if reason is not None:
        return False, reason
    assert path is not None
    raw_file, read_error = _read_regular_file(path, MAX_AUTO_EDIT_FILE_BYTES)
    if read_error is not None or raw_file is None:
        return False, read_error or "read_failed"
    try:
        text = raw_file.decode("utf-8")
    except UnicodeDecodeError:
        return False, "file_not_utf8"
    if (
        old_string == text
        or old_string.rstrip("\r\n") == text.rstrip("\r\n")
        or old_string.strip() == text.strip()
    ):
        return False, "whole_file_overwrite"
    occurrences = text.count(old_string)
    if occurrences == 0:
        return False, "edit_old_not_found"
    if occurrences > 1:
        return False, "edit_old_not_unique"
    updated = text.replace(old_string, new_string, 1)
    if not updated:
        return False, "empty_edit_result"
    try:
        if len(updated.encode("utf-8")) > MAX_AUTO_EDIT_FILE_BYTES:
            return False, "edit_result_too_large"
    except UnicodeError:
        return False, "invalid_edit_string"
    return True, "safe_edit_source"


def _strict_json_equal(left: Any, right: Any) -> bool:
    try:
        left_text = json.dumps(
            left, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
        right_text = json.dumps(
            right, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
    except (TypeError, ValueError, RecursionError):
        return False
    return left_text == right_text


def check_request_consistency(
    tool_name: Any,
    request_raw_input: Any,
    stored_details: Any,
) -> tuple[bool, str]:
    """Require the current request's toolName/rawInput to agree with stored details.

    The current permission request must carry a non-empty rawInput object; if
    an earlier tool_call update for this toolCallId carried a toolName or
    rawInput, the current request must match it strictly (JSON types included).
    """
    if not isinstance(tool_name, str) or not tool_name:
        return False, "tool_name_missing"
    if not isinstance(request_raw_input, dict):
        return False, "raw_input_missing"
    stored = stored_details if isinstance(stored_details, dict) else {}
    if "_metaToolName" in stored:
        stored_name = stored.get("_metaToolName")
        if not isinstance(stored_name, str) or not stored_name:
            return False, "tool_name_invalid"
        if stored_name != tool_name:
            return False, "tool_name_mismatch"
    if stored.get("_rawInputConflict") is True:
        return False, "raw_input_conflict"
    if (
        stored.get("_rawInputPlaceholder") is True
        or stored.get("_rawInputStreaming") is True
    ):
        return False, "raw_input_incomplete"
    if stored.get("_rawInputInvalid") is True:
        return False, "raw_input_invalid"
    if stored.get("_rawInputTooLarge") is True:
        return False, "raw_input_truncated"
    if "rawInput" in stored and not _strict_json_equal(
        stored.get("rawInput"), request_raw_input
    ):
        return False, "raw_input_mismatch"
    return True, "consistent"
