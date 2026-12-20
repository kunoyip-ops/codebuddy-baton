"""Offline tests for the strict-allowlist release packager.

Every test works on synthetic project trees in temporary directories. No test
reads user configuration or credentials, touches the repository's .runtime/ or
workspaces/ directories, or uses the network.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import unittest
import zipfile
from pathlib import Path
from typing import Mapping

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "package_release.py"
VERSION = "0.2.0-beta.4"
CHECKSUM_FILE = "SHA256SUMS.txt"


def _load_packager():
    spec = importlib.util.spec_from_file_location("_cb_baton_package_release_under_test", SCRIPT_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load packager module from {SCRIPT_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


release = _load_packager()


def _expected_mode(relpath: str) -> int:
    if relpath in ("install.sh", "uninstall.sh") or relpath.startswith("bin/"):
        return 0o755
    return 0o644


def _write_files(root: Path, files: Mapping[str, str]) -> None:
    for relpath, content in files.items():
        target = root / Path(*relpath.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content.encode("utf-8"))


def _tar_members(archive: Path) -> dict[str, tarfile.TarInfo]:
    with tarfile.open(archive, mode="r:gz") as handle:
        return {member.name: member for member in handle.getmembers()}


def _zip_infos(archive: Path) -> dict[str, zipfile.ZipInfo]:
    with zipfile.ZipFile(archive, mode="r") as handle:
        return {info.filename: info for info in handle.infolist()}


# Complete synthetic release inputs: every one of these must be selected.
FIXTURE_FILES: dict[str, str] = {
    "pyproject.toml": (
        "[project]\n"
        'name = "codebuddy-baton"\n'
        f'version = "{VERSION}"\n'
        'requires-python = ">=3.11"\n'
    ),
    "README.md": "# codebuddy-baton\n\nSynthetic fixture with placeholder paths only.\n",
    "README_EN.md": "# codebuddy-baton (English)\n\nSynthetic fixture.\n",
    "LICENSE": "Synthetic license text for tests.\n",
    "CHANGELOG.md": f"# Changelog\n\n## {VERSION}\n",
    "SECURITY.md": "# Security\n\nReport issues privately.\n",
    "install.sh": "#!/bin/sh\necho install\n",
    "install.ps1": "Write-Output 'install'\n",
    "uninstall.sh": "#!/bin/sh\necho uninstall\n",
    "uninstall.ps1": "Write-Output 'uninstall'\n",
    "scripts/install.py": "print('install')\n",
    "scripts/package_release.py": "# Stand-in; the real packager runs from the repository.\n",
    "cb_baton/__init__.py": f'__version__ = "{VERSION}"\n',
    "cb_baton/server.py": "def serve():\n    raise SystemExit(0)\n",
    "cb_baton/mock_acp.py": "print('mock')\n",
    "bin/codebuddy-baton": "#!/usr/bin/env python3\nprint('entry')\n",
    "docs/guide.md": "# Guide\n\nUse /absolute/path/project as a placeholder.\n",
    "docs/local-setup.md": "# Local development\n\nDocs names are not filtered by the examples rule.\n",
    "docs/config/reference.toml": 'root = "/absolute/path/project"\n',
    "examples/codex-config.toml": 'command = "/absolute/path/python3"\n',
    "examples/codex-config.mock.toml": 'backend = "mock"\n',
    "examples/nested/extra.json": '{"note": "placeholders only"}\n',
    "examples/notes.md": "# Examples\n",
}

# Local/private/runtime/test/build material that must never be selected.
EXCLUDED_FILES: dict[str, str] = {
    ".runtime/codebuddy": "runtime binary placeholder\n",
    ".runtime/testhome/.codebuddy/settings.json": '{"account": "placeholder"}\n',
    "workspaces/demo/project/state.txt": "workspace state\n",
    "sandbox-project/baton-check.txt": "sandbox output\n",
    "evidence/test-run.txt": "evidence output\n",
    "REPORT.md": "# Local report\n",
    "tests/test_release.py": "# Tests are not part of the release.\n",
    "tests/fixtures/secret.txt": "test fixture\n",
    ".github/workflows/ci.yml": "name: ci\n",
    ".git/config": "[remote]\n\turl = https://example.invalid/repo.git\n",
    "examples/codex-local.toml": "local override\n",
    "examples/codex.LOCAL.toml": "local override\n",
    "examples/local/custom.toml": "local override\n",
    "examples/nested/thing.local.json": '{"local": true}\n',
    "examples/locality.toml": "anything matching local is excluded\n",
    "examples/override.local.md": "local override\n",
    "cb_baton/__pycache__/server.cpython-311.pyc": "bytecode\n",
    "cb_baton/server.pyc": "bytecode\n",
    "cb_baton/local_notes.txt": "non-python file\n",
    "cb_baton/.hidden.py": "hidden file\n",
    "bin/.hidden-launcher": "#!/bin/sh\n",
    "bin/old.log": "log\n",
    "bin/Thumbs.db": "windows metadata\n",
    "docs/.draft/secret.md": "draft\n",
    "docs/bytecode.pyc": "bytecode\n",
    "docs/Desktop.ini": "windows metadata\n",
    "docs/archive.zip": "disallowed suffix\n",
    "examples/Thumbs.db": "windows metadata\n",
    "scripts/preview_local.py": "not on the script allowlist\n",
    "codex-local.toml": "root local override\n",
    "dist/stale.tar.gz": "old artifact\n",
    "build/lib/x.py": "build output\n",
    "codebuddy_baton.egg-info/PKG-INFO": "metadata\n",
    ".env": "PLACEHOLDER=1\n",
    ".venv/lib/site.py": "# virtualenv\n",
    ".DS_Store": "metadata\n",
    "Thumbs.db": "metadata\n",
}


class ProjectMetadataTests(unittest.TestCase):
    def test_real_pyproject_declares_expected_release_metadata(self) -> None:
        with (REPO_ROOT / "pyproject.toml").open("rb") as handle:
            data = tomllib.load(handle)
        project = data["project"]
        self.assertEqual(project["name"], "codebuddy-baton")
        self.assertEqual(project["version"], VERSION)
        self.assertEqual(project["license"], "LicenseRef-CodeBuddy-Baton-1.0")
        self.assertEqual(project["license-files"], ["LICENSE"])
        self.assertEqual(project["requires-python"], ">=3.11")
        self.assertEqual(project.get("dependencies", []), [])
        self.assertEqual(project["scripts"], {"codebuddy-baton": "cb_baton.server:serve"})
        self.assertEqual(data["build-system"]["build-backend"], "setuptools.build_meta")
        self.assertTrue(any(item.startswith("setuptools") for item in data["build-system"]["requires"]))
        self.assertEqual(data["tool"]["setuptools"]["packages"], ["cb_baton"])
        self.assertEqual(release.read_project_version(REPO_ROOT), VERSION)
        package_init = (REPO_ROOT / "cb_baton" / "__init__.py").read_text(encoding="utf-8")
        self.assertIn(f'__version__ = "{VERSION}"', package_init)


@unittest.skipUnless((REPO_ROOT / ".github" / "workflows").is_dir(),
                     "This source distribution does not include Actions workflows")
class WorkflowContractTests(unittest.TestCase):
    def test_ci_covers_macos_windows_and_the_supported_python_floor(self) -> None:
        ci = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("macos-latest", ci)
        self.assertIn("windows-latest", ci)
        self.assertIn('"3.11"', ci)
        self.assertIn("python -B -m unittest discover -s tests -v", ci)
        self.assertIn("python -B scripts/package_release.py --output-dir dist", ci)
        self.assertIn("python -B scripts/package_release.py --verify dist", ci)

    def test_tag_workflow_gates_release_on_macos_and_windows_tests(self) -> None:
        path = REPO_ROOT / ".github" / "workflows" / "release.yml"
        workflow = path.read_text(encoding="utf-8")
        self.assertIn("tags:", workflow)
        self.assertIn('"v*.*.*"', workflow)

        marker = "\n  release:\n"
        self.assertEqual(workflow.count(marker), 1, "expected one release job")
        gate, release_tail = workflow.split(marker, 1)
        release_job = marker + release_tail

        # Tag gate: both host platforms must run the complete offline suite.
        self.assertIn("\n  test:\n", gate)
        self.assertIn("macos-latest", gate)
        self.assertIn("windows-latest", gate)
        self.assertIn("python -B -m unittest discover -s tests -v", gate)
        self.assertNotIn("gh release create", gate)
        self.assertNotIn("contents: write", gate)

        # Publish job: waits for the gate, publishes on Ubuntu, never runs tests.
        self.assertIn("needs: test", release_job)
        self.assertRegex(release_job, r"if:\s*\$\{\{\s*needs\.test\.result == 'success'\s*\}\}")
        self.assertIn("runs-on: ubuntu-latest", release_job)
        self.assertNotIn("unittest", release_job)
        self.assertNotIn("Run offline tests", release_job)
        self.assertIn("contents: write", release_job)
        self.assertIn('python -B scripts/package_release.py --check-tag "$GITHUB_REF_NAME"', release_job)
        self.assertIn("python -B scripts/package_release.py --output-dir dist", release_job)
        self.assertIn("python -B scripts/package_release.py --verify dist", release_job)
        self.assertIn("sha256sum --check SHA256SUMS.txt", release_job)
        self.assertIn("gh release create", release_job)
        self.assertIn("SHA256SUMS.txt", release_job)


class ReleaseScannerTests(unittest.TestCase):
    def test_placeholder_paths_and_tokens_are_allowed(self) -> None:
        text = "\n".join(
            [
                "/absolute/path/project",
                "/Users/<user>/project",
                "/Users/example/project",
                r"C:\Users\example\project",
                r"C:\Users\%USERNAME%\project",
                "https://example.invalid/home/example/project",
                "ghp_" + "x" * 36,
            ]
        )
        findings = release.scan_text_for_leaks("docs/guide.md", text, home=Path("/srv/nonexistent-other-home"))
        self.assertEqual(findings, [])

    def test_injected_home_directory_is_detected_without_echoing_content(self) -> None:
        synthetic_home = Path("/srv/private-home/alice")
        text = f"copy from {synthetic_home.as_posix()}/project/secret.txt\n"
        findings = release.scan_text_for_leaks("docs/guide.md", text, home=synthetic_home)
        self.assertIn("home-dir", {finding.kind for finding in findings})
        self.assertTrue(all("alice" not in str(finding) for finding in findings))

    def test_private_key_and_token_shapes_are_detected(self) -> None:
        synthetic_token = "ghp_" + "a1b2c3d4" * 5
        text = "\n".join(
            [
                "-----BEGIN OPENSSH PRIVATE KEY-----",
                synthetic_token,
            ]
        )
        findings = release.scan_text_for_leaks("docs/guide.md", text, home=Path("/srv/nonexistent-other-home"))
        self.assertEqual({finding.kind for finding in findings}, {"private-key", "github-token"})
        self.assertTrue(all(synthetic_token not in str(finding) for finding in findings))

    def test_version_and_tag_validation(self) -> None:
        self.assertEqual(release.validate_version(VERSION), VERSION)
        self.assertEqual(release.verify_tag(f"v{VERSION}", VERSION), f"v{VERSION}")
        self.assertEqual(release.verify_tag(f"refs/tags/v{VERSION}", VERSION), f"v{VERSION}")
        for bad_version in ("", "../0.2.0", "0.2", "0.2.0 beta", "0.2.0-beta.2/extra"):
            with self.subTest(version=bad_version):
                with self.assertRaises(release.ReleaseError):
                    release.validate_version(bad_version)
        for bad_tag in ("v0.2.0", VERSION, f"v{VERSION}-extra", f"v{VERSION}\n"):
            with self.subTest(tag=bad_tag):
                with self.assertRaises(release.ReleaseError):
                    release.verify_tag(bad_tag, VERSION)

    def test_windows_path_validation_rejects_unportable_names(self) -> None:
        for good in ("docs/guide.md", "examples/codex-config.toml", "cb_baton/server.py", "bin/codebuddy-baton"):
            self.assertEqual(release.validate_release_relpath(good), good)
        for bad in (
            "",
            "/absolute.md",
            "docs\\guide.md",
            "../escape.md",
            "docs//guide.md",
            "docs/./guide.md",
            "C:/Users/alice/notes.md",
            "docs/bad:name.md",
            'docs/bad"name.md',
            "docs/bad<name.md",
            "docs/bad>name.md",
            "docs/bad|name.md",
            "docs/bad?name.md",
            "docs/bad*name.md",
            "docs/trailing.",
            "docs/trailing ",
            "docs/CON",
            "docs/con.txt",
            "docs/NUL.md",
            "docs/COM1",
            "docs/lpt9.log",
            "docs/line\nbreak.md",
        ):
            with self.subTest(path=bad):
                with self.assertRaises(release.ReleaseError):
                    release.validate_release_relpath(bad)

    def test_crlf_text_reports_correct_line_numbers(self) -> None:
        findings = release.scan_text_for_leaks(
            "docs/windows.txt",
            "header\r\nsee /Users/alice/private\r\n",
            home=Path("/srv/nonexistent-other-home"),
        )
        self.assertIn(
            ("docs/windows.txt", 2, "posix-user-path"),
            {(finding.path, finding.line, finding.kind) for finding in findings},
        )


class ReleasePackagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="cb-baton-release-test-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / "project"
        _write_files(self.root, FIXTURE_FILES)
        _write_files(self.root, EXCLUDED_FILES)
        self.prefix = f"codebuddy-baton-{VERSION}"
        self.tar_name = f"{self.prefix}.tar.gz"
        self.zip_name = f"{self.prefix}.zip"
        self.expected_relpaths = sorted(FIXTURE_FILES)
        self.expected_tar_names = {f"{self.prefix}/{relpath}" for relpath in FIXTURE_FILES}

    def _run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT_PATH), "--root", str(self.root), *args],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )

    def test_allowlist_is_strict_and_excludes_local_runtime_and_private_files(self) -> None:
        self.assertEqual(set(FIXTURE_FILES) & set(EXCLUDED_FILES), set())
        files = release.collect_release_files(self.root)
        self.assertEqual(files, self.expected_relpaths)
        self.assertEqual(set(files) & set(EXCLUDED_FILES), set())
        for relpath in files:
            self.assertNotIn("__pycache__", relpath)
            self.assertFalse(relpath.endswith(".pyc"))
        self.assertIn("docs/local-setup.md", files)
        self.assertIn("examples/nested/extra.json", files)
        for forbidden in (
            ".runtime/codebuddy",
            "workspaces/demo/project/state.txt",
            "examples/codex-local.toml",
            "examples/codex.LOCAL.toml",
            "examples/local/custom.toml",
            "examples/nested/thing.local.json",
            "examples/locality.toml",
            "REPORT.md",
            "tests/test_release.py",
            ".github/workflows/ci.yml",
            "cb_baton/__pycache__/server.cpython-311.pyc",
            "docs/archive.zip",
            "scripts/preview_local.py",
        ):
            self.assertNotIn(forbidden, files)
        top_level = {relpath for relpath in files if "/" not in relpath}
        self.assertTrue(top_level <= set(release.TOP_LEVEL_FILES))

    def test_build_creates_tar_zip_and_checksums_with_normalized_metadata(self) -> None:
        out = self.tmp / "dist"
        artifacts = release.build_release(self.root, out)
        out_resolved = out.resolve()
        self.assertEqual(artifacts.version, VERSION)
        self.assertEqual(artifacts.prefix, self.prefix)
        self.assertEqual(artifacts.tar_path, out_resolved / self.tar_name)
        self.assertEqual(artifacts.zip_path, out_resolved / self.zip_name)
        self.assertEqual(artifacts.checksums_path, out_resolved / CHECKSUM_FILE)
        self.assertEqual(artifacts.files, tuple(self.expected_relpaths))
        self.assertEqual(
            sorted(path.name for path in out_resolved.iterdir()),
            sorted([self.tar_name, self.zip_name, CHECKSUM_FILE]),
        )

        tar_members = _tar_members(artifacts.tar_path)
        self.assertEqual(set(tar_members), self.expected_tar_names)
        for name, member in tar_members.items():
            relpath = name[len(self.prefix) + 1 :]
            self.assertTrue(member.isreg(), name)
            self.assertEqual(member.mtime, 0, name)
            self.assertEqual((member.uid, member.gid, member.uname, member.gname), (0, 0, "", ""), name)
            self.assertEqual(member.mode & 0o7777, _expected_mode(relpath), name)

        zip_infos = _zip_infos(artifacts.zip_path)
        self.assertEqual(set(zip_infos), self.expected_tar_names)
        for name, info in zip_infos.items():
            relpath = name[len(self.prefix) + 1 :]
            self.assertFalse(info.is_dir(), name)
            self.assertEqual(info.date_time, (1980, 1, 1, 0, 0, 0), name)
            self.assertEqual(info.create_system, 3, name)
            self.assertEqual((info.external_attr >> 16) & 0o777, _expected_mode(relpath), name)

        with tarfile.open(artifacts.tar_path, mode="r:gz") as handle:
            for relpath, content in FIXTURE_FILES.items():
                extracted = handle.extractfile(f"{self.prefix}/{relpath}")
                self.assertIsNotNone(extracted, relpath)
                self.assertEqual(extracted.read(), content.encode("utf-8"), relpath)
        with zipfile.ZipFile(artifacts.zip_path, mode="r") as handle:
            self.assertIsNone(handle.testzip())
            for relpath, content in FIXTURE_FILES.items():
                self.assertEqual(handle.read(f"{self.prefix}/{relpath}"), content.encode("utf-8"), relpath)

        expected_manifest = "".join(
            f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n"
            for path in sorted((artifacts.tar_path, artifacts.zip_path), key=lambda item: item.name)
        )
        self.assertEqual(artifacts.checksums_path.read_text(encoding="utf-8"), expected_manifest)
        for line in expected_manifest.splitlines():
            self.assertRegex(line, r"^[0-9a-f]{64}  codebuddy-baton-" + re.escape(VERSION) + r"\.(?:tar\.gz|zip)$")

    def test_build_is_byte_reproducible(self) -> None:
        first_dir = self.tmp / "dist-first"
        second_dir = self.tmp / "dist-second"
        first = release.build_release(self.root, first_dir)
        second = release.build_release(self.root, second_dir)
        for name in (self.tar_name, self.zip_name, CHECKSUM_FILE):
            self.assertEqual((first_dir / name).read_bytes(), (second_dir / name).read_bytes(), name)
        release.build_release(self.root, first_dir)
        self.assertEqual((first_dir / self.tar_name).read_bytes(), (second_dir / self.tar_name).read_bytes())
        self.assertEqual(first.tar_path.read_bytes(), second.tar_path.read_bytes())

    def test_crlf_content_is_preserved_and_archive_paths_use_posix_separators(self) -> None:
        crlf = "# Windows checkout\r\n\r\nUse /absolute/path/project.\r\n"
        (self.root / "docs" / "windows-notes.md").write_bytes(crlf.encode("utf-8"))
        artifacts = release.build_release(self.root, self.tmp / "crlf-dist")
        member = f"{self.prefix}/docs/windows-notes.md"
        self.assertIn("docs/windows-notes.md", artifacts.files)
        with tarfile.open(artifacts.tar_path, mode="r:gz") as handle:
            extracted = handle.extractfile(member)
            self.assertIsNotNone(extracted)
            self.assertEqual(extracted.read(), crlf.encode("utf-8"))
        with zipfile.ZipFile(artifacts.zip_path, mode="r") as handle:
            self.assertEqual(handle.read(member), crlf.encode("utf-8"))
        manifest = artifacts.checksums_path.read_bytes()
        self.assertNotIn(b"\r", manifest)
        self.assertTrue(manifest.endswith(b"\n"))
        for relpath in artifacts.files:
            self.assertNotIn("\\", relpath)
            self.assertFalse(relpath.startswith("/"))
            self.assertNotRegex(relpath, r"^[A-Za-z]:")

    def test_entrypoint_permissions_are_forced_regardless_of_source_mode(self) -> None:
        executables = ("install.sh", "uninstall.sh", "bin/codebuddy-baton")
        for relpath in executables:
            if os.name != "nt":
                (self.root / Path(*relpath.split("/"))).chmod(0o600)
        artifacts = release.build_release(self.root, self.tmp / "exec-mode-dist")
        tar_members = _tar_members(artifacts.tar_path)
        zip_infos = _zip_infos(artifacts.zip_path)
        for relpath in executables:
            name = f"{self.prefix}/{relpath}"
            self.assertEqual(tar_members[name].mode & 0o777, 0o755, f"tar {relpath}")
            zip_info = zip_infos[name]
            self.assertEqual(zip_info.create_system, 3, f"zip create_system {relpath}")
            self.assertEqual((zip_info.external_attr >> 16) & 0o170000, stat.S_IFREG, f"zip file type {relpath}")
            self.assertEqual((zip_info.external_attr >> 16) & 0o777, 0o755, f"zip mode {relpath}")
        for relpath in ("scripts/install.py", "scripts/package_release.py", "install.ps1", "uninstall.ps1"):
            name = f"{self.prefix}/{relpath}"
            self.assertEqual(tar_members[name].mode & 0o777, 0o644, f"tar {relpath}")
            self.assertEqual((zip_infos[name].external_attr >> 16) & 0o777, 0o644, f"zip {relpath}")

    def test_unportable_windows_name_in_allowlisted_directory_fails_before_writing(self) -> None:
        try:
            (self.root / "docs" / "bad:name.md").write_bytes(b"# Bad name\n")
        except OSError:
            self.skipTest("filesystem does not allow ':' in file names")
        out = self.tmp / "bad-name-dist"
        with self.assertRaises(release.ReleaseError) as caught:
            release.build_release(self.root, out)
        self.assertIn("bad:name.md", str(caught.exception))
        self.assertFalse(out.exists())

    def test_sensitive_content_is_rejected_before_any_output_is_written(self) -> None:
        synthetic_token = "ghp_" + "a1b2c3d4" * 5
        cases = (
            (
                "docs/guide.md",
                "# Guide\n\nCopy from /Users/alice/Documents/private-project.\n",
                "posix-user-path",
                ("alice", "Documents"),
            ),
            (
                "examples/codex-config.toml",
                'cwd = "C:\\Users\\alice\\AppData\\Local\\project"\n',
                "windows-user-path",
                ("alice", "AppData"),
            ),
            (
                "README_EN.md",
                "# English\n\n-----BEGIN OPENSSH PRIVATE KEY-----\nnot a real key\n-----END OPENSSH PRIVATE KEY-----\n",
                "private-key",
                ("OPENSSH PRIVATE KEY", "not a real key"),
            ),
            (
                "docs/guide.md",
                f"token = {synthetic_token}\n",
                "github-token",
                (synthetic_token,),
            ),
        )
        for index, (relpath, content, kind, forbidden_strings) in enumerate(cases):
            with self.subTest(kind=kind):
                original = (self.root / relpath).read_bytes()
                try:
                    (self.root / relpath).write_bytes(content.encode("utf-8"))
                    out = self.tmp / f"leak-dist-{index}"
                    with self.assertRaises(release.LeakDetectedError) as caught:
                        release.build_release(self.root, out)
                    findings = caught.exception.findings
                    self.assertTrue(findings)
                    self.assertIn(kind, {finding.kind for finding in findings})
                    self.assertIn(relpath, {finding.path for finding in findings})
                    self.assertFalse(out.exists(), "no output directory may be created on a leak failure")
                    message = str(caught.exception)
                    for forbidden in forbidden_strings:
                        self.assertNotIn(forbidden, message)
                finally:
                    (self.root / relpath).write_bytes(original)

    def test_actual_current_home_path_is_rejected(self) -> None:
        current_home = Path.home()
        if current_home.parent == current_home:
            self.skipTest("home directory is a filesystem root")
        self._write_override("docs/guide.md", f"# Guide\n\n{current_home.as_posix()}/private-project\n")
        out = self.tmp / "actual-home-dist"
        with self.assertRaises(release.LeakDetectedError) as caught:
            release.build_release(self.root, out)
        self.assertIn("home-dir", {finding.kind for finding in caught.exception.findings})
        self.assertNotIn(str(current_home), str(caught.exception))
        self.assertFalse(out.exists())

    def test_missing_required_inputs_fail_before_writing(self) -> None:
        out = self.tmp / "missing-dist"
        (self.root / "LICENSE").unlink()
        with self.assertRaises(release.MissingFileError) as caught:
            release.build_release(self.root, out)
        self.assertIn("LICENSE", str(caught.exception))
        self.assertFalse(out.exists())
        _write_files(self.root, {"LICENSE": FIXTURE_FILES["LICENSE"]})

        (self.root / "scripts" / "install.py").unlink()
        with self.assertRaises(release.MissingFileError) as caught:
            release.collect_release_files(self.root)
        self.assertIn("scripts/install.py", str(caught.exception))
        _write_files(self.root, {"scripts/install.py": FIXTURE_FILES["scripts/install.py"]})

        shutil.rmtree(self.root / "docs")
        with self.assertRaises(release.MissingFileError) as caught:
            release.collect_release_files(self.root)
        self.assertIn("docs/", str(caught.exception))
        (self.root / "docs").mkdir()
        with self.assertRaises(release.ReleaseError) as caught:
            release.collect_release_files(self.root)
        self.assertIn("docs/", str(caught.exception))

    def test_non_utf8_text_input_fails_closed(self) -> None:
        (self.root / "docs" / "guide.md").write_bytes(b"\xff\xfe not utf-8\n")
        out = self.tmp / "bad-encoding-dist"
        with self.assertRaises(release.ReleaseError):
            release.build_release(self.root, out)
        self.assertFalse(out.exists())

    def test_symlinks_are_not_packaged(self) -> None:
        try:
            os.symlink(self.root / "README.md", self.root / "docs" / "linked.md")
            os.symlink(self.root / "examples", self.root / "docs" / "linked-dir", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlink creation is not permitted in this environment")
        files = release.collect_release_files(self.root)
        self.assertNotIn("docs/linked.md", files)
        self.assertFalse(any(relpath.startswith("docs/linked-dir/") for relpath in files))
        artifacts = release.build_release(self.root, self.tmp / "symlink-dist")
        self.assertEqual(list(artifacts.files), files)
        tar_members = _tar_members(artifacts.tar_path)
        self.assertNotIn(f"{self.prefix}/docs/linked.md", tar_members)
        self.assertNotIn(f"{self.prefix}/docs/linked-dir/guide.md", tar_members)
        self.assertNotIn(f"{self.prefix}/docs/linked-dir/codex-config.toml", tar_members)

    def test_output_locations_inside_runtime_or_workspaces_are_refused(self) -> None:
        with self.assertRaises(release.ReleaseError):
            release.build_release(self.root, self.root)
        for relative in ((".runtime", "dist"), ("workspaces", "dist"), (".RUNTIME", "dist")):
            target = self.root.joinpath(*relative)
            with self.subTest(target=relative):
                with self.assertRaises(release.ReleaseError):
                    release.build_release(self.root, target)
                self.assertFalse(target.exists())

    def test_verify_release_detects_tampering_and_recovers_after_restore(self) -> None:
        out = self.tmp / "tamper-dist"
        artifacts = release.build_release(self.root, out)
        tar_bytes = artifacts.tar_path.read_bytes()
        checksums_bytes = artifacts.checksums_path.read_bytes()

        artifacts.tar_path.write_bytes(tar_bytes + b"tampered")
        with self.assertRaises(release.ReleaseError):
            release.verify_release(out, VERSION, expected_files=self.expected_relpaths)
        artifacts.tar_path.write_bytes(tar_bytes)

        artifacts.checksums_path.write_text(
            f"{'0' * 64}  {self.tar_name}\n{'0' * 64}  {self.zip_name}\n",
            encoding="utf-8",
        )
        with self.assertRaises(release.ReleaseError):
            release.verify_release(out, VERSION)
        artifacts.checksums_path.write_bytes(checksums_bytes)

        verified = release.verify_release(out, VERSION, expected_files=self.expected_relpaths)
        self.assertEqual(verified.files, tuple(self.expected_relpaths))

    def test_cli_list_check_tag_build_and_verify(self) -> None:
        listed = self._run_cli("--list")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(listed.stdout.splitlines(), self.expected_relpaths)

        checked = self._run_cli("--check-tag", f"v{VERSION}")
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertIn(f"v{VERSION}", checked.stdout)

        mismatched = self._run_cli("--check-tag", "v9.9.9")
        self.assertNotEqual(mismatched.returncode, 0)
        self.assertIn("tag mismatch", mismatched.stderr)

        out = self.tmp / "cli-dist"
        built = self._run_cli("--output-dir", str(out))
        self.assertEqual(built.returncode, 0, built.stderr)
        self.assertTrue((out / self.tar_name).is_file())
        self.assertTrue((out / self.zip_name).is_file())
        self.assertTrue((out / CHECKSUM_FILE).is_file())

        verified = self._run_cli("--verify", str(out))
        self.assertEqual(verified.returncode, 0, verified.stderr)
        self.assertIn(self.tar_name, verified.stdout)
        self.assertIn(self.zip_name, verified.stdout)

    def _write_override(self, relpath: str, content: str) -> None:
        (self.root / Path(*relpath.split("/"))).write_bytes(content.encode("utf-8"))


if __name__ == "__main__":
    unittest.main()
