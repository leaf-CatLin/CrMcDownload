"""存档俯视预览的**只读渲染内核**：逐区块高度图 → 一张俯视 RGB 位图。

``report.py`` 扫描时顺带采到了每个区块的 ``Heightmaps``、主导生物群系和顶层
方块，这一层把它们拼成预览图。界面（Qt）只需要 ``QImage(bytes, w, h, RGB888)``
把 :attr:`PreviewImage.rgb` 包一层——**这里不 import 任何第三方库**，也不碰
存档目录（没有任何写盘代码），这样渲染逻辑可以直接在纯 stdlib 环境里单测。

渲染管线（顺序固定，保证同一入参 → 字节完全相同的输出）：

1. 每区块 16×16 像素（1 像素 = 1 方块），按 ``min_chunk_x/z`` 对齐成整块画布；
   缺失区块的位置留"空洞"（暗色）；
2. ``height == -1``（没有高度图）→ 群系色 × 0.55，且**不参与明暗**——老存档
   缺高度图时是"该暗的暗"，而不是把整张图糊成灰色；
3. ``height < sea_level`` → 水色，按深度从浅 ``0x3E76B8`` 插值到深 ``0x1B3468``；
4. 其余是陆地：群系色；``relief=True`` 时用"西/北邻高度差"做简单朗伯明暗
   （西北光源：西边/北边更低 = 朝光 = 更亮），系数 0.72~1.28；
5. ``slime_cells`` 里的区块整格叠 40% 的 ``0x7ED957``；
6. ``markers`` 画 3×3 像素十字（越界裁剪）；
7. 必要时按**整数倍** nearest 降采样到 ``size``（不放大，纯整数索引）。

确定性：所有明暗都是**整数千分比**（``factor`` 是 720~1280 的整数），没有浮点
中间量。唯一用到浮点的地方是 :attr:`PreviewImage.pixels_per_chunk` 这个展示用
字段（由最终宽高直接除出来），不参与像素计算。

性能（本地实测，纯 Python 单线程，320×320 = 20×20 区块）：全部陆地 + relief
约 55~75 ms；平坦地形（明暗系数全 1000，命中同色快路径）约 40 ms；只做群系色
（``relief=False``）约 30 ms。降采样与 marker 的取舍：marker 是在**降采样之后**
按最终分辨率画的。按"先画 marker 再降采样"的字面顺序，nearest 采样会把 3×3 的
十字整块丢掉（大网格降到 320px 时 marker 必然消失）；缩放比为 1 时两种做法逐
像素相同，所以这里选"缩完再画"，保证任何尺寸下标记都可见。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence

__all__ = [
    "SEA_LEVEL",
    "BIOME_COLORS",
    "PreviewChunk",
    "PreviewGrid",
    "PreviewImage",
    "Marker",
    "render_preview",
    "biome_color",
    "chunk_span",
]

#: 海平面 Y：高度图值 < 它就算水下。1.18+ 的 ``Heightmaps`` 值换算成绝对 Y 后
#: 与原版海平面一致（水面方块在 62，地面上方第一格空气是 63）。
SEA_LEVEL = 63

#: 高度图里的"未知"哨兵值。**只认 -1**：1.18+ 的深板岩层绝对 Y 可以低到 -64，
#: 用 "负数 = 未知" 会把深海海床/深洞全画成缺数据。
_UNKNOWN_HEIGHT = -1

#: 没有高度图/未知群系时的"空气色"（暗蓝灰）
_VOID_COLOR = 0x2B2B33
#: 表里查不到的群系回退色（中性草色）
_FALLBACK_COLOR = 0x6E7B52

#: 未知高度图的压暗系数（千分比）——原版地图"没数据"也是压暗的
_UNKNOWN_DARKEN = 550
#: 等高线加深系数（千分比）
_CONTOUR_SHADE = 235
#: 等高线的高度分档（每 8 格 Y 一条）
_CONTOUR_BAND = 8

#: 水色：浅 → 深（按深度线性插值，见 :data:`_WATER_RAMP`）
_WATER_SHALLOW = (0x3E, 0x76, 0xB8)
_WATER_DEEP = (0x1B, 0x34, 0x68)
#: 深度（``sea_level - height``，单位方块）插值上限；再深就取最深色
_WATER_DEPTH_MAX = 24

#: 史莱姆区块叠加色 / 混合比例（千分比）
_SLIME_COLOR = 0x7ED957
_SLIME_MIX = 400

#: 明暗系数范围与"每格高差"的斜率（千分比）：斜率 = 西侧高差 + 北侧高差
_RELIEF_MIN = 720
_RELIEF_MAX = 1280
_RELIEF_STEP = 40
#: 斜率截断范围（超过就取极值，避免大悬崖把系数拉飞）
_RELIEF_CLAMP = 64

#: 1.21 的群系 id → 0xRRGGBB。**只放"现行 id"**，旧 id 在下面用别名指过来，
#: 这样同一片群系只有一个颜色定义，改色不会漏掉别名。
_BIOME_COLORS: dict[str, int] = {
    # ---------------------------------------------------------- 主世界：森林系
    "minecraft:plains": 0x8DB360,
    "minecraft:forest": 0x3B6B35,
    "minecraft:birch_forest": 0x6F9B5A,
    "minecraft:dark_forest": 0x22432A,
    "minecraft:flower_forest": 0x7AA84F,
    "minecraft:sunflower_plains": 0xC9B94E,
    "minecraft:pale_garden": 0x8E9C93,
    "minecraft:taiga": 0x3F6B4C,
    "minecraft:old_growth_taiga": 0x2E5240,
    "minecraft:old_growth_pine_taiga": 0x2E5240,
    "minecraft:old_growth_spruce_taiga": 0x2E5240,
    "minecraft:jungle": 0x2F8B24,
    "minecraft:sparse_jungle": 0x4F8F3A,
    "minecraft:bamboo_jungle": 0x67933F,
    "minecraft:swamp": 0x435E30,
    "minecraft:mangrove_swamp": 0x3E6B4A,
    # ---------------------------------------------------------- 主世界：干旱系
    "minecraft:desert": 0xDBD08C,
    "minecraft:badlands": 0xC56B32,
    "minecraft:eroded_badlands": 0xB85A2A,
    "minecraft:wooded_badlands": 0x8E5A32,
    "minecraft:savanna": 0xBDB161,
    "minecraft:savanna_plateau": 0xC0B46A,
    "minecraft:windswept_savanna": 0xC0B46A,
    # ---------------------------------------------------------- 主世界：寒冷系
    "minecraft:snowy_plains": 0xE8F0F0,
    "minecraft:snowy_taiga": 0xA9C0B5,
    "minecraft:ice_spikes": 0xD8ECF5,
    "minecraft:meadow": 0x86B24B,
    "minecraft:cherry_grove": 0xE3A5C4,
    "minecraft:grove": 0x9FB7A6,
    "minecraft:snowy_slopes": 0xE2EDF0,
    "minecraft:jagged_peaks": 0xC9CDD2,
    "minecraft:frozen_peaks": 0xDCE7EC,
    "minecraft:stony_peaks": 0x9EA3A8,
    "minecraft:windswept_hills": 0x8F9B8A,
    "minecraft:windswept_gravelly_hills": 0x8C8E85,
    "minecraft:windswept_forest": 0x5E7F5A,
    # ---------------------------------------------------------- 主世界：水域/海岸
    "minecraft:ocean": 0x2C5C8A,
    "minecraft:deep_ocean": 0x1F4468,
    "minecraft:warm_ocean": 0x2E7FA8,
    "minecraft:lukewarm_ocean": 0x2A6E9E,
    "minecraft:cold_ocean": 0x28527E,
    "minecraft:deep_cold_ocean": 0x1C3C60,
    "minecraft:frozen_ocean": 0x8FA9C4,
    "minecraft:deep_frozen_ocean": 0x6E88A6,
    "minecraft:river": 0x3A6FA8,
    "minecraft:frozen_river": 0xA9C6DA,
    "minecraft:beach": 0xE7DDA8,
    "minecraft:snowy_beach": 0xE8EEEB,
    "minecraft:stony_shore": 0x8A8B87,
    "minecraft:mushroom_fields": 0xB08C7A,
    # ---------------------------------------------------------- 主世界：洞穴/深暗
    "minecraft:dripstone_caves": 0x8A7B6B,
    "minecraft:lush_caves": 0x4E8A4A,
    "minecraft:deep_dark": 0x24303A,
    # ---------------------------------------------------------- 下界
    "minecraft:nether_wastes": 0x8C3A2A,
    "minecraft:basalt_deltas": 0x5A5A62,
    "minecraft:soul_sand_valley": 0x6B4A42,
    "minecraft:crimson_forest": 0x8C2E3A,
    "minecraft:warped_forest": 0x2E7A72,
    # ---------------------------------------------------------- 末地
    "minecraft:the_end": 0xD6D2A2,
    "minecraft:small_end_islands": 0xC9C79A,
    "minecraft:end_midlands": 0xD2CE9E,
    "minecraft:end_highlands": 0xDED9A6,
    "minecraft:end_barrens": 0xB9B68C,
    "minecraft:the_void": _VOID_COLOR,
}

#: 1.13 之前 / 1.18 改名前的**旧 id** → 现行 id 的别名。
#: 老存档里这些 id 还很常见（1.13~1.17 的存档尤其多），不映射就会全灰。
_LEGACY_ALIASES: dict[str, str] = {
    # 1.18 把 "_hills"/"_mountains"/"_plateau" 这整批"变种群系"并进了父群系
    "minecraft:jungle_hills": "minecraft:jungle",
    "minecraft:jungle_edge": "minecraft:sparse_jungle",
    "minecraft:modified_jungle": "minecraft:jungle",
    "minecraft:modified_jungle_edge": "minecraft:sparse_jungle",
    "minecraft:desert_hills": "minecraft:desert",
    "minecraft:desert_lakes": "minecraft:desert",
    "minecraft:mutated_plains": "minecraft:sunflower_plains",
    "minecraft:mutated_forest": "minecraft:flower_forest",
    "minecraft:mutated_swamp": "minecraft:swamp",
    "minecraft:swamp_hills": "minecraft:swamp",
    "minecraft:birch_forest_hills": "minecraft:birch_forest",
    "minecraft:tall_birch_forest": "minecraft:birch_forest",
    "minecraft:tall_birch_hills": "minecraft:birch_forest",
    "minecraft:dark_forest_hills": "minecraft:dark_forest",
    "minecraft:taiga_hills": "minecraft:taiga",
    "minecraft:taiga_mountains": "minecraft:taiga",
    "minecraft:giant_tree_taiga": "minecraft:old_growth_pine_taiga",
    "minecraft:giant_tree_taiga_hills": "minecraft:old_growth_pine_taiga",
    "minecraft:giant_spruce_taiga": "minecraft:old_growth_spruce_taiga",
    "minecraft:giant_spruce_taiga_hills": "minecraft:old_growth_spruce_taiga",
    "minecraft:snowy_tundra": "minecraft:snowy_plains",
    "minecraft:snowy_mountains": "minecraft:snowy_plains",
    "minecraft:snowy_taiga_hills": "minecraft:snowy_taiga",
    "minecraft:snowy_taiga_mountains": "minecraft:snowy_taiga",
    "minecraft:extreme_hills": "minecraft:windswept_hills",
    "minecraft:extreme_hills_plus": "minecraft:windswept_hills",
    "minecraft:mountain_edge": "minecraft:windswept_hills",
    "minecraft:gravelly_mountains": "minecraft:windswept_gravelly_hills",
    "minecraft:modified_gravelly_mountains": "minecraft:windswept_gravelly_hills",
    "minecraft:wooded_mountains": "minecraft:windswept_forest",
    "minecraft:shattered_savanna": "minecraft:windswept_savanna",
    "minecraft:shattered_savanna_plateau": "minecraft:windswept_savanna",
    "minecraft:badlands_plateau": "minecraft:badlands",
    "minecraft:wooded_badlands_plateau": "minecraft:wooded_badlands",
    "minecraft:modified_badlands_plateau": "minecraft:eroded_badlands",
    "minecraft:modified_wooded_badlands_plateau": "minecraft:wooded_badlands",
    # 1.18 的正名替换
    "minecraft:stone_shore": "minecraft:stony_shore",
    "minecraft:stone_beach": "minecraft:stony_shore",
    "minecraft:cold_beach": "minecraft:snowy_beach",
    "minecraft:mushroom_island": "minecraft:mushroom_fields",
    "minecraft:mushroom_island_shore": "minecraft:mushroom_fields",
    # 1.16 之前下界只有一种群系
    "minecraft:nether": "minecraft:nether_wastes",
    "minecraft:hell": "minecraft:nether_wastes",
    # 1.13 的"暖深海"从未生成过，但旧数据里可能有
    "minecraft:deep_warm_ocean": "minecraft:warm_ocean",
}

#: ``"minecraft:plains"`` → ``0xRRGGBB``。**含旧 id 别名**（值指向对应新群系的
#: 颜色），所以拿它做"群系 → 颜色"的查表不需要再判版本。
BIOME_COLORS: dict[str, int] = dict(_BIOME_COLORS)
for _alias, _target in _LEGACY_ALIASES.items():
    BIOME_COLORS[_alias] = _BIOME_COLORS[_target]
del _alias, _target


def _build_water_ramp() -> tuple[int, ...]:
    """预计算深度 0..``_WATER_DEPTH_MAX`` 的水色（打包成 0xRRGGBB）。"""
    r0, g0, b0 = _WATER_SHALLOW
    r1, g1, b1 = _WATER_DEEP
    span = _WATER_DEPTH_MAX
    ramp: list[int] = []
    for depth in range(span + 1):
        red = (r0 * (span - depth) + r1 * depth) // span
        green = (g0 * (span - depth) + g1 * depth) // span
        blue = (b0 * (span - depth) + b1 * depth) // span
        ramp.append((red << 16) | (green << 8) | blue)
    return tuple(ramp)


#: 水色阶梯：索引 = 深度（0 浅 → ``_WATER_DEPTH_MAX`` 深）
_WATER_RAMP = _build_water_ramp()

#: 明暗系数表：斜率 → 千分比系数。查表代替每像素乘除，且天然整数、确定。
_RELIEF_FACTORS: dict[int, int] = {
    slope: max(_RELIEF_MIN, min(_RELIEF_MAX, 1000 + slope * _RELIEF_STEP))
    for slope in range(-_RELIEF_CLAMP, _RELIEF_CLAMP + 1)
}

#: 3×3 十字的 5 个偏移（顺序固定，方便"中心像素必被画到"的推理）
_MARKER_CROSS = ((0, 0), (1, 0), (-1, 0), (0, 1), (0, -1))

#: 明暗/混色的定点分母（千分比）
_MILLI = 1000


def _darken(color: int, permille: int) -> int:
    """把 ``0xRRGGBB`` 整体乘 ``permille/1000``（整数运算，截断）。"""
    red = ((color >> 16) & 0xFF) * permille // _MILLI
    green = ((color >> 8) & 0xFF) * permille // _MILLI
    blue = (color & 0xFF) * permille // _MILLI
    return (red << 16) | (green << 8) | blue


#: 完全没有区块数据的位置（画布空洞）用的颜色：空气色压暗
_HOLE_COLOR = _darken(_VOID_COLOR, _UNKNOWN_DARKEN)


def biome_color(biome: str) -> int:
    """群系 id → ``0xRRGGBB``。

    兼容三种写法：``"minecraft:plains"``、裸名 ``"plains"``；``""``/未知的
    "空气类"给暗色 ``0x2B2B33``，其它查不到的给中性草色 ``0x6E7B52``
    （这样老存档不会整片灰，只是"配色不准"）。
    """
    key = biome.strip() if isinstance(biome, str) else ""
    if not key:
        return _VOID_COLOR
    if ":" not in key:
        key = "minecraft:" + key
    if key in ("minecraft:air", "minecraft:cave_air", "minecraft:void_air"):
        return _VOID_COLOR
    return BIOME_COLORS.get(key, _FALLBACK_COLOR)


@dataclass(frozen=True, slots=True)
class PreviewChunk:
    """一个区块的预览采样数据（扫描时顺带采到，不含方块数组）。

    ``heights`` 是 256 项、索引 ``i = z * 16 + x`` 的**绝对 Y**（游戏里的
    ``Heightmaps`` 值要先加回 ``yPos * 16`` 再减 1，见 ``report._absorb_chunk``），
    没有高度图时整段用 ``-1``。
    """

    chunk_x: int
    chunk_z: int
    heights: Sequence[int]
    biome: str = ""
    top_block: str = ""


@dataclass(slots=True)
class PreviewGrid:
    """一张预览画布覆盖的区块集合 + 边界。

    正常构造走 :meth:`build`（自动算边界、按坐标去重）；字段公开是为了让
    ``report`` 能把扫描结果直接塞进来。
    """

    chunks: dict[tuple[int, int], PreviewChunk]
    min_chunk_x: int
    min_chunk_z: int
    max_chunk_x: int
    max_chunk_z: int
    sea_level: int = SEA_LEVEL

    # ------------------------------------------------------------------ 尺寸
    @property
    def chunk_width(self) -> int:
        """横向覆盖的区块数；空网格为 0。"""
        if not self.chunks:
            return 0
        return max(0, self.max_chunk_x - self.min_chunk_x + 1)

    @property
    def chunk_height(self) -> int:
        """纵向覆盖的区块数；空网格为 0。"""
        if not self.chunks:
            return 0
        return max(0, self.max_chunk_z - self.min_chunk_z + 1)

    @property
    def chunk_count(self) -> int:
        return len(self.chunks)

    def contains(self, chunk_x: int, chunk_z: int) -> bool:
        if not self.chunks:
            return False
        return (
            self.min_chunk_x <= chunk_x <= self.max_chunk_x
            and self.min_chunk_z <= chunk_z <= self.max_chunk_z
        )

    def chunk(self, chunk_x: int, chunk_z: int) -> PreviewChunk | None:
        return self.chunks.get((chunk_x, chunk_z))

    def height_range(self) -> tuple[int, int]:
        """``(最低 Y, 最高 Y)``，忽略 ``-1``；空网格或无高度图返回 ``(0, 0)``。"""
        low: int | None = None
        high: int | None = None
        for chunk in self.chunks.values():
            for value in chunk.heights:
                if value == _UNKNOWN_HEIGHT:
                    continue
                if low is None or value < low:
                    low = value
                if high is None or value > high:
                    high = value
        if low is None or high is None:
            return (0, 0)
        return (low, high)

    @classmethod
    def build(
        cls,
        chunks: Iterable[PreviewChunk],
        *,
        sea_level: int = SEA_LEVEL,
    ) -> "PreviewGrid":
        """把任意顺序/重复的区块列表收成网格；**后者覆盖前者**（同坐标去重）。"""
        table: dict[tuple[int, int], PreviewChunk] = {}
        for chunk in chunks:
            table[(int(chunk.chunk_x), int(chunk.chunk_z))] = chunk
        if not table:
            return cls(
                chunks={},
                min_chunk_x=0,
                min_chunk_z=0,
                max_chunk_x=0,
                max_chunk_z=0,
                sea_level=sea_level,
            )
        xs = [key[0] for key in table]
        zs = [key[1] for key in table]
        return cls(
            chunks=table,
            min_chunk_x=min(xs),
            min_chunk_z=min(zs),
            max_chunk_x=max(xs),
            max_chunk_z=max(zs),
            sea_level=sea_level,
        )


@dataclass(frozen=True, slots=True)
class Marker:
    """图上的一个标记点（世界**方块**坐标，颜色原样画）。"""

    x: int
    z: int
    color: int
    label: str = ""


@dataclass(frozen=True, slots=True)
class PreviewImage:
    """渲染结果：行优先、紧密排列的 RGB888。

    界面侧只需要 ``QImage(self.rgb, self.width, self.height, 3 * self.width,
    QImage.Format.Format_RGB888)``（注意 ``rgb`` 是 ``bytes``，Qt 会共享/拷贝它，
    调用方要保持引用到绘制完成）。
    """

    width: int
    height: int
    rgb: bytes
    origin_chunk_x: int
    origin_chunk_z: int
    chunk_width: int
    chunk_height: int
    pixels_per_chunk: float

    def pixel(self, x: int, y: int) -> tuple[int, int, int]:
        """读一个像素；越界抛 :class:`IndexError`（这是调用方的编程错误）。"""
        if not (0 <= x < self.width and 0 <= y < self.height):
            raise IndexError(f"像素越界：({x}, {y}) 不在 {self.width}×{self.height} 内")
        offset = (y * self.width + x) * 3
        rgb = self.rgb
        return (rgb[offset], rgb[offset + 1], rgb[offset + 2])

    def sample_block(self, block_x: int, block_z: int) -> tuple[int, int, int] | None:
        """世界**方块**坐标 → 像素颜色（按像素中心取样）；画布外返回 ``None``。"""
        span_x = self.chunk_width * 16
        span_z = self.chunk_height * 16
        if span_x <= 0 or span_z <= 0:
            return None
        rel_x = block_x - self.origin_chunk_x * 16
        rel_z = block_z - self.origin_chunk_z * 16
        if not (0 <= rel_x < span_x and 0 <= rel_z < span_z):
            return None
        # 方块中心 (rel + 0.5) 落在哪个降采样后的像素里；整数运算，无浮点
        px = ((2 * rel_x + 1) * self.width) // (2 * span_x)
        py = ((2 * rel_z + 1) * self.height) // (2 * span_z)
        px = min(px, self.width - 1)
        py = min(py, self.height - 1)
        return self.pixel(px, py)


def _fill_heights(
    grid: PreviewGrid,
    natural_w: int,
    natural_h: int,
) -> tuple[list[int], list[int]]:
    """把各区块的 256 项高度平铺进整张画布；同时算出每列的底色。

    底色是"群系色"，无高度图（``-1``）的列在这里就换算成压暗版
    （× 0.55），这样渲染热循环里不用再判断——两者都只是查表。

    用切片整行赋值而不是逐格循环——1024 个格子 × 每格两次 Python 赋值在
    320×320 画布上会占掉三分之一的时间。
    """
    total = natural_w * natural_h
    heights = [-1] * total
    bases = [_HOLE_COLOR] * total
    for chunk in grid.chunks.values():
        x0 = (chunk.chunk_x - grid.min_chunk_x) * 16
        z0 = (chunk.chunk_z - grid.min_chunk_z) * 16
        if x0 < 0 or z0 < 0 or x0 + 16 > natural_w or z0 + 16 > natural_h:
            continue  # 手工构造的边界不一致：跳过越界区块而不是崩掉
        base = biome_color(chunk.biome)
        dark = _darken(base, _UNKNOWN_DARKEN)
        raw = chunk.heights
        values = raw if isinstance(raw, (list, tuple)) else list(raw or ())
        count = min(len(values), 256)
        for row in range(16):
            src = row * 16
            dst = (z0 + row) * natural_w + x0
            if src + 16 <= count:
                heights[dst : dst + 16] = values[src : src + 16]
            else:
                # 短高度图：缺的部分按"未知"处理（-1），不放宽成 0
                heights[dst : dst + 16] = [
                    values[src + col] if src + col < count else -1 for col in range(16)
                ]
            bases[dst : dst + 16] = [
                dark if value == _UNKNOWN_HEIGHT else base
                for value in heights[dst : dst + 16]
            ]
    return heights, bases


def render_preview(
    grid: PreviewGrid | None,
    *,
    size: int = 320,
    slime_cells: Iterable[tuple[int, int]] = (),
    markers: Iterable[Marker] = (),
    relief: bool = True,
    contour: bool = False,
) -> PreviewImage | None:
    """把网格渲成俯视 RGB 位图；网格为空（或 ``None``）返回 ``None``。

    参数见模块 docstring。``size`` 是**最长边**的目标像素数；内部先按
    1 像素/方块渲染，再按 ``ceil(最长边 / size)`` 的整数倍 nearest 降采样——
    画布本来就比 ``size`` 小时不放大（放大只会糊掉且白烧 CPU）。
    """
    if grid is None or not grid.chunks:
        return None

    chunk_w = grid.chunk_width
    chunk_h = grid.chunk_height
    if chunk_w <= 0 or chunk_h <= 0:
        return None
    natural_w = chunk_w * 16
    natural_h = chunk_h * 16
    sea = grid.sea_level

    heights, bases = _fill_heights(grid, natural_w, natural_h)

    relief_on = bool(relief)
    contour_on = bool(contour)
    water = _WATER_RAMP
    water_max = _WATER_DEPTH_MAX
    factors = _RELIEF_FACTORS
    clamp = _RELIEF_CLAMP
    band = _CONTOUR_BAND
    contour_shade = _CONTOUR_SHADE
    millis = _MILLI
    width = natural_w

    pixels = bytearray(natural_w * natural_h * 3)
    # (群系色, 明暗系数) → 打包后的颜色。同一片群系 + 同样的坡面在整张图上
    # 反复出现，缓存命中率很高；键用整数（base * 2048 + factor，factor < 2048）
    # 比元组哈希快。
    shade_cache: dict[int, int] = {}

    offset = 0
    index = 0
    for row in range(natural_h):
        for col in range(width):
            height = heights[index]
            if height == _UNKNOWN_HEIGHT:
                # 无高度图（-1）：压暗的群系色，不参与明暗
                packed = bases[index]
            elif height < sea:
                depth = sea - height
                if depth > water_max:
                    depth = water_max
                packed = water[depth]
            else:
                base = bases[index]
                factor = millis
                if relief_on or contour_on:
                    west = -1
                    north = -1
                    slope = 0
                    if col:
                        west = heights[index - 1]
                        if west != _UNKNOWN_HEIGHT:
                            slope = height - west
                    if row:
                        north = heights[index - width]
                        if north != _UNKNOWN_HEIGHT:
                            slope += height - north
                    if relief_on:
                        if slope < -clamp:
                            slope = -clamp
                        elif slope > clamp:
                            slope = clamp
                        factor = factors[slope]
                    if contour_on:
                        band_here = height // band
                        west_band = (
                            west != _UNKNOWN_HEIGHT and west // band != band_here
                        )
                        north_band = (
                            north != _UNKNOWN_HEIGHT and north // band != band_here
                        )
                        if (col and west_band) or (row and north_band):
                            factor = factor * contour_shade // millis
                if factor == millis:
                    packed = base
                else:
                    key = base * 2048 + factor
                    packed = shade_cache.get(key)
                    if packed is None:
                        packed = (
                            (((base >> 16) & 0xFF) * factor // millis) << 16
                            | (((base >> 8) & 0xFF) * factor // millis) << 8
                            | ((base & 0xFF) * factor // millis)
                        )
                        shade_cache[key] = packed
            pixels[offset] = (packed >> 16) & 0xFF
            pixels[offset + 1] = (packed >> 8) & 0xFF
            pixels[offset + 2] = packed & 0xFF
            offset += 3
            index += 1

    # ---- 5) 史莱姆区块：整格叠一层绿 -------------------------------------
    slime = _SLIME_COLOR
    slime_r = (slime >> 16) & 0xFF
    slime_g = (slime >> 8) & 0xFF
    slime_b = slime & 0xFF
    mix = _SLIME_MIX
    keep = millis - mix
    for cell_x, cell_z in slime_cells:
        x0 = (cell_x - grid.min_chunk_x) * 16
        z0 = (cell_z - grid.min_chunk_z) * 16
        left = max(x0, 0)
        top = max(z0, 0)
        right = min(x0 + 16, natural_w)
        bottom = min(z0 + 16, natural_h)
        if left >= right or top >= bottom:
            continue
        for py in range(top, bottom):
            position = (py * natural_w + left) * 3
            for _ in range(right - left):
                pixels[position] = (pixels[position] * keep + slime_r * mix) // millis
                pixels[position + 1] = (
                    pixels[position + 1] * keep + slime_g * mix
                ) // millis
                pixels[position + 2] = (
                    pixels[position + 2] * keep + slime_b * mix
                ) // millis
                position += 3

    # ---- 7) 整数倍 nearest 降采样 ----------------------------------------
    scale = 1
    longest = natural_w if natural_w > natural_h else natural_h
    if size and size > 0 and longest > size:
        scale = -(-longest // size)  # ceil
        final_w = -(-natural_w // scale)
        final_h = -(-natural_h // scale)
        sampled = bytearray(final_w * final_h * 3)
        source = pixels
        max_x = natural_w - 1
        max_y = natural_h - 1
        position = 0
        for py in range(final_h):
            src_row = min(py * scale, max_y) * natural_w
            for px in range(final_w):
                src = (src_row + min(px * scale, max_x)) * 3
                sampled[position] = source[src]
                sampled[position + 1] = source[src + 1]
                sampled[position + 2] = source[src + 2]
                position += 3
        pixels = sampled
    final_w = -(-natural_w // scale)
    final_h = -(-natural_h // scale)

    # ---- 6) marker：3×3 像素十字（缩完再画，见模块 docstring 的取舍说明）--
    for marker in markers:
        rel_x = marker.x - grid.min_chunk_x * 16
        rel_z = marker.z - grid.min_chunk_z * 16
        # 先映射到最终像素；floor 除法对负坐标也成立，配合逐像素裁剪
        center_x = rel_x // scale
        center_y = rel_z // scale
        color = marker.color & 0xFFFFFF
        red = (color >> 16) & 0xFF
        green = (color >> 8) & 0xFF
        blue = color & 0xFF
        for dx, dy in _MARKER_CROSS:
            px = center_x + dx
            py = center_y + dy
            if 0 <= px < final_w and 0 <= py < final_h:
                position = (py * final_w + px) * 3
                pixels[position] = red
                pixels[position + 1] = green
                pixels[position + 2] = blue

    return PreviewImage(
        width=final_w,
        height=final_h,
        rgb=bytes(pixels),
        origin_chunk_x=grid.min_chunk_x,
        origin_chunk_z=grid.min_chunk_z,
        chunk_width=chunk_w,
        chunk_height=chunk_h,
        pixels_per_chunk=final_w / chunk_w if chunk_w else 0.0,
    )


def chunk_span(grid: PreviewGrid | None) -> tuple[int, int, int, int]:
    """``(min_x, min_z, max_x, max_z)``；空网格/``None`` 返回全 0。"""
    if grid is None or not grid.chunks:
        return (0, 0, 0, 0)
    return (grid.min_chunk_x, grid.min_chunk_z, grid.max_chunk_x, grid.max_chunk_z)
