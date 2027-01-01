import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta
from functools import cached_property

import inflection

from module.base.decorator import del_cached_property
from module.config.config import NikkeConfig, TaskEnd
from module.config.utils import deep_get, deep_set
from module.exception import (
    AccountError,
    CaptchaRequired,
    GameNotRunningError,
    GamePageUnknownError,
    GameServerUnderMaintenance,
    GameStart,
    GameStuckError,
    GameSystemError,
    GameTaskRestart,
    GameTooManyClickError,
    RequestHumanTakeover,
    ScreenResolutionNotEnough,
    ScreenshotError,
)
from module.logger import logger
from module.notify import handle_notify

sys.stdout.reconfigure(encoding='utf-8')
sys.stderr.reconfigure(encoding='utf-8')


class NikkeAutoScript:
    stop_event: threading.Event = None

    def __init__(self, config_name='nkas'):
        logger.hr('Start', level=0)

        # 路径检查
        script_path = os.path.abspath(sys.argv[0])
        logger.info(f'[Script Path]: {script_path}')
        try:
            script_path.encode('ascii')
        except UnicodeEncodeError:
            logger.error('脚本路径包含非英文字符，请切换到英文路径下')
            logger.error('Script path contains non-ASCII characters. Please move the script to an English-only path.')
            sys.exit(1)

        self.config_name = config_name
        # Skip first restart
        self.is_first_task = True
        # Failure count of tasks
        # Key: str, task name, value: int, failure count
        self.failure_record = {}

        # Initialize global warehouse stats files (mapping + sample csv)
        from module.warehouse_stats.data import init_warehouse_stats_files
        init_warehouse_stats_files(config_name=self.config_name)

        # 匿名使用统计上报（每日一次，config/deploy.yaml 中 EnableStatistics 可关闭）
        from module.telemetry import report_statistics
        report_statistics(config_name=self.config_name)

    @cached_property
    def config(self):
        try:
            config = NikkeConfig(config_name=self.config_name)
            return config
        except RequestHumanTakeover as e:
            logger.critical(f'Request human takeover: {e}' if str(e) else 'Request human takeover')
            exit(1)
        except Exception as e:
            logger.exception(e)
            exit(1)

    @cached_property
    def device(self):
        try:
            if self.config.Client_Platform == 'win':
                from module.device.win.device import Device

                if self.config.task.command in ('AutoMainStory', 'AutoMainCollectible'):
                    from module.campaign.campaign import Campaign

                    device = Device(config=self.config, resolution=Campaign.RESOLUTION)
                else:
                    device = Device(config=self.config)
            if self.config.Client_Platform == 'adb':
                from module.device.adb.device import Device

                device = Device(config=self.config)

            return device
        except RequestHumanTakeover as e:
            self._post_action()
            logger.critical(f'Request human takeover: {e}' if str(e) else 'Request human takeover')
            if self.config.Notification_WhenDailyTaskCrashed:
                handle_notify(
                    config=self.config,
                    title_key='crashed',
                    content_key='RequestHumanTakeover',
                    always=self.config.Notification_WinOnePush,
                )
            exit(1)
        except AccountError:
            self._post_action()
            logger.critical('Game offline, please relogin or input account')
            if self.config.Notification_WhenDailyTaskCrashed:
                handle_notify(
                    config=self.config,
                    title_key='crashed',
                    content_key='AccountError',
                    always=self.config.Notification_WinOnePush,
                )
            exit(1)
        except ScreenResolutionNotEnough:
            self._post_action()
            logger.critical('Screen resolution not enough')
            if self.config.Notification_WhenDailyTaskCrashed:
                handle_notify(
                    config=self.config,
                    title_key='crashed',
                    content_key='ScreenResolutionNotEnough',
                    always=self.config.Notification_WinOnePush,
                )
            exit(1)
        except Exception as e:
            self._post_action()
            logger.exception(e)
            if self.config.Notification_WhenDailyTaskCrashed:
                handle_notify(
                    config=self.config,
                    title_key='crashed',
                    content_key='ExceptionOccurred',
                    always=self.config.Notification_WinOnePush,
                )
            exit(1)

    def is_independent_task(self, command: str) -> bool:
        """
        判断任务是否为独立任务（不依赖游戏运行）。

        独立任务全程不接触 device：win 平台创建 Device 会直接拉起游戏，
        adb 平台则会走 Restart 的登录流程，因此必须在调度各阶段跳过。

        Args:
            command (str): 任务名，驼峰（BlaDaily）或下划线（bla_daily）均可

        Returns:
            bool: True 表示不依赖游戏运行
        """
        return command in self.config.INDEPENDENT_TASKS or command in self.config.INDEPENDENT_TASKS_UNDER

    def run(self, command, skip_first_screenshot=False):
        try:
            if command in ('auto_main_story', 'auto_main_collectible'):
                self.config.init_task(inflection.camelize(command))
                if self.config.Client_Platform != 'win':
                    logger.error('自动主线任务目前仅支持 PC 客户端，请使用 PC 实例运行。')
                    raise RequestHumanTakeover
            for retry in range(4):
                try:
                    # 妮游社等独立任务不需要device
                    if not self.is_independent_task(command) and not skip_first_screenshot:
                        self.device.screenshot()
                    try:
                        self.__getattribute__(command)()
                    except GameStart:
                        self.start()
                    return True
                except GameSystemError as e:
                    logger.error(f'Task `{command}`: {e}')
                    if retry >= 3:
                        raise GameStuckError(f'Task `{command}` still has system errors after 3 retries') from e

                    from module.handler.info_handle import InfoHandler

                    self.save_error_log()
                    InfoHandler(self.config, device=self.device).ensure_system_error_closed()
                    logger.info(f'Restart task `{command}` after system error recovery ({retry + 1}/3)')
                except GameTaskRestart as e:
                    logger.warning(f'Task `{command}` cannot continue after stuck recovery: {e}')
                    if retry >= 1:
                        raise GameStuckError(f'Task `{command}` still cannot continue after 1 task restart') from e

                    self.device.stuck_record_clear()
                    self.device.click_record_clear()
                    logger.info(f'Restart current task `{command}` (1/1)')
        except TaskEnd:
            return True
        except GameNotRunningError as e:
            logger.warning(e)
            self.config.task_call('Restart')
            return False
        except (GameStuckError, GameTooManyClickError, ScreenshotError) as e:
            logger.error(e)
            self.save_error_log()
            logger.warning(f'Game stuck, {self.device.package} will be restarted in 10 seconds')
            logger.warning('If you are playing by hand, please stop NKAS')
            self.config.task_call('Restart')
            self.device.sleep(10)
            return False
        except GamePageUnknownError:
            logger.info('Game server may be under maintenance or network may be broken, check server status now')
            # self.device.app_stop()
            logger.critical('Game page unknown')
            image_path = self.save_error_log()
            if self.config.Notification_WhenDailyTaskCrashed:
                handle_notify(
                    config=self.config,
                    title_key='crashed',
                    content_key='GamePageUnknownError',
                    always=self.config.Notification_WinOnePush,
                    image_path=image_path,
                )
            self._post_action()
            exit(1)
        except GameServerUnderMaintenance as e:
            logger.error(e)
            self.device.app_stop()
            if self.config.Notification_WhenDailyTaskCrashed:
                handle_notify(
                    config=self.config,
                    title_key='crashed',
                    content_key='GameServerUnderMaintenance',
                    always=self.config.Notification_WinOnePush,
                )
            self._post_action()
            exit(1)
        except CaptchaRequired:
            logger.critical('Captcha required, please handle manually')
            if self.config.Notification_WhenDailyTaskCrashed:
                handle_notify(
                    config=self.config,
                    title_key='crashed',
                    content_key='CaptchaRequired',
                    always=self.config.Notification_WinOnePush,
                )
            self._post_action()
            exit(1)
        except RequestHumanTakeover as e:
            logger.critical(f'Request human takeover: {e}' if str(e) else 'Request human takeover')
            if self.config.Notification_WhenDailyTaskCrashed:
                handle_notify(
                    config=self.config,
                    title_key='crashed',
                    content_key='RequestHumanTakeover',
                    always=self.config.Notification_WinOnePush,
                )
            self._post_action()
            exit(1)
        except AccountError:
            logger.critical('Game offline, please relogin or input account')
            if self.config.Notification_WhenDailyTaskCrashed:
                handle_notify(
                    config=self.config,
                    title_key='crashed',
                    content_key='AccountError',
                    always=self.config.Notification_WinOnePush,
                )
            self._post_action()
            exit(1)
        except Exception as e:
            logger.exception(e)
            image_path = self.save_error_log()
            if self.config.Notification_WhenDailyTaskCrashed:
                handle_notify(
                    config=self.config,
                    title_key='crashed',
                    content_key='ExceptionOccurred',
                    always=self.config.Notification_WinOnePush,
                    image_path=image_path,
                )
            self._post_action()
            exit(1)

    def _post_action(self):
        """独立执行 PC 端退出清理，等待显示拓扑稳定后还原游戏窗口。"""
        if 'device' not in self.__dict__ or self.config.Client_Platform != 'win':
            return
        if self.driver_control_required() and not self.driver_control_owned():
            return

        vdd_stopping = False
        if self.config.PCClient_ScreenRotate:
            try:
                self.device.screen_rotate(self.config.PCClient_ScreenNumber)
            except Exception as e:
                logger.warning(f'Failed to restore screen orientation after task: {e}')
        if self.config.PCClient_DisableVoice:
            try:
                self.device.mute_window(False)
            except Exception as e:
                logger.warning(f'Failed to unmute game window after task: {e}')
        if self.config.Vdd_VddScreen and self.config.Vdd_VddAutoManage:
            try:
                from module.device.win.vdd import vdd_auto_stop

                vdd_stopping = True
                vdd_auto_stop(self.config)
            except Exception as e:
                logger.warning(f'Failed to disable VDD screen after task: {e}')
        if self.config.PCClient_AutoRestoreResolution:
            try:
                from module.device.win.window_restore import restore_window_state_after_display_cleanup

                restore_window_state_after_display_cleanup(
                    self.config, self.config_name, vdd_stopping=vdd_stopping, rotated=self.config.PCClient_ScreenRotate
                )
            except Exception as e:
                logger.warning(f'Failed to restore game window geometry after task: {e}')

    def save_error_log(self):
        """
        Save last 60 screenshots in ./log/error/<timestamp>
        Save logs to ./log/error/<timestamp>/log.txt
        """
        from module.base.utils import save_image
        from module.handler.sensitive_info import handle_sensitive_logs

        if not os.path.exists('./log/error'):
            os.mkdir('./log/error')
        folder = f'./log/error/{int(time.time() * 1000)}'
        logger.warning(f'Saving error: {folder}')
        os.mkdir(folder)
        last_image_path = None
        for data in self.device.screenshot_deque:
            image_time = datetime.strftime(data['time'], '%Y-%m-%d_%H-%M-%S-%f')
            # 遮挡个人消息
            # image = handle_sensitive_image(data['image'])
            image = data['image']
            filepath = f'{folder}/{image_time}.png'
            save_image(image, filepath)
            last_image_path = filepath
        with open(logger.log_file, 'r', encoding='utf-8') as f:
            lines = f.readlines()
            start = 0
            for index, line in enumerate(lines):
                line = line.strip(' \r\t\n')
                # 从最后一个任务截取
                if re.match('^═{15,}$', line):
                    start = index
            lines = lines[start - 2 :]
            # 替换真实路径
            lines = handle_sensitive_logs(lines)
        with open(f'{folder}/log.txt', 'w', encoding='utf-8') as f:
            f.writelines(lines)
        return last_image_path

    def restart(self):
        from module.handler.login import LoginHandler

        LoginHandler(self.config, device=self.device).app_restart()

    def start(self):
        from module.handler.login import LoginHandler

        LoginHandler(self.config, device=self.device).app_start()

    def goto_main(self):
        from module.handler.login import LoginHandler
        from module.ui.ui import UI

        if self.device.app_is_running():
            logger.info('App is already running, goto main page')
            UI(self.config, device=self.device).ui_goto_main()
        else:
            logger.info('App is not running, start app and goto main page')
            LoginHandler(self.config, device=self.device).app_start()
            UI(self.config, device=self.device).ui_goto_main()

    def reward(self):
        from module.reward.reward import Reward

        Reward(config=self.config, device=self.device).run()

    def daily_recruit(self):
        from module.daily_recruit.daily_recruit import DailyRecruit

        DailyRecruit(config=self.config, device=self.device).run()

    def destruction(self):
        from module.destruction.destruction import Destruction

        Destruction(config=self.config, device=self.device).run()

    def commission(self):
        from module.outpost.commission import Commission

        Commission(config=self.config, device=self.device).run()

    def synchro(self):
        from module.outpost.synchro import Synchro

        Synchro(config=self.config, device=self.device).run()

    def recycling(self):
        from module.outpost.recycling import Recycling

        Recycling(config=self.config, device=self.device).run()

    def outpost_story(self):
        from module.outpost.outpost_story import OutpostStory

        OutpostStory(config=self.config, device=self.device).run()

    def conversation(self):
        from module.conversation.conversation import Conversation

        Conversation(config=self.config, device=self.device).run()

    def episode_viewing(self):
        from module.episode_viewing.episode_viewing import EpisodeViewing

        EpisodeViewing(config=self.config, device=self.device).run()

    def rookie_arena(self):
        from module.rookie_arena.rookie_arena import RookieArena

        RookieArena(config=self.config, device=self.device).run()

    def special_arena(self):
        from module.special_arena.special_arena import SpecialArena

        SpecialArena(config=self.config, device=self.device).run()

    def special_arena_watch(self):
        from module.special_arena.special_arena_watch import SpecialArenaWatch

        SpecialArenaWatch(config=self.config, device=self.device).run()

    def champion_arena(self):
        from module.champion_arena.champion_arena import ChampionArena

        ChampionArena(config=self.config, device=self.device).run()

    def simulation_room(self):
        from module.simulation_room.simulation_room import SimulationRoom

        SimulationRoom(config=self.config, device=self.device).run()

    def overclock(self):
        from module.simulation_room.overclock import Overclock

        Overclock(config=self.config, device=self.device).run()

    def tribe_tower(self):
        from module.tribe_tower.tribe_tower import TribeTower

        TribeTower(config=self.config, device=self.device).run()

    def shop(self):
        from module.shop.shop import Shop

        Shop(config=self.config, device=self.device).run()

    def rubbish_shop(self):
        from module.shop.rubbish import RubbishShop

        RubbishShop(config=self.config, device=self.device).run()

    def daily(self):
        from module.daily.daily import Daily

        Daily(config=self.config, device=self.device).run()

    def mission_pass(self):
        from module.mission_pass.mission_pass import MissionPass

        MissionPass(config=self.config, device=self.device).run()

    def liberation(self):
        from module.liberation.liberation import Liberation

        Liberation(config=self.config, device=self.device).run()

    def step_up_gift(self):
        from module.gift.gift import StepUpGift

        StepUpGift(config=self.config, device=self.device).run()

    def daily_gift(self):
        from module.gift.gift import DailyGift

        DailyGift(config=self.config, device=self.device).run()

    def weekly_gift(self):
        from module.gift.gift import WeeklyGift

        WeeklyGift(config=self.config, device=self.device).run()

    def monthly_gift(self):
        from module.gift.gift import MonthlyGift

        MonthlyGift(config=self.config, device=self.device).run()

    def mailbox(self):
        from module.mailbox.mailbox import Mailbox

        Mailbox(config=self.config, device=self.device).run()

    def interception(self):
        from module.interception.interception import Interception

        Interception(config=self.config, device=self.device).run()

    def bla_daily(self):
        from module.blablalink.blablalink import Blablalink

        Blablalink(config=self.config).run('daily')

    def bla_cdk(self):
        from module.blablalink.blablalink import Blablalink

        Blablalink(config=self.config).run('cdk')

    def bla_cdk_manual(self):
        from module.blablalink.blablalink import Blablalink

        Blablalink(config=self.config).cdk_manual()

    def bla_exchange(self):
        from module.blablalink.blablalink import Blablalink

        Blablalink(config=self.config).run('exchange')

    def auto_main_story(self):
        """自动主线（剧情）任务入口。

        与收集品任务共用 Campaign，具体做什么由任务配置决定；延迟导入是为了不在调度器启动时
        就加载地图资源和 YOLO 相关依赖。
        """
        from module.campaign.campaign import Campaign

        Campaign(config=self.config, device=self.device).run(purpose='story')

    def auto_main_collectible(self):
        """自动主线（收集品）任务入口，与剧情任务共用同一套推图流程。"""
        from module.campaign.campaign import Campaign

        Campaign(config=self.config, device=self.device).run(purpose='collectible')

    def auto_tower(self):
        from module.daemon.auto_tower import AutoTower

        AutoTower(config=self.config, device=self.device).run()

    def highlights(self):
        from module.daemon.highlights import Highlights

        Highlights(config=self.config, device=self.device, task='Highlights').run()

    def interception_test(self):
        from module.daemon.interception_test import InterceptionTest

        InterceptionTest(config=self.config, device=self.device, task='InterceptionTest').run()

    def semi_combat(self):
        from module.daemon.semi_combat import SemiCombat

        SemiCombat(config=self.config, device=self.device, task='SemiCombat').run()

    def screen_rotate(self):
        from module.daemon.screen_rotate import ScreenRotate

        ScreenRotate(config=self.config).run()

    def update_hosts(self):
        from module.daemon.update_hosts import UpdateHosts

        UpdateHosts(config=self.config).run()

    def event(self):
        from module.event.event import Event

        Event(config=self.config, device=self.device).run()

    def event2(self):
        from module.event.event import Event

        Event(config=self.config, device=self.device).run()

    def coop(self):
        from module.coop.coop import Coop

        Coop(config=self.config, device=self.device).run()

    def solo_raid(self):
        from module.solo_raid.solo_raid import SoloRaid

        SoloRaid(config=self.config, device=self.device).run()

    def union_raid(self):
        from module.union_raid.union_raid import UnionRaid

        UnionRaid(config=self.config, device=self.device).run()

    def surface_daily(self):
        from module.surface.daily import SurfaceDaily

        SurfaceDaily(config=self.config, device=self.device).run()

    def notify(self):
        from module.notify.notify import Notify

        # 推送不依赖游戏运行，不传 device 以免拉起游戏
        Notify(config=self.config).run()

    def warehouse_stats(self):
        from module.warehouse_stats.warehouse_stats import WarehouseStats

        WarehouseStats(config=self.config, device=self.device).run()

    def wait_until(self, future):
        """
        Wait until a specific time.

        Args:
            future (datetime):

        Returns:
            bool: True if wait finished, False if config changed.
        """
        future = future + timedelta(seconds=1)
        # 收尾操作已经完成；进程常驻空闲期间不占用鼠标。
        self.driver_release()
        self.config.start_watching()
        while 1:
            if datetime.now() > future:
                return True
            if self.stop_event is not None:
                if self.stop_event.is_set():
                    logger.info('Update event detected')
                    logger.info(f'[{self.config_name}] exited. Reason: Update')
                    exit(0)

            time.sleep(5)

            if self.config.should_reload():
                return False

    def serial_report_due(self, due_at):
        """
        串行模式下向编排器上报最近一个待跑任务的时间。

        Args:
            due_at (datetime):
        """
        from module.config.serial_state import read_serial_config, report_due

        config = read_serial_config()
        if not config.enable or self.config_name not in config.group:
            return
        try:
            report_due(self.config_name, due_at)
        except Exception as e:
            logger.warning(f'Serial report_due failed: {e}')

    def serial_report_waiting(self):
        """
        串行模式下上报"排队等待中"状态：等令牌，或下一个任务未到执行时间。
        Web UI 据此显示"等待中"，而不是把空转的实例显示成"运行中"。
        """
        from module.config.serial_state import read_serial_config, report_waiting

        config = read_serial_config()
        if not config.enable or self.config_name not in config.group:
            return
        try:
            report_waiting(self.config_name)
        except Exception as e:
            logger.warning(f'Serial report_waiting failed: {e}')

    def serial_clear_waiting(self):
        """
        串行模式下清除"排队等待中"状态（开始执行任务时调用）。
        """
        from module.config.serial_state import clear_waiting

        try:
            clear_waiting(self.config_name)
        except Exception as e:
            logger.warning(f'Serial clear_waiting failed: {e}')

    def driver_control_required(self):
        if os.name != 'nt':
            return False
        # 配置重载不会重建已缓存的设备，旧的 driver 输入器仍必须受互斥保护。
        module = sys.modules.get('module.device.win.virtual_mouse.input')
        handler = getattr(self.__dict__.get('device'), 'input_handler', None)
        if module is not None and isinstance(handler, module.VirtualMouseInput):
            return True
        return (
            self.config.Client_Platform == 'win'
            and str(self.config.PCClientInfo_ControlScheme) == 'driver'
        )

    def driver_control_owned(self):
        module = sys.modules.get('module.device.win.virtual_mouse.input')
        return module is not None and module.scheme_mutex_owned()

    def driver_release(self):
        module = sys.modules.get('module.device.win.virtual_mouse.input')
        if module is not None:
            module.release_driver_control()

    def driver_wait_turn(self, task):
        """缓存设备同样需要重新认领。等待过则保留锁并重新取任务，避免执行过期任务。"""
        if self.is_independent_task(task) or not self.driver_control_required():
            return True
        from module.config.serial_state import is_my_turn, read_serial_config
        from module.device.win.virtual_mouse.input import claim_scheme_mutex

        waited = False
        while 1:
            if self.stop_event is not None and self.stop_event.is_set():
                logger.info(f'[{self.config_name}] exited. Reason: Update')
                exit(0)
            config = read_serial_config()
            if config.enable and self.config_name in config.group and not is_my_turn(self.config_name):
                self.driver_release()
                return False
            if waited and self.config.should_reload():
                return False
            owned = self.driver_control_owned()
            if claim_scheme_mutex():
                if not owned:
                    logger.info(f'Driver control: [{self.config_name}] acquired mouse control')
                return not waited
            if not waited:
                logger.info(f'Driver control: [{self.config_name}] waiting for mouse control')
                self.config.start_watching()
                waited = True
            if self.stop_event is not None:
                self.stop_event.wait(1)
            else:
                time.sleep(1)

    def serial_wait_turn(self, task):
        """
        串行模式闸门：等待编排器授予令牌，保证同一时刻只有一个实例操作设备。
        仅在串行开启、本实例在 SerialGroup 内、且任务需要操作设备时生效。

        Args:
            task (str): 即将执行的任务名

        Returns:
            bool: True 表示可以执行；False 表示等待过令牌（或串行配置有变），
                  需要重新加载配置并重新取任务，避免执行过期任务。
        """
        if self.is_independent_task(task):
            return True
        from module.config.serial_state import is_my_turn, read_serial_config

        config = read_serial_config()
        if not config.enable or self.config_name not in config.group:
            return True
        if is_my_turn(self.config_name):
            # 防残留：排队状态不应带到任务执行
            self.serial_clear_waiting()
            return True
        logger.info('Serial mode: waiting for turn')
        # 未持令牌时不应占用驱动通道互斥体（防残留，正常路径下是 no-op）
        self.driver_release()
        # 上报等待中状态，供 Web UI 展示（拿到令牌/串行关闭/配置变化都会清理）
        self.serial_report_waiting()
        self.config.start_watching()
        try:
            while 1:
                if self.stop_event is not None:
                    if self.stop_event.is_set():
                        logger.info('Update event detected')
                        logger.info(f'[{self.config_name}] exited. Reason: Update')
                        exit(0)

                time.sleep(5)

                config = read_serial_config()
                if not config.enable or self.config_name not in config.group:
                    logger.info('Serial mode disabled, continue')
                    return False
                if is_my_turn(self.config_name):
                    logger.info('Serial mode: got the turn')
                    return False
                if self.config.should_reload():
                    return False
        finally:
            self.serial_clear_waiting()

    def idle_cleanup(self, task, method):
        # 空闲期间配置重载会重新进入这里，但缓存设备已不再持锁，不能再次操作游戏。
        if self.driver_control_required() and not self.driver_control_owned():
            return
        from module.base.resource import release_resources

        if method == 'close_game':
            logger.info('Close game during wait')
            if 'device' in self.__dict__:
                self.device.app_stop()
                self.device.sleep(1)
                if self.config.Client_Platform == 'win':
                    self.device.app_stop('Launcher')
        elif method == 'goto_main':
            logger.info('Goto main page during wait')
            if 'device' in self.__dict__ and not self.is_independent_task(task):
                self.run('goto_main')
        elif method == 'run_script':
            logger.info('Run script during wait')
        else:
            if method != 'stay_there':
                logger.warning(f'Invalid Optimization_WhenTaskQueueEmpty: {method}, fallback to stay_there')
            logger.info('Stay there during wait')
        release_resources()
        self._post_action()
        # 窗口已还原或游戏已关闭时释放 device 缓存，下次定时唤醒会重新走 app_start 调整分辨率
        if self.config.Client_Platform == 'win' and (
            method == 'close_game' or self.config.PCClient_AutoRestoreResolution
        ):
            del_cached_property(self, 'device')
        if method == 'run_script':
            from module.device.win.script_runner import run_script

            run_script(self.config.Optimization_ScriptPath)

    def get_next_task(self):
        """
        Returns:
            str: Name of the next task.
        """
        while 1:
            task = self.config.get_next()
            self.config.task = task
            self.config.bind(task)

            from module.base.resource import release_resources

            if self.config.task.command != 'NKAS':
                release_resources(next_task=task.command)

            if task.next_run > datetime.now():
                self.serial_report_due(task.next_run)
                # 未到执行时间，进入排队等待：Web UI 显示"等待中"
                self.serial_report_waiting()
                logger.info(f'Wait until {task.next_run} for task `{task.command}`')
                self.is_first_task = False
                method = self.config.Optimization_WhenTaskQueueEmpty
                self.idle_cleanup(task.command, method)
                if not self.wait_until(task.next_run):
                    del_cached_property(self, 'config')
                    continue
                if method == 'close_game' and task.command != 'Restart' and not self.is_independent_task(task.command):
                    self.config.task_call('Restart')
                    del_cached_property(self, 'config')
                    continue
            # 任务已到期，上报"现在有事可做"，供编排器授予令牌
            self.serial_report_due(datetime.now())
            # 即将执行，退出排队等待状态
            self.serial_clear_waiting()
            break

        return task.command

    def loop(self):
        logger.set_file_logger(self.config_name)
        logger.info(f'Start scheduler loop: {self.config_name}')
        try:
            self._loop()
        finally:
            self.driver_release()

    def run_once(self, command, skip_first_screenshot=False):
        """执行单次任务，在释放设备控制权前还原已接管的 PC 游戏窗口。"""
        try:
            while 1:
                self.serial_report_due(datetime.now())
                if not self.serial_wait_turn(command) or not self.driver_wait_turn(command):
                    del_cached_property(self, 'config')
                    continue
                result = self.run(command, skip_first_screenshot=skip_first_screenshot)
                if (
                    'device' in self.__dict__ and self.config.Client_Platform == 'win'
                    and self.config.PCClient_AutoRestoreResolution
                ):
                    self._post_action()
                return result
        finally:
            self.driver_release()

    def _loop(self):
        while 1:
            # Check update event from GUI
            if self.stop_event is not None:
                if self.stop_event.is_set():
                    logger.info('Update event detected')
                    logger.info(f'NKAS [{self.config_name}] exited.')
                    break
            # Check game server maintenance
            # self.checker.wait_until_available()
            # if self.checker.is_recovered():
            #     # There is an accidental bug hard to reproduce
            #     # Sometimes, config won't be updated due to blocking
            #     # even though it has been changed
            #     # So update it once recovered
            #     del_cached_property(self, 'config')
            #     logger.info('Server or network is recovered. Restart game client')
            #     self.config.task_call('Restart')
            # Get task
            task = self.get_next_task()
            # Skip first restart
            # 须在令牌等待与 device 初始化之前：win 平台创建 device 会拉起游戏，
            # 且被跳过的任务不应占用串行令牌
            if self.is_first_task and task == 'Restart':
                logger.info('Skip task `Restart` at scheduler start')
                self.config.task_delay(server_update=True)
                del_cached_property(self, 'config')
                continue
            # 串行模式：等待令牌，等待过则重新取任务
            if not self.serial_wait_turn(task):
                del_cached_property(self, 'config')
                continue
            if not self.driver_wait_turn(task):
                del_cached_property(self, 'config')
                continue
            # 妮游社等独立任务不需要device，不需要操作游戏
            if not self.is_independent_task(task):
                # Init device and change server
                _ = self.device
                self.device.config = self.config

                # Run
                logger.info(f'Scheduler: Start task `{task}`')
                self.device.stuck_record_clear()
                self.device.click_record_clear()

            logger.hr(task, level=0)
            success = self.run(inflection.underscore(task), skip_first_screenshot=(task == 'Restart'))
            logger.info(f'Scheduler: End task `{task}`')
            self.is_first_task = False

            # Check failures
            failed = deep_get(self.failure_record, keys=task, default=0)
            failed = 0 if success else failed + 1
            deep_set(self.failure_record, keys=task, value=failed)
            if failed >= 3:
                logger.critical(f'Task `{task}` failed 3 or more times.')
                logger.critical(
                    "Possible reason #1: You haven't used it correctly. Please read the help text of the options."
                )
                logger.critical(
                    'Possible reason #2: There is a problem with this task. '
                    'Please contact developers or try to fix it yourself.'
                )
                logger.critical('Request human takeover')
                if self.config.Notification_WhenDailyTaskCrashed:
                    handle_notify(
                        config=self.config,
                        title_key='crashed',
                        content_key=['RequestHumanTakeover', 'TaskFailedThreeTimes'],
                        always=self.config.Notification_WinOnePush,
                        task=task,
                    )
                self._post_action()
                exit(1)

            if success:
                del_cached_property(self, 'config')
                continue
            else:
                del_cached_property(self, 'config')
                continue


if __name__ == '__main__':
    nkas = NikkeAutoScript()
    nkas.loop()
