from module.base.timer import Timer
from module.exception import GameStart, GameStuckError, GameTooManyClickError, RequestHumanTakeover
from module.handler.assets import *
from module.logger import logger
from module.ui.assets import *
from module.ui.ui import UI


class LoginHandler(UI):
    def _handle_app_login(self):
        """
        Pages:
            in: Any page
            out: page_main
        """
        logger.hr('App login')

        self._login_reward_confirm_timer = None
        confirm_timer = Timer(5, count=6).start()
        click_timer = Timer(0.3)
        orientation_timer = Timer(10)
        login_success = False

        while 1:
            # 检查设备方向
            if not login_success and orientation_timer.reached():
                self.device.get_orientation()
                orientation_timer.reset()

            try:
                self.device.screenshot()
            except GameStart:
                continue

            # 当 MAIN_CHECK 累计出现6次，并且保持在5秒以上
            if self.appear(MAIN_CHECK, offset=(30, 30)) and self.appear(MAIN_CHECK, threshold=20):
                if confirm_timer.reached():
                    logger.info('Login to main confirm')
                    break
            else:
                confirm_timer.reset()

            # TOUCH TO CONTINUE
            if self.appear(LOGIN_CHECK, offset=(30, 30)) or self.appear(LOGIN_CHECK_B, offset=(30, 30)):
                self.device.click(LOGIN_CHECK)
                if not login_success:
                    logger.info('Login success')
                    login_success = True

            # 关闭公告
            if click_timer.reached() and self.handle_announcement():
                click_timer.reset()
                continue

            # REWARD
            if click_timer.reached() and self.handle_reward(interval=2):
                click_timer.reset()
                continue

            # 服务器确认
            if click_timer.reached() and self.handle_server():
                click_timer.reset()
                continue

            # 下载更新
            if click_timer.reached() and self.handle_download():
                click_timer.reset()
                continue

            # 下载中
            if click_timer.reached() and self.handle_downloading():
                click_timer.reset()
                continue

            # 系统错误
            if click_timer.reached() and self.handle_system_error():
                click_timer.reset()
                continue

            # 维护中
            if click_timer.reached() and self.handle_system_maintenance():
                click_timer.reset()
                continue

            # 重新登录
            if click_timer.reached() and self.handle_login_lipass():
                click_timer.reset()
                continue

            # 礼包弹窗
            if click_timer.reached() and self.handle_paid_gift():
                click_timer.reset()
                continue

            # 阿尼斯5x5补给品
            if click_timer.reached() and self.handle_anis_supplies():
                click_timer.reset()
                continue

            # 屑芙蒂5x5补给品
            if click_timer.reached() and self.handle_shifty_supplies():
                click_timer.reset()
                continue

            # 露菲每日扭蛋
            if click_timer.reached() and self.handle_rupee_eggs():
                click_timer.reset()
                continue

            # 伏特骰子
            if click_timer.reached() and self.handle_volt_dice_just_reward():
                click_timer.reset()
                continue

            # 登录奖励
            if click_timer.reached() and self.handle_login_reward(in_login=True):
                click_timer.reset()
                continue

            # 活动剧情
            if click_timer.reached() and self.handle_event_popup():
                click_timer.reset()
                continue

            # 商品资讯读取失败等通用通知弹窗
            if click_timer.reached() and self.handle_unknown_popup():
                click_timer.reset()
                continue

    def handle_app_login(self) -> bool:
        """
        Returns:
            bool: 是否登录成功

        Raises:
            RequestHumanTakeover: 当登录失败次数大于3次时
        """
        for _ in range(3):
            self.device.stuck_record_clear()
            self.device.click_record_clear()
            try:
                self._handle_app_login()
                return True
            except (GameTooManyClickError, GameStuckError) as e:
                logger.warning(e)
                self.device.app_stop()
                self.device.app_start()
                continue

        logger.critical('Login failed more than 3')
        logger.critical('NIKKE server may be under maintenance, or you may lost network connection')
        raise RequestHumanTakeover

    def app_start(self):
        logger.hr('App start')
        self.device.app_start()
        self.handle_app_login()

    def app_stop(self):
        logger.hr('App stop')
        self.device.app_stop()

    def app_restart(self):
        logger.hr('App restart')
        self.device.app_stop()
        self.device.app_start()
        self.handle_app_login()
        self.config.task_delay(server_update=True)
