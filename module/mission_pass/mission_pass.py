import copy

import cv2

from module.base.button import shift_button
from module.base.langs import Langs
from module.base.utils import crop
from module.handler.assets import REWARD
from module.logger import logger
from module.mission_pass.assets import *
from module.ui.assets import MAIN_CHECK, MAIN_GOTO_FRIEND
from module.ui.page import page_main
from module.ui.ui import UI

# “购买PASS / 购买完毕”文字 OCR 区域 (x1, y1, x2, y2)，上下外扩兼容按钮位置差异，左边界避开购物车主体图标
PASS_BUY_BUTTON_OCR_AREA = (495, 270, 680, 395)

# “普通奖励”标题 OCR 区域 (x1, y1, x2, y2)，右边界须小于 x=465 避开“高级奖励”以免 threshold=1 匹配失败
PASS_REWARD_TAB_OCR_AREA = (100, 410, 285, 515)

# 任务页签红点搜索偏移 (左, 上, 右, 下)，相对模板 area 四边外扩 20~70px 作为余量
MISSION_RED_POINT_OFFSET = (-35, -60, 20, 70)

# 奖励页签红点搜索偏移 (左, 上, 右, 下)，相对模板 area 外扩并限定左半屏避免与任务红点混淆
REWARD_RED_POINT_OFFSET = (-35, -60, 25, 70)


class MissionPass(UI):
    def receive(self, skip_first_screenshot=True):
        logger.hr('Receive pass', 2)

        while 1:
            if skip_first_screenshot:
                skip_first_screenshot = False
            else:
                self.device.screenshot()

            # 任务标签页有红点，先打开打开任务页面
            if (
                self.appear(MISSION_RED_POINT, offset=MISSION_RED_POINT_OFFSET)
                # 当前在奖励标签页
                and self.appear_text(Langs.PASS_REWARD_TAB, threshold=1, area=PASS_REWARD_TAB_OCR_AREA)
            ):
                # 点击相对于红点的偏移位置
                self.appear_then_click(
                    MISSION_RED_POINT, offset=MISSION_RED_POINT_OFFSET, click_offset=(-150, 20), interval=1
                )
                continue

            # 任务标签页没有红点，奖励标签页有红点，返回奖励页面
            if (
                not self.appear(MISSION_RED_POINT, offset=MISSION_RED_POINT_OFFSET)
                and self.appear(REWARD_RED_POINT, offset=REWARD_RED_POINT_OFFSET)
                # 当前在任务标签页
                and not self.appear_text(Langs.PASS_REWARD_TAB, threshold=1, area=PASS_REWARD_TAB_OCR_AREA)
            ):
                # 点击相对于红点的偏移位置
                self.appear_then_click(
                    REWARD_RED_POINT, offset=REWARD_RED_POINT_OFFSET, click_offset=(-150, 20), interval=1
                )
                continue

            # 任务全部领取
            if self.appear(MISSION_RED_POINT, offset=MISSION_RED_POINT_OFFSET) and self.appear_text(
                Langs.PASS_MISSION_TAB, threshold=1
            ):
                if self.appear_text_then_click(Langs.CLAIM_ALL, threshold=0.7, interval=1):
                    self.device.sleep(1)
                logger.info('Reward pass mission')
                continue

            # 升级
            if self.appear_then_click(RANK_UP_CHECK, offset=30, click_offset=(0, 200), interval=1):
                continue

            # 奖励全部领取
            if (
                not self.appear(MISSION_RED_POINT, offset=MISSION_RED_POINT_OFFSET)
                and self.appear(REWARD_RED_POINT, offset=REWARD_RED_POINT_OFFSET)
                and self.appear_text(Langs.PASS_REWARD_TAB, threshold=1, area=PASS_REWARD_TAB_OCR_AREA)
            ):
                if self.appear_text_then_click(Langs.CLAIM_ALL, threshold=0.7, interval=1):
                    self.device.sleep(1)
                logger.info('Reward pass reward')
                continue

            # 奖励领取
            if self.appear_then_click(REWARD, offset=30, interval=1, static=False):
                continue

            # 关闭
            if (
                (
                    self.appear_text(Langs.PASS_CHECK, threshold=0.9, area=PASS_BUY_BUTTON_OCR_AREA)
                    or self.appear_text(Langs.PASS_CHECK_2, threshold=0.9, area=PASS_BUY_BUTTON_OCR_AREA)
                )
                and not self.appear(MISSION_RED_POINT, offset=MISSION_RED_POINT_OFFSET)
                and not self.appear(REWARD_RED_POINT, offset=REWARD_RED_POINT_OFFSET)
            ):
                self.device.click_xy(5, 5)
                self.device.sleep(0.5)
                continue

            # 回到主页面
            if self.appear(MAIN_CHECK, offset=10):
                logger.info('Close misson pass')
                # 等待右下角loading消失
                self.ui_wait_loading()
                break

    def run(self):
        self.ui_ensure(page_main)
        # 等待右下角loading消失
        self.ui_wait_loading()

        skip_first_screenshot = True
        pass_scrol_y = 200
        dot_offset = (20, 20)
        PASS_BANNER_DYNAMIC = copy.deepcopy(PASS_BANNER)

        # 根据好友图标计算pass滑动位置
        while 1:
            if skip_first_screenshot:
                skip_first_screenshot = False
            else:
                self.device.screenshot()

            if self.appear(MAIN_GOTO_FRIEND, offset=10):
                break
            else:
                if self.appear(MAIN_GOTO_FRIEND, offset=10, static=False):
                    # 向下偏移60个像素
                    pass_scrol_y = pass_scrol_y + 60
                    dot_offset = (0, 60, 0, 60)
                    PASS_BANNER_DYNAMIC = shift_button(PASS_BANNER, 0, 60)
                    break

        # 获取当前pass数量
        self.config.PASS_LIMIT = 1
        if self.appear(CHANGE, offset=70):
            self.config.PASS_LIMIT = 2
        elif self.appear(EXPAND, offset=70):
            # 第一个banner
            self.ensure_sroll((650, pass_scrol_y), (500, pass_scrol_y), method='swipe', speed=40, count=1, delay=0.5)
            self.device.screenshot()
            banner_first = Button(PASS_BANNER_DYNAMIC.area, None, button=PASS_BANNER_DYNAMIC.area)
            banner_first._match_init = True
            banner_first.image = crop(self.device.image, PASS_BANNER_DYNAMIC.area)
            while 1:
                if skip_first_screenshot:
                    skip_first_screenshot = False
                else:
                    self.device.screenshot()

                tmp_image = self.device.image
                # 滑动到下一个pass
                self.ensure_sroll(
                    (650, pass_scrol_y), (500, pass_scrol_y), method='swipe', speed=40, count=1, delay=0.5
                )
                # 比较banner是否变化
                while 1:
                    self.device.screenshot()

                    banner = Button(PASS_BANNER_DYNAMIC.area, None, button=PASS_BANNER_DYNAMIC.area)
                    banner._match_init = True
                    banner.image = crop(tmp_image, PASS_BANNER_DYNAMIC.area)
                    if not self.appear(banner, offset=10, threshold=0.8):
                        logger.info(f'Find mission pass {self.config.PASS_LIMIT}')
                        self.config.PASS_LIMIT += 1
                        break
                    else:
                        continue
                # 回到第一个banner
                if self.appear(banner_first, offset=10, threshold=0.6):
                    self.config.PASS_LIMIT -= 1
                    break
            if self.config.PASS_LIMIT < 3:
                self.config.PASS_LIMIT = 4

        logger.attr('PENDING MISSION PASS', self.config.PASS_LIMIT)
        passs = self.config.PASS_LIMIT
        while 1:
            find_dot = False
            # 每次都检查所有的pass
            if not passs == 1:
                self.ensure_sroll(
                    (650, pass_scrol_y), (500, pass_scrol_y), method='swipe', speed=40, count=1, delay=0.5
                )
            for _ in range(passs * 2):
                self.device.screenshot()
                if self.appear(DOT, offset=dot_offset):
                    find_dot = True
                    while 1:
                        self.device.screenshot()

                        # 仍在主界面时只做模板匹配并立即点击 banner
                        if self.appear(MAIN_CHECK, offset=30) and self.appear_then_click(
                            DOT, offset=dot_offset, click_offset=(-70, 35), interval=3
                        ):
                            continue

                        # 离开主界面后才用 OCR 确认是否打开 pass 弹窗
                        if self.appear_text(
                            Langs.PASS_CHECK, threshold=0.9, area=PASS_BUY_BUTTON_OCR_AREA
                        ) or self.appear_text(Langs.PASS_CHECK_2, threshold=0.9, area=PASS_BUY_BUTTON_OCR_AREA):
                            logger.info('Open misson pass')
                            break

                    # 领取pass
                    self.receive()
                    self.config.PASS_LIMIT -= 1
                    logger.attr('PENDING MISSION PASS', self.config.PASS_LIMIT)
                    break
                else:
                    if passs == 1:
                        break
                    tmp_image = self.device.image
                    self.ensure_sroll(
                        (650, pass_scrol_y), (500, pass_scrol_y), method='swipe', speed=40, count=1, delay=0.5
                    )
                    # 比较banner是否变化
                    while 1:
                        self.device.screenshot()

                        banner = Button(PASS_BANNER_DYNAMIC.area, None, button=PASS_BANNER_DYNAMIC.area)
                        banner._match_init = True
                        banner.image = crop(tmp_image, PASS_BANNER_DYNAMIC.area)
                        if not self.appear(banner, offset=10, threshold=0.8):
                            break
                        else:
                            continue

            # 没有红点
            if not find_dot:
                logger.info('ALL MISSION PASS DONE')
                break

        self.config.task_delay(schedule=True)
