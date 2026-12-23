"""Checks for missing-Python recovery and old user-data compatibility."""
from pathlib import Path
from unittest.mock import patch
import json
import tempfile
import tkinter as tk
import unittest

import proxy_atlas as m


class WindowsBootstrapTests(unittest.TestCase):
    def test_ascii_only_install_entrypoints_and_names(self):
        base = Path(__file__).resolve().parent
        for name in ('install.ps1', 'Launch_Proxy_Atlas.bat', 'Create_Desktop_Shortcut.bat'):
            self.assertTrue((base / name).is_file(), name)
            (base / name).read_text(encoding='ascii')
        self.assertTrue(all(all(ord(ch) < 128 for ch in str(p.relative_to(base)))
                            for p in base.rglob('*')))
        self.assertFalse(any(base.glob('*\u0430*.bat')))

    def test_installer_handles_missing_python_and_verifies_download(self):
        text = (Path(__file__).resolve().parent / 'install.ps1').read_text('ascii')
        self.assertIn('if (-not $basePython) { $basePython = Install-OfficialPython }', text)
        self.assertIn('Read-Host', text)  # explicit consent before downloading/installing
        self.assertIn('https://www.python.org/ftp/python/3.12.10/', text)
        self.assertIn('Get-AuthenticodeSignature', text)
        self.assertIn("$signature.Status -ne 'Valid'", text)
        self.assertIn('InstallAllUsers=0', text)
        self.assertIn('DesktopDirectory', text)

    def test_py_launcher_venv_path_recovery(self):
        script = (Path(__file__).resolve().parent / 'install.ps1').read_text('ascii')
        # Do not reject a live py launcher just because sys.executable is virtual.
        self.assertIn('sys.exit(0 if (3,10) <= sys.version_info[:2] < (3,15) else 1)', script)
        self.assertNotIn('Test-Path -LiteralPath $candidate', script)
        self.assertIn("$script:pythonLauncherVersion = $release", script)
        self.assertIn('& $basePython @pythonInvokeArgs -m venv $venv', script)
        self.assertIn("$found = Test-Python -exe $launcher -extra @($release)", script)

    def test_old_russian_cache_status_is_migrated(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            cache = base / 'cache.json'
            cache.write_text(json.dumps({'records': [
                {'protocol': 'http', 'ip': '8.8.8.8', 'port': 8080,
                 'status': '\u0420\u0430\u0431\u043e\u0442\u0430\u0435\u0442',
                 'confirmed': 2},
            ]}), encoding='utf-8')
            with patch.object(m, 'ROOT', base), patch.object(m, 'CACHE_PATH', cache), \
                 patch.object(m, 'FAVORITES_PATH', base / 'favorites.json'), \
                 patch.object(m, 'SETTINGS_PATH', base / 'settings.json'), \
                 patch.object(m, 'HISTORY_PATH', base / 'history.json'):
                window = tk.Tk()
                try:
                    app = m.App(window)
                    self.assertEqual(app.records['http|8.8.8.8|8080']['status'], 'Online')
                    app.exit_app()
                finally:
                    try:
                        if window.winfo_exists():
                            window.destroy()
                    except tk.TclError:
                        pass


if __name__ == '__main__':
    unittest.main()
