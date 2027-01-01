from module.base.langs import Langs
from module.base.timer import Timer
from module.base.utils import (
    _area_offset,
    crop,
    point2str,
)
from module.conversation.assets import *
from module.conversation.dialogue import Dialogue
from module.handler.assets import AUTO_CLICK_CHECK, CONFIRM_B
from module.logger import logger
from module.ocr.ocr import Digit, Ocr
from module.ui.assets import CONVERSATION_CHECK, GOTO_BACK, SKIP
from module.ui.page import page_conversation
from module.ui.ui import UI


class ChooseNextNIKKETooLong(Exception):
    pass


class NoOpportunitiesRemain(Exception):
    pass


class ConversationQueueIsEmpty(Exception):
    pass


class ConversationFavouriteDone(Exception):
    pass


class Conversation(UI):
    @property
    def opportunity_remain(self):
        model_type = self.config.Optimization_OcrModelType
        OPPORTUNITY_REMAIN = Digit(
            [OPPORTUNITY.area],
            name='OPPORTUNITY_REMAIN',
            model_type=model_type,
            lang='ch',
        )

        return int(OPPORTUNITY_REMAIN.ocr(self.device.image)['text'])

    @property
    def nikke_name(self) -> str:
        model_type = self.config.Optimization_OcrModelType
        NIKKE_NAME = Ocr(
            [COMMUNICATE_NIKKE_NAME.area],
            name='NIKKE_NAME',
            model_type=model_type,
            lang='ch',
        )

        return NIKKE_NAME.ocr(self.device.image)['text']

    @property
    def logs_quantity(self) -> int:
        model_type = self.config.Optimization_OcrModelType
        LOGS_QUANTITY = Digit(
            [COMMUNICATE_LOGS_QUANTITY.area],
            name='LOGS_QUANTITY',
            model_type=model_type,
            lang='ch',
        )

        return int(LOGS_QUANTITY.ocr(self.device.image)['text'])

    def answer_text(self, button: Button) -> str:
        area = _area_offset(button.area, (-515, -15, -15, 15))
        model_type = self.config.Optimization_OcrModelType
        ANSWER = Ocr(
            [area],
            name='ANSWER',
            model_type=model_type,
            lang='ch',
        )

        return ANSWER.ocr(self.device.image)['text']

    def should_consult(self, extra_consultation=False) -> bool:
        """根据当前妮姬的实机状态判断是否咨询。

        调用前必须处于包含送礼按钮的角色详情页，当天已咨询的角色始终跳过。
        常规阶段在补日志模式只检查日志，默认模式在好感或日志任一未满时咨询；
        额外咨询不再检查培养目标。日志 OCR 失败时抛出 ValueError，由调用方重新截图。
        """
        if self.appear(COMMUNICATE_DONE, offset=5, threshold=0.95):
            return False
        self._has_unconsulted_nikke = True
        if extra_consultation:
            return True

        logs_not_max = self.logs_quantity < 20
        if self.config.Conversation_OnlyLogsNotMax:
            return logs_not_max

        rank_max = self.appear(RANK_MAX_CHECK, offset=5, threshold=0.95)
        return not rank_max or logs_not_max

    def _switch_to_next_nikke(self):
        """切换到下一个妮姬，并通过头像变化确认切换完成。

        每次点击后等待 3 秒并连续确认，最多点击 3 次；头像始终未变化时
        抛出 ChooseNextNIKKETooLong，避免在角色详情页无限点击。
        """
        self.device.sleep(0.5)
        previous_avatar = crop(self.device.image, COMMUNICATE_NIKKE_AVATAR.area)
        for _ in range(3):
            logger.info('Click %s @ %s' % (point2str(690, 560), 'NEXT_NIKKE'))
            self.device.click_xy(690, 560)
            confirm_timer = Timer(3, count=3).start()
            while 1:
                self.device.screenshot()
                avatar = Button(
                    COMMUNICATE_NIKKE_AVATAR.area,
                    None,
                    button=COMMUNICATE_NIKKE_AVATAR.area,
                )
                avatar._match_init = True
                avatar.image = previous_avatar
                if not self.appear(avatar, offset=5, threshold=0.95):
                    self.device.stuck_record_clear()
                    return
                if confirm_timer.reached():
                    break

        raise ChooseNextNIKKETooLong('Failed to switch to the next NIKKE')

    def get_next_target(self):
        """按列表顺序寻找符合当前配置的妮姬。

        首次进入详情时记录起始头像。第一轮按培养目标筛选，仅当尚未消耗咨询次数时，
        才回到起点进行至多一次额外咨询，完成后结束。只收藏模式遇到首个未收藏角色时，
        已消耗次数则结束，未消耗次数则进入额外咨询。日志 OCR 最多重试 3 次。
        """
        ocr_retry = 0
        while 1:
            self.device.screenshot()
            if DETAIL_CHECK.match(self.device.image, threshold=0.71) and GIFT.match_appear_on(
                self.device.image, threshold=20
            ):
                if OPPORTUNITY_B.match(self.device.image, offset=5, threshold=0.96, static=False):
                    logger.info('There are no remaining opportunities')
                    raise NoOpportunitiesRemain

                if self.config.Conversation_OnlyFavourite and not self.appear(
                    FAVOURITE, offset=10, threshold=0.9, static=False
                ):
                    if self._consulted_count:
                        logger.info('All favorite nikke consultations done')
                        raise ConversationFavouriteDone
                    if not self._extra_consultation:
                        logger.info('No consultation opportunities used, start one extra consultation')
                        self._extra_consultation = True

                if self._initial_avatar is None:
                    self._initial_avatar = crop(self.device.image, COMMUNICATE_NIKKE_AVATAR.area)
                else:
                    avatar = Button(
                        COMMUNICATE_NIKKE_AVATAR.area,
                        None,
                        button=COMMUNICATE_NIKKE_AVATAR.area,
                    )
                    avatar._match_init = True
                    avatar.image = self._initial_avatar
                    if self.appear(avatar, offset=5, threshold=0.95):
                        if not self._extra_consultation and not self._has_unconsulted_nikke:
                            logger.info('All NIKKE already consulted')
                            raise ConversationQueueIsEmpty
                        if not self._extra_consultation:
                            if self._consulted_count:
                                logger.info('Consultation opportunities already used, skip extra consultation')
                                raise ConversationQueueIsEmpty
                            logger.info('No consultation opportunities used, start one extra consultation')
                            self._extra_consultation = True
                        else:
                            logger.warning('No NIKKE available for extra consultation')
                            raise ConversationQueueIsEmpty

                try:
                    consult = self.should_consult(extra_consultation=self._extra_consultation)
                except ValueError:
                    ocr_retry += 1
                    if ocr_retry >= 3:
                        raise
                    logger.warning('Failed to recognize conversation logs, retry %s/3', ocr_retry)
                    self.device.sleep(0.5)
                    continue

                ocr_retry = 0
                if consult:
                    self.device.stuck_record_clear()
                    self.device.click_record_clear()
                    return

                self._switch_to_next_nikke()
                continue

            if CONVERSATION_CHECK.match(self.device.image, offset=5):
                if not self.opportunity_remain:
                    logger.info('There are no remaining opportunities')
                    raise NoOpportunitiesRemain
                self.device.click_xy(380, 450)
                self.device.sleep(2)

    def communicate(self):
        logger.hr('Start a conversation')
        self.get_next_target()
        self.ensure_wait_to_answer(self.nikke_name)

    def ensure_wait_to_answer(self, nikke: str, skip_first_screenshot=True):
        logger.info(f'Communicate NIKKE {nikke}')
        if not skip_first_screenshot:
            self.device.screenshot()
            skip_first_screenshot = True
        rank_max = self._extra_consultation and self.appear(RANK_MAX_CHECK, offset=5, threshold=0.95)
        communicate_button = COMMUNICATE_QUICKLY if rank_max else COMMUNICATE
        color_threshold = 6 if rank_max else 10
        if rank_max:
            logger.info('Use quick conversation for max-rank NIKKE %s', nikke)
        confirm_timer = Timer(1.6, count=2).start()
        click_timer = Timer(0.9)
        while 1:
            if skip_first_screenshot:
                skip_first_screenshot = False
            else:
                self.device.screenshot()

            # 咨询
            if (
                click_timer.reached()
                and communicate_button.match_appear_on(self.device.image, threshold=color_threshold)
                and self.appear_then_click(communicate_button, offset=5, interval=3)
            ):
                confirm_timer.reset()
                click_timer.reset()
                continue
            # 咨询确认
            if self.appear(CONFIRM_B, offset=(5, 5), static=False):
                x, y = CONFIRM_B.location
                self.device.click_xy(x - 75, y)
                confirm_timer.reset()
                click_timer.reset()
                continue
            # 出现选项
            if self.appear(ANSWER_CHECK, offset=1, threshold=0.9, static=False):
                self.answer(nikke)
            elif (
                not COMMUNICATE.match_appear_on(self.device.image, threshold=20)
                and self.appear(DETAIL_CHECK, offset=(5, 5), static=False)
                and GIFT.match_appear_on(self.device.image, threshold=20)
                and confirm_timer.reached()
            ):
                self._consulted_count += 1
                if self._extra_consultation:
                    logger.info('Extra consultation completed')
                    return
                self._switch_to_next_nikke()
                return self.communicate()
            # 点击对话
            if self.appear(AUTO_CLICK_CHECK, offset=(30, 30), interval=0.3):
                self.device.click_xy(100, 100)
                logger.info('Click %s @ %s' % (point2str(100, 100), 'WAIT_TO_ANSWER'))
                click_timer.reset()
                continue

            if click_timer.reached() and not GIFT.match_appear_on(self.device.image, threshold=20):
                self.device.click_xy(100, 100)
                click_timer.reset()
                continue

    def answer(self, nikke: str, skip_first_screenshot=True):
        click_timer = Timer(0.5)
        answer_true_exist = False
        while 1:
            if skip_first_screenshot:
                skip_first_screenshot = False
            else:
                self.device.screenshot()

            if self.appear(DETAIL_CHECK, offset=(30, 30), static=False) and GIFT.match_appear_on(
                self.device.image, threshold=20
            ):
                break
            if click_timer.reached() and self.appear_then_click(
                RANK_INCREASE_COMFIRM, offset=10, static=False, interval=1
            ):
                click_timer.reset()
                continue
            if click_timer.reached() and self.appear_then_click(SKIP, offset=(150, 10), static=False):
                click_timer.reset()
                continue

            # 有红心为正确答案
            if click_timer.reached() and TEMPLATE_ANSWER_TRUE.match(self.device.image):
                answer_true_exist = True
                _, button = TEMPLATE_ANSWER_TRUE.match_result(self.device.image, name='ANSWER_TRUE')
                logger.info('Click %s @ %s' % (point2str(*button.location), 'ANSWER_TRUE'))
                self.device.click(button)
                click_timer.reset()
                continue
            # 识别答案
            if click_timer.reached() and not answer_true_exist:
                answers = TEMPLATE_ANSWER_CHECK.match_multi(self.device.image, similarity=0.9)
                if len(answers) > 1:
                    # 提取选项文本
                    answer_list = [self.answer_text(answer) for answer in answers]

                    # 获取正确答案
                    dialogue = Dialogue(f'./module/conversation/{Langs.DIALOGUE_JSON}')
                    index = dialogue.get_answer_index(nikke, answer_list)

                    # 点击对应选项
                    logger.info(
                        'Click %s @ %s',
                        point2str(*answers[index].location),
                        answer_list[index],
                    )
                    self.device.click(answers[index])
                    click_timer.reset()
                    continue
                else:
                    # 点击单个选项/找不到正确答案
                    if click_timer.reached() and self.appear_then_click(ANSWER_CHECK, offset=100, interval=3):
                        click_timer.reset()
                        continue
                    # 点击对话
                    if self.appear(AUTO_CLICK_CHECK, offset=(30, 30), interval=0.3):
                        self.device.click_xy(100, 100)
                        logger.info('Click %s @ %s' % (point2str(100, 100), 'WAIT_TO_ANSWER'))
                        click_timer.reset()
                        continue

        self.device.sleep(2.5)
        # return self.communicate()
        # self.ensure_back()

    def ensure_back(self, skip_first_screenshot=True):
        confirm_timer = Timer(2, count=3).start()
        click_timer = Timer(0.3)

        while 1:
            if skip_first_screenshot:
                skip_first_screenshot = False
            else:
                self.device.screenshot()

            if click_timer.reached() and self.appear_then_click(
                RANK_INCREASE_COMFIRM, offset=10, static=False, interval=1
            ):
                confirm_timer.reset()
                click_timer.reset()
                continue

            if (
                click_timer.reached()
                and not self.appear(CONVERSATION_CHECK, offset=(10, 10))
                and self.appear_then_click(GOTO_BACK, offset=(10, 10), interval=3)
            ):
                confirm_timer.reset()
                click_timer.reset()
                continue

            if self.appear(CONVERSATION_CHECK, offset=(10, 10)) and confirm_timer.reached():
                break

        return self.communicate()

    def ensure_opportunity_remain(self):
        if self.opportunity_remain:
            return True

    def run(self):
        self.ui_ensure(page_conversation, confirm_wait=2)
        if self.ensure_opportunity_remain():
            self._initial_avatar = None
            self._extra_consultation = False
            self._has_unconsulted_nikke = False
            self._consulted_count = 0
            try:
                self.communicate()
            except ChooseNextNIKKETooLong as e:
                logger.error(e)
            except (NoOpportunitiesRemain, ConversationQueueIsEmpty, ConversationFavouriteDone):
                pass
        else:
            logger.info('There are no opportunities remaining')
        self.config.task_delay(schedule=True)
