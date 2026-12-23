"""Offline settings, collection limits, actual UI controls, scheduling and validation."""
import importlib.util
import json
import tempfile
import tkinter as tk
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('proxy_atlas_settings', Path(__file__).with_name('proxy_atlas.py'))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class SettingsFileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'settings.json'

    def test_default_and_atomic_roundtrip(self):
        settings = m.load_settings_file(self.path)
        self.assertEqual(settings['checks_per_batch'], 500)
        self.assertEqual(settings['max_proxies'], 10000)
        settings.update(refresh_minutes=45, max_proxies=0, parallel_checks=4)
        m.save_settings_file(settings, self.path)
        self.assertEqual(m.load_settings_file(self.path), settings)
        self.assertFalse(self.path.with_name('settings.json.tmp').exists())

    def test_invalid_numbers_or_bools_rejected(self):
        for key, val in [('checks_per_batch',0), ('max_proxies',-1),
                         ('refresh_minutes',1), ('parallel_checks',33),
                         ('auto_refresh',1), ('good_ms','2000')]:
            with self.subTest(key=key, val=val), self.assertRaises(ValueError):
                m.validate_settings({key:val})
        self.assertEqual(m.validate_settings({'refresh_minutes':30})['checks_per_batch'],500)

    def test_settings_do_not_touch_other_files(self):
        cache = self.path.parent / 'cache.json'
        favorites = self.path.parent / 'favorites.json'
        cache.write_text('CACHE', encoding='utf8')
        favorites.write_text('FAVORITES', encoding='utf8')
        m.save_settings_file({'refresh_minutes': 30}, self.path)
        self.assertEqual(cache.read_text(), 'CACHE')
        self.assertEqual(favorites.read_text(), 'FAVORITES')

    def test_pool_limits_preserve_favorites_and_prior_success(self):
        rows = [m.make_record('http',f'8.8.8.{i}',8080, 'US' if i < 4 else '',source='s') for i in range(1,6)]
        data = {r['key']:r for r in rows}
        prior = {rows[4]['key']:{'favorite':True},rows[1]['key']:{'confirmed':2}}
        limited = m.trim_proxy_pool(data,prior,2)
        self.assertEqual(set(limited), {rows[4]['key'],rows[1]['key']})
        self.assertEqual(len(m.trim_proxy_pool(data,prior,0)),len(data))
        self.assertEqual(len(m.trim_proxy_pool(data,prior,100)),len(data))


class SettingsGuiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.tmp = Path(self.temp.name)
        for field, filename in [('ROOT',''), ('CACHE_PATH','cache.json'),
                                ('FAVORITES_PATH','favorites.json'),('SETTINGS_PATH','settings.json')]:
            patcher = patch.object(m,field,self.tmp / filename)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.root = tk.Tk()
        self.app = m.App(self.root)
        self.root.update()
        self.addCleanup(lambda: self.app.exit_app() if self.root.winfo_exists() else None)

    def find_button(self, container, text):
        for widget in container.winfo_children():
            if isinstance(widget, (tk.Button,m.ttk.Button)) and widget.cget('text') == text:
                return widget
            found = self.find_button(widget,text)
            if found is not None:
                return found
        return None

    def test_settings_save_and_persist_reopen(self):
        self.app.open_settings()
        win=self.app.settings_window
        self.root.update()
        tabs=next(w for w in win.winfo_children()[0].winfo_children() if isinstance(w,m.ttk.Notebook))
        self.assertEqual(len(tabs.tabs()),3)
        collection=tabs.nametowidget(tabs.tabs()[0])
        checks=tabs.nametowidget(tabs.tabs()[1])
        def set_field(panel,row,value):
            field=next(w for w in panel.grid_slaves(row=row*2) if isinstance(w,m.ttk.Spinbox))
            field.delete(0,'end'); field.insert(0,str(value))
        set_field(collection,0,200)
        set_field(collection,1,3)
        set_field(collection,2,45)
        set_field(checks,0,4)
        set_field(checks,1,2)
        set_field(checks,2,3000)
        save=self.find_button(win,'Save')
        self.assertIsNotNone(save)
        save.invoke()
        self.assertFalse(win.winfo_exists())
        self.assertEqual(self.app.settings['max_proxies'],200)
        self.assertEqual(self.app.check_limit(),3)
        self.assertEqual(self.app.settings['refresh_minutes'],45)
        self.assertEqual(self.app.settings['parallel_checks'],2)
        self.assertEqual(self.app.good_ms.get(),'3000')
        self.assertIn('45',self.app.auto_label.get())
        self.assertEqual(m.load_settings_file(self.tmp/'settings.json'),self.app.settings)
        self.app.exit_app()
        self.root = tk.Tk()
        self.app = m.App(self.root)
        self.assertEqual(self.app.check_limit(),3)
        self.assertEqual(self.app.settings['refresh_minutes'],45)

    def test_invalid_setting_does_not_close_window_or_mutate(self):
        self.app.open_settings()
        win=self.app.settings_window
        self.root.update()
        tabs=next(w for w in win.winfo_children()[0].winfo_children() if isinstance(w,m.ttk.Notebook))
        collection=tabs.nametowidget(tabs.tabs()[0])
        field=next(w for w in collection.grid_slaves(row=4) if isinstance(w,m.ttk.Spinbox))
        field.delete(0,'end');field.insert(0,'2') # interval must be >= 5 min
        with patch.object(m.messagebox,'showerror') as popup:
            self.find_button(win,'Save').invoke()
            popup.assert_called_once()
        self.assertTrue(win.winfo_exists())
        self.assertEqual(self.app.settings['refresh_minutes'],15)

    def test_auto_refresh_uses_configured_interval(self):
        self.app.auto_on.set(True)
        self.app.last_refresh=(datetime.now()-timedelta(minutes=25)).strftime('%d.%m.%Y %H:%M')
        self.app.last_auto_attempt = m.time.monotonic() - 4000
        self.app.settings['refresh_minutes']=45
        with patch.object(self.app,'start_refresh') as refresh:
            self.app.auto_refresh_tick()
            refresh.assert_not_called()
            self.app.settings['refresh_minutes']=15
            self.app.auto_refresh_tick()
            refresh.assert_called_once()

    def test_failed_refresh_is_throttled(self):
        self.app.auto_on.set(True)
        self.app.last_refresh=(datetime.now()-timedelta(minutes=60)).strftime('%d.%m.%Y %H:%M')
        self.app.last_auto_attempt = m.time.monotonic()
        with patch.object(self.app,'start_refresh') as refresh:
            self.app.auto_refresh_tick()
            refresh.assert_not_called()
            self.app.last_auto_attempt -= 20*60
            self.app.auto_refresh_tick()
            refresh.assert_called_once()

    def test_country_option_affects_only_automatic_checks(self):
        one=m.make_record('http','8.8.8.8',8080,'US')
        two=m.make_record('http','1.1.1.1',8080,'AU')
        self.app.records={r['key']:r for r in [one,two]}
        self.app.update_countries()
        self.app.country_var.set('US — United States')
        self.assertEqual(len(self.app.candidates(country_filter=True)),1)
        self.assertEqual(len(self.app.candidates(country_filter=False)),2)

    def test_timeout_worker_is_applied_to_verification(self):
        r=m.make_record('http','8.8.8.8',8080)
        with patch.object(m,'verify_proxy',return_value=('Online',100)) as verify:
            self.app.check_worker([r],workers=2,timeout=4)
            verify.assert_called_once_with(r,4)
        self.assertEqual(self.app.events.get_nowait()[0],'checked')
        self.assertEqual(self.app.events.get_nowait()[0],'check_done')

    def test_broken_settings_defaults_without_crash(self):
        (self.tmp/'settings.json').write_text('{invalid')
        self.app.exit_app()
        self.root=tk.Tk()
        self.app=m.App(self.root)
        self.assertEqual(self.app.settings,m.DEFAULT_SETTINGS)
        self.assertIn('Could not load settings',self.app.message.cget('text'))


if __name__=='__main__':
    unittest.main()
