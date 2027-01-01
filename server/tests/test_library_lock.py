"""媒体库身份/占用锁的判定与读写。"""
import tempfile
import time
import unittest
from pathlib import Path

from services import library_lock as L


class DecideTests(unittest.TestCase):
    """decide 的纯判定逻辑(不碰磁盘)。"""

    def test_no_lock_is_new_normal(self):
        d = L.decide(None, "srv-A", now=1000.0)
        self.assertEqual(d.mode, L.MODE_NORMAL)
        self.assertTrue(d.should_claim)
        self.assertEqual(d.reason, "new")
        self.assertTrue(d.library_id.startswith("lib-"))

    def test_my_own_lock_is_reclaimed(self):
        existing = L.build_lock("lib-1", "srv-A", now=1000.0)
        d = L.decide(existing, "srv-A", now=1000.0 + 5)
        self.assertEqual(d.mode, L.MODE_NORMAL)
        self.assertTrue(d.should_claim)
        self.assertEqual(d.library_id, "lib-1")
        self.assertEqual(d.reason, "mine")

    def test_fresh_other_owner_is_readonly(self):
        existing = L.build_lock("lib-1", "srv-A", now=1000.0)
        d = L.decide(existing, "srv-B", now=1000.0 + 10)
        self.assertEqual(d.mode, L.MODE_READONLY)
        self.assertFalse(d.should_claim)
        self.assertEqual(d.reason, "occupied")
        self.assertEqual(d.occupant["instance_id"], "srv-A")
        self.assertEqual(d.library_id, "lib-1")

    def test_stale_other_owner_is_taken_over(self):
        existing = L.build_lock("lib-1", "srv-A", now=1000.0)
        d = L.decide(existing, "srv-B", now=1000.0 + L.OWNER_TTL_SECONDS + 1)
        self.assertEqual(d.mode, L.MODE_NORMAL)
        self.assertTrue(d.should_claim)
        self.assertEqual(d.reason, "stale")
        self.assertEqual(d.library_id, "lib-1")  # 接管保留库身份

    def test_boundary_exactly_at_ttl_still_live(self):
        existing = L.build_lock("lib-1", "srv-A", now=1000.0)
        d = L.decide(existing, "srv-B", now=1000.0 + L.OWNER_TTL_SECONDS)
        self.assertEqual(d.mode, L.MODE_READONLY)

    def test_empty_owner_is_free(self):
        d = L.decide({"library_id": "lib-1", "owner": None}, "srv-B", now=1000.0)
        self.assertEqual(d.mode, L.MODE_NORMAL)
        self.assertTrue(d.should_claim)

    def test_missing_library_id_gets_fresh_one(self):
        d = L.decide({"owner": None}, "srv-B", now=1000.0)
        self.assertTrue(d.library_id.startswith("lib-"))


class LockFileIOTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_read_missing_returns_none(self):
        self.assertIsNone(L.read_lock(self.root))

    def test_read_garbage_returns_none(self):
        L.lock_path(self.root).write_text("not json", encoding="utf-8")
        self.assertIsNone(L.read_lock(self.root))

    def test_write_then_read_roundtrip(self):
        data = L.build_lock("lib-x", "srv-A", now=1234.0)
        self.assertTrue(L.write_lock(self.root, data))
        back = L.read_lock(self.root)
        self.assertEqual(back["library_id"], "lib-x")
        self.assertEqual(back["owner"]["instance_id"], "srv-A")
        self.assertEqual(back["owner"]["heartbeat_ts"], 1234)

    def test_is_occupied_by_other(self):
        L.write_lock(self.root, L.build_lock("lib-x", "srv-A", now=time.time()))
        self.assertTrue(L.is_occupied_by_other(self.root, my_instance_id="srv-B"))
        self.assertFalse(L.is_occupied_by_other(self.root, my_instance_id="srv-A"))

    def test_is_occupied_stale_is_free(self):
        L.write_lock(self.root, L.build_lock("lib-x", "srv-A",
                                             now=time.time() - L.OWNER_TTL_SECONDS - 10))
        self.assertFalse(L.is_occupied_by_other(self.root, my_instance_id="srv-B"))


class AcquireTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        # 每个测试强制一个确定的实例 id,避免读到机器上真实的持久化 id。
        self._orig = L._cached_instance_id
        L._cached_instance_id = "srv-ME"
        self.addCleanup(self._restore)

    def _restore(self):
        L._cached_instance_id = self._orig
        L._state = L.LibraryState()

    def test_acquire_empty_dir_is_normal_and_writes_lock(self):
        st = L.acquire(self.root)
        self.assertEqual(st.mode, L.MODE_NORMAL)
        self.assertFalse(L.is_readonly())
        self.assertIsNotNone(L.read_lock(self.root))
        self.assertEqual(L.read_lock(self.root)["owner"]["instance_id"], "srv-ME")

    def test_acquire_unreachable_dir_is_pending_readonly(self):
        st = L.acquire(self.root / "does-not-exist")
        self.assertEqual(st.mode, L.MODE_READONLY)
        self.assertEqual(st.reason, "unreachable")

    def test_acquire_occupied_is_readonly_with_occupant(self):
        L.write_lock(self.root, L.build_lock("lib-x", "srv-OTHER", now=time.time()))
        st = L.acquire(self.root)
        self.assertEqual(st.mode, L.MODE_READONLY)
        self.assertEqual(st.occupant["instance_id"], "srv-OTHER")
        self.assertEqual(st.library_id, "lib-x")

    def test_heartbeat_detects_steal(self):
        L.acquire(self.root)
        self.assertFalse(L.is_readonly())
        # 别的实例在 TTL 窗口内抢走了锁
        L.write_lock(self.root, L.build_lock("lib-x", "srv-THIEF", now=time.time()))
        st = L.heartbeat(self.root)
        self.assertEqual(st.mode, L.MODE_READONLY)
        self.assertEqual(st.reason, "occupied")

    def test_release_clears_my_owner_keeps_library_id(self):
        L.acquire(self.root)
        lib_id = L.read_lock(self.root)["library_id"]
        L.release(self.root)
        back = L.read_lock(self.root)
        self.assertIsNone(back["owner"])
        self.assertEqual(back["library_id"], lib_id)

    def test_release_does_not_touch_others_lock(self):
        L.write_lock(self.root, L.build_lock("lib-x", "srv-OTHER", now=time.time()))
        L.release(self.root)
        self.assertEqual(L.read_lock(self.root)["owner"]["instance_id"], "srv-OTHER")


if __name__ == "__main__":
    unittest.main()
