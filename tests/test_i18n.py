import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from marsdesk.config import AppSettings, SettingsStore
from marsdesk.i18n import translate, present, catalog
from marsdesk.service import DeskService
from marsdesk.webapp import DesktopBridge, build_html
from marsdesk.updates import RELEASES_URL
from marsdesk import __version__


class TranslationTests(unittest.TestCase):
    def test_settings_migrate_and_round_trip(self):
        with tempfile.TemporaryDirectory() as folder:
            store=SettingsStore(Path(folder)/'settings.json')
            self.assertEqual(store.load().language,'zh-CN')
            settings=AppSettings(language='en',check_updates=False)
            store.save(settings);restored=store.load()
            self.assertEqual(restored.language,'en');self.assertFalse(restored.check_updates)
            store.path.write_text(json.dumps(dict(version=1,settings=dict(language='untrusted'))),'utf8')
            self.assertEqual(store.load().language,'zh-CN')

    def test_presentation_preserves_names_paths_ids_and_state(self):
        raw={'name':'打印完成.goo','model':'选择打印机定制','board_id':'空闲','state':'queued',
             'files':[{'name':'内置存储.goo','source':'内置存储'}],
             'label':'等待设备空闲','message':'已连接 我的机器'}
        result=present(raw,'en')
        self.assertEqual(result['name'],raw['name']);self.assertEqual(result['model'],raw['model'])
        self.assertEqual(result['board_id'],'空闲');self.assertEqual(result['state'],'queued')
        self.assertEqual(result['files'][0],dict(name='内置存储.goo',source='Internal storage'))
        self.assertEqual(result['message'],'Connected to 我的机器')
        self.assertEqual(raw['label'],'等待设备空闲')
        self.assertEqual(translate('从打印机永久删除 大肥鱼.goo？此操作无法撤销。','en'),
                         'Permanently delete 大肥鱼.goo from the printer? This cannot be undone.')
        self.assertEqual(translate('SMB 认证失败（Windows 错误 5）','en'),'SMB authentication failed (Windows error 5)')

    def test_catalog_placeholders_and_html_structure_match(self):
        ui=json.loads(Path('src/marsdesk/web/en.json').read_text('utf8'))
        for source,target in {**catalog(),**ui}.items():
            with self.subTest(source=source):
                self.assertTrue(target.strip())
                self.assertEqual(sorted(re.findall(r'\{\d+\}',source)),sorted(re.findall(r'\{\d+\}',target)))
                if '<div' in source or '<td' in source:
                    self.assertEqual(re.findall(r'<[^>]+>',source),re.findall(r'<[^>]+>',target))

    def test_language_does_not_restart_service_or_enable_monitoring(self):
        with tempfile.TemporaryDirectory() as folder:
            store=SettingsStore(Path(folder)/'settings.json')
            service=DeskService(start_workers=False,settings_store=store,profiles=Mock())
            self.addCleanup(service.close)
            bridge=DesktopBridge(service);bridge._window=Mock()
            before=service.snapshot()['revision']
            self.assertTrue(bridge.dispatch('preferences',dict(language='en',check_updates=False))['ok'])
            snapshot=bridge.dispatch('snapshot')['data']
            self.assertEqual(snapshot['language'],'en');self.assertGreater(snapshot['revision'],before)
            self.assertFalse(snapshot['monitoring']);self.assertFalse(snapshot['check_updates'])
            self.assertEqual(service._settings.language,'en')
            with patch('webbrowser.open',return_value=True) as opened:
                bridge.dispatch('open_release',dict(url='https://evil.invalid'))
                opened.assert_called_once_with(RELEASES_URL)
            service.close()

    def test_build_contains_local_catalog_and_no_external_scripts(self):
        html=build_html(language='en')
        self.assertIn('"language": "en"',html)
        self.assertIn('LayerDockI18n',html)
        self.assertNotIn('/*__SCRIPT__*/',html)
        self.assertNotIn('<script src=',html)

    def test_version_agrees_with_packaging_and_windows(self):
        import tomllib
        metadata=tomllib.loads(Path('pyproject.toml').read_text('utf8'))
        self.assertEqual(metadata['tool']['setuptools']['dynamic']['version']['attr'],'marsdesk.__version__')
        resource=Path('windows-version.txt').read_text('utf8')
        self.assertIn("StringStruct('ProductVersion', '"+__version__+"')",resource)
        self.assertIn('filevers=('+', '.join(__version__.split('.'))+', 0)',resource)

    def test_english_native_confirmation_retains_unicode_filename(self):
        from test_web_service import WebServiceTests
        fixture=WebServiceTests();fixture.setUp()
        self.addCleanup(fixture.service.close)
        fixture.service._settings.language='en'
        ident=fixture.load_file()
        bridge=DesktopBridge(fixture.service);bridge._window=Mock()
        bridge._window.create_confirmation_dialog.return_value=False
        self.assertFalse(bridge.dispatch('control',dict(action='start',id=ident,confirmed=True))['data'])
        title,message=bridge._window.create_confirmation_dialog.call_args.args
        self.assertEqual(title,'Print control')
        self.assertIn('Slice: 模型.goo',message)
        self.assertIn('Printer: 192.168.20.19',message)
        fixture.client.start_print.assert_not_called()
