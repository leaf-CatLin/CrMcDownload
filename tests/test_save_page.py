"""存档详情页的离屏冒烟：合成存档 → 页面 → 断言关键内容渲染出来。

用 ``QT_QPA_PLATFORM=offscreen``，不需要真实显示器；也不需要游戏本体
（存档由 ``tests/save_fixture.py`` 现造）。
"""

import os
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication, QLabel  # noqa: E402
from PyQt6.QtGui import QImage  # noqa: E402

from offcraft.ui.save_page import SavePage, render_map_image  # noqa: E402
from tests.save_fixture import build_save  # noqa: E402

_APP = QApplication.instance() or QApplication([])


class _StubWindow:
    """MainWindow 的最小替身：``post`` 把回调排队，由测试主循环抽取执行。

    真实 ``MainWindow.post`` 是把回调塞进 ``queue.Queue``，由 UI 线程的
    定时器 drain；这里必须照做——如果直接同步执行，回调就会在扫描线程里
    构造控件，Qt 会报 "Cannot set parent, new parent is in a different thread"。
    """

    def __init__(self) -> None:
        self.notices: list[tuple[str, str]] = []
        self.statuses: list[str] = []
        self.queue: list = []

    def post(self, callback) -> None:
        self.queue.append(callback)

    def drain(self) -> None:
        while self.queue:
            self.queue.pop(0)()

    def notice(self, text: str, level: str = "INFO") -> None:
        self.notices.append((level, text))

    def status(self, text: str) -> None:
        self.statuses.append(text)


class _TempCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()


class RenderMapTests(_TempCase):
    def test_map_image_is_painted(self) -> None:
        save = build_save(self.tmp / "world")
        from offcraft.saves.nbt import load_dat

        payload = load_dat(save.paths["map"])["data"]
        from offcraft.saves.model import MapInfo

        info = MapInfo(
            map_id=0,
            width=payload["width"],
            height=payload["height"],
            colors=payload["colors"],
        )
        image = render_map_image(info)
        self.assertEqual(image.width(), 128)
        self.assertEqual(image.height(), 128)
        # 上半草地、下半水：两个像素颜色必须不同，而且不能全透明
        top = image.pixelColor(10, 10)
        bottom = image.pixelColor(10, 120)
        self.assertNotEqual(top.name(), bottom.name())
        self.assertGreater(top.alpha(), 0)


class SavePageTests(_TempCase):
    def setUp(self) -> None:
        super().setUp()
        self.fixture = build_save(self.tmp / "存档测试世界")
        self.window = _StubWindow()

    def _page(self) -> SavePage:
        page = SavePage(self.window, self.fixture.root, autoscan=False)
        page.start_scan()
        self._wait(page)
        return page

    def _wait(self, page: SavePage, timeout: float = 20.0) -> None:
        """等扫描线程结束，并在**主线程**里执行排队的 UI 回调。"""
        end = time.time() + timeout
        while time.time() < end:
            _APP.processEvents()
            self.window.drain()
            if not page._scanning and not self.window.queue:
                break
            time.sleep(0.02)
        _APP.processEvents()
        self.window.drain()

    def test_page_renders_report(self) -> None:
        page = self._page()
        try:
            self.assertIsNotNone(page.report)
            assert page.report is not None
            self.assertEqual(page.report.level.level_name, "存档测试世界")
            texts = {label.text() for label in page.findChildren(QLabel)}
            # 概览 / 关键字段必须出现在界面上
            self.assertIn("概览", texts)
            self.assertIn("已加载区块", texts)
            self.assertIn("历史日志", texts)
            self.assertIn(str(self.fixture.seed), texts)  # 种子可复制
            self.assertIn("床", texts)  # 兴趣点
            self.assertIn("箱子", texts)  # 容器
            self.assertGreater(len(page.report.containers), 0)
        finally:
            page.shutdown()
            page.deleteLater()
            _APP.processEvents()

    def test_page_survives_missing_level_dat(self) -> None:
        empty = self.tmp / "空目录"
        empty.mkdir()
        page = SavePage(self.window, empty, autoscan=False)
        page.start_scan()
        self._wait(page)
        try:
            # 不能崩，而且要把"读不出"这件事说清楚
            self.assertIsNotNone(page.report)
            self.assertTrue(page.report.warnings)
        finally:
            page.shutdown()
            page.deleteLater()
            _APP.processEvents()

    def test_page_renders_preview_card(self) -> None:
        """世界预览卡：扫描要顺带采到高度图，并真的画出一张位图。"""
        page = self._page()
        try:
            assert page.report is not None
            # 预览数据来自区块 Heightmaps，扫描预算内必须采到
            self.assertTrue(page.report.preview_chunks)
            from offcraft.saves.preview import PreviewGrid, render_preview

            grid = PreviewGrid.build(page.report.preview_chunks)
            self.assertGreaterEqual(grid.chunk_count, 1)
            # 合成存档的地表是平的（fixture 里 GROUND_Y），但必须有真实高度
            low, high = grid.height_range()
            self.assertGreater(high, 0)
            image = render_preview(grid, size=320)
            self.assertIsNotNone(image)
            assert image is not None
            self.assertEqual(len(image.rgb), image.width * image.height * 3)

            texts = {label.text() for label in page.findChildren(QLabel)}
            self.assertIn("世界预览", texts)
            # 图片控件必须真的拿到了 pixmap（不是占位文字）
            from offcraft.ui.save_page import _PreviewView

            views = page.findChildren(_PreviewView)
            self.assertEqual(len(views), 1)
            self.assertFalse(views[0].picture.pixmap().isNull())
        finally:
            page.shutdown()
            page.deleteLater()
            _APP.processEvents()

    def test_page_renders_seed_card(self) -> None:
        """种子推算卡：种子本体 + 十六进制 + 史莱姆结论都要出现。"""
        page = self._page()
        try:
            assert page.report is not None
            analysis = page.report.seed_analysis
            self.assertIsNotNone(analysis)
            assert analysis is not None
            self.assertTrue(analysis.supported)
            self.assertEqual(analysis.seed, self.fixture.seed)

            from offcraft.saves.seed import seed_hex

            texts = {label.text() for label in page.findChildren(QLabel)}
            self.assertIn("种子推算", texts)
            self.assertIn(str(self.fixture.seed), texts)
            # 十六进制形态也要能复制（负数会是 16 位补码）
            self.assertIn(seed_hex(self.fixture.seed), texts)
            self.assertTrue(analysis.notes)
        finally:
            page.shutdown()
            page.deleteLater()
            _APP.processEvents()

    def test_preview_toggles_rerender(self) -> None:
        """两个开关都要能重渲，且不抛异常（离屏环境下尤其容易踩 QPixmap）。"""
        page = self._page()
        try:
            from offcraft.ui.save_page import _PreviewView

            view = page.findChildren(_PreviewView)[0]
            relief_pixmap = view.picture.pixmap().cacheKey()
            view.relief_check.setChecked(False)
            _APP.processEvents()
            self.assertIsNotNone(view.image)
            # 关掉明暗后必须重新生成 pixmap（不是复用旧的那张）
            self.assertNotEqual(relief_pixmap, view.picture.pixmap().cacheKey())
            view.relief_check.setChecked(True)
            _APP.processEvents()
            self.assertIsNotNone(view.image)
        finally:
            page.shutdown()
            page.deleteLater()
            _APP.processEvents()

    def test_relief_shading_needs_slopes(self) -> None:
        """明暗开关在**有起伏**的地形上才应该改变像素。

        合成存档的地表是平的（fixture 里全是 ``GROUND_Y``），斜率处处为 0，
        所以 ``relief=True`` 和 ``False`` 渲出来必然一模一样——拿它当断言会
        变成假通过。这里手工造一个台阶地形，确保明暗真的起作用。
        """
        from offcraft.saves.preview import PreviewChunk, PreviewGrid, render_preview

        chunks = []
        for chunk_z in range(4):
            for chunk_x in range(4):
                heights = tuple(
                    40 + 6 * ((chunk_x * 16 + x) // 8) + 3 * ((chunk_z * 16 + z) // 8)
                    for z in range(16)
                    for x in range(16)
                )
                chunks.append(
                    PreviewChunk(
                        chunk_x=chunk_x,
                        chunk_z=chunk_z,
                        heights=heights,
                        biome="minecraft:plains",
                    )
                )
        grid = PreviewGrid.build(chunks)
        flat = render_preview(grid, size=128, relief=False)
        relief = render_preview(grid, size=128, relief=True)
        assert flat is not None and relief is not None
        self.assertEqual((flat.width, flat.height), (relief.width, relief.height))
        self.assertNotEqual(flat.rgb, relief.rgb)
        # 而平地在两种模式下必须完全一致（说明明暗只由坡度决定）
        level = [
            PreviewChunk(
                chunk_x=cx, chunk_z=cz, heights=(64,) * 256, biome="minecraft:plains"
            )
            for cz in range(2)
            for cx in range(2)
        ]
        level_grid = PreviewGrid.build(level)
        self.assertEqual(
            render_preview(level_grid, size=64, relief=True).rgb,
            render_preview(level_grid, size=64, relief=False).rgb,
        )

    def test_page_survives_missing_seed(self) -> None:
        """没有种子的存档：种子卡走空态，不能整页报错。

        种子有三个可能的落脚点，必须都摘掉才是"真的读不到"：
        ``level.dat`` 的 ``WorldGenSettings.seed``（1.16+）、老版本的
        ``level.dat.RandomSeed``，以及新版拆分出来的
        ``data/minecraft/world_gen_settings.dat``（``report`` 会用它**覆盖**
        ``level.dat`` 里的值，只删 ``level.dat`` 那条是无效的）。
        """
        save = build_save(self.tmp / "无种子")
        from offcraft.saves.nbt import load_dat, save_dat

        tree = load_dat(save.level_dat)
        tree["Data"].pop("WorldGenSettings", None)
        tree["Data"].pop("RandomSeed", None)
        save_dat(save.level_dat, tree)
        split = save.root / "data" / "minecraft" / "world_gen_settings.dat"
        if split.is_file():
            # 注意这层包装：文件是 {"data": {...}, "DataVersion": n}，
            # ``_load_world_file`` 会把外层剥掉再返回里面的 payload。
            gen = load_dat(split)
            payload = gen.get("data") if isinstance(gen.get("data"), dict) else gen
            payload.pop("seed", None)
            save_dat(split, gen)

        page = SavePage(self.window, save.root, autoscan=False)
        page.start_scan()
        self._wait(page)
        try:
            assert page.report is not None
            self.assertIsNone(page.report.level.seed)
            analysis = page.report.seed_analysis
            self.assertIsNotNone(analysis)
            assert analysis is not None
            self.assertFalse(analysis.supported)
            self.assertIsNone(analysis.nearest)
            self.assertTrue(analysis.notes)
            # 预览仍然应该能画（它只依赖区块高度图，和种子无关）
            self.assertTrue(page.report.preview_chunks)
        finally:
            page.shutdown()
            page.deleteLater()
            _APP.processEvents()

    def test_shutdown_cancels_scan(self) -> None:
        page = SavePage(self.window, self.fixture.root, autoscan=False)
        page.shutdown()
        page.deleteLater()
        _APP.processEvents()
        # 取消后再扫描不应回写已销毁页面
        self.assertTrue(page._cancel.is_set())


class LauncherIntegrationTests(_TempCase):
    """启动页点存档 → 进详情页：确认真的接进了主窗口，而不是只有独立页面。"""

    def setUp(self) -> None:
        super().setUp()
        self.fixture = build_save(self.tmp / "存档测试世界")
        from offcraft.config import Config
        from offcraft.ui import app as app_module

        # 主窗口启动后会拉远端清单 / 探测下载源；测试里不需要联网，直接短路。
        self._saved = (
            app_module.MainWindow.refresh_remote,
            app_module.MainWindow._load_cached_manifest,
        )
        app_module.MainWindow.refresh_remote = lambda self, *a, **k: None
        app_module.MainWindow._load_cached_manifest = lambda self, *a, **k: False
        self.config = Config(game_dir=str(self.tmp))
        self.window = app_module.MainWindow(self.config, str(self.tmp / "data"))
        self.window.resize(1200, 800)

    def tearDown(self) -> None:
        from offcraft.ui import app as app_module

        app_module.MainWindow.refresh_remote, app_module.MainWindow._load_cached_manifest = self._saved
        self.window.close()
        self.window.deleteLater()
        _APP.processEvents()
        super().tearDown()

    def _drain(self, timeout: float = 6.0) -> None:
        end = time.time() + timeout
        while time.time() < end:
            _APP.processEvents()
            # 主窗口的事件队列（post 回调）由 _drain 定时器消费
            drain = getattr(self.window, "_drain", None)
            if callable(drain):
                try:
                    drain()
                except Exception:  # noqa: BLE001 - 空队列
                    pass
            time.sleep(0.02)

    def test_save_page_is_registered(self) -> None:
        from offcraft.ui.app import PAGE_TITLES

        # 存档详情是**子页面**（由 open_save_page 现场构建），不在一级页工厂里
        self.assertEqual(PAGE_TITLES["save"], "存档详情")
        self.assertNotIn("save", self.window._page_factories)

    def test_open_save_page_switches_page(self) -> None:
        self.window.open_save_page(self.fixture.root)
        self._drain()
        page = self.window.pages.get("save")
        self.assertIsNotNone(page)
        self.assertIs(self.window.stack.currentWidget(), page)
        # 子页面的返回目标是启动页
        self.assertEqual(self.window._sub_parent.get("save"), "home")
        # 页面里至少有一个 SavePage，且扫描出了世界名
        views = page.findChildren(SavePage)
        self.assertTrue(views)
        self._drain(10.0)
        assert views[0].report is not None
        self.assertEqual(views[0].report.level.level_name, "存档测试世界")

    def test_missing_save_dir_notice(self) -> None:
        self.window.open_save_page(self.tmp / "不存在")
        self.assertNotIn("save", self.window.pages)


if __name__ == "__main__":
    unittest.main()
