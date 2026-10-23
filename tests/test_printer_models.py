import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from marsdesk import printer_models


class PrinterModelTests(unittest.TestCase):
    def test_normalization_preserves_model_distinctions(self):
        self.assertEqual(printer_models.normalize_model_name(' ＥＬＥＧＯＯ Mars-4_ULTRA '), 'elegoomars4ultra')
        self.assertNotEqual(printer_models.normalize_model_name('Mars 4'),
                            printer_models.normalize_model_name('Mars 4 Ultra'))
        self.assertEqual(printer_models.normalize_model_name(None), '')

    def test_real_brandless_alias_and_filename_alias_return_same_local_png(self):
        canonical = printer_models.lookup_model_image('ELEGOO Saturn 4 Ultra')
        self.assertTrue(canonical.startswith('data:image/png;base64,'))
        self.assertEqual(canonical, printer_models.lookup_model_image('Saturn 4 Ultra'))
        self.assertEqual(canonical, printer_models.lookup_model_image('elegoo_saturn-4-ultra'))
        self.assertTrue(base64.b64decode(canonical.partition(',')[2]).startswith(b'\x89PNG\r\n\x1a\n'))
        self.assertEqual(printer_models.lookup_model_display_name('mars 4 ultra'), 'ELEGOO Mars 4 Ultra')

    def test_unknown_models_do_not_fall_back_to_similar_model(self):
        for name in ('', None, 'default', 'Mars', 'Saturn', 'Jupiter', 'Mars 40',
                     'Mars 4 Ultra Plus', 'SATURN 4 Ultra 32K',
                     '../secret.png', 'https://example.invalid/printer.png'):
            with self.subTest(name=name):
                self.assertEqual(printer_models.lookup_model_image(name), '')
                self.assertEqual(printer_models.lookup_model_display_name(name), '')

    def test_packaged_models_have_valid_unique_assets_and_provenance(self):
        manifest = json.loads((printer_models._ASSET_DIR / 'manifest.json').read_text('utf-8'))
        keys = set()
        assets = set()
        for record in manifest['models']:
            with self.subTest(model=record['display_name']):
                self.assertNotIn(record['key'], keys)
                keys.add(record['key'])
                assets.add(record['asset'])
                self.assertRegex(record['source_sha256'], r'^[a-f0-9]{64}$')
                self.assertNotIn('/', record['source_basename'])
                self.assertEqual(record['key'], printer_models.normalize_model_name(record['display_name']))
                self.assertTrue(printer_models.lookup_model_image(record['display_name']))
        self.assertGreater(len(keys), 130)
        self.assertEqual(assets, {path.name for path in printer_models._ASSET_DIR.glob('*.png')})


class PrinterModelBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name) / 'printers'
        self.folder.mkdir()
        self.patch = patch.object(printer_models, '_ASSET_DIR', self.folder)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.addCleanup(self.clear_caches)
        self.clear_caches()
        # A tiny valid transparent PNG, independent of Pillow at runtime and in tests.
        self.png = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVQIHWP4z8DwHwAF'
                                    'AAH/iZk9HQAAAABJRU5ErkJggg==')
        (self.folder / 'known.png').write_bytes(self.png)

    @staticmethod
    def clear_caches():
        printer_models._model_index.cache_clear()
        printer_models._image_data_uri.cache_clear()

    def write_manifest(self, asset='known.png', extra=()):
        record = dict(key='brandknown', display_name='Brand Known', brand='Brand',
                      aliases=['Known'], asset=asset)
        (self.folder / 'manifest.json').write_text(
            json.dumps(dict(schema_version=1, models=[record, *extra])), encoding='utf-8')
        self.clear_caches()

    def test_rejects_path_traversal_absolute_paths_urls_and_ntfs_streams(self):
        outside = self.folder.parent / 'outside.png'
        outside.write_bytes(self.png)
        for asset in ('../outside.png', r'..\outside.png', str(outside), '/outside.png',
                      'C:/outside.png', r'C:\outside.png', '//server/share/outside.png',
                      'https://example.invalid/p.png', 'known.png:secret', './known.png',
                      'nested/known.png', 'known.svg', 'known.png\x00'):
            with self.subTest(asset=asset):
                self.write_manifest(asset)
                self.assertEqual(printer_models.lookup_model_image('Known'), '')

    def test_rejects_symlink_escaping_resource_directory(self):
        outside = self.folder.parent / 'outside.png'
        outside.write_bytes(self.png)
        link = self.folder / 'escape.png'
        try:
            link.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest('Creating a symlink is not permitted on this system')
        self.write_manifest('escape.png')
        self.assertEqual(printer_models.lookup_model_image('Known'), '')

    def test_ambiguous_short_name_requires_brand(self):
        other = dict(key='otherknown', display_name='Other Known', brand='Other',
                     aliases=['Known'], asset='known.png')
        self.write_manifest(extra=[other])
        self.assertEqual(printer_models.lookup_model_image('Known'), '')
        self.assertTrue(printer_models.lookup_model_image('Brand Known'))
        self.assertTrue(printer_models.lookup_model_image('Other Known'))

    def test_missing_and_invalid_resources_fail_closed(self):
        self.assertEqual(printer_models.lookup_model_image('Known'), '')
        for content in (b'{', b'[]', b'null', b'{"schema_version": 1, "models": {}}', b'\xff'):
            (self.folder / 'manifest.json').write_bytes(content)
            self.clear_caches()
            self.assertEqual(printer_models.lookup_model_image('Known'), '')
        self.write_manifest()
        (self.folder / 'known.png').write_text('<svg onload="alert(1)"/>', encoding='utf-8')
        self.assertEqual(printer_models.lookup_model_image('Known'), '')

    def test_oversized_resource_is_not_embedded(self):
        self.write_manifest()
        with patch.object(printer_models, '_MAX_RESOURCE_BYTES', 512):
            (self.folder / 'known.png').write_bytes(self.png + b'x' * 512)
            self.assertEqual(printer_models.lookup_model_image('Known'), '')


if __name__ == '__main__':
    unittest.main()
