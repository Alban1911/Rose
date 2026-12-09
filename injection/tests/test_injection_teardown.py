import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from injection.core.manager import InjectionManager


class InjectionTeardownTests(unittest.TestCase):
    """The injection manager hands the teardown to the injector: the restore
    after champion select runs on a thread of its own, once at a time"""

    def make_manager(self, initialized=True):
        manager = InjectionManager(shared_state=SimpleNamespace(ui_skin_thread=None))
        manager._initialized = initialized
        manager.injector = Mock()
        return manager

    def test_the_game_files_are_restored_on_a_thread_once_at_a_time(self):
        manager = self.make_manager()
        started, release = threading.Event(), threading.Event()

        def restore():
            started.set()
            release.wait(5)

        manager.injector.restore_game_files.side_effect = restore
        manager.restore_game_files()
        self.assertTrue(started.wait(5))
        manager.restore_game_files()  # still restoring: skipped
        release.set()

        for thread in threading.enumerate():
            if thread.name == "CleanupThread":
                thread.join(5)
        manager.injector.restore_game_files.assert_called_once()
        self.assertFalse(manager._cleanup_in_progress)

    def test_stopping_and_shutting_down_reach_the_injector(self):
        manager = self.make_manager()

        manager.stop_injection()
        manager.stop_injection_by_user()
        manager.shutdown()

        self.assertEqual(manager.injector.stop_injection.call_count, 2)
        manager.injector.shutdown.assert_called_once()

    def test_nothing_happens_before_the_injection_is_initialized(self):
        manager = self.make_manager(initialized=False)

        manager.restore_game_files()
        manager.stop_injection()
        manager.shutdown()

        self.assertEqual(manager.injector.mock_calls, [])


if __name__ == "__main__":
    unittest.main()
