"""跨操作系统迁移防呆:路径 OS 风格分类,以及「后端运行 OS ↔ 目标路径 OS」的放行/拒绝判定。

PUT /settings 里的防呆逻辑等价于:fam = classify_path_os(path);当 fam 既不是 unknown 也不等于
后端当前运行的 OS 时,拒绝。这里直接测这条判定的输入(分类)与规则,避免走完整 HTTP(会触发
lifespan 对真实库目录上锁,污染环境)。
"""
import os
import unittest
from unittest.mock import patch

import config_store
import paths


class ClassifyPathOsTests(unittest.TestCase):
    def test_windows_drive(self):
        self.assertEqual(paths.classify_path_os(r"D:\AnimeLibrary"), "windows")
        self.assertEqual(paths.classify_path_os("C:/anime"), "windows")

    def test_windows_unc(self):
        self.assertEqual(paths.classify_path_os(r"\\nas\anime"), "windows")
        self.assertEqual(paths.classify_path_os("//nas/anime"), "windows")

    def test_linux_abs(self):
        self.assertEqual(paths.classify_path_os("/anime"), "linux")
        self.assertEqual(paths.classify_path_os("/volume1/anime/测试"), "linux")

    def test_unknown(self):
        # 空串 / 相对路径:拿不准,交给调用方放行(不拦首次从空配置)
        self.assertEqual(paths.classify_path_os(""), "unknown")
        self.assertEqual(paths.classify_path_os("   "), "unknown")
        self.assertEqual(paths.classify_path_os("relative/dir"), "unknown")

    def test_unc_checked_before_single_slash(self):
        # //nas 必须判成 windows(UNC),不能因为以 / 开头被误判成 linux
        self.assertEqual(paths.classify_path_os("//nas/share"), "windows")


class CrossOsRuleTests(unittest.TestCase):
    """复刻 PUT /settings 的拒绝规则,锁定行为:不同 OS 互禁,同 OS 与 unknown 放行。"""

    @staticmethod
    def _rejected(runtime_os: str, path: str) -> bool:
        fam = paths.classify_path_os(path)
        return fam != "unknown" and fam != runtime_os

    def test_linux_runtime_rejects_windows_paths(self):
        self.assertTrue(self._rejected("linux", r"D:\AnimeLibrary"))
        self.assertTrue(self._rejected("linux", r"\\nas\anime"))

    def test_windows_runtime_rejects_linux_paths(self):
        self.assertTrue(self._rejected("windows", "/anime"))

    def test_same_os_allowed(self):
        self.assertFalse(self._rejected("linux", "/anime"))
        self.assertFalse(self._rejected("windows", r"D:\AnimeLibrary"))
        self.assertFalse(self._rejected("windows", r"\\nas\anime"))

    def test_unknown_allowed_both(self):
        # 从空配置首次设置时不拦
        self.assertFalse(self._rejected("linux", ""))
        self.assertFalse(self._rejected("windows", ""))


class DropCrossOsRootsTests(unittest.TestCase):
    """read_ini 读出的持久化值里,跨 OS 的 library_root/download_root 要被丢弃,
    回退到 DEFAULTS(env 播种)。同 OS / unknown / 缺省保留。"""

    def test_linux_runtime_drops_windows_roots(self):
        with patch.object(config_store, "is_linux_runtime", return_value=True):
            section = {"library_root": r"D:\AnimeLibrary", "download_root": r"D:\dl", "foo": "bar"}
            config_store._drop_cross_os_roots(section)
            self.assertNotIn("library_root", section)   # 跨 OS 废值被丢
            self.assertNotIn("download_root", section)
            self.assertEqual(section.get("foo"), "bar")  # 其他键不动

    def test_linux_runtime_keeps_linux_roots(self):
        with patch.object(config_store, "is_linux_runtime", return_value=True):
            section = {"library_root": "/anime", "download_root": "/downloads"}
            config_store._drop_cross_os_roots(section)
            self.assertEqual(section["library_root"], "/anime")   # 同 OS 保留=用户后期改的有效
            self.assertEqual(section["download_root"], "/downloads")

    def test_windows_runtime_drops_linux_roots(self):
        with patch.object(config_store, "is_linux_runtime", return_value=False):
            section = {"library_root": "/anime"}
            config_store._drop_cross_os_roots(section)
            self.assertNotIn("library_root", section)

    def test_missing_keys_noop(self):
        with patch.object(config_store, "is_linux_runtime", return_value=True):
            section = {"other": "x"}
            config_store._drop_cross_os_roots(section)
            self.assertEqual(section, {"other": "x"})


class PathLockTests(unittest.TestCase):
    """部署环境给了 LIBRARY_ROOT/DOWNLOAD_ROOT(Docker 挂载点)时,对应路径锁定、客户端不可改。"""

    def test_locked_when_env_set(self):
        with patch.dict(os.environ, {"LIBRARY_ROOT": "/anime", "DOWNLOAD_ROOT": "/downloads"}):
            self.assertTrue(paths.library_root_locked())
            self.assertTrue(paths.download_root_locked())

    def test_unlocked_when_env_absent(self):
        env = {k: v for k, v in os.environ.items()
               if k not in ("LIBRARY_ROOT", "DOWNLOAD_ROOT", "SERVER_PORT")}
        with patch.dict(os.environ, env, clear=True):
            self.assertFalse(paths.library_root_locked())
            self.assertFalse(paths.download_root_locked())
            self.assertFalse(paths.server_port_locked())

    def test_server_port_locked_when_env_set(self):
        with patch.dict(os.environ, {"SERVER_PORT": "17420"}):
            self.assertTrue(paths.server_port_locked())

    def test_locked_setting_value(self):
        with patch.dict(os.environ, {"LIBRARY_ROOT": "/anime"}):
            self.assertEqual(paths.locked_setting_value("library_root"), "/anime")
        env = {k: v for k, v in os.environ.items() if k != "DOWNLOAD_ROOT"}
        with patch.dict(os.environ, env, clear=True):
            self.assertIsNone(paths.locked_setting_value("download_root"))
        # 非锁定键永远 None
        self.assertIsNone(paths.locked_setting_value("player_mode"))


class LockedOverrideTests(unittest.TestCase):
    """锁定的键,所有读取点都确定性地返回 env 值,凌驾持久化旧值。"""

    def test_get_setting_returns_env_when_locked(self):
        from services.common import get_setting
        with patch.dict(os.environ, {"LIBRARY_ROOT": "/anime"}):
            # 锁定时在查 DB 之前就返回,db 传 None 也不会被触碰
            self.assertEqual(get_setting(None, "library_root", "fallback"), "/anime")

    def test_read_ini_overrides_locked_key_with_env(self):
        # 不管 ini/DEFAULTS 里是什么,library_root 都应被 env 覆盖
        with patch.dict(os.environ, {"LIBRARY_ROOT": "/anime"}):
            self.assertEqual(config_store.read_ini().get("library_root"), "/anime")


class IsLinuxRuntimeTests(unittest.TestCase):
    def test_returns_bool(self):
        self.assertIsInstance(paths.is_linux_runtime(), bool)


if __name__ == "__main__":
    unittest.main()
