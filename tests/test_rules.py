import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import sonarr_exe_remover as app


HASH = "0123456789abcdef0123456789abcdef01234567"


class ClassifyTests(unittest.TestCase):
    def test_empty_file_list_waits(self) -> None:
        self.assertEqual(app.classify_files([]), "wait")
        self.assertEqual(app.classify_files(None), "wait")

    def test_single_exe_is_removed(self) -> None:
        self.assertEqual(app.classify_files([{"path": "Show.S01E01.mkv.exe"}]), "remove")
        self.assertEqual(app.classify_files([{"path": "Show.EXE"}]), "remove")
        self.assertEqual(app.classify_files([{"path": "folder/Show.exe"}]), "remove")

    def test_single_real_file_is_kept(self) -> None:
        self.assertEqual(
            app.classify_files([{"path": "Series.S01E06.1080p.WEB-DL"}]),
            "keep",
        )
        self.assertEqual(app.classify_files([{"path": "episode.mkv"}]), "keep")

    def test_exe_among_other_files_is_kept(self) -> None:
        files = [{"path": "episode.mkv"}, {"path": "notes.exe"}]
        self.assertEqual(app.classify_files(files), "keep")


class QueueMatchTests(unittest.TestCase):
    def test_matches_hash_not_the_newer_grab_of_the_same_series(self) -> None:
        records = [
            {
                "id": 50,
                "seriesId": 7,
                "title": "Series.S01E04.Real.Episode.1080p",
                "downloadId": "ffffffffffffffffffffffffffffffffffffffff",
                "added": "2026-01-02T00:00:00Z",
            },
            {
                "id": 20,
                "seriesId": 7,
                "title": "Series.S01E03.mkv.exe",
                "downloadId": HASH,
                "added": "2026-01-01T00:00:00Z",
            },
        ]
        target = app.removal_target(records, HASH.lower())
        self.assertIsNotNone(target)
        assert target is not None
        self.assertEqual(target["id"], 20)
        others = [
            row
            for row in records
            if row["seriesId"] == target["seriesId"] and row["id"] != target["id"]
        ]
        self.assertEqual([row["id"] for row in others], [50])

    def test_missing_when_hash_is_not_in_the_queue(self) -> None:
        records = [
            {
                "id": 50,
                "seriesId": 7,
                "title": "Series.S01E04.Real.Episode",
                "downloadId": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            }
        ]
        self.assertIsNone(app.removal_target(records, HASH))

    def test_ignores_rows_without_a_download_id(self) -> None:
        records = [{"id": 1, "seriesId": 7, "title": "pending", "downloadId": None}]
        self.assertIsNone(app.removal_target(records, HASH))


class MessageTests(unittest.TestCase):
    def test_ntfy_title_and_body(self) -> None:
        self.assertEqual(app.NTFY_TITLE, "Sonarr - Download Removed")
        text = app.ntfy_message("Show.exe")
        self.assertIn("Show.exe", text)
        self.assertIn("Deleted and blocklisted", text)

    def test_ntfy_click_opens_the_blocklist(self) -> None:
        self.assertEqual(
            app.blocklist_click_url("https://sonarr.example"),
            "https://sonarr.example/activity/blocklist",
        )
        self.assertEqual(
            app.blocklist_click_url("https://sonarr.example/"),
            "https://sonarr.example/activity/blocklist",
        )
        self.assertEqual(
            app.blocklist_click_url("https://sonarr.example/sonarr"),
            "https://sonarr.example/sonarr/activity/blocklist",
        )
        self.assertEqual(
            app.blocklist_click_url("https://sonarr.example/activity/blocklist"),
            "https://sonarr.example/activity/blocklist",
        )
        self.assertEqual(app.blocklist_click_url("  "), "")


if __name__ == "__main__":
    unittest.main()
