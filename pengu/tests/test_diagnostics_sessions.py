import json
import time
import unittest
from unittest.mock import patch

from pengu.communication import message_handler
from utils.core import issue_reporter

THIS_SESSION = "aaaa0001"
EARLIER_SESSION = "bbbb0002"


def stamp(seconds_ago: float, code: str, session: str) -> str:
    when = time.localtime(time.time() - seconds_ago)
    return f"{time.strftime('%Y-%m-%d %H:%M:%S', when)} [{code}] #{session}"


LINES = [
    f"{stamp(2 * 24 * 3600, 'LOW_DISK_SPACE', EARLIER_SESSION)} | Injection failed: not enough disk space",
    f"{stamp(60, 'SKIN_ZIP_NOT_FOUND', THIS_SESSION)} | Injection failed: skin file not found on your PC.",
    "Fix: Download the skin first, or check your skins folder.",
]


class DiagnosticsSessionTests(unittest.TestCase):
    def setUp(self):
        self.handler = object.__new__(message_handler.MessageHandler)
        for patcher in (
            patch.object(message_handler, "read_issues_tail", return_value=LINES),
            patch.object(issue_reporter, "SESSION_ID", THIS_SESSION),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_errors_say_whether_they_are_from_this_session_most_recent_first(self):
        errors = self.handler._compute_diagnostics_errors()

        self.assertEqual([(e["code"], e["thisSession"]) for e in errors],
                         [("", True), ("", False)])
        # A report with no category of its own is shown as it was written
        self.assertEqual(errors[0]["text"], "Injection failed: skin file not found on your PC.")

    def test_a_report_of_a_removed_check_is_shown_as_it_was_written(self):
        """Rose 1.5.10 and older reported LTK Manager's problems (LOW_DISK_SPACE...)"""
        errors = self.handler._compute_diagnostics_errors()

        self.assertEqual(errors[1]["text"], "Injection failed: not enough disk space")

    def test_only_this_sessions_errors_light_up_troubleshooting(self):
        sent = []
        self.handler._send_response = sent.append
        with patch.object(message_handler, "get_config_float", return_value=1.0), \
                patch.object(message_handler, "get_config_option", return_value=""), \
                patch.object(message_handler, "is_registered_for_autostart", return_value=False):
            self.handler._handle_settings_request({})

        payload = json.loads(sent[-1])
        self.assertTrue(payload["hasErrors"])
        self.assertEqual(payload["errorsCount"], 1)
        self.assertNotIn("monitorAutoResumeTimeout", payload, "the setting is gone")


if __name__ == "__main__":
    unittest.main()
