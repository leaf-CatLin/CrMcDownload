"""Minecraft Java 存档（Anvil）只读解析。

分层：``nbt``（NBT 二进制树）→ ``anvil``（区域文件扇区容器）→
``palette``（调色板 + 位打包）→ ``report``（语义汇总）。

在此之上还有两个**可选**的下游模块，它们都不碰磁盘：

* ``seed``：只要种子就能逐位复现的推算（史莱姆区块、文本种子）；
* ``preview``：把扫描顺带采到的高度图 / 群系渲成俯视位图。

这里只有读取，没有任何写回逻辑：启动器不在存档目录里做修改，
避免玩家在游戏运行时被工具写坏存档。
"""

from __future__ import annotations

from offcraft.saves.model import (
    Advancement,
    Container,
    DimensionInfo,
    ItemStack,
    LevelInfo,
    MapInfo,
    PlayerInfo,
    SaveReport,
    SaveScanOptions,
    SpawnPoint,
    TimelineEvent,
    Weather,
    WorldBorder,
    WorldClock,
)
from offcraft.saves.preview import (
    BIOME_COLORS,
    SEA_LEVEL,
    Marker,
    PreviewChunk,
    PreviewGrid,
    PreviewImage,
    biome_color,
    chunk_span,
    render_preview,
)
from offcraft.saves.report import scan_save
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

__all__ = [
    "Advancement",
    "BIOME_COLORS",
    "Container",
    "DimensionInfo",
    "ItemStack",
    "JavaRandom",
    "LevelInfo",
    "MapInfo",
    "Marker",
    "PlayerInfo",
    "PreviewChunk",
    "PreviewGrid",
    "PreviewImage",
    "SEA_LEVEL",
    "SaveReport",
    "SaveScanOptions",
    "SeedAnalysis",
    "SlimeGrid",
    "SpawnPoint",
    "TimelineEvent",
    "Weather",
    "WorldBorder",
    "WorldClock",
    "analyze_seed",
    "biome_color",
    "chunk_span",
    "nearest_slime_chunk",
    "nearby_slime_chunks",
    "parse_seed_text",
    "render_preview",
    "scan_save",
    "seed_from_text",
    "seed_hex",
    "slime_chunk",
    "slime_grid",
]
