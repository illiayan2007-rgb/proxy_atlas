"""Stable entry point. Applies queued updates before launching Proxy Atlas."""
from __future__ import annotations

import os
from pathlib import Path
import runpy
import sys
import time
import traceback

INSTALL = Path(__file__).resolve().parent
DATA = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "ProxyAtlas"


def wait_for_process(pid, timeout=60):
    """Wait for old app to exit; do not overwrite code while it is running."""
    if sys.platform != "win32":
        return
    import ctypes
    SYNCHRONIZE = 0x00100000
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
    if not handle:
        error = kernel32.GetLastError()
        if error not in (87, 1168):  # PID is already gone; access denial is NOT safe.
            raise OSError(f"Could not wait for previous process: Windows error {error}")
        return
    try:
        result = kernel32.WaitForSingleObject(handle, timeout * 1000)
        if result == 0x102:
            raise TimeoutError("Previous process did not exit within 60 seconds")
        if result != 0:  # WAIT_OBJECT_0 = 0
            raise OSError(f"Windows process wait failed: {result}")
    finally:
        kernel32.CloseHandle(handle)


def report_error(text):
    DATA.mkdir(parents=True, exist_ok=True)
    with (DATA / "update.log").open("a", encoding="utf-8") as log:
        log.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")
    try:
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("Proxy Atlas - Updates", text, parent=root)
        root.destroy()
    except Exception:
        print(text, file=sys.stderr)


def main():
    os.chdir(INSTALL)
    if len(sys.argv) == 3 and sys.argv[1] == "--wait-pid":
        pid = int(sys.argv[2])
        if pid <= 0 or pid == os.getpid():
            raise ValueError("Invalid process ID")
        wait_for_process(pid)
    import local_updater
    try:
        installed = local_updater.apply_pending(INSTALL)
        if installed:
            DATA.mkdir(parents=True, exist_ok=True)
            with (DATA / "update.log").open("a", encoding="utf-8") as log:
                log.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} Installed version {installed[-1]}\n")
    except Exception as exc:
        report_error(f"Update could not be installed: {exc}. The app will open without it.")
    runpy.run_path(str(INSTALL / "proxy_atlas.py"), run_name="__main__")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        report_error("Could not launch Proxy Atlas:\n" + traceback.format_exc()[-1800:])
        raise
