import json
import re
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from injection.core import results
from injection.core.results import (
    FAILED,
    NOT_PLACED,
    NOT_READY,
    NOT_WRITTEN,
    InjectionResult,
    Part,
    read_report,
    report_left_out,
    settle,
    skin_label,
)
from injection.tests.test_wadalign_backend import BackendCase, placed
from injection.wadalign.patch import PatchError, WadLocked
from utils.core import issue_reporter

ROOT = Path(__file__).resolve().parents[2]
PLUGINS = ROOT / "Pengu Loader" / "plugins"


class BackendResultTests(BackendCase):
    """apply_mods says what became of each mod, on every way it has to a patch"""

    def setUp(self):
        super().setUp()
        self.game_running([])
        for name, wad in (("1002", b"RW2"), ("1003", b"RW3")):
            with zipfile.ZipFile(self.mods / name, "w") as z:
                z.writestr("WAD/Annie.wad.client", wad)

    def apply(self, *names):
        return self.backend.apply_mods(self.mods, list(names))

    def prepare(self, *names):
        self.backend._prepare_now([self.mods / name for name in names])

    def test_all_of_a_patch_built_ahead(self):
        builder = placed(("1001", "1002"))
        builder.add_base.return_value = []
        self.builder(builder)
        self.prepare("1001", "1002")
        result = self.apply("1001", "1002")
        self.assertTrue(result)
        self.assertEqual((result.applied, result.left_out), (("1001", "1002"), {}))

    def test_a_package_the_build_ahead_refused(self):
        """It was built in time, without the broken skin: nothing was late"""
        refusing = placed(("1002",))
        refusing.add_base.return_value = []
        refusing.add.side_effect = lambda package: Path(package).name == "1002"
        self.builder(refusing)
        self.prepare("1001", "1002")
        with self.assertNoLogs(level="WARNING"):
            result = self.apply("1001", "1002")
        self.assertEqual((result.applied, result.left_out), (("1002",), {"1001": NOT_PLACED}))

    def test_a_selection_that_changed_too_late(self):
        self.builder(placed(("1001",)))
        self.prepare("1001")
        with self.assertLogs(level="WARNING") as logs:
            result = self.apply("1001", "1002")
        self.assertEqual((result.applied, result.left_out), (("1001",), {"1002": NOT_READY}))
        self.assertIn("never asked for ahead", "".join(logs.output))

    def test_how_long_ago_a_late_selection_was_asked_for(self):
        self.builder(placed(("1001",)), placed(("1001",)), MagicMock(skins=[]))
        self.prepare("1001")
        with patch.object(self.backend, "_restore_past_leftovers"):
            self.backend.store.applied.return_value = True  # it could not be built
            self.prepare("1001", "1002")
            self.backend.store.applied.return_value = False
        with self.assertLogs(level="WARNING") as logs:
            self.assertEqual(self.apply("1001", "1002").left_out, {"1002": NOT_READY})
        self.assertRegex("".join(logs.output), r"asked for \d+\.\d\ds before")

    def test_a_ready_part_that_is_the_whole_selection_is_not_late(self):
        self.builder(placed(("1001",)), placed(("1001", "1002")))
        self.prepare("1001")
        self.prepare("1001", "1002")
        with self.assertNoLogs(level="WARNING"):
            result = self.apply("1001")
        self.assertEqual((result.applied, result.left_out), (("1001",), {}))

    def test_a_mod_that_is_no_package(self):
        self.builder(placed(("1001",)))
        result = self.apply("1001", "a folder mod")
        self.assertEqual((result.applied, result.left_out), (("1001",), {"a folder mod": NOT_PLACED}))

    def test_nothing_that_can_be_placed(self):
        self.builder(placed(()))
        result = self.apply("1001")
        self.assertFalse(result)
        self.assertEqual(result.left_out, {"1001": NOT_PLACED})

    def test_why_nothing_was_written(self):
        """A reason reported by itself (NOT_WRITTEN) is not reported again"""
        self.builder(placed(("1001",)))
        for label, error, reason in (
            ("a file held by another program", WadLocked("in use"), NOT_WRITTEN),
            ("a file that changed", PatchError("not the version"), FAILED),
            ("anything else", RuntimeError("no"), FAILED),
        ):
            with self.subTest(label):
                self.backend.store.apply.side_effect = error
                result = self.apply("1001")
                self.assertFalse(result)
                self.assertEqual(result.left_out, {"1001": reason})
        self.assertEqual(self.codes(), ["INJECTION_FILES_LOCKED"])

    def test_a_game_already_running(self):
        self.game_running([4242])
        self.assertEqual(self.apply("1001").left_out, {"1001": NOT_WRITTEN})
        self.assertEqual(self.codes(), ["INJECTION_GAME_RUNNING"])

    def test_a_game_that_starts_during_the_build(self):
        builder = placed(("1001",))
        running = []
        self.game_running(lambda *_: list(running))
        builder.add_base.side_effect = lambda packages: running.append(4242) or [True] * len(packages)
        self.builder(builder)
        self.assertEqual(self.apply("1001").left_out, {"1001": NOT_READY})
        self.backend.store.apply.assert_not_called()

    def test_an_injection_called_off(self):
        self.builder(placed(("1001",)))
        result = self.backend.apply_mods(self.mods, ["1001"], stop_callback=lambda: True)
        self.assertEqual(result.left_out, {"1001": NOT_WRITTEN})


class ResultTests(unittest.TestCase):
    def test_it_is_true_for_what_was_asked(self):
        self.assertTrue(InjectionResult(("map",), {"895011": NOT_READY}))
        self.assertFalse(InjectionResult(("map",), {"895011": NOT_READY}, skin="895011"))
        self.assertTrue(InjectionResult(("895011",), {"map": NOT_READY}, skin="895011"))
        self.assertFalse(InjectionResult())

    def test_parts_take_their_reason_from_the_result(self):
        parts = [Part("Nilah 895011", "895011"), Part("Rift", "Rift"), Part("gone", reason=results.MISSING),
                 Part("unheard of", "x")]
        settle(parts, InjectionResult(("Rift",), {"895011": NOT_READY}))
        self.assertEqual([part.reason for part in parts], [NOT_READY, None, results.MISSING, FAILED])

    def test_a_skins_name(self):
        self.assertEqual(skin_label("skin_895011", "Nilah"), "Nilah 895011")
        self.assertEqual(skin_label("chroma_895012"), "chroma 895012")


class ReportTests(unittest.TestCase):
    """From the injection to Troubleshooting, through rose_diagnostics.txt"""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "rose_diagnostics.txt"
        for p in (patch.object(issue_reporter, "_issues_path", return_value=self.path),
                  patch.object(issue_reporter, "_LAST", {})):
            p.start()
            self.addCleanup(p.stop)

    def shown(self):
        from pengu.communication.message_handler import MessageHandler
        return object.__new__(MessageHandler)._compute_diagnostics_errors()

    def test_what_was_left_out_reaches_the_panel(self):
        left_out = [Part("Nilah 895011", "895011", NOT_READY), Part("Rift (2), night, v1.2", reason=results.MISSING)]
        report_left_out([*left_out, Part("Serif", "Serif")])

        error, = self.shown()
        self.assertEqual(error["code"], "MODS_NOT_APPLIED")
        self.assertTrue(error["thisSession"])
        self.assertEqual(error["items"], [{"name": "Nilah 895011", "reason": "NOT_READY"},
                                          {"name": "Rift (2), night, v1.2", "reason": "MISSING"}])

    def test_a_whole_selection_applied_reports_nothing(self):
        report_left_out([Part("Serif", "Serif")])
        self.assertFalse(self.path.exists())

    def test_what_was_reported_by_itself_is_not_repeated(self):
        report_left_out([Part("Serif", "Serif", NOT_WRITTEN)])
        self.assertFalse(self.path.exists())

    def test_another_message_has_no_items(self):
        self.assertEqual(read_report("Injection failed: the game had already started."), [])


class PanelTextTests(unittest.TestCase):
    """The panel words every reason, in every language Rose has"""

    def test_every_reason_has_its_text(self):
        source = (PLUGINS / "ROSE-SettingsPanel" / "index.js").read_text(encoding="utf-8")
        branch = source.split('code === "MODS_NOT_APPLIED"', 1)[1].split("// Fallback", 1)[0]
        texts = dict(re.findall(r'^\s+([A-Z_]+): t\("([^"]+)"\)', branch, flags=re.M))
        self.assertEqual(set(texts), set(results.REASONS) - {NOT_WRITTEN})

        wanted = {*texts.values(), "A skin or mod was not applied", results.FRIENDS_SKIN}
        self.assertIn(f'"{results.FRIENDS_SKIN}"', branch)
        for locale in sorted((PLUGINS / "ROSE-I18n" / "locales").glob("*.json")):
            with self.subTest(locale.stem):
                strings = json.loads(locale.read_text(encoding="utf-8"))
                self.assertEqual({text for text in wanted if not strings.get(text)}, set())


if __name__ == "__main__":
    unittest.main()
