import contextlib
import io
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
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

    def test_small_exe_beside_a_large_episode_is_kept(self) -> None:
        files = [
            {"path": "episode.mkv", "size": 1_000_000_000},
            {"path": "notes.exe", "size": 10_000},
        ]
        self.assertEqual(app.classify_files(files), "keep")

    def test_exe_just_under_75_percent_is_kept(self) -> None:
        files = [
            {"path": "Show.exe", "size": 749},
            {"path": "readme/readme.mkv", "size": 251},
        ]
        self.assertEqual(app.classify_files(files), "keep")

    def test_exe_at_exactly_75_percent_is_removed(self) -> None:
        files = [
            {"path": "Show.exe", "size": 750},
            {"path": "readme/readme.mkv", "size": 250},
        ]
        self.assertEqual(app.classify_files(files), "remove-share")

    def test_exe_over_75_percent_is_removed(self) -> None:
        files = [
            {
                "path": "Ghosts.2021.S06E05.1080p.WEB.h264-EDITH/Ghosts.2021.S06E05.1080p.WEB.h264-EDITH.exe",
                "size": 1_201_588_661,
            },
            {"path": "Ghosts.2021.S06E05.1080p.WEB.h264-EDITH/readme/readme.mkv", "size": 220_131_046},
        ]
        self.assertEqual(app.classify_files(files), "remove-share")
        chosen = app.qualifying_exe(files)
        self.assertIsNotNone(chosen)
        assert chosen is not None
        self.assertTrue(chosen[0].endswith(".exe"))
        self.assertEqual(app.format_share(chosen[1], chosen[2]), "84.5%")

    def test_exe_sizes_are_not_added_together(self) -> None:
        files = [
            {"path": "episode.mkv", "size": 600},
            {"path": "a.exe", "size": 200},
            {"path": "b.exe", "size": 200},
        ]
        self.assertEqual(app.classify_files(files), "keep")

    def test_zero_size_multi_file_torrent_is_kept(self) -> None:
        files = [{"path": "Show.exe", "size": 0}, {"path": "readme.mkv", "size": 0}]
        self.assertEqual(app.classify_files(files), "keep")

    def test_single_tiny_exe_still_uses_the_single_file_rule(self) -> None:
        self.assertEqual(app.classify_files([{"path": "Show.exe", "size": 1}]), "remove")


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


class VersionTests(unittest.TestCase):
    def test_version_flag_prints_the_string_and_exits(self) -> None:
        self.assertEqual(app.VERSION, "v1.2")
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            with self.assertRaises(SystemExit) as caught:
                app.main(["--version"])
        self.assertEqual(caught.exception.code, 0)
        self.assertEqual(output.getvalue().strip(), "v1.2")


class MessageTests(unittest.TestCase):
    def test_ntfy_title_and_body(self) -> None:
        self.assertEqual(app.NTFY_TITLE, "Sonarr - Download Removed")
        text = app.ntfy_message("Show.exe")
        self.assertIn("Show.exe", text)
        self.assertIn("Single .exe file.", text)
        self.assertIn("Deleted and blocklisted", text)
        share = app.ntfy_message("Show.exe", "remove-share")
        self.assertIn("The .exe is at least 75% of the torrent.", share)
        self.assertIn("Deleted and blocklisted", share)
        self.assertNotIn("Single .exe file.", share)
        imported = app.ntfy_message("Show.exe", "remove-share", imported=True)
        self.assertIn("Imported episode deleted.", imported)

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


class LabelTests(unittest.TestCase):
    def test_watches_the_download_and_post_import_categories(self) -> None:
        self.assertEqual(app.watched_labels("sonarr", "sonarr-done"), ("sonarr", "sonarr-done"))
        self.assertEqual(app.watched_labels("sonarr", ""), ("sonarr",))
        self.assertEqual(app.watched_labels("sonarr", "sonarr"), ("sonarr",))

    def test_imported_files_are_only_this_download(self) -> None:
        records = [
            {
                "eventType": "downloadFolderImported",
                "downloadId": HASH,
                "data": {"fileId": "99723", "importedPath": "/export/Series/Show/episode.mkv"},
            },
            {
                "eventType": "downloadFolderImported",
                "downloadId": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                "data": {"fileId": "1", "importedPath": "/export/Series/Show/other.mkv"},
            },
            {
                "eventType": "grabbed",
                "downloadId": HASH,
                "data": {"fileId": "2", "importedPath": "/export/Series/Show/nope.mkv"},
            },
        ]
        self.assertEqual(
            app.imported_episode_files(records, HASH),
            [(99723, "/export/Series/Show/episode.mkv")],
        )

    def test_blocklist_row_uses_sonarr_database_shape(self) -> None:
        records = [
            {
                "eventType": "grabbed",
                "downloadId": HASH,
                "seriesId": 95,
                "episodeId": 47391,
                "sourceTitle": "Show.S01E01",
                "quality": {
                    "quality": {"id": 5, "name": "WEBDL-720p"},
                    "revision": {"version": 1, "real": 0, "isRepack": False},
                },
                "languages": [{"id": 1, "name": "English"}],
                "data": {
                    "indexer": "Example",
                    "size": "120",
                    "publishedDate": "2026-12-18T12:48:10Z",
                    "protocol": "2",
                    "indexerFlags": "0",
                    "releaseType": "SingleEpisode",
                },
            }
        ]
        row = app.blocklist_from_grab(records, HASH, datetime(2026, 12, 19, tzinfo=timezone.utc))
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["series_id"], 95)
        self.assertEqual(row["episode_ids"], "[47391]")
        self.assertEqual(row["quality"], '{"quality":5,"revision":{"version":1,"real":0,"isRepack":false}}')
        self.assertEqual(row["languages"], "[1]")
        self.assertEqual(row["protocol"], 2)
        self.assertEqual(row["release_type"], 1)
        self.assertEqual(row["info_hash"], HASH)

    def test_blocklist_insert_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "sonarr.db"
            connection = sqlite3.connect(database)
            connection.execute(
                """
                create table Blocklist (
                    Id integer primary key autoincrement,
                    SeriesId integer not null,
                    EpisodeIds text not null,
                    SourceTitle text not null,
                    Quality text not null,
                    Date datetime not null,
                    PublishedDate datetime,
                    Size integer,
                    Protocol integer,
                    Indexer text,
                    Message text,
                    TorrentInfoHash text,
                    Languages text not null,
                    IndexerFlags integer not null default 0,
                    ReleaseType integer not null default 0
                )
                """
            )
            connection.commit()
            connection.close()
            row = {
                "series_id": 95,
                "episode_ids": "[47391]",
                "source_title": "Show.S01E01",
                "quality": '{"quality":5,"revision":{"version":1,"real":0,"isRepack":false}}',
                "date": "2026-12-19 00:00:00.0000000Z",
                "published": "2026-12-18 12:48:10.0000000Z",
                "size": 120,
                "protocol": 2,
                "indexer": "Example",
                "message": "sonarr-exe-remover",
                "info_hash": HASH,
                "languages": "[1]",
                "indexer_flags": 0,
                "release_type": 1,
            }
            app.add_blocklist_row(database, row)
            app.add_blocklist_row(database, row)
            self.assertTrue(app.blocklist_has_hash(database, 95, HASH.lower()))
            connection = sqlite3.connect(database)
            count = connection.execute("select count(*) from Blocklist").fetchone()[0]
            connection.close()
            self.assertEqual(count, 1)


class TorrentFolderTests(unittest.TestCase):
    def test_uses_the_single_directory_under_the_save_path(self) -> None:
        folder = app.torrent_folder(
            "/export/Temporary/Deluge/Completed",
            [
                "Show/Show.exe",
                "Show/readme/readme.mkv",
            ],
        )
        self.assertEqual(folder, Path("/export/Temporary/Deluge/Completed/Show").resolve())

    def test_files_directly_in_the_save_path_have_no_folder(self) -> None:
        self.assertIsNone(
            app.torrent_folder("/export/Temporary/Deluge/Completed", ["Show.exe", "readme.mkv"])
        )

    def test_two_top_level_directories_have_no_folder(self) -> None:
        self.assertIsNone(
            app.torrent_folder(
                "/export/Temporary/Deluge/Completed",
                ["Show/Show.exe", "Other/readme.mkv"],
            )
        )

    def test_a_path_outside_the_save_path_has_no_folder(self) -> None:
        self.assertIsNone(
            app.torrent_folder(
                "/export/Temporary/Deluge/Completed",
                ["../Other/Show.exe"],
            )
        )

    def test_delete_removes_only_the_torrent_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "Show"
            (folder / "readme").mkdir(parents=True)
            (folder / "Show.exe").write_bytes(b"MZ")
            (folder / "readme" / "readme.mkv").write_bytes(b"mkv")
            (root / "other.mkv").write_text("stay")
            app._delete_torrent_folder(folder, str(root))
            self.assertFalse(folder.exists())
            self.assertTrue((root / "other.mkv").is_file())

    def test_delete_refuses_the_save_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "keep.txt").write_text("x")
            with self.assertRaises(RuntimeError):
                app._delete_torrent_folder(root, str(root))
            self.assertTrue((root / "keep.txt").is_file())

    def test_listed_files_leave_the_rest_of_the_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Show.exe").write_bytes(b"MZ")
            (root / "readme.mkv").write_bytes(b"mkv")
            (root / "other.mkv").write_text("stay")
            app._delete_listed_files(str(root), ["Show.exe", "readme.mkv"])
            self.assertFalse((root / "Show.exe").exists())
            self.assertFalse((root / "readme.mkv").exists())
            self.assertTrue((root / "other.mkv").is_file())


if __name__ == "__main__":
    unittest.main()
