"""Offline quality, staleness, fetch-to-auto-check and GUI visibility tests."""
import importlib.util
import tempfile
import tkinter as tk
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("proxy_atlas", Path(__file__).with_name("proxy_atlas.py"))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class QualityTests(unittest.TestCase):
    def setUp(self):
        self.row = m.make_record('http', '1.1.1.1', 8080, 'AU', source='test')
        self.now = datetime.now().replace(microsecond=0)

    def test_quality_requires_recent_dual_validation(self):
        row = self.row
        row.update(status='Online', latency=180, checked=self.now.isoformat())
        self.assertEqual(m.quality_of(row, now=self.now), 'Stale')
        row['confirmed'] = 2
        self.assertEqual(m.quality_of(row, now=self.now), 'Excellent')
        row['latency'] = 1300
        self.assertEqual(m.quality_of(row, now=self.now), 'Good')
        row['latency'] = 3800
        self.assertEqual(m.quality_of(row, now=self.now), 'Slow')
        self.assertEqual(m.quality_of(row, threshold_ms=4000, now=self.now), 'Good')
        self.assertEqual(m.quality_of(row, now=self.now+timedelta(minutes=16)), 'Stale')
        row['archived'] = True
        self.assertEqual(m.quality_of(row, now=self.now), 'Stale')

    def test_old_failed_check_is_marked_stale(self):
        row = self.row
        row.update(status='Offline', checked=(self.now-timedelta(minutes=20)).isoformat())
        self.assertEqual(m.quality_of(row, now=self.now), 'Stale')


class GuiVerificationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.tmp = Path(self.temp.name)
        for field, name in [('ROOT',''),('CACHE_PATH','cache.json'),('FAVORITES_PATH','favorites.json')]:
            patcher=patch.object(m,field,self.tmp/name)
            patcher.start();self.addCleanup(patcher.stop)
        self.root=tk.Tk()
        self.app=m.App(self.root)
        self.addCleanup(lambda: self.app.exit_app() if self.root.winfo_exists() else None)
        self.good=m.make_record('socks5','8.8.8.8',1080,'US',source='A')
        self.bad=m.make_record('http','1.1.1.1',8080,'AU',source='B')
        self.app.records={r['key']:r for r in [self.good,self.bad]}
        self.app.update_countries()
        self.root.update()

    def test_defaults_show_only_confirmed_working(self):
        self.assertTrue(self.app.only_good.get())
        self.app.refresh_view()
        self.assertEqual(len(self.app.visible),0)
        self.good.update(status='Online', confirmed=2, latency=450,
                         checked=datetime.now().isoformat(timespec='seconds'))
        self.bad.update(status='Offline', confirmed=0,
                        checked=datetime.now().isoformat(timespec='seconds'))
        self.app.refresh_view()
        self.assertEqual([r['key'] for r in self.app.visible],[self.good['key']])
        self.app.status_var.set('Offline')
        self.app.refresh_view()
        self.assertEqual([r['key'] for r in self.app.visible],[self.bad['key']])

    def test_only_excellent_and_threshold(self):
        for row, latency in [(self.good,1200),(self.bad,3500)]:
            row.update(status='Online',confirmed=2,latency=latency,
                       checked=datetime.now().isoformat(timespec='seconds'))
        self.app.refresh_view()
        self.assertEqual(len(self.app.visible),1)
        self.app.good_ms.set('4000')
        self.app.refresh_view()
        self.assertEqual(len(self.app.visible),2)
        self.app.only_excellent.set(True)
        self.app.refresh_view()
        self.assertEqual(len(self.app.visible),0)

    def test_auto_collection_enqueues_verification_and_updates(self):
        self.app.settings['checks_per_batch'] = 1
        self.app.count_var.set('1')
        with patch.object(m,'verify_proxy',return_value=('Online',500)) as checker:
            self.app.finish_refresh(({self.good['key']:self.good,self.bad['key']:self.bad},1,[]))
            # tkinter scheduled callback runs before worker events
            deadline=time.monotonic()+3
            while time.monotonic()<deadline:
                self.root.update()
                if self.app.records[self.good['key']]['confirmed']==2 or self.app.records[self.bad['key']]['confirmed']==2:
                    break
                time.sleep(.02)
            self.assertEqual(checker.call_count,1)
            self.assertEqual(sum(r['confirmed']==2 for r in self.app.records.values()),1)
            self.app.refresh_view()
            self.assertEqual(len(self.app.visible),1)
            while self.app.checking and time.monotonic()<deadline:
                self.root.update()
                time.sleep(.01)
            self.assertFalse(self.app.checking)


if __name__=='__main__':
    unittest.main()
