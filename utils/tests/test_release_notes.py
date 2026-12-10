import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from utils.core import release_notes as notes_module
from utils.core.release_notes import release_notes


def answer(status, release=None):
    def raise_for_status():
        if status >= 400:
            raise RuntimeError(f"HTTP {status}")
    return SimpleNamespace(status_code=status, json=lambda: release, raise_for_status=raise_for_status)


RELEASE = {"tag_name": "1.5.10", "name": "1.5.10", "body": "Fixes refused skins.",
           "html_url": "https://github.com/Alban1911/Rose/releases/tag/1.5.10", "published_at": "2026-11-21T19:27:43Z"}


class ReleaseNotesTests(unittest.TestCase):
    """The settings' Patch notes: this version's GitHub release, read once a day at most."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.file = Path(temp.name) / "release_notes.json"
        for target, kwargs in ((notes_module, {"attribute": "_cache_file", "return_value": self.file}),):
            p = patch.object(target, **kwargs)
            p.start()
            self.addCleanup(p.stop)
        self.asked = []

    def github(self, *answers):
        replies = list(answers)

        def get(url, **kwargs):
            self.asked.append(url)
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply
        p = patch.object(notes_module.github_rate_limit, "api_get", side_effect=get)
        p.start()
        self.addCleanup(p.stop)

    def test_the_notes_of_this_version_are_read_from_its_release(self):
        self.github(answer(200, RELEASE))
        notes = release_notes("1.5.10")
        self.assertEqual(self.asked, ["https://api.github.com/repos/Alban1911/Rose/releases/tags/1.5.10"])
        self.assertEqual((notes["version"], notes["body"], notes["ofThisVersion"]), ("1.5.10", "Fixes refused skins.", True))
        self.assertEqual(notes["publishedAt"], "2026-11-21T19:27:43Z")
        self.assertNotIn("error", notes)

    def test_they_are_kept_so_github_is_not_asked_again(self):
        self.github(answer(200, RELEASE))
        first = release_notes("1.5.10")
        self.assertEqual(release_notes("1.5.10"), first)
        self.assertEqual(len(self.asked), 1)

    def test_they_are_read_again_after_a_day(self):
        self.github(answer(200, RELEASE), answer(200, {**RELEASE, "body": "Edited."}))
        release_notes("1.5.10")
        kept = json.loads(self.file.read_text(encoding="utf-8"))
        kept["1.5.10"]["readAt"] -= notes_module.KEPT_FOR_S + 1
        self.file.write_text(json.dumps(kept), encoding="utf-8")
        self.assertEqual(release_notes("1.5.10")["body"], "Edited.")

    def test_a_version_without_a_release_shows_the_latest_one(self):
        """A build made ahead of its release"""
        self.github(answer(404), answer(200, RELEASE))
        notes = release_notes("1.6.0")
        self.assertEqual(self.asked[1], "https://api.github.com/repos/Alban1911/Rose/releases/latest")
        self.assertEqual((notes["version"], notes["ofThisVersion"]), ("1.5.10", False))

    def test_offline_shows_the_notes_kept_earlier_with_the_error(self):
        self.github(answer(200, RELEASE), OSError("no network"))
        release_notes("1.5.10")
        kept = json.loads(self.file.read_text(encoding="utf-8"))
        kept["1.5.10"]["readAt"] = 0
        self.file.write_text(json.dumps(kept), encoding="utf-8")
        notes = release_notes("1.5.10")
        self.assertEqual(notes["body"], "Fixes refused skins.")
        self.assertIn("no network", notes["error"])

    def test_offline_with_nothing_kept_says_so(self):
        self.github(OSError("no network"))
        notes = release_notes("1.5.10")
        self.assertEqual((notes["version"], notes["body"]), ("1.5.10", ""))
        self.assertIn("no network", notes["error"])

    def test_the_rate_limit_is_an_error_not_a_call(self):
        self.github(None)
        self.assertIn("rate limit", release_notes("1.5.10")["error"])


if __name__ == "__main__":
    unittest.main()
