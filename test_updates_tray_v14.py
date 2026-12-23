"""Offline tests of shortcut assets, local updater and native-tray integration."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import tkinter as tk
import unittest
from unittest.mock import patch, MagicMock
from zipfile import ZipFile

import local_updater as u
import proxy_atlas as m


def create_zip(where, version="1.4.1", min_version="1.4.0", contents=None, **kw):
    contents = {"README.txt": b"updated readme"} if contents is None else contents
    where.parent.mkdir(parents=True, exist_ok=True)
    manifest = {"version": version, "min_version": min_version,
                "files": {name: hashlib.sha256(data).hexdigest() for name, data in contents.items()}}
    manifest.update(kw)
    with ZipFile(where, "w") as bundle:
        bundle.writestr("manifest.json", json.dumps(manifest))
        for name, data in contents.items():
            bundle.writestr(name, data)
    return where


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.install = Path(self.temp.name) / "Proxy Atlas"
        self.install.mkdir()
        (self.install / "version.txt").write_text("1.4.0\n")
        (self.install / "README.txt").write_text("old readme")
        self.data = Path(self.temp.name) / "user data"
        self.data.mkdir()
        for name in ("cache.json", "favorites.json", "settings.json", "sources.txt", "history.json"):
            (self.data / name).write_bytes(("precious " + name).encode())

    def test_queue_apply_preserves_data_and_cleanup(self):
        archive = create_zip(Path(self.temp.name) / "update.zip")
        pending = u.stage_package(archive, self.install)
        self.assertEqual(pending.name, "ProxyAtlas_Update_1.4.1.zip")
        self.assertEqual(u.apply_pending(self.install), ["1.4.1"])
        self.assertEqual((self.install / "README.txt").read_bytes(), b"updated readme")
        self.assertEqual((self.install / "version.txt").read_text().strip(), "1.4.1")
        self.assertFalse(pending.exists())
        for path in self.data.iterdir():
            self.assertEqual(path.read_bytes(), ("precious " + path.name).encode())

    def test_version_reject_downgrade_and_minimum(self):
        for version, minimum in [("1.3.1", "1.3.1"), ("1.4.0", "1.4.0"), ("1.4.1", "1.5.0")]:
            archive = create_zip(Path(self.temp.name) / "update.zip", version, minimum)
            with self.subTest(version=version), self.assertRaises(u.UpdateError):
                u.inspect_package(archive, self.install)

    def test_reject_non_whitelisted_files_and_zip_slip(self):
        for path in ("../settings.json", "launcher.pyw", "../../outside.py", "assets/../../evil.py"):
            archive = create_zip(Path(self.temp.name) / "update.zip", contents={path: b"oops"})
            with self.subTest(path=path), self.assertRaises(u.UpdateError):
                u.inspect_package(archive, self.install)

    def test_modified_zip_fails_validation_without_touches(self):
        archive = create_zip(Path(self.temp.name) / "update.zip")
        with ZipFile(archive, "a") as output:
            # A duplicate entry is not acceptable either.
            output.writestr("README.txt", "tampered")
        with self.assertRaises(u.UpdateError):
            u.apply_pending(self.install, update_dir=archive.parent)
        self.assertEqual((self.install / "README.txt").read_text(), "old readme")

    def test_partial_update_rolls_back(self):
        archive = create_zip(Path(self.temp.name) / "UPDATE" / "update.zip", contents={
            "README.txt": b"new readme", "CHANGELOG.txt": b"new changelog"})
        target = self.install / "README.txt"
        original_replace = u.os.replace

        def fail_second(source, destination):
            if str(destination).endswith("CHANGELOG.txt"):
                raise PermissionError("simulated Windows lock")
            return original_replace(source, destination)
        with patch.object(u.os, "replace", side_effect=fail_second), self.assertRaises(PermissionError):
            u.apply_pending(self.install, archive.parent)
        self.assertEqual(target.read_text(), "old readme")
        self.assertFalse((self.install / "CHANGELOG.txt").exists())
        self.assertEqual((self.install / "version.txt").read_text().strip(), "1.4.0")
        self.assertTrue(archive.exists())

    def test_download_rejects_http_and_wrong_digest(self):
        with self.assertRaises(u.UpdateError):
            u.download_package("http://example.org/update.zip", "f"*64, self.install)
        archive = create_zip(Path(self.temp.name) / "update.zip")
        class FakeResponse:
            def __init__(self, content):
                self.content = content
                self.index = 0
            def geturl(self):
                return "https://example.org/update.zip"
            def read(self, n):
                data = self.content[self.index:self.index+n]
                self.index += len(data)
                return data
            def __enter__(self):
                return self
            def __exit__(self, *_):
                return False
        with patch.object(u, "urlopen", return_value=FakeResponse(archive.read_bytes())):
            with self.assertRaisesRegex(u.UpdateError, "mismatch"):
                u.download_package("https://example.org/update.zip", "f"*64, self.install)
        self.assertEqual(list((self.install / "UPDATE").iterdir()), [])

    def test_installer_and_icon_are_packaged(self):
        base = Path(__file__).resolve().parent
        for name in ("launcher.pyw", "install.ps1", "Launch_Proxy_Atlas.bat",
                     "assets/proxy_atlas.ico", "assets/proxy_atlas_tray.png"):
            self.assertTrue((base / name).is_file())
        from PIL import Image
        with Image.open(base / "assets/proxy_atlas.ico") as ico:
            self.assertEqual(ico.format, "ICO")
            self.assertGreaterEqual(ico.size[0], 256)
        ps1 = (base / "install.ps1").read_text(encoding="utf-8")
        self.assertIn("DesktopDirectory", ps1)
        self.assertIn("IconLocation", ps1)
        self.assertIn("launcher.pyw", ps1)


class TrayGuiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.data = Path(self.temp.name)
        patchers = [patch.object(m, attr, self.data / filename) for attr, filename in [
            ("ROOT", ""), ("CACHE_PATH", "cache.json"), ("FAVORITES_PATH", "favorites.json"),
            ("SETTINGS_PATH", "settings.json"), ("HISTORY_PATH", "history.json")]]
        for p in patchers:
            p.start()
            self.addCleanup(p.stop)
        self.root = tk.Tk()
        self.app = m.App(self.root)
        self.addCleanup(lambda: self.app.exit_app() if not self.app._closing else None)
        self.root.update()

    def test_close_hides_window_then_tray_restore(self):
        with patch.object(self.app._tray, "show", return_value=True), patch.object(self.app._tray, "stop") as stop:
            self.app.on_close()
            self.assertEqual(self.root.state(), "withdrawn")
            self.assertTrue(self.root.winfo_exists())
            self.app.events.put(("tray_show", None))
            self.root.after_cancel(self.app.poll_after)
            self.app.poll_events()
            self.assertEqual(self.root.state(), "normal")
            stop.assert_called_once()

    def test_tray_exit_really_closes(self):
        self.app.events.put(("tray_exit", None))
        self.root.after_cancel(self.app.poll_after)
        self.app.poll_events()
        self.assertTrue(self.app._closing)

    def test_settings_close_to_tray_switch_off_exits(self):
        self.app.settings["close_to_tray"] = False
        self.app.on_close()
        self.assertTrue(self.app._closing)

    def test_minimize_hides_when_enabled(self):
        with patch.object(self.app._tray, "show", return_value=True):
            with patch.object(self.root, "state", return_value="iconic"):
                self.app._handle_minimize()
            self.assertEqual(self.root.state(), "withdrawn")


if __name__ == '__main__':
    unittest.main()
