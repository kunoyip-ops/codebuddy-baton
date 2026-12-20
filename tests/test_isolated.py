"""Mock-only tests for the isolated Docker unittest prototype.

No Docker CLI, daemon, container, network or project code is executed by
these tests.  Every subprocess boundary is replaced with a fake, and all
fixtures live in temporary directories.
"""

from __future__ import annotations

import base64
import errno
import json
import os
import shutil
import socket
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

from cb_baton import isolated  # noqa: E402


CMD = "isolated:python-unittest"
IMG = "sha256:" + "a" * 64
CID = "b" * 64
CID2 = "c" * 64
OTHER_IMG = "sha256:" + "d" * 64
CTX = isolated._DockerContext(
    binary="/usr/bin/docker",
    socket_path="/var/run/docker.sock",
)
EXPECTED_KEYS = {"command", "ok", "executed", "reason", "files_checked"}
HOST_SECRET = "HOST_SECRET_SENTINEL_7f3a"
OUTPUT_SECRET = "RAW_TEST_OUTPUT_SECRET_9c1e"

requires_posix = unittest.skipUnless(
    os.name == "posix" and isolated._platform_safety_problem() is None,
    "requires POSIX file-descriptor safety",
)


def runner_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "version": 1,
        "tests_run": 2,
        "failures": 0,
        "errors": 0,
        "skipped": 0,
        "expected_failures": 0,
        "unexpected_successes": 0,
        "ok": True,
    }
    payload.update(overrides)
    return payload


def runner_bytes(**overrides: object) -> bytes:
    payload = runner_payload(**overrides)
    return (
        json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n"
    ).encode("ascii")


def _docker_kind(argv: list[str]) -> str:
    if (
        len(argv) >= 6
        and argv[1] == "--host"
        and argv[3] == "--config"
    ):
        kind = argv[5]
        if kind == "image" and len(argv) >= 7:
            return "image"
        return kind
    raise AssertionError(f"unexpected docker argv shape: {argv!r}")


class FakeDocker:
    """A strict fake for the only subprocess boundary in isolated.py."""

    def __init__(self, image: str = IMG) -> None:
        self.image = image
        self.calls: list[dict[str, object]] = []
        self.create_id = CID
        self.write_cidfile = True
        self.cidfile_content: str | None = None
        self.image_result: isolated._RunResult | None = None
        self.image_hook = None
        self.create_result: isolated._RunResult | None = None
        self.create_hook = None
        self.start_result: isolated._RunResult | None = None
        self.start_hook = None
        self.cleanup_results: list[isolated._RunResult] = []
        self.kill_result: isolated._RunResult | None = None

    def kinds(self) -> list[str]:
        return [str(call["kind"]) for call in self.calls]

    def calls_of(self, kind: str) -> list[dict[str, object]]:
        return [call for call in self.calls if call["kind"] == kind]

    def __call__(
        self,
        argv: list[str],
        env: dict[str, str],
        stdin_data: bytes,
        cancel_event: object,
        deadline: float,
        stdout_limit: int,
        stderr_limit: int,
    ) -> isolated._RunResult:
        argv = list(argv)
        kind = _docker_kind(argv)
        record = {
            "kind": kind,
            "argv": argv,
            "env": dict(env),
            "stdin": bytes(stdin_data),
            "cancel_event": cancel_event,
            "deadline": deadline,
            "stdout_limit": stdout_limit,
            "stderr_limit": stderr_limit,
        }
        self.calls.append(record)

        if kind == "image":
            if self.image_hook is not None:
                self.image_hook(record)
            if self.image_result is not None:
                return self.image_result
            return isolated._RunResult(
                0, (self.image + "\n").encode("ascii"), b"", None
            )
        if kind == "create":
            if self.write_cidfile:
                cidfile = argv[argv.index("--cidfile") + 1]
                content = (
                    self.cidfile_content
                    if self.cidfile_content is not None
                    else self.create_id + "\n"
                )
                Path(cidfile).write_text(content, encoding="ascii")
            if self.create_hook is not None:
                self.create_hook(record)
            if self.create_result is not None:
                return self.create_result
            return isolated._RunResult(
                0, (self.create_id + "\n").encode("ascii"), b"", None
            )
        if kind == "start":
            if self.start_hook is not None:
                self.start_hook(record)
            if self.start_result is not None:
                return self.start_result
            return isolated._RunResult(0, runner_bytes(), b"", None)
        if kind == "rm":
            if self.cleanup_results:
                return self.cleanup_results.pop(0)
            return isolated._RunResult(0, b"", b"", None)
        if kind == "kill":
            if self.kill_result is not None:
                return self.kill_result
            return isolated._RunResult(0, b"", b"", None)
        raise AssertionError(f"unexpected docker command kind: {kind}")


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self._project = tempfile.TemporaryDirectory(
            prefix="cb-isolated-project-"
        )
        self._outside = tempfile.TemporaryDirectory(
            prefix="cb-isolated-outside-"
        )
        self.addCleanup(self._project.cleanup)
        self.addCleanup(self._outside.cleanup)
        self.root = Path(self._project.name)
        self.outside = Path(self._outside.name)

    def write(
        self,
        rel: str,
        content: str | bytes,
        *,
        root: Path | None = None,
    ) -> Path:
        base = root or self.root
        path = base / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            path.write_text(content, encoding="utf-8")
        return path

    def one_test(self, name: str = "test_sample.py") -> Path:
        return self.write(
            name,
            "import unittest\n"
            "class Sample(unittest.TestCase):\n"
            f"    # {HOST_SECRET}\n"
            "    def test_ok(self):\n"
            "        self.assertEqual(1 + 1, 2)\n",
        )

    def invoke(
        self,
        fake: FakeDocker,
        *,
        command: object = CMD,
        image: object = IMG,
        root: object | None = None,
        cancel: object | None = None,
        preflight: tuple[object, object] = (CTX, None),
    ) -> dict[str, object]:
        event = cancel if cancel is not None else threading.Event()
        cwd = self.root if root is None else root
        with mock.patch.object(
            isolated, "_preflight_docker", return_value=preflight
        ), mock.patch.object(isolated, "_run_bounded", side_effect=fake):
            return isolated.run_isolated(command, str(cwd), event, image)

    def assert_contract(self, result: dict[str, object]) -> None:
        self.assertEqual(set(result), EXPECTED_KEYS)
        self.assertIsInstance(result["command"], str)
        self.assertIs(type(result["ok"]), bool)
        self.assertIs(type(result["executed"]), bool)
        self.assertIsInstance(result["reason"], str)
        self.assertIs(type(result["files_checked"]), int)
        self.assertGreaterEqual(result["files_checked"], 0)
        self.assertLessEqual(len(result["reason"]), isolated.MAX_REASON_CHARS)
        self.assertNotIn("\n", result["reason"])

    def assert_only_own_container_cleaned(
        self,
        fake: FakeDocker,
        container_id: str,
    ) -> None:
        cleaned: list[list[str]] = []
        for call in fake.calls:
            kind = call["kind"]
            if kind not in ("rm", "kill"):
                continue
            argv = call["argv"]
            args = argv[5:]
            cleaned.append(args)
            self.assertIn(container_id, args)
            self.assertNotIn("--all", args)
            self.assertNotIn("prune", args)
            self.assertNotIn("ps", args)
            self.assertNotIn("stop", args)
            self.assertEqual(
                args[-1],
                container_id,
                "cleanup must target only the returned container ID",
            )
        self.assertTrue(cleaned, "expected cleanup of the owned container")


class ContractTests(_Case):
    @requires_posix
    def test_only_exact_command_and_immutable_sha256_image_are_accepted(self):
        with mock.patch.object(
            isolated, "_preflight_docker", side_effect=AssertionError("preflight")
        ), mock.patch.object(
            isolated, "_run_bounded", side_effect=AssertionError("docker")
        ):
            bad_commands: list[object] = [
                "builtin:python-syntax",
                "isolated:python-unittest ",
                "isolated:python-pytest",
                None,
                123,
            ]
            for command in bad_commands:
                with self.subTest(command=command):
                    result = isolated.run_isolated(
                        command, str(self.root), threading.Event(), IMG
                    )
                    self.assert_contract(result)
                    self.assertFalse(result["ok"])
                    self.assertFalse(result["executed"])
                    self.assertEqual(result["files_checked"], 0)

            bad_images: list[object] = [
                "python:3.12",
                "sha256:" + "A" * 64,
                "sha256:" + "a" * 63,
                "sha256:" + "a" * 65,
                "sha256:abc",
                "   sha256:" + "a" * 64,
                "sha256:" + "a" * 64 + " ",
                None,
                123,
                b"sha256:" + b"a" * 64,
            ]
            for image in bad_images:
                with self.subTest(image=image):
                    result = isolated.run_isolated(
                        CMD, str(self.root), threading.Event(), image
                    )
                    self.assert_contract(result)
                    self.assertFalse(result["ok"])
                    self.assertFalse(result["executed"])
                    self.assertEqual(result["files_checked"], 0)

    def test_invalid_and_precancelled_events_are_refused(self):
        with mock.patch.object(
            isolated, "_preflight_docker", side_effect=AssertionError("preflight")
        ), mock.patch.object(
            isolated, "_run_bounded", side_effect=AssertionError("docker")
        ):
            invalid = isolated.run_isolated(CMD, str(self.root), object(), IMG)
            self.assert_contract(invalid)
            self.assertFalse(invalid["ok"])
            self.assertFalse(invalid["executed"])

            event = threading.Event()
            event.set()
            cancelled = isolated.run_isolated(CMD, str(self.root), event, IMG)
            self.assert_contract(cancelled)
            self.assertFalse(cancelled["ok"])
            self.assertFalse(cancelled["executed"])
            self.assertIn("已取消", cancelled["reason"])

    def test_platform_refusal_and_invalid_cwd_fail_closed(self):
        with mock.patch.object(
            isolated, "_preflight_docker", side_effect=AssertionError("preflight")
        ):
            with mock.patch.object(isolated.os, "name", "nt"):
                result = isolated.run_isolated(
                    CMD, str(self.root), threading.Event(), IMG
                )
            self.assert_contract(result)
            self.assertFalse(result["ok"])
            self.assertFalse(result["executed"])
            self.assertIn("POSIX", result["reason"])

        fake = FakeDocker()
        result = self.invoke(fake, root=str(self.root / "missing"))
        self.assert_contract(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["executed"])
        self.assertEqual(fake.calls, [])

    def test_command_echo_is_single_line_and_bounded(self):
        with mock.patch.object(
            isolated, "_preflight_docker", side_effect=AssertionError("preflight")
        ):
            result = isolated.run_isolated(
                "bad\ncommand\t" + "x" * 1000,
                str(self.root),
                threading.Event(),
                IMG,
            )
        self.assert_contract(result)
        self.assertNotIn("\n", result["command"])
        self.assertLessEqual(len(result["command"]), 200)

    def test_docker_env_is_fixed_and_ignores_host_environment(self):
        with mock.patch.dict(
            os.environ,
            {
                "DOCKER_HOST": "tcp://198.51.100.10:2375",
                "DOCKER_AUTH_CONFIG": HOST_SECRET,
                "DOCKER_CONFIG": "/host/docker-config",
                "HOME": "/host/home",
                "TMPDIR": "/host/tmp",
                "HTTP_PROXY": "http://198.51.100.10:8080",
            },
            clear=False,
        ):
            env = isolated._docker_env("/private/empty-config")
        self.assertEqual(
            env,
            {
                "PATH": "/usr/bin:/bin",
                "HOME": "/private/empty-config",
                "DOCKER_CONFIG": "/private/empty-config",
                "TMPDIR": "/tmp",
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
                "DOCKER_CLI_HINTS": "false",
            },
        )
        for value in env.values():
            self.assertNotIn(HOST_SECRET, value)
            self.assertNotIn("/host/", value)

    def test_fixed_tilde_path_uses_passwd_not_home_environment(self):
        if isolated.pwd is None:
            self.skipTest("pwd unavailable")
        home = isolated.pwd.getpwuid(os.geteuid()).pw_dir
        with mock.patch.dict(os.environ, {"HOME": "/hostile/home"}):
            expanded = isolated._expand_fixed_path(
                "~/.docker/run/docker.sock"
            )
        self.assertEqual(expanded, home.rstrip("/") + "/.docker/run/docker.sock")
        self.assertIsNone(isolated._expand_fixed_path("relative/docker"))
        self.assertIsNone(isolated._expand_fixed_path("/tmp/../bin/docker"))

    def test_runner_script_compiles_but_is_never_executed_on_host(self):
        compile(isolated._RUNNER, "<isolated-runner>", "exec")
        self.assertIn("unittest", isolated._RUNNER)
        self.assertIn('pattern="test*.py"', isolated._RUNNER)


class PreflightTests(_Case):
    @requires_posix
    def test_missing_docker_cli_and_socket_are_refused(self):
        missing_bin = self.outside / "missing-docker"
        missing_sock = self.outside / "missing.sock"
        with mock.patch.object(
            isolated, "_DOCKER_BINARY_CANDIDATES", (str(missing_bin),)
        ), mock.patch.object(
            isolated, "_DOCKER_SOCKET_CANDIDATES", (str(missing_sock),)
        ):
            ctx, problem = isolated._preflight_docker()
        self.assertIsNone(ctx)
        self.assertIn("Docker CLI", problem or "")

    @requires_posix
    def test_trusted_fixture_socket_and_binary_are_accepted(self):
        bin_dir = Path(os.path.realpath(self.outside)) / "bin"
        bin_dir.mkdir(mode=0o700)
        binary = bin_dir / "docker"
        binary.write_bytes(b"#!/bin/sh\nexit 99\n")
        binary.chmod(0o700)

        # Keep the Unix socket path short (macOS sockaddr_un limit).
        sock_dir = Path(
            tempfile.mkdtemp(prefix="cbi-s-", dir="/tmp")
        )
        self.addCleanup(shutil.rmtree, sock_dir, True)
        sock_dir.chmod(0o700)
        sock_path = sock_dir / "d.sock"
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(sock_path))
        self.addCleanup(listener.close)

        with mock.patch.object(
            isolated, "_DOCKER_BINARY_CANDIDATES", (str(binary),)
        ), mock.patch.object(
            isolated, "_DOCKER_SOCKET_CANDIDATES", (str(sock_path),)
        ):
            ctx, problem = isolated._preflight_docker()
        self.assertIsNone(problem)
        self.assertIsNotNone(ctx)
        assert ctx is not None
        self.assertEqual(ctx.binary, str(binary))
        self.assertEqual(ctx.socket_path, str(sock_path))

    @requires_posix
    def test_writable_or_symlinked_docker_cli_is_refused(self):
        bin_dir = Path(os.path.realpath(self.outside)) / "bin"
        bin_dir.mkdir(mode=0o700)
        binary = bin_dir / "docker"
        binary.write_bytes(b"#!/bin/sh\nexit 99\n")
        binary.chmod(0o700)
        sock_path = self.outside / "missing.sock"

        with mock.patch.object(
            isolated, "_DOCKER_BINARY_CANDIDATES", (str(binary),)
        ), mock.patch.object(
            isolated, "_DOCKER_SOCKET_CANDIDATES", (str(sock_path),)
        ):
            binary.chmod(0o720)
            ctx, problem = isolated._preflight_docker()
            self.assertIsNone(ctx)
            self.assertIn("Docker CLI 不可信", problem or "")
            binary.chmod(0o700)

            linked = bin_dir / "docker-link"
            os.symlink(binary, linked)
            with mock.patch.object(
                isolated, "_DOCKER_BINARY_CANDIDATES", (str(linked),)
            ):
                ctx, problem = isolated._preflight_docker()
            self.assertIsNone(ctx)
            self.assertIn("Docker CLI 不可信", problem or "")

    @requires_posix
    def test_world_writable_or_regular_file_socket_is_refused(self):
        bin_dir = Path(os.path.realpath(self.outside)) / "bin"
        bin_dir.mkdir(mode=0o700)
        binary = bin_dir / "docker"
        binary.write_bytes(b"#!/bin/sh\nexit 99\n")
        binary.chmod(0o700)

        sock_dir = Path(
            tempfile.mkdtemp(prefix="cbi-s-", dir="/tmp")
        )
        self.addCleanup(shutil.rmtree, sock_dir, True)
        sock_dir.chmod(0o700)
        sock_path = sock_dir / "d.sock"
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(sock_path))
        self.addCleanup(listener.close)

        with mock.patch.object(
            isolated, "_DOCKER_BINARY_CANDIDATES", (str(binary),)
        ), mock.patch.object(
            isolated, "_DOCKER_SOCKET_CANDIDATES", (str(sock_path),)
        ):
            sock_path.chmod(0o666)
            ctx, problem = isolated._preflight_docker()
            self.assertIsNone(ctx)
            self.assertIn("Unix socket 不可信", problem or "")
            sock_path.chmod(0o600)

            fake_socket = sock_dir / "regular.sock"
            fake_socket.write_text("not a socket", encoding="utf-8")
            with mock.patch.object(
                isolated, "_DOCKER_SOCKET_CANDIDATES", (str(fake_socket),)
            ):
                ctx, problem = isolated._preflight_docker()
            self.assertIsNone(ctx)
            self.assertIn("Unix socket 不可信", problem or "")

            missing_sock = sock_dir / "missing.sock"
            with mock.patch.object(
                isolated, "_DOCKER_SOCKET_CANDIDATES", (str(missing_sock),)
            ):
                ctx, problem = isolated._preflight_docker()
            self.assertIsNone(ctx)
            self.assertIn("未找到可信", problem or "")


class IsolatedRunTests(_Case):
    @requires_posix
    def test_success_sends_bounded_snapshot_with_hardened_container_flags(self):
        self.one_test("tests/test_ok.py")
        self.write("lib/helper.py", "VALUE = 1\n")
        self.write("notes.txt", "not python\n")
        self.write(".hidden.py", "x = 1\n")
        self.write("secrets.py", "TOKEN = 'do not send'\n")
        self.write("tests/test_credentials.py", "TOKEN = 'do not send'\n")
        self.write("venv/skip.py", "x = 1\n")
        self.write("node_modules/skip.py", "x = 1\n")
        outside_py = self.write(
            "outside.py", "OUTSIDE_SECRET = 'never read'\n", root=self.outside
        )
        os.symlink(outside_py, self.root / "linked.py")
        os.symlink(self.outside, self.root / "linked-dir")
        hard_source = self.write("hard_source.py", "x = 1\n")
        os.link(hard_source, self.root / "hard_link.py")

        fake = FakeDocker()
        fake.start_result = isolated._RunResult(
            0, runner_bytes(tests_run=3), b"", None
        )
        with mock.patch.dict(
            os.environ,
            {
                "CB_ISOLATED_HOST_SENTINEL": HOST_SECRET,
                "DOCKER_HOST": "tcp://198.51.100.10:2375",
            },
            clear=False,
        ):
            result = self.invoke(fake)

        self.assert_contract(result)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["executed"])
        self.assertEqual(result["files_checked"], 2)
        self.assertEqual(fake.kinds(), ["image", "create", "start", "rm"])
        self.assertNotIn(HOST_SECRET, result["reason"])
        self.assertNotIn("tests/test_ok.py", result["reason"])
        self.assertIn("3", result["reason"])

        image_call = fake.calls_of("image")[0]
        self.assertEqual(image_call["stdin"], b"")
        self.assertEqual(
            image_call["argv"][-5:],
            ["inspect", "--format", "{{.Id}}", "--", IMG],
        )
        self.assertEqual(
            image_call["argv"][:5],
            [CTX.binary, "--host", "unix://" + CTX.socket_path, "--config",
             image_call["argv"][4]],
        )
        config_dir = image_call["argv"][4]
        self.assertTrue(image_call["argv"][4].startswith("/tmp/cb-isolated-"))

        create_call = fake.calls_of("create")[0]
        create_args = create_call["argv"][6:]
        self.assertIn("--interactive", create_args)
        self.assertIn("--log-driver=none", create_args)
        self.assertIn("--pull=never", create_args)
        self.assertEqual(
            create_args[create_args.index("--network") + 1], "none"
        )
        self.assertIn("--read-only", create_args)
        self.assertEqual(create_args[create_args.index("--user") + 1],
                         "65534:65534")
        self.assertEqual(
            create_args[create_args.index("--cap-drop") + 1], "ALL"
        )
        self.assertEqual(
            create_args[create_args.index("--security-opt") + 1],
            "no-new-privileges=true",
        )
        for flag in ("--pids-limit", "--memory", "--memory-swap", "--cpus",
                     "--ulimit"):
            self.assertIn(flag, create_args)
            self.assertTrue(create_args[create_args.index(flag) + 1])
        tmpfs = create_args[create_args.index("--tmpfs") + 1]
        self.assertTrue(tmpfs.startswith("/tmp:rw,noexec,nosuid,nodev,size="))
        self.assertEqual(create_args[create_args.index("--workdir") + 1], "/tmp")
        self.assertEqual(
            create_args[create_args.index("--entrypoint") + 1], "python3"
        )
        forbidden = {
            "--volume", "-v", "--mount", "--bind", "--env", "--env-file",
            "--privileged", "--device", "--pid", "--ipc", "--uts",
            "--add-host", "--network=host",
        }
        self.assertFalse(forbidden.intersection(create_args))
        image_at = create_args.index(IMG)
        self.assertEqual(
            create_args[image_at + 1:],
            ["-I", "-B", "-S", "-c", isolated._RUNNER],
        )
        cidfile = create_args[create_args.index("--cidfile") + 1]
        self.assertTrue(cidfile.startswith(config_dir + "/"))
        self.assertFalse(os.path.exists(cidfile))

        expected_env_keys = {
            "PATH", "HOME", "DOCKER_CONFIG", "TMPDIR", "LANG", "LC_ALL",
            "DOCKER_CLI_HINTS",
        }
        for call in fake.calls:
            self.assertEqual(set(call["env"]), expected_env_keys)
            self.assertNotIn("CB_ISOLATED_HOST_SENTINEL", call["env"])
            self.assertEqual(call["env"]["DOCKER_CONFIG"], config_dir)
            self.assertEqual(call["env"]["HOME"], config_dir)
            serialized_env = "\0".join(
                f"{k}={v}" for k, v in call["env"].items()
            )
            self.assertNotIn(HOST_SECRET, serialized_env)

        start_call = fake.calls_of("start")[0]
        self.assertEqual(
            start_call["argv"][5:],
            ["start", "--attach", "--interactive", CID],
        )
        snapshot_bytes = start_call["stdin"]
        self.assertNotIn(self.root.as_posix().encode(), snapshot_bytes)
        self.assertNotIn(HOST_SECRET.encode(), snapshot_bytes)
        snapshot = json.loads(snapshot_bytes.decode("ascii"))
        self.assertEqual(snapshot["version"], 1)
        files = {
            item["path"]: base64.b64decode(item["data"].encode("ascii"))
            for item in snapshot["files"]
        }
        self.assertEqual(
            set(files), {"tests/test_ok.py", "lib/helper.py"}
        )
        self.assertEqual(files["lib/helper.py"], b"VALUE = 1\n")
        self.assertIn(HOST_SECRET.encode(), files["tests/test_ok.py"])
        self.assertNotIn("OUTSIDE_SECRET", files["tests/test_ok.py"].decode())

        self.assert_only_own_container_cleaned(fake, CID)
        rm_call = fake.calls_of("rm")[0]
        self.assertEqual(rm_call["argv"][5:], ["rm", "--force", CID])
        self.assertFalse(os.path.exists(config_dir))

    @requires_posix
    def test_empty_or_only_non_python_sample_is_refused_before_create(self):
        self.write("notes.txt", "nothing to test\n")
        self.write("secrets.py", "x = 1\n")
        self.write(".hidden.py", "x = 1\n")
        fake = FakeDocker()
        result = self.invoke(fake)
        self.assert_contract(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["executed"])
        self.assertEqual(result["files_checked"], 0)
        self.assertEqual(fake.kinds(), ["image"])
        self.assertIn("空样本", result["reason"])

    @requires_posix
    def test_links_only_sample_is_never_read_or_sent(self):
        outside_py = self.write(
            "outside.py", "OUTSIDE = 'must not leave'\n", root=self.outside
        )
        os.symlink(outside_py, self.root / "linked.py")
        os.symlink(self.outside, self.root / "linked-dir")
        source = self.write("source.py", "x = 1\n")
        os.link(source, self.root / "hard.py")
        fake = FakeDocker()
        result = self.invoke(fake)
        self.assert_contract(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["executed"])
        self.assertEqual(result["files_checked"], 0)
        self.assertEqual(fake.kinds(), ["image"])
        for call in fake.calls:
            self.assertNotIn(b"OUTSIDE", call["stdin"])

    @requires_posix
    def test_path_race_open_failure_aborts_before_create(self):
        self.write("test_race.py", "x = 1\n")
        real_open = os.open

        def racing_open(path, flags, mode=0o777, *, dir_fd=None):
            if path == "test_race.py" and not (flags & os.O_DIRECTORY):
                raise OSError(errno.ELOOP, "replaced by link")
            return real_open(path, flags, mode, dir_fd=dir_fd)

        fake = FakeDocker()
        with mock.patch.object(isolated.os, "open", side_effect=racing_open):
            result = self.invoke(fake)
        self.assert_contract(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["executed"])
        self.assertEqual(result["files_checked"], 0)
        self.assertEqual(fake.kinds(), ["image"])
        self.assertNotIn(OUTPUT_SECRET, result["reason"])

    @requires_posix
    def test_file_mutation_during_read_aborts_before_create(self):
        self.write("test_race.py", "x=1\n")
        real_read = os.read
        injected = {"done": False}

        def racing_read(fd, amount):
            data = real_read(fd, amount)
            if (
                not injected["done"]
                and data == b"x=1\n"
            ):
                injected["done"] = True
                return data + b"EXTRA"
            return data

        fake = FakeDocker()
        with mock.patch.object(isolated.os, "read", side_effect=racing_read):
            result = self.invoke(fake)
        self.assertTrue(injected["done"])
        self.assert_contract(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["executed"])
        self.assertEqual(fake.kinds(), ["image"])
        self.assertIn("变化", result["reason"])

    @requires_posix
    def test_cancel_during_snapshot_aborts_before_create(self):
        self.write("test_cancel.py", "x=1\n")
        real_read = os.read
        event = threading.Event()

        def cancelling_read(fd, amount):
            data = real_read(fd, amount)
            if data == b"x=1\n":
                event.set()
            return data

        fake = FakeDocker()
        with mock.patch.object(isolated.os, "read", side_effect=cancelling_read):
            result = self.invoke(fake, cancel=event)
        self.assert_contract(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["executed"])
        self.assertEqual(fake.kinds(), ["image"])
        self.assertIn("已取消", result["reason"])

    @requires_posix
    def test_snapshot_limits_are_finite(self):
        cases = [
            ("file_bytes", "MAX_FILE_BYTES", 4, "test_long.py", "x" * 10),
            ("files", "MAX_FILES", 1, None, None),
            ("depth", "MAX_DEPTH", 0, "sub/test_deep.py", "x = 1\n"),
            ("entries", "MAX_ENTRIES", 1, None, None),
        ]
        for label, constant, value, rel, content in cases:
            with self.subTest(label=label):
                root = Path(
                    tempfile.mkdtemp(prefix="cb-isolated-limit-")
                )
                self.addCleanup(shutil.rmtree, root, True)
                if rel is None:
                    for index in range(2):
                        self.write(
                            f"test_{index}.py", "x = 1\n", root=root
                        )
                else:
                    self.write(rel, content or "x = 1\n", root=root)
                fake = FakeDocker()
                with mock.patch.object(isolated, constant, value):
                    result = self.invoke(fake, root=root)
                self.assert_contract(result)
                self.assertFalse(result["ok"])
                self.assertFalse(result["executed"])
                self.assertEqual(fake.kinds(), ["image"])

    @requires_posix
    def test_actual_file_swap_to_symlink_before_open_fails_closed(self):
        target = self.write("test_race.py", "project_value = 1\n")
        outside = self.write(
            "outside_valid.py", "OUTSIDE_VALUE = 1\n", root=self.outside
        )
        swapped = {"done": False}
        real_open = os.open

        def swapping_open(path, flags, mode=0o777, *, dir_fd=None):
            if (
                dir_fd is not None
                and path == "test_race.py"
                and not swapped["done"]
            ):
                swapped["done"] = True
                os.unlink(target)
                os.symlink(outside, target)
            return real_open(path, flags, mode, dir_fd=dir_fd)

        fake = FakeDocker()
        with mock.patch.object(isolated.os, "open", side_effect=swapping_open):
            result = self.invoke(fake)
        self.assertTrue(swapped["done"])
        self.assert_contract(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["executed"])
        self.assertEqual(result["files_checked"], 0)
        self.assertEqual(fake.kinds(), ["image"])
        self.assertIn("test_race.py", result["reason"])

    @requires_posix
    def test_actual_directory_swap_to_symlink_before_open_fails_closed(self):
        self.write("sub/test_inside.py", "INSIDE = 1\n")
        self.write(
            "outside_secret.py", "OUTSIDE_SECRET = 1\n", root=self.outside
        )
        sub = self.root / "sub"
        old_sub = self.root / "sub-old"
        swapped = {"done": False}
        real_open = os.open

        def swapping_open(path, flags, mode=0o777, *, dir_fd=None):
            if (
                dir_fd is not None
                and path == "sub"
                and (flags & os.O_DIRECTORY)
                and not swapped["done"]
            ):
                swapped["done"] = True
                os.rename(sub, old_sub)
                os.symlink(self.outside, sub)
            return real_open(path, flags, mode, dir_fd=dir_fd)

        fake = FakeDocker()
        with mock.patch.object(isolated.os, "open", side_effect=swapping_open):
            result = self.invoke(fake)
        self.assertTrue(swapped["done"])
        self.assert_contract(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["executed"])
        self.assertEqual(result["files_checked"], 0)
        self.assertEqual(fake.kinds(), ["image"])
        self.assertIn("目录在检查期间", result["reason"])
        self.assertNotIn("OUTSIDE_SECRET", json.dumps(fake.calls, default=str))

    @requires_posix
    def test_directory_mutation_during_scan_fails_closed(self):
        self.write("test_first.py", "x = 1\n")
        real_read = isolated._Snapshotter._read_regular_file
        changed = {"done": False}

        def read_then_add(
            snapshotter,
            dir_fd,
            name,
            before,
            rel_display,
        ):
            data = real_read(snapshotter, dir_fd, name, before, rel_display)
            if not changed["done"]:
                changed["done"] = True
                self.write("late.py", "y = 2\n")
            return data

        fake = FakeDocker()
        with mock.patch.object(
            isolated._Snapshotter, "_read_regular_file", new=read_then_add
        ):
            result = self.invoke(fake)
        self.assertTrue(changed["done"])
        self.assert_contract(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["executed"])
        self.assertEqual(result["files_checked"], 1)
        self.assertEqual(fake.kinds(), ["image"])
        self.assertIn("目录在检查期间发生变化", result["reason"])


class ResultValidationTests(_Case):
    @requires_posix
    def test_test_failure_is_not_green_and_raw_output_is_not_returned(self):
        self.one_test()
        fake = FakeDocker()
        fake.start_result = isolated._RunResult(
            1,
            runner_bytes(
                tests_run=2, failures=1, ok=False, errors=0
            ),
            (OUTPUT_SECRET + "\nTraceback...").encode(),
            None,
        )
        result = self.invoke(fake)
        self.assert_contract(result)
        self.assertFalse(result["ok"])
        self.assertTrue(result["executed"])
        self.assertIn("失败 1", result["reason"])
        self.assertNotIn(OUTPUT_SECRET, result["reason"])
        self.assertNotIn("Traceback", result["reason"])
        self.assertEqual(fake.kinds(), ["image", "create", "start", "rm"])
        self.assert_only_own_container_cleaned(fake, CID)

    @requires_posix
    def test_zero_tests_skipped_xfail_or_inconsistent_reports_never_pass(self):
        self.one_test()
        scenarios: list[tuple[str, int, dict[str, object]]] = [
            ("zero_tests", 0, runner_payload(tests_run=0, ok=True)),
            ("skipped", 0, runner_payload(tests_run=1, skipped=1, ok=True)),
            (
                "expected_failure",
                0,
                runner_payload(
                    tests_run=1, expected_failures=1, ok=True
                ),
            ),
            (
                "unexpected_success",
                0,
                runner_payload(
                    tests_run=1, unexpected_successes=1, ok=True
                ),
            ),
            ("claimed_ok_failure", 0, runner_payload(failures=1, ok=True)),
            ("claim_ok_rc_nonzero", 1, runner_payload(ok=True)),
            ("claimed_failure", 0, runner_payload(ok=False)),
            (
                "nonzero_with_failure",
                1,
                runner_payload(failures=1, ok=False),
            ),
            (
                "errors",
                0,
                runner_payload(tests_run=1, errors=1, ok=False),
            ),
        ]
        for label, returncode, payload in scenarios:
            with self.subTest(label=label):
                fake = FakeDocker()
                encoded = (
                    json.dumps(payload, separators=(",", ":"), sort_keys=True)
                    + "\n"
                ).encode("ascii")
                fake.start_result = isolated._RunResult(
                    returncode, encoded, b"", None
                )
                result = self.invoke(fake)
                self.assert_contract(result)
                self.assertFalse(result["ok"], result)
                self.assertTrue(result["executed"])
                self.assertEqual(
                    fake.kinds(), ["image", "create", "start", "rm"]
                )
                self.assert_only_own_container_cleaned(fake, CID)
                self.assertNotIn(OUTPUT_SECRET, result["reason"])

    @requires_posix
    def test_malformed_or_extra_output_never_passes(self):
        self.one_test()
        payloads = [
            b"garbage",
            b"noise\n" + runner_bytes(),
            b"noise " + runner_bytes(),
            runner_bytes() + b"extra",
            b"\n",
            b'{"version":1,"ok":true}\n',
            json.dumps(
                {**runner_payload(), "extra": 1},
                separators=(",", ":"),
            ).encode("ascii"),
            json.dumps(
                {**runner_payload(), "tests_run": True},
                separators=(",", ":"),
            ).encode("ascii"),
            json.dumps(
                {**runner_payload(), "tests_run": "1"},
                separators=(",", ":"),
            ).encode("ascii"),
            json.dumps(
                {**runner_payload(), "tests_run": -1},
                separators=(",", ":"),
            ).encode("ascii"),
            json.dumps(
                {**runner_payload(), "ok": 1},
                separators=(",", ":"),
            ).encode("ascii"),
            b"\xff\xfe",
            b"x" * 5000,
        ]
        for raw in payloads:
            with self.subTest(raw=raw[:40]):
                fake = FakeDocker()
                fake.start_result = isolated._RunResult(0, raw, b"", None)
                result = self.invoke(fake)
                self.assert_contract(result)
                self.assertFalse(result["ok"], result)
                self.assertEqual(result["files_checked"], 1)
                self.assertNotIn("garbage", result["reason"])
                self.assert_not_in_raw_output(result, raw)
                self.assert_only_own_container_cleaned(fake, CID)

    def assert_not_in_raw_output(
        self, result: dict[str, object], raw: bytes
    ) -> None:
        reason = str(result["reason"])
        if len(raw) <= 100:
            try:
                text = raw.decode("ascii").strip()
            except UnicodeError:
                return
            if text:
                self.assertNotIn(text, reason)


class CancellationAndCleanupTests(_Case):
    @requires_posix
    def test_cancel_after_image_inspect_stops_before_snapshot_or_create(self):
        self.one_test()
        event = threading.Event()
        fake = FakeDocker()
        fake.image_hook = lambda _record: event.set()
        result = self.invoke(fake, cancel=event)
        self.assert_contract(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["executed"])
        self.assertEqual(fake.kinds(), ["image"])
        self.assertIn("已取消", result["reason"])

    @requires_posix
    def test_cancel_after_snapshot_stops_before_create(self):
        self.one_test()
        event = threading.Event()
        original = isolated._encode_snapshot

        def encoding(files):
            event.set()
            return original(files)

        fake = FakeDocker()
        with mock.patch.object(
            isolated, "_encode_snapshot", side_effect=encoding
        ):
            result = self.invoke(fake, cancel=event)
        self.assert_contract(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["executed"])
        self.assertEqual(fake.kinds(), ["image"])
        self.assertIn("已取消", result["reason"])

    @requires_posix
    def test_cancel_during_start_cleans_only_owned_container(self):
        self.one_test()
        fake = FakeDocker()
        fake.create_id = CID2
        fake.start_result = isolated._RunResult(
            None, b"", b"", "cancelled"
        )
        result = self.invoke(fake)
        self.assert_contract(result)
        self.assertFalse(result["ok"])
        self.assertTrue(result["executed"])
        self.assertIn("已取消", result["reason"])
        self.assertEqual(fake.kinds(), ["image", "create", "start", "rm"])
        self.assert_only_own_container_cleaned(fake, CID2)
        start_call = fake.calls_of("start")[0]
        self.assertEqual(start_call["argv"][-1], CID2)

    @requires_posix
    def test_timeout_and_output_limit_during_start_cleanup_owned_container(self):
        self.one_test()
        for error, needle in (
            ("timeout", "时间上限"),
            ("output_limit", "输出超过上限"),
            ("io", "通信失败"),
        ):
            with self.subTest(error=error):
                fake = FakeDocker()
                fake.start_result = isolated._RunResult(
                    None, b"", b"", error
                )
                result = self.invoke(fake)
                self.assert_contract(result)
                self.assertFalse(result["ok"])
                self.assertTrue(result["executed"])
                self.assertIn(needle, result["reason"])
                self.assertEqual(
                    fake.kinds(), ["image", "create", "start", "rm"]
                )
                self.assert_only_own_container_cleaned(fake, CID)

    @requires_posix
    def test_create_timeout_with_cidfile_cleans_own_partial_container(self):
        self.one_test()
        fake = FakeDocker()
        fake.create_id = CID2
        fake.create_result = isolated._RunResult(
            None, b"", b"", "timeout"
        )
        result = self.invoke(fake)
        self.assert_contract(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["executed"])
        self.assertIn("创建时间上限", result["reason"])
        self.assertEqual(fake.kinds(), ["image", "create", "rm"])
        self.assert_only_own_container_cleaned(fake, CID2)
        rm_call = fake.calls_of("rm")[0]
        self.assertEqual(rm_call["argv"][5:], ["rm", "--force", CID2])

    @requires_posix
    def test_create_failure_without_any_container_id_never_cleans_others(self):
        self.one_test()
        fake = FakeDocker()
        fake.write_cidfile = False
        fake.create_result = isolated._RunResult(1, b"", b"secret", None)
        result = self.invoke(fake)
        self.assert_contract(result)
        self.assertFalse(result["ok"])
        self.assertFalse(result["executed"])
        self.assertEqual(fake.kinds(), ["image", "create"])
        self.assertIn("未回退", result["reason"])
        self.assertNotIn("secret", result["reason"])

    @requires_posix
    def test_cleanup_fallback_retries_only_same_id(self):
        self.one_test()
        fake = FakeDocker()
        fake.create_id = CID2
        fake.cleanup_results = [
            isolated._RunResult(1, b"", b"busy", None),
            isolated._RunResult(0, b"", b"", None),
        ]
        result = self.invoke(fake)
        self.assert_contract(result)
        self.assertTrue(result["ok"], result)
        self.assertEqual(
            fake.kinds(),
            ["image", "create", "start", "rm", "kill", "rm"],
        )
        self.assert_only_own_container_cleaned(fake, CID2)
        self.assertEqual(
            fake.calls_of("kill")[0]["argv"][5:],
            ["kill", CID2],
        )

    @requires_posix
    def test_unconfirmed_cleanup_forces_failure(self):
        self.one_test()
        fake = FakeDocker()
        fake.create_id = CID2
        fake.cleanup_results = [
            isolated._RunResult(1, b"", b"", None),
            isolated._RunResult(1, b"", b"", None),
        ]
        result = self.invoke(fake)
        self.assert_contract(result)
        self.assertFalse(result["ok"])
        self.assertTrue(result["executed"])
        self.assertIn("清理未确认", result["reason"])
        self.assertEqual(
            fake.kinds(),
            ["image", "create", "start", "rm", "kill", "rm"],
        )
        self.assert_only_own_container_cleaned(fake, CID2)

    @requires_posix
    def test_image_inspect_failures_never_create_or_cleanup(self):
        self.one_test()
        scenarios = [
            isolated._RunResult(
                0, (OTHER_IMG + "\n").encode("ascii"), b"", None
            ),
            isolated._RunResult(1, b"", b"RAW_STDERR_SECRET", None),
            isolated._RunResult(None, b"", b"", "timeout"),
            isolated._RunResult(None, b"", b"", "output_limit"),
            isolated._RunResult(None, b"", b"", "spawn"),
            isolated._RunResult(None, b"", b"", "io"),
            isolated._RunResult(None, b"", b"", "cancelled"),
        ]
        for outcome in scenarios:
            with self.subTest(error=outcome.error, rc=outcome.returncode):
                fake = FakeDocker()
                fake.image_result = outcome
                result = self.invoke(fake)
                self.assert_contract(result)
                self.assertFalse(result["ok"])
                self.assertFalse(result["executed"])
                self.assertEqual(fake.kinds(), ["image"])
                self.assertNotIn("RAW_STDERR_SECRET", result["reason"])


class _FakePopen:
    """Mock Popen backed by in-process pipes; never starts a child process."""

    def __init__(
        self,
        *,
        stdout_bytes: bytes = b"",
        stderr_bytes: bytes = b"",
        returncode: int = 0,
        hang: bool = False,
        pid: int = 123456789,
    ) -> None:
        self.pid = pid
        self.returncode: int | None = None
        self._rc = returncode
        self._hang = hang
        self._killed = False
        in_r, in_w = os.pipe()
        out_r, out_w = os.pipe()
        err_r, err_w = os.pipe()
        self.input_reader = os.fdopen(in_r, "rb", buffering=0)
        self.stdin = os.fdopen(in_w, "wb", buffering=0)
        self.stdout = os.fdopen(out_r, "rb", buffering=0)
        self.stderr = os.fdopen(err_r, "rb", buffering=0)
        self._writers = [out_w, err_w]
        if not hang:
            if stdout_bytes:
                os.write(out_w, stdout_bytes)
            if stderr_bytes:
                os.write(err_w, stderr_bytes)
            os.close(out_w)
            os.close(err_w)
            self._writers = []

    def poll(self) -> int | None:
        if self._hang and not self._killed:
            return None
        if self.returncode is None:
            self.returncode = self._rc
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if self._hang and not self._killed:
            raise subprocess.TimeoutExpired("fake", timeout)
        self.returncode = self._rc
        return self._rc

    def kill(self) -> None:
        self._killed = True
        self._hang = False
        self.returncode = self._rc
        for fd in self._writers:
            try:
                os.close(fd)
            except OSError:
                pass
        self._writers = []

    def close(self) -> None:
        for stream in (
            self.stdin,
            self.stdout,
            self.stderr,
            self.input_reader,
        ):
            try:
                stream.close()
            except Exception:
                pass
        self.kill()


@requires_posix
class BoundedProcessTests(unittest.TestCase):
    def run_fake(
        self,
        fake_proc: _FakePopen,
        *,
        stdin: bytes = b"hello",
        timeout: float = 5.0,
        stdout_limit: int = 1024,
        stderr_limit: int = 1024,
        event: object | None = None,
    ) -> tuple[isolated._RunResult, list[tuple[list[str], dict[str, object]]]]:
        calls: list[tuple[list[str], dict[str, object]]] = []

        def fake_popen(argv, **kwargs):
            calls.append((list(argv), dict(kwargs)))
            return fake_proc

        event = event if event is not None else threading.Event()
        deadline = time.monotonic() + timeout
        with mock.patch.object(
            isolated.subprocess, "Popen", side_effect=fake_popen
        ), mock.patch.object(
            isolated.os, "killpg", side_effect=ProcessLookupError
        ):
            result = isolated._run_bounded(
                [CTX.binary, "--host", "unix://" + CTX.socket_path, "create"],
                isolated._docker_env("/private/config"),
                stdin,
                event,
                deadline,
                stdout_limit,
                stderr_limit,
            )
        self.addCleanup(fake_proc.close)
        return result, calls

    def test_fixed_argv_minimal_env_stdin_and_bounded_capture(self):
        fake_proc = _FakePopen(
            stdout_bytes=b"ok-out", stderr_bytes=b"ok-err", returncode=0
        )
        result, calls = self.run_fake(fake_proc, stdin=b"snapshot-bytes")
        self.assertEqual(len(calls), 1)
        argv, kwargs = calls[0]
        self.assertEqual(
            argv,
            [CTX.binary, "--host", "unix://" + CTX.socket_path, "create"],
        )
        self.assertEqual(kwargs["env"], isolated._docker_env("/private/config"))
        self.assertIs(kwargs["shell"], False)
        self.assertIs(kwargs["close_fds"], True)
        self.assertIs(kwargs["start_new_session"], True)
        self.assertEqual(kwargs["stdin"], subprocess.PIPE)
        self.assertEqual(kwargs["stdout"], subprocess.PIPE)
        self.assertEqual(kwargs["stderr"], subprocess.PIPE)
        self.assertEqual(result.error, None)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"ok-out")
        self.assertEqual(result.stderr, b"ok-err")
        self.assertEqual(fake_proc.input_reader.read(), b"snapshot-bytes")

    def test_output_limit_kills_and_does_not_transfer_raw_bytes(self):
        fake_proc = _FakePopen(
            stdout_bytes=b"x" * 100, returncode=0
        )
        result, _calls = self.run_fake(
            fake_proc, stdout_limit=8, stderr_limit=1024
        )
        self.assertEqual(result.error, "output_limit")
        self.assertIsNone(result.returncode)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, b"")
        self.assertTrue(fake_proc._killed)

    def test_stderr_limit_is_enforced(self):
        fake_proc = _FakePopen(
            stderr_bytes=b"e" * 100, returncode=0
        )
        result, _calls = self.run_fake(
            fake_proc, stdout_limit=1024, stderr_limit=8
        )
        self.assertEqual(result.error, "output_limit")
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, b"")

    def test_timeout_kills_without_waiting_for_hung_process(self):
        fake_proc = _FakePopen(stdout_bytes=b"", hang=True, returncode=0)
        started = time.monotonic()
        result, _calls = self.run_fake(fake_proc, timeout=0.05)
        elapsed = time.monotonic() - started
        self.assertEqual(result.error, "timeout")
        self.assertLess(elapsed, 2.0)
        self.assertTrue(fake_proc._killed)

    def test_cancellation_mid_run_kills_and_returns_cancelled(self):
        fake_proc = _FakePopen(stdout_bytes=b"", hang=True, returncode=0)

        class OnceEvent:
            def __init__(self) -> None:
                self.calls = 0

            def is_set(self) -> bool:
                self.calls += 1
                return self.calls >= 2

        result, _calls = self.run_fake(
            fake_proc, event=OnceEvent(), timeout=5.0
        )
        self.assertEqual(result.error, "cancelled")
        self.assertTrue(fake_proc._killed)

    def test_precancelled_and_spawn_failure_fail_closed(self):
        event = threading.Event()
        event.set()
        with mock.patch.object(
            isolated.subprocess, "Popen", side_effect=AssertionError("spawn")
        ):
            result = isolated._run_bounded(
                ["/usr/bin/docker"],
                isolated._docker_env("/private/config"),
                b"",
                event,
                time.monotonic() + 1.0,
                10,
                10,
            )
        self.assertEqual(result.error, "cancelled")
        with mock.patch.object(
            isolated.subprocess, "Popen", side_effect=OSError("HOST_SECRET")
        ):
            spawned = isolated._run_bounded(
                ["/usr/bin/docker"],
                isolated._docker_env("/private/config"),
                b"",
                threading.Event(),
                time.monotonic() + 1.0,
                10,
                10,
            )
        self.assertEqual(spawned.error, "spawn")
        self.assertEqual(spawned.stdout, b"")
        self.assertEqual(spawned.stderr, b"")


if __name__ == "__main__":
    unittest.main()
