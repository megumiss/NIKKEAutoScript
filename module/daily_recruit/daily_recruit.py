import os
import time
from datetime import datetime

from module.base.timer import Timer
from module.base.utils import point2str
from module.daily_recruit.assets import *
from module.logger import logger
from module.notify import handle_notify
from module.reward.assets import *
from module.ui.page import *
from module.ui.ui import UI


class EndEventFree(Exception):
    pass


class NotEnoughSocialPoint(Exception):
    pass


class NotEnoughOrdinaryTimes(Exception):
    pass


class DailyRecruit(UI):
    def save_drop_image(self, image, base_path):
        """
        保存抽卡截图到指定文件夹，并以日期+时间为文件名
        兼容 Linux/Windows
        Args:
            image: OpenCV 格式图片 (numpy.ndarray)
            base_path: 基础保存路径
        Returns:
            save_path: 保存的完整文件路径
        """
        if not base_path:
            return None

        # 拼接保存目录：base_path/config_name
        save_dir = os.path.join(base_path, self.config.config_name)
        os.makedirs(save_dir, exist_ok=True)

        # 生成日期+时间文件名，例如 2025-10-30_23-59-41.png
        datetime_str = datetime.now().strftime('%Y-%m-%d_%H-%M-%S')
        filename = f'{datetime_str}.png'
        save_path = os.path.join(save_dir, filename)

        # 保存图片
        from module.base.utils import save_image

        save_image(image, save_path)

        return save_path

    def notify_push(self, type, image=None):
        handle_notify(
            config=self.config,
            title_key='Recruit.title',
            content_key='Recruit.content',
            always=self.config.Notification_WinOnePush,
            image_path=image,
            recruit_type_key=type,
        )

    def get_notify_image_path(self, image, saved_path, recruit_type):
        """
        Fallback image path for notification:
        - use saved_path when screenshot path is configured
        - otherwise save to a temp path for notify only
        """
        if saved_path:
            return saved_path

        temp_dir = os.path.join('./tmp', self.config.config_name, 'notify')
        os.makedirs(temp_dir, exist_ok=True)
        temp_path = os.path.join(temp_dir, f'recruit_notify_{recruit_type}.png')

        from module.base.utils import save_image

        save_image(image, temp_path)
        logger.info(f'Recruit screenshot path is empty, use temporary notify image: {temp_path}')
        return temp_path

    def event_free_recruit(self, skip_first_screenshot=True):
        logger.hr('Event free recruit', 2)
        confirm_timer = Timer(5, count=3).start()
        click_timer = Timer(0.5)

        while 1:
            if skip_first_screenshot:
                skip_first_screenshot = False
            else:
                self.device.screenshot()

            # 跳到普通招募页面时结束抽卡
            if self.appear(ORDINARY_RECRUIT_CHECK, offset=(5, 5), threshold=0.85, static=False):
                logger.info('Event free recruit has done')
                raise EndEventFree

            # 免费抽卡
            if not self.appear(FREE_RECRUIT_CHECK, offset=(5, 5), static=False):
                # 向右点击
                logger.info('Click %s @ %s' % (point2str(690, 670), 'TO_RIGHT_RECRUIT'))
                self.device.click_xy(690, 670)
                click_timer.reset()
                time.sleep(1)
                continue
            else:
                break

        recruit_end = False
        while 1:
            if skip_first_screenshot:
                skip_first_screenshot = False
            else:
                self.device.screenshot()

            # 抽卡
            if (
                not recruit_end
                and click_timer.reached()
                and self.appear(FREE_RECRUIT_CHECK, offset=(10, 10), static=False)
            ):
                logger.info('Click %s @ %s' % (point2str(130, 1050), 'FREE_RECRUIT'))
                self.device.click_xy(130, 1050)
                click_timer.reset()
                time.sleep(1)
                continue
            # 跳过
            if click_timer.reached() and self.appear_then_click(
                RECRUIT_SKIP, offset=(30, 30), interval=1, static=False
            ):
                confirm_timer.reset()
                click_timer.reset()
                continue
            # 确认
            if self.appear(RECRUIT_CONFIRM, offset=(30, 30), static=False):
                if self.appear(RECRUIT_NIKKE_SSR, threshold=20):
                    # 截图保存
                    saved_path = self.save_drop_image(self.device.image, self.config.DailyRecruit_ScreenshotPath)
                    if saved_path:
                        logger.info(f'Save recruit image to: {saved_path}')
                    # 推送通知
                    if self.config.DailyRecruit_SSRNotifyPush:
                        notify_image = self.get_notify_image_path(self.device.image, saved_path, 'EventFree')
                        self.notify_push('EventFree', image=notify_image)

                while 1:
                    self.device.screenshot()
                    if not self.appear(RECRUIT_CONFIRM, offset=(30, 30), static=False):
                        break
                    if self.appear_then_click(RECRUIT_CONFIRM, offset=(30, 30), interval=3, static=False):
                        continue

                confirm_timer.reset()
                click_timer.reset()
                recruit_end = True
                continue
            # 结束
            if (
                recruit_end
                and self.appear(SPECIAL_RECRUIT_CHECK, offset=(10, 10), static=False)
                and confirm_timer.reached()
            ):
                # 每抽成功返回后重置记录，避免正常招募累计触发防卡死保护。
                self.device.click_record_clear()
                self.event_free_recruit()

        logger.info('Event free recruit has done')
        return True

    def ordinary_150gem_recruit(self, skip_first_screenshot=True):
        logger.hr('Ordinary 150gems recruit', 2)
        click_timer = Timer(0.5)

        while 1:
            if skip_first_screenshot:
                skip_first_screenshot = False
            else:
                self.device.screenshot()

            # 普通招募页面，没有次数结束抽卡
            if self.appear(ORDINARY_RECRUIT_CHECK, offset=(30, 10), threshold=0.85):
                if self.appear(ORDINARY_RECRUIT_ONCE_DONE, offset=(30, 30)):
                    logger.info('Ordinary 150gems recruit has done')
                    raise NotEnoughOrdinaryTimes
                else:
                    break

            # 抽卡
            if not self.appear(ORDINARY_RECRUIT_CHECK, offset=(30, 10), threshold=0.85):
                # 向右点击
                logger.info('Click %s @ %s' % (point2str(690, 670), 'TO_RIGHT_RECRUIT'))
                self.device.click_xy(690, 670)
                click_timer.reset()
                time.sleep(1)
                continue

        recruit_end = False
        while 1:
            if skip_first_screenshot:
                skip_first_screenshot = False
            else:
                self.device.screenshot()

            # 抽卡
            if (
                not recruit_end
                and click_timer.reached()
                and self.appear_then_click(ORDINARY_RECRUIT_ONCE, offset=(50, 10), click_offset=(0, 30), interval=3)
            ):
                click_timer.reset()
                continue
            # 抽卡确认
            if (
                not recruit_end
                and click_timer.reached()
                and self.appear_then_click(ORDINARY_RECRUIT_ONCE_CONFIRM, offset=10, interval=1)
            ):
                click_timer.reset()
                continue
            # 跳过
            if click_timer.reached() and self.appear_then_click(RECRUIT_SKIP, offset=30, interval=1):
                click_timer.reset()
                continue
            # 确认
            if self.appear(RECRUIT_CONFIRM, offset=30, static=False):
                if self.appear(RECRUIT_NIKKE_SSR, threshold=20):
                    # 截图保存
                    saved_path = self.save_drop_image(self.device.image, self.config.DailyRecruit_ScreenshotPath)
                    if saved_path:
                        logger.info(f'Save recruit image to: {saved_path}')
                    # 推送通知
                    if self.config.DailyRecruit_SSRNotifyPush:
                        notify_image = self.get_notify_image_path(self.device.image, saved_path, '150Gem')
                        self.notify_push('150Gem', image=notify_image)

                while 1:
                    self.device.screenshot()
                    if not self.appear(RECRUIT_CONFIRM, offset=30, static=False):
                        break
                    if self.appear_then_click(RECRUIT_CONFIRM, offset=30, interval=3, static=False):
                        continue

                click_timer.reset()
                recruit_end = True
                continue
            # 结束
            if recruit_end:
                break

        logger.info('Ordinary 150gems recruit has done')
        return True

    def social_point_recruit(self, skip_first_screenshot=True):
        logger.hr('Social point recruit', 2)
        recruit_times = self.config.DailyRecruit_SocialPointRecruitCount
        recruit_count = 0

        while 1:
            if skip_first_screenshot:
                skip_first_screenshot = False
            else:
                self.device.screenshot()

            # 友情点抽卡
            if not self.appear(SOCIAL_RECRUIT_CHECK, offset=(5, 5), static=False):
                # 向左点击
                logger.info('Click %s @ %s' % (point2str(30, 670), 'TO_LEFT_RECRUIT'))
                self.device.click_xy(30, 670)
                time.sleep(1)
                continue
            else:
                break

        while recruit_count < recruit_times:
            self.device.screenshot()

            # 领取结果并稳定返回招募页后，才能判断是否有足够的友情点继续抽取。
            if self.appear(SOCIAL_POINT_NOT_ENOUGH, static=False):
                logger.warning('There are not enough social point')
                raise NotEnoughSocialPoint

            if self.appear_then_click(SOCIAL_RECRUIT, offset=(30, 30), interval=3):
                self.handle_social_recruit_result()
                self.device.click_record_clear()
                recruit_count += 1
                logger.info(f'Social point recruit count: {recruit_count}/{recruit_times}')

        logger.info('Social point recruit has done')
        return True

    def handle_social_recruit_result(self):
        while 1:
            self.device.screenshot()

            # 跳过
            if self.appear_then_click(RECRUIT_SKIP, offset=(30, 30), interval=1, static=False):
                continue
            # 确认
            if self.appear(RECRUIT_CONFIRM, offset=(30, 30), static=False):
                if self.appear(RECRUIT_NIKKE_SSR, threshold=20):
                    # 截图保存
                    saved_path = self.save_drop_image(self.device.image, self.config.DailyRecruit_ScreenshotPath)
                    if saved_path:
                        logger.info(f'Save recruit image to: {saved_path}')
                    # 推送通知
                    if self.config.DailyRecruit_SSRNotifyPush:
                        notify_image = self.get_notify_image_path(self.device.image, saved_path, 'SocialPoint')
                        self.notify_push('SocialPoint', image=notify_image)

                return_timer = Timer(1, count=2).start()
                while 1:
                    self.device.screenshot()
                    # 结果页也可能匹配到招募页图标，确认按钮仍在时不能计数。
                    if self.appear(RECRUIT_CONFIRM, offset=(30, 30), static=False):
                        return_timer.reset()
                        self.appear_then_click(RECRUIT_CONFIRM, offset=(30, 30), interval=3, static=False)
                        continue
                    # 顶部货币图标会随数量移动，使用位置固定的单抽按钮确认返回。
                    if self.appear(SOCIAL_RECRUIT, offset=(30, 30)):
                        if return_timer.reached():
                            return
                    else:
                        return_timer.reset()

    def run(self):
        self.ui_ensure(page_recruit)
        completed = False
        # 活动免费单抽
        if self.config.DailyRecruit_EventFreeRecruit:
            try:
                completed = bool(self.event_free_recruit()) or completed
            except EndEventFree:
                pass
        # 150钻单抽
        if self.config.DailyRecruit_Ordinary150GemRecruit:
            try:
                completed = bool(self.ordinary_150gem_recruit()) or completed
            except NotEnoughOrdinaryTimes:
                pass
        # 友情点单抽
        if self.config.DailyRecruit_SocialPointRecruit:
            try:
                completed = bool(self.social_point_recruit()) or completed
            except NotEnoughSocialPoint:
                pass
        if completed:
            self.config.task_result('success')
        else:
            self.config.task_result('skipped', 'no_available_recruit')
        self.config.task_delay(schedule=True)
