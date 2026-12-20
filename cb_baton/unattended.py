"""Read-only built-in static acceptance checks for unattended runs.

Only four exact command strings are accepted: ``builtin:python-syntax``,
``builtin:json``, ``builtin:toml`` and ``builtin:conflicts``.  No project code
is imported, evaluated or executed; Python is compile-checked in memory without
writing bytecode, JSON and TOML files are decoded with the standard library,
and common source/configuration text files are byte-scanned for Git conflict
markers (binary files are skipped).  Directories are traversed
through anchored directory descriptors with ``O_NOFOLLOW``, and files are
opened read-only with ``O_NOFOLLOW`` so links and path traversal cannot escape
the project.  Platforms without the required safe-descriptor primitives are
refused explicitly.  Nothing is written to the project and no network, shell,
or subprocess API is used.

``run_static`` returns a dict with exactly ``command``, ``ok``, ``executed``,
``reason`` and ``files_checked``.  ``executed`` means the static scanner
started on a validated project root (it never means target code was run).
Preflight refusals and cancellation before start report ``executed=False``;
once scanning starts, cancellation, time/size/count/depth limits, race
detection, empty samples and syntax failures all return ``ok=False``.
Failures report only a relative file name and line number plus a fixed error
category; source text and parser exception text are never returned.
"""

from __future__ import annotations

import json
import os
import re
import stat
import time
import tomllib
from pathlib import Path

from .util import one_line

__all__ = [
    "SUPPORTED_CHECKS",
    "MAX_FILES",
    "MAX_FILE_BYTES",
    "MAX_TOTAL_BYTES",
    "MAX_DEPTH",
    "MAX_ENTRIES",
    "TIME_LIMIT_S",
    "MAX_REASON_CHARS",
    "run_static",
]

SUPPORTED_CHECKS: tuple[str, ...] = (
    "builtin:python-syntax",
    "builtin:json",
    "builtin:toml",
    "builtin:conflicts",
)
_SUPPORTED_SET = frozenset(SUPPORTED_CHECKS)

MAX_FILES = 2000
MAX_FILE_BYTES = 1024 * 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024
MAX_DEPTH = 16
MAX_ENTRIES = 20000
TIME_LIMIT_S = 5.0
MAX_REASON_CHARS = 500
_MAX_REPORTED_ERRORS = 8
_MAX_ECHO_CHARS = 200
_MAX_DISPLAY_REL_CHARS = 300
_READ_CHUNK = 64 * 1024

_PYTHON_EXTENSIONS = (".py", ".pyw", ".pyi")
_JSON_EXTENSIONS = (".json",)
_TOML_EXTENSIONS = (".toml",)
_CONFLICT_EXTENSIONS = (
    ".py",
    ".pyw",
    ".pyi",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".jsonc",
    ".json5",
    ".ts",
    ".tsx",
    ".java",
    ".kt",
    ".kts",
    ".scala",
    ".c",
    ".h",
    ".cc",
    ".cpp",
    ".cxx",
    ".hpp",
    ".hh",
    ".cs",
    ".go",
    ".rs",
    ".zig",
    ".nix",
    ".swift",
    ".m",
    ".mm",
    ".rb",
    ".php",
    ".pl",
    ".pm",
    ".lua",
    ".r",
    ".sh",
    ".bash",
    ".zsh",
    ".fish",
    ".mk",
    ".cmake",
    ".ps1",
    ".psm1",
    ".sql",
    ".proto",
    ".graphql",
    ".gql",
    ".vue",
    ".svelte",
    ".astro",
    ".dart",
    ".ex",
    ".exs",
    ".erl",
    ".hs",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".xml",
    ".ini",
    ".cfg",
    ".conf",
    ".config",
    ".properties",
    ".gradle",
    ".groovy",
    ".bzl",
    ".bazel",
    ".lock",
    ".tf",
    ".hcl",
    ".mod",
    ".sum",
)
_CONFLICT_FILENAMES = frozenset(
    {
        "makefile",
        "gnumakefile",
        "dockerfile",
        "containerfile",
        "cmakelists.txt",
        "meson.build",
        "requirements.txt",
        "pipfile",
        "gemfile",
        "rakefile",
        "justfile",
        "brewfile",
        "procfile",
        "vagrantfile",
        "jenkinsfile",
        "build",
        "workspace",
    }
)
_KNOWN_EXTENSIONS = (
    _PYTHON_EXTENSIONS
    + _JSON_EXTENSIONS
    + _TOML_EXTENSIONS
    + _CONFLICT_EXTENSIONS
)
_CONFLICT_MARKER_RE = re.compile(
    rb"^(?:<{7,}|>{7,})(?: |\r?$)", re.MULTILINE
)
_BINARY_SIGNATURES = (
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"GIF87a",
    b"GIF89a",
    b"%PDF-",
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"PK\x07\x08",
    b"\x1f\x8b",
    b"\x7fELF",
    b"\xcf\xfa\xed\xfe",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xfe\xed\xfa\xce",
    b"SQLite format 3\x00",
    b"\x00asm",
)

# Never descend into dependency/build/virtual-environment trees.
_DEPENDENCY_DIRS = frozenset(
    {
        "node_modules",
        "bower_components",
        "vendor",
        "vendors",
        "third_party",
        "third-party",
        "deps",
        "dependencies",
        "site-packages",
        "dist",
        "build",
        "target",
        "coverage",
        "__pycache__",
        "__pypackages__",
        "venv",
        "env",
        "virtualenv",
        ".venv",
        ".tox",
        ".nox",
        ".eggs",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".cache",
        "pods",
        "carthage",
        "deriveddata",
        ".gradle",
        ".idea",
    }
)
_DEPENDENCY_SUFFIXES = (".egg-info", ".dist-info")

# Skip likely secret stores/key material, without skipping ordinary source
# files merely because their names contain words like "config" or "auth".
_SENSITIVE_EXACT = frozenset(
    {
        "netrc",
        "npmrc",
        "pypirc",
        "known_hosts",
        "authorized_keys",
        "credential",
        "credentials",
        "secret",
        "secrets",
        "token",
        "tokens",
        "password",
        "passwd",
        "service-account",
        "service_account",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        "id_ecdsa_sk",
        "id_ed25519_sk",
    }
)
_SENSITIVE_PREFIXES = ("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519")
_SENSITIVE_SUFFIXES = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".keystore",
    ".kdbx",
    ".gpg",
    ".asc",
    ".ppk",
)
_SENSITIVE_WORD_RE = re.compile(
    r"(?<![a-z0-9])(?:credentials?|secrets?|sensitive|tokens?|passwords?|passwd|"
    r"passphrase|api[_-]?keys?|access[_-]?keys?|private[_-]?keys?|"
    r"service[_-]?accounts?)(?![a-z0-9])"
)

# Bind the original functions so capability checks still describe the running
# interpreter even if a test wraps os.open/os.stat for race simulation.
_ORIGINAL_OS_OPEN = os.open
_ORIGINAL_OS_STAT = os.stat
_ORIGINAL_OS_SCANDIR = os.scandir


class _Stopped(Exception):
    """Internal fail-closed stop; text is a safe, fixed summary."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _DisallowedJSONConstant(ValueError):
    """Raised for NaN/Infinity, which are not standard JSON numbers."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.name = name


def _result(
    command: str,
    ok: bool,
    executed: bool,
    reason: str,
    files_checked: int,
) -> dict[str, object]:
    return {
        "command": command,
        "ok": bool(ok),
        "executed": bool(executed),
        "reason": one_line(reason, MAX_REASON_CHARS),
        "files_checked": max(0, int(files_checked)),
    }


def _echo_command(command: object) -> str:
    if isinstance(command, str):
        return one_line(command, _MAX_ECHO_CHARS)
    return ""


def _cancel_requested(cancel_event: object) -> bool:
    try:
        return bool(cancel_event.is_set())  # type: ignore[attr-defined]
    except Exception:
        # An unreadable cancellation signal must fail closed.
        return True


def _platform_safety_problem() -> str | None:
    """Return why this platform cannot safely scan, or None when usable."""
    if os.name != "posix":
        return "仅支持具备 POSIX 安全目录遍历能力的平台"
    for flag in ("O_NOFOLLOW", "O_DIRECTORY", "O_NONBLOCK"):
        if not hasattr(os, flag):
            return f"缺少 open 标志 {flag}"
    if not hasattr(os, "fstat"):
        return "缺少 fstat"
    supports_dir_fd = getattr(os, "supports_dir_fd", ())
    if (
        _ORIGINAL_OS_OPEN not in supports_dir_fd
        or _ORIGINAL_OS_STAT not in supports_dir_fd
    ):
        return "缺少 dir_fd 安全遍历支持"
    supports_fd = getattr(os, "supports_fd", ())
    if _ORIGINAL_OS_SCANDIR not in supports_fd:
        return "scandir 不支持目录描述符"
    return None


def _is_link_or_reparse(info: os.stat_result) -> bool:
    if stat.S_ISLNK(info.st_mode):
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attributes & reparse)


def _dir_flags() -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    flags |= getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    return flags


def _file_flags() -> int:
    flags = os.O_RDONLY | os.O_NOFOLLOW
    flags |= getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    return flags


def _fingerprint(info: os.stat_result) -> tuple[int, ...]:
    mtime_ns = getattr(info, "st_mtime_ns", int(info.st_mtime * 1_000_000_000))
    ctime_ns = getattr(info, "st_ctime_ns", int(info.st_ctime * 1_000_000_000))
    return (
        info.st_dev,
        info.st_ino,
        stat.S_IFMT(info.st_mode),
        info.st_size,
        mtime_ns,
        ctime_ns,
        info.st_nlink,
    )


def _display_name(name: str) -> str:
    cleaned = "".join(
        "?" if (ord(ch) < 32 or ord(ch) == 127) else ch for ch in name
    )
    return cleaned.encode("utf-8", "backslashreplace").decode("utf-8")


def _display_rel(parts: tuple[str, ...]) -> str:
    if not parts:
        return "."
    text = "/".join(_display_name(part) for part in parts)
    if len(text) > _MAX_DISPLAY_REL_CHARS:
        head = 140
        tail = 140
        text = text[:head] + "…" + text[-tail:]
    return text


def _valid_entry_name(name: object) -> bool:
    if not isinstance(name, str) or not name or name in (".", ".."):
        return False
    if "/" in name or "\x00" in name:
        return False
    if os.sep and os.sep in name:
        return False
    if os.altsep and os.altsep in name:
        return False
    return True


def _is_sensitive_name(name: str) -> bool:
    low = name.casefold()
    base = low
    for extension in _KNOWN_EXTENSIONS:
        if low.endswith(extension):
            base = low[: -len(extension)]
            break
    if low in _SENSITIVE_EXACT or base in _SENSITIVE_EXACT:
        return True
    if low.endswith(_SENSITIVE_SUFFIXES):
        return True
    if base.startswith(_SENSITIVE_PREFIXES):
        return True
    return bool(_SENSITIVE_WORD_RE.search(base))


def _matches_target(command: str, name: str) -> bool:
    low = name.casefold()
    if command == "builtin:python-syntax":
        return low.endswith(_PYTHON_EXTENSIONS)
    if command == "builtin:json":
        return low.endswith(_JSON_EXTENSIONS)
    if command == "builtin:toml":
        return low.endswith(_TOML_EXTENSIONS)
    if command == "builtin:conflicts":
        return low in _CONFLICT_FILENAMES or low.endswith(_CONFLICT_EXTENSIONS)
    return False


def _resolve_cwd(cwd: object) -> Path | None:
    try:
        raw = os.fspath(cwd)  # type: ignore[arg-type]
    except TypeError:
        return None
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        return None
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    try:
        info = os.lstat(resolved)
    except OSError:
        return None
    if _is_link_or_reparse(info) or not stat.S_ISDIR(info.st_mode):
        return None
    return resolved


def _open_anchored_root(resolved: Path) -> tuple[int | None, str | None]:
    """Open the validated root by walking from / with O_NOFOLLOW components."""
    try:
        before = os.lstat(resolved)
    except OSError:
        return None, "工作目录在检查前不可用"
    if _is_link_or_reparse(before) or not stat.S_ISDIR(before.st_mode):
        return None, "工作目录不是安全的普通目录"

    flags = _dir_flags()
    try:
        fd = os.open("/", flags)
    except OSError:
        return None, "无法打开文件系统根目录"

    try:
        parts = resolved.parts
        if parts and parts[0] == os.sep:
            parts = parts[1:]
        for part in parts:
            if not part or part in (".", "..") or "/" in part or "\x00" in part:
                raise OSError("unsafe component")
            nxt = os.open(part, flags, dir_fd=fd)
            try:
                os.close(fd)
            except OSError:
                pass
            fd = nxt
        after = os.fstat(fd)
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        return None, "工作目录路径包含链接、已变化或无法安全打开"
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        return None, "工作目录路径无法安全打开"

    if not stat.S_ISDIR(after.st_mode) or (
        (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino)
    ):
        try:
            os.close(fd)
        except OSError:
            pass
        return None, "工作目录在检查前发生变化"
    return fd, None


def _line_from_bytes(data: bytes, offset: object) -> int:
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        return 1
    safe_offset = min(offset, len(data))
    return max(1, data.count(b"\n", 0, safe_offset) + 1)


def _safe_lineno(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _python_syntax(data: bytes) -> tuple[bool, int, str]:
    try:
        # AST parsing alone accepts return/break outside valid scopes.
        # Discard the code object immediately; never import or execute it.
        compile(data, "<static-check>", "exec", dont_inherit=True, optimize=0)
        return True, 0, ""
    except SyntaxError as exc:
        lineno = _safe_lineno(getattr(exc, "lineno", None))
        if lineno is None:
            nul = data.find(b"\x00")
            lineno = _line_from_bytes(data, nul if nul >= 0 else 0)
        return False, lineno, "Python 语法错误"
    except UnicodeError as exc:
        return (
            False,
            _line_from_bytes(data, getattr(exc, "start", None)),
            "Python 源码编码错误",
        )
    except (ValueError, RecursionError, MemoryError):
        nul = data.find(b"\x00")
        line = _line_from_bytes(data, nul) if nul >= 0 else 1
        return False, line, "Python 语法错误"
    except Exception:
        return False, 1, "Python 静态解析失败"


def _reject_json_constant(name: str) -> object:
    raise _DisallowedJSONConstant(name)


def _json_constant_line(data: bytes, name: str) -> int:
    detect_encoding = getattr(json, "detect_encoding", None)
    if not callable(detect_encoding):
        return 1
    try:
        encoding = detect_encoding(data)
        text = data.decode(encoding, errors="replace")
    except Exception:
        return 1
    # Ignore literal spellings inside quoted keys and string values.
    quoted = escaped = False
    line = 1
    for index, char in enumerate(text):
        if char == "\n":
            line += 1
        if escaped:
            escaped = False
        elif quoted and char == "\\":
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif not quoted and text.startswith(name, index):
            return line
    return 1


def _json_syntax(data: bytes) -> tuple[bool, int, str]:
    try:
        json.loads(data, parse_constant=_reject_json_constant)
        return True, 0, ""
    except _DisallowedJSONConstant as exc:
        return False, _json_constant_line(data, exc.name), "JSON 非标准数值"
    except json.JSONDecodeError as exc:
        return (
            False,
            _safe_lineno(getattr(exc, "lineno", None)) or 1,
            "JSON 语法错误",
        )
    except UnicodeError as exc:
        return (
            False,
            _line_from_bytes(data, getattr(exc, "start", None)),
            "JSON 编码错误",
        )
    except (RecursionError, MemoryError):
        return False, 1, "JSON 语法错误"
    except ValueError:
        return False, 1, "JSON 语法错误"
    except Exception:
        return False, 1, "JSON 静态解析失败"


def _toml_syntax(data: bytes) -> tuple[bool, int, str]:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        return (
            False,
            _line_from_bytes(data, getattr(exc, "start", None)),
            "TOML 编码错误",
        )
    except UnicodeError:
        return False, 1, "TOML 编码错误"
    try:
        tomllib.loads(text)
        return True, 0, ""
    except tomllib.TOMLDecodeError as exc:
        lineno = _safe_lineno(getattr(exc, "lineno", None))
        if lineno is None:
            lineno = _line_from_bytes(data, getattr(exc, "pos", None))
        return False, lineno, "TOML 语法错误"
    except (RecursionError, MemoryError, ValueError):
        return False, 1, "TOML 语法错误"
    except Exception:
        return False, 1, "TOML 静态解析失败"


def _conflicts(data: bytes) -> tuple[bool, int, str]:
    match = _CONFLICT_MARKER_RE.search(data)
    if match is None:
        return True, 0, ""
    return False, _line_from_bytes(data, match.start()), "Git 冲突标记"


def _is_binary(data: bytes) -> bool:
    return b"\x00" in data or data.startswith(_BINARY_SIGNATURES)


class _Checker:
    def __init__(
        self,
        command: str,
        command_echo: str,
        cancel_event: object,
        deadline: float,
    ) -> None:
        self.command = command
        self.command_echo = command_echo
        self.cancel_event = cancel_event
        self.deadline = deadline
        self.files_checked = 0
        self.entries_seen = 0
        self.bytes_read = 0
        self.failure_total = 0
        self.failures: list[tuple[str, int, str]] = []

    def tick(self) -> None:
        if _cancel_requested(self.cancel_event):
            raise _Stopped("已取消，静态检查未完成（不通过）")
        try:
            now = time.monotonic()
        except Exception:
            raise _Stopped("时间源不可用，已中止（不通过）")
        if now >= self.deadline:
            raise _Stopped("超过静态检查时间上限，未完成（不通过）")

    def scan(self, root_fd: int) -> None:
        self._walk(root_fd, (), 0)

    def _walk(
        self,
        dir_fd: int,
        parts: tuple[str, ...],
        depth: int,
    ) -> None:
        self.tick()
        try:
            dir_before = os.fstat(dir_fd)
        except OSError:
            raise _Stopped("无法验证目录状态，已中止（不通过）")
        if not stat.S_ISDIR(dir_before.st_mode):
            raise _Stopped("目录类型异常，已中止（不通过）")

        names: list[str] = []
        try:
            with os.scandir(dir_fd) as iterator:
                for entry in iterator:
                    self.tick()
                    self.entries_seen += 1
                    if self.entries_seen > max(0, int(MAX_ENTRIES)):
                        raise _Stopped("目录项数量超过上限，未完成（不通过）")
                    name = entry.name
                    if not _valid_entry_name(name):
                        raise _Stopped("目录项名称不安全，已中止（不通过）")
                    names.append(name)
        except _Stopped:
            raise
        except OSError:
            raise _Stopped(
                f"无法读取目录，已中止（{_display_rel(parts)}）"
            )

        names.sort()
        max_depth = max(0, int(MAX_DEPTH))
        for name in names:
            self.tick()
            if name.startswith("."):
                continue
            if _is_sensitive_name(name):
                continue
            rel_parts = parts + (name,)
            rel = _display_rel(rel_parts)
            try:
                info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                raise _Stopped(f"文件在检查期间消失，已中止（{rel}）")
            except OSError:
                raise _Stopped(f"无法安全检查文件状态，已中止（{rel}）")
            if _is_link_or_reparse(info):
                continue
            if stat.S_ISDIR(info.st_mode):
                low = name.casefold()
                if low in _DEPENDENCY_DIRS or low.endswith(_DEPENDENCY_SUFFIXES):
                    continue
                if depth + 1 > max_depth:
                    raise _Stopped(f"目录深度超过上限，未完成（{rel}）")
                self._walk_subdir(dir_fd, name, info, rel_parts, rel, depth)
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            if info.st_nlink > 1:
                # Hard links are skipped as links, so they cannot alias files
                # outside the project.
                continue
            if not _matches_target(self.command, name):
                continue
            self._check_file(dir_fd, name, info, rel)

        self.tick()
        try:
            dir_after = os.fstat(dir_fd)
        except OSError:
            raise _Stopped(
                f"无法确认目录状态，已中止（{_display_rel(parts)}）"
            )
        if _fingerprint(dir_before) != _fingerprint(dir_after):
            raise _Stopped(
                f"目录在检查期间发生变化，已中止（{_display_rel(parts)}）"
            )

    def _walk_subdir(
        self,
        dir_fd: int,
        name: str,
        before: os.stat_result,
        rel_parts: tuple[str, ...],
        rel: str,
        depth: int,
    ) -> None:
        try:
            child_fd = os.open(name, _dir_flags(), dir_fd=dir_fd)
        except OSError:
            raise _Stopped(f"目录在检查期间变化或无法安全打开，已中止（{rel}）")
        try:
            try:
                opened = os.fstat(child_fd)
            except OSError:
                raise _Stopped(f"无法验证目录状态，已中止（{rel}）")
            if (
                not stat.S_ISDIR(opened.st_mode)
                or _fingerprint(before) != _fingerprint(opened)
            ):
                raise _Stopped(f"目录在检查期间发生变化，已中止（{rel}）")
            self._walk(child_fd, rel_parts, depth + 1)
        finally:
            try:
                os.close(child_fd)
            except OSError:
                pass

        try:
            after = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            raise _Stopped(f"目录在检查期间发生变化，已中止（{rel}）")
        if not stat.S_ISDIR(after.st_mode) or (
            (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino)
        ):
            raise _Stopped(f"目录在检查期间发生变化，已中止（{rel}）")

    def _read_regular_file(
        self,
        dir_fd: int,
        name: str,
        before: os.stat_result,
        rel: str,
    ) -> bytes:
        max_bytes = max(0, int(MAX_FILE_BYTES))
        try:
            fd = os.open(name, _file_flags(), dir_fd=dir_fd)
        except OSError:
            raise _Stopped(f"文件在检查期间变化或无法安全打开，已中止（{rel}）")
        try:
            try:
                opened = os.fstat(fd)
            except OSError:
                raise _Stopped(f"无法验证文件状态，已中止（{rel}）")
            if not stat.S_ISREG(opened.st_mode) or opened.st_nlink > 1:
                raise _Stopped(f"文件在检查期间发生变化，已中止（{rel}）")
            if _fingerprint(before) != _fingerprint(opened):
                raise _Stopped(f"文件在检查期间发生变化，已中止（{rel}）")
            if opened.st_size > max_bytes:
                raise _Stopped(f"文件超过大小上限，已中止（{rel}）")

            chunks: list[bytes] = []
            total = 0
            while True:
                self.tick()
                try:
                    chunk = os.read(
                        fd, min(_READ_CHUNK, max_bytes + 1 - total)
                    )
                except OSError:
                    raise _Stopped(f"读取文件失败，已中止（{rel}）")
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise _Stopped(f"文件超过大小上限，已中止（{rel}）")
                chunks.append(chunk)

            try:
                ended = os.fstat(fd)
            except OSError:
                raise _Stopped(f"无法确认文件状态，已中止（{rel}）")
            if _fingerprint(before) != _fingerprint(ended) or (
                total != before.st_size
            ):
                raise _Stopped(f"文件在检查期间发生变化，已中止（{rel}）")
            return b"".join(chunks)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass

    def _check_file(
        self,
        dir_fd: int,
        name: str,
        before: os.stat_result,
        rel: str,
    ) -> None:
        max_files = max(0, int(MAX_FILES))
        if self.files_checked >= max_files:
            raise _Stopped("文件数量超过上限，未完成（不通过）")
        max_file_bytes = max(0, int(MAX_FILE_BYTES))
        if before.st_size > max_file_bytes:
            raise _Stopped(f"文件超过大小上限，已中止（{rel}）")
        max_total_bytes = max(0, int(MAX_TOTAL_BYTES))
        if self.bytes_read + before.st_size > max_total_bytes:
            raise _Stopped("读取总量超过上限，未完成（不通过）")

        data = self._read_regular_file(dir_fd, name, before, rel)
        self.bytes_read += len(data)

        self.tick()
        binary = self.command == "builtin:conflicts" and _is_binary(data)
        if binary:
            ok, line, message = True, 0, ""
        elif self.command == "builtin:python-syntax":
            ok, line, message = _python_syntax(data)
        elif self.command == "builtin:json":
            ok, line, message = _json_syntax(data)
        elif self.command == "builtin:toml":
            ok, line, message = _toml_syntax(data)
        else:
            ok, line, message = _conflicts(data)
        self.tick()

        try:
            after = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            raise _Stopped(f"文件在检查期间发生变化，已中止（{rel}）")
        if not stat.S_ISREG(after.st_mode) or (
            _fingerprint(before) != _fingerprint(after)
        ):
            raise _Stopped(f"文件在检查期间发生变化，已中止（{rel}）")

        if binary:
            return
        self.files_checked += 1
        if not ok:
            self.failure_total += 1
            if len(self.failures) < _MAX_REPORTED_ERRORS:
                self.failures.append((rel, line, message))

    def finish(self) -> dict[str, object]:
        if self.failure_total:
            details = "、".join(
                f"{rel}:{line}（{message}）"
                for rel, line, message in self.failures
            )
            remaining = self.failure_total - len(self.failures)
            if remaining > 0:
                details += f"；另有 {remaining} 个错误"
            return _result(
                self.command_echo,
                False,
                True,
                f"静态检查失败：{details}",
                self.files_checked,
            )
        if self.files_checked == 0:
            return _result(
                self.command_echo,
                False,
                True,
                "未发现可检查的目标文件（空样本不通过）",
                0,
            )
        kinds = {
            "builtin:python-syntax": "Python",
            "builtin:json": "JSON",
            "builtin:toml": "TOML",
            "builtin:conflicts": "源码/配置",
        }
        kind = kinds.get(self.command, "静态")
        return _result(
            self.command_echo,
            True,
            True,
            f"通过：静态检查 {self.files_checked} 个 {kind} 文件（未执行项目代码）",
            self.files_checked,
        )


def run_static(
    command: object,
    cwd: object,
    cancel_event: object,
) -> dict[str, object]:
    """Run one fixed built-in static check without executing project code."""
    command_echo = _echo_command(command)
    if type(command) is not str or command not in _SUPPORTED_SET:
        return _result(
            command_echo,
            False,
            False,
            "拒绝执行：仅支持内置静态验收 "
            + "、".join(SUPPORTED_CHECKS),
            0,
        )

    problem = _platform_safety_problem()
    if problem is not None:
        return _result(
            command_echo,
            False,
            False,
            f"拒绝执行：平台安全能力不足（{problem}）",
            0,
        )

    if not callable(getattr(cancel_event, "is_set", None)):
        return _result(
            command_echo,
            False,
            False,
            "拒绝执行：取消信号无效",
            0,
        )
    if _cancel_requested(cancel_event):
        return _result(
            command_echo,
            False,
            False,
            "已取消，未执行静态检查（不通过）",
            0,
        )

    resolved = _resolve_cwd(cwd)
    if resolved is None:
        return _result(
            command_echo,
            False,
            False,
            "拒绝执行：工作目录无效（必须是已存在的绝对目录）",
            0,
        )

    try:
        started = time.monotonic()
    except Exception:
        return _result(
            command_echo,
            False,
            False,
            "拒绝执行：时间源不可用",
            0,
        )

    root_fd, problem = _open_anchored_root(resolved)
    if root_fd is None:
        return _result(
            command_echo,
            False,
            False,
            f"拒绝执行：{problem}",
            0,
        )

    try:
        raw_limit = TIME_LIMIT_S
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, (int, float)):
            limit = 0.0
        else:
            limit = max(0.0, float(raw_limit))
        deadline = started + limit
    except (TypeError, ValueError, OverflowError):
        deadline = started

    checker = _Checker(command, command_echo, cancel_event, deadline)
    try:
        checker.scan(root_fd)
    except _Stopped as exc:
        return _result(
            command_echo,
            False,
            True,
            exc.reason,
            checker.files_checked,
        )
    except Exception:
        # Never expose exception text: it may contain paths or source details.
        return _result(
            command_echo,
            False,
            True,
            "静态检查异常中止（不通过）",
            checker.files_checked,
        )
    finally:
        try:
            os.close(root_fd)
        except OSError:
            pass
    return checker.finish()
