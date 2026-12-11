from functools import cached_property

from module.base.arena import ArenaBase
from module.base.timer import Timer
from module.base.utils import (
    _area_offset,
    point2str,
)
from module.handler.assets import CONFIRM_B
from module.logger import logger
from module.ocr.ocr import Digit
from module.rookie_arena.assets import CONNECT_TO_SYSTEM
from module.special_arena.assets import *
from module.ui.assets import ARENA_GOTO_SPECIAL_ARENA, SPECIAL_ARENA_CHECK
from module.ui.page import page_arena, page_main
from module.ui.ui import UI


class SpecialArenaIsUnavailable(Exception):
    pass


class SpecialArenaTimesReached(Exception):
    pass


class SpecialArena(UI, ArenaBase):
    battle_times = 2

    @property
    def free_battle_remain(self) -> bool:
        model_type = self.config.Optimization_OcrModelType
        BATTLE_REMAIN = Digit(
            [TIMES.area],
            name='BATTLE_REMAIN',
            model_type=model_type,
            lang='num',
        )
        return int(BATTLE_REMAIN.ocr(self.device.image)['text'])

    @cached_property
    def button(self):
        return [(590, 800), (590, 950), (590, 1100)]

    @cached_property
    def coordinate_config(self) -> list[dict]:
        """
        返回战力、等级识别区域
        """
        return [
            {
                'Power': (376, 736, 455, 767),
                'Ranking': (70, 830, 112, 855),
                'CommanderLevel': (72, 801, 111, 817),
                'SynchroLevel': (392, 836, 414, 855),
            },
            {
                'Power': (376, 886, 455, 917),
                'Ranking': (70, 980, 112, 1005),
                'CommanderLevel': (72, 951, 111, 967),
                'SynchroLevel': (392, 986, 414, 1005),
            },
            {
                'Power': (376, 1036, 455, 1067),
                'Ranking': (70, 1130, 112, 1155),
                'CommanderLevel': (72, 1101, 111, 1117),
                'SynchroLevel': (392, 1136, 414, 1155),
            },
        ]

    FIELD_LETTERS = {
        'Power': (107, 107, 107),
        'Ranking': (107, 107, 107),
        'CommanderLevel': (222, 222, 222),
        'SynchroLevel': (255, 255, 255),
    }

    @property
    def free_opportunity_remain(self) -> bool:
        # 免费票
        result = self.appear(FREE_OPPORTUNITY_CHECK, offset=30)
        if result:
            logger.info(f'[Free opportunities remain] {result}')
        return result

    @cached_property
    def own_power(self) -> int:
        # 获取战力
        area = _area_offset(OWN_POWER_CHECK.area, (20, -2, 70, 2))
        model_type = self.config.Optimization_OcrModelType
        OWN_POWER = Digit(
            [area],
            name='OWN_POWER',
            model_type=model_type,
            lang='num',
        )
        return int(OWN_POWER.ocr(self.device.image)['text'])

    def ensure_info_update_confirmed(self):
        logger.warning('Special Arena information updated, confirm and wait for main page')
        self.device.stuck_record_clear()
        while 1:
            self.device.screenshot()

            if self.appear(UPDATE_POP_CHECK, offset=(30, 30)):
                self.appear_then_click(CONFIRM_B, offset=(30, 30), interval=3, static=False)
                continue

            if self.ui_page_appear(page_main):
                logger.info('Returned to main after Special Arena information update, retry competition')
                return

    def start_competition(self, skip_first_screenshot=True):
        logger.hr('Start a competition')

        confirm_timer = Timer(1, count=5).start()
        click_timer = Timer(0.3)
        click_timer_2 = Timer(5)

        already_start = False

        while 1:
            if skip_first_screenshot:
                skip_first_screenshot = False
            else:
                self.device.screenshot()

            if self.appear(UPDATE_POP_CHECK, offset=(30, 30)):
                self.ensure_info_update_confirmed()
                self.ui_ensure(page_arena)
                self.check_battle_times()
                return self.ensure_into_special_arena()

            if not already_start and click_timer.reached() and click_timer_2.reached() and self.free_opportunity_remain:
                # 根据策略选择
                opponent_id = 3
                if self.config.OpponentSelection_Enable:
                    opponent_id = self.select_strategy(True)['id']
                opponent = self.button[opponent_id - 1]
                logger.info(f'Secect opponent {opponent_id}')

                self.device.click_xy(opponent[0], opponent[1])
                logger.info('Click %s @ %s' % (point2str(opponent[0], opponent[1]), 'START_COMPETITION'))
                confirm_timer.reset()
                click_timer.reset()
                click_timer_2.reset()
                continue

            if click_timer.reached() and self.appear_then_click(SKIP, offset=(5, 5), interval=1):
                confirm_timer.reset()
                click_timer.reset()
                continue

            if (
                not already_start
                and click_timer.reached()
                and self.appear_then_click(INTO_COMPETITION, offset=(30, 30), interval=5, static=False)
            ):
                confirm_timer.reset()
                click_timer.reset()
                continue

            if click_timer.reached() and self.appear(END_COMPETITION, offset=5, interval=2):
                logger.info('Click %s @ %s' % (point2str(100, 100), 'END_COMPETITION'))
                self.device.handle_control_check(END_COMPETITION)
                self.device.click_xy(100, 100)
                already_start = True
                confirm_timer.reset()
                click_timer.reset()
                continue

            if (
                already_start
                and self.appear(SPECIAL_ARENA_CHECK, offset=(10, 10), static=False)
                and confirm_timer.reached()
            ):
                self.battle_times -= 1
                break

        if self.config.SpecialArena_Times != 2:
            need_battle = self.battle_times > 0 and self.free_opportunity_remain
        else:
            need_battle = self.free_opportunity_remain

        if need_battle:
            self.device.click_record_clear()
            self.device.stuck_record_clear()
            return self.start_competition()
        else:
            logger.warning('There are no free opportunities or reach the number of battle times')

    def ensure_into_special_arena(self, skip_first_screenshot=True, start_competition=True):
        confirm_timer = Timer(2, count=3)
        click_timer = Timer(0.3)
        while 1:
            if skip_first_screenshot:
                skip_first_screenshot = False
            else:
                self.device.screenshot()

            if self.appear(NEXT_SEASON, offset=(50, 50)):
                raise SpecialArenaIsUnavailable

            if click_timer.reached() and self.appear_then_click(
                ARENA_GOTO_SPECIAL_ARENA, offset=(30, 30), interval=5, static=False
            ):
                confirm_timer.reset()
                click_timer.reset()
                continue

            if self.appear(SPECIAL_ARENA_CHECK, offset=10, static=False) and not self.appear(
                CONNECT_TO_SYSTEM, offset=50, threshold=0.6
            ):
                if not confirm_timer.started():
                    confirm_timer.start()
                if confirm_timer.reached():
                    break
            else:
                confirm_timer.clear()

        if start_competition:
            if self.free_opportunity_remain:
                self.start_competition()
            else:
                logger.info('There are no free opportunities')
        else:
            logger.info('Skip starting competition')

    def check_battle_times(self):
        if self.appear(NEXT_SEASON, offset=(50, 50)):
            raise SpecialArenaIsUnavailable

        # 战斗次数检查
        if self.config.SpecialArena_Times != 2:
            # 已经使用的次数
            used = 2 - self.free_battle_remain
            # 期望次数 <= 已经使用次数
            if self.config.SpecialArena_Times <= used:
                raise SpecialArenaTimesReached

            # 剩余需要战斗的次数
            self.battle_times = self.config.SpecialArena_Times - used

    def run(self):
        self.ui_ensure(page_arena)
        try:
            # 检查战斗次数
            if self.config.SpecialArena_Times != 2:
                self.check_battle_times()

            self.ensure_into_special_arena()
        except SpecialArenaIsUnavailable:
            logger.warning('Waiting for the next season')
            self.config.task_result('skipped', 'arena_unavailable')
        except SpecialArenaTimesReached:
            logger.warning('Reach the number of battle times')
            self.config.task_result('skipped', 'times_reached')
        else:
            self.config.task_result('success')
        self.config.task_delay(schedule=True)
