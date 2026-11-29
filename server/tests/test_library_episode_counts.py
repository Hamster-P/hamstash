"""角标从列表完成同步，不依赖进入详情页纠偏。"""
import io
import asyncio
import time
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import BackgroundTasks, HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import models
from routers import library
from services import organize
from services.runtime_logging import configure_stdio


class EpisodeCountTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "library"
        self.folder = "乱世千金倪亚‧利斯顿 [bgm-624085]"
        self.anime = self.root / self.folder
        self.season = self.anime / "Season 01"
        self.season.mkdir(parents=True)
        self.engine = create_engine("sqlite:///" + str(Path(self.temp.name) / "test.db"),
                                    connect_args={"check_same_thread": False})
        models.Base.metadata.create_all(self.engine)
        self.addCleanup(self.engine.dispose)
        self.sessions = sessionmaker(bind=self.engine)
        self.db = self.sessions()
        self.addCleanup(self.db.close)
        self.db.add_all([
            models.AppSetting(key="library_root", value=str(self.root)),
            models.AppSetting(key="library_unwatched_badge_enabled", value="true"),
            models.LocalMedia(folder_name=self.folder, episode_file_count=8, watched_episode_count=8),
        ])
        for number in range(1, 8):
            name = f"Anime - S01E{number:02}.mkv"
            (self.season / name).write_bytes(b"video")
            self.db.add(models.PlaybackRecord(folder_name=self.folder, filename=name, is_stale=False))
        (self.season / "Anime - S01E02.mp4").write_bytes(b"video")
        self.db.add(models.PlaybackRecord(folder_name=self.folder, filename="Anime - S01E02.mp4", is_stale=False))
        self.db.commit()
        self.initialize_inventory()
        self.session_patch = patch.object(library, "SessionLocal", self.sessions)
        self.session_patch.start()
        self.addCleanup(self.session_patch.stop)
        database_patch = patch("database.SessionLocal", self.sessions)
        database_patch.start()
        self.addCleanup(database_patch.stop)

    def initialize_inventory(self):
        # Windows 目录枚举缓存可能短暂晚于新文件关闭；与恢复重试一样等待稳定快照。
        for attempt in range(5):
            try:
                library.recompute_episode_counts(self.db, self.folder)
                return
            except OSError:
                if attempt == 4:
                    raise
                time.sleep(.02)

    def tearDown(self):
        self.session_patch.stop()
        self.db.close()
        self.engine.dispose()
        self.temp.cleanup()

    def add_eighth(self):
        stamp = self.season.stat().st_mtime_ns
        (self.season / "Anime - S01E08.mkv").write_bytes(b"video")
        os.utime(self.season, ns=(stamp + 1_000_000_000, stamp + 1_000_000_000))

    async def test_explicit_scan_finds_new_episode_without_detail(self):
        self.add_eighth()
        before = await library.list_library_animes(BackgroundTasks(), self.db)
        self.assertEqual(before[0]["unwatched_count"], 0)
        self.assertEqual(library._reconcile_episode_counts(self.root), [])
        self.db.expire_all()
        after = await library.list_library_animes(BackgroundTasks(), self.db)
        self.assertEqual(after[0]["episode_file_count"], 9)
        self.assertEqual(after[0]["watched_episode_count"], 8)
        self.assertEqual(after[0]["unwatched_count"], 1)

    async def test_reading_list_never_scans(self):
        with patch.object(library, "scan_local_folder_structure", side_effect=AssertionError("unexpected scan")):
            for _ in range(2):
                result = await library.list_library_animes(BackgroundTasks(), self.db)
                self.assertEqual(result[0]["unwatched_count"], 0)

    def test_scan_during_organize_requests_retry(self):
        self.add_eighth()
        library._count_task_begin()
        try:
            self.assertTrue(library._scan_and_update_library(BackgroundTasks(), self.db)["pending"])
        finally:
            library._count_task_end()
        self.assertEqual(library._reconcile_episode_counts(self.root), [])
        self.db.expire_all()
        media = self.db.query(models.LocalMedia).one()
        self.assertEqual(media.episode_file_count - media.watched_episode_count, 1)

    async def test_concurrent_scan_requests_share_one_job(self):
        def slow_scan(*args):
            time.sleep(.05)
            return {"pending": False}
        with patch.object(library, "_scan_and_update_library", side_effect=slow_scan) as scan:
            results = await asyncio.gather(
                library.scan_and_update_library(BackgroundTasks(), self.db),
                library.scan_and_update_library(BackgroundTasks(), self.db))
        self.assertEqual(scan.call_count, 1)
        self.assertTrue(all(not item["pending"] for item in results))

    def test_old_scan_cannot_overwrite_newer_count(self):
        original_read = library._read_episode_structure
        def scan_then_update(db, root, media):
            result = original_read(db, root, media)
            with self.sessions() as newer:
                current = newer.query(models.LocalMedia).one()
                current.episode_file_count = 10
                current.episode_count_updated_at = datetime.now() + timedelta(seconds=1)
                newer.commit()
            return result
        with patch.object(library, "_read_episode_structure", side_effect=scan_then_update):
            self.assertEqual(library._reconcile_episode_counts(self.root), [self.folder])
        self.db.expire_all()
        self.assertEqual(self.db.query(models.LocalMedia).one().episode_file_count, 10)

    def test_failed_read_preserves_counts_inventory_and_history(self):
        self.add_eighth()
        def failing_walk(path, **kwargs):
            kwargs["onerror"](PermissionError("SMB unavailable"))
            return iter(())
        with patch.object(library.os, "walk", side_effect=failing_walk):
            self.assertEqual(library._reconcile_episode_counts(self.root), [self.folder])
        self.db.expire_all()
        media = self.db.query(models.LocalMedia).one()
        self.assertEqual((media.episode_file_count, media.watched_episode_count), (8, 8))
        self.assertEqual(self.db.query(models.PlaybackRecord).filter_by(is_stale=True).count(), 0)

    def test_changed_directory_is_not_committed(self):
        media = self.db.query(models.LocalMedia).one()
        with patch.object(library, "_folder_structure_signature", side_effect=[(1, frozenset()), (2, frozenset())]):
            with self.assertRaises(OSError):
                library._read_episode_structure(self.db, self.root, media)
        self.assertEqual(media.episode_file_count, 8)

    def test_nested_manual_add_delete_found_even_with_same_shallow_signature(self):
        nested = self.season / "Extras"
        nested.mkdir()
        self.initialize_inventory()
        original_signature = library._folder_structure_signature(self.anime)
        video = nested / "Anime - S01E08.mkv"
        video.write_bytes(b"new")
        self.assertEqual(library._folder_structure_signature(self.anime), original_signature)
        self.assertEqual(library._reconcile_episode_counts(self.root), [])
        self.db.expire_all()
        self.assertEqual(self.db.query(models.LocalMedia).one().episode_file_count, 9)
        video.unlink()
        self.assertEqual(library._reconcile_episode_counts(self.root), [])
        self.db.expire_all()
        self.assertEqual(self.db.query(models.LocalMedia).one().episode_file_count, 8)

    def test_archive_is_incremental_and_retry_is_idempotent(self):
        self.add_eighth()
        self.db.add(models.RenamedFile(torrent_hash="test", original_path="08.mkv", status="done",
            target_relative_path=self.folder + "/Season 01/Anime - S01E08.mkv"))
        self.db.commit()
        with patch.object(library, "scan_local_folder_structure", side_effect=AssertionError("archive rescanned")):
            for _ in range(2):
                self.assertTrue(organize._refresh_episode_count(self.db, self.folder, "test", ["08.mkv"]))
        media = self.db.query(models.LocalMedia).one()
        self.assertEqual((media.episode_file_count, media.watched_episode_count), (9, 8))

    def test_archive_missing_target_does_not_count_or_clear_cache(self):
        self.db.add(models.RenamedFile(torrent_hash="test", original_path="08.mkv", status="done",
            target_relative_path=self.folder + "/Season 01/Anime - S01E08.mkv"))
        self.db.commit()
        self.assertFalse(organize._refresh_episode_count(self.db, self.folder, "test", ["08.mkv"]))
        media = self.db.query(models.LocalMedia).one()
        self.assertEqual((media.episode_file_count, media.watched_episode_count), (8, 8))

    async def test_location_change_waits_until_qb_finishes_moving(self):
        with patch.object(organize.qbittorrent_client, "get_torrents_by_hashes", new=AsyncMock(side_effect=[
            [{"save_path": "D:/library", "state": "moving"}],
            [{"save_path": "D:/library", "state": "stalledUP"}],
        ])) as torrents, patch.object(organize.asyncio, "sleep", new=AsyncMock()):
            self.assertTrue(await organize._wait_for_location_change("test", "D:/library"))
        self.assertEqual(torrents.await_count, 2)

    def test_archive_failed_commit_recovers_without_double_counting(self):
        self.add_eighth()
        self.db.add(models.RenamedFile(torrent_hash="test", original_path="08.mkv", status="done",
            target_relative_path=self.folder + "/Season 01/Anime - S01E08.mkv"))
        self.db.commit()
        with patch.object(self.db, "commit", side_effect=OSError("database unavailable")):
            self.assertFalse(organize._refresh_episode_count(self.db, self.folder, "test", ["08.mkv"]))
        self.assertEqual(self.db.query(models.LocalMedia).one().episode_file_count, 8)
        self.assertTrue(organize._refresh_episode_count(self.db, self.folder, "test", ["08.mkv"]))
        self.assertEqual(self.db.query(models.LocalMedia).one().episode_file_count, 9)

    def test_full_scan_registers_new_folder_without_qbittorrent(self):
        season = self.root / "New anime" / "Season 01"
        season.mkdir(parents=True)
        for number in range(3):
            (season / f"S01E{number + 1:02}.mkv").write_bytes(b"video")
        with patch.object(organize.qbittorrent_client, "test_connection", side_effect=AssertionError("scan needs no qB")):
            result = library._scan_and_update_library(BackgroundTasks(), self.db)
        if result["pending"]:
            result = library._scan_and_update_library(BackgroundTasks(), self.db, set(result["retry_folders"]))
        self.assertFalse(result["pending"])
        self.db.expire_all()
        media = self.db.query(models.LocalMedia).filter_by(folder_name="New anime").one()
        self.assertEqual((media.episode_file_count, media.watched_episode_count), (3, 0))

    def test_offline_root_never_deletes_existing_library(self):
        with patch.object(library.Path, "is_dir", return_value=False):
            with self.assertRaises(HTTPException) as error:
                library._scan_and_update_library(BackgroundTasks(), self.db)
        self.assertEqual(error.exception.status_code, 503)
        self.assertEqual(self.db.query(models.LocalMedia).count(), 1)

    def test_partial_retry_does_not_scan_other_folders(self):
        with patch.object(library, "repair_split_bgm_folders", side_effect=AssertionError("repeated full scan")):
            result = library._scan_and_update_library(BackgroundTasks(), self.db, {self.folder})
        self.assertFalse(result["pending"])

    def test_manual_folder_rename_keeps_matching_watch_history(self):
        media = self.db.query(models.LocalMedia).one()
        media.bgm_id = 624085
        self.db.commit()
        new_name = "Renamed anime [bgm-624085]"
        self.anime.rename(self.root / new_name)
        result = library._scan_and_update_library(BackgroundTasks(), self.db)
        if result["pending"]:
            result = library._scan_and_update_library(BackgroundTasks(), self.db, set(result["retry_folders"]))
        self.assertFalse(result["pending"])
        self.db.expire_all()
        media = self.db.query(models.LocalMedia).one()
        self.assertEqual(media.folder_name, new_name)
        self.assertEqual((media.episode_file_count, media.watched_episode_count), (8, 8))
        self.assertEqual(self.db.query(models.PlaybackRecord).filter_by(folder_name=new_name).count(), 8)

    def test_watch_and_unwatch_update_inventory_without_scanning(self):
        self.add_eighth()
        library._reconcile_episode_counts(self.root)
        self.db.expire_all()
        request = library.WatchedRequest(folder_name=self.folder, filename="Anime - S01E08.mkv")
        with patch.object(library, "scan_local_folder_structure", side_effect=AssertionError("watch rescanned")):
            library.mark_as_watched(request, self.db)
            library.mark_as_watched(request, self.db)
            self.assertEqual(self.db.query(models.LocalMedia).one().watched_episode_count, 9)
            library.unmark_watched(request, self.db)
            self.assertEqual(self.db.query(models.LocalMedia).one().watched_episode_count, 8)

    async def test_unicode_title_organizes_updates_count_and_finishes(self):
        staging = Path(self.temp.name) / "下载临时文件夹" / self.folder
        staging.mkdir(parents=True)
        folder = models.AnimeFolder(staging_folder=str(staging), anime_title="乱世千金倪亚‧利斯顿",
                                    main_bgm_id=624085, season_bgm_id=624085, auto_rename=True)
        self.db.add(folder)
        self.db.commit()
        original = "Anime - 08.mkv"
        (self.anime / original).write_bytes(b"new video")
        context = {"folder": folder, "target_root": str(self.anime), "library_root": str(self.root), "already_at_target": True}
        season = {"episode_offset": 0, "season_total_eps": 12, "season_hint": folder.anime_title,
                  "platform": "TV", "season_ordinal": 1}

        async def rename(torrent_hash, old, new):
            source = self.anime / old.replace("\\", "/")
            target = self.anime / new.replace("\\", "/")
            target.parent.mkdir(parents=True, exist_ok=True)
            source.rename(target)

        output = io.BytesIO()
        stdout = io.TextIOWrapper(output, encoding="gbk", errors="strict")
        with patch("sys.stdout", stdout), patch("sys.stderr", io.StringIO()), \
                patch.object(organize, "_resolve_organize_context", new=AsyncMock(return_value=context)), \
                patch.object(organize, "_resolve_season_context", new=AsyncMock(return_value=season)), \
                patch.object(organize.qbittorrent_client, "get_torrent_files", new=AsyncMock(return_value=[{"name": original}, {"name": "Anime - 09.mkv", "priority": 0, "progress": 0}])), \
                patch.object(organize.qbittorrent_client, "rename_torrent_file", new=AsyncMock(side_effect=rename)), \
                patch.object(organize.qbittorrent_client, "get_torrents_by_save_path", new=AsyncMock(return_value=[])), \
                patch.object(organize.qbittorrent_client, "add_torrent_tags", new=AsyncMock()) as tags:
            configure_stdio()
            await organize._organize_single_torrent(self.db, {"hash": "test", "name": original})
            stdout.flush()
        self.assertIn("倪亚‧利斯顿", output.getvalue().decode("utf-8"))
        self.assertFalse(staging.exists())
        tags.assert_awaited_once_with("test", "hub-organized")
        self.db.expire_all()
        media = self.db.query(models.LocalMedia).one()
        self.assertEqual(media.episode_file_count - media.watched_episode_count, 1)


class RuntimeLoggingTests(unittest.TestCase):
    def test_gbk_stdout_and_stderr_accept_title_and_invalid_unicode(self):
        out_bytes, err_bytes = io.BytesIO(), io.BytesIO()
        stdout = io.TextIOWrapper(out_bytes, encoding="gbk", errors="strict")
        stderr = io.TextIOWrapper(err_bytes, encoding="gbk", errors="strict")
        with patch("sys.stdout", stdout), patch("sys.stderr", stderr):
            with self.assertRaises(UnicodeEncodeError):
                print("倪亚‧利斯顿")
            configure_stdio()
            print("倪亚‧利斯顿")
            print("路径\udcff", file=stderr)
        self.assertIn("倪亚‧利斯顿", out_bytes.getvalue().decode("utf-8"))
        self.assertIn("\\udcff", err_bytes.getvalue().decode("utf-8"))
