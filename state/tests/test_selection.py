import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from state import SharedState
from state.core import shared_state
from state.core.selection import CHROMA, HISTORIC, RANDOM, SHOWN, read_selection


class SelectionTests(unittest.TestCase):
    """The one answer to which skin the next game gets"""

    def skin(self, **state):
        selection = read_selection(SharedState(locked_champ_id=895, last_hovered_skin_id=895021, **state))
        return selection.skin_id, selection.skin_from

    def test_the_skin_shown_by_default(self):
        self.assertEqual(self.skin(), (895021, SHOWN))

    def test_a_chroma_picked_on_the_skin_shown(self):
        self.assertEqual(self.skin(selected_chroma_id=895023), (895023, CHROMA))
        self.assertEqual(self.skin(selected_chroma_id=895013), (895021, SHOWN))  # of another skin

    def test_the_random_skin_over_the_one_shown(self):
        random = dict(random_mode_active=True, random_skin_id=895011)
        self.assertEqual(self.skin(**random), (895011, RANDOM))
        self.assertEqual(self.skin(**random, selected_chroma_id=895023), (895011, RANDOM))
        self.assertEqual(self.skin(random_mode_active=False, random_skin_id=895011), (895021, SHOWN))

    def test_the_historic_skin_over_all(self):
        self.assertEqual(self.skin(historic_mode_active=True, historic_skin_id=895001,
                                   random_mode_active=True, random_skin_id=895011), (895001, HISTORIC))

    def test_a_remembered_custom_mod_is_not_a_skin(self):
        state = SharedState(locked_champ_id=895, last_hovered_skin_id=895000,
                            historic_mode_active=True, historic_skin_id="path:skins/895021/Mod.fantome")
        selection = read_selection(state)
        self.assertEqual(selection.historic_mod_path, "skins/895021/Mod.fantome")
        self.assertEqual((selection.skin_id, selection.skin_from), (895000, SHOWN))

    def test_a_selection_taken_does_not_follow_the_state(self):
        state = SharedState(locked_champ_id=895, last_hovered_skin_id=895021, owned_skin_ids={895001})
        taken = read_selection(state)
        state.update_selection(random_mode_active=True, random_skin_id=895011)
        state.owned_skin_ids.clear()
        state.selected_other_mods = [{"mod_name": "late"}]
        self.assertEqual((taken.skin_id, taken.owned_skin_ids, taken.other_mods), (895021, {895001}, ()))

    def test_a_state_with_few_fields_can_be_read(self):
        selection = read_selection(SimpleNamespace(hovered_champ_id=1, selected_other_mod={"mod_name": "one"}))
        self.assertEqual((selection.champion_id, selection.skin_id), (1, None))
        self.assertEqual(selection.other_mods, ({"mod_name": "one"},))


class WakeTests(unittest.TestCase):
    """What wakes the patch built ahead"""

    def setUp(self):
        self.state = SharedState(locked_champ_id=895, last_hovered_skin_id=895021)
        self.woken = []
        self.state.selection_listener = self.woken.append

    def test_every_field_the_selection_is_read_from_wakes_it(self):
        """The dice changed what the threshold injects and woke nothing: its
        skin was "not ready in time" six seconds later"""
        read = set()

        class Recorder:
            def __getattr__(self, name):
                read.add(name)
                raise AttributeError(name)

        read_selection(Recorder())
        read -= {
            "selection_lock", "selected_other_mod",
            "hovered_champ_id",  # no skin is shown before the champion is locked
        }
        self.assertGreater(len(read), 10)
        self.assertEqual(read - shared_state._SELECTION_FIELDS, set())

    def test_changes_made_together_wake_it_once(self):
        self.state.update_selection(random_mode_active=True, random_skin_id=895011)
        self.assertEqual(len(self.woken), 1)
        self.state.update_selection(random_mode_active=True, random_skin_id=895011)  # as it was
        self.assertEqual(len(self.woken), 1)

    def test_a_single_field_still_wakes_it(self):
        self.state.last_hovered_skin_id = 895011
        self.assertEqual(self.woken, ["last_hovered_skin_id"])

    def test_the_listener_sees_the_change_whole_and_may_change_the_state(self):
        seen = []

        def listener(_name):
            seen.append(read_selection(self.state).skin_id)
            if len(seen) < 3:
                self.state.last_hovered_skin_id = 895000 + len(seen)
        self.state.selection_listener = listener
        self.state.update_selection(random_mode_active=True, random_skin_id=895011)
        self.assertEqual(seen, [895011] * 3)

    def test_a_broken_listener_does_not_refuse_the_selection(self):
        def broken(_name):
            raise RuntimeError("no")
        self.state.selection_listener = broken
        self.state.last_hovered_skin_id = 895001
        self.assertEqual(self.state.last_hovered_skin_id, 895001)

    def test_the_map_mod_still_follows_the_map(self):
        rift, abyss = {"mod_name": "Rift", "map": 11}, {"mod_name": "Abyss", "map": 12}
        self.state.selected_map_mods = {11: rift, 12: abyss}
        self.assertIs(read_selection(self.state).map_mod, rift)
        self.state.current_map_id = 12
        self.assertIs(read_selection(self.state).map_mod, abyss)


class ConcurrencyTests(unittest.TestCase):
    def test_a_reader_waits_for_changes_made_together(self):
        """Stopped between the two, the writer leaves the reader waiting, not
        with a half of them"""
        state = SharedState(locked_champ_id=895, last_hovered_skin_id=895000,
                            historic_mode_active=True, historic_skin_id=895001)
        halfway, go, read = threading.Event(), threading.Event(), []
        store = SharedState._store_selection

        def slow_store(self, name, value):
            changed = store(self, name, value)
            if not halfway.is_set():
                halfway.set()
                go.wait(5)
            return changed
        with patch.object(SharedState, "_store_selection", slow_store):
            writer = threading.Thread(target=state.update_selection, kwargs=dict(
                historic_mode_active=False, historic_skin_id=None, random_mode_active=True, random_skin_id=895011))
            writer.start()
            self.assertTrue(halfway.wait(5))
            reader = threading.Thread(target=lambda: read.append(read_selection(state)))
            reader.start()
            reader.join(0.2)
            self.assertEqual(read, [])
            go.set()
            reader.join(5)
            writer.join(5)
        self.assertEqual((read[0].skin_id, read[0].historic_value), (895011, None))

    def test_many_readers_and_changes(self):
        state = SharedState(locked_champ_id=895, last_hovered_skin_id=895000)
        picks = [dict(historic_mode_active=False, historic_skin_id=None, random_mode_active=True, random_skin_id=895011),
                 dict(historic_mode_active=True, historic_skin_id=895001, random_mode_active=False, random_skin_id=None)]
        whole = {(False, None, True, 895011), (True, 895001, False, None), (False, None, False, None)}
        torn, stop = [], threading.Event()

        def read():
            while not stop.is_set():
                s = read_selection(state)
                if (s.historic, s.historic_value, s.random, s.random_skin_id) not in whole:
                    torn.append(s)
        readers = [threading.Thread(target=read) for _ in range(4)]
        for reader in readers:
            reader.start()
        for i in range(4000):
            state.update_selection(**picks[i % 2])
        stop.set()
        for reader in readers:
            reader.join()
        self.assertEqual(torn, [])


if __name__ == "__main__":
    unittest.main()
