"""备份=数据 only:导出抹掉设置;导入保留本后端设置,只还业务数据。

直接测 routers.backup 的 read_app_settings / restore_app_settings 这对底层函数,并复刻
导出(抹设置)和导入(快照本机设置→覆盖→写回)的流程,避免走完整 HTTP。
"""
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from routers import backup


def _make_db(path: Path, settings: dict, business_rows: list[tuple]) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE app_setting (key TEXT PRIMARY KEY, value TEXT)")
        conn.executemany(
            "INSERT INTO app_setting(key, value) VALUES(?, ?)", list(settings.items())
        )
        conn.execute("CREATE TABLE watch_record (id INTEGER PRIMARY KEY, rel_path TEXT)")
        conn.executemany(
            "INSERT INTO watch_record(id, rel_path) VALUES(?, ?)", business_rows
        )
        conn.commit()
    finally:
        conn.close()


def _read(path: Path, table: str, col: str) -> list:
    conn = sqlite3.connect(str(path))
    try:
        return [r[0] for r in conn.execute(f"SELECT {col} FROM {table}")]
    finally:
        conn.close()


class BackupHelpersTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="hamstash_bak_"))

    def tearDown(self):
        for f in self.dir.glob("*"):
            f.unlink(missing_ok=True)

    def test_read_app_settings(self):
        db = self.dir / "a.db"
        _make_db(db, {"library_root": "/anime", "qbit_password": "secret"}, [(1, "x/ep1.mkv")])
        self.assertEqual(
            backup.read_app_settings(db),
            {"library_root": "/anime", "qbit_password": "secret"},
        )

    def test_read_missing_file_returns_empty(self):
        self.assertEqual(backup.read_app_settings(self.dir / "nope.db"), {})

    def test_restore_replaces_settings(self):
        db = self.dir / "b.db"
        _make_db(db, {"library_root": "/old"}, [])
        backup.restore_app_settings(db, {"library_root": "/new", "server_port": "17420"})
        self.assertEqual(
            backup.read_app_settings(db),
            {"library_root": "/new", "server_port": "17420"},
        )

    def test_restore_empty_clears_settings(self):
        db = self.dir / "c.db"
        _make_db(db, {"library_root": "/anime", "qbit_password": "secret"}, [])
        backup.restore_app_settings(db, {})  # 导出语义:抹掉设置
        self.assertEqual(backup.read_app_settings(db), {})

    def test_import_flow_preserves_target_settings_and_restores_data(self):
        """复刻导入:快照目标设置 -> 用备份覆盖 -> 写回目标设置。
        结果应是:业务数据来自备份,设置仍是目标后端自己的(含 qB 不被顶替)。"""
        target = self.dir / "target.db"
        _make_db(
            target,
            {"library_root": r"\\nas\anime", "qbit_password": "target-pw", "server_port": "17420"},
            [(1, "本机旧数据.mkv")],
        )
        backup_file = self.dir / "backup.db"
        _make_db(
            backup_file,
            {"library_root": r"D:\OtherLibrary", "qbit_password": "foreign-pw"},
            [(1, "番A/ep1.mkv"), (2, "番B/ep2.mkv")],
        )

        # 1) 快照目标设置  2) 用备份覆盖目标  3) 写回目标设置
        preserved = backup.read_app_settings(target)
        import shutil
        shutil.move(str(backup_file), str(target))
        backup.restore_app_settings(target, preserved)

        # 业务数据来自备份
        self.assertEqual(sorted(_read(target, "watch_record", "rel_path")),
                         ["番A/ep1.mkv", "番B/ep2.mkv"])
        # 设置仍是目标后端的,没有被备份的环境配置/外来 qB 账密顶替
        restored = backup.read_app_settings(target)
        self.assertEqual(restored.get("library_root"), r"\\nas\anime")
        self.assertEqual(restored.get("qbit_password"), "target-pw")
        self.assertEqual(restored.get("server_port"), "17420")

    def test_fresh_target_import_falls_back_to_defaults(self):
        """全新目标(无设置)导入:设置应为空,由 get_setting 回退 DEFAULTS(新环境预期)。"""
        target = self.dir / "fresh.db"  # 不创建 = 全新,无设置
        backup_file = self.dir / "bak2.db"
        _make_db(backup_file, {"library_root": r"D:\X", "qbit_password": "p"}, [(1, "a.mkv")])

        preserved = backup.read_app_settings(target)  # {}
        import shutil
        shutil.move(str(backup_file), str(target))
        backup.restore_app_settings(target, preserved)

        self.assertEqual(backup.read_app_settings(target), {})  # 外来设置被清掉
        self.assertEqual(_read(target, "watch_record", "rel_path"), ["a.mkv"])  # 数据还在


class VersionGateTests(unittest.TestCase):
    """备份版本门禁:编解码、user_version 读写,以及"高版本备份禁止恢复到低版本"的判定。"""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="hamstash_ver_"))

    def tearDown(self):
        for f in self.dir.glob("*"):
            f.unlink(missing_ok=True)

    def test_encode_monotonic(self):
        self.assertLess(backup._encode_version("0.9.7"), backup._encode_version("0.9.8"))
        self.assertLess(backup._encode_version("0.9.9"), backup._encode_version("0.10.0"))
        self.assertLess(backup._encode_version("0.9.7"), backup._encode_version("1.0.0"))

    def test_encode_bad_input_is_zero(self):
        # unknown / 空 / 旧备份默认 -> 0(最老,恒放行)
        self.assertEqual(backup._encode_version("unknown"), 0)
        self.assertEqual(backup._encode_version(""), 0)
        self.assertEqual(backup._encode_version(None), 0)

    def test_encode_decode_roundtrip(self):
        self.assertEqual(backup._decode_version(backup._encode_version("1.2.3")), "1.2.3")
        self.assertEqual(backup._decode_version(0), "未知")

    def test_user_version_write_read(self):
        db = self.dir / "v.db"
        _make_db(db, {}, [])
        backup._write_user_version(db, backup._encode_version("0.9.8"))
        self.assertEqual(backup._read_user_version(db), backup._encode_version("0.9.8"))

    def test_old_backup_without_stamp_is_allowed(self):
        # 没盖过版本的旧备份 user_version 默认 0,应被视为最老 -> 放行
        db = self.dir / "old.db"
        _make_db(db, {}, [])
        self.assertEqual(backup._read_user_version(db), 0)

    def test_gate_blocks_newer_and_allows_equal_or_older(self):
        current = backup._encode_version("0.9.7")
        # 判定逻辑与 import_backup 中一致
        self.assertTrue(backup._encode_version("0.9.8") > current)   # 更高 -> 拦
        self.assertFalse(backup._encode_version("0.9.7") > current)  # 相等 -> 放
        self.assertFalse(backup._encode_version("0.9.6") > current)  # 更低 -> 放
        self.assertFalse(0 > current)                                 # 旧备份(0)-> 放


if __name__ == "__main__":
    unittest.main()
