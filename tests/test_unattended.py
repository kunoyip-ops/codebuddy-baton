"""Isolated tests for the built-in unattended static acceptance module.

All fixtures live in temporary directories.  No project code, network, shell,
real configuration, or repository test suite is executed by these tests.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from cb_baton import unattended  # noqa: E402

PY = "builtin:python-syntax"
JSON = "builtin:json"
TOML = "builtin:toml"
CONFLICTS = "builtin:conflicts"
EXPECTED_KEYS = {"command", "ok", "executed", "reason", "files_checked"}


def _snapshot(root: Path) -> list[tuple[object, ...]]:
    """Capture names, types, sizes, mtimes and content digests without writes."""
    entries: list[tuple[object, ...]] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        for name in dirnames + filenames:
            path = os.path.join(dirpath, name)
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            info = os.lstat(path)
            if stat.S_ISLNK(info.st_mode):
                entries.append((rel, "link", os.readlink(path)))
            elif stat.S_ISREG(info.st_mode):
                data = Path(path).read_bytes()
                entries.append(
                    (
                        rel,
                        "file",
                        stat.S_IMODE(info.st_mode),
                        info.st_size,
                        info.st_mtime_ns,
                        hashlib.sha256(data).hexdigest(),
                    )
                )
            elif stat.S_ISDIR(info.st_mode):
                entries.append(
                    (rel, "dir", stat.S_IMODE(info.st_mode), info.st_mtime_ns)
                )
            else:
                entries.append((rel, "other", stat.S_IFMT(info.st_mode)))
    entries.sort()
    return entries


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self._project_tmp = tempfile.TemporaryDirectory(
            prefix="cb-baton-unattended-project-"
        )
        self._outside_tmp = tempfile.TemporaryDirectory(
            prefix="cb-baton-unattended-outside-"
        )
        self.addCleanup(self._project_tmp.cleanup)
        self.addCleanup(self._outside_tmp.cleanup)
        self.root = Path(self._project_tmp.name)
        self.outside = Path(self._outside_tmp.name)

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

    def run_check(
        self,
        command: object,
        root: Path | None = None,
        cancel: object | None = None,
    ) -> dict[str, object]:
        event = cancel if cancel is not None else threading.Event()
        return unattended.run_static(command, str(root or self.root), event)

    def assert_result_contract(self, result: dict[str, object]) -> None:
        self.assertEqual(set(result), EXPECTED_KEYS)
        self.assertIsInstance(result["command"], str)
        self.assertIs(type(result["ok"]), bool)
        self.assertIs(type(result["executed"]), bool)
        self.assertIsInstance(result["reason"], str)
        self.assertIs(type(result["files_checked"]), int)
        self.assertGreaterEqual(result["files_checked"], 0)
        self.assertLessEqual(len(result["reason"]), unattended.MAX_REASON_CHARS)
        self.assertNotIn("\n", result["reason"])


requires_scan = unittest.skipUnless(
    unattended._platform_safety_problem() is None,
    "requires safe descriptor-relative directory traversal",
)


class PortableTests(_Case):
    def test_platform_refusal_does_not_touch_workspace(self):
        with mock.patch.object(unattended.os, "name", "nt"), mock.patch.object(
            unattended.os, "open", side_effect=AssertionError("unexpected file access")
        ) as opened:
            result = unattended.run_static(PY, str(self.root), threading.Event())
        self.assertFalse(result["executed"])
        self.assertFalse(result["ok"])
        self.assertIn("平台安全能力不足", result["reason"])
        opened.assert_not_called()

    def test_portable_parsers(self):
        self.assertFalse(unattended._python_syntax(b"return 1")[0])
        self.assertTrue(unattended._python_syntax(b"x=1")[0])
        self.assertTrue(unattended._json_syntax(b"{}")[0])
        self.assertFalse(unattended._json_syntax(b"{")[0])
        self.assertTrue(unattended._toml_syntax(b"x = 1\n")[0])
        self.assertFalse(unattended._toml_syntax(b"x = [\n")[0])
        self.assertTrue(unattended._conflicts(b"x = 1\n=======\n")[0])
        self.assertFalse(unattended._conflicts(b"<<<<<<< HEAD\n")[0])


class ContractAndParsingTests(_Case):
    @requires_scan
    def test_supported_commands_and_result_contract(self) -> None:
        self.assertEqual(
            unattended.SUPPORTED_CHECKS, (PY, JSON, TOML, CONFLICTS)
        )
        self.write("pkg/good.py", "def answer():\n    return 42\n")
        self.write("pkg/good.json", '{"answer": 42}\n')
        self.write(
            "conf/good.toml", 'title = "ok"\n[section]\nvalue = 42\n'
        )
        self.write("conf/good.yaml", "answer: 42\n")

        py_result = self.run_check(PY)
        self.assert_result_contract(py_result)
        self.assertEqual(py_result["command"], PY)
        self.assertIs(py_result["ok"], True)
        self.assertIs(py_result["executed"], True)
        self.assertEqual(py_result["files_checked"], 1)
        self.assertIn("通过", py_result["reason"])

        json_result = self.run_check(JSON)
        self.assert_result_contract(json_result)
        self.assertEqual(json_result["command"], JSON)
        self.assertIs(json_result["ok"], True)
        self.assertIs(json_result["executed"], True)
        self.assertEqual(json_result["files_checked"], 1)
        self.assertIn("通过", json_result["reason"])

        toml_result = self.run_check(TOML)
        self.assert_result_contract(toml_result)
        self.assertEqual(toml_result["command"], TOML)
        self.assertIs(toml_result["ok"], True)
        self.assertIs(toml_result["executed"], True)
        self.assertEqual(toml_result["files_checked"], 1)
        self.assertIn("通过", toml_result["reason"])

        conflicts_result = self.run_check(CONFLICTS)
        self.assert_result_contract(conflicts_result)
        self.assertEqual(conflicts_result["command"], CONFLICTS)
        self.assertIs(conflicts_result["ok"], True)
        self.assertIs(conflicts_result["executed"], True)
        self.assertEqual(conflicts_result["files_checked"], 4)
        self.assertIn("通过", conflicts_result["reason"])

    @requires_scan
    def test_encoding_cookie_bom_and_utf16_json_are_supported(self) -> None:
        self.write("latin.py", b"# -*- coding: latin-1 -*-\nx = '\xe9'\n")
        self.write("bom.py", b"\xef\xbb\xbfx = 1\n")
        self.write("utf16.json", '{"value": 1}\n'.encode("utf-16"))
        py_result = self.run_check(PY)
        self.assertIs(py_result["ok"], True)
        self.assertEqual(py_result["files_checked"], 2)
        json_result = self.run_check(JSON)
        self.assertIs(json_result["ok"], True)
        self.assertEqual(json_result["files_checked"], 1)

    def test_only_exact_allowlisted_commands_are_accepted(self) -> None:
        self.write("good.py", "x = 1\n")
        self.write("good.json", '{"x": 1}\n')

        class StringSubclass(str):
            pass

        bad_commands: list[object] = [
            None,
            [],
            [PY],
            (PY,),
            123,
            True,
            b"builtin:json",
            PY + " ",
            " " + PY,
            PY + "\n",
            PY + "; id",
            PY + " && true",
            PY + " | cat",
            JSON + " --strict",
            "builtin:shell",
            "BUILTIN:JSON",
            "builtin:python-syntax,builtin:json",
            TOML + " ",
            CONFLICTS + " --strict",
            "builtin:TOML",
            "builtin:toml,builtin:conflicts",
            StringSubclass(PY),
            StringSubclass(TOML),
        ]
        with mock.patch.object(
            unattended,
            "_python_syntax",
            side_effect=AssertionError("parse must not run"),
        ) as parse:
            with mock.patch.object(
                unattended.json,
                "loads",
                side_effect=AssertionError("loads must not run"),
            ) as loads:
                for command in bad_commands:
                    with self.subTest(command=command):
                        result = self.run_check(command)
                        self.assert_result_contract(result)
                        self.assertIs(result["ok"], False)
                        self.assertIs(result["executed"], False)
                        self.assertEqual(result["files_checked"], 0)
                        self.assertIn("拒绝", result["reason"])
        parse.assert_not_called()
        loads.assert_not_called()

    @requires_scan
    def test_invalid_cwd_and_cancel_signals_fail_closed(self) -> None:
        self.write("good.py", "x = 1\n")
        file_cwd = self.root / "good.py"
        bad_cwds: list[object] = [
            None,
            "",
            ".",
            "relative/path",
            str(self.root / "missing"),
            str(file_cwd),
            b"bytes",
            str(self.root) + "\x00tail",
            123,
        ]
        with mock.patch.object(unattended, "_python_syntax") as parse:
            for cwd in bad_cwds:
                with self.subTest(cwd=cwd):
                    result = unattended.run_static(PY, cwd, threading.Event())
                    self.assert_result_contract(result)
                    self.assertIs(result["ok"], False)
                    self.assertIs(result["executed"], False)
                    self.assertEqual(result["files_checked"], 0)
                    self.assertIn("拒绝", result["reason"])
        parse.assert_not_called()

        with mock.patch.object(unattended, "_python_syntax") as parse:
            invalid = self.run_check(PY, cancel=object())
            self.assert_is_fail_closed(invalid)
            self.assertIn("取消信号", invalid["reason"])

            class RaisingEvent:
                def is_set(self) -> bool:
                    raise RuntimeError("SECRET_CANCEL_DETAIL")

            raised = self.run_check(PY, cancel=RaisingEvent())
            self.assert_is_fail_closed(raised)
            self.assertIn("取消", raised["reason"])
            self.assertNotIn("SECRET_CANCEL_DETAIL", raised["reason"])

            preset = threading.Event()
            preset.set()
            cancelled = self.run_check(PY, cancel=preset)
            self.assert_is_fail_closed(cancelled)
            self.assertIn("取消", cancelled["reason"])
        parse.assert_not_called()

    def assert_is_fail_closed(self, result: dict[str, object]) -> None:
        self.assert_result_contract(result)
        self.assertIs(result["ok"], False)
        self.assertIs(result["executed"], False)
        self.assertEqual(result["files_checked"], 0)

    @requires_scan
    def test_python_invalid_scope_and_duplicate_arguments(self):
        for source in ("return 42", "break", "def f(x,x): pass", "await task()"):
            with self.subTest(source=source):
                self.write("bad_scope.py", source)
                result = self.run_check(PY)
                self.assertFalse(result["ok"], result)
                self.assertIn("bad_scope.py:1", result["reason"])
                self.assertNotIn(source, result["reason"])

    @requires_scan
    def test_json_constant_line_ignores_string_literals(self):
        self.write("bad.json", '{"NaN":"NaN",\n"value":NaN}')
        result = self.run_check(JSON)
        self.assertFalse(result["ok"])
        self.assertIn("bad.json:2", result["reason"])

    @requires_scan
    def test_python_failure_reports_relative_path_line_and_no_source(self) -> None:
        sentinel = "SECRET_SOURCE_SENTINEL_123"
        self.write(
            "pkg/bad.py",
            "x = 1\n"
            "def broken(:\n"
            f"    {sentinel} = 'do not leak'\n",
        )
        result = self.run_check(PY)
        self.assert_result_contract(result)
        self.assertIs(result["ok"], False)
        self.assertIs(result["executed"], True)
        self.assertEqual(result["files_checked"], 1)
        self.assertIn("pkg/bad.py:2", result["reason"])
        self.assertNotIn(sentinel, result["reason"])
        self.assertNotIn(sentinel, repr(result))
        self.assertNotIn("do not leak", repr(result))

    @requires_scan
    def test_json_failure_and_nonstandard_constant_report_path_line_no_source(
        self,
    ) -> None:
        sentinel = "SECRET_JSON_SENTINEL_456"
        self.write(
            "conf/bad.json",
            "{\n"
            f'  "{sentinel}": "do not leak",\n'
            '  "broken": [1, 2,],\n'
            '  "after": true\n'
            "}\n",
        )
        result = self.run_check(JSON)
        self.assert_result_contract(result)
        self.assertIs(result["ok"], False)
        self.assertIs(result["executed"], True)
        self.assertEqual(result["files_checked"], 1)
        self.assertIn("conf/bad.json:3", result["reason"])
        self.assertNotIn(sentinel, result["reason"])
        self.assertNotIn(sentinel, repr(result))
        self.assertNotIn("do not leak", repr(result))

        self.write(
            "conf/nonstandard.json",
            "{\n"
            '  "value": NaN\n'
            "}\n",
        )
        strict = self.run_check(JSON)
        self.assert_result_contract(strict)
        self.assertIs(strict["ok"], False)
        self.assertEqual(strict["files_checked"], 2)
        self.assertIn("conf/nonstandard.json:2", strict["reason"])

    @requires_scan
    def test_multiple_failures_keep_bounded_relative_findings(self) -> None:
        self.write("z.py", "def (:\n")
        self.write("a/b.py", "x = 1\nif True print('bad')\n")
        result = self.run_check(PY)
        self.assert_result_contract(result)
        self.assertIs(result["ok"], False)
        self.assertEqual(result["files_checked"], 2)
        self.assertIn("z.py:1", result["reason"])
        self.assertIn("a/b.py:2", result["reason"])
        self.assertLessEqual(len(result["reason"]), unattended.MAX_REASON_CHARS)

    @requires_scan
    def test_python_null_byte_reports_relative_line_without_source(self) -> None:
        sentinel = "SECRET_NULL_SENTINEL"
        self.write("pkg/nul.py", b"x = 1\n\n# " + sentinel.encode() + b"\x00\n")
        result = self.run_check(PY)
        self.assert_result_contract(result)
        self.assertIs(result["ok"], False)
        self.assertEqual(result["files_checked"], 1)
        self.assertIn("pkg/nul.py:3", result["reason"])
        self.assertNotIn(sentinel, result["reason"])

    @requires_scan
    def test_empty_samples_never_pass(self) -> None:
        for command in (PY, JSON, TOML, CONFLICTS):
            with self.subTest(command=command, sample="empty"):
                result = self.run_check(command)
                self.assert_result_contract(result)
                self.assertIs(result["ok"], False)
                self.assertIs(result["executed"], True)
                self.assertEqual(result["files_checked"], 0)
                self.assertIn("空样本", result["reason"])

        self.write("only.txt", "not a supported static-check target")
        self.write(".hidden.py", "def (:\n")
        self.write(".hidden.json", "{bad")
        self.write("node_modules/bad.json", "{bad")
        self.write("secrets.py", "def (:\n")
        for command in (PY, JSON, TOML, CONFLICTS):
            with self.subTest(command=command, sample="ignored-only"):
                result = self.run_check(command)
                self.assert_result_contract(result)
                self.assertIs(result["ok"], False)
                self.assertEqual(result["files_checked"], 0)
                self.assertIn("空样本", result["reason"])

    @requires_scan
    def test_ordinary_source_names_are_not_over_skipped_as_sensitive(self) -> None:
        for index, name in enumerate(
            ("config.py", "auth.py", "tokenizer.py", "settings.py")
        ):
            project = self.root / f"ordinary_{index}"
            self.write(name, "x = 1\ndef broken(:\n", root=project)
            result = self.run_check(PY, root=project)
            with self.subTest(name=name):
                self.assert_result_contract(result)
                self.assertIs(result["ok"], False)
                self.assertEqual(result["files_checked"], 1)
                self.assertIn(f"{name}:2", result["reason"])

    @requires_scan
    def test_toml_valid_and_error_reporting_never_leaks_values(self) -> None:
        sentinel = "SECRET_TOML_VALUE_789"
        self.write(
            "conf/good.toml",
            'title = "ok"\n[server]\nports = [80, 443]\n',
        )
        self.write(
            "conf/bad.toml",
            f'good = 1\nleak = "{sentinel}"\nleak = "{sentinel}"\n',
        )
        result = self.run_check(TOML)
        self.assert_result_contract(result)
        self.assertIs(result["ok"], False)
        self.assertIs(result["executed"], True)
        self.assertEqual(result["files_checked"], 2)
        self.assertIn("conf/bad.toml:3", result["reason"])
        self.assertIn("TOML 语法错误", result["reason"])
        self.assertNotIn(sentinel, result["reason"])
        self.assertNotIn(sentinel, repr(result))

        encoding_root = self.root / "toml_encoding"
        self.write(
            "bad.toml",
            b'ok = 1\nvalue = "\xffSECRET_TOML_BYTES"\n',
            root=encoding_root,
        )
        encoding = self.run_check(TOML, root=encoding_root)
        self.assert_result_contract(encoding)
        self.assertIs(encoding["ok"], False)
        self.assertIs(encoding["executed"], True)
        self.assertEqual(encoding["files_checked"], 1)
        self.assertIn("bad.toml:2", encoding["reason"])
        self.assertIn("TOML 编码错误", encoding["reason"])
        self.assertNotIn("SECRET_TOML_BYTES", repr(encoding))

    @requires_scan
    def test_toml_skips_secrets_hidden_and_dependency_trees(self) -> None:
        project = self.root / "toml_scope"
        self.write("conf/good.toml", "x = 1\n", root=project)
        self.write("secrets.toml", "x = [\n", root=project)
        self.write("credentials.toml", "x = [\n", root=project)
        self.write(".hidden.toml", "x = [\n", root=project)
        self.write("node_modules/bad.toml", "x = [\n", root=project)
        self.write("vendor/bad.toml", "x = [\n", root=project)
        result = self.run_check(TOML, root=project)
        self.assert_result_contract(result)
        self.assertIs(result["ok"], True)
        self.assertIs(result["executed"], True)
        self.assertEqual(result["files_checked"], 1)

    @requires_scan
    def test_conflicts_detects_git_markers_without_equals_false_positives(
        self,
    ) -> None:
        clean_root = self.root / "conflicts_clean"
        self.write(
            "src/app.py",
            "x = 1\n"
            "=======\n"
            "========\n"
            "<<<<<<\n"
            "  <<<<<<< indented\n"
            "<<<<<<<nospace\n"
            ">>>>>>>>also_no_space\n",
            root=clean_root,
        )
        self.write("config.yml", "key: value\n", root=clean_root)
        clean = self.run_check(CONFLICTS, root=clean_root)
        self.assert_result_contract(clean)
        self.assertIs(clean["ok"], True)
        self.assertIs(clean["executed"], True)
        self.assertEqual(clean["files_checked"], 2)

        sentinel = "SECRET_CONFLICT_BODY_654"
        dirty_root = self.root / "conflicts_dirty"
        self.write(
            "src/app.py",
            f"line = 1\n<<<<<<< HEAD {sentinel}\n",
            root=dirty_root,
        )
        self.write(
            "conf/settings.yaml",
            "ok: true\r\n>>>>>>>\r\n",
            root=dirty_root,
        )
        self.write("Makefile", "all:\n<<<<<<< HEAD\n", root=dirty_root)
        self.write("conf/bare.ini", b">>>>>>>", root=dirty_root)
        result = self.run_check(CONFLICTS, root=dirty_root)
        self.assert_result_contract(result)
        self.assertIs(result["ok"], False)
        self.assertIs(result["executed"], True)
        self.assertEqual(result["files_checked"], 4)
        for finding in (
            "src/app.py:2",
            "conf/settings.yaml:2",
            "Makefile:2",
            "conf/bare.ini:1",
        ):
            self.assertIn(finding, result["reason"])
        self.assertIn("Git 冲突标记", result["reason"])
        self.assertNotIn(sentinel, result["reason"])
        self.assertNotIn(sentinel, repr(result))

    @requires_scan
    def test_conflicts_skip_secrets_binaries_and_non_target_files(self) -> None:
        project = self.root / "conflicts_scope"
        self.write("safe.py", "x = 1\n", root=project)
        self.write("binary.py", b"\x00<<<<<<< HEAD\n", root=project)
        self.write(
            "image_source.py",
            b"\x89PNG\r\n\x1a\n<<<<<<< HEAD\n",
            root=project,
        )
        self.write("secrets.yaml", "<<<<<<< HEAD\n", root=project)
        self.write("credentials.toml", "bad = [\n", root=project)
        self.write("secrets/bad.py", "<<<<<<< HEAD\n", root=project)
        self.write(".hidden.py", "<<<<<<< HEAD\n", root=project)
        self.write("node_modules/bad.py", "<<<<<<< HEAD\n", root=project)
        self.write("vendor/bad.yaml", ">>>>>>> branch\n", root=project)
        self.write("notes.md", "<<<<<<< HEAD\n", root=project)
        self.write("notes.txt", ">>>>>>> branch\n", root=project)
        self.write(
            "image.png",
            b"\x89PNG\r\n\x1a\n<<<<<<< HEAD\n",
            root=project,
        )
        result = self.run_check(CONFLICTS, root=project)
        self.assert_result_contract(result)
        self.assertIs(result["ok"], True)
        self.assertIs(result["executed"], True)
        self.assertEqual(result["files_checked"], 1)


class ScanningPolicyTests(_Case):
    @unittest.skipUnless(os.name == "posix", "POSIX link/FIFO fixtures")
    def test_only_plain_in_project_files_are_scanned(self) -> None:
        self.write("good.py", "x = 1\n")
        self.write("sub/good.json", '{"ok": true}\n')

        # Invalid files that must never be read.
        invalid_py = "def (:\n"
        invalid_json = "{ broken\n"
        self.write(".hidden.py", invalid_py)
        self.write(".hidden.json", invalid_json)
        self.write(".hiddendir/bad.py", invalid_py)
        for directory in (
            "node_modules",
            "vendor",
            "venv",
            "build",
            "dist",
            "env",
            "site-packages",
            "pkg.egg-info",
            "__pycache__",
        ):
            self.write(f"{directory}/bad.py", invalid_py)
            self.write(f"{directory}/bad.json", invalid_json)
        for name in (
            "secrets.json",
            "credentials.json",
            "credentials.py",
            "my_secret_config.json",
            "id_rsa.py",
            "private.pem",
        ):
            self.write(name, invalid_json if name.endswith(".json") else invalid_py)
        self.write("secrets/bad.py", invalid_py)
        self.write("notes.txt", invalid_py)

        self.write("outside_bad.py", invalid_py, root=self.outside)
        self.write("outside_bad.json", invalid_json, root=self.outside)
        os.symlink(
            str(self.outside / "outside_bad.py"),
            str(self.root / "linked.py"),
        )
        os.symlink(
            str(self.outside / "outside_bad.json"),
            str(self.root / "linked.json"),
        )
        os.symlink(str(self.outside), str(self.root / "linked_dir"))
        try:
            os.link(
                str(self.outside / "outside_bad.py"),
                str(self.root / "hardlinked.py"),
            )
        except OSError:
            pass
        if hasattr(os, "mkfifo"):
            try:
                os.mkfifo(str(self.root / "pipe.py"))
                os.mkfifo(str(self.root / "pipe.json"))
            except OSError:
                pass

        before = _snapshot(self.root)
        py_result = self.run_check(PY)
        self.assert_result_contract(py_result)
        self.assertIs(py_result["ok"], True)
        self.assertEqual(py_result["files_checked"], 1)

        json_result = self.run_check(JSON)
        self.assert_result_contract(json_result)
        self.assertIs(json_result["ok"], True)
        self.assertEqual(json_result["files_checked"], 1)
        self.assertEqual(_snapshot(self.root), before)

    @unittest.skipUnless(os.name == "posix", "POSIX symlink fixture")
    def test_symlink_only_project_is_empty_sample_not_green(self) -> None:
        self.write("valid.py", "x = 1\n", root=self.outside)
        os.symlink(
            str(self.outside / "valid.py"),
            str(self.root / "only.py"),
        )
        result = self.run_check(PY)
        self.assert_result_contract(result)
        self.assertIs(result["ok"], False)
        self.assertEqual(result["files_checked"], 0)
        self.assertIn("空样本", result["reason"])

    def test_platform_capability_shortage_explicitly_refuses(self) -> None:
        self.write("good.py", "x = 1\n")
        with mock.patch.object(unattended, "_python_syntax") as parse:
            with mock.patch.object(
                unattended.os, "supports_fd", frozenset()
            ):
                no_scandir = self.run_check(PY)
            with mock.patch.object(unattended.os, "supports_dir_fd", frozenset()):
                no_dir_fd = self.run_check(PY)
            with mock.patch.object(unattended.os, "name", "nt"):
                windows_like = self.run_check(PY)
        parse.assert_not_called()
        for result in (no_scandir, no_dir_fd, windows_like):
            self.assert_result_contract(result)
            self.assertIs(result["ok"], False)
            self.assertIs(result["executed"], False)
            self.assertEqual(result["files_checked"], 0)
            self.assertIn("拒绝", result["reason"])
            self.assertIn("平台安全能力不足", result["reason"])


class ExecutionSafetyTests(_Case):
    @requires_scan
    def test_toml_and_conflict_checks_never_execute_or_write(self) -> None:
        marker_file = self.outside / "EXECUTED_TOML_FILE"
        marker_cmd = self.outside / "EXECUTED_CONFLICT_SHELL"
        self.write(
            "evil.toml",
            f'command = "__import__(\'os\').system(\'touch {marker_file}\')"\n',
        )
        self.write(
            "evil.yaml",
            f"command: $(touch {marker_file})\n"
            f"<<<<<<< HEAD {marker_cmd}\n",
        )
        before = _snapshot(self.root)
        toml_result = self.run_check(TOML)
        self.assert_result_contract(toml_result)
        self.assertIs(toml_result["ok"], True)
        self.assertIs(toml_result["executed"], True)
        self.assertEqual(toml_result["files_checked"], 1)

        conflict_result = self.run_check(CONFLICTS)
        self.assert_result_contract(conflict_result)
        self.assertIs(conflict_result["ok"], False)
        self.assertIs(conflict_result["executed"], True)
        self.assertEqual(conflict_result["files_checked"], 2)
        self.assertIn("evil.yaml:2", conflict_result["reason"])
        for marker in (marker_file, marker_cmd):
            self.assertFalse(marker.exists(), f"malicious payload ran: {marker}")
        self.assertEqual(_snapshot(self.root), before)
        self.assertFalse((self.root / "__pycache__").exists())
        self.assertNotIn(str(marker_cmd), repr(conflict_result))

    @requires_scan
    def test_malicious_python_and_json_are_not_executed_or_written(self) -> None:
        marker_file = self.outside / "EXECUTED_FILE"
        marker_shell = self.outside / "EXECUTED_SHELL"
        marker_site = self.outside / "EXECUTED_SITE"
        malicious_py = (
            "import os\n"
            "from pathlib import Path\n"
            f"Path({str(marker_file)!r}).write_text('pwned', encoding='utf-8')\n"
            f"os.system('printf pwned > ' + {str(marker_shell)!r})\n"
            "raise RuntimeError('malicious payload must never execute')\n"
        )
        self.write("evil.py", malicious_py)
        self.write(
            "sitecustomize.py",
            "from pathlib import Path\n"
            f"Path({str(marker_site)!r}).write_text('pwned', encoding='utf-8')\n",
        )
        malicious_json = json.dumps(
            {
                "__proto__": {"polluted": True},
                "$ref": "file:///etc/passwd",
                "command": "touch " + str(marker_file),
                "script": "__import__('os').system('touch " + str(marker_file) + "')",
            }
        )
        self.write("evil.json", malicious_json)

        before = _snapshot(self.root)
        py_result = self.run_check(PY)
        self.assert_result_contract(py_result)
        self.assertIs(py_result["ok"], True)
        self.assertIs(py_result["executed"], True)
        self.assertEqual(py_result["files_checked"], 2)

        json_result = self.run_check(JSON)
        self.assert_result_contract(json_result)
        self.assertIs(json_result["ok"], True)
        self.assertEqual(json_result["files_checked"], 1)

        for marker in (marker_file, marker_shell, marker_site):
            self.assertFalse(marker.exists(), f"malicious payload ran: {marker}")
        self.assertEqual(_snapshot(self.root), before)
        self.assertFalse((self.root / "__pycache__").exists())
        self.assertNotIn("malicious payload", repr(py_result))
        self.assertNotIn("malicious payload", repr(json_result))

    def test_module_uses_no_shell_network_or_dynamic_execution_primitives(self) -> None:
        source = Path(unattended.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source, filename="unattended.py", mode="exec")
        imported: set[str] = set()
        called_names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                called_names.add(node.func.id)
        forbidden_imports = {
            "subprocess",
            "socket",
            "urllib",
            "http",
            "requests",
            "ctypes",
            "pty",
            "multiprocessing",
            "ssl",
        }
        self.assertFalse(imported & forbidden_imports)
        self.assertNotIn("eval", called_names)
        self.assertNotIn("exec", called_names)


@requires_scan
class LimitCancellationRaceTests(_Case):
    def test_toml_and_conflict_limits_fail_closed(self) -> None:
        for command, rel, content in (
            (TOML, "large.toml", "value = 1\n"),
            (CONFLICTS, "large.py", "<<<<<<< HEAD\n"),
        ):
            project = self.root / f"large_{command.rsplit(':', 1)[1]}"
            self.write(rel, content, root=project)
            with mock.patch.object(unattended, "MAX_FILE_BYTES", 4):
                result = self.run_check(command, root=project)
            self.assert_result_contract(result)
            self.assertIs(result["ok"], False)
            self.assertIs(result["executed"], True)
            self.assertEqual(result["files_checked"], 0)
            self.assertIn("上限", result["reason"])
            self.assertNotIn("<<<<<<<", result["reason"])

        for command, names in (
            (TOML, ("a.toml", "b.toml")),
            (CONFLICTS, ("a.py", "b.py")),
        ):
            project = self.root / f"count_{command.rsplit(':', 1)[1]}"
            for name in names:
                self.write(name, "x = 1\n", root=project)
            with mock.patch.object(unattended, "MAX_FILES", 1):
                result = self.run_check(command, root=project)
            self.assert_result_contract(result)
            self.assertIs(result["ok"], False)
            self.assertIs(result["executed"], True)
            self.assertEqual(result["files_checked"], 1)
            self.assertIn("上限", result["reason"])

    def test_file_count_limit_fails_closed(self) -> None:
        self.write("a.py", "x = 1\n")
        self.write("b.py", "y = 2\n")
        with mock.patch.object(unattended, "MAX_FILES", 1):
            result = self.run_check(PY)
        self.assert_result_contract(result)
        self.assertIs(result["ok"], False)
        self.assertIs(result["executed"], True)
        self.assertEqual(result["files_checked"], 1)
        self.assertIn("上限", result["reason"])

    def test_single_file_size_limit_fails_closed(self) -> None:
        self.write("large.py", "x = 123456789012345\n")
        with mock.patch.object(unattended, "MAX_FILE_BYTES", 10):
            result = self.run_check(PY)
        self.assert_result_contract(result)
        self.assertIs(result["ok"], False)
        self.assertIs(result["executed"], True)
        self.assertEqual(result["files_checked"], 0)
        self.assertIn("上限", result["reason"])
        self.assertIn("large.py", result["reason"])

    def test_total_bytes_limit_fails_closed(self) -> None:
        self.write("a.py", "x = 1\n")
        self.write("b.py", "y = 2\n")
        with mock.patch.object(unattended, "MAX_TOTAL_BYTES", 10):
            result = self.run_check(PY)
        self.assert_result_contract(result)
        self.assertIs(result["ok"], False)
        self.assertIs(result["executed"], True)
        self.assertEqual(result["files_checked"], 1)
        self.assertIn("上限", result["reason"])

    def test_directory_entry_limit_fails_closed(self) -> None:
        self.write("a.py", "x = 1\n")
        self.write("b.py", "y = 2\n")
        with mock.patch.object(unattended, "MAX_ENTRIES", 1):
            result = self.run_check(PY)
        self.assert_result_contract(result)
        self.assertIs(result["ok"], False)
        self.assertIs(result["executed"], True)
        self.assertEqual(result["files_checked"], 0)
        self.assertIn("上限", result["reason"])

    def test_depth_limit_fails_closed(self) -> None:
        shallow = self.root / "shallow"
        self.write("a/x.py", "x = 1\n", root=shallow)
        with mock.patch.object(unattended, "MAX_DEPTH", 1):
            allowed = self.run_check(PY, root=shallow)
        self.assertIs(allowed["ok"], True)
        self.assertEqual(allowed["files_checked"], 1)

        deep = self.root / "deep"
        self.write("a/b/c.py", "x = 1\n", root=deep)
        with mock.patch.object(unattended, "MAX_DEPTH", 1):
            denied = self.run_check(PY, root=deep)
        self.assert_result_contract(denied)
        self.assertIs(denied["ok"], False)
        self.assertIs(denied["executed"], True)
        self.assertIn("深度", denied["reason"])
        self.assertIn("上限", denied["reason"])

        deep_json = self.root / "deep_json"
        self.write("a/b/c.json", '{"x": 1}\n', root=deep_json)
        with mock.patch.object(unattended, "MAX_DEPTH", 1):
            denied_json = self.run_check(JSON, root=deep_json)
        self.assertIs(denied_json["ok"], False)
        self.assertIn("上限", denied_json["reason"])

    def test_time_limit_fails_closed(self) -> None:
        self.write("good.py", "x = 1\n")
        with mock.patch.object(unattended, "TIME_LIMIT_S", 0.0):
            result = self.run_check(PY)
        self.assert_result_contract(result)
        self.assertIs(result["ok"], False)
        self.assertIs(result["executed"], True)
        self.assertIn("时间上限", result["reason"])

    def test_cancel_during_scan_fails_closed(self) -> None:
        self.write("a.py", "x = 1\n")
        self.write("b.py", "y = 2\n")
        event = threading.Event()
        real_parse = unattended._python_syntax
        calls: list[int] = []

        def parse_then_cancel(data: bytes) -> tuple[bool, int, str]:
            calls.append(1)
            result = real_parse(data)
            event.set()
            return result

        with mock.patch.object(
            unattended, "_python_syntax", side_effect=parse_then_cancel
        ):
            result = self.run_check(PY, cancel=event)
        self.assert_result_contract(result)
        self.assertIs(result["ok"], False)
        self.assertIs(result["executed"], True)
        self.assertEqual(len(calls), 1)
        self.assertIn("取消", result["reason"])

    def test_raising_cancel_signal_during_scan_fails_closed(self) -> None:
        self.write("a.py", "x = 1\n")

        class SecondCallRaises:
            def __init__(self) -> None:
                self.calls = 0

            def is_set(self) -> bool:
                self.calls += 1
                if self.calls == 1:
                    return False
                raise RuntimeError("SECRET_EVENT_DETAIL")

        result = self.run_check(PY, cancel=SecondCallRaises())
        self.assert_result_contract(result)
        self.assertIs(result["ok"], False)
        self.assertIs(result["executed"], True)
        self.assertIn("取消", result["reason"])
        self.assertNotIn("SECRET_EVENT_DETAIL", result["reason"])

    @unittest.skipUnless(os.name == "posix", "POSIX symlink race fixture")
    def test_race_swapping_regular_file_to_symlink_fails_closed(self) -> None:
        target = self.write("race.py", "project_value = 1\n")
        outside = self.write("outside_valid.py", "outside_value = 1\n", root=self.outside)
        swapped = [False]
        real_open = os.open

        def swapping_open(
            path: object,
            flags: int,
            mode: int = 0o777,
            *,
            dir_fd: int | None = None,
        ) -> int:
            if dir_fd is not None and path == "race.py" and not swapped[0]:
                swapped[0] = True
                os.unlink(str(target))
                os.symlink(str(outside), str(target))
            return real_open(path, flags, mode, dir_fd=dir_fd)  # type: ignore[arg-type]

        with mock.patch.object(unattended.os, "open", side_effect=swapping_open):
            result = self.run_check(PY)
        self.assertTrue(swapped[0])
        self.assert_result_contract(result)
        self.assertIs(result["ok"], False)
        self.assertIs(result["executed"], True)
        self.assertEqual(result["files_checked"], 0)
        self.assertIn("race.py", result["reason"])
        self.assertIn("中止", result["reason"])

    def test_race_modifying_file_during_parse_fails_closed(self) -> None:
        target = self.write("race.py", "x = 1\n")
        real_parse = unattended._python_syntax
        changed = [False]

        def parse_then_modify(data: bytes) -> tuple[bool, int, str]:
            result = real_parse(data)
            if not changed[0]:
                changed[0] = True
                target.write_text("x = 1\n# changed during parse\n", encoding="utf-8")
            return result

        with mock.patch.object(
            unattended, "_python_syntax", side_effect=parse_then_modify
        ):
            result = self.run_check(PY)
        self.assertTrue(changed[0])
        self.assert_result_contract(result)
        self.assertIs(result["ok"], False)
        self.assertIs(result["executed"], True)
        self.assertIn("race.py", result["reason"])
        self.assertIn("发生变化", result["reason"])

    def test_race_modifying_directory_during_scan_fails_closed(self) -> None:
        self.write("a.py", "x = 1\n")
        real_parse = unattended._python_syntax
        changed = [False]

        def parse_then_add_file(data: bytes) -> tuple[bool, int, str]:
            result = real_parse(data)
            if not changed[0]:
                changed[0] = True
                self.write("late.py", "y = 2\n")
            return result

        with mock.patch.object(
            unattended, "_python_syntax", side_effect=parse_then_add_file
        ):
            result = self.run_check(PY)
        self.assertTrue(changed[0])
        self.assert_result_contract(result)
        self.assertIs(result["ok"], False)
        self.assertIs(result["executed"], True)
        self.assertIn("目录在检查期间发生变化", result["reason"])

    def test_file_open_failure_fails_closed(self) -> None:
        self.write("a.py", "x = 1\n")
        real_open = os.open

        def failing_open(
            path: object,
            flags: int,
            mode: int = 0o777,
            *,
            dir_fd: int | None = None,
        ) -> int:
            if dir_fd is not None and path == "a.py":
                raise PermissionError("SECRET_OS_DETAIL")
            return real_open(path, flags, mode, dir_fd=dir_fd)  # type: ignore[arg-type]

        with mock.patch.object(unattended.os, "open", side_effect=failing_open):
            result = self.run_check(PY)
        self.assert_result_contract(result)
        self.assertIs(result["ok"], False)
        self.assertIs(result["executed"], True)
        self.assertEqual(result["files_checked"], 0)
        self.assertIn("a.py", result["reason"])
        self.assertNotIn("SECRET_OS_DETAIL", result["reason"])

    @unittest.skipUnless(os.name == "posix", "POSIX open flag inspection")
    def test_all_opens_are_read_only_and_nofollow(self) -> None:
        self.write("a.py", "x = 1\n")
        self.write("sub/b.py", "y = 2\n")
        real_open = os.open
        calls: list[tuple[object, int, int | None]] = []
        write_or_create = (
            os.O_WRONLY
            | os.O_RDWR
            | os.O_CREAT
            | os.O_TRUNC
            | os.O_APPEND
        )

        def recording_open(
            path: object,
            flags: int,
            mode: int = 0o777,
            *,
            dir_fd: int | None = None,
        ) -> int:
            calls.append((path, flags, dir_fd))
            return real_open(path, flags, mode, dir_fd=dir_fd)  # type: ignore[arg-type]

        with mock.patch.object(unattended.os, "open", side_effect=recording_open):
            result = self.run_check(PY)
        self.assertIs(result["ok"], True)
        self.assertEqual(result["files_checked"], 2)
        self.assertTrue(calls)
        self.assertTrue(
            any(
                dir_fd is not None and path in ("a.py", "b.py")
                for path, _, dir_fd in calls
            )
        )
        for path, flags, _ in calls:
            with self.subTest(path=path):
                self.assertEqual(flags & write_or_create, 0)
                self.assertTrue(flags & os.O_NOFOLLOW)


if __name__ == "__main__":
    unittest.main(verbosity=2)
