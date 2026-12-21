#!/usr/bin/env python3
"""Build or verify the strict-allowlist codebuddy-baton source release.

Only files selected by the explicit allowlists below are shipped. Local
runtime state, workspaces, evidence, tests, VCS metadata, caches, local
example overrides and arbitrary root files are never collected. Archive
metadata is normalized so rebuilding the same tree is byte-reproducible on
the same platform.

Requires Python 3.11+ (standard library only).

CLI examples::

    python scripts/package_release.py --list
    python scripts/package_release.py --check-tag v0.2.0-beta.5
    python scripts/package_release.py --output-dir dist
    python scripts/package_release.py --verify dist
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import os
import re
import stat
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Sequence

PROJECT_NAME = "codebuddy-baton"
PACKAGE_DIR = "cb_baton"
BIN_DIR = "bin"
DOCS_DIR = "docs"
EXAMPLES_DIR = "examples"
SCRIPTS_DIR = "scripts"
CHECKSUM_FILE = "SHA256SUMS.txt"

# Top-level files are an exact allowlist. Nothing else at the project root is
# shipped (no REPORT.md, evidence/, tests/, .github/, .gitignore, .env, ...).
TOP_LEVEL_FILES = (
    "README.md",
    "README_EN.md",
    "LICENSE",
    "CHANGELOG.md",
    "SECURITY.md",
    "pyproject.toml",
    "install.sh",
    "install.ps1",
    "uninstall.sh",
    "uninstall.ps1",
)
SCRIPT_FILES = (
    "scripts/install.py",
    "scripts/package_release.py",
)
REQUIRED_FILES = TOP_LEVEL_FILES + SCRIPT_FILES + (f"{PACKAGE_DIR}/__init__.py",)
REQUIRED_DIRS = (PACKAGE_DIR, BIN_DIR, DOCS_DIR, EXAMPLES_DIR)

DOC_SUFFIXES = frozenset(
    {".md", ".txt", ".rst", ".json", ".toml", ".yaml", ".yml", ".svg", ".png", ".jpg", ".jpeg"}
)
EXAMPLE_SUFFIXES = frozenset({".toml", ".json", ".md", ".txt", ".yaml", ".yml"})
OPAQUE_BINARY_SUFFIXES = frozenset({".png", ".jpg", ".jpeg"})
CACHE_SUFFIXES = frozenset({".pyc", ".pyo", ".log", ".tmp", ".bak", ".swp", ".swo"})
SENSITIVE_SUFFIXES = frozenset({".pem", ".key", ".p12", ".pfx", ".jks", ".keystore"})
EXCLUDED_DIR_NAMES = frozenset({"__pycache__"})
EXCLUDED_FILE_NAMES = frozenset({".ds_store", "thumbs.db", "desktop.ini"})
WINDOWS_RESERVED_NAMES = frozenset(
    {"con", "prn", "aux", "nul"} | {f"com{index}" for index in range(1, 10)} | {f"lpt{index}" for index in range(1, 10)}
)
WINDOWS_INVALID_CHARS = frozenset('<>:"|?*')
EXECUTABLE_FILES = frozenset({"install.sh", "uninstall.sh"})
BLOCKED_OUTPUT_DIRS = frozenset(
    {".runtime", "workspaces", ".git", ".github", PACKAGE_DIR, BIN_DIR, DOCS_DIR, EXAMPLES_DIR, SCRIPTS_DIR, "tests"}
)

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_TOTAL_BYTES = 32 * 1024 * 1024
FIXED_ZIP_TIME = (1980, 1, 1, 0, 0, 0)
VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z]+(?:\.[0-9A-Za-z]+)*)?$")
CHECKSUM_LINE_RE = re.compile(r"^([0-9a-f]{64})  (.+)$")


class ReleaseError(RuntimeError):
    """Release inputs, archives or verification failed."""


class MissingFileError(ReleaseError):
    """Required allowlisted files or directories are absent."""


@dataclass(frozen=True)
class LeakFinding:
    """A sensitive-content finding that deliberately excludes matched text."""

    path: str
    line: int
    kind: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.kind}"


class LeakDetectedError(ReleaseError):
    """Raised before any artifact is written when sensitive content is found."""

    def __init__(self, findings: Sequence[LeakFinding]):
        self.findings = tuple(findings)
        shown = "; ".join(str(item) for item in self.findings[:20])
        more = f" (+{len(self.findings) - 20} more)" if len(self.findings) > 20 else ""
        super().__init__(f"refusing to package sensitive or local-only content: {shown}{more}")


@dataclass(frozen=True)
class _Entry:
    relpath: str
    mode: int


@dataclass(frozen=True)
class ReleaseArtifacts:
    version: str
    prefix: str
    tar_path: Path
    zip_path: Path
    checksums_path: Path
    files: tuple[str, ...]


# ---------------------------------------------------------------------------
# Version and tag helpers
# ---------------------------------------------------------------------------


def validate_version(version: str) -> str:
    if not isinstance(version, str) or VERSION_RE.fullmatch(version) is None:
        raise ReleaseError(f"unsupported project version: {version!r}")
    return version


def read_project_version(root: Path | str) -> str:
    path = Path(root) / "pyproject.toml"
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise MissingFileError("missing required file: pyproject.toml") from exc
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ReleaseError(f"cannot read pyproject.toml: {exc}") from exc
    project = data.get("project")
    version = project.get("version") if isinstance(project, dict) else None
    if not isinstance(version, str):
        raise ReleaseError("pyproject.toml is missing [project].version")
    return validate_version(version)


def expected_tag(version: str) -> str:
    return f"v{validate_version(version)}"


def verify_tag(tag: str, version: str) -> str:
    """Return the tag name when it is exactly ``v<version>``."""

    if not isinstance(tag, str) or not tag:
        raise ReleaseError("tag must be a non-empty string")
    name = tag[len("refs/tags/") :] if tag.startswith("refs/tags/") else tag
    wanted = expected_tag(version)
    if name != wanted:
        raise ReleaseError(f"tag mismatch: got {name!r}, expected {wanted!r} for version {version!r}")
    return name


# ---------------------------------------------------------------------------
# Allowlisted input collection
# ---------------------------------------------------------------------------


def _mode_for(relpath: str) -> int:
    if relpath in EXECUTABLE_FILES or relpath.startswith(f"{BIN_DIR}/"):
        return 0o755
    return 0o644


def validate_release_relpath(relpath: str) -> str:
    """Reject release-relative paths that would be unsafe or unusable on Windows.

    Paths are POSIX relative paths. Absolute paths, backslashes, empty/dot
    segments, control characters, characters Windows forbids in file names,
    segments ending in a dot or space, and reserved device names (including
    names such as ``CON.txt``) are rejected. The input is returned unchanged.
    """

    if not isinstance(relpath, str) or not relpath:
        raise ReleaseError("release path must be a non-empty string")
    if relpath.startswith("/") or "\\" in relpath:
        raise ReleaseError(f"unsafe release path: {relpath!r}")
    for part in relpath.split("/"):
        if part in ("", ".", ".."):
            raise ReleaseError(f"unsafe release path: {relpath!r}")
        if any(ord(char) < 32 or ord(char) == 127 or char in WINDOWS_INVALID_CHARS for char in part):
            raise ReleaseError(f"release path is not valid on Windows: {relpath!r}")
        if part.endswith((" ", ".")):
            raise ReleaseError(f"release path segment ends with a dot or space: {relpath!r}")
        if part.split(".", 1)[0].lower() in WINDOWS_RESERVED_NAMES:
            raise ReleaseError(f"release path uses a Windows reserved name: {relpath!r}")
    return relpath


def _is_cache_or_sensitive_name(name: str) -> bool:
    lowered = name.lower()
    if lowered.startswith(".env"):
        return True
    return Path(lowered).suffix in (CACHE_SUFFIXES | SENSITIVE_SUFFIXES)


def _walk_error(error: OSError) -> None:
    raise ReleaseError(f"cannot walk release directory: {error}") from error


def _is_link_like(path: Path) -> bool:
    if path.is_symlink():
        return True
    checker = getattr(path, "is_junction", None)
    if callable(checker):
        try:
            return bool(checker())
        except OSError:
            return True
    return False


def _has_redirect(path: Path) -> bool:
    """Detect symlinks and Windows junction/reparse redirections."""

    if _is_link_like(path):
        return True
    try:
        real = os.path.realpath(path)
    except OSError:
        return True
    return os.path.normcase(real) != os.path.normcase(os.fspath(path))


def _walk_regular_files(base: Path, *, exclude_local: bool) -> Iterator[tuple[str, Path]]:
    """Yield non-symlink, non-hidden regular files below *base* in POSIX form."""

    for dirpath, dirnames, filenames in os.walk(os.fspath(base), topdown=True, onerror=_walk_error, followlinks=False):
        current = Path(dirpath)
        kept: list[str] = []
        for dirname in sorted(dirnames):
            if dirname.startswith(".") or dirname.lower() in EXCLUDED_DIR_NAMES:
                continue
            if exclude_local and "local" in dirname.lower():
                continue
            if _has_redirect(current / dirname):
                continue
            kept.append(dirname)
        dirnames[:] = kept
        for filename in sorted(filenames):
            if filename.startswith(".") or filename.lower() in EXCLUDED_FILE_NAMES:
                continue
            if exclude_local and "local" in filename.lower():
                continue
            path = current / filename
            if _has_redirect(path) or not path.is_file():
                continue
            yield path.relative_to(base).as_posix(), path


def collect_release_files(root: Path | str) -> list[str]:
    """Return the sorted POSIX relative paths selected by the allowlist.

    Raises MissingFileError when a required input is absent and ReleaseError
    for symlinked inputs, disallowed sizes, or directories with no allowed
    files. Files outside the allowlist are ignored silently because they are
    never candidates for the package.
    """

    root_path = Path(root).resolve()
    if not root_path.is_dir():
        raise ReleaseError(f"project root is not a directory: {root_path}")

    missing: list[str] = []
    for relpath in REQUIRED_FILES:
        path = root_path / relpath
        if _has_redirect(path):
            raise ReleaseError(f"refusing linked or redirected release input: {relpath}")
        if not path.is_file():
            missing.append(relpath)
    for relpath in REQUIRED_DIRS:
        path = root_path / relpath
        if _has_redirect(path):
            raise ReleaseError(f"refusing linked or redirected release input: {relpath}/")
        if not path.is_dir():
            missing.append(f"{relpath}/")
    if missing:
        raise MissingFileError("missing required release inputs: " + ", ".join(missing))

    selected: dict[str, _Entry] = {}
    total_bytes = 0

    def add(relpath: str) -> None:
        nonlocal total_bytes
        validate_release_relpath(relpath)
        path = root_path / relpath
        if _has_redirect(path):
            return
        try:
            info = path.stat()
        except OSError as exc:
            raise ReleaseError(f"cannot stat release file {relpath}: {exc}") from exc
        if not stat.S_ISREG(info.st_mode):
            return
        if info.st_size > MAX_FILE_BYTES:
            raise ReleaseError(f"file exceeds the {MAX_FILE_BYTES}-byte limit: {relpath}")
        total_bytes += info.st_size
        if total_bytes > MAX_TOTAL_BYTES:
            raise ReleaseError(f"release inputs exceed the {MAX_TOTAL_BYTES}-byte total limit")
        selected[relpath] = _Entry(relpath=relpath, mode=_mode_for(relpath))

    for relpath in REQUIRED_FILES:
        add(relpath)

    package_dir = root_path / PACKAGE_DIR
    for rel, _ in _walk_regular_files(package_dir, exclude_local=False):
        if Path(rel).suffix.lower() != ".py" or _is_cache_or_sensitive_name(rel.rsplit("/", 1)[-1]):
            continue
        add(f"{PACKAGE_DIR}/{rel}")

    bin_dir = root_path / BIN_DIR
    for rel, _ in _walk_regular_files(bin_dir, exclude_local=False):
        if _is_cache_or_sensitive_name(rel.rsplit("/", 1)[-1]):
            continue
        add(f"{BIN_DIR}/{rel}")

    docs_dir = root_path / DOCS_DIR
    for rel, _ in _walk_regular_files(docs_dir, exclude_local=False):
        if Path(rel).suffix.lower() not in DOC_SUFFIXES:
            continue
        add(f"{DOCS_DIR}/{rel}")

    examples_dir = root_path / EXAMPLES_DIR
    for rel, _ in _walk_regular_files(examples_dir, exclude_local=True):
        if Path(rel).suffix.lower() not in EXAMPLE_SUFFIXES:
            continue
        add(f"{EXAMPLES_DIR}/{rel}")

    for dirname in (PACKAGE_DIR, BIN_DIR, DOCS_DIR, EXAMPLES_DIR):
        prefix = f"{dirname}/"
        if not any(rel.startswith(prefix) for rel in selected):
            raise ReleaseError(f"release directory has no allowlisted files: {prefix}")

    return sorted(selected)


# ---------------------------------------------------------------------------
# Sensitive-content scan (runs before anything is written)
# ---------------------------------------------------------------------------

_POSIX_USER_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.-])/(?:Users|home)/([A-Za-z0-9._-]+)/")
_WINDOWS_USER_PATH_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])[A-Za-z]:[\\/]+Users[\\/]+([^\\/\s\"'<>|?*:]+)[\\/]"
)
_PRIVATE_KEY_RE = re.compile(r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY(?: BLOCK)?-----")
_TOKEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("github-token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("openai-key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("aws-access-key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
)
_IGNORED_USER_NAMES = frozenset(
    {
        "user",
        "users",
        "username",
        "yourname",
        "your-name",
        "your_name",
        "you",
        "your-user",
        "example",
        "someone",
        "shared",
        "public",
        "default",
    }
)


def _is_ignored_user_name(name: str) -> bool:
    cleaned = name.strip().rstrip(". ")
    if cleaned.lower() in _IGNORED_USER_NAMES:
        return True
    return any(char in cleaned for char in "%${}<>")


def _looks_like_placeholder_token(token: str) -> bool:
    lowered = token.lower()
    if any(marker in lowered for marker in ("example", "placeholder", "redacted", "dummy", "fake")):
        return True
    if "_" in token:
        body = token.split("_", 1)[1]
    elif token.startswith("sk-"):
        body = token[3:]
    elif token[:4] in ("AKIA", "ASIA"):
        body = token[4:]
    else:
        body = token
    body = body.replace("_", "").replace("-", "").lower()
    return len(set(body)) <= 2


def _home_patterns(home: Path) -> list[re.Pattern[str]]:
    variants: set[str] = set()
    for candidate in (str(home), home.as_posix()):
        stripped = candidate.rstrip("/\\")
        if len(stripped) >= 3:
            variants.add(stripped)
    return [re.compile(re.escape(variant) + r"[\\/]", re.IGNORECASE) for variant in sorted(variants)]


def scan_text_for_leaks(relpath: str, text: str, *, home: Path | None = None) -> list[LeakFinding]:
    """Scan text for local home paths, private key blocks and token shapes.

    Findings never contain the matched text. ``home`` can be injected by
    tests so no real user directory needs to appear in test fixtures.
    """

    home_path = Path.home() if home is None else Path(home)
    home_patterns = _home_patterns(home_path)
    findings: list[LeakFinding] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        kinds: list[str] = []
        if any(pattern.search(line) for pattern in home_patterns):
            kinds.append("home-dir")
        for match in _POSIX_USER_PATH_RE.finditer(line):
            if not _is_ignored_user_name(match.group(1)):
                kinds.append("posix-user-path")
                break
        for match in _WINDOWS_USER_PATH_RE.finditer(line):
            if not _is_ignored_user_name(match.group(1)):
                kinds.append("windows-user-path")
                break
        if _PRIVATE_KEY_RE.search(line):
            kinds.append("private-key")
        for kind, pattern in _TOKEN_PATTERNS:
            if any(not _looks_like_placeholder_token(match.group(0)) for match in pattern.finditer(line)):
                kinds.append(kind)
        for kind in dict.fromkeys(kinds):
            findings.append(LeakFinding(path=relpath, line=lineno, kind=kind))
    return findings


def scan_for_leaks(root: Path | str, relpaths: Sequence[str], *, home: Path | None = None) -> list[LeakFinding]:
    root_path = Path(root)
    findings: list[LeakFinding] = []
    for relpath in relpaths:
        path = root_path / relpath
        if _has_redirect(path) or not path.is_file():
            raise ReleaseError(f"cannot scan missing or non-regular release file: {relpath}")
        try:
            size = path.stat().st_size
        except OSError as exc:
            raise ReleaseError(f"cannot stat release file {relpath}: {exc}") from exc
        if size > MAX_FILE_BYTES:
            raise ReleaseError(f"file exceeds the {MAX_FILE_BYTES}-byte limit: {relpath}")
        if Path(relpath).suffix.lower() in OPAQUE_BINARY_SUFFIXES:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise ReleaseError(f"release text file is not valid UTF-8: {relpath}") from exc
        except OSError as exc:
            raise ReleaseError(f"cannot read release file {relpath}: {exc}") from exc
        findings.extend(scan_text_for_leaks(relpath, text, home=home))
    return findings


# ---------------------------------------------------------------------------
# Deterministic archive writers
# ---------------------------------------------------------------------------


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _build_tar_gz(root: Path, prefix: str, entries: Sequence[_Entry]) -> bytes:
    raw = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=raw, compresslevel=9, mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
            for entry in entries:
                data = (root / entry.relpath).read_bytes()
                info = tarfile.TarInfo(f"{prefix}/{entry.relpath}")
                info.type = tarfile.REGTYPE
                info.size = len(data)
                info.mode = entry.mode
                info.mtime = 0
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                tar.addfile(info, io.BytesIO(data))
    return raw.getvalue()


def _build_zip(root: Path, prefix: str, entries: Sequence[_Entry]) -> bytes:
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, mode="w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for entry in entries:
            data = (root / entry.relpath).read_bytes()
            info = zipfile.ZipInfo(f"{prefix}/{entry.relpath}", date_time=FIXED_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = (stat.S_IFREG | entry.mode) << 16
            archive.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    return raw.getvalue()


def _atomic_write(path: Path, data: bytes) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=os.fspath(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(tmp_path, 0o644)
        except OSError:
            pass
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink()
        except FileNotFoundError:
            pass
        raise


# ---------------------------------------------------------------------------
# Archive verification
# ---------------------------------------------------------------------------


def _archive_relpath(name: str, prefix: str) -> str:
    if not isinstance(name, str) or not name.startswith(f"{prefix}/"):
        raise ReleaseError(f"archive entry is outside the release prefix: {name!r}")
    relpath = name[len(prefix) + 1 :]
    return validate_release_relpath(relpath)


def _inspect_tar(path: Path, prefix: str) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    try:
        with tarfile.open(path, mode="r:gz") as archive:
            for member in archive.getmembers():
                if not member.isreg():
                    raise ReleaseError(f"archive contains a non-regular entry: {member.name!r}")
                _archive_relpath(member.name, prefix)
                if member.name in seen:
                    raise ReleaseError(f"duplicate archive entry: {member.name!r}")
                if member.mode & 0o7000:
                    raise ReleaseError(f"archive entry has unsafe permission bits: {member.name!r}")
                seen.add(member.name)
                names.append(member.name)
    except ReleaseError:
        raise
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise ReleaseError(f"cannot read {path.name}: {exc}") from exc
    return names


def _inspect_zip(path: Path, prefix: str) -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    try:
        with zipfile.ZipFile(path, mode="r") as archive:
            bad = archive.testzip()
            if bad is not None:
                raise ReleaseError(f"corrupt zip entry: {bad!r}")
            for info in archive.infolist():
                if info.is_dir():
                    raise ReleaseError(f"archive contains a directory entry: {info.filename!r}")
                file_type = (info.external_attr >> 16) & 0o170000
                if file_type not in (0, stat.S_IFREG):
                    raise ReleaseError(f"archive contains a non-regular entry: {info.filename!r}")
                _archive_relpath(info.filename, prefix)
                if info.filename in seen:
                    raise ReleaseError(f"duplicate archive entry: {info.filename!r}")
                seen.add(info.filename)
                names.append(info.filename)
    except ReleaseError:
        raise
    except (zipfile.BadZipFile, OSError, EOFError) as exc:
        raise ReleaseError(f"cannot read {path.name}: {exc}") from exc
    return names


def verify_release(
    output_dir: Path | str,
    version: str,
    *,
    expected_files: Sequence[str] | None = None,
) -> ReleaseArtifacts:
    """Verify checksums, archive safety and (optionally) the exact file set."""

    out_path = Path(output_dir).resolve()
    version = validate_version(version)
    prefix = f"{PROJECT_NAME}-{version}"
    tar_name = f"{prefix}.tar.gz"
    zip_name = f"{prefix}.zip"
    expected_artifacts = {tar_name, zip_name}
    checksums_path = out_path / CHECKSUM_FILE
    if checksums_path.is_symlink() or not checksums_path.is_file():
        raise ReleaseError(f"missing checksum manifest: {CHECKSUM_FILE}")
    try:
        manifest_text = checksums_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ReleaseError(f"cannot read {CHECKSUM_FILE}: {exc}") from exc
    manifest: dict[str, str] = {}
    for lineno, line in enumerate(manifest_text.splitlines(), start=1):
        if not line.strip():
            continue
        match = CHECKSUM_LINE_RE.fullmatch(line)
        if match is None:
            raise ReleaseError(f"malformed checksum manifest line {lineno}")
        digest, name = match.group(1), match.group(2)
        if "/" in name or "\\" in name or name in (".", ".."):
            raise ReleaseError(f"unsafe artifact name in checksum manifest line {lineno}")
        if name in manifest:
            raise ReleaseError(f"duplicate entry in checksum manifest: {name}")
        manifest[name] = digest
    if set(manifest) != expected_artifacts:
        raise ReleaseError(f"checksum manifest must list exactly {sorted(expected_artifacts)}")

    tar_path = out_path / tar_name
    zip_path = out_path / zip_name
    for name, path in ((tar_name, tar_path), (zip_name, zip_path)):
        if path.is_symlink() or not path.is_file():
            raise ReleaseError(f"missing release artifact: {name}")
        try:
            payload = path.read_bytes()
        except OSError as exc:
            raise ReleaseError(f"cannot read release artifact {name}: {exc}") from exc
        if _sha256(payload) != manifest[name]:
            raise ReleaseError(f"checksum mismatch for {name}")

    tar_names = _inspect_tar(tar_path, prefix)
    zip_names = _inspect_zip(zip_path, prefix)
    if set(tar_names) != set(zip_names):
        raise ReleaseError("tar.gz and zip archives contain different file sets")
    if expected_files is not None:
        expected_names = {f"{prefix}/{relpath}" for relpath in expected_files}
        if set(tar_names) != expected_names:
            missing = sorted(expected_names - set(tar_names))
            unexpected = sorted(set(tar_names) - expected_names)
            raise ReleaseError(
                "archive contents do not match the allowlist: "
                f"missing={missing[:5]!r}, unexpected={unexpected[:5]!r}"
            )
    files = tuple(sorted(name[len(prefix) + 1 :] for name in tar_names))
    return ReleaseArtifacts(
        version=version,
        prefix=prefix,
        tar_path=tar_path,
        zip_path=zip_path,
        checksums_path=checksums_path,
        files=files,
    )


# ---------------------------------------------------------------------------
# Build orchestration
# ---------------------------------------------------------------------------


def _validate_output_dir(root: Path, output_dir: Path) -> None:
    if output_dir == root:
        raise ReleaseError("output directory must not be the project root")
    try:
        relative = output_dir.relative_to(root)
    except ValueError:
        return
    if relative.parts and relative.parts[0].lower() in BLOCKED_OUTPUT_DIRS:
        raise ReleaseError(f"refusing to write release artifacts inside {relative.parts[0]}/")


def build_release(root: Path | str, output_dir: Path | str) -> ReleaseArtifacts:
    """Validate inputs, then write tar.gz, zip and SHA256SUMS.txt.

    Nothing is written when required inputs are missing or sensitive content
    is found: all collection and scanning happens before the output directory
    is created.
    """

    root_path = Path(root).resolve()
    out_path = Path(output_dir).resolve()
    _validate_output_dir(root_path, out_path)
    version = read_project_version(root_path)
    relpaths = collect_release_files(root_path)
    findings = scan_for_leaks(root_path, relpaths)
    if findings:
        raise LeakDetectedError(findings)

    prefix = f"{PROJECT_NAME}-{version}"
    entries = [_Entry(relpath=relpath, mode=_mode_for(relpath)) for relpath in relpaths]
    tar_bytes = _build_tar_gz(root_path, prefix, entries)
    zip_bytes = _build_zip(root_path, prefix, entries)
    tar_name = f"{prefix}.tar.gz"
    zip_name = f"{prefix}.zip"
    checksums = "".join(
        f"{_sha256(payload)}  {name}\n"
        for name, payload in sorted(((tar_name, tar_bytes), (zip_name, zip_bytes)))
    )

    try:
        out_path.mkdir(parents=True, exist_ok=True)
        _atomic_write(out_path / tar_name, tar_bytes)
        _atomic_write(out_path / zip_name, zip_bytes)
        _atomic_write(out_path / CHECKSUM_FILE, checksums.encode("utf-8"))
    except OSError as exc:
        raise ReleaseError(f"cannot write release artifacts: {exc}") from exc

    return verify_release(out_path, version, expected_files=relpaths)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _default_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Build or verify the strict-allowlist codebuddy-baton source release.")
    parser.add_argument(
        "--root",
        type=Path,
        default=_default_root(),
        help="project root (default: parent directory of scripts/)",
    )
    parser.add_argument("--list", action="store_true", help="print allowlisted release files, one per line, and exit")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="artifact directory (default: <root>/dist, or the given path relative to the current directory)",
    )
    parser.add_argument("--verify", type=Path, default=None, metavar="DIR", help="verify an existing artifact directory")
    parser.add_argument("--check-tag", metavar="TAG", default=None, help="verify TAG equals v<project version>")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    root_path = args.root.resolve()
    try:
        version = read_project_version(root_path)
        if args.list and args.verify is not None:
            raise ReleaseError("--list and --verify are mutually exclusive")
        if args.verify is not None and args.output_dir is not None:
            raise ReleaseError("--verify and --output-dir are mutually exclusive")
        if args.check_tag is not None:
            tag = verify_tag(args.check_tag, version)
            print(f"tag ok: {tag} matches version {version}")
        if args.list:
            for relpath in collect_release_files(root_path):
                print(relpath)
            return 0
        if args.verify is not None:
            artifacts = verify_release(args.verify, version)
            print(
                f"verified {artifacts.tar_path.name}, {artifacts.zip_path.name}, "
                f"{artifacts.checksums_path.name} ({len(artifacts.files)} files)"
            )
            return 0
        if args.check_tag is not None and args.output_dir is None:
            return 0
        output_dir = args.output_dir if args.output_dir is not None else root_path / "dist"
        artifacts = build_release(root_path, output_dir)
        for path in (artifacts.tar_path, artifacts.zip_path, artifacts.checksums_path):
            print(f"built {path.name}")
        return 0
    except ReleaseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
