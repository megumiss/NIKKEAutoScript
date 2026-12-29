"""driver 后端在「实体主屏 + Parsec 虚拟屏」下的跨屏回归测试。

典型多屏拓扑：主屏 (0,0)-(1920,1080)，Parsec 竖屏 (1920,0)-(3000,1920)。
- 光标在虚拟屏内时相对报告移动正常；
- 相对报告不能把光标从主屏带进虚拟屏（停在主屏边缘）；
- 越出所有显示器的落点会被放回主屏右下角 (1919,1079)。
原实现在主屏角落空转 20 轮后返回 False，10 次后请求人工接管。
"""
import unittest
from unittest import mock

from module.device.win.virtual_mouse import driver_mouse
from module.device.win.virtual_mouse.driver_mouse import VirtualMouse

PRIMARY = (0, 0, 1920, 1080)
VDD = (1920, 0, 3000, 1920)


def _monitor_of(x, y):
    for index, (left, top, right, bottom) in enumerate((PRIMARY, VDD)):
        if left <= x < right and top <= y < bottom:
            return index + 1
    return None


def _clamp(rect, x, y):
    left, top, right, bottom = rect
    return min(max(x, left), right - 1), min(max(y, top), bottom - 1)


class FakeDriver:
    def __init__(self, start):
        self.pos = start

    @staticmethod
    def _displacement(request):
        return round(request * (1.2 if abs(request) <= 8 else 4.5))

    def send(self, buttons=0, dx=0, dy=0, wheel=0):
        x, y = self.pos
        nx, ny = x + self._displacement(dx), y + self._displacement(dy)
        source, landing = _monitor_of(x, y), _monitor_of(nx, ny)
        if landing is None:
            nx, ny = _clamp(PRIMARY, nx, ny)
        elif source == 1 and landing == 2:
            nx, ny = _clamp(PRIMARY, nx, ny)
        self.pos = (nx, ny)
        return True


class MonitorJumpTest(unittest.TestCase):
    def _run(self, start, target):
        driver = FakeDriver(start)
        mouse = VirtualMouse(driver=driver)

        def set_cursor(x, y):
            driver.pos = (int(x), int(y))
            return True

        with mock.patch.object(VirtualMouse, 'cursor', lambda self: driver.pos), \
                mock.patch.object(VirtualMouse, 'set_cursor', staticmethod(set_cursor)), \
                mock.patch.object(VirtualMouse, 'monitor_at', staticmethod(_monitor_of)), \
                mock.patch.object(driver_mouse.time, 'sleep', lambda _: None):
            ok = mouse.move_to(*target)
        return ok, driver.pos

    def test_reaches_vdd_target_from_primary(self):
        for start, target in [
            ((1919, 1079), (2212, 1401)),   # 首次 MAIN_GOTO_REWARD
            ((1919, 1079), (2142, 1539)),   # GOTO_BACK
            ((500, 500), (2552, 1422)),
            ((2618, 1188), (2142, 1539)),   # 虚拟屏内大步越界被放回主屏
        ]:
            with self.subTest(start=start, target=target):
                ok, (x, y) = self._run(start, target)
                self.assertTrue(ok)
                self.assertLessEqual(abs(x - target[0]), driver_mouse.MOVE_TOLERANCE)
                self.assertLessEqual(abs(y - target[1]), driver_mouse.MOVE_TOLERANCE)

    def test_no_jump_within_same_monitor(self):
        jumps = []
        driver = FakeDriver((2300, 900))
        mouse = VirtualMouse(driver=driver)
        with mock.patch.object(VirtualMouse, 'cursor', lambda self: driver.pos), \
                mock.patch.object(VirtualMouse, 'set_cursor', staticmethod(lambda x, y: jumps.append((x, y)))), \
                mock.patch.object(VirtualMouse, 'monitor_at', staticmethod(_monitor_of)), \
                mock.patch.object(driver_mouse.time, 'sleep', lambda _: None):
            self.assertTrue(mouse.move_to(2400, 1000))
        self.assertEqual(jumps, [])

    def test_jump_with_offset_then_converges_via_relative_reports(self):
        jumps = []
        driver = FakeDriver((1919, 1079))
        mouse = VirtualMouse(driver=driver)

        def set_cursor_with_dpi_offset(x, y):
            jumps.append((int(x), int(y)))
            # 模拟多屏 DPI 缩放下首次绝对定位落入目标屏但存在偏差，剩余误差由相对报告闭环收敛
            driver.pos = (int(x) - 40, int(y) + 30)
            return True

        with mock.patch.object(VirtualMouse, 'cursor', lambda self: driver.pos), \
                mock.patch.object(VirtualMouse, 'set_cursor', staticmethod(set_cursor_with_dpi_offset)), \
                mock.patch.object(VirtualMouse, 'monitor_at', staticmethod(_monitor_of)), \
                mock.patch.object(driver_mouse.time, 'sleep', lambda _: None):
            ok = mouse.move_to(2400, 1200)
        self.assertTrue(ok)
        self.assertEqual(len(jumps), 1)
        self.assertLessEqual(abs(driver.pos[0] - 2400), driver_mouse.MOVE_TOLERANCE)
        self.assertLessEqual(abs(driver.pos[1] - 1200), driver_mouse.MOVE_TOLERANCE)

    def test_monitor_at_unavailable_falls_back_to_relative(self):
        for fallback in (None, 0):
            with self.subTest(monitor_at=fallback):
                jumps = []
                driver = FakeDriver((2300, 900))
                mouse = VirtualMouse(driver=driver)
                with mock.patch.object(VirtualMouse, 'cursor', lambda self: driver.pos), \
                        mock.patch.object(VirtualMouse, 'set_cursor', staticmethod(lambda x, y: jumps.append((x, y)))), \
                        mock.patch.object(VirtualMouse, 'monitor_at', staticmethod(lambda x, y: fallback)), \
                        mock.patch.object(driver_mouse.time, 'sleep', lambda _: None):
                    self.assertTrue(mouse.move_to(2400, 1000))
                self.assertEqual(jumps, [])

    def test_set_cursor_failure_returns_false(self):
        driver = FakeDriver((1919, 1079))
        mouse = VirtualMouse(driver=driver)
        with mock.patch.object(VirtualMouse, 'cursor', lambda self: driver.pos), \
                mock.patch.object(VirtualMouse, 'set_cursor', staticmethod(lambda x, y: False)), \
                mock.patch.object(VirtualMouse, 'monitor_at', staticmethod(_monitor_of)), \
                mock.patch.object(driver_mouse.time, 'sleep', lambda _: None):
            self.assertFalse(mouse.move_to(2212, 1401))

    def test_trapped_cursor_respects_jump_limit_and_stalls_cleanly(self):
        jumps = []
        driver = FakeDriver((1919, 1079))
        mouse = VirtualMouse(driver=driver)

        def clipped_set_cursor(x, y):
            jumps.append((int(x), int(y)))
            return True

        with mock.patch.object(VirtualMouse, 'cursor', lambda self: driver.pos), \
                mock.patch.object(VirtualMouse, 'set_cursor', staticmethod(clipped_set_cursor)), \
                mock.patch.object(VirtualMouse, 'monitor_at', staticmethod(_monitor_of)), \
                mock.patch.object(driver_mouse.time, 'sleep', lambda _: None):
            self.assertFalse(mouse.move_to(2212, 1401))
        self.assertEqual(len(jumps), driver_mouse.MOVE_MONITOR_JUMP_LIMIT)


if __name__ == '__main__':
    unittest.main()
