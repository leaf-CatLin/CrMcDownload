"""缓存容量、淘汰、过期回收与临时文件唯一性（Issue #1 P1/P2）。"""

import os
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from server_mirror.cache import Cache


def _age(path: Path, seconds: float) -> None:
    """把文件 mtime 往前拨，模拟旧缓存。"""
    stamp = time.time() - seconds
    os.utime(path, (stamp, stamp))


class CapacityTest(unittest.TestCase):
    def test_single_file_limit(self) -> None:
        with TemporaryDirectory() as tmp:
            cache = Cache(tmp, max_bytes=1000, max_file_bytes=50)
            self.assertTrue(cache.allows(0))
            self.assertTrue(cache.allows(50))
            self.assertFalse(cache.allows(51))
            self.assertFalse(cache.allows(2000))

    def test_evicts_oldest_until_under_limit(self) -> None:
        with TemporaryDirectory() as tmp:
            cache = Cache(tmp, max_bytes=100)
            paths = []
            for index, name in enumerate(("a", "b", "c")):
                target = cache.path_for(f"libs/{name}.bin")
                tmp_path, fh = cache.begin_write(target)
                fh.write(b"x" * 40)
                fh.close()
                cache.commit(tmp_path, target, size=40)
                _age(target, 100 - index)  # a 最旧
                paths.append(target)
            self.assertLessEqual(cache.total_bytes(refresh=True), 100)
            self.assertFalse(paths[0].exists(), "最旧的条目应被淘汰")
            self.assertTrue(paths[2].exists(), "最新条目必须保留")
            self.assertGreater(cache.evicted_bytes, 0)

    def test_total_bytes_matches_disk(self) -> None:
        with TemporaryDirectory() as tmp:
            cache = Cache(tmp)
            for name in ("x", "y"):
                target = cache.path_for(f"libs/{name}.bin")
                tmp_path, fh = cache.begin_write(target)
                fh.write(b"y" * 10)
                fh.close()
                cache.commit(tmp_path, target, size=10)
            self.assertEqual(cache.total_bytes(), 20)
            self.assertEqual(cache.stats()["bytes"], 20)

    def test_free_space_compresses_to_half(self) -> None:
        with TemporaryDirectory() as tmp:
            cache = Cache(tmp, max_bytes=100)
            for index, name in enumerate(("a", "b", "c")):
                target = cache.path_for(f"libs/{name}.bin")
                tmp_path, fh = cache.begin_write(target)
                fh.write(b"z" * 40)
                fh.close()
                cache.commit(tmp_path, target, size=40)
                _age(target, 100 - index)
            self.assertLessEqual(cache.total_bytes(refresh=True), 100)
            cache.free_space()
            self.assertLessEqual(cache.total_bytes(refresh=True), 50)


class SweepTest(unittest.TestCase):
    def test_sweep_removes_only_expired_metadata(self) -> None:
        with TemporaryDirectory() as tmp:
            cache = Cache(tmp)
            meta = cache.path_for("meta/mc/game/version_manifest_v2.json")
            meta.parent.mkdir(parents=True, exist_ok=True)
            meta.write_bytes(b"{}")
            jar = cache.path_for("libs/a.jar")
            jar.parent.mkdir(parents=True, exist_ok=True)
            jar.write_bytes(b"jar")
            _age(meta, 3600)
            _age(jar, 3600)
            removed = cache.sweep_expired(ttl=600, min_interval=0)
            self.assertGreater(removed, 0)
            self.assertFalse(meta.exists(), "过期元数据应被清掉")
            self.assertTrue(jar.exists(), "jar 路由不算元数据，不能被回收")

    def test_sweep_keeps_fresh_metadata(self) -> None:
        with TemporaryDirectory() as tmp:
            cache = Cache(tmp)
            fresh = cache.path_for("meta/a.json")
            fresh.parent.mkdir(parents=True, exist_ok=True)
            fresh.write_bytes(b"{}")
            jar = cache.path_for("libs/a.jar")
            jar.parent.mkdir(parents=True, exist_ok=True)
            jar.write_bytes(b"jar")
            self.assertEqual(cache.sweep_expired(ttl=600, min_interval=0), 0)
            self.assertTrue(fresh.exists())
            self.assertTrue(jar.exists())

    def test_sweep_is_rate_limited(self) -> None:
        with TemporaryDirectory() as tmp:
            cache = Cache(tmp)
            old = cache.path_for("meta/old.json")
            old.parent.mkdir(parents=True, exist_ok=True)
            old.write_bytes(b"{}")
            _age(old, 3600)
            self.assertGreater(cache.sweep_expired(ttl=600), 0)
            other = cache.path_for("meta/old2.json")
            other.write_bytes(b"{}")
            _age(other, 3600)
            self.assertEqual(
                cache.sweep_expired(ttl=600, min_interval=300), 0, "间隔内不重复扫盘"
            )
            self.assertTrue(other.exists())

    def test_purge_temp_files(self) -> None:
        with TemporaryDirectory() as tmp:
            cache = Cache(tmp)
            target = cache.path_for("libs/a.jar")
            stale = target.with_name(target.name + ".999.1.deadbeef.tmp")
            stale.parent.mkdir(parents=True, exist_ok=True)
            stale.write_bytes(b"half")
            _age(stale, 7200)
            self.assertEqual(cache.purge_temp(max_age=3600), 4)
            self.assertFalse(stale.exists())


class TempFileTest(unittest.TestCase):
    def test_temp_names_are_unique_per_write(self) -> None:
        with TemporaryDirectory() as tmp:
            cache = Cache(tmp)
            target = cache.path_for("libs/a.jar")
            first, fh1 = cache.begin_write(target)
            second, fh2 = cache.begin_write(target)
            try:
                self.assertNotEqual(first, second, "同一进程内两次写入不能共用一个临时文件")
                fh1.write(b"one")
                fh2.write(b"two")
            finally:
                fh1.close()
                fh2.close()
            cache.commit(first, target, size=3)
            other = cache.path_for("libs/b.jar")
            cache.commit(second, other, size=3)
            self.assertEqual(target.read_bytes(), b"one")
            self.assertEqual(other.read_bytes(), b"two")
            leftovers = [p.name for p in target.parent.iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftovers, [])

    def test_concurrent_writes_stay_intact(self) -> None:
        with TemporaryDirectory() as tmp:
            cache = Cache(tmp)
            target = cache.path_for("libs/c.jar")
            errors: list[BaseException] = []

            def worker(payload: bytes) -> None:
                try:
                    tmp_path, fh = cache.begin_write(target)
                    with fh:
                        fh.write(payload)
                    cache.commit(tmp_path, target, size=len(payload))
                except BaseException as exc:  # noqa: BLE001 - 汇总给断言
                    errors.append(exc)

            threads = [
                threading.Thread(target=worker, args=(bytes([index]) * 4096,))
                for index in range(6)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(errors, [])
            self.assertEqual(len(target.read_bytes()), 4096)
            self.assertEqual(
                [p.name for p in target.parent.iterdir() if p.name.endswith(".tmp")], []
            )


class MaintenanceTest(unittest.TestCase):
    """后台清理：不可变文件没有 TTL，必须靠主动压缩才不涨。"""

    def _fill(self, cache: Cache, *, count: int = 3, size: int = 40) -> list[Path]:
        paths: list[Path] = []
        for index, name in enumerate("abc"[:count]):
            target = cache.path_for(f"libs/{name}.jar")
            tmp_path, fh = cache.begin_write(target)
            fh.write(b"x" * size)
            fh.close()
            cache.commit(tmp_path, target, size=size)
            _age(target, 100 - index)
            paths.append(target)
        return paths

    def test_enforce_limit_evicts_immutable_files(self) -> None:
        """不可变文件不会被 sweep 清掉，但超上限时必须被压缩。"""
        with TemporaryDirectory() as tmp:
            cache = Cache(tmp, max_bytes=100)
            self._fill(cache)
            # 模拟「上限被调小」：不可变文件不会自己过期
            cache.max_bytes = 50
            removed = cache.enforce_limit()
            self.assertGreater(removed, 0)
            self.assertLessEqual(cache.total_bytes(refresh=True), 50)

    def test_enforce_limit_noop_without_cap(self) -> None:
        with TemporaryDirectory() as tmp:
            cache = Cache(tmp, max_bytes=0)
            self._fill(cache)
            self.assertEqual(cache.enforce_limit(), 0)
            self.assertEqual(cache.total_bytes(refresh=True), 120)

    def test_maintain_reports_all_three_stages(self) -> None:
        with TemporaryDirectory() as tmp:
            cache = Cache(tmp, max_bytes=1000)
            self._fill(cache)
            # 一个过期的元数据文件 + 一个残留临时文件
            meta = cache.path_for("meta/mc/game/version_manifest_v2.json")
            meta.parent.mkdir(parents=True, exist_ok=True)
            meta.write_bytes(b"old")
            _age(meta, 7200)
            stale_tmp = cache.path_for("libs/z.jar").with_name("z.jar.1.2.dead.tmp")
            stale_tmp.write_bytes(b"half")
            _age(stale_tmp, 7200)
            # 收紧上限后再维护：此时才需要真正压缩
            cache.max_bytes = 50
            report = cache.maintain(ttl=60)
            self.assertGreater(report["purged"], 0, "应清理残留临时文件")
            self.assertGreater(report["swept"], 0, "应清理过期元数据")
            self.assertGreater(report["evicted"], 0, "应压缩到容量上限")
            self.assertFalse(meta.exists())
            self.assertFalse(stale_tmp.exists())
            self.assertLessEqual(cache.total_bytes(refresh=True), 50)

    def test_background_thread_keeps_cache_capped(self) -> None:
        """启动后台线程后，即使没人访问也会把超限的缓存压回去。"""
        with TemporaryDirectory() as tmp:
            cache = Cache(tmp, max_bytes=100)
            self._fill(cache)
            cache.max_bytes = 40  # 收紧上限
            cache.start_maintenance(ttl=60, interval=0.05)
            try:
                deadline = time.time() + 5
                while time.time() < deadline:
                    if cache.total_bytes(refresh=True) <= 40:
                        break
                    time.sleep(0.05)
                self.assertLessEqual(cache.total_bytes(refresh=True), 40)
            finally:
                cache.stop_maintenance()

    def test_stop_maintenance_is_idempotent(self) -> None:
        with TemporaryDirectory() as tmp:
            cache = Cache(tmp, max_bytes=100)
            cache.start_maintenance(ttl=60, interval=0.05)
            cache.stop_maintenance()
            cache.stop_maintenance()  # 重复调用不应报错
            self.assertIsNone(cache._sweeper)
            self.assertIsNone(cache._sweeper_stop)

    def test_stop_without_start(self) -> None:
        with TemporaryDirectory() as tmp:
            Cache(tmp).stop_maintenance()  # 未启动也能安全调用

    def test_stats_reports_used_pct(self) -> None:
        with TemporaryDirectory() as tmp:
            cache = Cache(tmp, max_bytes=100)
            target = cache.path_for("libs/a.jar")
            tmp_path, fh = cache.begin_write(target)
            fh.write(b"x" * 50)
            fh.close()
            cache.commit(tmp_path, target, size=50)
            stats = cache.stats()
            self.assertEqual(stats["bytes"], 50)
            self.assertEqual(stats["max_bytes"], 100)
            self.assertEqual(stats["used_pct"], 50)
            # 未设上限时水位为 0，避免看板显示 NaN
            uncapped = Cache(tmp)
            self.assertEqual(uncapped.stats()["used_pct"], 0)


if __name__ == "__main__":
    unittest.main()
