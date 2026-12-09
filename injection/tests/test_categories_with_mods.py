import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from injection.mods.storage import ModStorageService


class CategoriesWithModsTests(unittest.TestCase):
    """Manage Mods only offers the categories that have a mod added"""

    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name)
        self.service = ModStorageService(self.root / 'mods')

    def _archive(self, name):
        archive = self.root / name
        with zipfile.ZipFile(archive, 'w') as zf:
            zf.writestr('WAD/Asset.wad.client', b'data')
        return archive

    def test_no_mods_means_no_categories(self):
        self.assertEqual(self.service.categories_with_mods(), [])

    def test_lists_categories_in_menu_order(self):
        self.service.import_category_mod_file('vfx', self._archive('Sparkles.fantome'))
        self.service.import_category_mod_file('maps', self._archive('Summoner Rift.fantome'))
        self.service.import_mod_file(81, self._archive('Arcane Ezreal.fantome'), [81020])

        self.assertEqual(self.service.categories_with_mods(), ['skins', 'maps', 'vfx'])

    def test_a_category_leaves_once_its_last_mod_is_deleted(self):
        self.service.import_category_mod_file('maps', self._archive('Summoner Rift.fantome'))
        self.service.delete_category_mod('maps', 'Summoner Rift')

        self.assertEqual(self.service.categories_with_mods(), [])

    def test_an_empty_champion_folder_is_not_a_skin_mod(self):
        self.service.get_champion_dir(81).mkdir(parents=True)

        self.assertEqual(self.service.categories_with_mods(), [])

    def test_a_mod_only_ltk_manager_held_does_not_count(self):
        """Rose 1.5.10 and older kept no file of it: the user adds it again"""
        ezreal = self.service.get_champion_dir(81)
        ezreal.mkdir(parents=True)
        for manifest, mod in (
            (ezreal / ModStorageService.TARGET_METADATA, {'name': 'Arcane Ezreal', 'targets': [81020]}),
            (self.service.mods_root / 'vfx' / ModStorageService.CATEGORY_METADATA, {'name': 'Sparkles', 'path': 'Sparkles'}),
        ):
            mod['ltkId'] = '5e9b2219-f49f-4cf1-bc7e-774fb43e1349'
            manifest.write_text(json.dumps({'version': 1, 'mods': {mod['name']: mod}}), encoding='utf-8')

        self.assertEqual(self.service.categories_with_mods(), [])


if __name__ == '__main__':
    unittest.main()
