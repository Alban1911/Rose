import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from injection.mods import manifest, storage
from injection.mods.manifest import (
    SavedMod,
    find_saved_mod,
    iter_saved_mods,
    update_saved_mod,
)
from injection.mods.mod_facts import compute_mod_hashes
from injection.mods.mod_source import RoseFile
from injection.mods.storage import ModStorageService

# Library ids of mods LTK Manager held for Rose 1.5.10 and older
MOVED_ID = "5e9b2219-f49f-4cf1-bc7e-774fb43e1349"
GONE_ID = "d6f841c7-140b-4ac2-a11c-b37e18eb8006"
NIGHT_ID = "799b6c82-8324-4394-a0cf-ddebcd16eba7"
KEPT_ID = "1beee5a2-6fe1-49e1-ba94-9d601ead2a0f"
PNG = b"\x89PNG\r\n\x1a\npreview"
LTK_FIELDS = {"ltkId", "missing", "ltkStamp"}


def make_archive(path, files=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for name, data in (files or {"WAD/Annie.wad.client": path.stem.encode("utf-8")}).items():
            archive.writestr(name, data)
    return path


def write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


class SavedModsTestCase(unittest.TestCase):
    """Annie's folder holds a custom skin, one deleted long ago and a folder
    from before archives; the maps a mod and one only LTK Manager held; the
    voiceovers, written by Rose 1.5.10, two only LTK Manager held and one it
    held whose copy is still in Rose"""

    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name)
        self.mods_root = self.root / "mods"
        self.annie = self.mods_root / "skins" / "1000"
        self.skin_archive = make_archive(self.annie / "Annie Skin.fantome")
        self.skin_hash = compute_mod_hashes(self.skin_archive)[0]
        (self.annie / "Annie Skin.png").write_bytes(PNG)
        (self.annie / "Old Folder" / "WAD").mkdir(parents=True)
        (self.annie / "Old Folder" / "WAD" / "Annie.wad.client").write_bytes(b"old")
        self.dropped_by_hand_unregistered = make_archive(self.annie / "Dropped.fantome")
        self.write_annie_manifest()
        self.maps = self.mods_root / "maps"
        make_archive(self.maps / "Rift.fantome")
        make_archive(self.maps / "Stray.fantome")
        write_json(self.maps / manifest.CATEGORY_METADATA, {"version": 1, "category": "maps", "mods": {
            "Rift": {"name": "Rift", "path": "Rift", "displayName": "Summoner's Rift"},
            "Night": {"name": "Night", "path": "Night", "ltkId": NIGHT_ID},
        }})
        self.voiceover = self.mods_root / "voiceover"
        self.kept_vo = make_archive(self.voiceover / "Kept VO.fantome")
        self.write_voiceover_manifest()
        manifest._unreadable_manifests_logged.clear()

    def write_annie_manifest(self, targets=(), **extra_mods):
        mods = {
            self.skin_hash: {"name": "Annie Skin", "folderHash": self.skin_hash, "wadHashes": {},
                             "targets": [1001], "displayName": "Pending!"},
            "Deleted Skin": {"name": "Deleted Skin", "targets": [1004]},
            "Old Folder": {"name": "Old Folder", "targets": [1005]},
            **extra_mods,
        }
        write_json(self.annie / manifest.TARGET_METADATA,
                   {"version": 1, "championId": 1, "targets": list(targets), "mods": mods})

    def write_voiceover_manifest(self, **extra_mods):
        write_json(self.voiceover / manifest.CATEGORY_METADATA, {
            "version": 1, "category": "voiceover", "pendingRemovals": [GONE_ID],
            "mods": {
                "Moved VO": {"name": "Moved VO", "path": "Moved VO", "ltkId": MOVED_ID, "updatedAt": 1234.5,
                             "shipsLanguageTable": False, "ltkStamp": [1, 2]},
                "Gone VO": {"name": "Gone VO", "path": "Gone VO", "ltkId": GONE_ID, "missing": True},
                "Kept VO": {"name": "Kept VO", "path": "Kept VO", "ltkId": KEPT_ID, "missing": False,
                            "shipsLanguageTable": True, "displayName": "Kept!"},
                **extra_mods,
            },
        })

    def annie_mods(self):
        return {mod.name: mod for mod in iter_saved_mods(self.mods_root, "skins", champion_id=1)}

    def voiceovers(self):
        return {mod.name: mod for mod in iter_saved_mods(self.mods_root, "voiceover")}

    def manifest_root(self, directory):
        name = manifest.TARGET_METADATA if directory.parent.name == "skins" else manifest.CATEGORY_METADATA
        return json.loads((directory / name).read_text(encoding="utf-8"))

    def entry(self, directory, key):
        return self.manifest_root(directory)["mods"].get(key)


class ListingTests(SavedModsTestCase):
    def test_a_custom_skin_is_rose_s_file(self):
        mods = self.annie_mods()

        self.assertEqual(sorted(mods), ["Annie Skin", "Old Folder"])
        skin = mods["Annie Skin"]
        self.assertTrue(skin.available)
        self.assertEqual(skin.rose_copy, self.skin_archive)
        self.assertEqual(skin.key, self.skin_hash)
        self.assertEqual(skin.display_name, "Pending!")
        self.assertEqual(skin.target_skin_ids, (1001,))
        self.assertEqual(skin.source, RoseFile(self.skin_archive, "Annie Skin"))

    def test_the_identity_is_the_archive_path_unless_a_folder_is_stored(self):
        mods = {**self.annie_mods(), **self.voiceovers()}

        self.assertEqual(mods["Annie Skin"].identity, "skins/1000/Annie Skin.fantome")
        self.assertEqual(mods["Kept VO"].identity, "voiceover/Kept VO.fantome")
        self.assertEqual(mods["Kept VO"].path(self.mods_root), self.kept_vo)
        self.assertEqual(mods["Old Folder"].identity, "skins/1000/Old Folder")
        self.assertEqual(mods["Old Folder"].source, RoseFile(self.annie / "Old Folder", "Old Folder"))

    def test_images_and_descriptions_sit_beside_the_manifest_under_the_mods_name(self):
        rift = find_saved_mod(self.mods_root, "maps/Rift")

        self.assertIsNone(rift.own_folder)
        self.assertEqual(rift.sidecar(".png"), self.maps / "Rift.png")
        self.assertEqual(rift.sidecar(".txt"), self.maps / "Rift.txt")

    def test_a_skin_folder_holds_its_own_image(self):
        folder = self.annie_mods()["Old Folder"]

        self.assertEqual(folder.own_folder, self.annie / "Old Folder")
        self.assertEqual(folder.image_paths()[0], self.annie / "Old Folder" / "META" / "image.png")

    def test_a_file_nobody_registered_needs_default_targets(self):
        self.assertNotIn("Dropped", self.annie_mods())

        self.write_annie_manifest(targets=[1001])
        dropped = self.annie_mods()["Dropped"]

        self.assertEqual(dropped.key, "")
        self.assertTrue(dropped.available)
        self.assertEqual(dropped.target_skin_ids, (1001,))

    def test_a_legacy_per_skin_folder_targets_its_skin(self):
        make_archive(self.mods_root / "skins" / "1007" / "Legacy Mod.fantome")

        legacy = self.annie_mods()["Legacy Mod"]

        self.assertEqual(legacy.identity, "skins/1007/Legacy Mod.fantome")
        self.assertEqual(legacy.target_skin_ids, (1007,))

    def test_a_category_lists_only_the_mods_it_registered(self):
        maps = {mod.name: mod for mod in iter_saved_mods(self.mods_root, "maps")}

        self.assertEqual(sorted(maps), ["Rift"])
        self.assertEqual(maps["Rift"].display_name, "Summoner's Rift")
        self.assertEqual(maps["Rift"].identity, "maps/Rift.fantome")
        self.assertEqual(maps["Rift"].target_skin_ids, ())

    def test_every_kind_is_listed_without_a_filter(self):
        kinds = {mod.kind for mod in iter_saved_mods(self.mods_root)}

        self.assertEqual(kinds, {"skins", "maps", "voiceover"})
        self.assertEqual(iter_saved_mods(self.mods_root, "skins", champion_id=2), [])
        self.assertEqual(iter_saved_mods(self.mods_root, "not a category"), [])

    def test_a_renamed_file_is_still_matched_by_its_content(self):
        self.skin_archive.rename(self.annie / "Renamed.fantome")

        mods = self.annie_mods()

        self.assertNotIn("Annie Skin", mods)
        self.assertEqual(mods["Renamed"].key, self.skin_hash)
        self.assertEqual(mods["Renamed"].display_name, "Pending!")

    def test_one_mod_per_name_the_first_entry(self):
        maps = self.manifest_root(self.maps)
        maps["mods"]["dup-key"] = {"name": "Rift", "path": "Rift", "displayName": "Another"}
        write_json(self.maps / manifest.CATEGORY_METADATA, maps)

        rifts = [mod for mod in iter_saved_mods(self.mods_root, "maps") if mod.name == "Rift"]

        self.assertEqual(len(rifts), 1)
        self.assertEqual(rifts[0].display_name, "Summoner's Rift")

    def test_reading_creates_nothing(self):
        missing = self.root / "no mods"

        self.assertEqual(iter_saved_mods(missing), [])
        self.assertIsNone(find_saved_mod(missing, "maps/Rift"))
        self.assertFalse(missing.exists())

    def test_an_unreadable_manifest_lists_nothing_and_says_so_once(self):
        (self.maps / manifest.CATEGORY_METADATA).write_text("{broken", encoding="utf-8")

        with self.assertLogs(level="WARNING") as logs:
            for _ in range(3):
                self.assertEqual(iter_saved_mods(self.mods_root, "maps"), [])
        self.assertEqual(len(logs.output), 1)


class FindTests(SavedModsTestCase):
    def test_either_identity_finds_the_mod_as_windows_compares_paths(self):
        folder_it_was_before_archives = ("skins/1000/annie skin", "Annie Skin")
        archive_it_will_become = ("skins/1000/Old Folder.fantome", "Old Folder")
        for wanted, name in (
            ("skins/1000/Annie Skin.fantome", "Annie Skin"),
            ("SKINS\\1000\\Annie Skin.fantome", "Annie Skin"),
            folder_it_was_before_archives,
            ("skins/1000/Old Folder", "Old Folder"),
            archive_it_will_become,
            ("VOICEOVER\\Kept VO.fantome", "Kept VO"),
            ("voiceover/kept vo", "Kept VO"),
            ("maps/Rift.fantome", "Rift"),
            (str(self.maps / "Rift.fantome"), "Rift"),
        ):
            with self.subTest(wanted=wanted):
                found = find_saved_mod(self.mods_root, wanted)
                self.assertIsNotNone(found)
                self.assertEqual(found.name, name)

    def test_anything_else_finds_nothing(self):
        for wanted in ("", None, "skins/1000/Deleted Skin", "voiceover/../voiceover/Kept VO", "maps/Stray",
                       "maps/Night", "voiceover/Moved VO.fantome", "skins/1000", "fonts/Rift",
                       str(self.root / "elsewhere" / "Rift.fantome")):
            with self.subTest(wanted=wanted):
                self.assertIsNone(find_saved_mod(self.mods_root, wanted))


class UpdateTests(SavedModsTestCase):
    def test_fields_merge_into_the_entry(self):
        self.assertTrue(update_saved_mod(self.mods_root, "skins/1000/Annie Skin.fantome", displayName="Again!",
                                         sourceHash="ab" * 32))

        entry = self.entry(self.annie, self.skin_hash)
        self.assertEqual(entry["displayName"], "Again!")
        self.assertEqual(entry["sourceHash"], "ab" * 32)
        self.assertEqual(entry["folderHash"], self.skin_hash)
        self.assertEqual(entry["targets"], [1001])
        self.assertEqual(self.entry(self.annie, "Old Folder"), {"name": "Old Folder", "targets": [1005]},
                         "the others stay")

    def test_none_removes_a_key(self):
        update_saved_mod(self.mods_root, "maps/Rift.fantome", displayName=None)

        self.assertNotIn("displayName", self.entry(self.maps, "Rift"))
        self.assertIsNone(find_saved_mod(self.mods_root, "maps/Rift").display_name)

    def test_a_file_nobody_registered_gets_its_entry_with_its_targets(self):
        self.write_annie_manifest(targets=[1001])

        self.assertTrue(update_saved_mod(self.mods_root, "skins/1000/Dropped.fantome", displayName="Dropped!"))

        self.assertEqual(self.entry(self.annie, "Dropped"),
                         {"name": "Dropped", "targets": [1001], "displayName": "Dropped!"})
        self.assertEqual(find_saved_mod(self.mods_root, "skins/1000/Dropped").key, "Dropped")

    def test_a_legacy_per_skin_folder_gets_its_manifest(self):
        legacy = self.mods_root / "skins" / "1007"
        make_archive(legacy / "Legacy Mod.fantome")

        self.assertTrue(update_saved_mod(self.mods_root, "skins/1007/Legacy Mod.fantome", displayName="Legacy!"))

        payload = json.loads((legacy / manifest.TARGET_METADATA).read_text(encoding="utf-8"))
        self.assertEqual(payload, {"version": 1, "championId": 1, "targets": [1007], "mods": {
            "Legacy Mod": {"name": "Legacy Mod", "targets": [1007], "displayName": "Legacy!"}}})

    def test_a_category_entry_keeps_its_path(self):
        self.assertTrue(update_saved_mod(self.mods_root, "maps/Rift", displayName="Rift!"))

        self.assertEqual(self.entry(self.maps, "Rift"), {"name": "Rift", "path": "Rift", "displayName": "Rift!"})

    def test_an_unreadable_manifest_is_left_unchanged(self):
        legacy = self.mods_root / "skins" / "1007"
        make_archive(legacy / "Legacy Mod.fantome")
        broken = legacy / manifest.TARGET_METADATA
        broken.write_text('{"version": 1, "mods": {"Other": ', encoding="utf-8")

        with self.assertLogs(level="WARNING"):
            self.assertFalse(update_saved_mod(self.mods_root, "skins/1007/Legacy Mod.fantome", displayName="Legacy!"))

        self.assertEqual(broken.read_text(encoding="utf-8"), '{"version": 1, "mods": {"Other": ')

    def test_a_mod_that_is_not_listed_is_not_written(self):
        before = (self.annie / manifest.TARGET_METADATA).read_text(encoding="utf-8")

        self.assertFalse(update_saved_mod(self.mods_root, "skins/1000/Deleted Skin", displayName="Back!"))
        self.assertEqual((self.annie / manifest.TARGET_METADATA).read_text(encoding="utf-8"), before)


class RemovalTests(SavedModsTestCase):
    def test_a_deleted_mods_entry_is_removed(self):
        self.assertTrue(manifest.remove_saved_mod(self.mods_root, self.annie_mods()["Annie Skin"]))

        self.assertNotIn(self.skin_hash, self.manifest_root(self.annie)["mods"])
        self.assertIn("Old Folder", self.manifest_root(self.annie)["mods"], "the others stay")

    def test_every_entry_under_its_name_goes(self):
        maps = self.manifest_root(self.maps)
        maps["mods"]["dup-key"] = {"name": "Rift", "path": "Rift"}
        write_json(self.maps / manifest.CATEGORY_METADATA, maps)

        self.assertTrue(manifest.remove_saved_mod(self.mods_root, find_saved_mod(self.mods_root, "maps/Rift")))

        self.assertEqual(sorted(self.manifest_root(self.maps)["mods"]), ["Night"])

    def test_a_failed_write_leaves_the_entry(self):
        with patch.object(manifest, "_write_manifest", side_effect=OSError("disk full")), \
                self.assertRaises(OSError):
            manifest.remove_saved_mod(self.mods_root, self.voiceovers()["Kept VO"])

        self.assertIn("Kept VO", self.voiceovers())


class OlderRoseManifestTests(SavedModsTestCase):
    """Manifests Rose 1.5.10 and older wrote while a category's mods moved
    into LTK Manager's library: a mod only LTK Manager held is not migrated
    (the user adds it again); one whose file is still in Rose is Rose's own"""

    def test_a_mod_only_ltk_manager_held_is_not_listed(self):
        self.assertEqual(sorted(self.voiceovers()), ["Kept VO"])
        self.assertIsNone(find_saved_mod(self.mods_root, "voiceover/Moved VO.fantome"))
        self.assertIsNone(find_saved_mod(self.mods_root, "voiceover/Gone VO"))
        self.assertNotIn("Night", {mod.name for mod in iter_saved_mods(self.mods_root, "maps")})

    def test_a_mod_whose_file_is_in_rose_is_kept_without_its_ltk_fields(self):
        kept = self.voiceovers()["Kept VO"]

        self.assertTrue(kept.available)
        self.assertEqual(kept.source, RoseFile(self.kept_vo, "Kept VO"))
        self.assertEqual(kept.display_name, "Kept!")
        self.assertFalse(LTK_FIELDS & set(kept.metadata))

    def test_its_listing_says_nothing_of_ltk_manager(self):
        (listed,) = ModStorageService(self.mods_root).list_mods_for_category("voiceover")

        self.assertEqual((listed["name"], listed["missing"]), ("Kept VO", False))
        self.assertFalse({"ltkId", "ltkStamp", "pending", "facts"} & set(listed))

    def test_a_write_drops_the_ltk_fields(self):
        self.assertTrue(update_saved_mod(self.mods_root, "voiceover/Kept VO", displayName="Mine"))

        payload = self.manifest_root(self.voiceover)
        self.assertNotIn("pendingRemovals", payload)
        for key, entry in payload["mods"].items():
            self.assertFalse(LTK_FIELDS & set(entry), key)
        self.assertEqual(payload["mods"]["Kept VO"],
                         {"name": "Kept VO", "path": "Kept VO", "shipsLanguageTable": True, "displayName": "Mine"})

    def test_a_mod_added_again_takes_its_old_entrys_name(self):
        source = make_archive(self.root / "picked" / "Moved VO.fantome", {"META/info.json": b"{}"})

        added = ModStorageService(self.mods_root).import_category_mod_file("voiceover", source)

        self.assertEqual(added.name, "Moved VO")
        entry = self.entry(self.voiceover, "Moved VO")
        self.assertFalse(LTK_FIELDS & set(entry))
        self.assertNotIn("shipsLanguageTable", entry)
        self.assertEqual(find_saved_mod(self.mods_root, "voiceover/Moved VO.fantome").rose_copy,
                         self.voiceover / "Moved VO.fantome")

    def test_an_unknown_old_field_still_loads(self):
        self.write_voiceover_manifest(**{"Odd": {"name": "Odd", "path": "Odd", "ltkId": "not-an-id",
                                                 "shipsLanguageTable": "yes", "missing": "?"}})
        make_archive(self.voiceover / "Odd.fantome")

        self.assertEqual(sorted(self.voiceovers()), ["Kept VO", "Odd"])


class SourceTests(unittest.TestCase):
    def test_a_file_is_available_while_it_is_there(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            existing = Path(temp_dir) / "Rift.fantome"
            existing.write_bytes(b"map")
            gone = RoseFile.at(Path(temp_dir) / "Gone.fantome")

            self.assertTrue(RoseFile.at(existing).available)
            self.assertEqual(RoseFile.at(existing).linked_name, "Rift")
            self.assertEqual(RoseFile.at(existing).plugin_fields(), {"missing": False})
            self.assertFalse(gone.available)
            self.assertEqual(gone.plugin_fields(), {"missing": True})
            self.assertIsNone(gone.put(Path(temp_dir) / "mods"))


class StorageDelegationTests(SavedModsTestCase):
    def setUp(self):
        super().setUp()
        self.service = ModStorageService(self.mods_root)

    def test_the_storage_shares_the_writers_lock_and_names(self):
        self.assertIs(storage.MANIFEST_WRITERS_LOCK, manifest.MANIFEST_WRITERS_LOCK)
        self.assertEqual(manifest.MOD_CATEGORIES, ModStorageService.MOD_CATEGORIES)
        self.assertEqual(manifest.SKINS, ModStorageService.CATEGORY_SKINS)
        self.assertEqual((manifest.TARGET_METADATA, manifest.LEGACY_TARGET_METADATA, manifest.CATEGORY_METADATA),
                         (ModStorageService.TARGET_METADATA, ModStorageService.LEGACY_TARGET_METADATA,
                          ModStorageService.CATEGORY_METADATA))
        self.assertEqual(manifest.ARCHIVE_SUFFIX, ModStorageService.ARCHIVE_SUFFIX)

    def test_the_storage_lists_through_the_manifests(self):
        self.assertEqual(len(self.service.saved_mods()), len(iter_saved_mods(self.mods_root)))
        self.assertEqual(self.service.saved_mod("maps/Rift").rose_copy, self.maps / "Rift.fantome")
        self.assertIsNone(self.service.saved_mod("maps/Night"))
        self.assertIsInstance(self.service.saved_mods("maps")[0], SavedMod)


if __name__ == "__main__":
    unittest.main()
