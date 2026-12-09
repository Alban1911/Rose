import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pengu.communication import message_handler
from utils.core import issue_reporter

SESSION = "aaaa0001"

LINES = [
    (f"2026-11-12 10:00:00 [BASE_SKIN_VERIFY_FAILED] #{SESSION} | "
     "Base skin verification failed (selected skin may not apply)."),
    ("Fix: Base skin force time: 1.900s, injection threshold: 1.000s. "
     "Increase Injection Threshold until the warning is gone, then retry."),
    (f"2026-11-12 10:05:00 [LTF_FAILED] #{SESSION} | Injection failed: LTK Manager's patcher "
     "refused the overlay (host verification failed: parent (cmd.exe))"),
    "Fix: Reinstall LTK Manager.",
]


class DiagnosticsClearCategoryTests(unittest.TestCase):
    def setUp(self):
        self.handler = object.__new__(message_handler.MessageHandler)
        self.sent = []
        self.handler._send_response = lambda message: self.sent.append(json.loads(message))
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.path = self.dir / "rose_diagnostics.txt"
        self.path.write_text("\n".join(LINES) + "\n", encoding="utf-8")
        for patcher in (
            patch.object(message_handler, "get_user_data_dir", return_value=self.dir),
            patch.object(issue_reporter, "get_user_data_dir", return_value=self.dir),
            patch("injection.config.base_skin_tracker.get_stats", return_value={}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_removed_category_clears_nothing(self):
        """The Monitor Auto-Resume Timeout and Low Disk Space categories are gone"""
        for category in ("monitor_timeout", "auto_resume", "disk_space"):
            self.handler._handle_diagnostics_clear_category({"categories": [category]})

        self.assertEqual(self.path.read_text(encoding="utf-8").splitlines(), LINES)
        self.assertEqual({(m["success"], tuple(m["categories"])) for m in self.sent}, {(False, ())})

    def test_clearing_the_injection_threshold_keeps_an_older_roses_report(self):
        """A report an older Rose wrote about LTK Manager names a "verification failed" too"""
        self.handler._handle_diagnostics_clear_category({"categories": ["injection_threshold"]})

        self.assertEqual(self.path.read_text(encoding="utf-8").splitlines(), LINES[2:])

    def test_a_late_injection_is_not_a_base_skin_warning(self):
        """Its advice names the Injection Threshold; it is told by its own code"""
        late = [
            f"2026-12-09 21:35:01 [INJECTION_GAME_RUNNING] #{SESSION} | Injection failed: the game had already started.",
            "Fix: Retry next game. If it keeps happening, raise the Injection Threshold in Settings.",
        ]
        self.path.write_text("\n".join(LINES + late) + "\n", encoding="utf-8")

        errors = self.handler._compute_diagnostics_errors()
        self.assertEqual(errors[0]["code"], "INJECTION_GAME_RUNNING")
        self.assertEqual(errors[0]["text"], "The game had already started")

        # Clearing the base skin warnings leaves it
        self.handler._handle_diagnostics_clear_category({"categories": ["injection_threshold"]})
        self.assertEqual(self.path.read_text(encoding="utf-8").splitlines(), LINES[2:] + late)


if __name__ == "__main__":
    unittest.main()
