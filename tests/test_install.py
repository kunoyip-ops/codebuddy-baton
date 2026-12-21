"""Offline, isolated tests for codebuddy-baton installer tooling.

Everything runs inside a temporary directory below the project tree; no real
user configuration, credentials, .runtime or workspaces directory is touched.
The only external commands are local fake CLI / fake npm scripts written by
the tests (Python launchers), so no network access or real npm/CodeBuddy
process is involved.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
INSTALLER = SCRIPTS / "install.py"
TMP_BASE = ROOT / "tests" / "_install_tmp"
PROC_BASE = TMP_BASE / f"proc-{os.getpid()}"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_spec = importlib.util.spec_from_file_location("cb_installer_under_test", INSTALLER)
assert _spec is not None and _spec.loader is not None
installer = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = installer
_spec.loader.exec_module(installer)


FAKE_CLI_SOURCE = (
    "import os, sys\n"
    "log = os.environ.get('CB_FAKE_LOG')\n"
    "if log:\n"
    "    with open(log, 'a', encoding='utf-8') as fh:\n"
    "        fh.write('codebuddy ' + ' '.join(sys.argv[1:]) + '\\n')\n"
    "if '--version' in sys.argv[1:]:\n"
    "    print('codebuddy-fake ' + os.environ.get('CB_FAKE_VERSION', '9.9.9-fake'))\n"
    "    raise SystemExit(0)\n"
    "raise SystemExit(0)\n"
)

FAKE_NPM_TEMPLATE = '''import os, shutil, sys
from pathlib import Path

args = sys.argv[1:]
log = os.environ.get("CB_FAKE_LOG")
if log:
    with open(log, "a", encoding="utf-8") as fh:
        fh.write("npm " + " ".join(args) + "\\n")

if args == ["prefix", "-g"]:
    print(os.environ["CB_FAKE_NPM_PREFIX"])
    raise SystemExit(0)

if args == ["install", "-g", "@tencent-ai/codebuddy-code"]:
    prefix = Path(os.environ["CB_FAKE_NPM_PREFIX"])
    if os.name == "nt":
        bin_dir = prefix
        launcher_name = "codebuddy.cmd"
    else:
        bin_dir = prefix / "bin"
        launcher_name = "codebuddy"
    bin_dir.mkdir(parents=True, exist_ok=True)
    fake_py = bin_dir / "codebuddy_fake.py"
    fake_py.write_text(__FAKE_SRC__, encoding="utf-8")
    launcher = bin_dir / launcher_name
    if os.name == "nt":
        launcher.write_text('@echo off\\r\\n"' + sys.executable + '" "' + str(fake_py) + '" %*\\r\\n', encoding="utf-8")
    else:
        import shlex
        launcher.write_text("#!/bin/sh\\nexec " + shlex.quote(sys.executable) + " " + shlex.quote(str(fake_py)) + ' "$@"\\n', encoding="utf-8")
        launcher.chmod(0o755)
    print("added 1 package")
    raise SystemExit(0)

sys.stderr.write("unexpected npm args: " + " ".join(args) + "\\n")
raise SystemExit(2)
'''


def _launcher_name(base: str) -> str:
    return base + ".cmd" if os.name == "nt" else base


class InstallerTestBase(unittest.TestCase):
    maxDiff = None

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        PROC_BASE.mkdir(parents=True, exist_ok=True)

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(PROC_BASE, ignore_errors=True)
        with contextlib.suppress(OSError):
            TMP_BASE.rmdir()
        super().tearDownClass()

    def setUp(self) -> None:
        PROC_BASE.mkdir(parents=True, exist_ok=True)
        self.case_dir = Path(tempfile.mkdtemp(prefix="case 空格 空 ", dir=str(PROC_BASE)))
        self.home = self.case_dir / "home 目录"
        self.home.mkdir()
        (self.home / "empty bin").mkdir()
        self.tools = self.home / "tools bin"
        self.tools.mkdir()
        self.log = self.home / "fake log.txt"
        self.npm_prefix = self.home / "npm prefix 前缀"
        self.install_dir = self.home / "apps" / "install dir 安装"
        self.bin_dir = self.home / "user bin"
        self.data_dir = self.home / "data dir 数据"
        self.workspace_home = self.data_dir / "workspaces"
        self.codex_config = self.home / "codex home 配置" / "config.toml"

    def tearDown(self) -> None:
        shutil.rmtree(self.case_dir, ignore_errors=True)

    # ---- fixture helpers -------------------------------------------------

    def path_args(self, workspace: bool = True) -> list[str]:
        args = [
            "--install-dir", str(self.install_dir),
            "--bin-dir", str(self.bin_dir),
            "--data-dir", str(self.data_dir),
            "--codex-config", str(self.codex_config),
        ]
        if workspace:
            args += ["--workspace-home", str(self.workspace_home)]
        return args

    def install_args(self, extra: list[str] | None = None, cli: Path | str | None = None, workspace: bool = True) -> list[str]:
        args = ["install", *self.path_args(workspace)]
        if cli is not None:
            args += ["--cli", str(cli)]
        args += list(extra or [])
        return args

    def base_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("CB_BATON_", "CB_FAKE_"))}
        for key in ("PYTHONPATH", "PYTHONHOME", "CODEX_HOME", "NODE_OPTIONS"):
            env.pop(key, None)
        env["HOME"] = str(self.home)
        env["USERPROFILE"] = str(self.home)
        env["LOCALAPPDATA"] = str(self.home / "AppData" / "Local")
        clean = f"{self.home / 'empty bin'}{os.pathsep}{os.defpath}"
        env["PATH"] = clean
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["CB_FAKE_LOG"] = str(self.log)
        env["CB_FAKE_NPM_PREFIX"] = str(self.npm_prefix)
        env["CB_FAKE_VERSION"] = "9.9.9-fake"
        if extra:
            env.update(extra)
        return env

    def env_with_tools(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        base = self.base_env(extra)
        clean = base["PATH"]
        base["PATH"] = f"{self.tools}{os.pathsep}{clean}"
        return base

    def _write_launcher(self, directory: Path, launcher_name: str, py_script: Path) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        launcher = directory / launcher_name
        if os.name == "nt":
            text = f'@echo off\r\n"{sys.executable}" "{py_script}" %*\r\n'
            launcher.write_text(text, encoding="utf-8")
        else:
            text = "#!/bin/sh\nexec " + shlex.quote(sys.executable) + " " + shlex.quote(str(py_script)) + ' "$@"\n'
            launcher.write_text(text, encoding="utf-8")
            launcher.chmod(0o755)
        return launcher

    def make_fake_cli(self, directory: Path | None = None, name: str = "codebuddy") -> Path:
        directory = self.tools if directory is None else directory
        directory.mkdir(parents=True, exist_ok=True)
        py_script = directory / f"{name}_fake.py"
        py_script.write_text(FAKE_CLI_SOURCE, encoding="utf-8")
        return self._write_launcher(directory, _launcher_name(name), py_script)

    def make_fake_npm(self, directory: Path | None = None) -> Path:
        directory = self.tools if directory is None else directory
        directory.mkdir(parents=True, exist_ok=True)
        py_script = directory / "npm_fake.py"
        py_script.write_text(FAKE_NPM_TEMPLATE.replace("__FAKE_SRC__", repr(FAKE_CLI_SOURCE)), encoding="utf-8")
        return self._write_launcher(directory, _launcher_name("npm"), py_script)

    def run_installer(
        self,
        args: list[str],
        env: dict[str, str] | None = None,
        script: Path | None = None,
        input_text: str | None = None,
        timeout: float = 120.0,
    ) -> subprocess.CompletedProcess[str]:
        env_final = env if env is not None else self.base_env()
        kwargs: dict[str, object] = dict(
            cwd=str(self.home), env=env_final, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
        if input_text is None:
            kwargs["stdin"] = subprocess.DEVNULL
        else:
            kwargs["stdin"] = subprocess.PIPE
            kwargs["input"] = input_text
        return subprocess.run([sys.executable, "-B", str(script or INSTALLER), *args], **kwargs)  # type: ignore[arg-type]

    def parse_json(self, cp: subprocess.CompletedProcess[str]) -> dict:
        try:
            return json.loads(cp.stdout)
        except json.JSONDecodeError:
            self.fail(f"stdout is not JSON (rc={cp.returncode}):\nSTDOUT:\n{cp.stdout}\nSTDERR:\n{cp.stderr}")

    def log_lines(self) -> list[str]:
        if not self.log.exists():
            return []
        return [ln for ln in self.log.read_text(encoding="utf-8").splitlines() if ln]

    def backups(self) -> list[Path]:
        if not self.codex_config.parent.exists():
            return []
        return sorted(self.codex_config.parent.glob(self.codex_config.name + ".bak.*"))

    def write_config(self, text: str) -> None:
        self.codex_config.parent.mkdir(parents=True, exist_ok=True)
        self.codex_config.write_text(text, encoding="utf-8")

    def read_config(self) -> dict:
        return tomllib.loads(self.codex_config.read_text(encoding="utf-8"))

    def server(self, config: dict | None = None) -> dict:
        cfg = self.read_config() if config is None else config
        return cfg["mcp_servers"]["codebuddy-baton"]

    def make_package(self, dest: Path, marker: str | None = None) -> Path:
        dest.mkdir(parents=True)
        ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".DS_Store")
        shutil.copytree(ROOT / "cb_baton", dest / "cb_baton", ignore=ignore)
        shutil.copytree(ROOT / "bin", dest / "bin", ignore=ignore)
        (dest / "scripts").mkdir()
        shutil.copy2(INSTALLER, dest / "scripts" / "install.py")
        if marker is not None:
            (dest / "cb_baton" / "release_marker.py").write_text(marker, encoding="utf-8")
        return dest


UNRELATED_CONFIG = """# user comment: keep me
model = "gpt-user"
approval_policy = "on-request"

# unrelated MCP server
[mcp_servers.other]
command = "/usr/bin/env"
args = ["echo", "hello"]

[mcp_servers.codebuddy-baton-mock]
command = "python3"
args = ["-m", "mock"]

[profiles.work]
model = "gpt-user-work"
"""


class InstallerLifecycleTests(InstallerTestBase):
    def test_install_idempotent_doctor_uninstall_in_spaced_paths(self) -> None:
        self.write_config(UNRELATED_CONFIG)
        cli = self.make_fake_cli()
        manifest_before = self.codex_config.read_bytes()

        first = self.run_installer(self.install_args(["--no-install-cli", "--json"], cli=cli))
        self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
        result = self.parse_json(first)
        self.assertTrue(result["ok"])
        self.assertEqual(result["version"], installer.TARGET_VERSION)
        self.assertEqual(result["version"], "0.2.0-beta.5")
        self.assertEqual(result["codex"]["action"], "added")
        self.assertTrue(Path(result["codex"]["backup"]).is_file())
        self.assertEqual(Path(result["codex"]["backup"]).read_bytes(), manifest_before)
        self.assertTrue(result["cli"]["found"])
        self.assertFalse(result["cli"]["installed_now"])
        self.assertFalse(result["login"]["auth_verified"])
        self.assertEqual(result["model_lock"], {"default": "deepseek-v4.1-flash", "selected": "deepseek-v4.1-flash", "locked": False})
        self.assertTrue(result["self_check"]["ok"], result["self_check"])

        # Program files were copied to the user directory (including spaced paths).
        self.assertTrue((self.install_dir / "bin" / "codebuddy-baton").is_file())
        self.assertTrue((self.install_dir / "cb_baton" / "__init__.py").is_file())
        self.assertTrue((self.install_dir / "cb_baton" / "server.py").is_file())
        self.assertEqual(list(self.install_dir.rglob("__pycache__")), [])
        self.assertEqual(list(self.install_dir.rglob("*.pyc")), [])
        meta = json.loads((self.install_dir / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["name"], "codebuddy-baton")
        self.assertEqual(meta["version"], "0.2.0-beta.5")
        self.assertEqual(meta["model"], "deepseek-v4.1-flash")
        self.assertEqual(meta["approval"], "native")
        self.assertTrue(meta["codex_registered"])
        self.assertIn("bin/codebuddy-baton", meta["files"])
        self.assertIn("cb_baton/__init__.py", meta["files"])
        self.assertEqual(meta["workspace_home"], str(self.workspace_home))
        self.assertTrue(self.workspace_home.is_dir())
        wrapper = self.bin_dir / installer._wrapper_path(self.bin_dir).name
        self.assertTrue(wrapper.is_file())
        self.assertIn(str(self.install_dir), wrapper.read_text(encoding="utf-8"))
        if os.name != "nt":
            self.assertTrue(os.access(wrapper, os.X_OK))
        # Shebang script is executable as well.
        if os.name != "nt":
            self.assertTrue(os.access(self.install_dir / "bin" / "codebuddy-baton", os.X_OK))

        # Codex registration: unrelated config preserved verbatim, our server correct.
        text = self.codex_config.read_text(encoding="utf-8")
        for line in ("# user comment: keep me", 'model = "gpt-user"', "[profiles.work]"):
            self.assertIn(line, text)
        parsed = self.read_config()
        self.assertEqual(parsed["mcp_servers"]["other"], {"command": "/usr/bin/env", "args": ["echo", "hello"]})
        self.assertEqual(parsed["mcp_servers"]["codebuddy-baton-mock"]["command"], "python3")
        self.assertEqual(parsed["profiles"]["work"]["model"], "gpt-user-work")
        server = self.server(parsed)
        self.assertEqual(server["command"], os.path.abspath(sys.executable))
        self.assertEqual(server["args"], [str(self.install_dir / "bin" / "codebuddy-baton")])
        self.assertEqual(server["cwd"], str(self.install_dir))
        self.assertEqual(server["tool_timeout_sec"], 3600)
        env = server["env"]
        self.assertEqual(env["CB_BATON_APPROVAL"], "native")
        # The default model must NOT be written: CB_BATON_MODEL would force-lock
        # the service and prevent per-task model switching.
        self.assertNotIn("CB_BATON_MODEL", env)
        self.assertEqual(env["CB_BATON_WORKSPACE_HOME"], str(self.workspace_home))
        self.assertEqual(env["CB_BATON_CLI"], str(cli.resolve()))
        self.assertEqual(env["CB_BATON_INSTALL_DIR"], str(self.install_dir))

        # Second install is idempotent for registration: no new backup, identical bytes.
        config_after_first = self.codex_config.read_bytes()
        backups_after_first = self.backups()
        second = self.run_installer(self.install_args(["--no-install-cli", "--json"], cli=cli))
        self.assertEqual(second.returncode, 0, second.stderr + second.stdout)
        result2 = self.parse_json(second)
        self.assertTrue(result2["ok"])
        self.assertEqual(result2["codex"]["action"], "unchanged")
        self.assertFalse(result2["codex"]["changed"])
        self.assertIsNone(result2["codex"]["backup"])
        self.assertEqual(self.codex_config.read_bytes(), config_after_first)
        self.assertEqual(self.backups(), backups_after_first)
        self.assertEqual(self.codex_config.read_text(encoding="utf-8").count("[mcp_servers.codebuddy-baton]"), 1)
        # A reinstall still backs up the previous program directory before swapping.
        self.assertTrue(Path(result2["install_backup"]).is_dir())

        # Doctor is read-only and healthy with the explicit fake CLI.
        doctor = self.run_installer(["doctor", *self.path_args(), "--json"])
        self.assertEqual(doctor.returncode, 0, doctor.stdout + doctor.stderr)
        doc = self.parse_json(doctor)
        self.assertTrue(doc["ok"])
        self.assertEqual(doc["installed_version"], "0.2.0-beta.5")
        checks = {c["name"]: c for c in doc["checks"]}
        for name in ("python", "platform", "install", "workspace_home", "wrapper", "cli", "codex", "login"):
            self.assertIn(name, checks)
            self.assertTrue(checks[name]["ok"], checks[name])
        self.assertIn("model", checks)
        self.assertTrue(checks["model"]["ok"])
        self.assertEqual(checks["model"]["detail"]["locked"], False)
        self.assertEqual(checks["model"]["detail"]["selected"], "deepseek-v4.1-flash")
        self.assertEqual(checks["model"]["detail"]["default"], "deepseek-v4.1-flash")
        self.assertFalse(doc["login"]["auth_verified"])
        self.assertIn("登录", doc["login"]["guidance"])

        # User data placed in workspace home / data dir must survive uninstall.
        (self.workspace_home / "my project").mkdir(parents=True, exist_ok=True)
        (self.workspace_home / "my project" / "notes.txt").write_text("keep my work\n", encoding="utf-8")
        (self.data_dir / "user-data.txt").write_text("keep data\n", encoding="utf-8")

        uninstall = self.run_installer(["uninstall", *self.path_args(), "--json"])
        self.assertEqual(uninstall.returncode, 0, uninstall.stdout + uninstall.stderr)
        un = self.parse_json(uninstall)
        self.assertTrue(un["ok"], un)
        self.assertEqual(un["conflicts"], [])
        self.assertFalse(self.install_dir.exists())
        self.assertFalse(wrapper.exists())
        self.assertIn("bin/codebuddy-baton", un["removed_files"])
        self.assertEqual(un["codex"]["action"], "removed")
        self.assertTrue(Path(un["codex"]["backup"]).is_file())
        self.assertIn("[mcp_servers.codebuddy-baton]", Path(un["codex"]["backup"]).read_text(encoding="utf-8"))
        after_uninstall = self.read_config()
        self.assertNotIn("codebuddy-baton", after_uninstall.get("mcp_servers", {}))
        self.assertEqual(after_uninstall["mcp_servers"]["other"]["args"], ["echo", "hello"])
        self.assertEqual(after_uninstall["mcp_servers"]["codebuddy-baton-mock"]["command"], "python3")
        self.assertEqual(after_uninstall["profiles"]["work"]["model"], "gpt-user-work")
        self.assertEqual(un["retained"]["data_dir"], str(self.data_dir))
        self.assertEqual(un["retained"]["workspace_home"], str(self.workspace_home))
        self.assertEqual((self.workspace_home / "my project" / "notes.txt").read_text(encoding="utf-8"), "keep my work\n")
        self.assertEqual((self.data_dir / "user-data.txt").read_text(encoding="utf-8"), "keep data\n")
        # Kept install backup contains program files from the previous install.
        install_backup = Path(result2["install_backup"])
        self.assertTrue((install_backup / "bin" / "codebuddy-baton").is_file())

        # Uninstall is idempotent.
        backups_now = self.backups()
        again = self.run_installer(["uninstall", *self.path_args(), "--json"])
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        un2 = self.parse_json(again)
        self.assertTrue(un2["ok"])
        self.assertEqual(un2["codex"]["action"], "absent")
        self.assertEqual(self.backups(), backups_now)
        self.assertEqual((self.data_dir / "user-data.txt").read_text(encoding="utf-8"), "keep data\n")
        self.assertTrue((self.workspace_home / "my project" / "notes.txt").is_file())

    def test_human_output_guides_login_and_mentions_defaults(self) -> None:
        cli = self.make_fake_cli()
        cp = self.run_installer(self.install_args(["--no-install-cli"], cli=cli))
        self.assertEqual(cp.returncode, 0, cp.stderr)
        self.assertIn("登录未验证", cp.stdout)
        self.assertIn("手动运行 `codebuddy`", cp.stdout)
        self.assertIn("deepseek-v4.1-flash", cp.stdout)
        self.assertIn("未写 CB_BATON_MODEL", cp.stdout)
        self.assertIn("可按任务切换", cp.stdout)
        self.assertIn("native", cp.stdout)
        self.assertNotIn("codebuddy login", "\n".join(self.log_lines()))

    def test_defaults_and_overrides(self) -> None:
        cli = self.make_fake_cli()
        # No --workspace-home: default is <data-dir>/workspaces.
        cp = self.run_installer(self.install_args(["--no-install-cli", "--json"], cli=cli, workspace=False))
        self.assertEqual(cp.returncode, 0, cp.stderr + cp.stdout)
        result = self.parse_json(cp)
        expected_ws = self.data_dir / "workspaces"
        self.assertEqual(result["workspace_home"], str(expected_ws))
        self.assertTrue(expected_ws.is_dir())
        env = self.server()["env"]
        self.assertNotIn("CB_BATON_MODEL", env)
        self.assertEqual(env["CB_BATON_APPROVAL"], "native")
        self.assertEqual(env["CB_BATON_WORKSPACE_HOME"], str(expected_ws))
        self.assertEqual(env["CB_BATON_APPROVAL_TIMEOUT_S"], "120")
        self.assertEqual(result["defaults"], {"model": "deepseek-v4.1-flash", "approval": "native"})
        self.assertEqual(result["model_lock"], {"default": "deepseek-v4.1-flash", "selected": "deepseek-v4.1-flash", "locked": False})

        cp2 = self.run_installer(self.install_args(["--model", "custom-model-1", "--approval", "reject", "--no-install-cli", "--json"], cli=cli, workspace=False))
        self.assertEqual(cp2.returncode, 0, cp2.stderr + cp2.stdout)
        result2 = self.parse_json(cp2)
        self.assertEqual(result2["codex"]["action"], "updated")
        self.assertTrue(Path(result2["codex"]["backup"]).is_file())
        env2 = self.server()["env"]
        self.assertEqual(env2["CB_BATON_MODEL"], "custom-model-1")
        self.assertEqual(env2["CB_BATON_APPROVAL"], "reject")
        self.assertEqual(result2["defaults"], {"model": "custom-model-1", "approval": "reject"})
        self.assertEqual(result2["model_lock"], {"default": "deepseek-v4.1-flash", "selected": "custom-model-1", "locked": True})

    def test_non_default_model_lock_and_unlock(self) -> None:
        cli = self.make_fake_cli()
        env = self.base_env()

        def install_extra(extra: list[str]) -> dict:
            args = ["--no-install-cli", *extra, "--json"]
            cp = self.run_installer(self.install_args(args, cli=cli), env=env)
            self.assertEqual(cp.returncode, 0, cp.stderr + cp.stdout)
            return self.parse_json(cp)

        default = install_extra([])
        self.assertEqual(default["model_lock"], {"default": "deepseek-v4.1-flash", "selected": "deepseek-v4.1-flash", "locked": False})
        self.assertNotIn("CB_BATON_MODEL", self.server()["env"])

        # Selecting a non-default model writes CB_BATON_MODEL (forced lock).
        locked = install_extra(["--model", "task-lock-model"])
        self.assertEqual(locked["model_lock"], {"default": "deepseek-v4.1-flash", "selected": "task-lock-model", "locked": True})
        self.assertEqual(locked["codex"]["action"], "updated")
        self.assertEqual(self.server()["env"]["CB_BATON_MODEL"], "task-lock-model")
        self.assertEqual(json.loads((self.install_dir / "meta.json").read_text(encoding="utf-8"))["model"], "task-lock-model")

        doc = self.run_installer(["doctor", *self.path_args(), "--json"], env=env)
        self.assertEqual(doc.returncode, 0, doc.stdout + doc.stderr)
        model_check = {c["name"]: c for c in self.parse_json(doc)["checks"]}["model"]
        self.assertTrue(model_check["ok"])
        self.assertTrue(model_check["detail"]["locked"])
        self.assertEqual(model_check["detail"]["selected"], "task-lock-model")
        self.assertIn("已写 CB_BATON_MODEL", model_check["message"])
        self.assertIn("会被覆盖", model_check["message"])

        # update without --model preserves the user's current selection/lock.
        keep = self.run_installer(["update", "--install-dir", str(self.install_dir), "--json"], env=env)
        self.assertEqual(keep.returncode, 0, keep.stderr + keep.stdout)
        kept = self.parse_json(keep)
        self.assertTrue(kept["ok"])
        self.assertEqual(kept["model_lock"], {"default": "deepseek-v4.1-flash", "selected": "task-lock-model", "locked": True})
        self.assertEqual(self.server()["env"]["CB_BATON_MODEL"], "task-lock-model")
        self.assertEqual(json.loads((self.install_dir / "meta.json").read_text(encoding="utf-8"))["model"], "task-lock-model")

        # update --model <default> removes CB_BATON_MODEL and backs up the previous config.
        backups_before = self.backups()
        unlocked = self.run_installer(
            ["update", "--install-dir", str(self.install_dir), "--model", "deepseek-v4.1-flash", "--json"], env=env,
        )
        self.assertEqual(unlocked.returncode, 0, unlocked.stderr + unlocked.stdout)
        unlocked_result = self.parse_json(unlocked)
        self.assertTrue(unlocked_result["ok"])
        self.assertTrue(unlocked_result["changed"])
        self.assertEqual(unlocked_result["codex"]["action"], "updated")
        self.assertEqual(unlocked_result["model_lock"], {"default": "deepseek-v4.1-flash", "selected": "deepseek-v4.1-flash", "locked": False})
        self.assertTrue(Path(unlocked_result["codex"]["backup"]).is_file())
        self.assertEqual(len(self.backups()), len(backups_before) + 1)
        self.assertNotIn("CB_BATON_MODEL", self.server()["env"])
        self.assertEqual(json.loads((self.install_dir / "meta.json").read_text(encoding="utf-8"))["model"], "deepseek-v4.1-flash")

        # Explicit --model default on install is also unlocked; non-default is locked.
        relocked = install_extra(["--model", "other-lock-model"])
        self.assertTrue(relocked["model_lock"]["locked"])
        self.assertEqual(self.server()["env"]["CB_BATON_MODEL"], "other-lock-model")
        reset = install_extra(["--model", "deepseek-v4.1-flash"])
        self.assertFalse(reset["model_lock"]["locked"])
        self.assertNotIn("CB_BATON_MODEL", self.server()["env"])

        # Human output explains both lock states and how to return to per-task switching.
        human_locked = self.run_installer(self.install_args(["--model", "human-lock-model", "--no-install-cli"], cli=cli), env=env)
        self.assertEqual(human_locked.returncode, 0, human_locked.stderr)
        self.assertIn("已写 CB_BATON_MODEL 强制锁定", human_locked.stdout)
        self.assertIn("--model deepseek-v4.1-flash", human_locked.stdout)
        self.assertEqual(self.server()["env"]["CB_BATON_MODEL"], "human-lock-model")
        human_unlocked = self.run_installer(self.install_args(["--no-install-cli"], cli=cli), env=env)
        self.assertEqual(human_unlocked.returncode, 0, human_unlocked.stderr)
        self.assertIn("未写 CB_BATON_MODEL", human_unlocked.stdout)
        self.assertIn("可按任务切换", human_unlocked.stdout)
        self.assertNotIn("CB_BATON_MODEL", self.server()["env"])

    def test_update_refreshes_registration_with_backup_and_preserves_unrelated(self) -> None:
        self.write_config(UNRELATED_CONFIG)
        cli = self.make_fake_cli()
        first = self.run_installer(self.install_args(["--no-install-cli", "--json"], cli=cli))
        self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
        config_before = self.codex_config.read_bytes()
        backups_before = self.backups()
        second = self.run_installer(self.install_args(["--model", "next-model", "--no-install-cli", "--json"], cli=cli))
        self.assertEqual(second.returncode, 0, second.stderr + second.stdout)
        result = self.parse_json(second)
        self.assertEqual(result["codex"]["action"], "updated")
        self.assertEqual(len(self.backups()), len(backups_before) + 1)
        newest = max(self.backups(), key=lambda p: p.stat().st_mtime_ns)
        self.assertEqual(newest.read_bytes(), config_before)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(newest.stat().st_mode) & 0o077, 0)
        text = self.codex_config.read_text(encoding="utf-8")
        self.assertIn("# user comment: keep me", text)
        parsed = self.read_config()
        self.assertEqual(parsed["mcp_servers"]["codebuddy-baton"]["env"]["CB_BATON_MODEL"], "next-model")
        self.assertEqual(result["model_lock"], {"default": "deepseek-v4.1-flash", "selected": "next-model", "locked": True})
        self.assertEqual(parsed["mcp_servers"]["other"]["command"], "/usr/bin/env")
        self.assertEqual(parsed["mcp_servers"]["codebuddy-baton-mock"]["command"], "python3")
        self.assertEqual(parsed["profiles"]["work"]["model"], "gpt-user-work")
        self.assertEqual(text.count("[mcp_servers.codebuddy-baton]"), 1)

    def test_malformed_config_is_never_overwritten(self) -> None:
        bad = "this is not valid toml = [\n"
        self.write_config(bad)
        cli = self.make_fake_cli()
        cp = self.run_installer(self.install_args(["--no-install-cli", "--json"], cli=cli))
        self.assertEqual(cp.returncode, 1)
        result = self.parse_json(cp)
        self.assertFalse(result["ok"])
        self.assertIn("TOML", result["error"])
        self.assertEqual(self.codex_config.read_text(encoding="utf-8"), bad)
        self.assertEqual(self.backups(), [])
        self.assertFalse(self.install_dir.exists())
        self.assertFalse(installer._wrapper_path(self.bin_dir).exists())
        self.assertEqual(self.log_lines(), [])

    def test_multiline_string_that_looks_like_our_table_is_not_touched(self) -> None:
        config = (
            'instructions = """\n'
            "[mcp_servers.codebuddy-baton]\n"
            'command = "not a real table"\n'
            '"""\n\n'
            "[mcp_servers.other]\n"
            'command = "other"\n'
        )
        self.write_config(config)
        cli = self.make_fake_cli()
        install = self.run_installer(self.install_args(["--no-install-cli", "--json"], cli=cli))
        self.assertEqual(install.returncode, 0, install.stderr + install.stdout)
        parsed = self.read_config()
        self.assertIn('[mcp_servers.codebuddy-baton]\ncommand = "not a real table"', parsed["instructions"])
        self.assertEqual(parsed["mcp_servers"]["other"]["command"], "other")
        self.assertNotIn("CB_BATON_MODEL", parsed["mcp_servers"]["codebuddy-baton"]["env"])
        uninstall = self.run_installer(["uninstall", *self.path_args(), "--json"])
        self.assertEqual(uninstall.returncode, 0, uninstall.stderr + uninstall.stdout)
        parsed2 = self.read_config()
        self.assertIn('[mcp_servers.codebuddy-baton]\ncommand = "not a real table"', parsed2["instructions"])
        self.assertNotIn("codebuddy-baton", parsed2.get("mcp_servers", {}))
        self.assertEqual(parsed2["mcp_servers"]["other"]["command"], "other")


class InstallerConflictTests(InstallerTestBase):
    def test_foreign_same_name_server_conflict_blocks_before_npm_and_force_backs_up(self) -> None:
        original = (
            "# unrelated header\n"
            'model = "x"\n\n'
            "[mcp_servers.codebuddy-baton]\n"
            'command = "/opt/custom-server"\n'
            "args = []\n\n"
            "[mcp_servers.other]\n"
            'command = "echo"\n'
        )
        self.write_config(original)
        self.make_fake_npm()
        env = self.env_with_tools()
        cp = self.run_installer(self.install_args(["--install-cli", "--json"]), env=env)
        self.assertEqual(cp.returncode, 1, cp.stdout + cp.stderr)
        result = self.parse_json(cp)
        self.assertFalse(result["ok"])
        self.assertIn("--force", result["error"])
        self.assertEqual(self.codex_config.read_text(encoding="utf-8"), original)
        self.assertFalse(self.install_dir.exists())
        self.assertFalse(installer._wrapper_path(self.bin_dir).exists())
        self.assertFalse(any("npm install" in line for line in self.log_lines()))

        cli = self.make_fake_cli()
        forced = self.run_installer(self.install_args(["--no-install-cli", "--force", "--json"], cli=cli))
        self.assertEqual(forced.returncode, 0, forced.stderr + forced.stdout)
        f = self.parse_json(forced)
        self.assertTrue(f["ok"])
        self.assertEqual(f["codex"]["action"], "updated")
        backup = Path(f["codex"]["backup"])
        self.assertEqual(backup.read_text(encoding="utf-8"), original)
        parsed = self.read_config()
        self.assertEqual(parsed["mcp_servers"]["codebuddy-baton"]["command"], os.path.abspath(sys.executable))
        self.assertEqual(parsed["mcp_servers"]["other"]["command"], "echo")
        self.assertIn("# unrelated header", self.codex_config.read_text(encoding="utf-8"))

    def test_foreign_install_directory_conflict_and_force_backup(self) -> None:
        self.install_dir.mkdir(parents=True)
        (self.install_dir / "keep.txt").write_text("user owned file\n", encoding="utf-8")
        cli = self.make_fake_cli()
        cp = self.run_installer(self.install_args(["--no-install-cli", "--json"], cli=cli))
        self.assertEqual(cp.returncode, 1, cp.stdout + cp.stderr)
        result = self.parse_json(cp)
        self.assertIn("--force", result["error"])
        self.assertEqual((self.install_dir / "keep.txt").read_text(encoding="utf-8"), "user owned file\n")
        self.assertFalse(self.codex_config.exists())
        self.assertFalse(installer._wrapper_path(self.bin_dir).exists())

        forced = self.run_installer(self.install_args(["--no-install-cli", "--force", "--json"], cli=cli))
        self.assertEqual(forced.returncode, 0, forced.stderr + forced.stdout)
        f = self.parse_json(forced)
        self.assertTrue(f["ok"])
        backup = Path(f["install_backup"])
        self.assertEqual((backup / "keep.txt").read_text(encoding="utf-8"), "user owned file\n")
        self.assertFalse((self.install_dir / "keep.txt").exists())
        self.assertTrue((self.install_dir / "meta.json").is_file())

    def test_foreign_wrapper_conflict_and_force_backup(self) -> None:
        self.bin_dir.mkdir(parents=True)
        wrapper = installer._wrapper_path(self.bin_dir)
        wrapper.write_text("#!/bin/sh\necho user wrapper\n", encoding="utf-8")
        cli = self.make_fake_cli()
        cp = self.run_installer(self.install_args(["--no-install-cli", "--json"], cli=cli))
        self.assertEqual(cp.returncode, 1, cp.stdout + cp.stderr)
        result = self.parse_json(cp)
        self.assertIn("--force", result["error"])
        self.assertIn("echo user wrapper", wrapper.read_text(encoding="utf-8"))
        self.assertFalse(self.install_dir.exists())
        self.assertFalse(self.codex_config.exists())

        forced = self.run_installer(self.install_args(["--no-install-cli", "--force", "--json"], cli=cli))
        self.assertEqual(forced.returncode, 0, forced.stderr + forced.stdout)
        f = self.parse_json(forced)
        self.assertTrue(f["ok"])
        self.assertIn(installer.WRAPPER_MARKER, wrapper.read_text(encoding="utf-8"))
        wrapper_backups = list((self.data_dir / "backups").glob("wrapper-*/*"))
        self.assertTrue(any(p.name == wrapper.name and "echo user wrapper" in p.read_text(encoding="utf-8") for p in wrapper_backups))

    def test_uninstall_preserves_foreign_codex_server_until_force(self) -> None:
        cli = self.make_fake_cli()
        self.write_config(UNRELATED_CONFIG)
        install = self.run_installer(self.install_args(["--no-install-cli", "--json"], cli=cli))
        self.assertEqual(install.returncode, 0, install.stderr + install.stdout)
        # Simulate the user replacing our registration with their own server.
        foreign = (
            "# user now owns this name\n"
            "[mcp_servers.codebuddy-baton]\n"
            'command = "/opt/not-ours"\n'
            "args = []\n"
        )
        self.write_config(foreign)
        cp = self.run_installer(["uninstall", *self.path_args(), "--json"])
        self.assertEqual(cp.returncode, 1, cp.stdout + cp.stderr)
        result = self.parse_json(cp)
        self.assertFalse(result["ok"])
        self.assertTrue(result["conflicts"])
        self.assertEqual(self.read_config()["mcp_servers"]["codebuddy-baton"]["command"], "/opt/not-ours")
        self.assertEqual(self.codex_config.read_text(encoding="utf-8"), foreign)
        self.assertFalse(self.install_dir.exists())

        forced = self.run_installer(["uninstall", *self.path_args(), "--force", "--json"])
        self.assertEqual(forced.returncode, 0, forced.stderr + forced.stdout)
        f = self.parse_json(forced)
        self.assertTrue(f["ok"])
        self.assertEqual(f["codex"]["action"], "removed")
        self.assertTrue(Path(f["codex"]["backup"]).is_file())
        parsed = self.read_config()
        self.assertNotIn("codebuddy-baton", parsed.get("mcp_servers", {}))

    def test_uninstall_modified_program_file_conflict_then_force_backup(self) -> None:
        cli = self.make_fake_cli()
        install = self.run_installer(self.install_args(["--no-install-cli", "--json"], cli=cli))
        self.assertEqual(install.returncode, 0, install.stderr + install.stdout)
        target = self.install_dir / "cb_baton" / "util.py"
        target.write_text(target.read_text(encoding="utf-8") + "\n# user modification\n", encoding="utf-8")
        cp = self.run_installer(["uninstall", *self.path_args(), "--json"])
        self.assertEqual(cp.returncode, 1, cp.stdout + cp.stderr)
        result = self.parse_json(cp)
        self.assertFalse(result["ok"])
        self.assertTrue(target.is_file())
        self.assertTrue(any("util.py" in c for c in result["conflicts"]))
        # Unmanaged/remaining files keep the program directory alive.
        self.assertTrue(self.install_dir.is_dir())

        forced = self.run_installer(["uninstall", *self.path_args(), "--force", "--json"])
        self.assertEqual(forced.returncode, 0, forced.stderr + forced.stdout)
        f = self.parse_json(forced)
        self.assertTrue(f["ok"])
        self.assertFalse(self.install_dir.exists())
        backups = [Path(p) for p in f["backups"]]
        self.assertTrue(any(p.name == "util.py" and "user modification" in p.read_text(encoding="utf-8") for p in backups))


class InstallerCliConsentTests(InstallerTestBase):
    def test_missing_cli_noninteractive_does_not_run_npm(self) -> None:
        self.make_fake_npm()
        env = self.env_with_tools()
        # No --install-cli and not a TTY: must not call npm.
        cp = self.run_installer(self.install_args(["--json"]), env=env)
        self.assertEqual(cp.returncode, 0, cp.stderr + cp.stdout)
        result = self.parse_json(cp)
        self.assertTrue(result["ok"])
        self.assertFalse(result["cli"]["found"])
        self.assertFalse(result["cli"]["installed_now"])
        self.assertFalse(any("npm install" in line for line in self.log_lines()))
        self.assertTrue(any("--install-cli" in w for w in result["warnings"]))
        env_cfg = self.server()["env"]
        self.assertNotIn("CB_BATON_CLI", env_cfg)
        self.assertFalse(result["login"]["auth_verified"])
        self.assertFalse(result["self_check"]["ok"])

    def test_explicit_install_cli_uses_official_npm_command_once(self) -> None:
        self.make_fake_npm()
        env = self.env_with_tools()
        cp = self.run_installer(self.install_args(["--install-cli", "--json"]), env=env)
        self.assertEqual(cp.returncode, 0, cp.stderr + cp.stdout)
        result = self.parse_json(cp)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["cli"]["found"])
        self.assertTrue(result["cli"]["installed_now"])
        expected_cli = (self.npm_prefix / "codebuddy.cmd") if os.name == "nt" else (self.npm_prefix / "bin" / "codebuddy")
        self.assertEqual(result["cli"]["path"], str(expected_cli.resolve()))
        self.assertEqual(result["cli"]["version"], "codebuddy-fake 9.9.9-fake")
        self.assertEqual(self.server()["env"]["CB_BATON_CLI"], str(expected_cli.resolve()))
        self.assertTrue(result["self_check"]["ok"], result["self_check"])
        lines = self.log_lines()
        self.assertEqual([l for l in lines if l.startswith("npm install")], ["npm install -g @tencent-ai/codebuddy-code"])
        self.assertEqual([l for l in lines if l.startswith("npm ") and not l.startswith("npm prefix") and not l.startswith("npm install")], [])
        self.assertFalse(any("login" in l.lower() for l in lines), lines)
        self.assertTrue(all(l == "codebuddy --version" for l in lines if l.startswith("codebuddy")), lines)

    def test_explicit_install_cli_without_npm_fails_without_partial_install(self) -> None:
        cp = self.run_installer(self.install_args(["--install-cli", "--json"]), env=self.base_env())
        self.assertEqual(cp.returncode, 1, cp.stdout + cp.stderr)
        result = self.parse_json(cp)
        self.assertFalse(result["ok"])
        self.assertIn("npm", result["error"])
        self.assertFalse(self.install_dir.exists())
        self.assertFalse(self.codex_config.exists())
        self.assertFalse(installer._wrapper_path(self.bin_dir).exists())

    def test_interactive_prompt_defaults_to_no_and_yes_installs(self) -> None:
        # Direct prompt helper: no input call in non-interactive/JSON mode.
        with mock.patch.object(installer, "_is_interactive", return_value=False), \
             mock.patch("builtins.input", side_effect=AssertionError("input must not be called")):
            consent, warning = installer._ask_install_cli(False)
            self.assertFalse(consent)
            self.assertIn("--install-cli", warning or "")
            consent_json, _ = installer._ask_install_cli(True)
            self.assertFalse(consent_json)

        with contextlib.redirect_stdout(io.StringIO()):
            with mock.patch.object(installer, "_is_interactive", return_value=True), \
                 mock.patch("builtins.input", return_value="n"):
                consent, warning = installer._ask_install_cli(False)
                self.assertFalse(consent)
                self.assertTrue(warning)
            with mock.patch.object(installer, "_is_interactive", return_value=True), \
                 mock.patch("builtins.input", return_value=""):
                consent, _ = installer._ask_install_cli(False)
                self.assertFalse(consent)

        # Full interactive YES flow: fake npm installed via PATH, no JSON mode so prompt is allowed.
        self.make_fake_npm()
        env = self.env_with_tools()
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(installer, "_is_interactive", return_value=True), \
             mock.patch("builtins.input", return_value="y") as ask_mock, \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = installer.main(self.install_args([]))
        self.assertEqual(code, 0)
        self.assertEqual(ask_mock.call_count, 1)
        lines = self.log_lines()
        self.assertIn("npm install -g @tencent-ai/codebuddy-code", lines)
        self.assertFalse(any("login" in l.lower() for l in lines), lines)
        self.assertIn("登录未验证", out.getvalue())
        self.assertIn("已获明确同意", out.getvalue())
        self.assertTrue(self.server()["env"]["CB_BATON_CLI"].endswith("codebuddy") or self.server()["env"]["CB_BATON_CLI"].endswith("codebuddy.cmd"))

    def test_cli_from_path_and_rejections(self) -> None:
        fake = self.make_fake_cli()
        env = self.env_with_tools()
        cp = self.run_installer(self.install_args(["--no-install-cli", "--json"]), env=env)
        self.assertEqual(cp.returncode, 0, cp.stderr + cp.stdout)
        result = self.parse_json(cp)
        self.assertTrue(result["cli"]["found"])
        self.assertEqual(result["cli"]["path"], str(fake.resolve()))
        self.assertEqual(self.server()["env"]["CB_BATON_CLI"], str(fake.resolve()))
        config_before = self.codex_config.read_bytes()

        missing = self.run_installer(self.install_args(["--no-install-cli", "--json", "--cli", str(self.home / "missing cli")]), env=env)
        self.assertEqual(missing.returncode, 1)
        self.assertIn("--cli", self.parse_json(missing)["error"])
        self.assertEqual(self.codex_config.read_bytes(), config_before)

        ide = self.make_fake_cli(name="codebuddy-ide-cli")
        rejected = self.run_installer(self.install_args(["--no-install-cli", "--json", "--cli", str(ide)]), env=env)
        self.assertEqual(rejected.returncode, 1)
        self.assertIn("IDE", self.parse_json(rejected)["error"])
        self.assertEqual(self.codex_config.read_bytes(), config_before)


class InstallerUpdateTests(InstallerTestBase):
    def test_update_runs_from_new_local_package_and_noops_when_current(self) -> None:
        pkg1 = self.make_package(self.case_dir / "pkg v1 发布包")
        pkg2 = self.make_package(self.case_dir / "pkg v2 新发布包", marker="# v2 release marker\n")
        cli = self.make_fake_cli()
        env = self.base_env()
        self.write_config(UNRELATED_CONFIG)

        install = self.run_installer(
            self.install_args(["--no-install-cli", "--json"], cli=cli), env=env, script=pkg1 / "scripts" / "install.py",
        )
        self.assertEqual(install.returncode, 0, install.stderr + install.stdout)
        self.parse_json(install)
        self.assertFalse((self.install_dir / "cb_baton" / "release_marker.py").exists())
        config_after_install = self.codex_config.read_bytes()
        config_backups_before = self.backups()

        # Run update using the script inside the NEW package; no --source required.
        update = self.run_installer(
            ["update", "--install-dir", str(self.install_dir), "--json"],
            env=env, script=pkg2 / "scripts" / "install.py",
        )
        self.assertEqual(update.returncode, 0, update.stderr + update.stdout)
        up = self.parse_json(update)
        self.assertTrue(up["ok"], up)
        self.assertTrue(up["changed"])
        self.assertEqual(up["version"], "0.2.0-beta.5")
        self.assertEqual(up["previous_version"], "0.2.0-beta.5")
        self.assertEqual((self.install_dir / "cb_baton" / "release_marker.py").read_text(encoding="utf-8"), "# v2 release marker\n")
        new_meta = json.loads((self.install_dir / "meta.json").read_text(encoding="utf-8"))
        self.assertIn("cb_baton/release_marker.py", new_meta["files"])
        self.assertEqual(new_meta["version"], "0.2.0-beta.5")
        tree_backup = Path(up["install_backup"])
        self.assertTrue(tree_backup.is_dir())
        self.assertFalse((tree_backup / "cb_baton" / "release_marker.py").exists())
        self.assertTrue((tree_backup / "bin" / "codebuddy-baton").is_file())
        self.assertTrue((tree_backup / "meta.json").is_file())
        # Settings unchanged -> registration stays identical and no config backup is added.
        self.assertEqual(self.codex_config.read_bytes(), config_after_install)
        self.assertEqual(self.backups(), config_backups_before)
        self.assertEqual(up["codex"]["action"], "unchanged")
        parsed = self.read_config()
        self.assertEqual(parsed["mcp_servers"]["other"]["command"], "/usr/bin/env")
        self.assertEqual(parsed["profiles"]["work"]["model"], "gpt-user-work")
        self.assertTrue(up["self_check"]["ok"], up["self_check"])

        # Remote sources are refused without any fetch; existing install untouched.
        remote = self.run_installer(
            ["update", "--install-dir", str(self.install_dir), "--source", "https://example.invalid/release.tar.gz", "--json"],
            env=env, script=pkg2 / "scripts" / "install.py",
        )
        self.assertEqual(remote.returncode, 1)
        self.assertIn("本地", self.parse_json(remote)["error"])
        self.assertTrue((self.install_dir / "cb_baton" / "release_marker.py").is_file())

        # Second run from the same package is a true no-op.
        backups_tree = sorted((self.data_dir / "backups").glob("install-*"))
        noop = self.run_installer(
            ["update", "--install-dir", str(self.install_dir), "--json"],
            env=env, script=pkg2 / "scripts" / "install.py",
        )
        self.assertEqual(noop.returncode, 0, noop.stderr + noop.stdout)
        no = self.parse_json(noop)
        self.assertTrue(no["ok"])
        self.assertFalse(no["changed"])
        self.assertIsNone(no["install_backup"])
        self.assertEqual(sorted((self.data_dir / "backups").glob("install-*")), backups_tree)
        self.assertEqual(self.codex_config.read_bytes(), config_after_install)
        self.assertEqual(no["codex"]["action"], "unchanged")

    def test_install_supports_hybrid_and_update_preserves_it(self) -> None:
        cli = self.make_fake_cli()
        env = self.base_env()
        install = self.run_installer(
            self.install_args(["--approval", "hybrid", "--no-install-cli", "--json"], cli=cli), env=env,
        )
        self.assertEqual(install.returncode, 0, install.stderr + install.stdout)
        installed = self.parse_json(install)
        self.assertEqual(installed["defaults"]["approval"], "hybrid")
        self.assertEqual(self.server()["env"]["CB_BATON_APPROVAL"], "hybrid")
        meta = json.loads((self.install_dir / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["approval"], "hybrid")

        pkg = self.make_package(self.case_dir / "pkg hybrid update", marker="# hybrid update marker\n")
        update = self.run_installer(
            ["update", "--install-dir", str(self.install_dir), "--json"],
            env=env, script=pkg / "scripts" / "install.py",
        )
        self.assertEqual(update.returncode, 0, update.stderr + update.stdout)
        updated = self.parse_json(update)
        self.assertTrue(updated["ok"])
        self.assertTrue(updated["changed"])
        self.assertEqual(updated["defaults"]["approval"], "hybrid")
        self.assertEqual(self.server()["env"]["CB_BATON_APPROVAL"], "hybrid")
        new_meta = json.loads((self.install_dir / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(new_meta["approval"], "hybrid")

    def test_update_preserves_manually_configured_approval_channel(self) -> None:
        cli = self.make_fake_cli()
        env = self.base_env()
        install = self.run_installer(
            self.install_args(
                ["--approval", "hybrid", "--no-install-cli", "--json"],
                cli=cli,
            ),
            env=env,
        )
        self.assertEqual(install.returncode, 0, install.stderr + install.stdout)
        self.assertNotIn(
            "CB_BATON_APPROVAL_CHANNEL", self.server()["env"]
        )
        text = self.codex_config.read_text(encoding="utf-8")
        updated_text = text.replace(
            'CB_BATON_APPROVAL = "hybrid"',
            'CB_BATON_APPROVAL = "hybrid"\nCB_BATON_APPROVAL_CHANNEL = "client"',
            1,
        )
        self.assertNotEqual(text, updated_text)
        self.write_config(updated_text)

        pkg = self.make_package(
            self.case_dir / "pkg approval channel update",
            marker="# approval channel update marker\n",
        )
        update = self.run_installer(
            ["update", "--install-dir", str(self.install_dir), "--json"],
            env=env,
            script=pkg / "scripts" / "install.py",
        )
        self.assertEqual(update.returncode, 0, update.stderr + update.stdout)
        result = self.parse_json(update)
        self.assertTrue(result["ok"])
        self.assertEqual(result["approval_channel"], "client")
        self.assertEqual(self.server()["env"]["CB_BATON_APPROVAL_CHANNEL"], "client")
        new_meta = json.loads((self.install_dir / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(new_meta["approval_channel"], "client")

    def test_preauth_default_off_and_explicit_modes_do_not_expand_other_permissions(self) -> None:
        cli = self.make_fake_cli()
        # An ambient env var must not silently opt the installed service in.
        env = self.base_env({"CB_BATON_PREAUTH": "project"})
        install = self.run_installer(
            self.install_args(["--no-install-cli", "--json"], cli=cli), env=env,
        )
        self.assertEqual(install.returncode, 0, install.stderr + install.stdout)
        result = self.parse_json(install)
        self.assertTrue(result["ok"])
        self.assertEqual(result["preauth"], "off")
        server_env = self.server()["env"]
        self.assertNotIn("CB_BATON_PREAUTH", server_env)
        self.assertEqual(server_env["CB_BATON_APPROVAL"], "native")
        self.assertNotIn("CB_BATON_APPROVAL_CHANNEL", server_env)
        meta = json.loads((self.install_dir / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["preauth"], "off")

        project = self.run_installer(
            self.install_args(["--preauth", "project", "--no-install-cli", "--json"], cli=cli),
            env=env,
        )
        self.assertEqual(project.returncode, 0, project.stderr + project.stdout)
        project_result = self.parse_json(project)
        self.assertTrue(project_result["ok"])
        self.assertEqual(project_result["codex"]["action"], "updated")
        self.assertEqual(project_result["preauth"], "project")
        project_env = self.server()["env"]
        self.assertEqual(project_env["CB_BATON_PREAUTH"], "project")
        # Explicit preauth opt-in only writes CB_BATON_PREAUTH; the installer
        # must not also loosen approval mode or channel to make it effective.
        self.assertEqual(project_env["CB_BATON_APPROVAL"], "native")
        self.assertNotIn("CB_BATON_APPROVAL_CHANNEL", project_env)
        meta = json.loads((self.install_dir / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["preauth"], "project")

        off = self.run_installer(
            self.install_args(["--preauth", "off", "--no-install-cli", "--json"], cli=cli),
            env=env,
        )
        self.assertEqual(off.returncode, 0, off.stderr + off.stdout)
        off_result = self.parse_json(off)
        self.assertTrue(off_result["ok"])
        self.assertEqual(off_result["preauth"], "off")
        off_env = self.server()["env"]
        self.assertNotIn("CB_BATON_PREAUTH", off_env)
        self.assertEqual(off_env["CB_BATON_APPROVAL"], "native")
        self.assertNotIn("CB_BATON_APPROVAL_CHANNEL", off_env)
        meta = json.loads((self.install_dir / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["preauth"], "off")

    def test_install_and_update_preserve_manual_project_preauth_until_explicit_off(self) -> None:
        cli = self.make_fake_cli()
        env = self.base_env()
        install = self.run_installer(
            self.install_args(
                ["--approval", "hybrid", "--approval-channel", "client", "--no-install-cli", "--json"],
                cli=cli,
            ),
            env=env,
        )
        self.assertEqual(install.returncode, 0, install.stderr + install.stdout)
        self.assertNotIn("CB_BATON_PREAUTH", self.server()["env"])

        # Simulate a pre-existing manual/legacy registration: project is in the
        # managed Codex block, while the old installer's meta.json had no field.
        text = self.codex_config.read_text(encoding="utf-8")
        anchor = 'CB_BATON_APPROVAL = "hybrid"'
        manual_text = text.replace(anchor, anchor + '\nCB_BATON_PREAUTH = "project"', 1)
        self.assertNotEqual(manual_text, text)
        self.write_config(manual_text)
        manual_bytes = self.codex_config.read_bytes()
        meta_path = self.install_dir / "meta.json"
        old_meta = json.loads(meta_path.read_text(encoding="utf-8"))
        old_meta.pop("preauth", None)
        meta_path.write_text(json.dumps(old_meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        # Re-running install without --preauth must not drop the existing project.
        reinstall = self.run_installer(
            self.install_args(
                ["--approval", "hybrid", "--approval-channel", "client", "--no-install-cli", "--json"],
                cli=cli,
            ),
            env=env,
        )
        self.assertEqual(reinstall.returncode, 0, reinstall.stderr + reinstall.stdout)
        reinstalled = self.parse_json(reinstall)
        self.assertTrue(reinstalled["ok"])
        self.assertEqual(reinstalled["preauth"], "project")
        self.assertEqual(reinstalled["codex"]["action"], "unchanged")
        self.assertEqual(self.codex_config.read_bytes(), manual_bytes)
        self.assertEqual(self.server()["env"]["CB_BATON_PREAUTH"], "project")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["preauth"], "project")

        # Update from a local package without --preauth also preserves it.
        pkg = self.make_package(
            self.case_dir / "pkg preauth update",
            marker="# preauth update marker\n",
        )
        update = self.run_installer(
            ["update", "--install-dir", str(self.install_dir), "--json"],
            env=env,
            script=pkg / "scripts" / "install.py",
        )
        self.assertEqual(update.returncode, 0, update.stderr + update.stdout)
        updated = self.parse_json(update)
        self.assertTrue(updated["ok"])
        self.assertEqual(updated["preauth"], "project")
        self.assertEqual(updated["approval_channel"], "client")
        updated_env = self.server()["env"]
        self.assertEqual(updated_env["CB_BATON_PREAUTH"], "project")
        self.assertEqual(updated_env["CB_BATON_APPROVAL"], "hybrid")
        self.assertEqual(updated_env["CB_BATON_APPROVAL_CHANNEL"], "client")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["preauth"], "project")

        healthy = self.run_installer(["doctor", *self.path_args(), "--json"], env=env)
        self.assertEqual(healthy.returncode, 0, healthy.stdout + healthy.stderr)
        self.assertTrue(self.parse_json(healthy)["ok"])

        # Explicit --preauth off removes the opt-in while preserving approval.
        off = self.run_installer(
            ["update", "--install-dir", str(self.install_dir), "--preauth", "off", "--json"],
            env=env,
            script=pkg / "scripts" / "install.py",
        )
        self.assertEqual(off.returncode, 0, off.stderr + off.stdout)
        off_result = self.parse_json(off)
        self.assertTrue(off_result["ok"])
        self.assertTrue(off_result["changed"])
        self.assertEqual(off_result["preauth"], "off")
        self.assertEqual(off_result["codex"]["action"], "updated")
        self.assertTrue(Path(off_result["codex"]["backup"]).is_file())
        off_env = self.server()["env"]
        self.assertNotIn("CB_BATON_PREAUTH", off_env)
        self.assertEqual(off_env["CB_BATON_APPROVAL"], "hybrid")
        self.assertEqual(off_env["CB_BATON_APPROVAL_CHANNEL"], "client")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["preauth"], "off")

        healthy_off = self.run_installer(["doctor", *self.path_args(), "--json"], env=env)
        self.assertEqual(healthy_off.returncode, 0, healthy_off.stdout + healthy_off.stderr)
        self.assertTrue(self.parse_json(healthy_off)["ok"])

    def test_update_does_not_reenable_preauth_from_stale_meta(self) -> None:
        cli = self.make_fake_cli()
        env = self.base_env()
        install = self.run_installer(
            self.install_args(
                ["--approval", "hybrid", "--approval-channel", "client", "--preauth", "project",
                 "--no-install-cli", "--json"],
                cli=cli,
            ),
            env=env,
        )
        self.assertEqual(install.returncode, 0, install.stderr + install.stdout)
        self.assertEqual(self.server()["env"]["CB_BATON_PREAUTH"], "project")
        meta_path = self.install_dir / "meta.json"
        self.assertEqual(json.loads(meta_path.read_text(encoding="utf-8"))["preauth"], "project")

        # The user disables preauth in the actual registration without touching
        # the stale meta.json value.  Updating must not turn it back on.
        text = self.codex_config.read_text(encoding="utf-8")
        disabled = text.replace('CB_BATON_PREAUTH = "project"\n', "", 1)
        self.assertNotEqual(disabled, text)
        self.write_config(disabled)

        doctor = self.run_installer(["doctor", *self.path_args(), "--json"], env=env)
        self.assertEqual(doctor.returncode, 1, doctor.stdout + doctor.stderr)
        codex_check = {c["name"]: c for c in self.parse_json(doctor)["checks"]}["codex"]
        self.assertFalse(codex_check["ok"])
        self.assertIn("env.CB_BATON_PREAUTH", codex_check["detail"]["mismatched_fields"])

        update = self.run_installer(
            ["update", "--install-dir", str(self.install_dir), "--json"], env=env,
        )
        self.assertEqual(update.returncode, 0, update.stderr + update.stdout)
        result = self.parse_json(update)
        self.assertTrue(result["ok"])
        self.assertEqual(result["preauth"], "off")
        env_cfg = self.server()["env"]
        self.assertNotIn("CB_BATON_PREAUTH", env_cfg)
        self.assertEqual(env_cfg["CB_BATON_APPROVAL"], "hybrid")
        self.assertEqual(env_cfg["CB_BATON_APPROVAL_CHANNEL"], "client")
        self.assertEqual(json.loads(meta_path.read_text(encoding="utf-8"))["preauth"], "off")

    def test_invalid_preauth_is_rejected_before_any_change(self) -> None:
        cli = self.make_fake_cli()
        env = self.base_env()
        self.write_config(UNRELATED_CONFIG)
        bad_install = self.run_installer(
            self.install_args(["--preauth", "all", "--no-install-cli", "--json"], cli=cli),
            env=env,
        )
        self.assertEqual(bad_install.returncode, 1, bad_install.stdout + bad_install.stderr)
        result = self.parse_json(bad_install)
        self.assertFalse(result["ok"])
        self.assertIn("--preauth", result["error"])
        self.assertEqual(self.codex_config.read_text(encoding="utf-8"), UNRELATED_CONFIG)
        self.assertFalse(self.install_dir.exists())
        self.assertFalse(installer._wrapper_path(self.bin_dir).exists())
        self.assertEqual(self.log_lines(), [])

        install = self.run_installer(
            self.install_args(["--no-install-cli", "--json"], cli=cli), env=env,
        )
        self.assertEqual(install.returncode, 0, install.stderr + install.stdout)
        config_before = self.codex_config.read_bytes()
        meta_path = self.install_dir / "meta.json"
        meta_before = meta_path.read_bytes()
        log_before = self.log_lines()
        bad_update = self.run_installer(
            ["update", "--install-dir", str(self.install_dir), "--preauth", "all", "--json"],
            env=env,
        )
        self.assertEqual(bad_update.returncode, 1, bad_update.stdout + bad_update.stderr)
        bad_result = self.parse_json(bad_update)
        self.assertFalse(bad_result["ok"])
        self.assertIn("--preauth", bad_result["error"])
        self.assertEqual(self.codex_config.read_bytes(), config_before)
        self.assertEqual(meta_path.read_bytes(), meta_before)
        self.assertEqual(self.log_lines(), log_before)

    def test_update_does_not_lower_approval_protection(self) -> None:
        cli = self.make_fake_cli()
        env = self.base_env()
        install = self.run_installer(
            self.install_args(["--approval", "hybrid", "--no-install-cli", "--json"], cli=cli), env=env,
        )
        self.assertEqual(install.returncode, 0, install.stderr + install.stdout)
        # User manually tightened the managed registration to reject.
        text = self.codex_config.read_text(encoding="utf-8")
        tightened = text.replace('CB_BATON_APPROVAL = "hybrid"', 'CB_BATON_APPROVAL = "reject"', 1)
        self.assertNotEqual(tightened, text)
        self.write_config(tightened)

        pkg = self.make_package(self.case_dir / "pkg approval guard", marker="# approval guard marker\n")
        update = self.run_installer(
            ["update", "--install-dir", str(self.install_dir), "--json"],
            env=env, script=pkg / "scripts" / "install.py",
        )
        self.assertEqual(update.returncode, 0, update.stderr + update.stdout)
        updated = self.parse_json(update)
        self.assertTrue(updated["ok"])
        self.assertEqual(updated["defaults"]["approval"], "reject")
        self.assertEqual(self.server()["env"]["CB_BATON_APPROVAL"], "reject")
        meta = json.loads((self.install_dir / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["approval"], "reject")

        # A stricter recorded mode also wins over a weaker manual registration.
        reinstall = self.run_installer(
            self.install_args(["--approval", "reject", "--no-install-cli", "--json"], cli=cli), env=env,
        )
        self.assertEqual(reinstall.returncode, 0, reinstall.stderr + reinstall.stdout)
        text = self.codex_config.read_text(encoding="utf-8").replace(
            'CB_BATON_APPROVAL = "reject"', 'CB_BATON_APPROVAL = "hybrid"', 1
        )
        self.write_config(text)
        update2 = self.run_installer(
            ["update", "--install-dir", str(self.install_dir), "--json"],
            env=env, script=pkg / "scripts" / "install.py",
        )
        self.assertEqual(update2.returncode, 0, update2.stderr + update2.stdout)
        updated2 = self.parse_json(update2)
        self.assertTrue(updated2["ok"])
        self.assertEqual(updated2["defaults"]["approval"], "reject")
        self.assertEqual(self.server()["env"]["CB_BATON_APPROVAL"], "reject")

    def test_update_without_existing_install_is_refused(self) -> None:
        cp = self.run_installer(["update", "--install-dir", str(self.install_dir), "--json"], env=self.base_env())
        self.assertEqual(cp.returncode, 1)
        result = self.parse_json(cp)
        self.assertFalse(result["ok"])
        self.assertIn("install", result["error"])
        self.assertFalse(self.install_dir.exists())

    def test_update_downgrade_guard_and_allow_downgrade(self) -> None:
        cli = self.make_fake_cli()
        env = self.base_env()
        install = self.run_installer(self.install_args(["--no-install-cli", "--json"], cli=cli), env=env)
        self.assertEqual(install.returncode, 0, install.stderr + install.stdout)
        meta_path = self.install_dir / "meta.json"
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["version"] = "9.9.9"
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        refused = self.run_installer(["update", "--install-dir", str(self.install_dir), "--json"], env=env)
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("--allow-downgrade", self.parse_json(refused)["error"])
        self.assertEqual(json.loads(meta_path.read_text(encoding="utf-8"))["version"], "9.9.9")

        allowed = self.run_installer(["update", "--install-dir", str(self.install_dir), "--allow-downgrade", "--json"], env=env)
        self.assertEqual(allowed.returncode, 0, allowed.stdout + allowed.stderr)
        allowed_result = self.parse_json(allowed)
        self.assertTrue(allowed_result["ok"])
        self.assertEqual(allowed_result["previous_version"], "9.9.9")
        self.assertEqual(json.loads(meta_path.read_text(encoding="utf-8"))["version"], "0.2.0-beta.5")

    def test_update_unlocks_legacy_default_cb_baton_model_with_backup(self) -> None:
        cli = self.make_fake_cli()
        env = self.base_env()
        self.write_config(UNRELATED_CONFIG)
        install = self.run_installer(self.install_args(["--no-install-cli", "--json"], cli=cli), env=env)
        self.assertEqual(install.returncode, 0, install.stderr + install.stdout)
        self.assertNotIn("CB_BATON_MODEL", self.server()["env"])

        # Recreate what the previous installer wrote: the default model force-locked
        # in the managed env.  Updating with the fixed installer must remove it.
        text = self.codex_config.read_text(encoding="utf-8")
        anchor = 'CB_BATON_WAIT_MAX_S = "3500"'
        self.assertIn(anchor, text)
        legacy_text = text.replace(anchor, 'CB_BATON_MODEL = "deepseek-v4.1-flash"\n' + anchor, 1)
        self.write_config(legacy_text)
        legacy_bytes = self.codex_config.read_bytes()
        self.assertEqual(self.server()["env"]["CB_BATON_MODEL"], "deepseek-v4.1-flash")

        # Doctor flags the stale forced default as registration drift.
        doctor = self.run_installer(["doctor", *self.path_args(), "--json"], env=env)
        self.assertEqual(doctor.returncode, 1, doctor.stdout + doctor.stderr)
        doc = self.parse_json(doctor)
        codex_check = {c["name"]: c for c in doc["checks"]}["codex"]
        self.assertFalse(codex_check["ok"])
        self.assertIn("env.CB_BATON_MODEL", codex_check["detail"]["mismatched_fields"])

        update = self.run_installer(["update", "--install-dir", str(self.install_dir), "--json"], env=env)
        self.assertEqual(update.returncode, 0, update.stderr + update.stdout)
        result = self.parse_json(update)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["changed"])
        self.assertEqual(result["codex"]["action"], "updated")
        self.assertEqual(result["model_lock"], {"default": "deepseek-v4.1-flash", "selected": "deepseek-v4.1-flash", "locked": False})
        self.assertNotIn("CB_BATON_MODEL", self.server()["env"])
        backup = Path(result["codex"]["backup"])
        self.assertEqual(backup.read_bytes(), legacy_bytes)
        parsed = self.read_config()
        self.assertEqual(parsed["mcp_servers"]["other"]["command"], "/usr/bin/env")
        self.assertEqual(parsed["mcp_servers"]["codebuddy-baton-mock"]["command"], "python3")
        self.assertEqual(parsed["profiles"]["work"]["model"], "gpt-user-work")
        self.assertIn("# user comment: keep me", self.codex_config.read_text(encoding="utf-8"))

        healthy = self.run_installer(["doctor", *self.path_args(), "--json"], env=env)
        self.assertEqual(healthy.returncode, 0, healthy.stdout + healthy.stderr)
        doc2 = self.parse_json(healthy)
        self.assertTrue(doc2["ok"])
        self.assertFalse({c["name"]: c for c in doc2["checks"]}["model"]["detail"]["locked"])


class InstallerHistoryTests(InstallerTestBase):
    def new_history_dir(self, name: str = "history state 历史") -> Path:
        path = self.case_dir / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def test_default_off_explicit_history_dir_and_doctor(self) -> None:
        cli = self.make_fake_cli()
        env = self.base_env()
        history = self.new_history_dir()
        (history / "sessions.json").write_text('{"sessions": []}\n', encoding="utf-8")
        (history / ".ledger").mkdir()
        (history / ".ledger" / "runs.sqlite3").write_bytes(b"keep-ledger-data")

        default = self.run_installer(self.install_args(["--no-install-cli", "--json"], cli=cli), env=env)
        self.assertEqual(default.returncode, 0, default.stderr + default.stdout)
        default_result = self.parse_json(default)
        self.assertIsNone(default_result["history_dir"])
        self.assertNotIn("CB_BATON_HISTORY_DIR", self.server()["env"])
        self.assertIsNone(json.loads((self.install_dir / "meta.json").read_text(encoding="utf-8"))["history_dir"])

        doctor_default = self.run_installer(["doctor", *self.path_args(), "--json"], env=env)
        self.assertEqual(doctor_default.returncode, 0, doctor_default.stdout + doctor_default.stderr)
        doc_default = self.parse_json(doctor_default)
        history_check = {c["name"]: c for c in doc_default["checks"]}["history_dir"]
        self.assertTrue(history_check["ok"], history_check)
        self.assertFalse(history_check["detail"]["enabled"])
        self.assertIsNone(doc_default["history_dir"])
        self.assertFalse(doc_default["history"]["enabled"])

        enabled = self.run_installer(
            self.install_args(["--history-dir", str(history), "--no-install-cli", "--json"], cli=cli),
            env=env,
        )
        self.assertEqual(enabled.returncode, 0, enabled.stderr + enabled.stdout)
        enabled_result = self.parse_json(enabled)
        self.assertEqual(enabled_result["history_dir"], str(history.resolve()))
        self.assertEqual(self.server()["env"]["CB_BATON_HISTORY_DIR"], str(history.resolve()))
        meta = json.loads((self.install_dir / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["history_dir"], str(history.resolve()))
        self.assertEqual((history / "sessions.json").read_text(encoding="utf-8"), '{"sessions": []}\n')
        self.assertEqual((history / ".ledger" / "runs.sqlite3").read_bytes(), b"keep-ledger-data")

        doctor = self.run_installer(["doctor", *self.path_args(), "--json"], env=env)
        self.assertEqual(doctor.returncode, 0, doctor.stdout + doctor.stderr)
        doc = self.parse_json(doctor)
        self.assertTrue(doc["ok"], doc)
        history_check = {c["name"]: c for c in doc["checks"]}["history_dir"]
        self.assertTrue(history_check["ok"], history_check)
        self.assertTrue(history_check["detail"]["enabled"])
        self.assertEqual(history_check["detail"]["dir"], str(history.resolve()))
        self.assertEqual(doc["history_dir"], str(history.resolve()))
        self.assertTrue(doc["history"]["enabled"])

        # Re-running install without the flag preserves the already-registered directory.
        again = self.run_installer(self.install_args(["--no-install-cli", "--json"], cli=cli), env=env)
        self.assertEqual(again.returncode, 0, again.stderr + again.stdout)
        again_result = self.parse_json(again)
        self.assertEqual(again_result["history_dir"], str(history.resolve()))
        self.assertEqual(self.server()["env"]["CB_BATON_HISTORY_DIR"], str(history.resolve()))
        self.assertEqual((history / ".ledger" / "runs.sqlite3").read_bytes(), b"keep-ledger-data")

        # Human output describes both states.
        human = self.run_installer(self.install_args(["--no-install-cli"], cli=cli), env=env)
        self.assertEqual(human.returncode, 0, human.stderr + human.stdout)
        self.assertIn("历史目录", human.stdout)
        self.assertIn(str(history.resolve()), human.stdout)

    def test_update_keeps_registered_history_and_does_not_restore_deleted_from_stale_meta(self) -> None:
        cli = self.make_fake_cli()
        env = self.base_env()
        history = self.new_history_dir()
        state = history / "sessions.json"
        state.write_text('{"kept": true}\n', encoding="utf-8")
        install = self.run_installer(
            self.install_args(["--history-dir", str(history), "--no-install-cli", "--json"], cli=cli),
            env=env,
        )
        self.assertEqual(install.returncode, 0, install.stderr + install.stdout)
        pkg = self.make_package(self.case_dir / "pkg history update", marker="# history update marker\n")

        update = self.run_installer(
            ["update", "--install-dir", str(self.install_dir), "--json"],
            env=env,
            script=pkg / "scripts" / "install.py",
        )
        self.assertEqual(update.returncode, 0, update.stderr + update.stdout)
        up = self.parse_json(update)
        self.assertTrue(up["ok"], up)
        self.assertEqual(up["history_dir"], str(history.resolve()))
        self.assertEqual(self.server()["env"]["CB_BATON_HISTORY_DIR"], str(history.resolve()))
        meta_path = self.install_dir / "meta.json"
        self.assertEqual(json.loads(meta_path.read_text(encoding="utf-8"))["history_dir"], str(history.resolve()))
        self.assertEqual(state.read_text(encoding="utf-8"), '{"kept": true}\n')

        # Simulate the user deleting the registration entry while meta.json stays stale.
        text = self.codex_config.read_text(encoding="utf-8")
        stale = "\n".join(
            line for line in text.splitlines() if "CB_BATON_HISTORY_DIR" not in line
        ) + "\n"
        self.assertNotEqual(stale, text)
        self.write_config(stale)
        self.assertEqual(json.loads(meta_path.read_text(encoding="utf-8"))["history_dir"], str(history.resolve()))

        doctor_stale = self.run_installer(["doctor", *self.path_args(), "--json"], env=env)
        self.assertEqual(doctor_stale.returncode, 1, doctor_stale.stdout + doctor_stale.stderr)
        stale_doc = self.parse_json(doctor_stale)
        checks = {c["name"]: c for c in stale_doc["checks"]}
        self.assertFalse(checks["codex"]["ok"])
        self.assertIn("env.CB_BATON_HISTORY_DIR", checks["codex"]["detail"]["mismatched_fields"])
        self.assertFalse(checks["history_dir"]["ok"])
        self.assertIn("陈旧 meta", checks["history_dir"]["detail"]["error"])

        # Update must trust the current registration, not resurrect the stale meta value.
        update2 = self.run_installer(
            ["update", "--install-dir", str(self.install_dir), "--json"],
            env=env,
            script=pkg / "scripts" / "install.py",
        )
        self.assertEqual(update2.returncode, 0, update2.stderr + update2.stdout)
        up2 = self.parse_json(update2)
        self.assertTrue(up2["ok"], up2)
        self.assertTrue(up2["changed"])
        self.assertIsNone(up2["history_dir"])
        self.assertNotIn("CB_BATON_HISTORY_DIR", self.server()["env"])
        self.assertIsNone(json.loads(meta_path.read_text(encoding="utf-8"))["history_dir"])
        self.assertEqual(state.read_text(encoding="utf-8"), '{"kept": true}\n')

        doctor = self.run_installer(["doctor", *self.path_args(), "--json"], env=env)
        self.assertEqual(doctor.returncode, 0, doctor.stdout + doctor.stderr)
        doc = self.parse_json(doctor)
        self.assertTrue(doc["ok"], doc)
        self.assertFalse(doc["history"]["enabled"])

    def test_update_follows_current_manual_registered_history_override(self) -> None:
        cli = self.make_fake_cli()
        env = self.base_env()
        first = self.new_history_dir("history first")
        second = self.new_history_dir("history second")
        (first / "sessions.json").write_text("first\n", encoding="utf-8")
        (second / "sessions.json").write_text("second\n", encoding="utf-8")
        install = self.run_installer(
            self.install_args(["--history-dir", str(first), "--no-install-cli", "--json"], cli=cli),
            env=env,
        )
        self.assertEqual(install.returncode, 0, install.stderr + install.stdout)
        text = self.codex_config.read_text(encoding="utf-8")
        changed = text.replace(
            f'CB_BATON_HISTORY_DIR = "{first.resolve()}"',
            f'CB_BATON_HISTORY_DIR = "{second.resolve()}"',
            1,
        )
        self.assertNotEqual(changed, text)
        self.write_config(changed)

        doctor = self.run_installer(["doctor", *self.path_args(), "--json"], env=env)
        self.assertEqual(doctor.returncode, 1, doctor.stdout + doctor.stderr)
        checks = {c["name"]: c for c in self.parse_json(doctor)["checks"]}
        self.assertFalse(checks["history_dir"]["ok"])
        self.assertIn("不一致", checks["history_dir"]["detail"]["error"])

        update = self.run_installer(
            ["update", "--install-dir", str(self.install_dir), "--json"], env=env,
        )
        self.assertEqual(update.returncode, 0, update.stderr + update.stdout)
        up = self.parse_json(update)
        self.assertTrue(up["ok"], up)
        self.assertEqual(up["history_dir"], str(second.resolve()))
        self.assertEqual(self.server()["env"]["CB_BATON_HISTORY_DIR"], str(second.resolve()))
        meta = json.loads((self.install_dir / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["history_dir"], str(second.resolve()))
        self.assertEqual((first / "sessions.json").read_text(encoding="utf-8"), "first\n")
        self.assertEqual((second / "sessions.json").read_text(encoding="utf-8"), "second\n")

    def test_no_history_clears_registration_but_preserves_state_data(self) -> None:
        cli = self.make_fake_cli()
        env = self.base_env()
        history = self.new_history_dir()
        files = {
            "sessions.json": '{"sessions": []}\n',
            ".ledger/runs.sqlite3": "ledger-data",
            ".locks/session.lock": "lock-data",
            "user-note.txt": "keep me\n",
        }
        for rel, content in files.items():
            path = history / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        install = self.run_installer(
            self.install_args(["--history-dir", str(history), "--no-install-cli", "--json"], cli=cli),
            env=env,
        )
        self.assertEqual(install.returncode, 0, install.stderr + install.stdout)
        meta_path = self.install_dir / "meta.json"

        cleared = self.run_installer(
            ["update", "--install-dir", str(self.install_dir), "--no-history", "--json"], env=env,
        )
        self.assertEqual(cleared.returncode, 0, cleared.stderr + cleared.stdout)
        result = self.parse_json(cleared)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["changed"])
        self.assertEqual(result["codex"]["action"], "updated")
        self.assertTrue(Path(result["codex"]["backup"]).is_file())
        self.assertIsNone(result["history_dir"])
        self.assertNotIn("CB_BATON_HISTORY_DIR", self.server()["env"])
        self.assertIsNone(json.loads(meta_path.read_text(encoding="utf-8"))["history_dir"])
        self.assertTrue(history.is_dir())
        for rel, content in files.items():
            self.assertEqual((history / rel).read_text(encoding="utf-8"), content)

        doctor = self.run_installer(["doctor", *self.path_args(), "--json"], env=env)
        self.assertEqual(doctor.returncode, 0, doctor.stdout + doctor.stderr)
        doc = self.parse_json(doctor)
        self.assertTrue(doc["ok"], doc)
        checks = {c["name"]: c for c in doc["checks"]}
        self.assertTrue(checks["history_dir"]["ok"], checks["history_dir"])
        self.assertFalse(checks["history_dir"]["detail"]["enabled"])
        self.assertFalse(doc["history"]["enabled"])
        self.assertIsNone(doc["history_dir"])

        # Conflicting flags are a usage error and leave config/meta untouched.
        config_before = self.codex_config.read_bytes()
        meta_before = meta_path.read_bytes()
        log_before = self.log_lines()
        conflict = self.run_installer(
            [
                "update", "--install-dir", str(self.install_dir),
                "--history-dir", str(history), "--no-history", "--json",
            ],
            env=env,
        )
        self.assertEqual(conflict.returncode, 2, conflict.stdout + conflict.stderr)
        self.assertEqual(self.codex_config.read_bytes(), config_before)
        self.assertEqual(meta_path.read_bytes(), meta_before)
        self.assertEqual(self.log_lines(), log_before)

    def test_invalid_history_dirs_rejected_without_changes(self) -> None:
        cli = self.make_fake_cli()
        env = self.base_env()
        self.write_config(UNRELATED_CONFIG)
        config_before = self.codex_config.read_bytes()
        self.workspace_home.mkdir(parents=True)
        existing_file = self.case_dir / "history not a dir"
        existing_file.write_text("file\n", encoding="utf-8")
        root_dir = self.case_dir / "static workspace root"
        root_dir.mkdir()
        link_path = self.case_dir / "history link"
        link_supported = True
        try:
            link_path.symlink_to(self.new_history_dir("link target"), target_is_directory=True)
        except (OSError, NotImplementedError):
            link_supported = False

        cases: list[tuple[str, str, dict[str, str], str]] = [
            ("relative", "relative/history", {}, "绝对"),
            ("root", str(Path("/")), {}, "根目录"),
            ("home", str(self.home), {}, "主目录"),
            ("file", str(existing_file), {}, "不是普通目录"),
            ("missing-parent", str(self.case_dir / "missing parent" / "history"), {}, "父目录"),
            ("workspace-equal", str(self.workspace_home), {}, "workspace home"),
            ("workspace-child", str(self.workspace_home / "history"), {}, "workspace home"),
            ("workspace-parent", str(self.data_dir), {}, "workspace home"),
            ("root-equal", str(root_dir), {"CB_BATON_ROOTS": str(root_dir)}, "CB_BATON_ROOTS"),
            ("root-child", str(root_dir / "history"), {"CB_BATON_ROOTS": str(root_dir)}, "CB_BATON_ROOTS"),
        ]
        if link_supported:
            cases.append(("symlink", str(link_path), {}, "符号链接"))

        for name, raw, extra_env, needle in cases:
            with self.subTest(case=name):
                env_use = self.base_env(extra_env) if extra_env else env
                cp = self.run_installer(
                    self.install_args(["--history-dir", raw, "--no-install-cli", "--json"], cli=cli),
                    env=env_use,
                )
                self.assertEqual(cp.returncode, 1, cp.stdout + cp.stderr)
                result = self.parse_json(cp)
                self.assertFalse(result["ok"])
                self.assertIn("--history-dir", result["error"])
                self.assertIn(needle, result["error"])
                self.assertEqual(self.codex_config.read_bytes(), config_before)
                self.assertFalse(self.install_dir.exists())
                self.assertFalse(installer._wrapper_path(self.bin_dir).exists())
                self.assertEqual(self.log_lines(), [])

    def test_update_rejects_invalid_registered_history_until_explicit_fix(self) -> None:
        cli = self.make_fake_cli()
        env = self.base_env()
        history = self.new_history_dir()
        state = history / "sessions.json"
        state.write_text('{"state": "keep"}\n', encoding="utf-8")
        install = self.run_installer(
            self.install_args(["--history-dir", str(history), "--no-install-cli", "--json"], cli=cli),
            env=env,
        )
        self.assertEqual(install.returncode, 0, install.stderr + install.stdout)
        meta_path = self.install_dir / "meta.json"
        text = self.codex_config.read_text(encoding="utf-8")
        broken = text.replace(
            f'CB_BATON_HISTORY_DIR = "{history.resolve()}"',
            'CB_BATON_HISTORY_DIR = "relative/history"',
            1,
        )
        self.assertNotEqual(broken, text)
        self.write_config(broken)
        config_before = self.codex_config.read_bytes()
        meta_before = meta_path.read_bytes()
        backups_before = sorted((self.data_dir / "backups").glob("install-*"))

        bad = self.run_installer(
            ["update", "--install-dir", str(self.install_dir), "--json"], env=env,
        )
        self.assertEqual(bad.returncode, 1, bad.stdout + bad.stderr)
        result = self.parse_json(bad)
        self.assertFalse(result["ok"])
        self.assertIn("CB_BATON_HISTORY_DIR", result["error"])
        self.assertIn("绝对", result["error"])
        self.assertIn("--no-history", result["error"])
        self.assertEqual(self.codex_config.read_bytes(), config_before)
        self.assertEqual(meta_path.read_bytes(), meta_before)
        self.assertEqual(sorted((self.data_dir / "backups").glob("install-*")), backups_before)
        self.assertEqual(state.read_text(encoding="utf-8"), '{"state": "keep"}\n')

        fixed = self.run_installer(
            [
                "update", "--install-dir", str(self.install_dir),
                "--history-dir", str(history), "--json",
            ],
            env=env,
        )
        self.assertEqual(fixed.returncode, 0, fixed.stderr + fixed.stdout)
        fixed_result = self.parse_json(fixed)
        self.assertTrue(fixed_result["ok"], fixed_result)
        self.assertEqual(fixed_result["history_dir"], str(history.resolve()))
        self.assertEqual(self.server()["env"]["CB_BATON_HISTORY_DIR"], str(history.resolve()))
        self.assertEqual(json.loads(meta_path.read_text(encoding="utf-8"))["history_dir"], str(history.resolve()))
        self.assertEqual(state.read_text(encoding="utf-8"), '{"state": "keep"}\n')

    def test_doctor_diagnoses_filesystem_and_roots_problems_without_mutating(self) -> None:
        cli = self.make_fake_cli()
        env = self.base_env()
        history = self.new_history_dir()
        state = history / "sessions.json"
        state.write_text('{"ok": true}\n', encoding="utf-8")
        install = self.run_installer(
            self.install_args(["--history-dir", str(history), "--no-install-cli", "--json"], cli=cli),
            env=env,
        )
        self.assertEqual(install.returncode, 0, install.stderr + install.stdout)
        saved = self.case_dir / "history saved original"
        history.rename(saved)
        history.write_text("not a directory\n", encoding="utf-8")

        bad_file = self.run_installer(["doctor", *self.path_args(), "--json"], env=env)
        self.assertEqual(bad_file.returncode, 1, bad_file.stdout + bad_file.stderr)
        doc_file = self.parse_json(bad_file)
        check = {c["name"]: c for c in doc_file["checks"]}["history_dir"]
        self.assertFalse(check["ok"])
        self.assertIn("不是普通目录", check["detail"]["error"])
        self.assertTrue(history.is_file())
        self.assertEqual((saved / "sessions.json").read_text(encoding="utf-8"), '{"ok": true}\n')

        history.unlink()
        missing = self.run_installer(["doctor", *self.path_args(), "--json"], env=env)
        self.assertEqual(missing.returncode, 0, missing.stdout + missing.stderr)
        doc_missing = self.parse_json(missing)
        check_missing = {c["name"]: c for c in doc_missing["checks"]}["history_dir"]
        self.assertTrue(check_missing["ok"], check_missing)
        self.assertTrue(check_missing["detail"]["enabled"])
        self.assertFalse(check_missing["detail"]["created"])
        # doctor is read-only: the service, not doctor/installer, creates it on first use.
        self.assertFalse(history.exists())

        symlink_supported = True
        try:
            history.symlink_to(saved, target_is_directory=True)
        except (OSError, NotImplementedError):
            symlink_supported = False
        if symlink_supported:
            link_doc = self.run_installer(["doctor", *self.path_args(), "--json"], env=env)
            self.assertEqual(link_doc.returncode, 1, link_doc.stdout + link_doc.stderr)
            check_link = {c["name"]: c for c in self.parse_json(link_doc)["checks"]}["history_dir"]
            self.assertFalse(check_link["ok"])
            self.assertIn("符号链接", check_link["detail"]["error"])
            self.assertTrue(history.is_symlink())
            history.unlink()
        if not history.exists():
            saved.rename(history)

        roots_env = self.base_env({"CB_BATON_ROOTS": str(history)})
        overlap = self.run_installer(["doctor", *self.path_args(), "--json"], env=roots_env)
        self.assertEqual(overlap.returncode, 1, overlap.stdout + overlap.stderr)
        check_overlap = {c["name"]: c for c in self.parse_json(overlap)["checks"]}["history_dir"]
        self.assertFalse(check_overlap["ok"])
        self.assertIn("CB_BATON_ROOTS", check_overlap["detail"]["error"])
        self.assertTrue(history.is_dir())
        self.assertEqual(state.read_text(encoding="utf-8"), '{"ok": true}\n')

        healthy = self.run_installer(["doctor", *self.path_args(), "--json"], env=env)
        self.assertEqual(healthy.returncode, 0, healthy.stdout + healthy.stderr)
        self.assertTrue(self.parse_json(healthy)["ok"])


class InstallerDoctorTests(InstallerTestBase):
    def test_doctor_reports_missing_install_and_unsupported_platform_helpers(self) -> None:
        cp = self.run_installer(["doctor", *self.path_args(), "--json"])
        self.assertEqual(cp.returncode, 1)
        result = self.parse_json(cp)
        self.assertFalse(result["ok"])
        checks = {c["name"]: c for c in result["checks"]}
        self.assertFalse(checks["install"]["ok"])
        self.assertIn("login", checks)
        self.assertFalse(result["login"]["auth_verified"])

        self.assertFalse(installer.python_supported((3, 10)))
        self.assertTrue(installer.python_supported((3, 11)))
        self.assertTrue(installer.detect_platform("darwin", "arm64").supported)
        win = installer.detect_platform("win32", "AMD64")
        self.assertTrue(win.supported)
        self.assertEqual((win.platform, win.arch), ("windows", "x64"))
        self.assertFalse(installer.detect_platform("linux", "x86_64").supported)
        self.assertFalse(installer.detect_platform("darwin", "ppc").supported)
        self.assertLess(installer.compare_versions("0.2.0-beta.1", "0.2.0"), 0)
        self.assertLess(installer.compare_versions("0.2.0-beta.1", "0.2.0-beta.2"), 0)
        self.assertEqual(installer.compare_versions("0.2.0-beta.1", "0.2.0-beta.1"), 0)
        self.assertGreater(installer.compare_versions("0.2.0", "0.1.9"), 0)
        self.assertGreater(installer.compare_versions("0.2.0", "0.2.0-beta.1"), 0)

    def test_doctor_detects_corruption_and_missing_cli(self) -> None:
        cli = self.make_fake_cli()
        install = self.run_installer(self.install_args(["--no-install-cli", "--json"], cli=cli))
        self.assertEqual(install.returncode, 0, install.stderr + install.stdout)

        healthy = self.run_installer(["doctor", *self.path_args(), "--json"])
        self.assertEqual(healthy.returncode, 0, healthy.stdout + healthy.stderr)
        self.assertTrue(self.parse_json(healthy)["ok"])

        # Remove the CLI the registration points at -> doctor fails the CLI check and flags config drift.
        cli.unlink()
        no_cli = self.run_installer(["doctor", *self.path_args(), "--json"])
        self.assertEqual(no_cli.returncode, 1, no_cli.stdout + no_cli.stderr)
        doc = self.parse_json(no_cli)
        self.assertFalse(doc["ok"])
        checks = {c["name"]: c for c in doc["checks"]}
        self.assertFalse(checks["cli"]["ok"])
        self.assertFalse(checks["codex"]["ok"])

        # Restore CLI, then corrupt an installed file -> install integrity check fails.
        cli = self.make_fake_cli()
        target = self.install_dir / "cb_baton" / "util.py"
        target.write_text("broken\n", encoding="utf-8")
        corrupt = self.run_installer(["doctor", *self.path_args(), "--json"])
        self.assertEqual(corrupt.returncode, 1, corrupt.stdout + corrupt.stderr)
        doc2 = self.parse_json(corrupt)
        checks2 = {c["name"]: c for c in doc2["checks"]}
        self.assertFalse(checks2["install"]["ok"])
        self.assertIn("util.py", checks2["install"]["message"])
        self.assertTrue(checks2["cli"]["ok"], checks2["cli"])

    def test_doctor_reports_truncated_meta_without_crashing(self) -> None:
        self.install_dir.mkdir(parents=True)
        (self.install_dir / "meta.json").write_text(
            json.dumps({"schema": 1, "name": "codebuddy-baton", "version": "0.2.0-beta.2", "files": {}}),
            encoding="utf-8",
        )
        cp = self.run_installer(["doctor", *self.path_args(), "--json"])
        self.assertEqual(cp.returncode, 1, cp.stdout + cp.stderr)
        result = self.parse_json(cp)
        self.assertFalse(result["ok"])
        checks = {c["name"]: c for c in result["checks"]}
        self.assertFalse(checks["codex"]["ok"])
        self.assertFalse(result["login"]["auth_verified"])


class InstallerEntryScriptTests(InstallerTestBase):
    def test_entry_scripts_exist_and_ps1_is_ascii_and_forwards(self) -> None:
        for name in ("install.sh", "uninstall.sh", "install.ps1", "uninstall.ps1"):
            path = ROOT / name
            self.assertTrue(path.is_file(), f"missing {name}")
        for name, verb in (("install.ps1", "install"), ("uninstall.ps1", "uninstall")):
            content = (ROOT / name).read_bytes()
            content.decode("ascii")  # Windows PowerShell 5.1 friendly
            text = content.decode("ascii")
            for needle in ("$MyInvocation.MyCommand.Path", "scripts\\install.py", f" {verb} @Rest", "$args", "CB_BATON_PYTHON", "Get-Command"):
                self.assertIn(needle, text, f"{name} missing {needle}")
        for name, verb in (("install.sh", "install"), ("uninstall.sh", "uninstall")):
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn("scripts/install.py", text)
            self.assertIn(f'"$INSTALLER" {verb} "$@"', text)
            self.assertIn("python3.11", text)
            self.assertIn("CB_BATON_PYTHON", text)
            if os.name != "nt":
                self.assertTrue(os.access(ROOT / name, os.X_OK), f"{name} not executable")

    def test_shell_wrappers_forward_in_isolated_home(self) -> None:
        if os.name == "nt":
            self.skipTest("POSIX shell wrappers are exercised on macOS/Linux only")
        cli = self.make_fake_cli()
        env = self.base_env({"CB_BATON_PYTHON": sys.executable})
        help_cp = subprocess.run(["/bin/sh", str(ROOT / "install.sh"), "--help"], cwd=str(self.home), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", timeout=60)
        self.assertEqual(help_cp.returncode, 0, help_cp.stderr)
        self.assertIn("usage", help_cp.stdout.lower())
        un_help = subprocess.run(["/bin/sh", str(ROOT / "uninstall.sh"), "--help"], cwd=str(self.home), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", timeout=60)
        self.assertEqual(un_help.returncode, 0, un_help.stderr)
        self.assertIn("usage", un_help.stdout.lower())
        self.assertFalse(self.install_dir.exists())

        install = subprocess.run(
            ["/bin/sh", str(ROOT / "install.sh"), *self.path_args(), "--cli", str(cli), "--no-install-cli", "--json"],
            cwd=str(self.home), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", timeout=120,
        )
        self.assertEqual(install.returncode, 0, install.stderr + install.stdout)
        result = json.loads(install.stdout)
        self.assertTrue(result["ok"])
        self.assertTrue((self.install_dir / "meta.json").is_file())

        uninstall = subprocess.run(
            ["/bin/sh", str(ROOT / "uninstall.sh"), *self.path_args(), "--json"],
            cwd=str(self.home), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", timeout=120,
        )
        self.assertEqual(uninstall.returncode, 0, uninstall.stderr + uninstall.stdout)
        un = json.loads(uninstall.stdout)
        self.assertTrue(un["ok"])
        self.assertFalse(self.install_dir.exists())

    def test_windows_powershell_wrappers_run_when_on_windows(self) -> None:
        if os.name != "nt":
            self.skipTest("Windows PowerShell entry scripts are exercised on Windows")
        shell = shutil.which("powershell") or shutil.which("pwsh")
        if not shell:
            self.skipTest("PowerShell not available")
        cli = self.make_fake_cli()
        env = self.base_env({"CB_BATON_PYTHON": sys.executable})
        common = ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File"]
        help_cp = subprocess.run([shell, *common, str(ROOT / "install.ps1"), "--help"], cwd=str(self.home), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", timeout=120)
        self.assertEqual(help_cp.returncode, 0, help_cp.stderr + help_cp.stdout)
        install = subprocess.run(
            [shell, *common, str(ROOT / "install.ps1"), *self.path_args(), "--cli", str(cli), "--no-install-cli"],
            cwd=str(self.home), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", timeout=180,
        )
        self.assertEqual(install.returncode, 0, install.stderr + install.stdout)
        self.assertTrue((self.install_dir / "meta.json").is_file())
        uninstall = subprocess.run(
            [shell, *common, str(ROOT / "uninstall.ps1"), *self.path_args()],
            cwd=str(self.home), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", timeout=180,
        )
        self.assertEqual(uninstall.returncode, 0, uninstall.stderr + uninstall.stdout)
        self.assertFalse(self.install_dir.exists())


class InstallerUnitTests(unittest.TestCase):
    def test_wrapper_rendering_quotes_paths_with_spaces_and_apostrophes(self) -> None:
        posix = installer.render_wrapper("/p y's/python", "/i t/bin/codebuddy-baton", "posix")
        self.assertIn("codebuddy-baton installer managed wrapper", posix)
        self.assertIn("'\"'\"'", posix)
        self.assertIn('"$@"', posix)
        windows = installer.render_wrapper(r"C:\Py thon\python.exe", r"C:\Install Dir\bin\codebuddy-baton", "nt")
        self.assertIn("codebuddy-baton installer managed wrapper", windows)
        self.assertIn('"C:\\Py thon\\python.exe"', windows)
        self.assertIn('"C:\\Install Dir\\bin\\codebuddy-baton" %*', windows)

    def test_model_and_approval_validation(self) -> None:
        installer._validate_model_approval("deepseek-v4.1-flash", "native")
        installer._validate_model_approval("x", "reject")
        installer._validate_model_approval("x", "hybrid")
        with self.assertRaises(installer.InstallError):
            installer._validate_model_approval("", "native")
        with self.assertRaises(installer.InstallError):
            installer._validate_model_approval("bad\nmodel", "native")
        with self.assertRaises(installer.InstallError):
            installer._validate_model_approval("ok", "auto")

    def test_model_lock_semantics_in_registration(self) -> None:
        common = dict(
            install_dir=Path("/abs/install dir"),
            bin_dir=Path("/abs/bin dir"),
            data_dir=Path("/abs/data dir"),
            workspace_home=Path("/abs/data dir/workspaces"),
            codex_config=Path("/abs/codex config/config.toml"),
            approval="native",
            cli_path="/abs/codebuddy",
            python="/abs/python3.11",
        )
        self.assertFalse(installer.model_is_locked(installer.DEFAULT_MODEL))
        self.assertTrue(installer.model_is_locked("custom-model"))
        unlocked = installer.build_server(installer.Settings(model=installer.DEFAULT_MODEL, **common))
        self.assertNotIn("CB_BATON_MODEL", unlocked["env"])
        locked = installer.build_server(installer.Settings(model="custom-model", **common))
        self.assertEqual(locked["env"]["CB_BATON_MODEL"], "custom-model")
        self.assertEqual(
            installer._model_lock_info(installer.DEFAULT_MODEL),
            {"default": "deepseek-v4.1-flash", "selected": "deepseek-v4.1-flash", "locked": False},
        )
        self.assertIn("未写 CB_BATON_MODEL", installer._model_summary(installer.DEFAULT_MODEL))
        self.assertIn("可按任务切换", installer._model_summary(installer.DEFAULT_MODEL))
        self.assertIn("强制锁定", installer._model_summary("custom-model"))
        self.assertIn("--model deepseek-v4.1-flash", installer._model_summary("custom-model"))

    def test_preauth_validation_and_registration_is_opt_in(self) -> None:
        installer._validate_preauth("off")
        installer._validate_preauth("project")
        with self.assertRaises(installer.InstallError):
            installer._validate_preauth("all")
        common = dict(
            install_dir=Path("/abs/install dir"),
            bin_dir=Path("/abs/bin dir"),
            data_dir=Path("/abs/data dir"),
            workspace_home=Path("/abs/data dir/workspaces"),
            codex_config=Path("/abs/codex config/config.toml"),
            model=installer.DEFAULT_MODEL,
            approval="native",
            cli_path=None,
            python="/abs/python3.11",
        )
        default = installer.build_server(installer.Settings(**common))
        self.assertNotIn("CB_BATON_PREAUTH", default["env"])
        explicit_off = installer.build_server(installer.Settings(preauth="off", **common))
        self.assertNotIn("CB_BATON_PREAUTH", explicit_off["env"])
        project = installer.build_server(installer.Settings(preauth="project", **common))
        self.assertEqual(project["env"]["CB_BATON_PREAUTH"], "project")
        self.assertEqual(project["env"]["CB_BATON_APPROVAL"], "native")
        self.assertNotIn("CB_BATON_APPROVAL_CHANNEL", project["env"])

    def test_history_registration_is_opt_in_and_rejects_overlap(self) -> None:
        common = dict(
            install_dir=Path("/abs/install dir"),
            bin_dir=Path("/abs/bin dir"),
            data_dir=Path("/abs/data dir"),
            workspace_home=Path("/abs/data dir/workspaces"),
            codex_config=Path("/abs/codex config/config.toml"),
            model=installer.DEFAULT_MODEL,
            approval="native",
            cli_path=None,
            python="/abs/python3.11",
        )
        default = installer.build_server(installer.Settings(**common))
        self.assertNotIn("CB_BATON_HISTORY_DIR", default["env"])
        history = Path("/abs/history state 历史")
        enabled = installer.build_server(installer.Settings(history_dir=history, **common))
        self.assertEqual(enabled["env"]["CB_BATON_HISTORY_DIR"], str(history))

        with tempfile.TemporaryDirectory(prefix="cb-baton-history-unit-") as tmp:
            base = Path(tmp).resolve()
            workspace = base / "workspace home"
            workspace.mkdir()
            install_dir = base / "install dir"
            install_dir.mkdir()
            state = base / "history state"
            state.mkdir()
            self.assertEqual(
                installer._validate_history_directory(
                    str(state), workspace_home=workspace, install_dir=install_dir,
                ),
                state.resolve(),
            )
            for bad in (
                workspace,
                workspace / "child",
                base,
                install_dir,
                install_dir / "child",
                base / "missing parent" / "state",
            ):
                with self.subTest(bad=str(bad)):
                    with self.assertRaises(installer.InstallError):
                        installer._validate_history_directory(
                            str(bad), workspace_home=workspace, install_dir=install_dir,
                        )
            roots = [workspace]  # independent sanity check for the roots overlap branch
            with self.assertRaises(installer.InstallError):
                installer._validate_history_directory(
                    str(workspace / "child"), workspace_home=None, roots=roots,
                )

    def test_default_path_mapping_for_macos_and_windows(self) -> None:
        home = "/synthetic/home with space"
        codex_home = "/synthetic/codex home"
        env = {"HOME": home, "USERPROFILE": home, "CODEX_HOME": codex_home}
        with mock.patch.object(installer, "_is_windows_host", return_value=False):
            mapped = installer._default_paths(env)
        self.assertEqual(mapped["install_dir"], (Path(home) / ".local" / "share" / "codebuddy-baton").resolve(strict=False))
        self.assertEqual(mapped["bin_dir"], (Path(home) / ".local" / "bin").resolve(strict=False))
        self.assertEqual(mapped["data_dir"], (Path(home) / ".codebuddy-baton").resolve(strict=False))
        self.assertEqual(mapped["codex_config"], (Path(codex_home) / "config.toml").resolve(strict=False))

        local = "/synthetic/local appdata"
        win_env = {"HOME": home, "USERPROFILE": home, "LOCALAPPDATA": local}
        with mock.patch.object(installer, "_is_windows_host", return_value=True):
            win = installer._default_paths(win_env)
            self.assertEqual(installer._wrapper_path(win["bin_dir"]).name, "codebuddy-baton.cmd")
        self.assertEqual(win["install_dir"], (Path(local) / "codebuddy-baton" / "app").resolve(strict=False))
        self.assertEqual(win["bin_dir"], (Path(local) / "codebuddy-baton" / "bin").resolve(strict=False))
        self.assertEqual(win["data_dir"], (Path(home) / ".codebuddy-baton").resolve(strict=False))
        self.assertEqual(win["codex_config"], (Path(home) / ".codex" / "config.toml").resolve(strict=False))

    def test_release_version_matches_pyproject(self) -> None:
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(installer.TARGET_VERSION, project["project"]["version"])
        self.assertEqual(installer.TARGET_VERSION, "0.2.0-beta.5")
        doc = (ROOT / "docs" / "install.md").read_text(encoding="utf-8")
        self.assertIn(installer.TARGET_VERSION, doc)


if __name__ == "__main__":
    unittest.main()
