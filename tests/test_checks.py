"""Isolated tests for the human-approved acceptance-check module.

Every spawned command is either the current Python interpreter running a
temporary unittest project or a test-owned fake npm launcher in a temporary
directory.  These tests never invoke the real CodeBuddy CLI, real npm/cargo/go,
the network, user configuration, or the repository's own test suite.
"""

from __future__ import annotations

import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cb_baton import checks  # noqa: E402
from cb_baton.errors import BatonError  # noqa: E402

PY3_CHECK = checks.SUPPORTED_CHECKS[0]
PY_CHECK = checks.SUPPORTED_CHECKS[1]


def _write_unittest_project(root: Path, body: str, filename: str = "test_sample.py") -> Path:
    tests_dir = root / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)
    (tests_dir / filename).write_text(body, encoding="utf-8")
    return root


def _write_passing_project(root: Path) -> Path:
    return _write_unittest_project(
        root,
        "import unittest\n"
        "\n"
        "class PassTest(unittest.TestCase):\n"
        "    def test_pass(self):\n"
        "        self.assertEqual(1 + 1, 2)\n",
    )


def _write_failing_project(root: Path) -> Path:
    return _write_unittest_project(
        root,
        "import unittest\n"
        "\n"
        "class FailTest(unittest.TestCase):\n"
        "    def test_fail(self):\n"
        "        self.assertEqual(1, 2)\n",
        filename="test_fail.py",
    )


def _write_hanging_project(root: Path, pid_path: Path) -> None:
    """Create a test module that records its PID and a sleeping child PID."""
    tests_dir = root / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)
    source = (
        "import json\n"
        "import os\n"
        "import subprocess\n"
        "import sys\n"
        "import time\n"
        "from pathlib import Path\n"
        "\n"
        "child = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import time; time.sleep(60)'],\n"
        "    stdin=subprocess.DEVNULL,\n"
        "    stdout=subprocess.DEVNULL,\n"
        "    stderr=subprocess.DEVNULL,\n"
        ")\n"
        f"pid_path = Path({str(pid_path)!r})\n"
        "temp_path = pid_path.with_suffix('.tmp')\n"
        "temp_path.write_text(json.dumps([os.getpid(), child.pid]), encoding='utf-8')\n"
        "temp_path.replace(pid_path)\n"
        "time.sleep(60)\n"
    )
    (tests_dir / "test_hang.py").write_text(source, encoding="utf-8")


def _read_pids(pid_path: Path) -> list[int]:
    try:
        loaded = json.loads(pid_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if (
        isinstance(loaded, list)
        and len(loaded) == 2
        and all(type(pid) is int and pid > 0 for pid in loaded)
    ):
        return loaded
    return []


def _wait_pids(pid_path: Path, timeout: float = 5.0) -> list[int]:
    deadline = time.monotonic() + timeout
    while True:
        pids = _read_pids(pid_path)
        if len(pids) == 2:
            return pids
        if time.monotonic() >= deadline:
            raise AssertionError(f"hanging fixture did not write PIDs: {pid_path}")
        time.sleep(0.02)


class ParseChecksTests(unittest.TestCase):
    def test_none_and_empty_list_mean_no_checks(self) -> None:
        self.assertEqual(checks.parse_checks(None), [])
        source: list[str] = []
        parsed = checks.parse_checks(source)
        self.assertEqual(parsed, [])
        self.assertIsNot(parsed, source)

    def test_exact_enum_up_to_three_is_preserved_as_a_fresh_copy(self) -> None:
        for command in checks.SUPPORTED_CHECKS:
            with self.subTest(command=command):
                self.assertEqual(checks.parse_checks([command]), [command])

        three = list(checks.SUPPORTED_CHECKS[:3])
        parsed = checks.parse_checks(three)
        self.assertEqual(parsed, three)
        self.assertIsNot(parsed, three)
        parsed.append("changed")
        self.assertEqual(three, list(checks.SUPPORTED_CHECKS[:3]))

        duplicates = ["npm test", "npm test", "npm test"]
        self.assertEqual(checks.parse_checks(duplicates), duplicates)

        with self.assertRaises(BatonError) as caught:
            checks.parse_checks(list(checks.SUPPORTED_CHECKS))
        self.assertEqual(caught.exception.code, "invalid_checks")

    def test_rejects_non_lists_and_non_string_items(self) -> None:
        invalid_values: list[object] = [
            "npm test",
            ("npm test",),
            {"npm test"},
            123,
            True,
            b"npm test",
            {"0": "npm test"},
            checks.SUPPORTED_CHECKS,
            (item for item in ["npm test"]),
        ]
        for value in invalid_values:
            with self.subTest(kind=type(value).__name__):
                with self.assertRaises(BatonError) as caught:
                    checks.parse_checks(value)
                self.assertEqual(caught.exception.code, "invalid_checks")

        invalid_items: list[object] = [
            None,
            0,
            True,
            b"npm test",
            ["npm test"],
            checks.SUPPORTED_CHECKS[2] + " ",
            "",
        ]
        for item in invalid_items:
            with self.subTest(item=item):
                with self.assertRaises(BatonError):
                    checks.parse_checks([item])

    def test_rejects_noncanonical_commands_and_shell_syntax(self) -> None:
        bad_commands = [
            " npm test",
            "npm test ",
            "npm  test",
            "NPM TEST",
            "npm test\n",
            "npm test && id",
            "npm test; true",
            "npm test | cat",
            "bash -c 'npm test'",
            "python3 -m unittest discover -s tests -v",
            "python -m unittest discover -s tests --verbose",
            "python3 -m unittest discover -s ../tests",
            "python3 -m unittest discover -s tests; id",
            "go test ...",
            "go test ./tests/...",
            "cargo test --all",
            "rm -rf /",
        ]
        for command in bad_commands:
            with self.subTest(command=command):
                with self.assertRaises(BatonError) as caught:
                    checks.parse_checks([command])
                self.assertEqual(caught.exception.code, "invalid_checks")

        class StringSubclass(str):
            pass

        class ListSubclass(list):
            pass

        with self.assertRaises(BatonError):
            checks.parse_checks([StringSubclass(checks.SUPPORTED_CHECKS[2])])
        with self.assertRaises(BatonError):
            checks.parse_checks(ListSubclass([checks.SUPPORTED_CHECKS[2]]))


class CommandConstructionTests(unittest.TestCase):
    def test_every_command_maps_to_an_exact_argv_list(self) -> None:
        expected = {
            PY3_CHECK: ["/trusted/python3", "-m", "unittest", "discover", "-s", "tests"],
            PY_CHECK: ["/trusted/python", "-m", "unittest", "discover", "-s", "tests"],
            "npm test": ["/trusted/npm", "test"],
            "cargo test": ["/trusted/cargo", "test"],
            "go test ./...": ["/trusted/go", "test", "./..."],
        }

        def fake_resolve(program: str) -> str:
            return f"/trusted/{program}"

        with mock.patch.object(checks, "_resolve_executable", side_effect=fake_resolve):
            for command, argv in expected.items():
                with self.subTest(command=command):
                    built = checks._build_argv(command)
                    self.assertIsInstance(built, list)
                    self.assertEqual(built, argv)
        self.assertIsNone(checks._build_argv("rm -rf /"))

    def test_python_commands_prefer_the_current_trusted_interpreter(self) -> None:
        expected = checks._checked_executable(sys.executable)
        self.assertIsNotNone(expected)
        with mock.patch.object(checks, "_find_in_trusted_dirs") as search:
            self.assertEqual(checks._resolve_executable("python3"), expected)
            self.assertEqual(checks._resolve_executable("python"), expected)
            search.assert_not_called()

    @unittest.skipIf(os.name == "nt", "POSIX executable fixture")
    def test_resolution_uses_trusted_dirs_not_inherited_path(self) -> None:
        with tempfile.TemporaryDirectory(prefix="cb-baton-checks-resolve-") as tmp:
            fake = Path(tmp) / "npm"
            fake.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake.chmod(0o755)
            with mock.patch.object(checks, "_trusted_dirs", return_value=()):
                with mock.patch.dict(os.environ, {"PATH": tmp}):
                    self.assertIsNone(checks._resolve_executable("npm"))
            with mock.patch.object(checks, "_trusted_dirs", return_value=(tmp,)):
                self.assertEqual(checks._resolve_executable("npm"), str(fake.resolve()))
            fake.chmod(0o777)
            with mock.patch.object(checks, "_trusted_dirs", return_value=(tmp,)):
                self.assertIsNone(checks._resolve_executable("npm"))


class RunChecksTests(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self._temp = tempfile.TemporaryDirectory(prefix="cb-baton-checks-test-")
        self.addCleanup(self._temp.cleanup)
        self.tmp = Path(self._temp.name)

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        return True

    def _assert_no_process_alive(self, pids: list[int], timeout: float = 4.0) -> None:
        deadline = time.monotonic() + timeout
        remaining = list(pids)
        while time.monotonic() < deadline:
            remaining = [pid for pid in remaining if self._pid_alive(pid)]
            if not remaining:
                return
            time.sleep(0.03)
        self.fail(f"test-owned process(es) survived: {remaining}")

    @staticmethod
    def _kill_pids(pids: list[int]) -> None:
        kill_signal = getattr(signal, "SIGKILL", signal.SIGTERM)
        for pid in pids:
            try:
                os.kill(pid, kill_signal)
            except OSError:
                pass

    def test_authorize_must_be_strict_true_and_denial_runs_nothing(self) -> None:
        project = self.tmp / "deny project"
        project.mkdir()
        denials: list[object] = [False, None, 0, 1, "True", ["ok"], object()]
        for value in denials:
            with self.subTest(value=type(value).__name__):
                authorize = mock.Mock(return_value=value)
                with mock.patch.object(checks.subprocess, "Popen") as popen:
                    results = checks.run_checks(
                        [PY3_CHECK], str(project), threading.Event(), authorize
                    )
                authorize.assert_called_once_with(PY3_CHECK)
                popen.assert_not_called()
                self.assertEqual(len(results), 1)
                item = results[0]
                self.assertEqual(
                    set(item), {"command", "ok", "exit_code", "summary"}
                )
                self.assertEqual(item["command"], PY3_CHECK)
                self.assertIs(item["ok"], False)
                self.assertIsNone(item["exit_code"])
                self.assertIn("未获", item["summary"])

        authorize = mock.Mock(side_effect=RuntimeError("secret callback detail"))
        with mock.patch.object(checks.subprocess, "Popen") as popen:
            results = checks.run_checks(
                [PY3_CHECK], str(project), threading.Event(), authorize
            )
        authorize.assert_called_once_with(PY3_CHECK)
        popen.assert_not_called()
        self.assertEqual(len(results), 1)
        self.assertIs(results[0]["ok"], False)
        self.assertIsNone(results[0]["exit_code"])
        self.assertNotIn("secret callback detail", results[0]["summary"])

    def test_each_item_is_authorized_then_run_without_shell_or_leaked_env(self) -> None:
        project = self.tmp / "工作 项目"
        _write_passing_project(project)

        event = threading.Event()
        log: list[tuple[str, object]] = []
        recorded_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
        real_popen = subprocess.Popen

        def authorize(command: str) -> bool:
            log.append(("authorize", command))
            return True

        def recording_popen(*args: object, **kwargs: object) -> subprocess.Popen:
            log.append(("spawn", args[0]))
            recorded_calls.append((args, dict(kwargs)))
            return real_popen(*args, **kwargs)  # type: ignore[arg-type]

        secret_env = {
            "OPENAI_API_KEY": "openai-secret-sentinel",
            "AWS_SECRET_ACCESS_KEY": "aws-secret-sentinel",
            "CB_FAULT_TOKEN": "cb-secret-sentinel",
            "PYTHONPATH": str(self.tmp / "untrusted pythonpath"),
        }
        with mock.patch.dict(os.environ, secret_env):
            with mock.patch.object(
                checks.subprocess, "Popen", side_effect=recording_popen
            ):
                results = checks.run_checks(
                    [PY3_CHECK, PY3_CHECK], str(project), event, authorize
                )

        # Duplicate commands still get a fresh authorization and a fresh run.
        self.assertEqual(
            log,
            [
                ("authorize", PY3_CHECK),
                (
                    "spawn",
                    [
                        checks._checked_executable(sys.executable),
                        "-m",
                        "unittest",
                        "discover",
                        "-s",
                        "tests",
                    ],
                ),
                ("authorize", PY3_CHECK),
                (
                    "spawn",
                    [
                        checks._checked_executable(sys.executable),
                        "-m",
                        "unittest",
                        "discover",
                        "-s",
                        "tests",
                    ],
                ),
            ],
        )
        self.assertEqual(len(results), 2)
        for command_result, command in zip(results, [PY3_CHECK, PY3_CHECK]):
            self.assertEqual(
                set(command_result), {"command", "ok", "exit_code", "summary"}
            )
            self.assertEqual(command_result["command"], command)
            self.assertIs(command_result["ok"], True)
            self.assertEqual(command_result["exit_code"], 0)
            self.assertIsInstance(command_result["summary"], str)
            self.assertIn("通过", command_result["summary"])
            self.assertLessEqual(
                len(command_result["summary"]), checks.MAX_SUMMARY_CHARS
            )

        self.assertEqual(len(recorded_calls), 2)
        for args, kwargs in recorded_calls:
            argv = args[0]
            self.assertIsInstance(argv, list)
            self.assertIs(kwargs.get("shell"), False)
            self.assertEqual(kwargs.get("cwd"), str(project.resolve()))
            self.assertIs(kwargs.get("stdin"), subprocess.DEVNULL)
            self.assertIs(kwargs.get("stdout"), subprocess.PIPE)
            self.assertIs(kwargs.get("stderr"), subprocess.STDOUT)
            if os.name == "posix":
                self.assertIs(kwargs.get("start_new_session"), True)

            child_env = kwargs.get("env")
            self.assertIsInstance(child_env, dict)
            assert isinstance(child_env, dict)
            for key in secret_env:
                self.assertNotIn(key, child_env)
            for value in (
                "openai-secret-sentinel",
                "aws-secret-sentinel",
                "cb-secret-sentinel",
            ):
                self.assertNotIn(value, child_env.values())
            self.assertNotIn(str(self.tmp / "untrusted pythonpath"), child_env.get("PATH", ""))
            self.assertEqual(child_env.get("PYTHONDONTWRITEBYTECODE"), "1")
            self.assertEqual(child_env.get("PYTHONIOENCODING"), "utf-8")
            self.assertEqual(child_env.get("NO_COLOR"), "1")
            self.assertNotIn("", child_env.get("PATH", "").split(os.pathsep))

    def test_empty_checks_do_nothing_and_invalid_checks_raise_before_authorize(self) -> None:
        authorize = mock.Mock(side_effect=AssertionError("must not authorize"))
        with mock.patch.object(checks.subprocess, "Popen") as popen:
            for value in (None, []):
                self.assertEqual(
                    checks.run_checks(value, self.tmp / "missing", object(), authorize),
                    [],
                )
            authorize.assert_not_called()
            popen.assert_not_called()

        with self.assertRaises(BatonError):
            checks.run_checks(
                ["npm test --silent"],
                str(self.tmp),
                threading.Event(),
                lambda command: True,
            )

    def test_cancel_before_or_during_authorization_prevents_spawn(self) -> None:
        project = self.tmp / "cancel project"
        project.mkdir()

        event = threading.Event()
        event.set()
        authorize = mock.Mock(return_value=True)
        with mock.patch.object(checks.subprocess, "Popen") as popen:
            results = checks.run_checks(
                [PY3_CHECK], str(project), event, authorize
            )
            authorize.assert_not_called()
            popen.assert_not_called()
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["command"], PY3_CHECK)
        self.assertIs(results[0]["ok"], False)
        self.assertIsNone(results[0]["exit_code"])
        self.assertIn("取消", results[0]["summary"])

        event2 = threading.Event()
        authorize2 = mock.Mock()

        def authorize_then_cancel(command: str) -> bool:
            authorize2(command)
            event2.set()
            return True

        with mock.patch.object(checks.subprocess, "Popen") as popen2:
            results2 = checks.run_checks(
                [PY3_CHECK, PY_CHECK], str(project), event2, authorize_then_cancel
            )
            authorize2.assert_called_once_with(PY3_CHECK)
            popen2.assert_not_called()
        self.assertEqual(len(results2), 1)
        self.assertEqual(results2[0]["command"], PY3_CHECK)
        self.assertIs(results2[0]["ok"], False)
        self.assertIsNone(results2[0]["exit_code"])
        self.assertIn("取消", results2[0]["summary"])

    def test_invalid_runtime_inputs_and_unavailable_tooling_fail_closed(self) -> None:
        project = self.tmp / "inputs project"
        project.mkdir()
        not_a_dir = self.tmp / "not a dir.txt"
        not_a_dir.write_text("x", encoding="utf-8")

        cases = [
            (
                "missing cwd",
                dict(cwd=str(self.tmp / "missing"), cancel_event=threading.Event(), authorize=mock.Mock(return_value=True)),
                "工作目录",
            ),
            (
                "relative cwd",
                dict(cwd=".", cancel_event=threading.Event(), authorize=mock.Mock(return_value=True)),
                "工作目录",
            ),
            (
                "file cwd",
                dict(cwd=str(not_a_dir), cancel_event=threading.Event(), authorize=mock.Mock(return_value=True)),
                "工作目录",
            ),
            (
                "non-callable authorize",
                dict(cwd=str(project), cancel_event=threading.Event(), authorize=None),
                "授权回调",
            ),
            (
                "invalid cancel event",
                dict(cwd=str(project), cancel_event=object(), authorize=mock.Mock(return_value=True)),
                "取消信号",
            ),
        ]
        for name, kwargs, expected_summary in cases:
            with self.subTest(case=name):
                with mock.patch.object(checks.subprocess, "Popen") as popen:
                    results = checks.run_checks([PY3_CHECK], **kwargs)  # type: ignore[arg-type]
                popen.assert_not_called()
                authorize = kwargs["authorize"]
                if isinstance(authorize, mock.Mock):
                    authorize.assert_not_called()
                self.assertEqual(len(results), 1)
                self.assertIs(results[0]["ok"], False)
                self.assertIsNone(results[0]["exit_code"])
                self.assertIn(expected_summary, results[0]["summary"])

        authorize = mock.Mock(return_value=True)
        with mock.patch.object(checks, "_build_argv", return_value=None):
            with mock.patch.object(checks.subprocess, "Popen") as popen:
                results = checks.run_checks(
                    [PY3_CHECK, PY_CHECK],
                    str(project),
                    threading.Event(),
                    authorize,
                )
        authorize.assert_not_called()
        popen.assert_not_called()
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["command"], PY3_CHECK)
        self.assertIs(results[0]["ok"], False)
        self.assertIsNone(results[0]["exit_code"])
        self.assertIn("受信任", results[0]["summary"])
        self.assertIn("拒绝运行", results[0]["summary"])

    def test_failed_check_returns_code_and_stops_before_remaining_authorization(self) -> None:
        project = self.tmp / "failing project"
        _write_failing_project(project)
        authorize = mock.Mock(return_value=True)
        results = checks.run_checks(
            [PY3_CHECK, PY_CHECK, "npm test"],
            str(project),
            threading.Event(),
            authorize,
        )
        authorize.assert_called_once_with(PY3_CHECK)
        self.assertEqual(len(results), 1)
        item = results[0]
        self.assertEqual(item["command"], PY3_CHECK)
        self.assertIs(item["ok"], False)
        self.assertEqual(item["exit_code"], 1)
        self.assertIn("失败（退出码 1）", item["summary"])
        self.assertLessEqual(len(item["summary"]), checks.MAX_SUMMARY_CHARS)
        self.assertNotIn("\n", item["summary"])

    @unittest.skipUnless(os.name == "posix", "POSIX process-group cleanup test")
    def test_timeout_kills_process_tree_and_stops_sequence(self) -> None:
        project = self.tmp / "timeout project"
        pid_path = self.tmp / "timeout-pids.json"
        _write_hanging_project(project, pid_path)
        authorize = mock.Mock(return_value=True)
        pids: list[int] = []
        try:
            with mock.patch.object(checks, "CHECK_TIMEOUT_S", 3.0):
                started = time.monotonic()
                results = checks.run_checks(
                    [PY3_CHECK, PY_CHECK],
                    str(project),
                    threading.Event(),
                    authorize,
                )
                elapsed = time.monotonic() - started
            pids = _read_pids(pid_path)
            self.assertEqual(len(pids), 2, "hanging fixture did not start")
            self.assertLess(elapsed, 8.0)
            self.assertGreaterEqual(elapsed, 2.0)
            authorize.assert_called_once_with(PY3_CHECK)
            self.assertEqual(len(results), 1)
            item = results[0]
            self.assertEqual(item["command"], PY3_CHECK)
            self.assertIs(item["ok"], False)
            self.assertIsNone(item["exit_code"])
            self.assertIn("超时", item["summary"])
            self.assertIn("进程树", item["summary"])
            self.assertLessEqual(len(item["summary"]), checks.MAX_SUMMARY_CHARS)
            self._assert_no_process_alive(pids)
        finally:
            self._kill_pids(pids or _read_pids(pid_path))

    @unittest.skipUnless(os.name == "posix", "POSIX process-group cleanup test")
    def test_cancel_event_kills_process_tree_and_stops_sequence(self) -> None:
        project = self.tmp / "cancel tree project"
        pid_path = self.tmp / "cancel-pids.json"
        _write_hanging_project(project, pid_path)
        event = threading.Event()
        authorize = mock.Mock(return_value=True)
        outcome: dict[str, object] = {}
        pids: list[int] = []

        def worker() -> None:
            try:
                outcome["results"] = checks.run_checks(
                    [PY3_CHECK, PY_CHECK],
                    str(project),
                    event,
                    authorize,
                )
            except BaseException as exc:  # pragma: no cover - diagnostic path
                outcome["error"] = exc

        with mock.patch.object(checks, "CHECK_TIMEOUT_S", 20.0):
            runner = threading.Thread(
                target=worker, name="cb-baton-checks-test-runner", daemon=True
            )
            runner.start()
            try:
                pids = _wait_pids(pid_path, timeout=5.0)
                cancel_started = time.monotonic()
                event.set()
                runner.join(timeout=6.0)
                self.assertFalse(
                    runner.is_alive(), "run_checks did not return after cancellation"
                )
                self.assertLess(time.monotonic() - cancel_started, 5.0)
                self.assertNotIn("error", outcome)
                results = outcome.get("results")
                self.assertIsInstance(results, list)
                assert isinstance(results, list)
                authorize.assert_called_once_with(PY3_CHECK)
                self.assertEqual(len(results), 1)
                item = results[0]
                self.assertEqual(item["command"], PY3_CHECK)
                self.assertIs(item["ok"], False)
                self.assertIsNone(item["exit_code"])
                self.assertIn("取消", item["summary"])
                self.assertIn("进程树", item["summary"])
                self._assert_no_process_alive(pids)
            finally:
                event.set()
                if runner.is_alive():
                    runner.join(timeout=2.0)
                self._kill_pids(pids or _read_pids(pid_path))

    def test_spawn_failure_has_bounded_summary_without_exception_detail(self) -> None:
        project = self.tmp / "spawn failure"
        project.mkdir()
        with mock.patch.object(
            checks.subprocess,
            "Popen",
            side_effect=OSError("secret-path-/private/hidden"),
        ):
            results = checks.run_checks(
                [PY3_CHECK],
                str(project),
                threading.Event(),
                lambda command: True,
            )
        self.assertEqual(len(results), 1)
        item = results[0]
        self.assertEqual(item["command"], PY3_CHECK)
        self.assertIs(item["ok"], False)
        self.assertIsNone(item["exit_code"])
        self.assertIn("无法启动", item["summary"])
        self.assertNotIn("secret-path", item["summary"])
        self.assertNotIn("/private/hidden", item["summary"])
        self.assertLessEqual(len(item["summary"]), checks.MAX_SUMMARY_CHARS)

    def test_capture_is_bounded_even_for_huge_output_and_preserves_small_output(self) -> None:
        small = checks._BoundedOutput()
        small.add(b"abc")
        self.assertEqual(small.snapshot(), b"abc")

        medium_blob = bytes(range(256)) * 157
        self.assertGreater(len(medium_blob), checks.MAX_CAPTURE_BYTES // 2)
        self.assertLess(len(medium_blob), checks.MAX_CAPTURE_BYTES)
        medium = checks._BoundedOutput()
        medium.add(medium_blob)
        self.assertEqual(medium.snapshot(), medium_blob)

        huge = checks._BoundedOutput()
        huge.add(b"HEAD:" + b"A" * 1_000_000)
        huge.add(b":TAIL-" + b"Z" * 10)
        captured = huge.snapshot()
        self.assertLessEqual(len(captured), checks.MAX_CAPTURE_BYTES)
        self.assertTrue(captured.startswith(b"HEAD:"))
        self.assertTrue(captured.endswith(b"Z" * 10))
        self.assertIn(b"truncated", captured)

    def test_output_sanitization_redacts_common_secrets_and_terminal_escapes(self) -> None:
        raw = (
            "\x1b[31mAuthorization: Bearer bearer-secret-123\x1b[0m\n"
            "API_KEY=api-secret-456\n"
            'PASSWORD="password-secret-789"\n'
            "ghp_" + "g" * 36 + "\n"
            "sk-" + "s" * 24 + "\n"
            "https://user:url-password@example.invalid/path\n"
            "-----BEGIN PRIVATE KEY-----\n"
            "private-key-body-secret\n"
            "-----END PRIVATE KEY-----\n"
            "visible-tail\n"
        )
        secrets = [
            "bearer-secret-123",
            "api-secret-456",
            "password-secret-789",
            "ghp_" + "g" * 36,
            "sk-" + "s" * 24,
            "url-password",
            "private-key-body-secret",
        ]
        clean = checks._sanitize_output(raw)
        for secret in secrets:
            self.assertNotIn(secret, clean)
        self.assertNotIn("\x1b", clean)
        self.assertIn("[redacted]", clean)
        self.assertIn("visible-tail", clean)

        summary = checks._format_summary("通过（退出码 0）", raw)
        self.assertLessEqual(len(summary), checks.MAX_SUMMARY_CHARS)
        self.assertNotIn("\n", summary)
        self.assertNotIn("\x1b", summary)
        self.assertTrue(summary.startswith("通过"))
        self.assertIn("visible-tail", summary)

        secret_tail_summary = checks._format_summary(
            "失败（退出码 1）", "details\nPASSWORD=tail-secret-value\n"
        )
        self.assertNotIn("tail-secret-value", secret_tail_summary)
        self.assertIn("[redacted]", secret_tail_summary)
        self.assertLessEqual(len(secret_tail_summary), checks.MAX_SUMMARY_CHARS)

    @unittest.skipIf(os.name == "nt", "POSIX fake executable fixture")
    def test_fake_npm_gets_exact_argv_and_summary_is_bounded_and_redacted(self) -> None:
        project = self.tmp / "npm 项目"
        project.mkdir()
        fake_bin = self.tmp / "fake bin"
        fake_bin.mkdir()
        marker = self.tmp / "npm-args.txt"
        script = fake_bin / "fake_npm.py"
        script.write_text(
            "import sys\n"
            "from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('|'.join(sys.argv[1:]), encoding='utf-8')\n"
            "print('Authorization: Bearer very-secret-bearer-token')\n"
            "print('PASSWORD=super-secret-password')\n"
            "print('ghp_' + 'q' * 36)\n"
            "print('\\x1b[31m' + 'Z' * 200000 + '\\x1b[0m')\n"
            "print('PASSWORD=tail-secret-value')\n",
            encoding="utf-8",
        )
        launcher = fake_bin / "npm"
        launcher.write_text(
            "#!/bin/sh\n"
            "exec "
            + shlex.quote(sys.executable)
            + " "
            + shlex.quote(str(script))
            + ' "$@"\n',
            encoding="utf-8",
        )
        launcher.chmod(0o755)

        original_dirs = checks._trusted_dirs()
        authorized: list[str] = []

        def authorize(command: str) -> bool:
            authorized.append(command)
            return True

        with mock.patch.object(
            checks,
            "_trusted_dirs",
            return_value=(str(fake_bin), *original_dirs),
        ):
            results = checks.run_checks(
                ["npm test"],
                str(project),
                threading.Event(),
                authorize,
            )

        self.assertEqual(marker.read_text(encoding="utf-8"), "test")
        self.assertEqual(authorized, ["npm test"])
        self.assertEqual(len(results), 1)
        item = results[0]
        self.assertEqual(item["command"], "npm test")
        self.assertIs(item["ok"], True)
        self.assertEqual(item["exit_code"], 0)
        summary = item["summary"]
        self.assertIsInstance(summary, str)
        self.assertIn("通过", summary)
        self.assertIn("[redacted]", summary)
        self.assertLessEqual(len(summary), checks.MAX_SUMMARY_CHARS)
        self.assertNotIn("\n", summary)
        self.assertNotIn("\x1b", summary)
        for secret in (
            "very-secret-bearer-token",
            "super-secret-password",
            "tail-secret-value",
            "q" * 36,
        ):
            self.assertNotIn(secret, summary)


if __name__ == "__main__":
    unittest.main(verbosity=2)
