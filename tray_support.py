"""Optional native Windows tray icon; Tk calls are performed in Tk's own event loop."""
from pathlib import Path


class TrayController:
    def __init__(self, queue, icon_path):
        self.events = queue
        self.icon_path = Path(icon_path)
        self.icon = None

    def show(self):
        if self.icon is not None:
            return True
        # Delayed import: the rest of the program works even without dependencies.
        try:
            from PIL import Image
            import pystray
            image = Image.open(self.icon_path).convert("RGBA")
            icon = pystray.Icon(
                "proxy_atlas", image, "Proxy Atlas — running in background",
                pystray.Menu(
                    pystray.MenuItem("Open Proxy Atlas", lambda *_: self.events.put(("tray_show", None)), default=True),
                    pystray.MenuItem("Refresh proxies", lambda *_: self.events.put(("tray_refresh", None))),
                    pystray.Menu.SEPARATOR,
                    pystray.MenuItem("Quit completely", lambda *_: self.events.put(("tray_exit", None))),
                ),
            )
            icon.run_detached()
            self.icon = icon
            return True
        except Exception:
            return False

    def stop(self):
        icon, self.icon = self.icon, None
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                pass
