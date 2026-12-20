"""Model/effort discovery and validation helpers.

Models and thinking-effort levels are discovered from the configured CLI's
``--help`` output.  Nothing here reads user configuration, credentials, or
talks to a model: help is a short-lived local subprocess whose stdout is parsed
and discarded.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import time
from typing import Any, Sequence

DEFAULT_MODEL = "deepseek-v4.1-flash"
DEFAULT_EFFORT_LEVELS = ("minimal", "low", "medium", "high", "xhigh", "max")

MODEL_VALUE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}$")
EFFORT_VALUE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")

_MODEL_TOKEN = r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}"
_EFFORT_TOKEN = r"[a-z][a-z0-9_-]{0,31}"
_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_MODELS_HEADER_RE = re.compile(
    r"^\s*(?:(?:available|supported|valid|listed|built-?in)\s+)?models?\s*(?::\s*(.*))?$",
    re.IGNORECASE,
)
_EFFORTS_HEADER_RE = re.compile(
    r"^\s*(?:(?:available|supported|valid|thinking)\s+)?efforts?(?:\s+levels?)?\s*(?::\s*(.*))?$",
    re.IGNORECASE,
)
_MODEL_OPTION_RE = re.compile(r"(?:^|\s)--model(?:\s|=|$)")
_EFFORT_OPTION_RE = re.compile(r"(?:^|\s)--effort(?:\s|=|$)")
_DEFAULT_MODEL_RE = re.compile(
    rf"(?:default(?:\s+model)?|model\s+default)\s*[:=]\s*({_MODEL_TOKEN})",
    re.IGNORECASE,
)
_DEFAULT_EFFORT_RE = re.compile(
    rf"(?:default(?:\s+effort)?|effort\s+default)\s*[:=]\s*({_EFFORT_TOKEN})",
    re.IGNORECASE,
)
_OPTION_DECL_RE = re.compile(
    r"^\s*(?:-[A-Za-z0-9](?:,\s*|\s+))?(--[A-Za-z][A-Za-z0-9-]*)(?=\s|=|,|$)"
)
_DEFAULT_SUFFIX_RE = re.compile(r"\(\s*default\b[^)]*\)", re.IGNORECASE)
_BRACKET_GROUP_RE = re.compile(r"\(([^()]*)\)|\[([^\[\]]*)\]|\{([^{}]*)\}")
_BOOLEAN_LITERALS = frozenset({"true", "false", "yes", "no", "on", "off", "0", "1", "none", "null"})
_STOP_WORDS = frozenset(
    {
        "an",
        "and",
        "are",
        "available",
        "builtin",
        "built",
        "choice",
        "choices",
        "default",
        "defaults",
        "effort",
        "enum",
        "for",
        "from",
        "id",
        "in",
        "level",
        "levels",
        "list",
        "model",
        "models",
        "new",
        "of",
        "one",
        "option",
        "options",
        "or",
        "set",
        "session",
        "supported",
        "the",
        "thinking",
        "this",
        "to",
        "use",
        "using",
        "valid",
        "value",
        "values",
        "with",
    }
)


def validate_model_value(value: Any, *, field: str = "model") -> str:
    """Validate a caller/config model id without accepting flag-like input."""
    if not isinstance(value, str):
        raise ValueError(f"{field} 必须是字符串")
    if value != value.strip() or not value:
        raise ValueError(f"{field} 不能为空或带首尾空白")
    if len(value) > 128 or not MODEL_VALUE_RE.fullmatch(value):
        raise ValueError(f"{field} 格式无效（仅允许字母数字 . _ : / @ + -，且不能以 - 开头）")
    return value


def validate_effort_value(value: Any, *, field: str = "effort") -> str:
    """Validate a thinking-effort value token."""
    if not isinstance(value, str):
        raise ValueError(f"{field} 必须是字符串")
    if value != value.strip() or not value:
        raise ValueError(f"{field} 不能为空或带首尾空白")
    if len(value) > 32 or not EFFORT_VALUE_RE.fullmatch(value):
        raise ValueError(f"{field} 格式无效（仅允许小写字母、数字、_、-，且以字母开头）")
    return value


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _split_candidates(text: str) -> list[str]:
    cleaned = text.strip().strip("`").strip()
    parts = re.split(r"\s*(?:,|\||;|\bor\b)\s*", cleaned, flags=re.IGNORECASE)
    expanded: list[str] = []
    for part in parts:
        token = part.strip().strip("`'\"()[]{}<>.:,;")
        if not token:
            continue
        # Some help texts present whitespace-separated values inside braces.
        if " " in token and not any(ch in token for ch in ",|;"):
            words = token.split()
            if all(re.fullmatch(r"[\w.:/@+-]+", word) for word in words):
                expanded.extend(words)
                continue
        expanded.append(token)
    return expanded


def _extract_models_from_text(text: str) -> list[str]:
    models: list[str] = []
    for token in _split_candidates(text):
        if re.fullmatch(_MODEL_TOKEN, token) and token.lower() not in _STOP_WORDS:
            models.append(token)
    return _dedupe(models)


def _extract_efforts_from_text(text: str) -> list[str]:
    efforts: list[str] = []
    for token in _split_candidates(text):
        if re.fullmatch(_EFFORT_TOKEN, token) and token.lower() not in _STOP_WORDS:
            efforts.append(token)
    return _dedupe(efforts)


def _usable_default(value: str) -> bool:
    low = value.lower()
    return low not in _STOP_WORDS and low not in _BOOLEAN_LITERALS


def _extract_default_from_text(text: str, flavor: str) -> str | None:
    """Extract a model/effort default from an isolated line or option segment.

    Boolean defaults such as ``(default: false)`` belong to unrelated flags
    and must never be mistaken for a model id or an effort level.
    """
    token = _MODEL_TOKEN if flavor == "model" else _EFFORT_TOKEN
    pattern = re.compile(
        rf"(?:\bdefault(?:\s+{flavor})?|\b{flavor}\s+default)"
        rf"\s*[:=]\s*[\"']?({token})[\"']?",
        re.IGNORECASE,
    )
    for match in pattern.finditer(text):
        candidate = match.group(1)
        if flavor == "model":
            candidate = candidate.rstrip(":.,;")
        if _usable_default(candidate):
            return candidate
    return None


def _mentions_default(text: str) -> bool:
    pattern = re.compile(
        r"\bdefault\b(?:\s*[:=]\s*[\"']?([A-Za-z0-9._:/@+-]+))?",
        re.IGNORECASE,
    )
    for match in pattern.finditer(text):
        value = match.group(1)
        if value is not None and value.lower() in _BOOLEAN_LITERALS:
            continue
        return True
    return False


def _split_option_segments(line: str) -> list[tuple[str, str]]:
    """Return the true option declaration at the start of a help line.

    Flags merely mentioned inside another option's description (for example
    ``--context-window ... (when combined with --model, ...)``) are prose, not
    option declarations, and must not start a new option segment.
    """
    match = _OPTION_DECL_RE.match(line)
    if not match:
        return []
    return [(match.group(1), line[match.start(1) :].rstrip())]


def _choice_fragment(line: str) -> str | None:
    """Return a value list embedded in an option line, if clearly present."""
    cleaned = _DEFAULT_SUFFIX_RE.sub(" ", line)
    # Prefer a parenthesized/bracketed value list such as
    # "Currently supported: (hy4std, deepseek-v4.1-flash)".
    for match in _BRACKET_GROUP_RE.finditer(cleaned):
        inner = next((group for group in match.groups() if group is not None), "").strip()
        if not inner or re.match(r"^\s*default\b", inner, re.IGNORECASE):
            continue
        if re.search(r"[,|]|\bor\b", inner, re.IGNORECASE):
            inner = re.sub(
                r"^(?:choices?|values?|available|supported|options?|one\s+of|enum)\s*[:=]\s*",
                "",
                inner,
                flags=re.IGNORECASE,
            ).strip()
            return inner
    match = re.search(
        r"(?:choices?|values?|available|supported|options?|one\s+of|enum)\s*[:=]\s*(.+)",
        cleaned,
        flags=re.IGNORECASE,
    )
    if match:
        return match.group(1).strip()
    return None


def _clean_help_lines(text: str) -> list[str]:
    text = _ANSI_RE.sub("", text).replace("\r\n", "\n").replace("\r", "\n")
    return text.split("\n")


def parse_cli_help(text: str) -> dict[str, Any]:
    """Parse models, efforts and defaults from CLI ``--help`` text."""
    if not isinstance(text, str):
        text = ""
    lines = _clean_help_lines(text)
    models: list[str] = []
    efforts: list[str] = []
    default_model: str | None = None
    default_effort: str | None = None

    options_block_started = False

    for index, raw_line in enumerate(lines):
        line = raw_line.rstrip()
        stripped = line.strip()
        if not stripped:
            continue

        segments = _split_option_segments(line)
        if not segments:
            # Global default declarations, e.g. "Default model: x".  Option
            # lines are parsed per-segment below so another flag's
            # "(default: false)" cannot leak into model/effort defaults.
            if re.match(
                r"^\s*(?:default\s+(?:model|effort)|(?:model|effort)\s+default)\s*[:=]",
                line,
                flags=re.IGNORECASE,
            ):
                candidate = _extract_default_from_text(line, "model")
                if candidate is not None:
                    default_model = candidate
                candidate = _extract_default_from_text(line, "effort")
                if candidate is not None:
                    default_effort = candidate

        # Section style: "Available models:\n  model-a  desc\n ...".
        header = _MODELS_HEADER_RE.match(line)
        if header and not stripped.startswith("-"):
            tail = (header.group(1) or "").strip()
            if tail:
                models.extend(_extract_models_from_text(tail))
            else:
                for follow in lines[index + 1 :]:
                    follow_stripped = follow.strip()
                    if not follow_stripped:
                        break
                    if _MODELS_HEADER_RE.match(follow) or _EFFORTS_HEADER_RE.match(follow):
                        break
                    if re.match(r"^\s*-{1,2}[A-Za-z]", follow):
                        break
                    if follow.rstrip().endswith(":") and not follow_stripped.startswith(("-", "*", "•")):
                        break
                    item = follow_stripped.lstrip("-*• ").strip()
                    if not item:
                        continue
                    first = item.split()[0].strip("`'\"(),;:")
                    if re.fullmatch(_MODEL_TOKEN, first) and first.lower() not in _STOP_WORDS:
                        models.append(first)
                        if _mentions_default(item):
                            default_model = default_model or first
            continue

        header = _EFFORTS_HEADER_RE.match(line)
        if header and not stripped.startswith("-"):
            tail = (header.group(1) or "").strip()
            if tail:
                efforts.extend(_extract_efforts_from_text(tail))
            else:
                for follow in lines[index + 1 :]:
                    follow_stripped = follow.strip()
                    if not follow_stripped:
                        break
                    if _MODELS_HEADER_RE.match(follow) or _EFFORTS_HEADER_RE.match(follow):
                        break
                    if re.match(r"^\s*-{1,2}[A-Za-z]", follow):
                        break
                    if follow.rstrip().endswith(":") and not follow_stripped.startswith(("-", "*", "•")):
                        break
                    item = follow_stripped.lstrip("-*• ").strip()
                    if not item:
                        continue
                    first = item.split()[0].strip("`'\"(),;:")
                    if re.fullmatch(_EFFORT_TOKEN, first) and first.lower() not in _STOP_WORDS:
                        efforts.append(first)
            continue

        if stripped.startswith("-") and re.match(r"^\s*-{1,2}", line):
            options_block_started = True
            for flag_name, segment in segments:
                if flag_name == "--model":
                    fragment = _choice_fragment(segment)
                    if fragment:
                        models.extend(_extract_models_from_text(fragment))
                    candidate = _extract_default_from_text(segment, "model")
                    if candidate is not None:
                        default_model = default_model or candidate
                elif flag_name == "--effort":
                    fragment = _choice_fragment(segment)
                    if fragment:
                        efforts.extend(_extract_efforts_from_text(fragment))
                    else:
                        # Handles descriptions like
                        # "Thinking effort for a new session: minimal, low, ..., or max".
                        cleaned_segment = _DEFAULT_SUFFIX_RE.sub(" ", segment)
                        match = re.search(r":\s*(.+)$", cleaned_segment)
                        if match:
                            tail = match.group(1)
                            if "," in tail or re.search(r"\bor\b", tail, flags=re.IGNORECASE):
                                efforts.extend(_extract_efforts_from_text(tail))
                    candidate = _extract_default_from_text(segment, "effort")
                    if candidate is not None:
                        default_effort = default_effort or candidate

    models = _dedupe(models)
    efforts = _dedupe(efforts)
    if default_model and not _usable_default(default_model):
        default_model = None
    if default_effort and not _usable_default(default_effort):
        default_effort = None
    return {
        "models": models,
        "efforts": efforts,
        "default_model": default_model,
        "default_effort": default_effort,
        "options_block": options_block_started,
    }


def _terminate_process(proc: subprocess.Popen[bytes], grace_s: float = 0.5) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name != "nt":
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except OSError:
            pass
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.02)
    if proc.poll() is not None:
        return
    try:
        if os.name != "nt":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=1.0)
    except Exception:
        pass


def run_help(argv: Sequence[str], *, cwd: str, timeout_s: float) -> dict[str, Any]:
    """Run ``<cli> --help`` with a hard timeout and process-tree cleanup."""
    started = time.monotonic()
    if not argv:
        return {
            "ok": False,
            "models": [],
            "efforts": [],
            "default_model": None,
            "default_effort": None,
            "error": {"code": "model_discovery_failed", "message": "缺少 CLI 可执行文件"},
            "elapsed_ms": 0,
        }
    kwargs: dict[str, Any] = dict(
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        close_fds=True,
    )
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(list(argv), **kwargs)
    except FileNotFoundError:
        return {
            "ok": False,
            "models": [],
            "efforts": [],
            "default_model": None,
            "default_effort": None,
            "error": {
                "code": "model_discovery_failed",
                "message": f"CLI --help 无法启动，可执行文件不存在: {argv[0]}",
            },
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
    except PermissionError:
        return {
            "ok": False,
            "models": [],
            "efforts": [],
            "default_model": None,
            "default_effort": None,
            "error": {
                "code": "model_discovery_failed",
                "message": f"CLI --help 无法启动，没有执行权限: {argv[0]}",
            },
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
    except OSError as exc:
        return {
            "ok": False,
            "models": [],
            "efforts": [],
            "default_model": None,
            "default_effort": None,
            "error": {
                "code": "model_discovery_failed",
                "message": f"CLI --help 无法启动: {exc.__class__.__name__}",
            },
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=max(0.01, timeout_s))
    except subprocess.TimeoutExpired:
        timed_out = True
        _terminate_process(proc)
        try:
            stdout, stderr = proc.communicate(timeout=1.0)
        except Exception:
            stdout, stderr = b"", b""
    except Exception as exc:
        _terminate_process(proc)
        return {
            "ok": False,
            "models": [],
            "efforts": [],
            "default_model": None,
            "default_effort": None,
            "error": {
                "code": "model_discovery_failed",
                "message": f"CLI --help 执行失败: {exc.__class__.__name__}",
            },
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
    elapsed_ms = int((time.monotonic() - started) * 1000)
    if timed_out:
        return {
            "ok": False,
            "models": [],
            "efforts": [],
            "default_model": None,
            "default_effort": None,
            "error": {
                "code": "model_discovery_failed",
                "message": f"CLI --help 超时（{timeout_s:g}s），已终止子进程",
            },
            "elapsed_ms": elapsed_ms,
        }
    out_text = (stdout or b"").decode("utf-8", errors="replace")
    err_text = (stderr or b"").decode("utf-8", errors="replace")
    if proc.returncode != 0:
        hint = ""
        for line in err_text.splitlines():
            if line.strip():
                hint = line.strip()[:160]
                break
        message = f"CLI --help 退出码 {proc.returncode}"
        if hint:
            message += f": {hint}"
        return {
            "ok": False,
            "models": [],
            "efforts": [],
            "default_model": None,
            "default_effort": None,
            "error": {"code": "model_discovery_failed", "message": message},
            "elapsed_ms": elapsed_ms,
        }
    parsed = parse_cli_help(out_text)
    parsed["ok"] = True
    parsed["elapsed_ms"] = elapsed_ms
    parsed["help_bytes"] = len(out_text.encode("utf-8"))
    return parsed
