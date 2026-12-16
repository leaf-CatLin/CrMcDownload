"""种子推算测试：全部期望值来自本机 ``javac`` 对拍（测试运行时不需要 Java）。

对拍环境
--------
``C:\\Users\\Alan_\\AppData\\Roaming\\.minecraft\\runtime\\java-runtime-delta\\bin\\javac.exe``
（OpenJDK 21.0.7）。临时 Java 程序放在系统 TEMP 目录，不提交进仓库：

* ``SeedCheck.java``：史莱姆判定 + ``nextInt`` / ``nextLong`` / ``nextDouble``
  / ``nextFloat`` / ``nextBoolean`` / ``String.hashCode()`` 的参考输出，
  含 **4840 组** (seed, cx, cz) 布尔向量——10 个种子（0/1/42/-1/±2^63 边界/
  ±1234567890123456789/±9007199254740993）× 22 个坐标 × 22 个坐标，坐标覆盖
  ±46340/±46341（int 乘法溢出边界）、±1048576（2^20）、±29999999/±30000000、
  ±65536、±123456。连同 nextInt(bound)/nextDouble/nextLong/hashCode 共
  **4963 组**与 Python 实现逐条一致（核对脚本零失败）。
* ``RejectCheck.java``：为了让 ``nextInt(bound)`` 走进**拒绝采样**分支反解出的
  种子（自然命中概率约 1e-9），首次 ``next(31)`` 恰好落在需重采样区间。
* ``DiffCheck.java``：验证源码 ``cz * cz * 4392871L`` 的 ``L`` 后缀行为——
  若把这一项整体按 int32 回绕，约 1/6 坐标会给出相反答案，例如
  ``(312019, 2460434)`` 正确为 True、整体 int32 为 False。

本文件里的期望值都是上面程序打印的原始数字，硬编码进来以便离线回归。
"""

import struct
import unittest

from offcraft.saves.seed import (
    JavaRandom,
    SeedAnalysis,
    SlimeGrid,
    analyze_seed,
    nearest_slime_chunk,
    nearby_slime_chunks,
    parse_seed_text,
    seed_from_text,
    seed_hex,
    slime_chunk,
    slime_grid,
)

#: (seed, chunk_x, chunk_z, 是否史莱姆)，期望值全部来自 Java 程序输出
SLIME_VECTORS: tuple[tuple[int, int, int, bool], ...] = (
    (0, 0, 0, False),
    (0, -3, 7, False),
    (0, 13, -21, False),
    (0, 46340, -46341, False),
    (0, 46341, 46341, False),
    (0, 1048576, -1048576, False),
    (0, 29999999, 30000000, False),
    (0, -30000000, -29999999, False),
    (0, 123456, -654321, False),
    (1, 0, 0, False),
    (1, 123456, -654321, True),
    (1, -3, 7, False),
    (42, 0, 0, False),
    (42, -3, 7, False),
    (42, 29999999, 30000000, True),
    (42, 46341, 46341, False),
    (42, -30000000, -29999999, False),
    (-1, 0, 0, False),
    (-1, 1, 2, True),
    (-1, 46341, 46341, False),
    (-1, 65536, 65536, False),
    (-987654321, 0, 0, False),
    (-987654321, 46341, 46341, True),
    (-987654321, 1048576, -1048576, False),
    (1234567890123456789, 0, 0, False),
    (1234567890123456789, 29999999, 30000000, True),
    (-1234567890123456789, 65536, 65536, True),
    (-1234567890123456789, -30000000, -29999999, False),
    (-9223372036854775808, 0, 0, False),
    (-9223372036854775808, 46341, 46341, False),
    (9223372036854775807, 1, 2, True),
    (9223372036854775807, 29999999, 30000000, False),
)


class JavaRandomTests(unittest.TestCase):
    """``java.util.Random`` 逐位语义（期望值 = Java 程序打印）。"""

    def test_next_int_10_sequence(self) -> None:
        expected = {
            0: [0, 8, 9, 7, 5, 3],
            1: [5, 8, 7, 3, 4, 4],
            42: [0, 3, 8, 4, 0, 5],
            -1: [3, 5, 9, 9, 4, 8],
            123456789: [5, 0, 3, 4, 0, 4],
        }
        for seed, values in expected.items():
            random = JavaRandom(seed)
            self.assertEqual([random.next_int(10) for _ in values], values, msg=f"seed={seed}")

    def test_next_int_bound(self) -> None:
        """非 2 的幂（10/1000/7/3/1000000）与 2 的幂（1024）两条路径。"""
        cases = (
            (0, 10, 0),
            (0, 1000, 360),
            (42, 7, 1),
            (42, 1024, 745),
            (-1, 3, 2),
            (123456789, 1000000, 10965),
        )
        for seed, bound, expected in cases:
            self.assertEqual(JavaRandom(seed).next_int(bound), expected, msg=f"{seed}/{bound}")

    def test_next_int_rejects_and_resamples(self) -> None:
        """拒绝采样路径：这些种子是反解出来的，第一次 next(31) 必定触发重采样。"""
        cases = (
            (181071678983364, 10, [6, 6, 3, 0]),
            (266262712077508, 3, [1, 0, 2, 2]),
            (266262712077508, 7, [6, 5, 5, 4]),
            (190541930876100, 1000, [416, 742, 463, 578]),
            (266262712077508, 6, [4, 0, 5, 2]),
            (243604712901828, 999, [70, 897, 514, 129]),
            (211655335398596, 123456789, [120151473, 52585733, 54255974, 14654980]),
        )
        for seed, bound, values in cases:
            random = JavaRandom(seed)
            self.assertEqual(
                [random.next_int(bound) for _ in values], values, msg=f"{seed}/{bound}"
            )

    def test_rejection_actually_happened(self) -> None:
        """确认上一组确实走了重采样分支（而不是碰巧值对）。"""
        seed, bound = 181071678983364, 10
        bits = JavaRandom(seed).next(31)
        # 第一次的 bits 落在 [2^31 - (2^31 % bound), 2^31) 区间 -> Java 会重采
        self.assertGreaterEqual(bits, (1 << 31) - ((1 << 31) % bound))
        self.assertEqual(JavaRandom(seed).next_int(bound), 6)

    def test_next_long(self) -> None:
        cases = {
            0: (-4962768465676381896, 4437113781045784766),
            42: (-5025562857975149833, -5843495416241995736),
            -1: (4961115982468162243, 226341162490527646),
            123456789: (-6197403153606331135, 8429272609719263920),
        }
        for seed, expected in cases.items():
            random = JavaRandom(seed)
            self.assertEqual((random.next_long(), random.next_long()), expected, msg=f"seed={seed}")

    def test_next_double(self) -> None:
        cases = {
            0: (0.730967787376657, 0.24053641567148587),
            42: (0.7275636800328681, 0.6832234717598454),
            -1: (0.26894263088050496, 0.012269981921235296),
            123456789: (0.664038103272266, 0.45695178590520646),
        }
        for seed, expected in cases.items():
            random = JavaRandom(seed)
            self.assertEqual(
                (random.next_double(), random.next_double()), expected, msg=f"seed={seed}"
            )

    def test_next_float_matches_java_bits(self) -> None:
        """``nextFloat`` 在 Java 里被截成 float32，这里按 IEEE754 位模式比对。"""

        def float_bits(value: float) -> int:
            return struct.unpack(">I", struct.pack(">f", value))[0]

        cases = {
            0: (0x3F3B20B4, 0x3F54D951, 0x3E764F2C),
            42: (0x3F3A419D, 0x3D5FE8A0, 0x3F2EE7BB),
            -1: (0x3E89B2D8, 0x3EE10E44, 0x3C490800),
            123456789: (0x3F29FE66, 0x3F4368B5, 0x3EE9F594),
        }
        for seed, expected in cases.items():
            random = JavaRandom(seed)
            got = tuple(float_bits(random.next_float()) for _ in expected)
            self.assertEqual(got, expected, msg=f"seed={seed}")

    def test_next_boolean_sequence(self) -> None:
        """nextBoolean 只消耗 1 bit，不能打乱后续调用序列。"""
        expected = {
            0: [1, 1, 0, 1, 1, 0],
            42: [1, 0, 1, 0, 0, 1],
            -1: [0, 0, 0, 1, 1, 1],
            123456789: [1, 1, 0, 0, 0, 0],
        }
        for seed, values in expected.items():
            random = JavaRandom(seed)
            got = [1 if random.next_boolean() else 0 for _ in values]
            self.assertEqual(got, values, msg=f"seed={seed}")

    def test_next_32_bit_raw_values(self) -> None:
        """``next(32)`` 的原始值（Java 里是有符号 int，这里取无符号高位）。"""
        expected = {
            0: (3139482720, 3571011896),
            42: (3124862261, 234785527),
            -1: (1155099827, 1887904451),
            123456789: (2852021931, 3278419201),
        }
        for seed, values in expected.items():
            random = JavaRandom(seed)
            self.assertEqual((random.next(32), random.next(32)), values, msg=f"seed={seed}")

    def test_set_seed_restarts_sequence(self) -> None:
        """``setSeed`` 是先异或 multiplier 再截 48 位；重复 setSeed 序列重来。"""
        random = JavaRandom(7)
        first = [random.next_int(100) for _ in range(3)]
        random.set_seed(7)
        self.assertEqual([random.next_int(100) for _ in range(3)], first)

    def test_long_seed_keeps_full_precision(self) -> None:
        """超过 double 精度（2^53）的 long 种子不能丢低位。"""
        a = JavaRandom(9007199254740993)
        b = JavaRandom(9007199254740992)
        self.assertNotEqual(a.next_long(), b.next_long())

    def test_invalid_arguments_rejected(self) -> None:
        with self.assertRaises(ValueError):
            JavaRandom(0).next(0)
        with self.assertRaises(ValueError):
            JavaRandom(0).next(33)
        with self.assertRaises(ValueError):
            JavaRandom(0).next_int(0)
        with self.assertRaises(ValueError):
            JavaRandom(0).next_int(-5)
        with self.assertRaises(ValueError):
            JavaRandom(0).next_int(1 << 31)


class SlimeChunkTests(unittest.TestCase):
    """史莱姆判定：int32 溢出 + long 回绕 + 异或优先级都要和 Java 一致。"""

    def test_java_vectors(self) -> None:
        """硬编码的 Java 对拍向量（含负种子、负坐标、大坐标回绕）。"""
        self.assertGreaterEqual(len(SLIME_VECTORS), 20)
        for seed, chunk_x, chunk_z, expected in SLIME_VECTORS:
            self.assertEqual(
                slime_chunk(seed, chunk_x, chunk_z),
                expected,
                msg=f"seed={seed} chunk=({chunk_x}, {chunk_z})",
            )

    def test_known_large_coord_divergence(self) -> None:
        """``4392871L`` 的 L 后缀不能省：这些坐标两种写法答案相反（Java 为准）。"""
        cases = (
            (-283494, -1734586, False),
            (312019, 2460434, True),
            (1495304, -2210380, False),
            (-2504146, 1743369, False),
            (33172, -485373, False),
            (-916047, -1492008, False),
        )
        for chunk_x, chunk_z, expected in cases:
            self.assertEqual(slime_chunk(0, chunk_x, chunk_z), expected, msg=f"({chunk_x}, {chunk_z})")

    def test_int32_wraparound_at_46340(self) -> None:
        """±46340/±46341 是 ``cx * cx`` 刚跨过 int32 上限的边界。"""
        # 46340^2 = 2147395600 < 2^31-1，46341^2 = 2147488281 > 2^31-1（必须回绕）
        self.assertEqual(46340 * 46340, 2147395600)
        self.assertGreater(46341 * 46341, 0x7FFFFFFF)
        # Python 大整数不会回绕，所以这些值只能来自 Java 对拍
        self.assertFalse(slime_chunk(0, 46340, -46341))
        self.assertFalse(slime_chunk(0, 46341, 46341))
        self.assertTrue(slime_chunk(-987654321, 46341, 46341))
        self.assertTrue(slime_chunk(9223372036854775807, 1, 2))

    def test_returns_bool_not_truthy(self) -> None:
        self.assertIs(slime_chunk(0, 0, 0), False)
        self.assertIs(slime_chunk(-1, 1, 2), True)

    def test_not_symmetric_in_x_and_z(self) -> None:
        """判定式对 x/z 的系数不同，所以沿对角线不对称（写错系数会"碰巧通过"）。"""
        asymmetric = [
            (chunk_x, chunk_z)
            for chunk_x in range(-6, 7)
            for chunk_z in range(-6, 7)
            if slime_chunk(42, chunk_x, chunk_z) != slime_chunk(42, chunk_z, chunk_x)
        ]
        self.assertTrue(asymmetric)
        self.assertIn((-6, -3), asymmetric)

    def test_periodic_in_chunk_coords(self) -> None:
        """区块坐标按 int32 回绕：加/减 2^32 得到同一个区块。"""
        for chunk_x, chunk_z in ((3, 5), (-7, 11), (1000, -2000)):
            base = slime_chunk(42, chunk_x, chunk_z)
            self.assertEqual(slime_chunk(42, chunk_x + (1 << 32), chunk_z), base)
            self.assertEqual(slime_chunk(42, chunk_x, chunk_z - (1 << 32)), base)

    def test_seed_wraps_to_64_bit(self) -> None:
        """种子按 long 回绕：seed 与 seed+2^64 是同一个世界。"""
        self.assertEqual(slime_chunk(12345, 7, -9), slime_chunk(12345 + (1 << 64), 7, -9))
        self.assertEqual(slime_chunk(-1, 3, 4), slime_chunk(-1 - (1 << 64), 3, 4))


class NearbySlimeChunkTests(unittest.TestCase):
    def test_known_layout(self) -> None:
        self.assertEqual(nearby_slime_chunks(0, radius=3), [(-2, 0), (2, 2)])
        self.assertEqual(
            nearby_slime_chunks(42, radius=4),
            [(2, 0), (-2, -1), (-2, 1), (-3, 1), (1, -3)],
        )

    def test_sorted_by_distance_then_coords(self) -> None:
        chunks = nearby_slime_chunks(12345, center_x=10, center_z=-5, radius=12)
        self.assertTrue(chunks)
        keys = [((cx - 10) ** 2 + (cz + 5) ** 2, cx, cz) for cx, cz in chunks]
        self.assertEqual(keys, sorted(keys))

    def test_radius_is_circular(self) -> None:
        """半径按欧氏距离算：角落 (r, r) 不该出现在结果里。"""
        chunks = nearby_slime_chunks(42, radius=4)
        for chunk_x, chunk_z in chunks:
            self.assertLessEqual(chunk_x * chunk_x + chunk_z * chunk_z, 16)
        self.assertNotIn((4, 4), chunks)

    def test_all_results_are_slime(self) -> None:
        for chunk_x, chunk_z in nearby_slime_chunks(7, radius=8):
            self.assertTrue(slime_chunk(7, chunk_x, chunk_z))
        self.assertEqual(len(nearby_slime_chunks(7, radius=8)), 27)

    def test_limit_and_zero_radius(self) -> None:
        self.assertEqual(nearby_slime_chunks(0, radius=8, limit=3), [(-2, 0), (2, 2), (1, -3)])
        self.assertEqual(nearby_slime_chunks(0, radius=8, limit=0), [])
        self.assertEqual(nearby_slime_chunks(42, radius=0), [])

    def test_center_offset(self) -> None:
        self.assertEqual(nearby_slime_chunks(42, center_x=-100, center_z=50, radius=4), [(-98, 50)])


class NearestSlimeChunkTests(unittest.TestCase):
    def test_known_values(self) -> None:
        self.assertEqual(nearest_slime_chunk(0), (-2, 0))
        self.assertEqual(nearest_slime_chunk(42), (2, 0))
        self.assertEqual(nearest_slime_chunk(42, center_x=100, center_z=100), (100, 99))
        self.assertEqual(nearest_slime_chunk(42, center_x=-100, center_z=50), (-98, 50))

    def test_none_when_out_of_range(self) -> None:
        self.assertIsNone(nearest_slime_chunk(12345, max_radius=1))
        self.assertIsNone(nearest_slime_chunk(0, max_radius=0))

    def test_agrees_with_brute_force(self) -> None:
        """在足够大的半径里，逐环搜索必须和暴力枚举给出同一个点。"""

        def brute_force(seed: int, center_x: int, center_z: int, radius: int) -> tuple[int, int] | None:
            best: tuple[int, int, int] | None = None
            for dx in range(-radius, radius + 1):
                for dz in range(-radius, radius + 1):
                    if not slime_chunk(seed, center_x + dx, center_z + dz):
                        continue
                    key = (dx * dx + dz * dz, center_x + dx, center_z + dz)
                    if best is None or key < best:
                        best = key
            return None if best is None else (best[1], best[2])

        for seed, center_x, center_z in ((0, 0, 0), (42, 5, 5), (-1, -7, 3), (12345, 100, -100)):
            expected = brute_force(seed, center_x, center_z, 10)
            self.assertEqual(
                nearest_slime_chunk(seed, center_x=center_x, center_z=center_z, max_radius=10),
                expected,
                msg=f"seed={seed} center=({center_x}, {center_z})",
            )

    def test_consistent_with_nearby(self) -> None:
        nearest = nearest_slime_chunk(12345, max_radius=64)
        self.assertIsNotNone(nearest)
        self.assertIn(nearest, nearby_slime_chunks(12345, radius=64))

    def test_tie_break_matches_nearby_order(self) -> None:
        """同距候选可能落在下一环（(4,3) vs (3,4)），收工条件必须是严格小于。"""
        found = nearest_slime_chunk(42, max_radius=32)
        self.assertIsNotNone(found)
        radius = max(abs(found[0]), abs(found[1]))
        keys = [
            (chunk_x * chunk_x + chunk_z * chunk_z, chunk_x, chunk_z)
            for chunk_x, chunk_z in nearby_slime_chunks(42, radius=radius)
        ]
        self.assertEqual((found[0] * found[0] + found[1] * found[1], found[0], found[1]), min(keys))


class SlimeGridTests(unittest.TestCase):
    def test_known_cells_and_bounds(self) -> None:
        grid = slime_grid(42, min_chunk_x=-4, min_chunk_z=-4, max_chunk_x=4, max_chunk_z=4)
        self.assertIsInstance(grid, SlimeGrid)
        self.assertEqual((grid.min_x, grid.min_z, grid.max_x, grid.max_z), (-4, -4, 4, 4))
        self.assertEqual(
            sorted(grid.cells),
            [
                (-3, -4),
                (-3, 1),
                (-3, 3),
                (-2, -4),
                (-2, -1),
                (-2, 1),
                (1, -3),
                (2, 0),
                (3, -3),
                (4, -3),
            ],
        )
        self.assertEqual(grid.count(), 10)

    def test_contains_and_count_agree(self) -> None:
        grid = slime_grid(0, min_chunk_x=-8, min_chunk_z=-8, max_chunk_x=8, max_chunk_z=8)
        counted = sum(
            1
            for chunk_x in range(-8, 9)
            for chunk_z in range(-8, 9)
            if grid.contains(chunk_x, chunk_z)
        )
        self.assertEqual(grid.count(), counted)
        for chunk_x, chunk_z in grid.cells:
            self.assertLessEqual(-8, chunk_x)
            self.assertLessEqual(chunk_x, 8)
            self.assertLessEqual(-8, chunk_z)
            self.assertLessEqual(chunk_z, 8)

    def test_large_coords_and_empty_area(self) -> None:
        empty = slime_grid(0, min_chunk_x=1000, min_chunk_z=1000, max_chunk_x=1000, max_chunk_z=1000)
        self.assertEqual(empty.count(), 0)
        self.assertEqual((empty.min_x, empty.max_x), (1000, 1000))
        self.assertFalse(empty.contains(1000, 1000))
        shifted = slime_grid(
            0,
            min_chunk_x=1000 + (1 << 32),
            min_chunk_z=1000,
            max_chunk_x=1000 + (1 << 32),
            max_chunk_z=1000,
        )
        self.assertEqual(shifted.count(), 0)

    def test_swapped_bounds_are_normalised(self) -> None:
        grid = slime_grid(0, min_chunk_x=4, min_chunk_z=4, max_chunk_x=-4, max_chunk_z=-4)
        self.assertEqual((grid.min_x, grid.max_x), (-4, 4))
        self.assertEqual((grid.min_z, grid.max_z), (-4, 4))
        self.assertEqual(grid.count(), 6)

    def test_limit_stops_early(self) -> None:
        grid = slime_grid(0, min_chunk_x=-64, min_chunk_z=-64, max_chunk_x=64, max_chunk_z=64, limit=1)
        self.assertEqual(grid.count(), 1)
        self.assertEqual((grid.min_x, grid.max_x), (-64, 64))

    def test_cells_normalised_to_frozenset(self) -> None:
        grid = SlimeGrid(cells=((1, 2), (1, 2), (3, 4)), min_x=0, min_z=0, max_x=5, max_z=5)
        self.assertIsInstance(grid.cells, frozenset)
        self.assertEqual(grid.count(), 2)
        self.assertTrue(grid.contains(1, 2))
        self.assertFalse(grid.contains(9, 9))

    def test_frozen(self) -> None:
        grid = SlimeGrid(cells=frozenset(), min_x=0, min_z=0, max_x=0, max_z=0)
        with self.assertRaises(AttributeError):
            grid.min_x = 1  # type: ignore[misc]


class AnalyzeSeedTests(unittest.TestCase):
    def test_none_seed_is_unsupported(self) -> None:
        analysis = analyze_seed(None)
        self.assertIsInstance(analysis, SeedAnalysis)
        self.assertIsNone(analysis.seed)
        self.assertFalse(analysis.supported)
        self.assertEqual(analysis.slime_chunks, [])
        self.assertIsNone(analysis.nearest)
        self.assertTrue(analysis.notes)
        self.assertTrue(all(isinstance(note, str) and note for note in analysis.notes))
        self.assertFalse(analysis.slime(0, 0))

    def test_supported_seed(self) -> None:
        analysis = analyze_seed(42)
        self.assertTrue(analysis.supported)
        self.assertEqual(analysis.seed, 42)
        self.assertEqual(analysis.nearest, (2, 0))
        self.assertEqual(len(analysis.slime_chunks), 718)
        self.assertTrue(analysis.slime(2, 0))
        self.assertFalse(analysis.slime(0, 0))
        self.assertTrue(analysis.notes)

    def test_radius_and_data_version(self) -> None:
        small = analyze_seed(42, radius=4)
        large = analyze_seed(42, radius=8)
        self.assertLessEqual(len(small.slime_chunks), len(large.slime_chunks))
        versioned = analyze_seed(42, data_version=3700)
        self.assertEqual(versioned.data_version, 3700)
        self.assertTrue(any("3700" in note for note in versioned.notes))

    def test_notes_explain_what_is_not_done(self) -> None:
        """备注必须说清楚哪些结构本层不做（要塞/村庄/群系）。"""
        joined = "\n".join(analyze_seed(1).notes)
        for keyword in ("要塞", "村庄", "生物群系"):
            self.assertIn(keyword, joined)

    def test_nearest_none_still_supported(self) -> None:
        analysis = analyze_seed(12345, max_radius=1)
        self.assertTrue(analysis.supported)
        self.assertIsNone(analysis.nearest)


class SeedHexAndTextTests(unittest.TestCase):
    def test_seed_hex_negative_twos_complement(self) -> None:
        self.assertEqual(seed_hex(0), "0x0000000000000000")
        self.assertEqual(seed_hex(1), "0x0000000000000001")
        self.assertEqual(seed_hex(42), "0x000000000000002a")
        self.assertEqual(seed_hex(-1), "0xffffffffffffffff")
        self.assertEqual(seed_hex(-987654321), "0xffffffffc521974f")
        self.assertEqual(seed_hex(-(2**63)), "0x8000000000000000")
        self.assertEqual(seed_hex(2**63 - 1), "0x7fffffffffffffff")

    def test_seed_hex_is_16_digits(self) -> None:
        for seed in (0, -1, 12345, -(2**63)):
            self.assertEqual(len(seed_hex(seed)), 18)
            self.assertEqual(seed_hex(seed)[:2], "0x")
            int(seed_hex(seed), 16)

    def test_seed_from_text_java_hashcode(self) -> None:
        """Java ``String.hashCode()`` 语义（期望值 = Java 打印）。"""
        cases = {
            "": 0,
            "a": 97,
            "hello": 99162322,
            "minecraft": 695073197,
            "史莱姆": 21719975,
            "hello world": 1794106052,
            "The quick brown fox jumps over the lazy dog": -609428141,
            "0123456789012345678901234567890123456789": 1478511252,
        }
        for text, expected in cases.items():
            self.assertEqual(seed_from_text(text), expected, msg=repr(text))

    def test_seed_from_text_surrogate_pairs(self) -> None:
        """非 BMP 字符在 Java 里是两个 UTF-16 代理码元，必须拆开参与运算。"""
        self.assertEqual(seed_from_text("\U0001f600emoji"), -1233692477)
        self.assertEqual(seed_from_text("a\U0001f600b"), 57849694)
        self.assertEqual(seed_from_text("\U0001d518nicode"), -136150165)

    def test_seed_from_text_wraps_at_32_bit(self) -> None:
        """超长串必须按 int32 回绕（每步截断），不能当大整数累加。"""
        long_text = "x" * 1000
        value = seed_from_text(long_text)
        self.assertIsNotNone(value)
        self.assertGreaterEqual(value, -(2**31))
        self.assertLess(value, 2**31)
        # 手工按 int32 回绕复算
        manual = 0
        for char in long_text:
            manual = (manual * 31 + ord(char)) & 0xFFFFFFFF
            if manual >= 0x80000000:
                manual -= 0x100000000
        self.assertEqual(value, manual)

    def test_seed_from_text_rejects_non_string(self) -> None:
        self.assertIsNone(seed_from_text(None))
        self.assertIsNone(seed_from_text(12345))  # type: ignore[arg-type]

    def test_parse_seed_text(self) -> None:
        self.assertIsNone(parse_seed_text(None))
        self.assertIsNone(parse_seed_text(""))
        self.assertIsNone(parse_seed_text("   "))
        self.assertEqual(parse_seed_text("12345"), 12345)
        self.assertEqual(parse_seed_text("  -42 "), -42)
        self.assertEqual(parse_seed_text("hello"), 99162322)
        self.assertEqual(parse_seed_text(" hello "), 99162322)
        # 超出 long 的范围按 64 位回绕
        self.assertEqual(parse_seed_text(str(2**64 - 1)), -1)


class ModuleContractTests(unittest.TestCase):
    def test_only_stdlib(self) -> None:
        """纯 stdlib：不能把 PyQt / 第三方库拖进这个层。"""
        import sys
        from pathlib import Path

        module = sys.modules["offcraft.saves.seed"]
        source = Path(module.__file__).read_text(encoding="utf-8")
        for forbidden in ("PyQt", "PySide", "import requests", "import numpy"):
            self.assertNotIn(forbidden, source)
        self.assertIn("from __future__ import annotations", source)

    def test_all_exports(self) -> None:
        module = __import__("offcraft.saves.seed", fromlist=["__all__"])
        for name in (
            "JavaRandom",
            "SeedAnalysis",
            "SlimeGrid",
            "analyze_seed",
            "nearest_slime_chunk",
            "nearby_slime_chunks",
            "seed_from_text",
            "seed_hex",
            "slime_chunk",
            "slime_grid",
        ):
            self.assertIn(name, module.__all__)
            self.assertTrue(hasattr(module, name))

    def test_module_docstring_mentions_exactness(self) -> None:
        module = __import__("offcraft.saves.seed", fromlist=["__doc__"])
        self.assertIn("精确", module.__doc__)


if __name__ == "__main__":
    unittest.main()
