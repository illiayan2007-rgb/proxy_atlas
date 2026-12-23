"""Offline GUI and persistence tests; run under xvfb-run on headless systems."""
from __future__ import annotations

import csv
import importlib.util
import json
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from datetime import datetime
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("proxy_atlas", Path(__file__).with_name("proxy_atlas.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class FeaturesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.patch_cache = patch.object(m, "CACHE_PATH", self.directory / "cache.json")
        self.patch_fav = patch.object(m, "FAVORITES_PATH", self.directory / "favorites.json")
        self.patch_root = patch.object(m, "ROOT", self.directory)
        for part in (self.patch_root, self.patch_cache, self.patch_fav):
            part.start()
            self.addCleanup(part.stop)
        self.root = tk.Tk()
        self.addCleanup(lambda: self.app.exit_app() if self.root.winfo_exists() else None)
        self.app = m.App(self.root)
        self.root.update()
        self.one = m.make_record("socks5", "8.8.8.8", 1080, "US", source="source A")
        self.two = m.make_record("http", "1.1.1.1", 8080, "AU", source="source B")
        self.app.records = {r["key"]: r for r in (self.one, self.two)}
        self.app.update_countries()
        self.app.only_good.set(False)
        self.app.refresh_view()
        self.root.update()

    def test_click_to_copy_address_and_star(self):
        item = self.one["key"]
        star = self.app.tree.bbox(item, "favorite")
        address = self.app.tree.bbox(item, "address")
        self.assertTrue(star and address)
        class Event: pass
        event = Event()
        event.x, event.y = star[0] + 10, star[1] + 10
        self.assertEqual(self.app.on_table_click(event), "break")
        self.assertTrue(self.one["favorite"])
        self.assertTrue(m.FAVORITES_PATH.exists())
        self.assertEqual(self.app.tree.item(item, "values")[0], "★")
        event.x, event.y = address[0] + 10, address[1] + 10
        self.assertEqual(self.app.on_table_click(event), "break")
        self.assertEqual(self.root.clipboard_get(), "8.8.8.8:1080")

    def test_bulk_copy_and_formats_and_favorites_filter(self):
        self.app.tree.selection_set([self.one["key"], self.two["key"]])
        self.app.copy_selected()
        self.assertEqual(set(self.root.clipboard_get().splitlines()), {"8.8.8.8:1080", "1.1.1.1:8080"})
        self.app.copy_selected(with_scheme=True)
        self.assertIn("socks5://8.8.8.8:1080", self.root.clipboard_get())
        self.app.toggle_selected_favorites()
        self.assertEqual(len(m.load_favorites_file(m.FAVORITES_PATH)), 2)
        self.app.only_favorites.set(True)
        self.app.refresh_view()
        self.assertEqual(len(self.app.visible), 2)
        self.app.tree.selection_set([self.one["key"], self.two["key"]])
        self.app.toggle_selected_favorites()
        self.app.refresh_view()
        self.assertEqual(len(self.app.visible), 0)
        self.assertEqual(len(m.load_favorites_file(m.FAVORITES_PATH)), 0)

    def test_copy_working_respects_current_filter_and_archives(self):
        for row in (self.one, self.two):
            row["status"] = "Online"
            row["confirmed"] = 2
            row["checked"] = datetime.now().isoformat(timespec="seconds")
            row["latency"] = 250
        self.two["archived"] = True
        self.app.copy_working()
        self.assertEqual(self.root.clipboard_get(), "8.8.8.8:1080")
        self.app.country_var.set("AU — Australia")
        self.app.refresh_view()
        self.app.copy_working()
        self.assertEqual(self.root.clipboard_get(), "8.8.8.8:1080")
        self.assertIn("No verified working proxies", self.app.message.cget("text"))

    def test_star_survives_refresh_and_restart_even_if_source_drops_it(self):
        self.app.toggle_favorite([self.one["key"]])
        self.app.finish_refresh(({self.two["key"]: self.two.copy()}, 1, []))
        self.assertTrue(self.app.records[self.one["key"]]["favorite"])
        self.assertTrue(self.app.records[self.one["key"]]["archived"])
        self.assertEqual(self.app.records[self.one["key"]]["status"], "Not checked")
        self.assertTrue(m.FAVORITES_PATH.exists())
        self.app.exit_app()
        self.root = tk.Tk()
        self.app = m.App(self.root)
        self.root.update()
        self.assertTrue(self.app.records[self.one["key"]]["favorite"])
        self.assertTrue(self.app.records[self.one["key"]]["archived"])
        self.app.only_current.set(True)
        self.app.refresh_view()
        self.assertNotIn(self.one["key"], [r["key"] for r in self.app.visible])
        self.app.only_current.set(False)
        self.app.only_favorites.set(True)
        self.app.only_good.set(False)
        self.app.refresh_view()
        self.assertEqual([r["key"] for r in self.app.visible], [self.one["key"]])

    def test_export_csv_has_favorite_and_archive_columns(self):
        self.app.toggle_favorite([self.one["key"]])
        path = self.directory / "export.csv"
        with patch.object(m.filedialog, "asksaveasfilename", return_value=str(path)):
            self.app.export("csv")
        with path.open(encoding="utf-8-sig", newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), 2)
        self.assertEqual(next(r for r in rows if r["ip"] == "8.8.8.8")["favorite"], "True")

    def test_ipv6_copy_and_bad_favorites(self):
        row = m.make_record("http", "2606:4700:4700::1111", 8888)
        self.assertEqual(m.proxy_address(row), "[2606:4700:4700::1111]:8888")
        m.FAVORITES_PATH.write_text(json.dumps([{"protocol": "http", "ip": "127.0.0.1", "port": 88},
                                               {"protocol": "http", "ip": "8.8.8.8", "port": 80}]))
        self.assertEqual(len(m.load_favorites_file(m.FAVORITES_PATH)), 1)


if __name__ == "__main__":
    unittest.main()
