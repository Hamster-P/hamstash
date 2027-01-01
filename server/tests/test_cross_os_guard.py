"""跨操作系统迁移防呆:路径 OS 风格分类,以及「后端运行 OS ↔ 目标路径 OS」的放行/拒绝判定。

PUT /settings 里的防呆逻辑等价于:fam = classify_path_os(path);当 fam 既不是 unknown 也不等于
后端当前运行的 OS 时,拒绝。这里直接测这条判定的输入(分类)与规则,避免走完整 HTTP(会触发
lifespan 对真实库目录上锁,污染环境)。
"""
import unittest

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


class IsLinuxRuntimeTests(unittest.TestCase):
    def test_returns_bool(self):
        self.assertIsInstance(paths.is_linux_runtime(), bool)


if __name__ == "__main__":
    unittest.main()
