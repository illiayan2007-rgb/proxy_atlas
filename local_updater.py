"""Proxy Atlas local ZIP updates. Data remains outside the installation directory.

This is an integrity-checked *local* updater, not a signed release mechanism.
Packages must come from a source that the user trusts.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from zipfile import ZipFile, BadZipFile

APP_VERSION = "1.4.0"
DATA_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "ProxyAtlas"
MAX_ZIP_BYTES = 30 * 1024 * 1024
MAX_FILE_BYTES = 12 * 1024 * 1024
MAX_TOTAL_BYTES = 32 * 1024 * 1024
VERSION_RE = re.compile(r"[0-9]+(?:\.[0-9]+){1,3}\Z")
SHA256_RE = re.compile(r"[0-9a-fA-F]{64}\Z")
# Only the app itself and release notes are updateable. Never installer, launcher, updater or user data.
UPDATABLE_FILES = frozenset({"proxy_atlas.py", "README.txt", "CHANGELOG.txt",
                             "assets/proxy_atlas.ico", "assets/proxy_atlas_tray.png"})


class UpdateError(ValueError):
    pass


def version_tuple(value):
    if not isinstance(value, str) or not VERSION_RE.fullmatch(value):
        raise UpdateError(f"Invalid version number: {value!r}")
    return tuple(int(part) for part in value.split("."))


def installed_version(install_dir):
    path = Path(install_dir) / "version.txt"
    if not path.exists():
        return APP_VERSION
    return path.read_text(encoding="utf-8-sig").strip()


def _read_small(zip_file, name, max_bytes):
    with zip_file.open(name) as stream:
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise UpdateError(f"Oversized file in package: {name}")
    return data


def inspect_package(zip_path, install_dir, current_version=None):
    """Validate *every* archive entry and hash without writing anything."""
    zip_path = Path(zip_path)
    if not zip_path.is_file() or zip_path.stat().st_size > MAX_ZIP_BYTES:
        raise UpdateError("ZIP not found or larger than 30 MB")
    current = current_version or installed_version(install_dir)
    current_tuple = version_tuple(current)
    try:
        with ZipFile(zip_path) as archive:
            members = archive.infolist()
            names = [i.filename for i in members]
            if len(names) != len(set(names)) or "manifest.json" not in names:
                raise UpdateError("Missing manifest.json or duplicate ZIP filenames")
            if any(i.is_dir() or i.filename not in UPDATABLE_FILES | {"manifest.json"}
                   or i.file_size > MAX_FILE_BYTES or (i.external_attr >> 16) & 0o170000 == 0o120000
                   for i in members):
                raise UpdateError("ZIP contains an unexpected, oversized or linked file")
            if sum(i.file_size for i in members) > MAX_TOTAL_BYTES:
                raise UpdateError("Uncompressed package is too large")
            manifest = json.loads(_read_small(archive, "manifest.json", 16 * 1024))
            if not isinstance(manifest, dict) or set(manifest) != {"version", "min_version", "files"}:
                raise UpdateError("Invalid manifest.json")
            target_tuple = version_tuple(manifest["version"])
            minimum = version_tuple(manifest["min_version"])
            if not current_tuple < target_tuple:
                raise UpdateError(f"Version {manifest['version']} is not newer than installed {current}")
            if current_tuple < minimum:
                raise UpdateError(f"Update {manifest['version']} requires version at least {manifest['min_version']}")
            files = manifest["files"]
            if (not isinstance(files, dict) or not files
                    or not set(files).issubset(UPDATABLE_FILES)
                    or set(files) != set(names) - {"manifest.json"}):
                raise UpdateError("Incorrect manifest file list")
            for name, expected_hash in files.items():
                if not isinstance(expected_hash, str) or not SHA256_RE.fullmatch(expected_hash):
                    raise UpdateError(f"Invalid checksum for {name}")
                actual = hashlib.sha256(_read_small(archive, name, MAX_FILE_BYTES)).hexdigest()
                if actual != expected_hash.lower():
                    raise UpdateError(f"SHA-256 mismatch for {name}")
            return manifest
    except (BadZipFile, KeyError, UnicodeDecodeError, json.JSONDecodeError, OSError) as exc:
        raise UpdateError(f"ZIP is damaged or manifest is inaccessible: {exc}") from exc


def stage_package(source, install_dir, update_dir=None):
    """Validate before placing ZIP in UPDATE; use a temp copy + atomic rename."""
    source = Path(source).resolve()
    install_dir = Path(install_dir).resolve()
    manifest = inspect_package(source, install_dir)
    target = Path(update_dir) if update_dir else install_dir / "UPDATE"
    target.mkdir(parents=True, exist_ok=True)
    filename = f"ProxyAtlas_Update_{manifest['version']}.zip"
    destination = target / filename
    if source == destination.resolve():
        return destination
    if destination.exists():
        raise UpdateError(f"Package {destination.name} is already queued")
    with tempfile.NamedTemporaryFile(dir=target, suffix=".download", delete=False) as stream:
        temporary = Path(stream.name)
    try:
        shutil.copyfile(source, temporary)
        inspect_package(temporary, install_dir)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)
    return destination


def download_package(url, expected_sha256, install_dir, update_dir=None):
    """Explicit HTTPS link + user-supplied SHA-256; no unattended remote execution."""
    parts = urlsplit(url.strip())
    if parts.scheme.lower() != "https" or not parts.hostname or parts.username or parts.password:
        raise UpdateError("A direct HTTPS URL without credentials is required")
    if not isinstance(expected_sha256, str) or not SHA256_RE.fullmatch(expected_sha256.strip()):
        raise UpdateError("Provide a trusted ZIP SHA-256 for downloading")
    target = Path(update_dir) if update_dir else Path(install_dir) / "UPDATE"
    target.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target, suffix=".download", delete=False) as file:
        tmp = Path(file.name)
    try:
        request = Request(url.strip(), headers={"User-Agent": "ProxyAtlas-Updater/1.4"})
        digest = hashlib.sha256()
        size = 0
        with urlopen(request, timeout=30) as remote, tmp.open("wb") as out:
            if urlsplit(remote.geturl()).scheme.lower() != "https":
                raise UpdateError("Redirect to insecure HTTP is forbidden")
            while chunk := remote.read(65536):
                size += len(chunk)
                if size > MAX_ZIP_BYTES:
                    raise UpdateError("Update file is too large")
                digest.update(chunk)
                out.write(chunk)
        if digest.hexdigest() != expected_sha256.strip().lower():
            raise UpdateError("Downloaded ZIP checksum mismatch")
        return stage_package(tmp, install_dir, target)
    except OSError as exc:
        raise UpdateError(f"Download failed: {exc}") from exc
    finally:
        tmp.unlink(missing_ok=True)


def apply_pending(install_dir, update_dir=None):
    """Apply one package at a time. Roll back all files on any install failure.

    Invalid packages remain in UPDATE with an explanatory error (caller logs it).
    Successful ZIPs are removed only *after* the version marker is committed.
    """
    root = Path(install_dir).resolve()
    updates = Path(update_dir) if update_dir else root / "UPDATE"
    if not updates.exists():
        return []
    applied = []
    for package in sorted(updates.glob("*.zip")):
        # All verification takes place before even creating a backup.
        manifest = inspect_package(package, root)
        file_names = tuple(manifest["files"])
        version_file = root / "version.txt"
        with tempfile.TemporaryDirectory(prefix="proxy_atlas_rollback_") as dirname:
            backup_dir = Path(dirname)
            originals = {}
            for name in (*file_names, "version.txt"):
                original = root / name
                previous = backup_dir / name
                if original.exists():
                    previous.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(original, previous)
                    originals[name] = previous
                else:
                    originals[name] = None
            touched = []
            try:
                with ZipFile(package) as archive:
                    for name in file_names:
                        destination = root / name
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        with tempfile.NamedTemporaryFile(dir=destination.parent,
                                                         suffix=".new", delete=False) as stream:
                            pending = Path(stream.name)
                        try:
                            with pending.open("wb") as stream:
                                stream.write(_read_small(archive, name, MAX_FILE_BYTES))
                            os.replace(pending, destination)
                            touched.append(name)
                        finally:
                            pending.unlink(missing_ok=True)
                with tempfile.NamedTemporaryFile(dir=root, suffix=".version", mode="w",
                                                 encoding="utf-8", delete=False) as stream:
                    version_tmp = Path(stream.name)
                    stream.write(manifest["version"] + "\n")
                try:
                    os.replace(version_tmp, version_file)
                    touched.append("version.txt")
                finally:
                    version_tmp.unlink(missing_ok=True)
            except Exception:
                for name in reversed(touched):
                    previous = originals[name]
                    if previous is None:
                        (root / name).unlink(missing_ok=True)
                    else:
                        shutil.copy2(previous, root / name)
                raise
        package.unlink()
        applied.append(manifest["version"])
    return applied
