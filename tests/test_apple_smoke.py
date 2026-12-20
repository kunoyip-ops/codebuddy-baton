"""Mock-only tests for the standalone Apple Container smoke script.

No container CLI, service, network, or host Python fallback is executed by
these tests.  Every subprocess boundary is replaced with a strict in-process
fake.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "apple_smoke.py"
SPEC = importlib.util.spec_from_file_location("apple_smoke", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
apple_smoke = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = apple_smoke
SPEC.loader.exec_module(apple_smoke)

IMG = "sha256:" + "a" * 64
OTHER_IMG = "sha256:" + "b" * 64
TOKEN = "00112233445566778899aabb"
NAMES = [
    f"cb-apple-smoke-{TOKEN}-success",
    f"cb-apple-smoke-{TOKEN}-intentional_failure",
    f"cb-apple-smoke-{TOKEN}-repeat_success",
]
CTX = apple_smoke.Context(
    binary="/usr/local/bin/container",
    env=apple_smoke._fixed_env("/Users/smoke"),
)
HOST_SECRET = "HOST_SECRET_APPLE_SMOKE_9f31"
RAW_SECRET = "RAW_CONTAINER_OUTPUT_SECRET_7a2e"


def report_bytes(mode: str, **overrides: object) -> bytes:
    payload: dict[str, object] = {
        "version": 1,
        "mode": mode,
        "tests_run": 2,
        "failures": 1 if mode == "intentional_failure" else 0,
        "errors": 0,
        "skipped": 0,
        "expected_failures": 0,
        "unexpected_successes": 0,
        "ok": mode == "success",
    }
    payload.update(overrides)
    return (
        json.dumps(payload, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
        + "\n"
    ).encode("ascii")


class FakeContainer:
    """Strict fake for the script's single bounded subprocess boundary."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.live = {"foreign-container"}
        self.modes: dict[str, str] = {}
        self.deleted: list[str] = []
        self.image_stdout = json.dumps([{"id": IMG}]).encode("ascii")
        self.image_rc = 0
        self.status_rc = 0
        self.create_error: str | None = None
        self.create_rc = 0
        self.start_error: str | None = None
        self.start_override: apple_smoke.RunResult | None = None
        self.start_overrides: dict[str, apple_smoke.RunResult] = {}
        self.cleanup_rcs: list[int] = []
        self.kill_rc = 0

    def commands(self) -> list[list[str]]:
        return [list(call["argv"])[1:] for call in self.calls]

    def __call__(
        self,
        argv: list[str],
        env: dict[str, str],
        timeout: float,
        stdout_limit: int,
        stderr_limit: int,
    ) -> apple_smoke.RunResult:
        args = list(argv)
        self.calls.append(
            {
                "argv": args,
                "env": dict(env),
                "timeout": timeout,
                "stdout_limit": stdout_limit,
                "stderr_limit": stderr_limit,
            }
        )
        self.assert_argv_prefix(args)
        cmd = args[1:]
        if cmd[:2] == ["system", "status"]:
            return apple_smoke.RunResult(self.status_rc, b"", b"", None)
        if cmd[:2] == ["image", "inspect"]:
            return apple_smoke.RunResult(
                self.image_rc, self.image_stdout, b"RAW_STDERR_SECRET", None
            )
        if cmd[0] == "inspect" and len(cmd) == 2:
            name = cmd[1]
            return apple_smoke.RunResult(0 if name in self.live else 1, b"", b"", None)
        if cmd[0] == "create":
            name = cmd[cmd.index("--name") + 1]
            if self.create_error is not None:
                return apple_smoke.RunResult(None, b"", b"", self.create_error)
            if self.create_rc != 0 or name in self.live:
                return apple_smoke.RunResult(1, b"", b"RAW_STDERR_SECRET", None)
            self.modes[name] = cmd[-1]
            self.live.add(name)
            return apple_smoke.RunResult(0, b"", b"", None)
        if cmd[0] == "start":
            name = cmd[-1]
            if self.start_error is not None:
                return apple_smoke.RunResult(None, b"", b"", self.start_error)
            mode = self.modes[name]
            if mode in self.start_overrides:
                return self.start_overrides[mode]
            if self.start_override is not None:
                return self.start_override
            if mode == "intentional_failure":
                return apple_smoke.RunResult(
                    1, report_bytes("intentional_failure"), b"", None
                )
            return apple_smoke.RunResult(0, report_bytes("success"), b"", None)
        if cmd[0] == "delete" and cmd[1] == "--force" and len(cmd) == 3:
            name = cmd[2]
            rc = self.cleanup_rcs.pop(0) if self.cleanup_rcs else 0
            if rc == 0:
                self.live.discard(name)
                self.deleted.append(name)
            return apple_smoke.RunResult(rc, b"", b"", None)
        if cmd[0] == "kill" and len(cmd) == 2:
            return apple_smoke.RunResult(self.kill_rc, b"", b"", None)
        raise AssertionError(f"unexpected container argv: {args!r}")

    @staticmethod
    def assert_argv_prefix(args: list[str]) -> None:
        if not args or args[0] != CTX.binary:
            raise AssertionError(f"unexpected binary: {args!r}")


@unittest.skipUnless(os.name == "posix", "requires POSIX fixtures")
class _SmokeCase(unittest.TestCase):
    def run_fake(
        self, fake: FakeContainer, image: object = IMG
    ) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch.object(
            apple_smoke, "_preflight", return_value=(CTX, None)
        ), mock.patch.object(
            apple_smoke, "_run_bounded", side_effect=fake
        ), mock.patch.object(
            apple_smoke.secrets, "token_hex", return_value=TOKEN
        ), contextlib.redirect_stdout(out):
            rc = apple_smoke.run_smoke(image)  # type: ignore[arg-type]
        return rc, out.getvalue()


class ContractTests(_SmokeCase):
    def test_platform_root_and_missing_trusted_cli_fail_without_subprocess(self):
        with mock.patch.object(apple_smoke.sys, "platform", "linux"), mock.patch.object(
            apple_smoke, "_run_bounded", side_effect=AssertionError("subprocess")
        ), contextlib.redirect_stdout(io.StringIO()):
            ctx, problem = apple_smoke._preflight()
            self.assertIsNone(ctx)
            self.assertIn("macOS", problem or "")
            with mock.patch.object(
                apple_smoke, "_preflight", return_value=(None, problem)
            ):
                self.assertEqual(apple_smoke.run_smoke(IMG), 1)

        with mock.patch.object(apple_smoke.os, "geteuid", return_value=0):
            ctx, problem = apple_smoke._preflight()
        self.assertIsNone(ctx)
        self.assertIn("root", problem or "")

        missing = "/nonexistent/apple-smoke/container"
        with mock.patch.object(
            apple_smoke, "CONTAINER_CANDIDATES", (missing,)
        ), mock.patch.object(apple_smoke.os, "geteuid", return_value=501):
            ctx, problem = apple_smoke._preflight()
        self.assertIsNone(ctx)
        self.assertIn("CLI", problem or "")

    def test_trusted_binary_rejects_symlink_and_writable_file(self):
        euid = os.geteuid()
        with tempfile.TemporaryDirectory(prefix="apple-smoke-bin-") as tmp:
            real_tmp = Path(os.path.realpath(tmp))
            binary = real_tmp / "container"
            binary.write_bytes(b"#!/bin/sh\nexit 99\n")
            binary.chmod(0o700)
            self.assertTrue(apple_smoke._trusted_binary(str(binary), euid))
            binary.chmod(0o720)
            self.assertFalse(apple_smoke._trusted_binary(str(binary), euid))
            binary.chmod(0o700)
            link = real_tmp / "container-link"
            link.symlink_to(binary)
            self.assertFalse(apple_smoke._trusted_binary(str(link), euid))

    def test_only_immutable_image_ids_are_accepted_and_nothing_runs_on_reject(self):
        bad_images: list[object] = [
            "python:3.12",
            "sha256:" + "A" * 64,
            "sha256:" + "a" * 63,
            "sha256:" + "a" * 65,
            " " + IMG,
            None,
            123,
        ]
        with mock.patch.object(
            apple_smoke, "_preflight", side_effect=AssertionError("preflight")
        ), mock.patch.object(
            apple_smoke, "_run_bounded", side_effect=AssertionError("subprocess")
        ):
            for image in bad_images:
                with self.subTest(image=image), contextlib.redirect_stdout(
                    io.StringIO()
                ):
                    self.assertEqual(apple_smoke.run_smoke(image), 1)  # type: ignore[arg-type]

    def test_service_status_and_local_image_failures_never_start_download_or_create(self):
        for setting, needle in (
            ("status_rc", "不启停服务"),
            ("image_rc", "不下载"),
            ("image_stdout", "不下载"),
        ):
            with self.subTest(setting=setting):
                fake = FakeContainer()
                if setting == "status_rc":
                    fake.status_rc = 1
                elif setting == "image_rc":
                    fake.image_rc = 1
                else:
                    fake.image_stdout = json.dumps([{"id": OTHER_IMG}]).encode()
                rc, output = self.run_fake(fake)
                self.assertEqual(rc, 1)
                self.assertIn(needle, output)
                self.assertNotIn(RAW_SECRET, output)
                self.assertNotIn("RAW_STDERR_SECRET", output)
                top = [cmd[0] for cmd in fake.commands()]
                self.assertNotIn("create", top)
                self.assertNotIn("start", top)
                self.assertNotIn("delete", top)
                self.assertNotIn("pull", top)
                self.assertNotIn(["system", "start"], [cmd[:2] for cmd in fake.commands()])

    def test_runner_compiles_and_contains_only_fixed_embedded_unittest_cases(self):
        compile(apple_smoke._RUNNER, "<apple-smoke-runner>", "exec")
        for fixed in (
            "SuccessTests",
            "IntentionalFailureTests",
            "unittest",
            "intentional_failure",
            "2 + 2, 5",
        ):
            self.assertIn(fixed, apple_smoke._RUNNER)
        for forbidden in ("subprocess", "socket", "urllib", "input("):
            self.assertNotIn(forbidden, apple_smoke._RUNNER)
        self.assertEqual(
            [(stage.name, stage.mode, stage.returncode, stage.failures, stage.ok)
             for stage in apple_smoke.STAGES],
            [
                ("success", "success", 0, 0, True),
                ("intentional_failure", "intentional_failure", 1, 1, False),
                ("repeat_success", "success", 0, 0, True),
            ],
        )

    def test_report_validation_is_exact_and_rejects_extra_fields_or_bad_types(self):
        success, failure, repeat = apple_smoke.STAGES
        self.assertTrue(apple_smoke._validate_report(report_bytes("success"), success))
        self.assertTrue(
            apple_smoke._validate_report(report_bytes("intentional_failure"), failure)
        )
        self.assertTrue(apple_smoke._validate_report(report_bytes("success"), repeat))
        bad = [
            report_bytes("success", failures=1),
            report_bytes("success", ok=1),
            report_bytes("success", tests_run=True),
            report_bytes("success", errors=1),
            report_bytes("success", skipped=1),
            report_bytes("success", expected_failures=1),
            report_bytes("success", unexpected_successes=1),
            report_bytes("intentional_failure"),
            json.dumps(
                {
                    "version": 1,
                    "mode": "success",
                    "tests_run": 2,
                    "failures": 0,
                    "errors": 0,
                    "skipped": 0,
                    "expected_failures": 0,
                    "unexpected_successes": 0,
                    "ok": True,
                    "extra": 1,
                }
            ).encode("ascii"),
            b"noise\n" + report_bytes("success"),
            b"\xff" + RAW_SECRET.encode("ascii"),
        ]
        for raw in bad:
            with self.subTest(raw=raw[:60]):
                self.assertFalse(apple_smoke._validate_report(raw, success))

    def test_fixed_env_ignores_host_environment_and_secrets(self):
        with mock.patch.dict(
            os.environ,
            {
                "APPLE_SMOKE_HOST_SECRET": HOST_SECRET,
                "HTTP_PROXY": "http://198.51.100.10:8080",
                "DOCKER_HOST": "tcp://198.51.100.10:2375",
                "HOME": "/hostile/home",
            },
            clear=False,
        ):
            env = apple_smoke._fixed_env("/Users/smoke")
        self.assertEqual(
            env,
            {
                "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                "HOME": "/Users/smoke",
                "TMPDIR": "/tmp",
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
                "NO_COLOR": "1",
            },
        )
        self.assertNotIn(HOST_SECRET, json.dumps(env))
        self.assertNotIn("198.51.100.10", json.dumps(env))

    def test_main_requires_image_argument_and_delegates(self):
        with mock.patch.object(
            apple_smoke, "run_smoke", return_value=0
        ) as smoke:
            self.assertEqual(apple_smoke.main(["--image", IMG]), 0)
        smoke.assert_called_once_with(IMG)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(
            SystemExit
        ) as raised:
            apple_smoke.main([])
        self.assertEqual(raised.exception.code, 2)


@unittest.skipUnless(os.name == "posix", "requires POSIX fixtures")
class SmokeFlowTests(_SmokeCase):
    def test_three_scenarios_run_hardened_and_clean_unique_owned_names(self):
        fake = FakeContainer()
        with mock.patch.dict(
            os.environ,
            {
                "APPLE_SMOKE_HOST_SECRET": HOST_SECRET,
                "HTTP_PROXY": "http://198.51.100.10:8080",
                "CONTAINER_HOST": "tcp://198.51.100.11:2375",
            },
            clear=False,
        ):
            rc, output = self.run_fake(fake)
        self.assertEqual(rc, 0, output)
        self.assertIn("PASS", output)
        self.assertIn("success", output)
        self.assertIn("intentional_failure", output)
        self.assertIn("repeat_success", output)
        self.assertEqual(len(set(NAMES)), 3)
        self.assertEqual(fake.deleted, NAMES)
        self.assertEqual(fake.live, {"foreign-container"})

        commands = fake.commands()
        self.assertEqual(commands[:2], [["system", "status"], ["image", "inspect", IMG]])
        self.assertEqual(len(commands), 2 + 3 * 4)
        for index, (stage, name) in enumerate(zip(apple_smoke.STAGES, NAMES)):
            inspect_cmd, create_cmd, start_cmd, delete_cmd = commands[
                2 + index * 4 : 2 + index * 4 + 4
            ]
            self.assertEqual(inspect_cmd, ["inspect", name])
            self.assertEqual(start_cmd, ["start", "--attach", "--interactive", name])
            self.assertEqual(delete_cmd, ["delete", "--force", name])

            self.assertEqual(create_cmd[0], "create")
            self.assertEqual(create_cmd[create_cmd.index("--name") + 1], name)
            options = create_cmd[1 : create_cmd.index(IMG)]
            for flag, expected in (
                ("--network", "none"),
                ("--user", "65534:65534"),
                ("--workdir", "/tmp"),
                ("--cpus", "1"),
                ("--memory", "256M"),
            ):
                self.assertEqual(options[options.index(flag) + 1], expected)
            self.assertIn("--read-only", options)
            self.assertEqual(
                create_cmd[create_cmd.index(IMG) + 1 :],
                ["python3", "-I", "-B", "-S", "-c", apple_smoke._RUNNER, stage.mode],
            )
            forbidden = {
                "--volume",
                "-v",
                "--mount",
                "--bind",
                "--env",
                "--env-file",
                "--privileged",
                "--device",
                "--publish",
                "-p",
                "--pull",
                "--pull=never",
                "--rm",
                "--add-host",
                "--dns",
                "--link",
                "--pid",
                "--ipc",
                "--uts",
                "--network=host",
            }
            self.assertFalse(forbidden.intersection(create_cmd))
            self.assertTrue(name.startswith(f"cb-apple-smoke-{TOKEN}-"))
            self.assertLessEqual(len(name), 63)

        for call in fake.calls:
            self.assertEqual(call["env"], CTX.env)
            self.assertGreater(float(call["timeout"]), 0.0)
            serialized_env = json.dumps(call["env"])
            self.assertNotIn(HOST_SECRET, serialized_env)
            self.assertNotIn("198.51.100.", serialized_env)
            argv = call["argv"]
            self.assertNotIn("--all", argv)
            self.assertNotIn("prune", argv)
            self.assertNotIn("pull", argv)
            self.assertNotIn("build", argv)
            self.assertNotIn("run", argv[1:2])
            self.assertNotIn("exec", argv[1:2])
            if argv[1:2] == ["system"]:
                self.assertEqual(argv[2:3], ["status"])
            if argv[1:2] == ["image"]:
                self.assertEqual(argv[2:3], ["inspect"])

    def test_start_timeout_or_output_failure_cleans_only_current_container(self):
        for error, needle in (
            ("timeout", "超时"),
            ("output_limit", "超时或失败"),
            ("io", "超时或失败"),
        ):
            with self.subTest(error=error):
                fake = FakeContainer()
                fake.start_error = error
                rc, output = self.run_fake(fake)
                self.assertEqual(rc, 1)
                self.assertIn(needle, output)
                self.assertEqual(
                    fake.commands(),
                    [
                        ["system", "status"],
                        ["image", "inspect", IMG],
                        ["inspect", NAMES[0]],
                        ["create", "--name", NAMES[0], *apple_smoke.CREATE_OPTIONS,
                         IMG, "python3", "-I", "-B", "-S", "-c",
                         apple_smoke._RUNNER, "success"],
                        ["start", "--attach", "--interactive", NAMES[0]],
                        ["delete", "--force", NAMES[0]],
                    ],
                )
                self.assertEqual(fake.deleted, [NAMES[0]])
                self.assertEqual(fake.live, {"foreign-container"})

    def test_create_timeout_cleans_own_name_but_failed_create_does_not_delete(self):
        fake = FakeContainer()
        fake.create_error = "timeout"
        rc, output = self.run_fake(fake)
        self.assertEqual(rc, 1)
        self.assertIn("创建失败", output)
        self.assertEqual(
            fake.commands(),
            [
                ["system", "status"],
                ["image", "inspect", IMG],
                ["inspect", NAMES[0]],
                ["create", "--name", NAMES[0], *apple_smoke.CREATE_OPTIONS,
                 IMG, "python3", "-I", "-B", "-S", "-c",
                 apple_smoke._RUNNER, "success"],
                ["delete", "--force", NAMES[0]],
            ],
        )
        self.assertEqual(fake.deleted, [NAMES[0]])
        self.assertEqual(fake.live, {"foreign-container"})

        failed = FakeContainer()
        failed.create_rc = 1
        rc, _output = self.run_fake(failed)
        self.assertEqual(rc, 1)
        self.assertEqual(failed.deleted, [])
        self.assertEqual(failed.live, {"foreign-container"})
        self.assertFalse(any(cmd[0] in ("delete", "kill") for cmd in failed.commands()))

    def test_cleanup_fallback_targets_exact_same_name_and_unconfirmed_cleanup_fails(self):
        fake = FakeContainer()
        fake.cleanup_rcs = [1, 0, 1, 0, 1, 0]
        rc, output = self.run_fake(fake)
        self.assertEqual(rc, 0, output)
        self.assertEqual(fake.deleted, NAMES)
        delete_and_kill = [
            cmd for cmd in fake.commands() if cmd[0] in ("delete", "kill")
        ]
        self.assertEqual(
            delete_and_kill,
            [
                ["delete", "--force", NAMES[0]],
                ["kill", NAMES[0]],
                ["delete", "--force", NAMES[0]],
                ["delete", "--force", NAMES[1]],
                ["kill", NAMES[1]],
                ["delete", "--force", NAMES[1]],
                ["delete", "--force", NAMES[2]],
                ["kill", NAMES[2]],
                ["delete", "--force", NAMES[2]],
            ],
        )

        bad = FakeContainer()
        bad.cleanup_rcs = [1, 1, 1]
        bad.kill_rc = 1
        rc, output = self.run_fake(bad)
        self.assertEqual(rc, 1)
        self.assertIn("清理未确认", output)
        self.assertEqual(
            bad.commands()[-3:],
            [
                ["delete", "--force", NAMES[0]],
                ["kill", NAMES[0]],
                ["delete", "--force", NAMES[0]],
            ],
        )
        self.assertEqual(bad.deleted, [])
        self.assertEqual(bad.live, {"foreign-container", NAMES[0]})
        self.assertNotIn(["inspect", NAMES[1]], bad.commands())

    def test_bad_run_output_never_passes_or_leaks_and_failure_cleans_owned(self):
        fake = FakeContainer()
        fake.start_override = apple_smoke.RunResult(
            0, b"garbage " + RAW_SECRET.encode("ascii"), b"RAW_STDERR_SECRET", None
        )
        rc, output = self.run_fake(fake)
        self.assertEqual(rc, 1)
        self.assertIn("报告不符", output)
        self.assertNotIn(RAW_SECRET, output)
        self.assertNotIn("RAW_STDERR_SECRET", output)
        self.assertEqual(fake.deleted, [NAMES[0]])

        wrong = FakeContainer()
        wrong.start_overrides["intentional_failure"] = apple_smoke.RunResult(
            0, report_bytes("intentional_failure", failures=0, ok=True), b"", None
        )
        rc, output = self.run_fake(wrong)
        self.assertEqual(rc, 1)
        self.assertIn("intentional_failure", output)
        self.assertEqual(wrong.deleted, NAMES[:2])
        self.assertNotIn(["inspect", NAMES[2]], wrong.commands())
        self.assertEqual(wrong.live, {"foreign-container"})


class FakePopen:
    def __init__(
        self,
        *,
        stdout: bytes = b"",
        stderr: bytes = b"",
        returncode: int = 0,
        timeout: bool = False,
    ) -> None:
        self.pid = 424242
        self.returncode: int | None = None
        self._stdout = stdout
        self._stderr = stderr
        self._rc = returncode
        self._timeout = timeout
        self._calls = 0
        self.killed = False

    def communicate(self, timeout: float | None = None) -> tuple[bytes, bytes]:
        self._calls += 1
        if self._timeout and self._calls == 1:
            raise subprocess.TimeoutExpired(["fake"], timeout)
        self.returncode = self._rc
        return self._stdout, self._stderr

    def kill(self) -> None:
        self.killed = True


@unittest.skipUnless(os.name == "posix", "requires POSIX fixtures")
class BoundedProcessTests(unittest.TestCase):
    def test_bounded_process_uses_fixed_argv_env_no_shell_and_bounded_capture(self):
        proc = FakePopen(stdout=b"ok", stderr=b"", returncode=0)
        with mock.patch.object(
            apple_smoke.subprocess, "Popen", return_value=proc
        ) as popen:
            result = apple_smoke._run_bounded(
                [CTX.binary, "system", "status"], CTX.env, 3.0, 10, 10
            )
        self.assertEqual(result, apple_smoke.RunResult(0, b"ok", b"", None))
        _args, kwargs = popen.call_args
        self.assertEqual(_args[0], [CTX.binary, "system", "status"])
        self.assertEqual(kwargs["env"], CTX.env)
        self.assertIs(kwargs["shell"], False)
        self.assertIs(kwargs["start_new_session"], True)
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stdout"], subprocess.PIPE)
        self.assertEqual(kwargs["stderr"], subprocess.PIPE)

        wide = FakePopen(stdout=b"x" * 11, returncode=0)
        with mock.patch.object(apple_smoke.subprocess, "Popen", return_value=wide):
            limited = apple_smoke._run_bounded(
                [CTX.binary, "system", "status"], CTX.env, 3.0, 10, 10
            )
        self.assertEqual(limited.error, "output_limit")
        self.assertEqual(limited.stdout, b"")
        self.assertFalse(wide.killed)

    def test_timeout_kills_process_group_and_spawn_error_is_fail_closed(self):
        proc = FakePopen(timeout=True)
        with mock.patch.object(
            apple_smoke.subprocess, "Popen", return_value=proc
        ), mock.patch.object(apple_smoke.os, "killpg") as killpg:
            result = apple_smoke._run_bounded(
                [CTX.binary, "start"], CTX.env, 1.0, 10, 10
            )
        self.assertEqual(result, apple_smoke.RunResult(None, b"", b"", "timeout"))
        killpg.assert_called_once_with(proc.pid, signal.SIGKILL)
        self.assertTrue(proc.killed)

        with mock.patch.object(
            apple_smoke.subprocess, "Popen", side_effect=OSError("missing")
        ):
            spawned = apple_smoke._run_bounded(
                [CTX.binary, "create"], CTX.env, 1.0, 10, 10
            )
        self.assertEqual(spawned, apple_smoke.RunResult(None, b"", b"", "spawn"))


if __name__ == "__main__":
    unittest.main()
