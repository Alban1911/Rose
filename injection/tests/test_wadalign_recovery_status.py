"""Recovery status at game exit, without opening files or inspecting any process."""
import unittest
from unittest.mock import Mock, patch

from injection.core import backend
from injection.wadalign.patch import PatchRecordLost


class RecoveryStatusTests(unittest.TestCase):
    def test_record_loss_reports_repair_not_success(self):
        store = Mock()
        error = PatchRecordLost("original bytes unavailable")
        store.restore.side_effect = error
        with patch.object(backend, "_report_repair") as repair, patch.object(backend, "log") as log:
            backend._restore_after_exit(store, [])
        repair.assert_called_once_with(error)
        log.info.assert_not_called()

    def test_pending_recovery_does_not_report_completion_or_permanent_loss(self):
        store = Mock()
        store.restore.return_value = False
        with patch.object(backend, "_report_repair") as repair, patch.object(backend, "log") as log:
            backend._restore_after_exit(store, [])
        repair.assert_not_called()
        log.warning.assert_called_once()
        log.info.assert_not_called()

    def test_confirmed_recovery_still_reports_completion(self):
        store = Mock()
        store.restore.return_value = True
        with patch.object(backend, "_report_repair") as repair, patch.object(backend, "log") as log:
            backend._restore_after_exit(store, [])
        repair.assert_not_called()
        log.info.assert_called_once()
