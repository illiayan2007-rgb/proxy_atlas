"""Offline tests for the ordinary stability filter and persistence across refreshes."""
import importlib.util
import tempfile
import tkinter as tk
import time
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('atlas_stability', Path(__file__).with_name('proxy_atlas.py'))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class StabilityLogicTests(unittest.TestCase):
    def setUp(self):
        self.now = m.utc_now().replace(microsecond=0)
        self.row = m.make_record('socks5', '8.8.8.8', 1080, 'US', source='sample')

    def test_no_history_does_not_infer_age_from_old_proxy(self):
        self.row['checked'] = (self.now - timedelta(days=90)).isoformat()
        self.assertEqual(m.observed_days(self.row, self.now), 0)
        self.assertIsNone(m.validated_streak(self.row, self.now))

    def test_full_days_and_failure_reset(self):
        m.record_check_history(self.row, True, self.now - timedelta(days=30, hours=1))
        for i in range(30 * 24 + 1):
            m.record_check_history(self.row, True, self.now - timedelta(hours=30 * 24 - i))
        self.assertEqual(m.observed_days(self.row, self.now), 30)
        m.record_check_history(self.row, False, self.now)
        self.assertEqual(m.observed_days(self.row, self.now), 0)
        self.assertEqual(self.row['streak_checks'], 0)

    def test_gap_resets_streak(self):
        m.record_check_history(self.row, True, self.now - timedelta(days=12))
        m.record_check_history(self.row, True, self.now - timedelta(days=8))
        self.assertEqual(self.row['streak_checks'], 1)
        self.assertEqual(m.observed_days(self.row, self.now), 0)
        m.record_check_history(self.row, True, self.now)
        self.assertEqual(self.row['streak_checks'], 1)

    def test_corrupt_and_stale_history_rejected(self):
        self.assertIsNone(m.validated_streak({'streak_started': 'fake'}, self.now))
        self.assertIsNone(m.validated_streak({'streak_started': '2024-01-01', 'streak_last': '2024-01-03',
                                              'streak_checks': 2}, self.now))
        m.record_check_history(self.row, True, self.now - timedelta(days=5))
        self.assertIsNone(m.validated_streak(self.row, self.now))

    def test_history_survives_missing_source_and_expired_rows_pruned(self):
        start = self.now - timedelta(days=7, hours=3)
        m.record_check_history(self.row, True, start)
        for i in range(1, 8):
            m.record_check_history(self.row, True, start + timedelta(days=i))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'history.json'
            m.save_history_file({self.row['key']: self.row}, path, self.now)
            loaded = m.load_history_file(path, self.now)
            self.assertEqual(m.observed_days(loaded[self.row['key']], self.now), 7)
            self.assertEqual(m.load_history_file(path, self.now + timedelta(days=3)), {})


class StabilityGuiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        directory = Path(self.temp.name)
        for name, filename in [('ROOT', ''), ('CACHE_PATH', 'cache.json'),
                               ('FAVORITES_PATH', 'favorites.json'), ('SETTINGS_PATH', 'settings.json'),
                               ('HISTORY_PATH', 'history.json')]:
            p = patch.object(m, name, directory / filename)
            p.start()
            self.addCleanup(p.stop)
        self.root = tk.Tk()
        self.app = m.App(self.root)
        self.addCleanup(lambda: self.app.exit_app() if self.root.winfo_exists() else None)
        self.root.update()
        self.long = m.make_record('http', '8.8.8.8', 8080, 'US', source='A')
        self.short = m.make_record('http', '1.1.1.1', 8080, 'AU', source='B')
        now = m.utc_now().replace(microsecond=0)
        for row, days in [(self.long, 31), (self.short, 2)]:
            row.update(status='Online', confirmed=2, latency=400,
                       checked=m.datetime.now().isoformat(timespec='seconds'))
            row.update(streak_started=(now - timedelta(days=days)).isoformat(),
                       streak_last=now.isoformat(), streak_checks=days * 12)
        self.app.records = {row['key']: row for row in [self.long, self.short]}
        self.app.update_countries()

    def test_filter_30_days_combines_with_country_and_favorites(self):
        self.app.stability_var.set('At least 30 days')
        self.app.refresh_view()
        self.assertEqual([r['key'] for r in self.app.visible], [self.long['key']])
        self.app.country_var.set('AU — Australia')
        self.app.refresh_view()
        self.assertEqual(self.app.visible, [])
        self.app.country_var.set('All countries')
        self.long['favorite'] = True
        self.app.only_favorites.set(True)
        self.app.refresh_view()
        self.assertEqual([r['key'] for r in self.app.visible], [self.long['key']])
        self.assertIn('31 days', self.app.tree.item(self.long['key'], 'values'))

    def test_actual_check_updates_history_and_refresh_recovers(self):
        self.app.records = {self.long['key']: self.long}
        self.app.history = {self.long['key']: m.validated_streak(self.long)}
        self.app.finish_refresh(({}, 1, []))
        self.assertNotIn(self.long['key'], self.app.records)
        restored = m.make_record('http', '8.8.8.8', 8080, 'US', source='A')
        self.app.finish_refresh(({restored['key']: restored}, 1, []))
        self.assertGreaterEqual(m.observed_days(self.app.records[restored['key']]), 30)
        self.app.events.put(('checked', (restored['key'], 'Offline', None, 1, 1)))
        deadline = time.monotonic() + 1
        while not self.app.events.empty() and time.monotonic() < deadline:
            self.root.update()
            time.sleep(.005)
        self.assertEqual(m.observed_days(self.app.records[restored['key']]), 0)
        self.assertNotIn(restored['key'], self.app.history)


if __name__ == '__main__':
    unittest.main()
