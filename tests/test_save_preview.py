"""``offcraft.saves.preview`` 的单元测试：俯视预览渲染内核。

这一层是**纯内存、纯 CPU** 的（不读存档、不 import Qt），所以测试不需要临时
目录，也不需要 ``QT_QPA_PLATFORM``：直接造 :class:`PreviewChunk` / ``PreviewGrid``
喂给 :func:`render_preview`，然后断言像素。

断言的写法约定：

* **颜色断言尽量比"大小关系"而不是比具体数值**（例如"更深的更深"、"带绿叠加
  G 变大"），这样调色板微调不会把测试打得到处红；
* 只有"契约值"才硬编码：海平面、未知群系回退色、空气色、史莱姆叠加色；
* 明暗方向是**规格**（西北光源 ⇒ 西/北更低 = 更亮），必须硬断言方向；
* 确定性（同入参 → 字节相同）也用 ``bytes`` 全等硬断言——这是缓存 UI 的前提。
"""

from __future__ import annotations

import ast
import pathlib
import sys
import time
import unittest

from offcraft.saves import preview
from offcraft.saves.preview import (
    BIOME_COLORS,
    SEA_LEVEL,
    Marker,
    PreviewChunk,
    PreviewGrid,
    biome_color,
    chunk_span,
    render_preview,
)


def _flat_heights(height: int) -> list[int]:
    """整块同高的 256 项高度数组（``i = z * 16 + x``）。"""
    return [height] * 256


def _grid(*chunks: PreviewChunk) -> PreviewGrid:
    return PreviewGrid.build(chunks)


def _one_chunk(
    height: int = 70,
    biome: str = "minecraft:plains",
    chunk_x: int = 0,
    chunk_z: int = 0,
) -> PreviewGrid:
    return _grid(PreviewChunk(chunk_x, chunk_z, _flat_heights(height), biome, ""))


def _luma(rgb: tuple[int, int, int]) -> int:
    """整数亮度（只用来比"谁更亮"，不做精确断言）。"""
    return rgb[0] + rgb[1] + rgb[2]


class TestConstants(unittest.TestCase):
    """模块级常量的契约。"""

    def test_sea_level_matches_overworld(self) -> None:
        self.assertEqual(SEA_LEVEL, 63)
        self.assertEqual(PreviewGrid.build([]).sea_level, SEA_LEVEL)

    def test_biome_colors_are_rgb_triplets(self) -> None:
        for name, color in BIOME_COLORS.items():
            with self.subTest(biome=name):
                self.assertIsInstance(color, int)
                self.assertGreaterEqual(color, 0)
                self.assertLessEqual(color, 0xFFFFFF)

    def test_biome_colors_cover_many_ids(self) -> None:
        # 至少覆盖主世界常见群系 + 下界 + 末地 + 旧 id 别名
        self.assertGreaterEqual(len(BIOME_COLORS), 90)

    def test_all_exported_names_exist(self) -> None:
        for name in preview.__all__:
            with self.subTest(name=name):
                self.assertTrue(hasattr(preview, name))
        self.assertEqual(len(preview.__all__), len(set(preview.__all__)))


class TestBiomeColor(unittest.TestCase):
    """``biome_color``：现行 id、裸名、回退、旧 id 别名。"""

    def test_known_biomes(self) -> None:
        expected = {
            "minecraft:plains": 0x8DB360,
            "minecraft:forest": 0x3B6B35,
            "minecraft:desert": 0xDBD08C,
            "minecraft:ocean": 0x2C5C8A,
            "minecraft:nether_wastes": 0x8C3A2A,
            "minecraft:the_end": 0xD6D2A2,
        }
        for name, color in expected.items():
            with self.subTest(biome=name):
                self.assertEqual(biome_color(name), color)

    def test_distinct_biomes_get_distinct_colors(self) -> None:
        names = ["minecraft:plains", "minecraft:desert", "minecraft:ocean", "minecraft:forest"]
        colors = {biome_color(name) for name in names}
        self.assertEqual(len(colors), len(names))

    def test_unknown_biome_falls_back_to_neutral_grass(self) -> None:
        self.assertEqual(biome_color("minecraft:does_not_exist"), 0x6E7B52)
        self.assertEqual(biome_color("galacticraft:moon"), 0x6E7B52)

    def test_empty_and_air_are_void_colored(self) -> None:
        void = 0x2B2B33
        self.assertEqual(biome_color(""), void)
        self.assertEqual(biome_color("minecraft:the_void"), void)
        self.assertEqual(biome_color("minecraft:air"), void)

    def test_bare_name_is_accepted(self) -> None:
        # 有些数据源会把命名空间剥掉；裸名要和全名同色
        self.assertEqual(biome_color("plains"), biome_color("minecraft:plains"))
        self.assertEqual(biome_color(" jungle "), biome_color("minecraft:jungle"))

    def test_legacy_aliases_map_to_modern_colors(self) -> None:
        pairs = {
            "minecraft:jungle_hills": "minecraft:jungle",
            "minecraft:desert_hills": "minecraft:desert",
            "minecraft:mutated_plains": "minecraft:sunflower_plains",
            "minecraft:extreme_hills": "minecraft:windswept_hills",
            "minecraft:snowy_tundra": "minecraft:snowy_plains",
            "minecraft:giant_tree_taiga": "minecraft:old_growth_pine_taiga",
            "minecraft:stone_shore": "minecraft:stony_shore",
            "minecraft:nether": "minecraft:nether_wastes",
        }
        for old, new in pairs.items():
            with self.subTest(legacy=old):
                self.assertIn(old, BIOME_COLORS)
                self.assertEqual(biome_color(old), biome_color(new))

    def test_bare_legacy_alias_is_accepted(self) -> None:
        self.assertEqual(biome_color("desert_hills"), biome_color("minecraft:desert"))


class TestPreviewGridBuild(unittest.TestCase):
    """``PreviewGrid.build``：边界、去重、计数、``height_range``、``contains``。"""

    def test_bounds_are_computed_from_chunks(self) -> None:
        grid = _grid(
            PreviewChunk(-1, -2, _flat_heights(64)),
            PreviewChunk(3, 4, _flat_heights(64)),
            PreviewChunk(-1, 4, _flat_heights(64)),
            PreviewChunk(3, -2, _flat_heights(64)),
        )
        self.assertEqual(grid.min_chunk_x, -1)
        self.assertEqual(grid.min_chunk_z, -2)
        self.assertEqual(grid.max_chunk_x, 3)
        self.assertEqual(grid.max_chunk_z, 4)
        self.assertEqual(grid.chunk_width, 5)
        self.assertEqual(grid.chunk_height, 7)
        self.assertEqual(grid.chunk_count, 4)

    def test_empty_grid(self) -> None:
        grid = PreviewGrid.build([])
        self.assertEqual(grid.chunk_count, 0)
        self.assertEqual(grid.chunk_width, 0)
        self.assertEqual(grid.chunk_height, 0)
        self.assertEqual(grid.height_range(), (0, 0))
        self.assertFalse(grid.contains(0, 0))
        self.assertIsNone(grid.chunk(0, 0))
        self.assertIsNone(render_preview(grid))

    def test_duplicate_coordinates_keep_last_chunk(self) -> None:
        first = PreviewChunk(0, 0, _flat_heights(64), "minecraft:plains", "minecraft:grass_block")
        second = PreviewChunk(0, 0, _flat_heights(80), "minecraft:desert", "minecraft:sand")
        grid = _grid(first, second)
        self.assertEqual(grid.chunk_count, 1)
        kept = grid.chunk(0, 0)
        self.assertIsNotNone(kept)
        assert kept is not None  # 让 mypy/pyright 也满意
        self.assertEqual(kept.biome, "minecraft:desert")
        self.assertEqual(kept.heights[0], 80)

    def test_contains_respects_bounds(self) -> None:
        grid = _grid(
            PreviewChunk(0, 0, _flat_heights(64)),
            PreviewChunk(2, 3, _flat_heights(64)),
        )
        self.assertTrue(grid.contains(0, 0))
        self.assertTrue(grid.contains(1, 2))  # 边界内但没区块：位置上有"空洞"
        self.assertFalse(grid.contains(-1, 0))
        self.assertFalse(grid.contains(3, 3))
        self.assertIsNone(grid.chunk(1, 2))

    def test_height_range_ignores_unknown(self) -> None:
        heights = _flat_heights(70)
        heights[0] = 52
        heights[255] = 96
        heights[10] = -1
        grid = _grid(PreviewChunk(0, 0, heights))
        self.assertEqual(grid.height_range(), (52, 96))

    def test_height_range_all_unknown(self) -> None:
        grid = _grid(PreviewChunk(0, 0, _flat_heights(-1)))
        self.assertEqual(grid.height_range(), (0, 0))

    def test_custom_sea_level_is_kept(self) -> None:
        grid = PreviewGrid.build([PreviewChunk(0, 0, _flat_heights(70))], sea_level=80)
        self.assertEqual(grid.sea_level, 80)

    def test_direct_construction_is_supported(self) -> None:
        # report.py 直接塞字段，不走 build；这条路也要能渲染
        chunk = PreviewChunk(0, 0, _flat_heights(70), "minecraft:plains", "")
        grid = PreviewGrid(
            chunks={(0, 0): chunk},
            min_chunk_x=0,
            min_chunk_z=0,
            max_chunk_x=0,
            max_chunk_z=0,
        )
        image = render_preview(grid)
        self.assertIsNotNone(image)


class TestRenderBasics(unittest.TestCase):
    """``render_preview`` 的基本形态与 ``PreviewImage`` 的读像素接口。"""

    def test_none_and_empty_return_none(self) -> None:
        self.assertIsNone(render_preview(None))
        self.assertIsNone(render_preview(PreviewGrid.build([])))

    def test_single_chunk_is_16x16(self) -> None:
        image = render_preview(_one_chunk())
        assert image is not None
        self.assertEqual((image.width, image.height), (16, 16))
        self.assertEqual(len(image.rgb), image.width * image.height * 3)
        self.assertEqual(image.chunk_width, 1)
        self.assertEqual(image.chunk_height, 1)
        self.assertEqual(image.pixels_per_chunk, 16.0)

    def test_flat_terrain_is_uniform(self) -> None:
        # 平坦地形 + relief=True：邻格高差全是 0 ⇒ 系数恒 1000 ⇒ 全图同色，
        # 不允许出现"噪声"（这是"明暗必须用整数运算"的直接回归）。
        image = render_preview(_one_chunk(height=70), relief=True)
        assert image is not None
        first = image.pixel(0, 0)
        self.assertEqual(first, (0x8D, 0xB3, 0x60))  # plains 原色，未被压暗/调亮
        for y in range(image.height):
            for x in range(image.width):
                with self.subTest(x=x, y=y):
                    self.assertEqual(image.pixel(x, y), first)

    def test_relief_does_not_change_flat_terrain(self) -> None:
        with_relief = render_preview(_one_chunk(height=70), relief=True)
        without = render_preview(_one_chunk(height=70), relief=False)
        assert with_relief is not None and without is not None
        self.assertEqual(with_relief.rgb, without.rgb)

    def test_biome_color_is_used(self) -> None:
        desert = render_preview(_one_chunk(biome="minecraft:desert"))
        plains = render_preview(_one_chunk(biome="minecraft:plains"))
        assert desert is not None and plains is not None
        self.assertEqual(desert.pixel(3, 3), (0xDB, 0xD0, 0x8C))
        self.assertEqual(plains.pixel(3, 3), (0x8D, 0xB3, 0x60))

    def test_top_block_is_decorative(self) -> None:
        # top_block 目前不参与上色（只有群系决定底色），换它不应该变色
        chunk_a = PreviewChunk(0, 0, _flat_heights(70), "minecraft:plains", "minecraft:grass_block")
        chunk_b = PreviewChunk(0, 0, _flat_heights(70), "minecraft:plains", "minecraft:sand")
        image_a = render_preview(_grid(chunk_a))
        image_b = render_preview(_grid(chunk_b))
        assert image_a is not None and image_b is not None
        self.assertEqual(image_a.rgb, image_b.rgb)

    def test_pixel_rejects_out_of_range(self) -> None:
        image = render_preview(_one_chunk())
        assert image is not None
        for x, y in ((-1, 0), (0, -1), (image.width, 0), (0, image.height)):
            with self.subTest(x=x, y=y):
                with self.assertRaises(IndexError):
                    image.pixel(x, y)

    def test_origin_follows_negative_chunk_coordinates(self) -> None:
        image = render_preview(_one_chunk(chunk_x=-2, chunk_z=-3))
        assert image is not None
        self.assertEqual(image.origin_chunk_x, -2)
        self.assertEqual(image.origin_chunk_z, -3)
        # 区块 (-2,-3) 覆盖方块 x∈[-32,-17]、z∈[-48,-33]
        self.assertIsNotNone(image.sample_block(-32, -48))
        self.assertIsNone(image.sample_block(-33, -48))
        self.assertIsNone(image.sample_block(-32, -49))

    def test_sample_block_out_of_range_is_none(self) -> None:
        image = render_preview(_one_chunk())
        assert image is not None
        self.assertIsNone(image.sample_block(16, 0))
        self.assertIsNone(image.sample_block(0, 16))
        self.assertIsNone(image.sample_block(-1, 0))

    def test_sample_block_matches_pixel(self) -> None:
        image = render_preview(_one_chunk())
        assert image is not None
        for block_x in range(16):
            for block_z in range(16):
                with self.subTest(x=block_x, z=block_z):
                    self.assertEqual(
                        image.sample_block(block_x, block_z),
                        image.pixel(block_x, block_z),
                    )

    def test_grid_gaps_render_as_holes(self) -> None:
        # 两个区块中间缺一格：缺的位置应比正常地形暗（空洞色）
        grid = _grid(
            PreviewChunk(0, 0, _flat_heights(70), "minecraft:plains", ""),
            PreviewChunk(2, 0, _flat_heights(70), "minecraft:plains", ""),
        )
        image = render_preview(grid)
        assert image is not None
        self.assertEqual(image.width, 48)
        hole = image.pixel(16 + 8, 8)  # 中间空区块的中心
        solid = image.pixel(8, 8)
        self.assertLess(_luma(hole), _luma(solid))


class TestWater(unittest.TestCase):
    """水下配色：蓝通道主导、越深越暗、深度有上限。"""

    def test_underwater_is_blue(self) -> None:
        image = render_preview(_one_chunk(height=SEA_LEVEL - 1, biome="minecraft:ocean"))
        assert image is not None
        red, green, blue = image.pixel(4, 4)
        self.assertGreater(blue, red)
        self.assertGreater(blue, green)

    def test_deeper_is_darker(self) -> None:
        shallow = render_preview(_one_chunk(height=SEA_LEVEL - 1))
        deep = render_preview(_one_chunk(height=SEA_LEVEL - 20))
        assert shallow is not None and deep is not None
        self.assertLess(_luma(deep.pixel(4, 4)), _luma(shallow.pixel(4, 4)))

    def test_depth_ramp_is_monotone(self) -> None:
        previous: int | None = None
        for depth in (0, 4, 8, 12, 16, 20, 24):
            image = render_preview(_one_chunk(height=SEA_LEVEL - depth))
            assert image is not None
            luma = _luma(image.pixel(2, 2))
            if previous is not None:
                with self.subTest(depth=depth):
                    self.assertLessEqual(luma, previous)
            previous = luma

    def test_very_deep_clamps(self) -> None:
        deep = render_preview(_one_chunk(height=SEA_LEVEL - 24))
        deeper = render_preview(_one_chunk(height=SEA_LEVEL - 60))
        assert deep is not None and deeper is not None
        self.assertEqual(deep.pixel(0, 0), deeper.pixel(0, 0))

    def test_sea_level_itself_is_land(self) -> None:
        image = render_preview(_one_chunk(height=SEA_LEVEL, biome="minecraft:plains"))
        assert image is not None
        self.assertEqual(image.pixel(0, 0), (0x8D, 0xB3, 0x60))

    def test_water_ignores_biome(self) -> None:
        ocean = render_preview(_one_chunk(height=50, biome="minecraft:ocean"))
        desert = render_preview(_one_chunk(height=50, biome="minecraft:desert"))
        assert ocean is not None and desert is not None
        self.assertEqual(ocean.rgb, desert.rgb)

    def test_custom_sea_level_shifts_waterline(self) -> None:
        grid = PreviewGrid.build([PreviewChunk(0, 0, _flat_heights(70))], sea_level=80)
        image = render_preview(grid)
        assert image is not None
        red, green, blue = image.pixel(0, 0)
        self.assertGreater(blue, red)
        self.assertGreater(blue, green)


class TestRelief(unittest.TestCase):
    """明暗：西北光源，"西/北更低 ⇒ 更亮"，且只影响陆地。"""

    @staticmethod
    def _land_image(heights: list[int]) -> preview.PreviewImage:
        image = render_preview(_grid(PreviewChunk(0, 0, heights, "minecraft:plains", "")))
        assert image is not None
        return image

    @classmethod
    def _render_with_west_neighbor(cls, west_height: int) -> tuple[int, int, int]:
        """让 (8,8) 的西邻 (7,8) 处于 ``west_height``，其余 70，返回 (8,8) 的颜色。"""
        heights = _flat_heights(70)
        heights[8 * 16 + 7] = west_height
        return cls._land_image(heights).pixel(8, 8)

    def test_west_lower_is_brighter(self) -> None:
        lit = self._render_with_west_neighbor(60)  # 西边更低 ⇒ 朝西北光
        flat = self._render_with_west_neighbor(70)
        shadowed = self._render_with_west_neighbor(80)  # 西边更高 ⇒ 背光
        self.assertGreater(_luma(lit), _luma(flat))
        self.assertLess(_luma(shadowed), _luma(flat))

    def test_north_lower_is_brighter(self) -> None:
        heights = _flat_heights(70)
        heights[7 * 16 + 8] = 60  # (8,7) 在 (8,8) 正北，更低
        lit_image = self._land_image(heights)
        flat_image = render_preview(_one_chunk(height=70))
        assert flat_image is not None
        self.assertGreater(_luma(lit_image.pixel(8, 8)), _luma(flat_image.pixel(8, 8)))

    def test_west_and_north_slopes_accumulate(self) -> None:
        # 高差要小到不撞系数上下限（斜率 ±2 ⇒ 1080 / 斜率 ±4 ⇒ 1160）
        only_west = _flat_heights(70)
        only_west[8 * 16 + 7] = 68
        both = _flat_heights(70)
        both[8 * 16 + 7] = 68
        both[7 * 16 + 8] = 68
        image_west = self._land_image(only_west)
        image_both = self._land_image(both)
        self.assertGreater(_luma(image_both.pixel(8, 8)), _luma(image_west.pixel(8, 8)))

    def test_northwest_corner_has_no_neighbors(self) -> None:
        # (0,0) 没有西/北邻 ⇒ 斜率 0 ⇒ 原色
        image = render_preview(_one_chunk(height=70))
        assert image is not None
        self.assertEqual(image.pixel(0, 0), (0x8D, 0xB3, 0x60))
        # 第二行第一列只有北邻，没有西邻（不能越界读到上一行行尾）
        heights = _flat_heights(70)
        heights[0] = 60  # (0,0) 变低，(0,1) 的北邻
        image = self._land_image(heights)
        self.assertGreater(_luma(image.pixel(0, 1)), _luma(image.pixel(0, 0)))

    def test_relief_can_be_disabled(self) -> None:
        heights = _flat_heights(70)
        heights[8 * 16 + 7] = 50
        with_relief = self._land_image(heights)
        grid = _grid(PreviewChunk(0, 0, heights, "minecraft:plains", ""))
        without = render_preview(grid, relief=False)
        assert without is not None
        self.assertNotEqual(with_relief.pixel(8, 8), without.pixel(8, 8))
        self.assertEqual(without.pixel(8, 8), (0x8D, 0xB3, 0x60))

    def test_relief_is_clamped_not_unbounded(self) -> None:
        # 悬崖高差再大，系数也只到 1280/720，不会溢出成黑/白
        heights = _flat_heights(70)
        heights[8 * 16 + 7] = 200  # 西邻远远更高 ⇒ 背光到极值
        image = self._land_image(heights)
        red, green, blue = image.pixel(8, 8)
        self.assertEqual(red, 0x8D * 720 // 1000)  # 正好是下限系数
        self.assertEqual(green, 0xB3 * 720 // 1000)
        self.assertEqual(blue, 0x60 * 720 // 1000)
        self.assertGreater(min(red, green, blue), 0)

    def test_water_does_not_get_relief(self) -> None:
        heights = _flat_heights(50)
        heights[8 * 16 + 7] = 70  # 西邻是陆地，更高
        image = self._land_image(heights)
        flat_water = render_preview(_one_chunk(height=50))
        assert flat_water is not None
        self.assertEqual(image.pixel(8, 8), flat_water.pixel(0, 0))

    def test_deep_negative_y_is_real_terrain_not_unknown(self) -> None:
        # 1.18+ 的绝对 Y 可以低到 -64；只有 -1 才是"没有高度图"。
        # 深海海床（height=-40）必须渲染成深水，不是"缺数据"的暗群系色。
        image = render_preview(_one_chunk(height=-40, biome="minecraft:ocean"))
        assert image is not None
        red, green, blue = image.pixel(4, 4)
        self.assertGreater(blue, red)
        self.assertGreater(blue, green)

    def test_deep_terrain_gets_relief(self) -> None:
        # 负 Y 的陆地也要走明暗分支。默认海平面 63 会把 -20 判成水下，
        # 所以这里把海平面压到 -64（等价于"只看深板岩层"）。
        heights = _flat_heights(-20)
        heights[8 * 16 + 7] = -23  # 西邻更低 ⇒ 朝光
        dark_side = _flat_heights(-20)
        dark_side[8 * 16 + 7] = -17  # 西邻更高 ⇒ 背光
        lit = render_preview(
            PreviewGrid.build(
                [PreviewChunk(0, 0, heights, "minecraft:deep_dark", "")], sea_level=-64
            ),
            relief=True,
        )
        dim = render_preview(
            PreviewGrid.build(
                [PreviewChunk(0, 0, dark_side, "minecraft:deep_dark", "")], sea_level=-64
            ),
            relief=True,
        )
        assert lit is not None and dim is not None
        self.assertGreater(_luma(lit.pixel(8, 8)), _luma(dim.pixel(8, 8)))


class TestContour(unittest.TestCase):
    """可选等高线：在高度分档边界上压暗一档。"""

    @staticmethod
    def _contour_image(west_height: int) -> preview.PreviewImage:
        heights = _flat_heights(70)
        heights[8 * 16 + 7] = west_height
        image = render_preview(
            _grid(PreviewChunk(0, 0, heights, "minecraft:plains", "")),
            contour=True,
            relief=False,
        )
        assert image is not None
        return image

    def test_contour_leaves_same_band_untouched(self) -> None:
        # 70//8 == 8、71//8 == 8：同档，不加深
        base = render_preview(_one_chunk(height=70), contour=True, relief=False)
        assert base is not None
        self.assertEqual(self._contour_image(71).pixel(8, 8), base.pixel(8, 8))
        self.assertEqual(self._contour_image(64).pixel(8, 8), base.pixel(8, 8))

    def test_contour_darkens_across_band_edge(self) -> None:
        # 79//8 == 9 != 8：跨档 ⇒ 压暗
        base = render_preview(_one_chunk(height=70), contour=True, relief=False)
        assert base is not None
        across = self._contour_image(79)
        self.assertLess(_luma(across.pixel(8, 8)), _luma(base.pixel(8, 8)))

    def test_contour_off_by_default(self) -> None:
        default = render_preview(_one_chunk(height=70))
        explicit = render_preview(_one_chunk(height=70), contour=False)
        assert default is not None and explicit is not None
        self.assertEqual(default.rgb, explicit.rgb)


class TestSlime(unittest.TestCase):
    """史莱姆区块整格叠加。"""

    def test_slime_overlay_raises_green(self) -> None:
        grid = _one_chunk()
        plain = render_preview(grid)
        slimy = render_preview(grid, slime_cells=((0, 0),))
        assert plain is not None and slimy is not None
        before = plain.pixel(8, 8)
        after = slimy.pixel(8, 8)
        self.assertGreater(after[1], before[1])
        # 整块 16×16 都被覆盖，连角落也是
        self.assertEqual(slimy.pixel(0, 0), slimy.pixel(15, 15))

    def test_slime_only_affects_listed_chunk(self) -> None:
        grid = _grid(
            PreviewChunk(0, 0, _flat_heights(70), "minecraft:plains", ""),
            PreviewChunk(1, 0, _flat_heights(70), "minecraft:plains", ""),
        )
        plain = render_preview(grid)
        slimy = render_preview(grid, slime_cells=((0, 0),))
        assert plain is not None and slimy is not None
        self.assertNotEqual(slimy.pixel(8, 8), plain.pixel(8, 8))
        self.assertEqual(slimy.pixel(24, 8), plain.pixel(24, 8))

    def test_slime_outside_grid_is_ignored(self) -> None:
        grid = _one_chunk()
        plain = render_preview(grid)
        off_map = render_preview(grid, slime_cells=((9, 9), (-4, 2)))
        assert plain is not None and off_map is not None
        self.assertEqual(off_map.rgb, plain.rgb)

    def test_slime_over_water(self) -> None:
        grid = _one_chunk(height=50)
        plain = render_preview(grid)
        slimy = render_preview(grid, slime_cells=((0, 0),))
        assert plain is not None and slimy is not None
        self.assertGreater(slimy.pixel(4, 4)[1], plain.pixel(4, 4)[1])


class TestMarkers(unittest.TestCase):
    """标记点：3×3 十字、颜色原样、越界裁剪。"""

    def test_marker_lands_on_its_pixel(self) -> None:
        image = render_preview(_one_chunk(), markers=(Marker(3, 4, 0xFF0000, "home"),))
        assert image is not None
        self.assertEqual(image.pixel(3, 4), (0xFF, 0x00, 0x00))
        self.assertEqual(image.sample_block(3, 4), (0xFF, 0x00, 0x00))

    def test_marker_is_a_cross(self) -> None:
        image = render_preview(_one_chunk(), markers=(Marker(8, 8, 0x00FF00),))
        background = render_preview(_one_chunk())
        assert image is not None and background is not None
        for dx, dy in ((0, 0), (1, 0), (-1, 0), (0, 1), (0, -1)):
            with self.subTest(dx=dx, dy=dy):
                self.assertEqual(image.pixel(8 + dx, 8 + dy), (0x00, 0xFF, 0x00))
        # 对角线不是十字的一部分
        self.assertEqual(image.pixel(9, 9), background.pixel(9, 9))

    def test_marker_color_is_clipped_to_rgb(self) -> None:
        image = render_preview(_one_chunk(), markers=(Marker(1, 1, 0xFF123456),))
        assert image is not None
        self.assertEqual(image.pixel(1, 1), (0x12, 0x34, 0x56))

    def test_marker_at_corner_is_clipped(self) -> None:
        image = render_preview(_one_chunk(), markers=(Marker(0, 0, 0xFFFFFF),))
        assert image is not None
        self.assertEqual(len(image.rgb), 16 * 16 * 3)
        self.assertEqual(image.pixel(0, 0), (0xFF, 0xFF, 0xFF))
        self.assertEqual(image.pixel(1, 0), (0xFF, 0xFF, 0xFF))
        self.assertEqual(image.pixel(0, 1), (0xFF, 0xFF, 0xFF))

    def test_marker_far_outside_is_ignored(self) -> None:
        plain = render_preview(_one_chunk())
        off_map = render_preview(
            _one_chunk(),
            markers=(Marker(500, 500, 0xFFFFFF), Marker(-500, -500, 0xFFFFFF)),
        )
        assert plain is not None and off_map is not None
        self.assertEqual(off_map.rgb, plain.rgb)

    def test_markers_draw_in_order(self) -> None:
        image = render_preview(
            _one_chunk(),
            markers=(Marker(5, 5, 0xFF0000), Marker(5, 5, 0x0000FF)),
        )
        assert image is not None
        self.assertEqual(image.pixel(5, 5), (0x00, 0x00, 0xFF))

    def test_marker_uses_gap_coordinates(self) -> None:
        # 空洞区块上的标记也要能画（先铺底色再画标记）
        grid = _grid(
            PreviewChunk(0, 0, _flat_heights(70), "minecraft:plains", ""),
            PreviewChunk(2, 0, _flat_heights(70), "minecraft:plains", ""),
        )
        image = render_preview(grid, markers=(Marker(16 + 8, 8, 0xFF00FF),))
        assert image is not None
        self.assertEqual(image.pixel(24, 8), (0xFF, 0x00, 0xFF))


class TestUnknownHeights(unittest.TestCase):
    """高度图缺失（``-1``）：不崩、压暗、不画明暗。"""

    def test_all_unknown_does_not_crash(self) -> None:
        grid = _grid(PreviewChunk(0, 0, _flat_heights(-1), "minecraft:plains", ""))
        image = render_preview(grid)
        assert image is not None
        self.assertEqual((image.width, image.height), (16, 16))
        self.assertEqual(len(image.rgb), 16 * 16 * 3)

    def test_unknown_is_darkened_biome_color(self) -> None:
        grid = _grid(PreviewChunk(0, 0, _flat_heights(-1), "minecraft:plains", ""))
        image = render_preview(grid)
        assert image is not None
        red, green, blue = image.pixel(0, 0)
        self.assertLess(red, 0x8D)  # 比正常 plains 暗
        self.assertGreater(red, 0x00)
        # 但仍然是"群系色"的比例关系：绿 > 红 > 蓝
        self.assertGreater(green, red)
        self.assertGreater(red, blue)

    def test_unknown_heights_ignore_relief(self) -> None:
        flat = _flat_heights(-1)
        bumpy = _flat_heights(-1)
        bumpy[0] = 120
        bumpy[1] = 40
        image_flat = render_preview(_grid(PreviewChunk(0, 0, flat)))
        image_bumpy = render_preview(_grid(PreviewChunk(0, 0, bumpy)))
        assert image_flat is not None and image_bumpy is not None
        # 未知格子读的都是压暗后的底色，与邻居无关
        self.assertEqual(image_flat.pixel(8, 8), image_bumpy.pixel(8, 8))

    def test_short_height_array_is_padded_with_unknown(self) -> None:
        grid = _grid(PreviewChunk(0, 0, [70] * 4, "minecraft:plains", ""))
        image = render_preview(grid)
        assert image is not None
        self.assertEqual(len(image.rgb), 16 * 16 * 3)
        self.assertEqual(image.pixel(0, 0), (0x8D, 0xB3, 0x60))  # 已知的 4 格是陆地
        self.assertLess(_luma(image.pixel(15, 15)), _luma(image.pixel(0, 0)))  # 其余是未知

    def test_unknown_biome_name_uses_fallback(self) -> None:
        grid = _grid(PreviewChunk(0, 0, _flat_heights(70), "minecraft:mystery", ""))
        image = render_preview(grid)
        assert image is not None
        expected = biome_color("minecraft:mystery")
        self.assertEqual(image.pixel(0, 0), ((expected >> 16) & 0xFF, (expected >> 8) & 0xFF, expected & 0xFF))


class TestDownsampling(unittest.TestCase):
    """``size`` 的整数倍 nearest 降采样：尺寸、可读、不放大。"""

    @staticmethod
    def _block_grid(chunks_x: int, chunks_z: int, height: int = 70) -> PreviewGrid:
        return _grid(
            *[
                PreviewChunk(cx, cz, _flat_heights(height), "minecraft:plains", "")
                for cx in range(chunks_x)
                for cz in range(chunks_z)
            ]
        )

    def test_small_grid_is_not_upscaled(self) -> None:
        image = render_preview(_one_chunk(), size=320)
        assert image is not None
        self.assertEqual((image.width, image.height), (16, 16))

    def test_exact_half_scale(self) -> None:
        image = render_preview(self._block_grid(20, 20), size=160)
        assert image is not None
        self.assertEqual((image.width, image.height), (160, 160))
        self.assertEqual(image.pixels_per_chunk, 8.0)
        self.assertEqual(len(image.rgb), 160 * 160 * 3)
        # 每个像素还能读
        self.assertEqual(image.pixel(0, 0), image.pixel(159, 159))

    def test_default_size_on_twenty_by_twenty_chunks(self) -> None:
        image = render_preview(self._block_grid(20, 20))
        assert image is not None
        self.assertEqual((image.width, image.height), (320, 320))
        self.assertEqual(len(image.rgb), 320 * 320 * 3)

    def test_non_square_grid(self) -> None:
        image = render_preview(self._block_grid(3, 1), size=32)
        assert image is not None
        # 自然尺寸 48×16，整数倍 2 ⇒ 24×8（最长边不超过 size，不放大）
        self.assertEqual((image.width, image.height), (24, 8))
        self.assertLessEqual(max(image.width, image.height), 32)

    def test_sample_block_maps_several_blocks_to_one_pixel(self) -> None:
        image = render_preview(self._block_grid(20, 20), size=160)
        assert image is not None
        # 2 倍降采样：方块 (0,0) 和 (1,1) 落在同一个像素里
        self.assertEqual(image.sample_block(0, 0), image.sample_block(1, 1))
        self.assertEqual(image.sample_block(0, 0), image.pixel(0, 0))

    def test_downsample_preserves_water_and_land(self) -> None:
        grid = _grid(
            PreviewChunk(0, 0, _flat_heights(50), "minecraft:ocean", ""),
            PreviewChunk(1, 0, _flat_heights(70), "minecraft:plains", ""),
        )
        # 自然尺寸 32×16，最长边 32 → size=16 时整数倍 2 ⇒ 16×8
        image = render_preview(grid, size=16)
        assert image is not None
        self.assertEqual((image.width, image.height), (16, 8))
        water = image.pixel(2, 4)
        land = image.pixel(12, 4)
        self.assertGreater(water[2], water[0])
        self.assertGreater(land[1], land[2])


class TestDeterminism(unittest.TestCase):
    """确定性：同一入参连渲两次必须字节完全一致（UI 层要按字节缓存）。"""

    @staticmethod
    def _mixed_grid() -> PreviewGrid:
        chunks = []
        for cx in range(6):
            for cz in range(6):
                heights = []
                for z in range(16):
                    for x in range(16):
                        heights.append(63 + ((cx * 16 + x) * 7 + (cz * 16 + z) * 3) % 41 - 12)
                biome = ("minecraft:plains", "minecraft:forest", "minecraft:ocean")[
                    (cx + cz) % 3
                ]
                chunks.append(PreviewChunk(cx, cz, heights, biome, ""))
        return _grid(*chunks)

    def test_two_renders_are_identical(self) -> None:
        grid = self._mixed_grid()
        for kwargs in ({}, {"relief": False}, {"contour": True}, {"size": 48}):
            with self.subTest(kwargs=kwargs):
                first = render_preview(grid, **kwargs)
                second = render_preview(grid, **kwargs)
                assert first is not None and second is not None
                self.assertEqual(first.rgb, second.rgb)
                self.assertEqual((first.width, first.height), (second.width, second.height))

    def test_render_does_not_mutate_grid(self) -> None:
        grid = self._mixed_grid()
        before = {key: list(chunk.heights) for key, chunk in grid.chunks.items()}
        render_preview(grid, slime_cells=((0, 0),), markers=(Marker(1, 1, 0xFFFFFF),))
        after = {key: list(chunk.heights) for key, chunk in grid.chunks.items()}
        self.assertEqual(before, after)
        self.assertEqual(len(grid.chunks), 36)

    def test_result_is_bytes_not_bytearray(self) -> None:
        image = render_preview(_one_chunk())
        assert image is not None
        self.assertIsInstance(image.rgb, bytes)


class TestPureStdlib(unittest.TestCase):
    """渲染内核必须与 UI 解耦：不 import Qt / Pillow / numpy。"""

    FORBIDDEN = ("PyQt6", "PyQt5", "PySide6", "PIL", "numpy", "cv2", "pygame")

    def test_module_imports_are_stdlib_only(self) -> None:
        source = pathlib.Path(preview.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                imported.add(node.module.split(".")[0])
        for name in self.FORBIDDEN:
            with self.subTest(module=name):
                self.assertNotIn(name, imported)
        # 只允许 stdlib 的标准库模块：多出任何一个都要在评审时说明
        self.assertLessEqual(imported, {"__future__", "dataclasses", "typing"})

    def test_preview_does_not_pull_in_siblings(self) -> None:
        # preview 是渲染内核的"叶子"：不能反向依赖 report / save_page
        source = pathlib.Path(preview.__file__).read_text(encoding="utf-8")
        for name in ("offcraft.saves.report", "offcraft.saves.save_page", "offcraft.saves.anvil"):
            with self.subTest(module=name):
                self.assertNotIn(f"import {name}", source)

    def test_no_qt_modules_loaded_by_import(self) -> None:
        # 子进程里单独 import，确认没有顺带拉进 Qt（本进程可能已被别的测试污染）
        import subprocess

        code = (
            "import sys; import offcraft.saves.preview; "
            "bad=[m for m in ('PyQt6','PIL','numpy') if m in sys.modules]; "
            "print(','.join(bad))"
        )
        completed = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), "", "preview 不应拉入 Qt/Pillow/numpy")


class TestChunkSpan(unittest.TestCase):
    """``chunk_span`` 的便捷封装。"""

    def test_span_of_grid(self) -> None:
        grid = _grid(
            PreviewChunk(-2, -1, _flat_heights(64)),
            PreviewChunk(3, 5, _flat_heights(64)),
        )
        self.assertEqual(chunk_span(grid), (-2, -1, 3, 5))

    def test_span_of_empty_grid(self) -> None:
        self.assertEqual(chunk_span(PreviewGrid.build([])), (0, 0, 0, 0))
        self.assertEqual(chunk_span(None), (0, 0, 0, 0))


class TestPerformance(unittest.TestCase):
    """性能护栏：400 区块 / 320px 必须在 1.5s 内渲完（否则 UI 会卡住主线程）。"""

    @staticmethod
    def _mountain_grid(size: int = 20) -> PreviewGrid:
        """20×20 = 400 区块的起伏地形（最坏情况：明暗全走 slopes 分支）。"""
        chunks = []
        for cx in range(size):
            for cz in range(size):
                heights = []
                for z in range(16):
                    for x in range(16):
                        world_x = cx * 16 + x
                        world_z = cz * 16 + z
                        heights.append(63 + (world_x * world_x + world_z * world_z) % 97 - 20)
                chunks.append(PreviewChunk(cx, cz, heights, "minecraft:plains", ""))
        return _grid(*chunks)

    def test_four_hundred_chunks_under_one_and_a_half_seconds(self) -> None:
        # 本地实测（Python 3.12.1 / Windows / 单线程）：
        #   400 区块 320px 起伏地形 约 57 ms（首渲）/ 约 48 ms（二次）
        #   加上 slime_cells + markers + contour 约 54 ms
        # 这里留了 ~25 倍余量，只为拦住"O(像素²)"之类的复杂度倒退，不追求精确计时。
        grid = self._mountain_grid()
        self.assertEqual(grid.chunk_count, 400)
        started = time.perf_counter()
        image = render_preview(grid, size=320)
        elapsed = time.perf_counter() - started
        assert image is not None
        self.assertEqual((image.width, image.height), (320, 320))
        self.assertLess(elapsed, 1.5, f"400 区块渲染耗时 {elapsed * 1000:.0f} ms，超过 1.5s 护栏")

    def test_render_with_all_overlays_is_still_fast(self) -> None:
        grid = self._mountain_grid()
        started = time.perf_counter()
        image = render_preview(
            grid,
            size=320,
            slime_cells=[(cx, cz) for cx in range(0, 20, 3) for cz in range(0, 20, 3)],
            markers=[Marker(cx * 16, cz * 16, 0xFF0000) for cx in range(0, 20, 5) for cz in range(0, 20, 5)],
            contour=True,
        )
        elapsed = time.perf_counter() - started
        self.assertIsNotNone(image)
        self.assertLess(elapsed, 1.5, f"叠加全部图层后耗时 {elapsed * 1000:.0f} ms，超过 1.5s 护栏")


if __name__ == "__main__":
    unittest.main()
