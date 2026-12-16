"""种子推算：只做「纯数学 + Java Random 语义」能**精确复现**的部分。

本模块是 :mod:`offcraft.saves` 里唯一不读任何存档文件的一层：只要种子和坐标
就能给出逐位可验证的结论，所以它不依赖 ``nbt`` / ``anvil``，也不碰磁盘。

精确的部分（与 Java 版游戏逐位一致）：

* ``java.util.Random``（48 bit LCG，multiplier ``0x5DEECE66D``、addend ``0xB``）
  的 ``next`` / ``nextInt`` / ``nextLong`` / ``nextDouble`` / ``nextFloat``；
* 史莱姆区块判定 ``Random(seed + 各项 ^ 987234911L).nextInt(10) == 0``；
* 文本种子（``String.hashCode()`` 语义）与种子的十六进制展示。

不做的部分（需要完整世界生成噪声实现，本层**不做近似**）：
要塞 / 村庄 / 神殿 / 生物群系 / 地形。它们取决于 1.18+ 的多层噪声和版本差异，
"差不多"的结果只会误导玩家，所以宁可不给，在 :class:`SeedAnalysis.notes`
里明确说明。

坑（都在 :func:`slime_chunk` 里显式处理）：

* 四个乘法项在 Java 里先按 **int32 运算并回绕**，再提升为 long；
* ``cz * cz * 4392871L`` 的常量带 ``L``：``cz*cz`` 仍是 int32 回绕，之后才是
  64 位乘法（这一项和另外三项的溢出行为不同，坐标超过 ±46340 才会体现）；
* 异或 ``^ 987234911L`` 的优先级**低于**加法：整个 long 和先算完再异或；
* 求和本身也是 64 位回绕（``seed`` 是 long，加法溢出必须截断）。

以上语义全部用机器上的 ``javac``（OpenJDK 21）对拍验证过，向量见
``tests/test_save_seed.py``。
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    "JavaRandom",
    "SeedAnalysis",
    "SlimeGrid",
    "analyze_seed",
    "nearest_slime_chunk",
    "nearby_slime_chunks",
    "parse_seed_text",
    "seed_from_text",
    "seed_hex",
    "slime_chunk",
    "slime_grid",
]

#: ``java.util.Random`` 的 LCG 参数
_MULTIPLIER = 0x5DEECE66D
_ADDEND = 0xB
_MASK48 = (1 << 48) - 1

_INT32_MASK = 0xFFFFFFFF
_INT64_MASK = 0xFFFFFFFFFFFFFFFF
_INT32_SIGN = 1 << 31
_INT32_MODULUS = 1 << 32
_INT32_MAX = _INT32_SIGN - 1

#: 史莱姆判定式里的四个系数（源码里 ``4392871L`` 带 L，见模块 docstring）
_SLIME_X_SQUARED = 4987142
_SLIME_X = 5947611
_SLIME_Z_SQUARED = 4392871
_SLIME_Z = 389711
#: 判定式最后异或的常量
_SLIME_SALT = 987234911


def _to_int32(value: int) -> int:
    """按 Java ``int`` 回绕到 ``[-2**31, 2**31)``。"""
    value &= _INT32_MASK
    return value - _INT32_MODULUS if value >= _INT32_SIGN else value


def _to_int64(value: int) -> int:
    """按 Java ``long`` 回绕到 ``[-2**63, 2**63)``。"""
    value &= _INT64_MASK
    return value - (1 << 64) if value >= (1 << 63) else value


class JavaRandom:
    """``java.util.Random`` 的逐位复刻（只实现种子推算需要的方法）。

    Python 的 ``random`` 是 MT19937，和 Java 的 LCG 完全无关，因此这里必须
    自己实现一份：``setSeed`` 会先和 multiplier 异或再截 48 位，这是最容易
    抄错的一步。
    """

    __slots__ = ("_state",)

    def __init__(self, seed: int = 0) -> None:
        self._state = 0
        self.set_seed(seed)

    def set_seed(self, seed: int) -> None:
        """等价于 Java 的 ``new Random(seed)`` / ``setSeed``。"""
        self._state = (_to_int64(seed) ^ _MULTIPLIER) & _MASK48

    def next(self, bits: int) -> int:
        """返回 ``bits`` 个**无符号**高位（Java 里返回值是 int，可能为负）。"""
        bits = int(bits)
        if not 1 <= bits <= 32:
            raise ValueError("bits 必须在 1..32 之间")
        self._state = (self._state * _MULTIPLIER + _ADDEND) & _MASK48
        return self._state >> (48 - bits)

    def next_int(self, bound: int | None = None) -> int:
        """``nextInt()`` / ``nextInt(bound)``，含 Java 的拒绝采样与 2 的幂快路径。"""
        if bound is None:
            return _to_int32(self.next(32))
        bound = int(bound)
        if not 0 < bound <= _INT32_MAX:
            raise ValueError("bound 必须满足 0 < bound <= 2**31 - 1")
        if bound & (bound - 1) == 0:
            # bound 是 2 的幂：直接取高位，不发生拒绝
            return (bound * self.next(31)) >> 31
        while True:
            bits = self.next(31)
            value = bits % bound
            # Java: while (bits - val + (bound - 1) < 0) —— int32 溢出即重采样
            if _to_int32(bits - value + (bound - 1)) >= 0:
                return value

    def next_long(self) -> int:
        """``nextLong()``：两个 32 位值拼装，注意高位是有符号 int。"""
        high = _to_int32(self.next(32))
        low = _to_int32(self.next(32))
        return _to_int64((high << 32) + low)

    def next_double(self) -> float:
        """``nextDouble()``：26 + 27 位拼成 ``[0, 1)``。"""
        return ((self.next(26) << 27) + self.next(27)) * (1.0 / (1 << 53))

    def next_float(self) -> float:
        """``nextFloat()``：24 位定点（Java 里是 float32，Python 里按 double 返回）。"""
        return self.next(24) / float(1 << 24)

    def next_boolean(self) -> bool:
        """``nextBoolean()``：取 1 bit。"""
        return self.next(1) != 0


def slime_chunk(seed: int, chunk_x: int, chunk_z: int) -> bool:
    """判定 ``(chunk_x, chunk_z)`` 是不是史莱姆区块（**精确**，非概率）。

    与 1.13+ 的 Java 版实现逐位一致：四个乘法项各自按 int32 回绕、求和按
    long 回绕、最后异或 ``987234911L`` 再交给 ``java.util.Random``。
    """
    cx = _to_int32(chunk_x)
    cz = _to_int32(chunk_z)
    combined = (
        _to_int32(cx * cx * _SLIME_X_SQUARED)
        + _to_int32(cx * _SLIME_X)
        # 源码是 cz*cz*4392871L：cz*cz 先 int32 回绕，之后才是 64 位乘
        + _to_int32(cz * cz) * _SLIME_Z_SQUARED
        + _to_int32(cz * _SLIME_Z)
    )
    mixed = _to_int64(_to_int64(seed) + combined) ^ _SLIME_SALT
    return JavaRandom(mixed).next_int(10) == 0


def _ring_offsets(radius: int) -> tuple[tuple[int, int], ...]:
    """切比雪夫半径 ``radius`` 的整圈偏移（含四条边，不重复）。

    ``radius == 0`` 时就是原点。排序无所谓——:func:`nearest_slime_chunk`
    用 ``(距离², x, z)`` 自己挑最优，不依赖遍历顺序。
    """
    if radius <= 0:
        return ((0, 0),)
    points: list[tuple[int, int]] = []
    for dx in range(-radius, radius + 1):
        points.append((dx, -radius))
        points.append((dx, radius))
    for dz in range(-radius + 1, radius):
        points.append((-radius, dz))
        points.append((radius, dz))
    return tuple(points)


def nearest_slime_chunk(
    seed: int,
    *,
    center_x: int = 0,
    center_z: int = 0,
    max_radius: int = 512,
) -> tuple[int, int] | None:
    """从 ``(center_x, center_z)`` 逐环向外找最近的史莱姆区块。

    排序键与 :func:`nearby_slime_chunks` 完全一致（``欧氏距离²`` → ``x`` →
    ``z``），所以两者不会因为并列距离而给出不同答案。第 ``r`` 环上任意点的
    距离² 至少是 ``r²``，因此一旦 ``(r+1)² > 当前最优距离²`` 就没有更近
    （或同距但排序更靠前）的点了，可以直接收工——不需要扫完整个方阵。

    注意收工条件必须是**严格小于**：同距的候选可能落在下一环上（例如
    ``(4,3)`` 与 ``(3,4)`` 距离相同但后者按 ``x`` 更靠前）。
    """
    max_radius = max(0, int(max_radius))
    center_x = int(center_x)
    center_z = int(center_z)
    best: tuple[int, int, int] | None = None
    for radius in range(max_radius + 1):
        for dx, dz in _ring_offsets(radius):
            chunk_x = center_x + dx
            chunk_z = center_z + dz
            if not slime_chunk(seed, chunk_x, chunk_z):
                continue
            key = (dx * dx + dz * dz, chunk_x, chunk_z)
            if best is None or key < best:
                best = key
        if best is not None and (radius + 1) ** 2 > best[0]:
            break
    return None if best is None else (best[1], best[2])


def nearby_slime_chunks(
    seed: int,
    *,
    center_x: int = 0,
    center_z: int = 0,
    radius: int = 64,
    limit: int = 4096,
) -> list[tuple[int, int]]:
    """半径 ``radius`` **区块**（欧氏，圆）内的史莱姆区块列表。

    按到 ``(center_x, center_z)`` 的距离升序（同距离时按 ``(x, z)`` 升序），
    最多返回 ``limit`` 个。
    """
    radius = max(0, int(radius))
    limit = max(0, int(limit))
    if limit == 0:
        return []
    center_x = int(center_x)
    center_z = int(center_z)
    limit_squared = radius * radius
    found: list[tuple[int, int, int]] = []
    for dx in range(-radius, radius + 1):
        for dz in range(-radius, radius + 1):
            dist_squared = dx * dx + dz * dz
            if dist_squared > limit_squared:
                continue
            chunk_x = center_x + dx
            chunk_z = center_z + dz
            if slime_chunk(seed, chunk_x, chunk_z):
                found.append((dist_squared, chunk_x, chunk_z))
    found.sort()
    return [(chunk_x, chunk_z) for _, chunk_x, chunk_z in found[:limit]]


@dataclass(frozen=True)
class SlimeGrid:
    """一块矩形区块区域的史莱姆分布（UI 在预览图上叠格子用）。

    ``cells`` 里是命中史莱姆的区块坐标（构造时会归一成 ``frozenset``，
    所以 :meth:`contains` 是 O(1)）；``min_x`` / ``min_z`` / ``max_x`` /
    ``max_z`` 是**请求的区域边界**（含端点），即使区域内一个都没有也保持
    原样，方便 UI 对齐网格。
    """

    cells: frozenset[tuple[int, int]] | tuple[tuple[int, int], ...]
    min_x: int
    min_z: int
    max_x: int
    max_z: int

    def __post_init__(self) -> None:
        if not isinstance(self.cells, frozenset):
            object.__setattr__(self, "cells", frozenset(self.cells))

    def contains(self, chunk_x: int, chunk_z: int) -> bool:
        """该区块是否在这块区域里命中史莱姆。"""
        return (int(chunk_x), int(chunk_z)) in self.cells

    def count(self) -> int:
        """区域内的史莱姆区块个数。"""
        return len(self.cells)


def slime_grid(
    seed: int,
    *,
    min_chunk_x: int,
    min_chunk_z: int,
    max_chunk_x: int,
    max_chunk_z: int,
    limit: int = 100000,
) -> SlimeGrid:
    """扫一块矩形区块区域，返回 :class:`SlimeGrid`。

    参数顺序写反了也能用（内部会归一 ``min`` / ``max``）；``limit`` 是命中
    上限，达到就停（防止 UI 传入超大区域时长时间阻塞）。
    """
    low_x, high_x = sorted((int(min_chunk_x), int(max_chunk_x)))
    low_z, high_z = sorted((int(min_chunk_z), int(max_chunk_z)))
    budget = max(0, int(limit))
    cells: set[tuple[int, int]] = set()
    for chunk_x in range(low_x, high_x + 1):
        for chunk_z in range(low_z, high_z + 1):
            if not slime_chunk(seed, chunk_x, chunk_z):
                continue
            cells.add((chunk_x, chunk_z))
            if len(cells) >= budget:
                return SlimeGrid(
                    cells=frozenset(cells),
                    min_x=low_x,
                    min_z=low_z,
                    max_x=high_x,
                    max_z=high_z,
                )
    return SlimeGrid(
        cells=frozenset(cells),
        min_x=low_x,
        min_z=low_z,
        max_x=high_x,
        max_z=high_z,
    )


@dataclass
class SeedAnalysis:
    """种子推算结果（给 ``report`` / 存档页直接展示）。"""

    seed: int | None
    supported: bool
    data_version: int | None
    slime_chunks: list[tuple[int, int]]
    nearest: tuple[int, int] | None
    notes: list[str]

    def slime(self, chunk_x: int, chunk_z: int) -> bool:
        """该区块是否史莱姆区块（没有种子时一律 ``False``）。"""
        if not self.supported or self.seed is None:
            return False
        return slime_chunk(self.seed, chunk_x, chunk_z)


def analyze_seed(
    seed: int | None,
    *,
    center_x: int = 0,
    center_z: int = 0,
    radius: int = 48,
    data_version: int | None = None,
    max_radius: int = 512,
) -> SeedAnalysis:
    """汇总一次种子推算：附近史莱姆区块 + 最近的一个 + 中文说明。

    ``seed`` 为 ``None`` 时返回 ``supported=False`` 的结果（不抛异常），
    ``notes`` 里说明缺种子以及哪些结构本层不做。
    """
    resolved = None if seed is None else _to_int64(int(seed))
    notes: list[str] = []
    if resolved is None:
        notes.append("存档里没有可用的世界种子，无法推算任何结构。")
        notes.append("史莱姆区块：需要种子，未推算。")
        notes.append("要塞 / 村庄 / 神殿 / 生物群系：本层不做，需要完整的世界生成噪声实现。")
        return SeedAnalysis(
            seed=None,
            supported=False,
            data_version=data_version,
            slime_chunks=[],
            nearest=None,
            notes=notes,
        )

    chunks = nearby_slime_chunks(
        resolved, center_x=center_x, center_z=center_z, radius=radius
    )
    nearest = nearest_slime_chunk(
        resolved, center_x=center_x, center_z=center_z, max_radius=max_radius
    )
    notes.append(
        f"史莱姆区块：精确推算（与 Java java.util.Random 逐位一致），"
        f"{int(radius)} 区块半径内共 {len(chunks)} 个。"
    )
    if nearest is None:
        notes.append(f"{int(max_radius)} 区块内没有找到史莱姆区块。")
    else:
        notes.append(f"最近的史莱姆区块：区块 {nearest[0]}, {nearest[1]}。")
    notes.append(
        "要塞 / 村庄 / 神殿 / 生物群系：需要完整的世界生成噪声实现（且各版本不同），"
        "本层不做近似，请用种子在游戏内或外部工具查询。"
    )
    if data_version is None:
        notes.append("未知 DataVersion：史莱姆判定与版本无关，仍然精确。")
    else:
        notes.append(
            f"DataVersion = {int(data_version)}：只影响存档解析，不影响史莱姆判定。"
        )
    return SeedAnalysis(
        seed=resolved,
        supported=True,
        data_version=data_version,
        slime_chunks=chunks,
        nearest=nearest,
        notes=notes,
    )


def seed_hex(seed: int) -> str:
    """种子的十六进制展示：``"0x"`` + 16 位小写十六进制（64 位补码）。"""
    return f"0x{_to_int64(seed) & _INT64_MASK:016x}"


def seed_from_text(text: str) -> int | None:
    """文本种子 → long，语义与 Java ``String.hashCode()`` 完全一致。

    * ``h = h * 31 + 每个 UTF-16 码元``，乘法按 **int32 回绕**（Java ``int``）；
    * 结果就是 Java 里 ``(long) text.hashCode()``（``int`` 有符号提升）；
    * 非 BMP 字符（emoji 等）在 Java 里是**两个代理码元**，这里同样拆开算；
    * 空串的 hashCode 是 ``0``；``text`` 为 ``None``（非字符串）时返回 ``None``。
    """
    if text is None:
        return None
    if not isinstance(text, str):
        return None
    value = 0
    for char in text:
        code_point = ord(char)
        if code_point <= 0xFFFF:
            value = _to_int32(value * 31 + code_point)
            continue
        # 非 BMP：Java 的 String 用 UTF-16，逐代理对参与运算
        offset = code_point - 0x10000
        value = _to_int32(value * 31 + (0xD800 + (offset >> 10)))
        value = _to_int32(value * 31 + (0xDC00 + (offset & 0x3FF)))
    return value


def parse_seed_text(text: str | None) -> int | None:
    """把用户输入的种子文本转成长整数（UI 输入框用）。

    先按十进制整数解析，失败则退化成 :func:`seed_from_text` 的字符串种子；
    空白输入返回 ``None``。数值超出 long 范围时按 64 位回绕（与 Java 一致）。
    """
    if text is None:
        return None
    stripped = str(text).strip()
    if not stripped:
        return None
    try:
        return _to_int64(int(stripped, 10))
    except ValueError:
        return seed_from_text(stripped)
