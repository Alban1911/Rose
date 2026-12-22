import asyncio
import json
import os
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from party.core import party_storage
from party.core.party_manager import PartyManager
from party.discovery import custom_mods
from party.discovery.lobby_matcher import LobbyMatcher
from party.discovery.skin_collector import PartySkinData, SkinCollector
from party.integration.injection_hook import PartyInjectionHook
from injection.mods.mod_facts import compute_mod_hashes
from injection.mods.mod_files import ModFiles
from party.protocol.token_codec import PartyToken, create_token


def make_state(**overrides):
    state = SimpleNamespace(
        phase="ChampSelect",
        locked_champ_id=103,
        hovered_champ_id=None,
        last_hovered_skin_id=103001,
        selected_chroma_id=None,
        selected_custom_mod=None,
        historic_mode_active=False,
        historic_skin_id=None,
        random_mode_active=False,
        random_skin_id=None,
    )
    state.__dict__.update(overrides)
    return state


def member(summoner_id, name, champion_id=None, skin_id=None, **skin_fields):
    skin = None
    if champion_id is not None:
        skin = {"champion_id": champion_id, "skin_id": skin_id, **skin_fields}
    return {
        "summoner_id": summoner_id,
        "summoner_name": name,
        "member_key": f"{summoner_id:064x}",
        "skin": skin,
    }


class TokenTests(unittest.TestCase):
    def test_old_tokens_are_accepted(self):
        token = create_token(summoner_id=42, encryption_key=b"k" * 32)
        token.timestamp -= 7 * 24 * 3600

        decoded = PartyToken.decode(token.encode())

        self.assertEqual(decoded.summoner_id, 42)
        self.assertEqual(decoded.encryption_key, b"k" * 32)


class PartyStorageTests(unittest.TestCase):
    def test_key_is_kept_per_summoner(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(party_storage, "get_user_data_dir", return_value=Path(temp_dir)):
                first = party_storage.load_party_key(1)
                again = party_storage.load_party_key(1)
                other = party_storage.load_party_key(2)

        self.assertEqual(len(first), 32)
        self.assertEqual(first, again)
        self.assertNotEqual(first, other)

    def test_corrupt_file_gets_a_new_key(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            (Path(temp_dir) / party_storage.PARTY_KEYS_FILE).write_text("{not json", encoding="utf-8")
            with patch.object(party_storage, "get_user_data_dir", return_value=Path(temp_dir)):
                key = party_storage.load_party_key(1)
                self.assertEqual(party_storage.load_party_key(1), key)

    def test_party_identity_is_persistent_and_separate_from_the_invitation(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(party_storage, "get_user_data_dir", return_value=Path(temp_dir)):
                invitation = party_storage.load_party_key(1)
                identity = party_storage.load_party_identity_key(1)
                self.assertEqual(party_storage.load_party_identity_key(1), identity)
                self.assertNotEqual(party_storage.load_party_identity_key(2), identity)
                self.assertNotEqual(invitation, identity)
                self.assertEqual(party_storage.load_party_key(1), invitation)

    def test_a_corrupt_identity_is_replaced(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / party_storage.PARTY_IDENTITY_KEYS_FILE
            for content in ('{"1":"invalid"}', "{not json", '["a list"]'):
                path.write_text(content, encoding="utf-8")
                with patch.object(party_storage, "get_user_data_dir", return_value=Path(temp_dir)):
                    key = party_storage.load_party_identity_key(1)
                    self.assertEqual(len(key), party_storage.KEY_SIZE)
                    self.assertEqual(party_storage.load_party_identity_key(1), key)
                self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"1": key.hex()})

    def test_a_locked_identity_file_is_not_replaced(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / party_storage.PARTY_IDENTITY_KEYS_FILE
            path.write_text('{"1":"%s"}' % ("ab" * party_storage.KEY_SIZE), encoding="utf-8")
            with patch.object(party_storage, "get_user_data_dir", return_value=Path(temp_dir)), \
                    patch.object(Path, "read_text", side_effect=PermissionError("locked")):
                with self.assertRaisesRegex(RuntimeError, "Couldn't read"):
                    party_storage.load_party_identity_key(1)
            self.assertEqual(path.read_text(encoding="utf-8"), '{"1":"%s"}' % ("ab" * party_storage.KEY_SIZE))

    def test_an_unsaved_identity_is_still_used(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            with patch.object(party_storage, "get_user_data_dir", return_value=Path(temp_dir)), \
                    patch.object(party_storage, "write_text_atomic", side_effect=OSError("disk is full")):
                self.assertEqual(len(party_storage.load_party_identity_key(1)), party_storage.KEY_SIZE)


class CustomModsTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.mods_root = self.root / "mods"
        patcher = patch.object(custom_mods, "get_user_data_dir", return_value=self.root)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.temp_dir.cleanup)

    def _write_mod_files(self, folder: Path, wad: bytes = b"wad-bytes"):
        (folder / "WAD").mkdir(parents=True)
        (folder / "WAD" / "Ahri.wad.client").write_bytes(wad)
        (folder / "META").mkdir()
        (folder / "META" / "info.json").write_text('{"Name": "Test"}', encoding="utf-8")

    def _make_archive(self, path: Path, wad: bytes = b"wad-bytes"):
        source = self.root / f"source-{path.stem}"
        self._write_mod_files(source, wad)
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w") as archive:
            for file_path in source.rglob("*"):
                if file_path.is_file():
                    archive.write(file_path, file_path.relative_to(source).as_posix())

    def test_archive_and_extracted_folder_share_content_hash(self):
        archive = self.root / "mod.zip"
        self._make_archive(archive)
        folder = self.root / "extracted"
        self._write_mod_files(folder)

        archive_content, archive_legacy = custom_mods.mod_hashes(archive)
        folder_content, folder_legacy = custom_mods.mod_hashes(folder)

        self.assertIsNotNone(archive_content)
        self.assertEqual(archive_content, folder_content)
        self.assertEqual(len(archive_legacy), 16)
        self.assertIsNone(folder_legacy)

    def test_finds_folder_mod_by_content_and_archive_by_legacy_hash(self):
        folder = self.mods_root / "skins" / "103000" / "My Ahri"
        self._write_mod_files(folder)
        archive = self.mods_root / "skins" / "103001" / "Old Ahri.zip"
        self._make_archive(archive, wad=b"other-wad-bytes")
        content_hash, _ = custom_mods.mod_hashes(folder)
        _, legacy_hash = custom_mods.mod_hashes(archive)

        self.assertEqual(
            custom_mods.find_local_mod(103, content_hash=content_hash),
            "skins/103000/My Ahri",
        )
        self.assertEqual(
            custom_mods.find_local_mod(103, legacy_hash=legacy_hash),
            "skins/103001/Old Ahri.zip",
        )
        # Another champion's folder is never searched
        self.assertIsNone(custom_mods.find_local_mod(11, content_hash=content_hash))

    def test_preview_image_does_not_change_party_hash_and_replacement_refreshes_cache(self):
        folder = self.root / "shared mod"
        self._write_mod_files(folder)
        archive = self.root / "same mod.zip"
        with zipfile.ZipFile(archive, "w") as packed:
            for file_path in folder.rglob("*"):
                if file_path.is_file():
                    packed.write(file_path, file_path.relative_to(folder).as_posix())
        archive_hash, _ = custom_mods.mod_hashes(archive)
        folder_hash, _ = custom_mods.mod_hashes(folder)
        self.assertEqual(folder_hash, archive_hash)

        image = folder / "META" / "image.png"
        image.write_bytes(b"first preview")
        os.utime(image, ns=(1_000_000_000, 1_000_000_000))
        first_hash, _ = custom_mods.mod_hashes(folder)
        first_stamp = custom_mods._hash_cache[str(folder)][0]
        self.assertEqual(first_hash, archive_hash)

        image.write_bytes(b"replacement preview")
        os.utime(image, ns=(2_000_000_000, 2_000_000_000))
        replacement_hash, _ = custom_mods.mod_hashes(folder)
        replacement_stamp = custom_mods._hash_cache[str(folder)][0]

        self.assertEqual(replacement_hash, archive_hash)
        self.assertNotEqual(replacement_stamp, first_stamp)

    def save_mod(self, name, **entry):
        """Register a saved mod of Ahri's in her manifest"""
        manifest = self.mods_root / "skins" / "103000" / "rose_mod_targets.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        payload = json.loads(manifest.read_text(encoding="utf-8")) if manifest.exists() else {"version": 1, "mods": {}}
        payload["mods"][name] = {"name": name, "targets": [103001], **entry}
        manifest.write_text(json.dumps(payload), encoding="utf-8")

    def our_pick(self, custom_mod_path):
        manager = PartyManager(Mock(), make_state())
        selection = SimpleNamespace(champion_id=103, skin_id=103001, chroma_id=None, custom_mod_path=custom_mod_path)
        manager._skin_collector = Mock(get_my_selection=Mock(return_value=selection))
        return manager._current_skin_state()

    def test_polling_a_renamed_pending_pick_never_reads_the_whole_mod_to_match_it(self):
        """Party mode asks every second: matching a renamed file to its entry
        by content would read all of it (3.5 GB for a voiceover pack)"""
        archive = self.mods_root / "skins" / "103000" / "Renamed Ahri.zip"
        self._make_archive(archive)
        self.save_mod("Original Ahri", folderHash=compute_mod_hashes(archive)[0])

        with patch("injection.mods.manifest.compute_mod_hashes", wraps=compute_mod_hashes) as read_whole_mod:
            polls = [self.our_pick("skins/103000/Renamed Ahri.zip") for _ in range(3)]

        read_whole_mod.assert_not_called()
        self.assertEqual([poll["custom_mod_content_hash"] for poll in polls], [custom_mods.mod_hashes(archive)[0]] * 3)

    def test_a_renamed_pending_pick_saved_as_its_folder_shares_its_archive(self):
        archive = self.mods_root / "skins" / "103000" / "Renamed Ahri.fantome"
        self._make_archive(archive)
        self.save_mod("Original Ahri", folderHash=compute_mod_hashes(archive)[0])

        state = self.our_pick("skins/103000/Renamed Ahri")

        self.assertEqual(state["custom_mod_content_hash"], custom_mods.mod_hashes(archive)[0])

    def test_a_change_to_the_picked_archive_is_shared_at_the_next_poll(self):
        archive = self.mods_root / "skins" / "103000" / "Ahri.fantome"
        self._make_archive(archive)
        self.save_mod("Ahri")
        folder_an_older_rose_saved_as_the_pick = "skins/103000/Ahri"
        before = self.our_pick(folder_an_older_rose_saved_as_the_pick)

        with zipfile.ZipFile(archive, "w") as packed:
            packed.writestr("WAD/Ahri.wad.client", b"the mod's newer version")
        os.utime(archive, ns=(2_000_000_000, 2_000_000_000))
        changed = self.our_pick("skins/103000/Ahri")
        newer_hash = custom_mods._archive_content_hash(archive)
        archive.unlink()
        deleted = self.our_pick("skins/103000/Ahri")

        self.assertNotEqual(newer_hash, before["custom_mod_content_hash"])
        self.assertEqual(changed["custom_mod_content_hash"], newer_hash)
        self.assertNotIn("custom_mod_content_hash", deleted)

    def test_our_pick_of_a_pending_mod_shares_the_hashes_of_its_file(self):
        archive = self.mods_root / "skins" / "103000" / "Old Ahri.zip"
        self._make_archive(archive)
        self.save_mod("Old Ahri")

        state = self.our_pick("skins/103000/Old Ahri.zip")

        self.assertEqual((state["custom_mod_content_hash"], state["custom_mod_hash"]), custom_mods.mod_hashes(archive))

    def test_our_pick_of_a_skin_this_rose_added_shares_the_hash_of_the_file_picked(self):
        """A friend's exact copy has it, whatever Rose rewrote since: nothing is read"""
        self._make_archive(self.mods_root / "skins" / "103000" / "Ahri.fantome")
        picked = "ab" * 32
        self.save_mod("Ahri", sourceHash=picked)

        with patch.object(custom_mods, "mod_hashes", side_effect=AssertionError("hashed")):
            state = self.our_pick("skins/103000/Ahri.fantome")

        self.assertEqual((state["is_custom"], state["custom_mod_hash"]), (True, picked[:16]))
        self.assertNotIn("custom_mod_content_hash", state)

    def test_a_friends_skin_matches_one_this_rose_added_by_the_file_picked_without_reading_it(self):
        self._make_archive(self.mods_root / "skins" / "103000" / "Ahri.fantome")
        picked = "ab" * 32
        self.save_mod("Ahri", sourceHash=picked)

        with patch.object(custom_mods, "mod_hashes", side_effect=AssertionError("hashed")):
            self.assertEqual(custom_mods.find_local_mod(103, legacy_hash=picked[:16]), "skins/103000/Ahri.fantome")
            self.assertIsNone(custom_mods.find_local_mod(103, content_hash="c0ffee", legacy_hash="0" * 16))


class SkinCollectorSelectionTests(unittest.TestCase):
    def pick(self, **state):
        selection = SkinCollector(make_state(**state)).get_my_selection(1, "Me")
        if not selection:
            return None
        return selection.skin_id, selection.chroma_id, selection.custom_mod_path

    def test_hovered_skin_and_chroma(self):
        self.assertEqual(self.pick(selected_chroma_id=103004), (103001, 103004, None))
        # A chroma of another skin is ignored
        self.assertEqual(self.pick(selected_chroma_id=103104), (103001, None, None))

    def test_historic_then_random_take_priority(self):
        self.assertEqual(
            self.pick(historic_mode_active=True, historic_skin_id=103015, random_mode_active=True, random_skin_id=103020),
            (103015, None, None),
        )
        self.assertEqual(self.pick(random_mode_active=True, random_skin_id=103020), (103020, None, None))

    def test_custom_mods(self):
        self.assertEqual(
            self.pick(selected_custom_mod={"skin_id": 103001, "relative_path": "skins/103000/Mod"}),
            (103001, None, "skins/103000/Mod"),
        )
        self.assertEqual(
            self.pick(historic_mode_active=True, historic_skin_id="path:skins/103000/Mod", last_hovered_skin_id=None),
            (103000, None, "skins/103000/Mod"),
        )

    def test_custom_mod_on_another_skin_or_chroma_is_shared(self):
        # Picked on a chroma, or auto-selected for another target skin: the
        # injection applies it all the same
        for mod_skin_id in (103004, 103015):
            self.assertEqual(
                self.pick(selected_custom_mod={
                    "skin_id": mod_skin_id, "champion_id": 103, "relative_path": "skins/103000/Mod",
                }),
                (103001, None, "skins/103000/Mod"),
            )
        self.assertEqual(
            self.pick(last_hovered_skin_id=None, selected_custom_mod={
                "skin_id": 103000, "champion_id": 103, "relative_path": "skins/103000/Mod",
            }),
            (103000, None, "skins/103000/Mod"),
        )

    def test_custom_mod_of_another_champion_is_not_shared(self):
        self.assertEqual(
            self.pick(selected_custom_mod={"skin_id": 60025026, "relative_path": "skins/60025000/Mod"}),
            (103001, None, None),
        )
        self.assertEqual(
            self.pick(selected_custom_mod={
                "skin_id": 103001, "champion_id": 60025, "relative_path": "skins/60025000/Mod",
            }),
            (103001, None, None),
        )

    def test_custom_mod_auto_selected_before_freezing_is_kept(self):
        state = make_state(champ_select_generation=3)
        collector = SkinCollector(state)
        # HistoricMode off: the injection auto-selects the saved mod, then freezes
        state.selected_custom_mod = {
            "skin_id": 103001, "champion_id": 103, "relative_path": "skins/103000/Mod",
        }
        collector.freeze_my_selection(1, "Me")
        state.selected_custom_mod = None
        self.assertEqual(collector.get_my_selection(1, "Me").custom_mod_path, "skins/103000/Mod")

    def test_no_champion_no_selection(self):
        self.assertIsNone(self.pick(locked_champ_id=None))

    def test_friends_keep_the_skin_our_injection_applies(self):
        state = make_state(locked_champ_id=60025, last_hovered_skin_id=60025026, champ_select_generation=3)
        collector = SkinCollector(state)
        collector.freeze_my_selection(1, "Me")

        # Forcing the base skin: Rift Classic shows it as Morgana Classic
        state.last_hovered_skin_id = 60025301
        self.assertEqual(collector.get_my_selection(1, "Me").skin_id, 60025026)

        # Next champ select: live selection again
        state.champ_select_generation = 4
        self.assertEqual(collector.get_my_selection(1, "Me").skin_id, 60025301)


class SkinCollectorInjectionTests(unittest.TestCase):
    def collect(self, members, team_champions=None, match_champion_ids=None, my_champion_id=None):
        with patch("party.discovery.skin_collector.find_local_mod", return_value=None):
            skins = SkinCollector(make_state()).collect_relay_skins(
                members, 1, team_champions or {}, match_champion_ids, my_champion_id
            )
        return [(s.summoner_name, s.champion_id, s.skin_id) for s in skins]

    def test_only_this_match_and_one_skin_per_champion(self):
        members = [
            member(1, "Me", 103, 103001),
            member(2, "Mate", 11, 11002),
            member(3, "Other game", 22, 22003),
            member(4, "Same champ as me", 103, 103005),
            member(5, "Stale pick", 64, 64001),
            member(6, "Duplicate", 11, 11004),
            member(7, "No pick"),
        ]
        skins = self.collect(
            members,
            team_champions={2: 11, 5: 99},
            match_champion_ids={103, 11, 99, 64},
            my_champion_id=103,
        )
        self.assertEqual(skins, [("Mate", 11, 11002)])

    def test_an_opponents_skin_is_collected_too(self):
        # issue #636: a friend on the enemy team is only told apart from one
        # in a different match/lobby by match_champion_ids, which now covers
        # both teams - not from which team they're on.
        members = [member(2, "Foe", 22, 22003)]
        skins = self.collect(
            members,
            team_champions={},
            match_champion_ids={103, 22},
            my_champion_id=103,
        )
        self.assertEqual(skins, [("Foe", 22, 22003)])

    def test_everything_when_champion_select_is_unknown(self):
        members = [member(2, "A", 11, 11002), member(3, "B", 22, 22003)]
        self.assertEqual(self.collect(members), [("A", 11, 11002), ("B", 22, 22003)])

    def test_custom_mod_we_dont_have_falls_back_to_official_skin(self):
        members = [member(2, "A", 11, 11002, is_custom=True, custom_mod_content_hash="abc")]
        self.assertEqual(self.collect(members), [("A", 11, 11002)])

    def test_default_skins_are_skipped(self):
        members = [member(2, "A", 11, 11000), member(3, "B", 22, 22000, is_custom=True, custom_mod_content_hash="abc")]
        self.assertEqual(self.collect(members), [])


class LobbyMatcherTeamInfoTests(unittest.TestCase):
    """issue #636: get_team_info() must cover both teams, not just ours,
    so a party member on the enemy team isn't mistaken for one in another
    match/lobby entirely."""

    def matcher(self, session):
        lcu = Mock()
        lcu.session = session
        return LobbyMatcher(lcu, make_state())

    def test_champions_from_both_teams_are_returned(self):
        matcher = self.matcher({
            "myTeam": [{"summonerId": 1, "championId": 103}],
            "theirTeam": [{"summonerId": 2, "championId": 22}],
        })
        mapping, champions = matcher.get_team_info()
        self.assertEqual(champions, {103, 22})
        self.assertEqual(mapping, {1: 103, 2: 22})

    def test_a_hidden_enemy_summoner_id_is_left_out_of_the_mapping(self):
        matcher = self.matcher({
            "myTeam": [{"summonerId": 1, "championId": 103}],
            "theirTeam": [{"summonerId": 0, "championId": 22}],
        })
        mapping, champions = matcher.get_team_info()
        self.assertEqual(champions, {103, 22})
        self.assertEqual(mapping, {1: 103})


class MergedMembersTests(unittest.TestCase):
    def add_room(self, manager, room_key, members, **kwargs):
        relay = SimpleNamespace(room_key=room_key, members=members, connected=True, **kwargs)
        manager._relays[room_key] = relay
        manager._on_relay_members_changed(relay)
        return relay

    def test_newest_state_wins_and_removed_peers_are_hidden(self):
        manager = PartyManager(Mock(), make_state())
        manager.party_state.my_summoner_id = 1
        older = member(2, "B", 11, 11001, sent_at=100)
        newer = member(2, "B", 11, 11002, sent_at=200)
        first = self.add_room(manager, "a" * 32, [member(1, "Me"), newer])
        first.connected = False
        self.add_room(manager, "b" * 32, [older, member(3, "C", 22, 22001)])
        manager._ignored_peers = {3}

        merged = manager._merged_members()

        self.assertEqual(list(merged), [2])
        state, connected = merged[2]
        self.assertEqual(state["skin"]["skin_id"], 11002)
        self.assertTrue(connected)

    def test_a_newer_state_in_another_room_cannot_replace_a_pinned_identity(self):
        manager = PartyManager(Mock(), make_state())
        manager.party_state.my_summoner_id = 1
        known = member(2, "B", 11, 11001, sent_at=100)
        conflict = member(2, "Wrong identity", 11, 11002, sent_at=200, removed=["1"], rooms=["c" * 32])
        conflict["member_key"] = "f" * 64
        first = self.add_room(manager, "a" * 32, [known])
        first.connected = False
        self.add_room(manager, "b" * 32, [conflict])

        self.assertEqual(manager._merged_members(), {2: (known, False)})
        self.assertEqual(manager._peers_who_removed_us(), set())

    def test_a_friend_who_removed_us_is_gone_for_us_too(self):
        manager = PartyManager(Mock(), make_state())
        manager.party_state.my_summoner_id = 1
        remover = member(2, "B", 11, 11002, removed=["1"])
        self.add_room(manager, "a" * 32, [member(1, "Me"), remover])

        self.assertEqual(manager._merged_members(), {})
        self.assertEqual(manager._peers_who_removed_us(), {2})

        # Adding us back
        remover["skin"]["removed"] = []
        self.assertEqual(list(manager._merged_members()), [2])

    def test_removing_a_friend_tells_them(self):
        manager = PartyManager(Mock(), make_state())
        manager.party_state.my_summoner_id = 1
        relay = SimpleNamespace(members=[], connected=True, sent=[])

        async def send_state(state):
            relay.sent.append(state)
        relay.send_state = send_state
        manager._relays = {"a" * 32: relay}

        asyncio.run(manager.remove_peer(2))

        self.assertEqual(relay.sent[-1]["removed"], ["2"])

    def test_both_removing_each_other_then_adding_back(self):
        me = PartyManager(Mock(), make_state())
        me.party_state.my_summoner_id = 1
        me.party_state.enabled = True
        friend = member(2, "B", 11, 11002, removed=[1])  # they removed us too
        relay = self.add_room(me, "a" * 32, [member(1, "Me"), friend], sent=[], resume=Mock())

        async def send_state(state):
            relay.sent.append(state)
        relay.send_state = send_state
        asyncio.run(me.remove_peer(2))

        token = create_token(summoner_id=2, encryption_key=b"k" * 32).encode()
        with patch("party.core.party_manager.PEER_WAIT_TIMEOUT", 0.1),                 patch("party.core.party_manager.compute_room_key", return_value="a" * 32):
            ok, message = asyncio.run(me.add_peer(token))

        # Our side is undone right away; they still have to add us back
        self.assertNotIn("removed", relay.sent[-1] or {})
        self.assertFalse(ok)
        self.assertIn("removed you", message)

        friend["skin"]["removed"] = []  # they paste our token
        self.assertEqual(list(me._merged_members()), [2])


class FakeSocket:
    """Records what the relay sends; yields the room messages given."""

    def __init__(self, incoming=()):
        self.sent = []
        self._incoming = list(incoming)

    async def send(self, message):
        self.sent.append(message)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._incoming:
            raise StopAsyncIteration
        return self._incoming.pop(0)


class RelayQuietWhenAloneTests(unittest.TestCase):
    """Every message wakes the room on the relay, which the relay pays for:
    our state only goes out when someone else is there to get it."""

    def setUp(self):
        from party.network.ws_relay import PartyRelay
        self.relay = PartyRelay("a" * 32, 1, "Me", b"k" * 32)
        self.socket = FakeSocket()
        self.relay._ws = self.socket
        self.relay._connected = True

    def skins_sent(self):
        import json
        return [json.loads(m)["skin"] for m in self.socket.sent if json.loads(m)["type"] == "skin"]

    def test_alone_in_the_room_nothing_is_sent(self):
        self.relay.members = [member(1, "Me")]
        asyncio.run(self.relay.send_state({"skin_id": 103001}))
        self.assertEqual(self.skins_sent(), [])

    def test_a_friend_joining_gets_our_state(self):
        import json
        self.relay.members = [member(1, "Me")]
        asyncio.run(self.relay.send_state({"skin_id": 103001}))
        self.socket._incoming = [json.dumps({"type": "members", "members": [member(1, "Me"), member(2, "B")]})]

        asyncio.run(self.relay._receive(self.socket))

        self.assertEqual(self.skins_sent(), [{"skin_id": 103001}])

    def test_the_same_state_is_not_sent_twice(self):
        self.relay.members = [member(1, "Me"), member(2, "B")]
        asyncio.run(self.relay.send_state({"skin_id": 103001}))
        asyncio.run(self.relay.send_state({"skin_id": 103001}))
        asyncio.run(self.relay.send_state({"skin_id": 103002}))
        self.assertEqual(self.skins_sent(), [{"skin_id": 103001}, {"skin_id": 103002}])

    def test_a_new_connection_gets_our_state_again(self):
        self.relay.members = [member(1, "Me"), member(2, "B")]
        asyncio.run(self.relay.send_state({"skin_id": 103001}))
        self.relay._sent_state = None  # what _open does on a new connection
        asyncio.run(self.relay._deliver_state())
        self.assertEqual(self.skins_sent(), [{"skin_id": 103001}, {"skin_id": 103001}])


class RelayReconnectTests(unittest.TestCase):
    """Every connection wakes the room on the relay, which the relay pays for:
    reconnecting stops instead of looping, until the party needs the room again."""

    def setUp(self):
        from party.network import ws_relay
        self.module = ws_relay
        self.relay = ws_relay.PartyRelay("a" * 32, 1, "Me", b"k" * 32)
        self.clock = [0.0]
        self.delays = []
        self.opens = 0

        async def sleep(seconds):
            self.delays.append(seconds)
            self.clock[0] += seconds

        self.enterContext(patch.object(ws_relay.asyncio, "sleep", sleep))
        self.enterContext(patch.object(ws_relay, "time", SimpleNamespace(monotonic=lambda: self.clock[0])))

    def run_relay(self, connections, keepalive_ws=None):
        """connections: one entry per attempt, None for a refused one, else
        (seconds the connection lasts, reason it was closed with)."""
        remaining = list(connections)

        async def open_(timeout):
            self.opens += 1
            if not remaining:
                self.relay._closing = True  # the test is over
                return False
            outcome = remaining.pop(0)
            if outcome is None:
                return False
            self.relay._ws = SimpleNamespace(lasts=outcome[0], close_reason=outcome[1])
            self.relay._connected = True
            return True

        async def receive(ws):
            self.clock[0] += ws.lasts

        async def keepalive(ws):
            pass

        self.relay._open = open_
        self.relay._receive = receive
        self.relay._keepalive = keepalive
        asyncio.run(self.relay._run())

    def test_replaced_by_another_connection_stops_reconnecting(self):
        self.relay._ws = SimpleNamespace(lasts=5, close_reason="replaced")
        self.relay._connected = True
        self.run_relay([])
        self.assertEqual(self.opens, 0)
        self.assertTrue(self.relay.stopped)

    def test_connections_that_drop_at_once_back_off_then_stop(self):
        self.run_relay([(1, "")] * 10)
        self.assertEqual(self.delays, list(self.module.RECONNECT_DELAYS))
        self.assertEqual(self.opens, len(self.module.RECONNECT_DELAYS))
        self.assertTrue(self.relay.stopped)

    def test_refused_connections_stop_after_every_delay(self):
        self.run_relay([None] * 10)
        self.assertEqual(self.opens, len(self.module.RECONNECT_DELAYS))
        self.assertTrue(self.relay.stopped)

    def test_a_lasting_connection_starts_the_delays_over(self):
        self.run_relay([(1, ""), (1, ""), (400, ""), (1, "")])
        self.assertEqual(self.delays[:4], [1.0, 2.0, 5.0, 1.0])

    def test_connections_cut_every_100s_back_off_then_stop(self):
        # Cloudflare cuts a connection that carries nothing after 100s: pings
        # that never get through must not keep a room waking up all day
        self.run_relay([(100, "")] * 10)
        self.assertEqual(self.delays, list(self.module.RECONNECT_DELAYS))
        self.assertTrue(self.relay.stopped)

    def test_a_full_room_stops_at_once(self):
        async def open_(timeout):
            self.opens += 1
            self.relay._refused_status = self.module.ROOM_FULL_STATUS
            return False
        self.relay._open = open_
        asyncio.run(self.relay._run())
        self.assertEqual(self.opens, 1)
        self.assertTrue(self.relay.stopped)

    def test_a_relay_asking_for_a_newer_rose_stops_at_once(self):
        async def open_(timeout):
            self.opens += 1
            self.relay._refused_status = self.module.UPDATE_REQUIRED_STATUS
            return False
        self.relay._open = open_
        asyncio.run(self.relay._run())
        self.assertEqual(self.opens, 1)
        self.assertTrue(self.relay.stopped)

    def test_the_update_refusal_says_so(self):
        error = SimpleNamespace(status_code=426)
        self.assertIn("update Rose", self.module._describe_error(error))

    def test_an_identity_conflict_stops_reconnecting_until_resumed(self):
        async def open_(timeout):
            self.opens += 1
            self.relay._refused_status = self.module.IDENTITY_CONFLICT_STATUS
            return False

        self.relay._open = open_
        asyncio.run(self.relay._run())
        self.assertEqual(self.opens, 1)
        self.assertTrue(self.relay.stopped)
        with patch.object(self.module.asyncio, "create_task") as create_task:
            self.relay.resume()
        create_task.assert_called_once()
        create_task.call_args.args[0].close()

    def test_an_update_refusal_clears_members_and_prevents_automatic_retry(self):
        async def open_(timeout):
            self.opens += 1
            self.relay._refused_status = self.module.UPDATE_REQUIRED_STATUS
            return False

        self.relay._open = open_
        self.relay.members = [member(2, "Stale friend")]
        asyncio.run(self.relay._run())
        self.assertEqual(self.opens, 1)
        self.assertTrue(self.relay.stopped)
        self.assertEqual(self.relay.members, [])
        with patch.object(self.module.asyncio, "create_task") as create_task:
            self.relay.resume()
        create_task.assert_not_called()

    def test_resume_reconnects_a_stopped_room(self):
        self.relay._stopped = True
        run = Mock()
        with patch.object(self.relay, "_run", run), patch.object(self.module.asyncio, "create_task"):
            self.relay.resume()
        run.assert_called_once()
        self.assertFalse(self.relay.stopped)

    def test_resume_leaves_a_live_room_alone(self):
        with patch.object(self.module.asyncio, "create_task") as create_task:
            self.relay.resume()
        create_task.assert_not_called()


class EnableTwiceTests(unittest.TestCase):
    """The plugin can lose its connection while an enable is still joining,
    and the user then clicks Enable again."""

    def test_an_enable_sent_while_one_is_joining_waits_for_it(self):
        from party.core import party_manager as module
        manager = PartyManager(Mock(), make_state())
        joins = []
        loops = []

        async def join_room(room):
            joins.append(room)
            await asyncio.sleep(0.01)
            return None

        async def loop():
            loops.append(1)

        matcher = Mock(get_my_summoner_id=Mock(return_value=1), get_my_summoner_name=Mock(return_value="Me"))
        manager._join_room = join_room
        manager._lobby_check_loop = loop
        manager._skin_broadcast_loop = loop
        manager._fresh_token = lambda: "token"

        async def enable_twice():
            return await asyncio.gather(manager.enable(), manager.enable())

        with patch.object(module, "LobbyMatcher", return_value=matcher), \
                patch.object(module, "SkinCollector"), \
                patch.object(module, "load_party_key", return_value=b"k" * 32), \
                patch.object(module, "load_party_identity_key", return_value=b"i" * 32), \
                patch.object(module, "compute_room_key", return_value="room"):
            self.assertEqual(asyncio.run(enable_twice()), ["token", "token"])
        self.assertEqual(joins, ["room"])
        self.assertEqual(len(loops), 2)  # one lobby check and one skin broadcast


class SkinBroadcastSettleTests(unittest.TestCase):
    """Hovering skins in champ select doesn't send every second: a pick goes
    out once it settles, and the pick our injection starts with at once."""

    def run_loop(self, picks, frozen=False):
        from party.core import party_manager as module
        manager = PartyManager(Mock(), make_state())
        manager._running = True
        manager._skin_collector = Mock(is_frozen=Mock(return_value=frozen))
        remaining = list(picks)
        published = []
        clock = [0.0]

        def current():
            if len(remaining) == 1:
                manager._running = False
            return remaining.pop(0)

        async def publish():
            published.append(manager._skin_state)

        async def sleep(seconds):
            clock[0] += seconds

        manager._current_skin_state = current
        manager._publish_state = publish
        fake_time = SimpleNamespace(time=time.time, monotonic=lambda: clock[0])
        with patch.object(module, "time", fake_time), patch.object(module.asyncio, "sleep", sleep):
            asyncio.run(manager._skin_broadcast_loop())
        return published

    def test_hovering_sends_only_the_pick_that_settles(self):
        a, b, c, d = ({"skin_id": 103000 + n} for n in range(1, 5))
        self.assertEqual(self.run_loop([a, b, c, d, d, d]), [d])

    def test_the_pick_our_injection_starts_with_goes_out_at_once(self):
        a = {"skin_id": 103001}
        self.assertEqual(self.run_loop([a], frozen=True), [a])


class InjectionHookTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)
        self.mods_dir = self.root / "mods_dir"
        self.mods_dir.mkdir()
        for target, value in (
            ("party.integration.injection_hook.get_mods_root", self.root / "mods"),
        ):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.skin_zip = self.root / "zips" / "11002.zip"
        self.skin_zip.parent.mkdir()
        with zipfile.ZipFile(self.skin_zip, "w") as archive:
            archive.writestr("WAD/MasterYi.wad.client", b"skin")

    def injector(self):
        def resolve_zip(zip_arg, chroma_id=None, **_):
            return None if chroma_id else self.skin_zip
        return SimpleNamespace(mods_dir=self.mods_dir, _resolve_zip=Mock(side_effect=resolve_zip))

    def _wad(self, name):
        with ModFiles(self.mods_dir / name) as mod:
            return mod.read("WAD/MasterYi.wad.client")

    def test_skin_is_linked_under_a_party_folder(self):
        hook = PartyInjectionHook(Mock(), make_state())
        skin = PartySkinData(summoner_id=2, summoner_name="B", champion_id=11, skin_id=11002, chroma_id=11005)

        name = hook._prepare_single_skin(skin, self.injector())

        self.assertEqual(name, "party_2")
        # Missing chroma: the base skin is used, its archive linked as it is
        self.assertEqual(self._wad(name), b"skin")

    def party_of(self, *skins):
        manager = Mock(enabled=True)
        manager.party_state.peers = {2: object()}
        manager.get_party_skins.return_value = list(skins)
        return PartyInjectionHook(manager, make_state())

    def test_the_files_built_ahead_are_those_the_injection_links(self):
        """The same files in the same order: the patch built ahead is the one
        the threshold asks for, friends' skins included"""
        from injection.core.backend import _packages, _packages_key

        other_zip = self.root / "zips" / "22003.zip"
        with zipfile.ZipFile(other_zip, "w") as archive:
            archive.writestr("WAD/Ashe.wad.client", b"another skin")
        mine = PartySkinData(1, "Me", 99, 99001, is_local=True)
        friends = [PartySkinData(2, "B", 11, 11002), PartySkinData(3, "C", 22, 22003)]
        hook = self.party_of(mine, *friends)
        injector = self.injector()
        injector._resolve_zip.side_effect = lambda zip_arg, chroma_id=None, **_: (
            other_zip if zip_arg == "skin_22003" else self.skin_zip)

        with self.assertNoLogs("party.integration.injection_hook", level="INFO"):
            ahead = hook.party_packages(injector)
        self.assertEqual(ahead, [self.skin_zip, other_zip])  # not our own skin

        linked = _packages(self.mods_dir, hook.prepare_party_mods(injector))
        self.assertEqual(len(linked), 2)
        self.assertEqual(_packages_key(linked, 11), _packages_key(ahead, 11))

    def test_a_friend_whose_skin_is_not_in_the_library_is_left_out_ahead(self):
        hook = self.party_of(PartySkinData(2, "B", 11, 11002))
        injector = self.injector()
        injector._resolve_zip.side_effect = None
        injector._resolve_zip.return_value = None
        self.assertEqual(hook.party_packages(injector), [])

    def test_nothing_is_built_ahead_without_a_party(self):
        manager = Mock(enabled=True)
        manager.party_state.peers = {}
        self.assertEqual(PartyInjectionHook(manager, make_state()).party_packages(self.injector()), [])

    def test_a_change_in_the_party_wakes_the_selection_built_ahead(self):
        woken = []
        manager = PartyManager.__new__(PartyManager)
        manager._on_state_change = None
        manager.party_state = object()
        manager.state = SimpleNamespace(selection_listener=woken.append)
        manager._notify_state_change()
        self.assertEqual(woken, ["party"])
        manager.state = SimpleNamespace(selection_listener=None)
        manager._notify_state_change()  # no injection yet: nothing to wake

    def test_custom_mod_folder_is_used(self):
        mod = self.root / "mods" / "skins" / "11000" / "Custom Yi"
        (mod / "WAD").mkdir(parents=True)
        (mod / "WAD" / "MasterYi.wad.client").write_bytes(b"custom")
        hook = PartyInjectionHook(Mock(), make_state())
        skin = PartySkinData(2, "B", 11, 11002, custom_mod_path="skins/11000/Custom Yi")

        name = hook._prepare_single_skin(skin, self.injector())

        self.assertEqual((self.mods_dir / name / "WAD" / "MasterYi.wad.client").read_bytes(), b"custom")

    def test_a_registered_custom_mod_rose_still_holds_is_linked_for_the_friend(self):
        champion = self.root / "mods" / "skins" / "11000"
        (champion / "Custom Yi" / "WAD").mkdir(parents=True)
        (champion / "Custom Yi" / "WAD" / "MasterYi.wad.client").write_bytes(b"custom")
        (champion / "rose_mod_targets.json").write_text(json.dumps({"version": 1, "championId": 11, "mods": {
            "Custom Yi": {"name": "Custom Yi", "targets": [11002]},
        }}), encoding="utf-8")
        skin = PartySkinData(2, "B", 11, 11002, custom_mod_path="skins/11000/Custom Yi")

        name = PartyInjectionHook(Mock(), make_state())._prepare_single_skin(skin, self.injector())

        self.assertEqual(name, "party_2")
        self.assertEqual((self.mods_dir / name / "WAD" / "MasterYi.wad.client").read_bytes(), b"custom")

    def test_rift_classic_uses_the_classic_skin(self):
        mod = self.root / "mods" / "skins" / "11000" / "Custom Yi"
        (mod / "WAD").mkdir(parents=True)
        (mod / "WAD" / "MasterYi.wad.client").write_bytes(b"custom")
        hook = PartyInjectionHook(Mock(), make_state())
        skin = PartySkinData(2, "B", 60011, 60011002, custom_mod_path="skins/11000/Custom Yi")
        injector = self.injector()

        name = hook._prepare_single_skin(skin, injector, classic=True)

        # Custom mods target the regular characters, which Classic doesn't load
        self.assertEqual(self._wad(name), b"skin")
        self.assertTrue(injector._resolve_zip.call_args.kwargs["classic"])


class PartyOnlyInjectionTests(unittest.TestCase):
    def make_manager(self, party_manager):
        from injection.core.manager import InjectionManager

        state = SimpleNamespace(party_manager=party_manager, ui_skin_thread=None)
        manager = InjectionManager(shared_state=state)
        manager._initialized = True
        manager.injector = Mock(game_dir=Path("."))
        manager.injector.inject_extra_mods.return_value = True
        manager.refresh_injection_threshold = Mock(return_value=0.0)
        manager.injection_threshold = 0.0
        return manager

    def test_party_skins_are_injected_without_our_skin(self):
        party_manager = Mock(enabled=True)
        party_manager.party_state.peers = {2: object()}
        manager = self.make_manager(party_manager)

        with patch.object(PartyInjectionHook, "prepare_party_mods", return_value=["party_2"]) as prepare:
            self.assertTrue(manager.inject_party_skins_only())
            callback = manager.injector.inject_extra_mods.call_args.args[0]
            self.assertEqual(callback(manager.injector), ["party_2"])
            prepare.assert_called_once()

    def test_nothing_happens_without_party(self):
        manager = self.make_manager(None)

        self.assertFalse(manager.inject_party_skins_only())
        manager.injector.inject_extra_mods.assert_not_called()


if __name__ == "__main__":
    unittest.main()
