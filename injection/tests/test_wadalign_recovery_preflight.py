"""Restore must reject questionable backups before writing any file.

The fixtures are ordinary text bytes and hand-written journals. None is a
game archive, and none of these tests calls the patch application path.
"""
import builtins
import hashlib
import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from injection.wadalign import patch as recovery
from injection.wadalign.wad import content_digest
from utils.core import issue_reporter


class RecoveryPreflightTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(issue_reporter, "_issues_path", return_value=self.root / "diagnostics.txt"))
        self.enterContext(patch.dict(issue_reporter._LAST, clear=True))
        self.store = recovery.PatchStore(self.root)
        self.target = self.root / "sample.txt"
        self.target.write_bytes(b"Xnew")
        self.backup = b"old"
        self.digest = content_digest(self.backup)

    def row(self, **overrides):
        return {"off": 1, "csz": 3, "orig_at": 0, "orig_digest": self.digest, **overrides}

    def save(self, *rows, legacy=False):
        item = {"game": str(self.target), "size": 4,
                "toc_sha256": hashlib.sha256(b"X").hexdigest(), "slots": list(rows)}
        checksum = ({"bin_sha256": hashlib.sha256(self.backup).hexdigest()} if legacy
                    else {"bin_digest": content_digest(self.backup)})
        record = {"version": 1 if legacy else 2, "wads": [item], **checksum}
        (self.root / recovery.STATE_JSON).write_text(json.dumps(record), encoding="utf-8")
        (self.root / recovery.STATE_BIN).write_bytes(self.backup)

    def evidence(self):
        return tuple((self.root / path).read_bytes() for path in
                     (recovery.STATE_JSON, recovery.STATE_BIN, self.target))

    def assert_rejected_before_target(self):
        before = self.evidence()
        with patch.object(self.store, "_locate") as locate, patch.object(recovery, "_open_rw") as writable:
            self.assertFalse(self.store.restore(lock_timeout=0))
        locate.assert_not_called()
        writable.assert_not_called()
        self.assertEqual(self.evidence(), before)

    def pack_fixture(self):
        entry = b"RWO1" + bytes.fromhex(self.digest) + struct.pack("<Q", len(self.backup)) + self.backup
        self.store.pack.path.write_bytes(entry)
        return entry

    def test_malformed_record_reports_repair_and_survives_reopen(self):
        self.save(self.row(), self.row(orig_at=1))  # valid backup digest, invalid row
        self.assert_rejected_before_target()
        line, fix = issue_reporter.read_issues_tail()
        self.assertIn("[GAME_FILES_NEED_REPAIR]", line)
        self.assertIn("recovery record", line)
        self.assertIn("Riot Client", fix)
        self.assertIn("Repair", fix)
        self.store = recovery.PatchStore(self.root)
        self.assert_rejected_before_target()

    def test_pack_reader_error_does_not_diagnose_a_malformed_record(self):
        self.save(self.row(packed=True))
        with patch.object(self.store.pack, "read", side_effect=ValueError("read of closed file")):
            self.assert_rejected_before_target()
        self.assertEqual(issue_reporter.read_issues_tail(), [])

    def test_bad_second_row_stops_before_first_write(self):
        for bad in ({"orig_at": -1}, {"orig_at": 1}, {"orig_at": "0"},
                    {"off": -1}, {"off": 2}, {"csz": -1}, {"csz": True},
                    {"orig_digest": content_digest(b"bad")}, {"packed": "false"},
                    {"packed": True, "orig_digest": "z" * 32}):
            with self.subTest(bad=bad):
                self.save(self.row(), self.row(**bad))
                self.assert_rejected_before_target()

    def test_bad_archive_metadata_is_not_treated_as_an_updated_file(self):
        journal = self.root / recovery.STATE_JSON
        for bad in ({"toc_sha256": ""}, {"toc_sha256": "z" * 64}, {"game": None}, {"size": -1}):
            with self.subTest(bad=bad):
                self.save(self.row())
                record = json.loads(journal.read_text(encoding="utf-8"))
                record["wads"][0].update(bad)
                journal.write_text(json.dumps(record), encoding="utf-8")
                self.assert_rejected_before_target()

    def test_packed_length_must_match_each_row_not_only_first_use(self):
        entry = self.pack_fixture()
        self.save(self.row(packed=True), self.row(packed=True, csz=2))
        self.assert_rejected_before_target()
        self.assertEqual(self.store.pack.path.read_bytes(), entry)

    def test_unreadable_pack_keeps_journal_and_retries(self):
        entry = self.pack_fixture()
        self.save(self.row(packed=True))
        path = self.store.pack.path
        real_open = builtins.open

        def lock_pack(file, *args, **kwargs):
            if Path(file) == path:
                raise PermissionError("backup temporarily locked")
            return real_open(file, *args, **kwargs)

        for warm in (False, True):
            with self.subTest(warm=warm):
                self.store = recovery.PatchStore(self.root)
                if warm:
                    self.assertEqual(self.store.pack.read(self.digest), self.backup)
                with patch("builtins.open", side_effect=lock_pack):
                    self.assert_rejected_before_target()
                self.assertEqual(issue_reporter.read_issues_tail(), [])
                self.assertEqual(path.read_bytes(), entry)
                self.assertEqual(self.store.pack.read(self.digest), self.backup)

    def test_pack_stat_failure_does_not_make_originals_disappear(self):
        self.pack_fixture()
        self.save(self.row(packed=True))
        with patch.object(recovery.os.path, "getsize", side_effect=PermissionError("stat denied")), \
                patch.object(recovery.os, "fstat", side_effect=PermissionError("fstat denied")):
            self.assert_rejected_before_target()
        self.assertEqual(self.store.pack.read(self.digest), self.backup)

    def test_missing_pack_remains_a_distinct_terminal_error(self):
        self.save(self.row(packed=True))
        with patch.object(recovery, "_open_rw") as writable, self.assertRaises(recovery.PatchRecordLost):
            self.store.restore(lock_timeout=0)
        writable.assert_not_called()
        self.assertFalse(self.store.applied())
        self.assertEqual(self.target.read_bytes(), b"Xnew")

    def test_legacy_inline_sha_still_accepted_but_wrong_sha_rejected(self):
        def legacy_row(data):
            return {"off": 1, "csz": 3, "orig_at": 0, "orig_sha256": hashlib.sha256(data).hexdigest()}

        self.save(legacy_row(b"bad"), legacy=True)
        self.assert_rejected_before_target()
        self.save(legacy_row(self.backup), legacy=True)
        self.target.write_bytes(b"Xold")
        with patch.object(recovery, "head_and_toc_of", side_effect=lambda f, _: (f.read(1), b"")), \
                patch.object(recovery, "_open_rw") as writable:
            self.assertTrue(self.store.restore(lock_timeout=0))
        writable.assert_not_called()
        self.assertEqual(self.target.read_bytes(), b"Xold")

    def test_reopened_file_identity_is_checked_before_any_write(self):
        self.save(self.row())
        other = self.root / "other.txt"
        other.write_bytes(b"Ynew")
        with other.open("rb") as stream, \
                patch.object(recovery, "_open_rw", return_value=stream) as writable, \
                patch.object(recovery, "head_and_toc_of", side_effect=lambda f, _: (f.read(1), b"")) as identity:
            self.assertFalse(self.store.restore(lock_timeout=0))
        writable.assert_called_once()
        self.assertEqual(identity.call_count, 2)
        self.assertTrue(self.store.applied())
        self.assertEqual(self.target.read_bytes(), b"Xnew")
        self.assertEqual(other.read_bytes(), b"Ynew")
