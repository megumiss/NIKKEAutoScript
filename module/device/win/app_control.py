import os
import re
import time

import psutil

from module.base.langs import Langs
from module.config.config import NikkeConfig
from module.config.language import set_language
from module.config.server import set_server
from module.device.win.game_control import WinClient, Window
from module.device.win.login import Login
from module.device.win.vdd import vdd_auto_start, vdd_auto_stop, vdd_find_screen_n
from module.device.win.window_restore import restore_window_state_after_display_cleanup, save_window_state
from module.device.win.world import set_game_world
from module.exception import AccountError, RequestHumanTakeover
from module.logger import logger

GAME_TITLE = {
    'intl': 'NIKKE',
    'hmt': '勝利女神：妮姬',
}
GAME_PROCESS = {
    'intl': 'nikke.exe',
    'hmt': 'nikke.exe',
}
LAUNCHER_TITLE = {
    'intl': 'NIKKE',
    'hmt': 'NIKKE',
}
LAUNCHER_PROCESS = {
    'intl': 'nikke_launcher.exe',
    'hmt': 'nikke_launcher_hmt.exe',
}


class AppControl(WinClient, Login):
    config: NikkeConfig
    target_resolution = (720, 1280)

    def __init__(self, config, resolution=(720, 1280)):
        """初始化 PC 客户端，并在启动失败时还原显示和窗口状态。

        config 支持配置对象或实例名，resolution 为目标客户区的像素宽高。
        """
        logger.hr('Device', level=1)
        self.target_resolution = resolution
        if isinstance(config, str):
            self.config = NikkeConfig(config, task=None)
        else:
            self.config = config
        super().__init__(config)

        # 启动器信息
        if not self.config.PCClientInfo_LauncherPath:
            logger.error('Launcher path must be specified')
            raise RequestHumanTakeover
        launcher_path = os.path.normpath(self.config.PCClientInfo_LauncherPath)

        self.check_path_format(launcher_path, 'Launcher')

        if self.config.PCClientInfo_AutoFillName:
            # 多开副本会重命名启动器，进程名必须与所选 exe 一致才能正确检查和关闭。
            launcher_process = os.path.basename(launcher_path)
            launcher_window_title = LAUNCHER_TITLE[self.config.PCClientInfo_Client]
            game_process = GAME_PROCESS[self.config.PCClientInfo_Client]
            game_window_title = GAME_TITLE[self.config.PCClientInfo_Client]
        else:
            # 使用配置中自定义值
            launcher_process = (
                self.config.PCClientInfo_LauncherProcessName or LAUNCHER_PROCESS[self.config.PCClientInfo_Client]
            )
            launcher_window_title = (
                self.config.PCClientInfo_LauncherTitleName or LAUNCHER_TITLE[self.config.PCClientInfo_Client]
            )
            game_process = self.config.PCClientInfo_GameProcessName or GAME_PROCESS[self.config.PCClientInfo_Client]
            game_window_title = self.config.PCClientInfo_GameTitleName or GAME_TITLE[self.config.PCClientInfo_Client]

        launcher_window_class = 'TWINCONTROL'
        game_window_class = 'UnityWndClass'

        # 创建 Window 对象
        self.launcher = Window(
            name='Launcher',
            title=launcher_window_title,
            class_name=launcher_window_class,
            process=launcher_process,
            path=launcher_path,
        )
        launcher_dir = os.path.dirname(launcher_path)
        game_path = os.path.normpath(
            self.config.PCClientInfo_GamePath or os.path.join(launcher_dir, '..', 'NIKKE', 'game', game_process)
        )

        self.check_path_format(game_path, 'Game')

        self.game = Window(
            name='Game',
            title=game_window_title,
            class_name=game_window_class,
            process=game_process,
            path=game_path,
        )

        # 回填配置
        self.config.PCClientInfo_LauncherProcessName = launcher_process
        self.config.PCClientInfo_LauncherTitleName = launcher_window_title
        self.config.PCClientInfo_GameProcessName = game_process
        self.config.PCClientInfo_GameTitleName = game_window_title
        self.config.PCClientInfo_GamePath = self.game.path

        self.interval_timer = {}

        # self.script_path = (
        #     os.path.normpath(script_path)
        #     if script_path and isinstance(script_path, (str, bytes, os.PathLike))
        #     else None
        # )

        # VDD 的多屏幕模式和屏幕序号只覆盖当前设备进程，不写回用户的手动屏幕配置。
        if self.config.Vdd_VddScreen:
            self.config.PCClient_Screens = True

        # VDD 虚拟屏：自动管理时启用并等待其出现
        # 开启 VddScreen 后不再使用手动选择的屏幕序号，改为运行时自动定位
        # （回填只作用于内存，不落盘）
        vdd_start_attempted = False
        vdd_auto_started = False
        rotation_attempted = False
        try:
            # 游戏若已在运行，在虚拟屏或旋转屏幕改变显示拓扑前先记录原始窗口矩形
            if self.config.PCClient_AutoRestoreResolution:
                self.current_window = self.game
                existing_hwnd = self.find_program_window()
                if existing_hwnd:
                    save_window_state(self.config.config_name, existing_hwnd)

            if self.config.Vdd_VddScreen:
                if self.config.Vdd_VddAutoManage:
                    vdd_start_attempted = True
                    screen_n = vdd_auto_start(self.config, self.target_resolution)
                    # From this point on, this device owns the auto-managed VDD
                    # lifecycle and must release it if initialization fails.
                    vdd_auto_started = True
                else:
                    # 用户自行常驻开着虚拟屏，只解析序号，不触发启停
                    screen_n = vdd_find_screen_n(self.config)
                if screen_n is not None:
                    self.config.PCClient_ScreenNumber = screen_n
                    logger.info(f'VDD screen index resolved at runtime: {screen_n}')
                else:
                    logger.error('Failed to locate an independent VDD screen; refusing to use the physical display')
                    raise RequestHumanTakeover

            # 手动旋转按任务方向设置，横屏任务也需要从之前的竖屏状态恢复
            if self.config.PCClient_ScreenRotate:
                orientation = 1 if self.target_resolution[0] < self.target_resolution[1] else 0
                rotation_attempted = True
                self.screen_rotate(self.config.PCClient_ScreenNumber, orientation)
                time.sleep(3)

            self.language = self.config.Client_Language
            Langs.use(self.language)

            # 启动流程
            self.app_start()
            logger.attr('Process', self.current_window.process)

            # Package
            self.package = self.config.PCClientInfo_Client
            set_server(self.package)
            logger.attr('Client', self.package)
            set_language(self.language)
            logger.attr('Language', self.language)
        except Exception:
            if rotation_attempted:
                try:
                    self.screen_rotate(self.config.PCClient_ScreenNumber, 0)
                except Exception as cleanup_error:
                    logger.warning(f'Failed to restore screen orientation after initialization: {cleanup_error}')
            if vdd_auto_started:
                try:
                    vdd_auto_stop(self.config)
                except Exception as cleanup_error:
                    logger.warning(
                        'Failed to clean up auto-managed VDD after device initialization failed: '
                        f'{cleanup_error}'
                    )
            if self.config.PCClient_AutoRestoreResolution:
                try:
                    restore_window_state_after_display_cleanup(
                        self.config, self.config.config_name,
                        vdd_stopping=vdd_start_attempted, rotated=rotation_attempted,
                    )
                except Exception as restore_error:
                    logger.warning(
                        'Failed to restore game window geometry after device initialization failed: '
                        f'{restore_error}'
                    )
            raise

    def check_path_format(self, path, name):
        #  英文路径
        if not re.match(r'^[A-Za-z0-9_:/\\.\- ()]+$', path):
            logger.error(
                f'Please install the game in an English path and enter the correct path, current path: [{path}]'
            )
            raise RequestHumanTakeover

        # .exe 结尾
        if not path.endswith('.exe'):
            logger.error(f'{name} path must end with .exe: [{path}]')
            raise RequestHumanTakeover

        # 存在
        if not os.path.isfile(path):
            logger.error(f'{name} file does not exist or is not a valid file: [{path}]')
            raise RequestHumanTakeover

    def app_is_running(self) -> bool:
        # 后台控制方案仍需精确校验窗口和进程路径，但不能调用 SetForegroundWindow。
        if self._background_control:
            return bool(self.find_program_window())
        return self.switch_to_program()

    def get_process_path(name):
        # 通过进程名获取运行路径
        for proc in psutil.process_iter(attrs=['pid', 'name']):
            if name in proc.info['name']:
                process = psutil.Process(proc.info['pid'])
                return process.exe()
        return None

    def app_start(self):
        """启动或接管 PC 游戏，并在调整窗口前记录初始几何信息。"""
        logger.info('Game starting')
        MAX_RETRY = 3
        width, height = self.target_resolution

        def wait_until(condition, timeout, period=1):
            """等待直到条件满足或超时"""
            end_time = time.time() + timeout
            while time.time() < end_time:
                if condition():
                    return True
                time.sleep(period)
            return False

        # 检查屏幕分辨率
        # if not self.config.PCClient_ScreenNumber:
        self.check_screen_resolution(self.config.PCClient_ScreenNumber, width, height)
        self.launcher_running = False
        self.current_window = self.game
        # 自动 HDR 会改变截图色彩，按配置统一在这里应用
        self.apply_auto_hdr_setting()
        for retry in range(MAX_RETRY):
            # 上一轮清理可能停留在启动器，不能把它当成已启动的游戏。
            self.current_window = self.game
            try:
                # 检查是否已进入游戏
                if self.switch_to_program():
                    logger.info('Game is already running, verifying resolution')
                    if self.config.PCClient_AutoRestoreResolution:
                        save_window_state(self.config.config_name, self.get_current_window_hwnd())
                    self.ensure_resolution(
                        self.config.PCClient_ScreenNumber, width, height, self.config.PCClient_GameWindowPosition
                    )
                    self.check_resolution(width, height)
                    if self.config.PCClient_DisableVoice:
                        self.mute_window(True)
                    break

                # 启动本体前按配置指定区服；港澳台客户端只有单区服，固定走自动
                if self.config.PCClientInfo_Client == 'intl' and self.config.PCClientInfo_GameWorld != 'auto':
                    set_game_world(self.config.PCClientInfo_GameWorld)

                # 启动启动器
                self.current_window = self.launcher
                if not self.switch_to_program() and not self.start_program():
                    logger.error('Launcher failed to start')
                    raise RequestHumanTakeover
                # 切换到启动器前台
                if not wait_until(lambda: self.switch_to_program(), 30):
                    logger.error('Timeout while switching to launcher')
                    raise RequestHumanTakeover
                # 设置启动器分辨率
                # self.ensure_resolution(PROGRAM_LAUNCHER, 900, 600)
                # self.check_resolution(PROGRAM_LAUNCHER, 900, 600)
                # time.sleep(5)

                # 登录
                self.login()
                # 切换到游戏前台
                if not wait_until(lambda: self.switch_to_program(), 60):
                    logger.error('Timeout while switching to game')
                    raise RequestHumanTakeover
                # 设置游戏分辨率
                if self.config.PCClient_AutoRestoreResolution:
                    save_window_state(self.config.config_name, self.get_current_window_hwnd())
                self.ensure_resolution(
                    self.config.PCClient_ScreenNumber, width, height, self.config.PCClient_GameWindowPosition
                )
                self.check_resolution(width, height)
                if self.config.PCClient_DisableVoice:
                    self.mute_window(True)

                break
            except AccountError:
                # 直接退出
                raise AccountError
            except Exception as e:
                logger.error(f'Startup error: {e}, retrying {retry + 1}/{MAX_RETRY}')
                self.current_window = self.game
                self.stop_program()
                # 启动器打开失败
                if not self.launcher_running:
                    self.current_window = self.launcher
                    self.stop_program()
                time.sleep(5)
                if retry == MAX_RETRY - 1:
                    raise

        logger.info('Game started')

        # if not wait_until(lambda: screen.get_current_screen(), 360):
        #     raise TimeoutError("获取当前界面超时")

    def app_stop(self, program='Game'):
        try:
            # 关闭游戏或者启动器
            if program == 'Launcher':
                self.current_window = self.launcher
            else:
                self.current_window = self.game

            logger.info(f'{program} stop: {self.current_window.path}')
            if self.stop_program():
                logger.info(f'{program} stop success')
            else:
                logger.warning(f'{program} path config error')
                raise RequestHumanTakeover
        except Exception as e:
            logger.exception(e)
            raise RequestHumanTakeover
