import atexit
import os
import re
import time
from collections import deque

import numpy as np

from module.base.button import Button
from module.base.timer import Timer
from module.base.utils import publish_preview_frame, save_debug_screenshot
from module.device.adb.app_control import AppControl
from module.device.adb.control import Control
from module.device.adb.env import IS_WINDOWS
from module.device.adb.screen_unlock import ScreenUnlock
from module.device.adb.screenshot import Screenshot
from module.exception import (
    EmulatorNotRunningError,
    GameNotRunningError,
    GameStuckError,
    GameTaskRestart,
    GameTooManyClickError,
    RequestHumanTakeover,
)
from module.logger import logger
from module.ocr.models import OCR_MODEL
from module.ocr.sidecar_launch import set_adb_target


class Device(Screenshot, Control, AppControl, ScreenUnlock):
    get_location = OCR_MODEL.get_location

    # 尝试检测的 Button 集合
    detect_record = set()
    # 点击过的 Button 队列
    click_record = deque(maxlen=15)
    # 操作计时器
    stuck_timer = Timer(360, count=60).start()
    stuck_timer_long = Timer(480, count=180).start()
    stuck_check_minute = 0
    stuck_recovery_active = False
    stuck_recovery_handled = False
    """ 
        如果 detect_record 含有在 stuck_long_wait_list 中的 Button，在 stuck_timer_long 到达上限前不会 raise exception
        detect_record 值为 str(Button)，在 Button 类中，重写为该 asset 的名称
    """
    stuck_long_wait_list = ['LOGIN_CHECK', 'PAUSE']

    def __init__(self, *args, **kwargs):
        self._virtual_display_id = None
        self._virtual_capture_port = None
        self._virtual_socket_name = None
        # The bridge reports the actual ImageReader geometry. Keep the
        # configured 720x1280 logical coordinates separate from raw frames so
        # landscape-native tablets can be normalized without touching ADB.
        self._virtual_display_width = 720
        self._virtual_display_height = 1280
        self._virtual_display_rotation = 0
        self._virtual_display_raw_width = 720
        self._virtual_display_raw_height = 1280
        for trial in range(4):
            try:
                super().__init__(*args, **kwargs)
                break
            except EmulatorNotRunningError:
                if self.config.PhysicalDevice_Enable:
                    logger.critical(
                        f'Failed to connect to physical device "{self.config.Emulator_Serial}", '
                        f'please check `adb connect` and wireless debugging on the device'
                    )
                    raise RequestHumanTakeover
                if trial >= 3:
                    logger.critical('Failed to start emulator after 3 trial')
                    raise RequestHumanTakeover
                # Try to start emulator
                if self.emulator_instance is not None:
                    self.emulator_start()
                else:
                    logger.critical(
                        f'No emulator with serial "{self.config.Emulator_Serial}" found, '
                        f'please set a correct serial'
                    )
                    raise RequestHumanTakeover

        # Auto-fill emulator info
        if IS_WINDOWS and not self.config.PhysicalDevice_Enable \
                and self.config.EmulatorInfo_Emulator == 'auto':
            _ = self.emulator_instance

        if self.config.PhysicalDevice_Enable:
            # OCR 侧车（部署设置 OcrSidecar）经同一台设备的 ADB 启动
            set_adb_target(self.adb_binary, self.serial)
            # 解锁需在改分辨率/建虚拟屏之前完成，锁屏界面只在原生主屏上
            self.screen_unlock()
            if self.config.PhysicalDevice_VirtualDisplay:
                self._virtual_display_start()
            else:
                from module.device.adb.virtual_display_session import prepare_primary_display
                prepare_primary_display({
                    'config_name': self.config.config_name,
                    'identity': self.config.PhysicalDevice_VirtualDisplayId,
                    'adb_binary': self.adb_binary, 'serial': self.serial, 'package': self.package,
                })
                if self.config.Emulator_ControlMethod == 'minitouch':
                    logger.warning('minitouch is unavailable on physical devices, '
                                   'please set Emulator.ControlMethod to uiautomator2 or ADB')
                self._physical_device_resolution_set()

    @staticmethod
    def _bridge_display_id(line):
        from module.device.adb.virtual_display import VirtualDisplayBridge
        return VirtualDisplayBridge._bridge_display_id(line)

    @staticmethod
    def _bridge_display_info(line):
        from module.device.adb.virtual_display import VirtualDisplayBridge
        return VirtualDisplayBridge._bridge_display_info(line)

    def _virtual_display_start(self):
        from module.device.adb.virtual_display_session import acquire_display
        self._virtual_display_target = {
            'config_name': self.config.config_name,
            'identity': self.config.PhysicalDevice_VirtualDisplayId,
            'adb_binary': self.adb_binary,
            'serial': self.serial,
            'package': self.package,
        }
        self._apply_virtual_display(acquire_display(self._virtual_display_target))
        self.focus_virtual_display()

    def recover_virtual_display_focus(self, reason='unknown', repin=True) -> bool:
        """恢复被主屏解锁或桌面操作夺走的虚拟屏焦点。

        仅在虚拟屏就绪后调用；若主屏已锁屏先解锁，再按需通过桥接 REPIN 任务并发送边缘轻触。
        调用链路绕过 click_record 与 stuck_record_clear，保留超时上限兜底。
        """
        if getattr(self, '_virtual_display_id', None) is None:
            return False
        logger.warning(f'Virtual display {self._virtual_display_id} focus recovery: {reason}')
        if (
            self.config.PhysicalDevice_Enable
            and self.config.PhysicalDevice_AutoUnlock
            and self._screen_is_locked()
        ):
            self.screen_unlock()
        if repin:
            try:
                self._virtual_display_command(
                    f'REPIN {self.package}\n'.encode('utf-8'), timeout=3
                )
            except RequestHumanTakeover:
                raise
            except Exception as e:
                logger.debug(f'Virtual display repin failed: {e}')
        return self.focus_virtual_display()

    def _apply_virtual_display(self, target):
        self._virtual_display_id = target['display_id']
        self._virtual_capture_port = target['port']
        self._virtual_socket_name = target['socket']
        self._virtual_display_generation = target['generation']
        self._virtual_display_raw_width = target['width']
        self._virtual_display_raw_height = target['height']
        self._virtual_display_rotation = target['rotation']
        self._virtual_display_checked = time.monotonic()

    def _check_virtual_display(self, force=False):
        from module.device.adb.virtual_display_session import resolve_display, check_worker_cancelled
        check_worker_cancelled()
        if not force and time.monotonic() - getattr(self, '_virtual_display_checked', 0) < 1:
            return
        try:
            target = resolve_display(self._virtual_display_target)
            if target['generation'] != self._virtual_display_generation:
                raise RequestHumanTakeover('Virtual display session changed; restart the task')
            self._apply_virtual_display(target)
        except (OSError, RuntimeError, RequestHumanTakeover):
            self._virtual_display_id = None
            raise RequestHumanTakeover('Virtual display target cannot be verified')

    @staticmethod
    def _wm_override_value(output: str, key: str):
        """wm size/density 输出中存在 Override 行时返回其值，否则 None。"""
        match = re.search(rf'Override {key}: (\S+)', output)
        return match.group(1) if match else None

    @staticmethod
    def _wm_current_value(output: str, key: str):
        # 当前值等于原生值时 wm 不输出 Override；存在 Override 时不能回退到 Physical。
        values = {}
        for line in output.splitlines():
            name, separator, value = line.partition(':')
            if separator:
                values[name.strip()] = value.strip()
        return values.get(f'Override {key}', values.get(f'Physical {key}'))

    def _physical_device_debug_state(self, stage: str):
        """分辨率/方向改动前后的设备显示状态快照，仅 debug 级输出，用于排查厂商 ROM 差异。"""
        try:
            lines = [
                self.adb_shell(['wm', 'size']).strip(),
                self.adb_shell(['wm', 'density']).strip(),
                f"accelerometer_rotation={self.adb_shell(['settings', 'get', 'system', 'accelerometer_rotation']).strip()}",
                f"user_rotation={self.adb_shell(['settings', 'get', 'system', 'user_rotation']).strip()}",
            ]
            # DisplayDeviceInfo 行同时含物理(init=)与当前(cur=)显示参数及实际旋转角
            for line in self.adb_shell(['dumpsys', 'window', 'displays']).splitlines():
                if 'init=' in line:
                    lines.append(line.strip())
                    break
            logger.debug(f'Physical device state ({stage}): ' + ' | '.join(lines))
        except Exception as e:
            logger.debug(f'Physical device state ({stage}) snapshot failed: {e}')

    def _physical_device_resolution_set(self):
        """
        真机模式：临时把设备分辨率改为模板基准 720x1280。
        AutoRestoreResolution 开启时进程正常退出自动恢复，被强杀时由 webui 侧 ProcessManager.stop 兜底
        （兜底路径拿不到 override 记录，仍是 reset，属异常路径可接受）；关闭时由用户在设置页手动还原。
        只改 wm size 不改 density 会导致 UI 按原 dp 尺寸渲染，画面等比放大（图标出屏），
        density 固定为 240，与模拟器的 720x1280@240dpi 一致。
        """
        logger.info(
            'Physical device: '
            f'{self.adb_getprop("ro.product.model")} '
            f'(Android {self.adb_getprop("ro.build.version.release")}, '
            f'SDK {self.adb_getprop("ro.build.version.sdk")})'
        )
        self._physical_device_debug_state('before set')
        size_out = self.adb_shell(['wm', 'size'])
        logger.info(f'Physical device display: {size_out}')
        density_out = self.adb_shell(['wm', 'density'])
        logger.info(f'Physical device density: {density_out}')
        # 记录用户已有的 override，退出时还原具体值；直接 reset 会丢掉用户自己的分辨率/DPI 覆盖
        self._physical_size_override = self._wm_override_value(size_out, 'size')
        self._physical_density_override = self._wm_override_value(density_out, 'density')
        self._physical_rotation_backup = {
            key: self.adb_shell(['settings', 'get', 'system', key]).strip()
            for key in ('accelerometer_rotation', 'user_rotation')
        }
        # 首次修改前完成备份并注册恢复，确保初始化失败退出时也能还原设备。
        if self.config.PhysicalDevice_AutoRestoreResolution:
            atexit.register(self._physical_device_resolution_reset)
        self.adb_shell(['wm', 'size', '720x1280'])
        self.adb_shell(['wm', 'density', '240'])
        # 锁定竖屏：关闭自动旋转并固定 user_rotation=0（自然方向，手机即竖屏），
        # 否则设备平放/旋转时画面会横过来，截图与坐标全部错位
        self.adb_shell(['settings', 'put', 'system', 'accelerometer_rotation', '0'])
        self.adb_shell(['settings', 'put', 'system', 'user_rotation', '0'])
        # wm size 立即写入但显示管线生效有延迟，等它真正切换完成，避免首帧截图拿到旧分辨率
        time.sleep(2)
        # 读回校验：设备拒绝 wm 命令时 adb_shell 不抛异常，静默继续只会让后续截图/坐标全错
        size_now = self.adb_shell(['wm', 'size'])
        density_now = self.adb_shell(['wm', 'density'])
        size_ok = self._wm_current_value(size_now, 'size') == '720x1280'
        density_ok = self._wm_current_value(density_now, 'density') == '240'
        if not size_ok or not density_ok:
            logger.critical(
                f'Failed to set physical device resolution to 720x1280@240: '
                f'size={size_now!r}, density={density_now!r}'
            )
            raise RequestHumanTakeover
        self._physical_device_debug_state('after set')

    def _physical_device_resolution_reset(self):
        logger.info('Restore physical device resolution')
        self._physical_device_debug_state('before reset')
        size = getattr(self, '_physical_size_override', None) or 'reset'
        density = getattr(self, '_physical_density_override', None) or 'reset'
        rotation = getattr(self, '_physical_rotation_backup', None) or {}
        try:
            self.adb_shell(['wm', 'size', size])
            self.adb_shell(['wm', 'density', density])
            for key, value in rotation.items():
                # settings get 在未设置过时返回 null，跳过以免写入字面量
                if value and value != 'null':
                    self.adb_shell(['settings', 'put', 'system', key, value])
            self._physical_device_debug_state('after reset')
        except Exception as e:
            logger.warning(f'Failed to restore resolution, run `adb shell wm size reset` manually: {e}')

        # TODO
        # self.screenshot_interval_set()

    def screenshot(self):
        """
            截图

            Returns:
                np.ndarray:
        """
        while 1:
            super().screenshot()
            source = {
                'serial': self.serial,
                'display_id': self._virtual_display_id or 0,
            }
            if self._virtual_display_id is not None and self._virtual_capture_port is not None:
                # Lets the Web UI sample the bridge directly while this process is busy (e.g. long OCR).
                source['virtual_display'] = {
                    'port': self._virtual_capture_port,
                    'rotation': self._virtual_display_rotation,
                    'width': self._virtual_display_width,
                    'height': self._virtual_display_height,
                }
            if getattr(self.config, 'Optimization_SaveDebugScreenshot', False):
                save_debug_screenshot(self.image, self.config.config_name)
            publish_preview_frame(self.image, source=source)
            if not self.stuck_record_check():
                return self.image

    def handle_control_check(self, button: Button):
        """
        记录点击并检查重复点击；普通点击清空卡死记录，恢复过程中的点击保留卡死计时。

        Args:
            button: Button
        """
        if not self.stuck_recovery_active:
            self.stuck_record_clear()
        self.click_record_add(button)
        self.click_record_check()

    def click_record_check(self):
        """
            检查点击过的Buttons

            Raises:
                GameTooManyClickError:
        """
        count = {}
        for key in self.click_record:
            """
                当click_record为 ['button','button'] 时
                
                round 1:
                    count['button'] = count.get('button', default=0) + 1
                                        ↓
                    count['button'] = count.get('button', default=0) => 0 + 1
                    
                round 2:                ↓
                    count['button'] = count.get('button', default=0) => 1 + 1
                    
                count[key] = count.get(key, default=0) + 1 添加参数名 'default' 会 raise TypeError: dict.get() takes no keyword arguments
            """
            count[key] = count.get(key, 0) + 1
        count = sorted(count.items(), key=lambda item: item[1], reverse=True)
        if count[0][1] >= 12:
            logger.warning(f'Too many click for a button: {count[0][0]}')
            logger.warning(f'History click: {[str(prev) for prev in self.click_record]}')
            self.click_record_clear()
            raise GameTooManyClickError(f'Too many click for a button: {count[0][0]}')
        if len(count) >= 2 and count[0][1] >= 6 and count[1][1] >= 6:
            logger.warning(f'Too many click between 2 buttons: {count[0][0]}, {count[1][0]}')
            logger.warning(f'History click: {[str(prev) for prev in self.click_record]}')
            self.click_record_clear()
            raise GameTooManyClickError(f'Too many click between 2 buttons: {count[0][0]}, {count[1][0]}')

    def click_record_add(self, button: Button):
        """
            记录点击过的button

            Args:
                button: Button
                str(button): 值默认为asset名称
        """
        self.click_record.append(str(button))

    def click_record_clear(self):
        """
            清空点击过的button
        """
        self.click_record.clear()

    def _is_virtual_display_frame_unhealthy(self) -> str:
        """检查虚拟屏当前截图是否处于黑帧或长时间完全冻结状态。

        仅在每分钟卡死检查点调用；直接读取实例 ``__dict__`` 中已缓存的 ``screenshot_deque``
        以避免未初始化时触发 ``cached_property``。黑帧阈值为 ``max <= 20``，冻帧通过当前帧
        与历史最早帧按 ``[::16, ::16]`` 降采样精确比对判定。

        Returns:
            str: 异常原因（``'black frame'`` 或 ``'frozen frame'``），正常或信息不足时返回空字符串。
        """
        image = getattr(self, 'image', None)
        if image is None or getattr(image, 'size', 0) == 0:
            return ''
        if int(image.max()) <= 20:
            return 'black frame'
        history = self.__dict__.get('screenshot_deque')
        if history and len(history) >= 2 and isinstance(history[0], dict):
            oldest = history[0].get('image')
            if oldest is not None and getattr(oldest, 'size', 0) > 0:
                cur_sample = image[::16, ::16]
                old_sample = oldest[::16, ::16]
                if cur_sample.shape == old_sample.shape and np.array_equal(cur_sample, old_sample):
                    return 'frozen frame'
        return ''

    def stuck_record_check(self):
        """
            当操作计时器: stuck_timer，stuck_timer_long 到达限制时间时 raise exception

            如果 detect_record 含有在 stuck_long_wait_list 中的 Button，在 stuck_timer_long 到达上限前不会 raise exception
            detect_record 值为 str(Button)，在 Button 类中，默认重写为该 asset 的名称

            Returns:
                bool: 已处理当前画面时返回 True，调用方应重新截图。

            Raises:
                GameStuckError:
        """
        if self.stuck_recovery_active:
            return False

        from module.handler.info_handle import InfoHandler

        prev_minute = self.stuck_check_minute
        if InfoHandler.handle_stuck(self):
            return True

        if self._virtual_display_id is not None and self.stuck_check_minute > prev_minute:
            unhealthy = self._is_virtual_display_frame_unhealthy()
            if unhealthy:
                self.stuck_recovery_active = True
                try:
                    if self.recover_virtual_display_focus(
                        reason=f'{unhealthy} at stuck minute {self.stuck_check_minute}',
                        repin=True,
                    ):
                        return True
                finally:
                    self.stuck_recovery_active = False

        reached = self.stuck_timer.reached()
        reached_long = self.stuck_timer_long.reached()

        if not reached:
            return False
        if not reached_long:
            for button in self.stuck_long_wait_list:
                if button in self.detect_record:
                    return False

        logger.warning('Wait too long')
        logger.warning(f'Waiting for {self.detect_record}')
        recovery_handled = self.stuck_recovery_handled
        self.stuck_record_clear()

        if not self.app_is_running():
            raise GameNotRunningError('Game died')
        if recovery_handled:
            raise GameTaskRestart('Task made no progress after stuck recovery')
        raise GameStuckError('Wait too long')

    def stuck_record_clear(self):
        """
            清空尝试匹配过的按钮，重置操作计时器
        """
        self.detect_record = set()
        self.stuck_timer.reset()
        self.stuck_timer_long.reset()
        self.stuck_check_minute = 0
        self.stuck_recovery_handled = False

    def disable_stuck_detection(self):
        """
            Alas: Disable stuck detection and its handler. Usually uses in semi auto and debugging.
            禁用检查点击，操作计时器，这样在卡住时不会有任何响应
        """
        logger.info('Disable stuck detection')

        def empty_function(*arg, **kwargs):
            return False

        self.click_record_check = empty_function
        self.stuck_record_check = empty_function

    def stuck_record_add(self, button: Button):
        """
            记录尝试匹配(未匹配)的button，click_record_add 为点击过(匹配到)的button

            Args:
                button: Button
        """
        self.detect_record.add(str(button))

    def app_start(self):
        """
            启动NIKKE
        """
        # 调度等待期间真机可能已自动锁屏
        self.screen_unlock()
        super().app_start()
        self.stuck_record_clear()
        self.click_record_clear()

    def app_stop(self):
        """
            停止NIKKE
        """
        super().app_stop()
        self.stuck_record_clear()
        self.click_record_clear()
