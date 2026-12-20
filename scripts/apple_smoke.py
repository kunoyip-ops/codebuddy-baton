#!/usr/bin/env python3
"""Standalone macOS Apple Container smoke acceptance.

Runs only three fixed, embedded, non-sensitive Python unittest scenarios:
success, intentional failure propagation, and repeated success.  Each
scenario gets a fresh uniquely named container created from a caller-supplied
local immutable sha256 image ID.  There is no pull, network, mount, host
unittest fallback, service start/stop, project-code read, or MCP integration.

This script is intentionally independent of cb_baton and is currently covered
by mocked unit tests only; it has not been run against a live Apple Container
runtime.
"""

from __future__ import annotations

import argparse
import json
import os
if os.name == "posix":
    import pwd
import re
import secrets
import signal
import stat
import subprocess
import sys
from typing import NamedTuple, Sequence

IMAGE_RE = re.compile(r"sha256:[0-9a-f]{64}")
CONTAINER_CANDIDATES = (
    "/usr/local/bin/container",
    "/opt/homebrew/bin/container",
)

PROBE_TIMEOUT_S = 10.0
CREATE_TIMEOUT_S = 30.0
RUN_TIMEOUT_S = 45.0
CLEANUP_TIMEOUT_S = 15.0
MAX_PROBE_STDOUT = 64 * 1024
MAX_PROBE_STDERR = 16 * 1024
MAX_RUN_STDOUT = 8192
MAX_RUN_STDERR = 4096
MAX_CLEANUP_OUTPUT = 2048
MAX_REPORT_BYTES = 4096

# No volume/mount, published port, environment injection, privileged mode, or
# pull-related option is ever passed to create.
CREATE_OPTIONS = (
    "--network",
    "none",
    "--read-only",
    "--user",
    "65534:65534",
    "--workdir",
    "/tmp",
    "--cpus",
    "1",
    "--memory",
    "256M",
)

REPORT_KEYS = frozenset(
    {
        "version",
        "mode",
        "tests_run",
        "failures",
        "errors",
        "skipped",
        "expected_failures",
        "unexpected_successes",
        "ok",
    }
)
COUNT_KEYS = (
    "tests_run",
    "failures",
    "errors",
    "skipped",
    "expected_failures",
    "unexpected_successes",
)


class Context(NamedTuple):
    binary: str
    env: dict[str, str]


class RunResult(NamedTuple):
    returncode: int | None
    stdout: bytes
    stderr: bytes
    error: str | None


class Stage(NamedTuple):
    name: str
    mode: str
    returncode: int
    failures: int
    ok: bool


STAGES = (
    Stage("success", "success", 0, 0, True),
    Stage("intentional_failure", "intentional_failure", 1, 1, False),
    Stage("repeat_success", "success", 0, 0, True),
)


def _trusted_binary(path: str, euid: int) -> bool:
    """Accept only a non-symlinked, non-group/world-writable executable."""
    if not path.startswith("/") or "\x00" in path:
        return False
    parts = [part for part in path.split("/") if part]
    if not parts:
        return False
    current = "/"
    try:
        for part in parts[:-1]:
            current = os.path.join(current, part)
            info = os.lstat(current)
            if not stat.S_ISDIR(info.st_mode):
                return False
            if info.st_uid not in (0, euid) or info.st_mode & 0o022:
                return False
        current = os.path.join(current, parts[-1])
        info = os.lstat(current)
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode):
        return False
    if info.st_uid not in (0, euid) or info.st_mode & 0o022:
        return False
    if euid == 0:
        return bool(info.st_mode & 0o111)
    if info.st_uid == euid:
        return bool(info.st_mode & stat.S_IXUSR)
    return bool(info.st_mode & stat.S_IXOTH)


def _find_trusted_binary(euid: int) -> str | None:
    for path in CONTAINER_CANDIDATES:
        try:
            os.lstat(path)
        except FileNotFoundError:
            continue
        except OSError:
            return None
        return path if _trusted_binary(path, euid) else None
    return None


def _fixed_env(home: str) -> dict[str, str]:
    return {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": home,
        "TMPDIR": "/tmp",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "NO_COLOR": "1",
    }


def _preflight() -> tuple[Context | None, str | None]:
    if os.name != "posix" or sys.platform != "darwin":
        return None, "仅支持 macOS Apple Container"
    getter = getattr(os, "geteuid", None)
    if not callable(getter):
        return None, "平台缺少 POSIX 用户标识"
    euid = getter()
    if type(euid) is not int or euid < 0:
        return None, "无法确认宿主用户"
    if euid == 0:
        return None, "拒绝以 root 运行宿主验收"
    binary = _find_trusted_binary(euid)
    if binary is None:
        return None, "未找到可信的本地 Apple Container CLI"
    try:
        home = pwd.getpwuid(euid).pw_dir
    except Exception:
        return None, "无法读取宿主用户目录"
    if not isinstance(home, str) or not home.startswith("/") or "\x00" in home:
        return None, "宿主用户目录无效"
    return Context(binary=binary, env=_fixed_env(home)), None


def _kill_process_group(proc: object) -> None:
    pid = getattr(proc, "pid", None)
    if isinstance(pid, int) and pid > 1:
        try:
            os.killpg(pid, signal.SIGKILL)
        except Exception:
            pass
    try:
        proc.kill()  # type: ignore[attr-defined]
    except Exception:
        pass


def _run_bounded(
    argv: Sequence[str],
    env: dict[str, str],
    timeout: float,
    stdout_limit: int,
    stderr_limit: int,
) -> RunResult:
    """Run one fixed argv without a shell, with a timeout and bounded output."""
    if timeout <= 0:
        return RunResult(None, b"", b"", "timeout")
    proc = None
    try:
        proc = subprocess.Popen(
            list(argv),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=dict(env),
            shell=False,
            close_fds=True,
            start_new_session=True,
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_process_group(proc)
            try:
                proc.communicate(timeout=2.0)
            except Exception:
                pass
            return RunResult(None, b"", b"", "timeout")
        if len(stdout) > stdout_limit or len(stderr) > stderr_limit:
            return RunResult(None, b"", b"", "output_limit")
        if type(proc.returncode) is not int:
            return RunResult(None, b"", b"", "io")
        return RunResult(proc.returncode, stdout, stderr, None)
    except OSError:
        if proc is not None:
            _kill_process_group(proc)
        return RunResult(None, b"", b"", "spawn")
    except Exception:
        if proc is not None:
            _kill_process_group(proc)
        return RunResult(None, b"", b"", "io")


def _image_id_matches(raw: bytes, image: str) -> bool:
    if len(raw) > MAX_PROBE_STDOUT:
        return False
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeError:
        return False
    if not text:
        return False
    if text == image:
        return True
    try:
        payload = json.loads(text)
    except (ValueError, RecursionError):
        return False
    if isinstance(payload, dict) and isinstance(payload.get("images"), list):
        payload = payload["images"]
    if isinstance(payload, list):
        if len(payload) != 1:
            return False
        payload = payload[0]
    if not isinstance(payload, dict):
        return False
    for key in ("id", "Id", "ID", "digest", "Digest"):
        value = payload.get(key)
        if isinstance(value, str) and value == image:
            return True
    return False


def _validate_report(raw: bytes, stage: Stage) -> bool:
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > MAX_REPORT_BYTES:
        return False
    try:
        text = bytes(raw).decode("ascii").strip()
    except UnicodeError:
        return False
    if not text or "\n" in text or "\r" in text:
        return False
    try:
        payload = json.loads(text)
    except (ValueError, RecursionError):
        return False
    if not isinstance(payload, dict) or set(payload) != REPORT_KEYS:
        return False
    if type(payload["version"]) is not int or payload["version"] != 1:
        return False
    if payload.get("mode") != stage.mode:
        return False
    if type(payload.get("ok")) is not bool or payload["ok"] is not stage.ok:
        return False
    for key in COUNT_KEYS:
        value = payload.get(key)
        if type(value) is not int or value < 0:
            return False
    return (
        payload["tests_run"] == 2
        and payload["failures"] == stage.failures
        and payload["errors"] == 0
        and payload["skipped"] == 0
        and payload["expected_failures"] == 0
        and payload["unexpected_successes"] == 0
    )


def _cleanup_owned(ctx: Context, name: str) -> bool:
    """Force-delete only the exact unique name created by this invocation."""
    first = _run_bounded(
        [ctx.binary, "delete", "--force", name],
        ctx.env,
        CLEANUP_TIMEOUT_S,
        MAX_CLEANUP_OUTPUT,
        MAX_CLEANUP_OUTPUT,
    )
    if first.error is None and first.returncode == 0:
        return True
    _run_bounded(
        [ctx.binary, "kill", name],
        ctx.env,
        CLEANUP_TIMEOUT_S,
        MAX_CLEANUP_OUTPUT,
        MAX_CLEANUP_OUTPUT,
    )
    again = _run_bounded(
        [ctx.binary, "delete", "--force", name],
        ctx.env,
        CLEANUP_TIMEOUT_S,
        MAX_CLEANUP_OUTPUT,
        MAX_CLEANUP_OUTPUT,
    )
    return again.error is None and again.returncode == 0


def _create_and_run(
    ctx: Context,
    image: str,
    name: str,
    stage: Stage,
    state: dict[str, bool],
) -> tuple[bool, str]:
    created = _run_bounded(
        [
            ctx.binary,
            "create",
            "--name",
            name,
            *CREATE_OPTIONS,
            image,
            "python3",
            "-I",
            "-B",
            "-S",
            "-c",
            _RUNNER,
            stage.mode,
        ],
        ctx.env,
        CREATE_TIMEOUT_S,
        MAX_CLEANUP_OUTPUT,
        MAX_PROBE_STDERR,
    )
    if created.error is not None:
        if created.error in ("timeout", "output_limit", "io"):
            state["need_cleanup"] = True
        return False, f"{stage.name}: 容器创建失败（无宿主回退）"
    if created.returncode != 0:
        return False, f"{stage.name}: 容器创建失败（无宿主回退）"
    state["need_cleanup"] = True

    started = _run_bounded(
        [ctx.binary, "start", "--attach", "--interactive", name],
        ctx.env,
        RUN_TIMEOUT_S,
        MAX_RUN_STDOUT,
        MAX_RUN_STDERR,
    )
    if started.error is not None:
        return False, f"{stage.name}: 容器运行超时或失败"
    if started.returncode != stage.returncode:
        return False, f"{stage.name}: unittest 退出码不符预期"
    if not _validate_report(started.stdout, stage):
        return False, f"{stage.name}: unittest 报告不符预期"
    return True, f"{stage.name}: PASS"


def _run_stage(
    ctx: Context,
    image: str,
    name: str,
    stage: Stage,
) -> tuple[bool, str]:
    absent = _run_bounded(
        [ctx.binary, "inspect", name],
        ctx.env,
        PROBE_TIMEOUT_S,
        MAX_PROBE_STDOUT,
        MAX_PROBE_STDERR,
    )
    if absent.error is not None or absent.returncode == 0:
        return False, f"{stage.name}: 唯一容器名预检失败或已存在"

    state = {"need_cleanup": False}
    try:
        outcome = _create_and_run(ctx, image, name, stage, state)
    finally:
        cleanup_ok = True
        if state["need_cleanup"]:
            cleanup_ok = _cleanup_owned(ctx, name)
    if not cleanup_ok:
        return False, f"{stage.name}: 自建容器清理未确认"
    return outcome


def run_smoke(image: str) -> int:
    if type(image) is not str or IMAGE_RE.fullmatch(image) is None:
        print("Apple Container smoke: FAIL (image must be a local sha256 ID)")
        return 1
    ctx, problem = _preflight()
    if ctx is None:
        print(f"Apple Container smoke: FAIL ({problem or '预检失败'})")
        return 1

    status = _run_bounded(
        [ctx.binary, "system", "status"],
        ctx.env,
        PROBE_TIMEOUT_S,
        MAX_PROBE_STDOUT,
        MAX_PROBE_STDERR,
    )
    if status.error is not None or status.returncode != 0:
        print("Apple Container smoke: FAIL (服务未就绪；不启停服务)")
        return 1

    inspected = _run_bounded(
        [ctx.binary, "image", "inspect", image],
        ctx.env,
        PROBE_TIMEOUT_S,
        MAX_PROBE_STDOUT,
        MAX_PROBE_STDERR,
    )
    if (
        inspected.error is not None
        or inspected.returncode != 0
        or not _image_id_matches(inspected.stdout, image)
    ):
        print("Apple Container smoke: FAIL (本地固定摘要镜像不可用；不下载)")
        return 1

    nonce = secrets.token_hex(12)
    names: set[str] = set()
    for stage in STAGES:
        name = f"cb-apple-smoke-{nonce}-{stage.name}"
        if name in names:
            print("Apple Container smoke: FAIL (唯一容器名冲突)")
            return 1
        names.add(name)
        ok, message = _run_stage(ctx, image, name, stage)
        if not ok:
            print(f"Apple Container smoke: FAIL ({message})")
            return 1

    print(
        "Apple Container smoke: PASS "
        "(success, intentional_failure, repeat_success)"
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run fixed embedded unittest scenarios in Apple Container."
    )
    parser.add_argument(
        "--image",
        required=True,
        help="local existing immutable Python image ID (sha256:<64 hex>)",
    )
    args = parser.parse_args(argv)
    return run_smoke(args.image)


_RUNNER = r'''
import json
import os
import sys
import unittest

RESULT_FD = os.dup(1)


def _emit(payload):
    data = json.dumps(
        payload,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("ascii") + b"\n"
    view = memoryview(data)
    try:
        while view:
            written = os.write(RESULT_FD, view)
            if written <= 0:
                os._exit(2)
            view = view[written:]
    except Exception:
        os._exit(2)
    os._exit(0 if payload.get("ok") is True else 1)


def _quiet():
    fd = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(fd, 1)
        os.dup2(fd, 2)
    finally:
        if fd > 2:
            os.close(fd)


class SuccessTests(unittest.TestCase):
    def test_integer_math(self):
        self.assertEqual(6 * 7, 42)

    def test_builtin_text(self):
        self.assertEqual("apple-smoke".count("-"), 1)


class IntentionalFailureTests(unittest.TestCase):
    def test_intentional_failure(self):
        self.assertEqual(2 + 2, 5)

    def test_continues_after_failure(self):
        self.assertTrue(True)


def main():
    mode = sys.argv[1] if len(sys.argv) == 2 else ""
    if mode not in ("success", "intentional_failure"):
        os._exit(2)
    _quiet()
    case = SuccessTests if mode == "success" else IntentionalFailureTests
    suite = unittest.TestLoader().loadTestsFromTestCase(case)
    devnull = open(os.devnull, "w", encoding="utf-8")
    try:
        result = unittest.TextTestRunner(
            stream=devnull,
            verbosity=0,
            failfast=False,
        ).run(suite)
    finally:
        devnull.close()
    payload = {
        "version": 1,
        "mode": mode,
        "tests_run": int(result.testsRun),
        "failures": len(result.failures),
        "errors": len(result.errors),
        "skipped": len(result.skipped),
        "expected_failures": len(getattr(result, "expectedFailures", ())),
        "unexpected_successes": len(
            getattr(result, "unexpectedSuccesses", ())
        ),
        "ok": bool(result.wasSuccessful()),
    }
    _emit(payload)


main()
'''


if __name__ == "__main__":
    raise SystemExit(main())
