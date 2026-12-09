import unittest
from unittest.mock import MagicMock, patch

from state import SharedState
from threads.handlers.phase_handler import PhaseHandler


class GameLeftRestoreTests(unittest.TestCase):
    """The game's files go back to their own when the game is left, not at the
    next lobby: its process is watched from the moment it runs."""

    def setUp(self):
        self.manager = MagicMock()
        self.handler = PhaseHandler(MagicMock(), SharedState(), injection_manager=self.manager)
        patcher = patch("ui.core.user_interface.get_user_interface")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_game_that_starts_is_watched_for_its_exit(self):
        for phase in ("GameStart", "InProgress"):
            with self.subTest(phase):
                self.manager.reset_mock()
                self.handler.handle_phase_change(phase, "ChampSelect")
                self.manager.watch_game_exit.assert_called_once()
                self.manager.restore_game_files.assert_not_called()  # it is still to load them

    def test_a_game_that_was_left_has_its_files_restored(self):
        """Its end, or the client offering to reconnect (closed with Alt+F4, crashed)"""
        for phase in ("WaitingForStats", "PreEndOfGame", "EndOfGame", "Reconnect"):
            with self.subTest(phase):
                self.manager.reset_mock()
                self.handler.handle_phase_change(phase, "InProgress")
                self.manager.restore_game_files.assert_called_once()


if __name__ == "__main__":
    unittest.main()
