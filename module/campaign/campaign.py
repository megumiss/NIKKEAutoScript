"""纯 3D 自动主线剧情、跨章补漏与收集品任务统一入口。"""

from functools import cached_property
import time

import cv2

from module.base.base import ModuleBase
from module.base.utils import publish_preview_frame
from module.campaign.collectible_runner import (
    scan_and_enter_next_chapter,
    scan_and_enter_next_cleanup_chapter,
    verify_chapter_cleared_for_collectibles,
)
from module.campaign.collectible_store import CollectibleStore
from module.campaign.dependencies import ensure_runtime
from module.campaign.navigation.interact import BattleFailed
from module.campaign.noncombat import CampaignSceneController, SceneRequired
from module.campaign.planning.state import WorldState
from module.campaign.scene_session import CampaignSceneSession
from module.campaign.session import CampaignSession, build_webui_snapshot, describe_observation
from module.campaign.timing import Stopwatch
from module.campaign.vision.chapter import CLIENT_SIZE, chapter_identity
from module.campaign.vision.frame import (
    EXPANDED_ROI,
    minimap_closed as is_minimap_closed,
    minimap_state as detect_minimap_state,
)
from module.campaign.vision.observer import CampaignObserver
from module.campaign.vision.relic_ocr import read_minimap_relic_progress
from module.campaign.window import WindowChanged
from module.campaign.world.catalog import (
    COLLECTIBLE_DIFFICULTIES,
    DEFAULT_CAMPAIGN_DATA_ROOT,
    SUPPORTED_DIFFICULTIES,
    load_chapter_world,
    verify_package,
)
from module.config.config import TaskEnd
from module.exception import RequestHumanTakeover
from module.logger import logger
from module.ocr.ocr import Ocr
from module.webui.resource import resource_manager

# 小地图被关闭时左上角水滴箭头控件坐标与展开面板最小化按钮坐标（1776×999 客户区）
MINIMAP_TOGGLE_POSITION = (42, 98)
MINIMAP_COLLAPSE_POSITION = (EXPANDED_ROI[0] + 14, EXPANDED_ROI[1] - 11)
MINIMAP_REOPEN_WAIT_SECONDS = 1.5
MAIN_STORY_PAGE_FRAMES = 3
MAIN_STORY_PAGE_INTERVAL = 0.5
CAMPAIGN_HOME_RESTART_LIMIT = 1


class Campaign(ModuleBase):
    """自动主线推图/补漏（auto_main_story）与收集品（auto_main_collectible）统一 3D 任务入口。"""

    RESOLUTION = CLIENT_SIZE

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.current_chapter = None
        self.current_difficulty = None
        self.last_observation = None
        self.scene_controller = None
        self.clear_side_stages = False

    @cached_property
    def chapter_ocr(self):
        """右下角章节号与 NORMAL/HARD/STORY 难度共用的 OCR 实例。"""
        return Ocr([], name='CampaignIdentity', lang='ch', model_type=self.config.Optimization_OcrModelType)

    @cached_property
    def observer(self) -> CampaignObserver:
        """跨帧复用章节 3D 世界、定位器与 ONNX 模型的观测引擎。"""
        return CampaignObserver()

    def ensure_resources(self):
        """校验本地 campaign 3D 数据包与推图 YOLO 模型已就绪。"""
        logger.hr('检查推图资源', level=2)
        ok, issues = verify_package(DEFAULT_CAMPAIGN_DATA_ROOT)
        if not ok:
            logger.error(f'本地推图数据包校验失败：{"；".join(issues[:3])}')
            logger.error('请前往侧边栏「资源」页下载或修复剧情推图资源后再启动。')
            raise RequestHumanTakeover

        local = resource_manager.local()
        campaign_mod = local.get('modules', {}).get('campaign', {})
        version = campaign_mod.get('version') or local.get('version') or 'local'
        logger.info(f'推图数据包已就绪（51 章校验通过，资源版本：{version}）')
        try:
            status = resource_manager.status(check=True)
            if status.get('condition') == 'outdated':
                remote_ver = status.get('remote', {}).get('version') or (status.get('remote', {}).get('sha') or '')[:8]
                suffix = f'（远端 {remote_ver}）' if remote_ver else ''
                logger.warning(f'检测到扩展资源有新版本可用{suffix}，本次继续使用本地资源运行。')
        except (OSError, ValueError) as exc:
            logger.warning(f'检查扩展资源更新失败，继续使用本地资源运行：{exc}')

    def prepare_client(self):
        """核对 1776×999 客户区尺寸与可见性、应用自动 HDR 并验证虚拟鼠标驱动通道。"""
        logger.hr('准备客户区', level=2)
        width, height = self.RESOLUTION
        screen_n = self.config.PCClient_ScreenNumber
        self.device.check_resolution(width, height)
        if not self.device.ensure_client_visible(screen_n, self.config.PCClient_GameWindowPosition):
            logger.error('游戏窗口检查未通过：窗口缺失或画面被任务栏/屏幕边缘遮挡。')
            raise RequestHumanTakeover
        self.device.apply_auto_hdr_setting()
        self.device.verify_input_channel()
        logger.info(f'主线任务分辨率：{width}×{height}')

    def minimap_state(self, image=None):
        if image is None:
            image = cv2.cvtColor(self.device.image, cv2.COLOR_RGB2BGR)
        return detect_minimap_state(image)

    def minimap_expanded(self, image=None):
        return self.minimap_state(image) == 'expanded'

    def _wait_minimap_state(self, predicate, check=None, pause=None, timeout=MINIMAP_REOPEN_WAIT_SECONDS):
        """点击小地图开合控件后轮询等待切换完成，达到目标态即刻返回，避免固定干等 1.5s。"""
        wait = pause or self.device.sleep
        deadline = time.monotonic() + float(timeout)
        wait(0.25)
        while True:
            if check is not None:
                check()
            self.device.screenshot()
            image = cv2.cvtColor(self.device.image, cv2.COLOR_RGB2BGR)
            if predicate(image):
                return True
            rem = deadline - time.monotonic()
            if rem <= 0:
                return False
            wait(min(0.2, rem))

    def reopen_minimap_if_closed(self, image=None, check=None, pause=None):
        """小地图处于关闭态时点击左上角水滴箭头重开。"""
        if image is None:
            image = cv2.cvtColor(self.device.image, cv2.COLOR_RGB2BGR)
        if not is_minimap_closed(image):
            return False
        if check is not None:
            check()
        logger.warning('检测到小地图已被关闭，点击左上角箭头重新打开。')
        self.device.click_xy(*MINIMAP_TOGGLE_POSITION)
        return self._wait_minimap_state(
            lambda img: not is_minimap_closed(img),
            check=check,
            pause=pause,
        )

    def expand_minimap(self, check=None, pause=None):
        """最多尝试三次将小地图展开，未知状态禁止点击。"""
        for attempt in range(3):
            if check is not None:
                check()
            state = self.minimap_state()
            if state == 'expanded':
                return True
            if state != 'compact':
                raise RuntimeError('小地图状态未知，禁止点击展开控件。')
            if attempt:
                logger.warning(f'展开大地图未生效，重试（第 {attempt + 1} 次）。')
            self.device.click_xy(*MINIMAP_TOGGLE_POSITION)
            if self._wait_minimap_state(
                lambda img: detect_minimap_state(img) == 'expanded',
                check=check,
                pause=pause,
            ):
                return True
        return self.minimap_state() == 'expanded'

    def collapse_minimap(self, check=None, pause=None):
        """将展开的大地图收起回紧凑形态。"""
        for _ in range(2):
            if check is not None:
                check()
            state = self.minimap_state()
            if state == 'compact':
                return True
            if state != 'expanded':
                raise RuntimeError('小地图状态未知，禁止点击收起控件。')
            self.device.click_xy(*MINIMAP_COLLAPSE_POSITION)
            if self._wait_minimap_state(
                lambda img: detect_minimap_state(img) == 'compact',
                check=check,
                pause=pause,
            ):
                return True
        return self.minimap_state() == 'compact'

    def _observe_confirmed_chapter(self, identity, image, captured_at: float):
        """确认章节身份后重开被关小地图、执行首帧 3D 观测并推送 WebUI 初始快照。"""
        self.current_chapter, self.current_difficulty = identity
        if self.reopen_minimap_if_closed(image):
            image = cv2.cvtColor(self.device.image, cv2.COLOR_RGB2BGR)
            captured_at = time.time()
        obs = self.observer.observe(image, identity, captured_at, use_warm_start=False, encode_panel=True)
        self.last_observation = obs
        world = load_chapter_world(identity[0], identity[1])
        publish_preview_frame(
            self.device.image, interval=0, source=build_webui_snapshot(world, obs)
        )
        logger.info(f'章节首帧观测：{describe_observation(obs)}')
        return self.current_chapter

    def detect_current_chapter(self, confirmed_identity=None, confirmed_image=None, *, allow_story=True):
        """确认当前章节与 NORMAL/HARD/STORY 难度并执行首帧 3D 观测。

        若上层场景控制器刚完成连续三帧野外 OCR 确认，直接复用已确认身份与画面，
        不再重复执行三帧 OCR 轮询；收集品模式可传 `allow_story=False` 仅接受普通/困难。
        """
        allowed_difficulties = SUPPORTED_DIFFICULTIES if allow_story else COLLECTIBLE_DIFFICULTIES
        if (
            confirmed_identity is not None
            and confirmed_identity[1] in allowed_difficulties
            and confirmed_image is not None
        ):
            logger.info(f'复用场景接管确认章节：{confirmed_identity[1].upper()} 第 {confirmed_identity[0]} 章')
            return self._observe_confirmed_chapter(confirmed_identity, confirmed_image, time.time())

        logger.hr('确认主线章节与难度', level=2)
        self.current_chapter = self.current_difficulty = None
        reader = self.chapter_ocr
        previous, stable, missing_frames = None, 0, 0
        page_confirmed = False

        while True:
            if self.config.stop_event is not None and self.config.stop_event.is_set():
                raise TaskEnd
            self.device.screenshot()
            captured_at = time.time()
            image = cv2.cvtColor(self.device.image, cv2.COLOR_RGB2BGR)
            if self.scene_controller is not None:
                self.scene_controller.raise_if_needed(image)
            identity = chapter_identity(image, reader, include_story=allow_story)
            if identity is None:
                if not page_confirmed:
                    missing_frames += 1
                    logger.warning(f'第 {missing_frames}/{MAIN_STORY_PAGE_FRAMES} 帧未读到右下角章节角标。')
                    if missing_frames >= MAIN_STORY_PAGE_FRAMES:
                        mode_label = '普通/困难/剧情' if allow_story else '普通/困难'
                        logger.error(f'当前不在{mode_label}主线野外画面，请进入主线地图后重试。')
                        raise RequestHumanTakeover
                stable = 0
                previous = None
            else:
                page_confirmed = True
                if identity != previous:
                    logger.info(f'读到 {identity[1].upper()} 第 {identity[0]} 章，等待连续三帧一致。')
                    stable = 1
                else:
                    stable += 1
                previous = identity
                if stable >= 3:
                    logger.info(f'已确认当前主线章节：{identity[1].upper()} 第 {identity[0]} 章')
                    return self._observe_confirmed_chapter(identity, image, captured_at)
            self.device.sleep(MAIN_STORY_PAGE_INTERVAL)

    def run(self, purpose=None):
        """3D 自动主线与收集品任务主循环。"""
        cmd = str(getattr(getattr(self.config, 'task', None), 'command', '') or '')
        if purpose is None:
            purpose = 'collectible' if cmd in ('AutoMainCollectible', 'auto_main_collectible') else 'story'
        if purpose == 'story' and getattr(self.config, 'CampaignSettings_Mode', 'story') == 'cleanup':
            purpose = 'cleanup'
        auto_ex = bool(getattr(self.config, 'CampaignSettings_AutoEx', True))
        self.clear_side_stages = purpose in ('story', 'cleanup') and auto_ex
        mode_labels = {'story': '自动主线剧情', 'collectible': '自动主线收集品', 'cleanup': '自动主线补漏'}
        logger.hr(cmd or purpose, level=1)
        logger.info(f'推图模式：{mode_labels[purpose]}（command={cmd}）')
        watch = Stopwatch()
        ensure_runtime(self.config.stop_event)
        self.ensure_resources()
        self.prepare_client()

        allow_story = purpose == 'story'
        page_session = CampaignSceneSession(self)
        self.scene_controller = CampaignSceneController(page_session, allow_story=allow_story)
        collectible_store = (
            CollectibleStore(getattr(self.config, 'config_name', 'default'))
            if purpose == 'collectible'
            else None
        )
        visited_collectible_chapters = set()
        visited_cleanup_chapters = set()
        cleanup_select = purpose == 'cleanup'
        states_by_key = {}
        cleanup_progress = {}
        cleanup_cards = {}
        cleanup_next_chapter = None
        home_restarts = 0

        try:
            page_session.start()
            while True:
                session = None
                state = None
                try:
                    confirmed_identity = self.scene_controller.ensure_field()
                    if cleanup_select:
                        next_ch = scan_and_enter_next_cleanup_chapter(
                            self,
                            page_session,
                            confirmed_identity[1],
                            visited_cleanup_chapters,
                            progress_out=cleanup_progress,
                            cards_cache=cleanup_cards,
                            start_chapter=cleanup_next_chapter,
                        )
                        cleanup_next_chapter = None
                        cleanup_select = False
                        if next_ch is None:
                            logger.info(f'自动主线补漏结束，累计耗时 {watch}。')
                            return
                        if next_ch != confirmed_identity[0]:
                            self.scene_controller.difficulty_target = (next_ch, confirmed_identity[1])
                            self.observer.reset_tracking()
                            self.scene_controller.activate()
                            continue
                    confirmed_image = getattr(self.scene_controller, 'last_field_bgr', None)
                    chapter = self.detect_current_chapter(
                        confirmed_identity=confirmed_identity,
                        confirmed_image=confirmed_image,
                        allow_story=allow_story,
                    )
                    identity = (chapter, self.current_difficulty)
                    self.scene_controller.bind_field(identity)

                    world = load_chapter_world(chapter, self.current_difficulty)
                    state_key = (chapter, self.current_difficulty, world.digest)
                    state = states_by_key.get(state_key)
                    if state is None:
                        state = WorldState(world, purpose=purpose, clear_side_stages=self.clear_side_stages)
                        if purpose == 'collectible' and collectible_store is not None:
                            state.hydrate_collectibles(
                                collectible_store.get_chapter_items(self.current_difficulty, chapter),
                                retry_likely=False,
                            )
                        states_by_key[state_key] = state
                    if purpose == 'cleanup':
                        state.set_cleanup_progress(cleanup_progress)

                    if purpose == 'collectible' and collectible_store is not None:
                        cur_bgr = cv2.cvtColor(self.device.image, cv2.COLOR_RGB2BGR)
                        prog = read_minimap_relic_progress(
                            cur_bgr,
                            self.chapter_ocr,
                            expected_total=len(world.items) if world.items else None,
                        )
                        if prog is not None:
                            state.record_collectible_progress(prog[0], prog[1])
                            collectible_store.record_chapter_progress(
                                self.current_difficulty,
                                chapter,
                                prog[0],
                                prog[1],
                                unlocked=True,
                                source='minimap',
                                auto_confirm_full=True,
                            )
                            logger.info(
                                f'第 {chapter} 章（{self.current_difficulty.upper()}）小地图收集进度：'
                                f'{prog[0]}/{prog[1]}。'
                            )
                        if state.is_collectible_chapter_satisfied() or not world.items:
                            logger.info(
                                f'第 {chapter} 章（{self.current_difficulty.upper()}）收集品已满或无可收集项，'
                                f'准备切换下一章节。'
                            )
                            visited_collectible_chapters.add(chapter)
                            next_ch = scan_and_enter_next_chapter(
                                self,
                                page_session,
                                collectible_store,
                                self.current_difficulty,
                                visited_collectible_chapters,
                                current_chapter=chapter,
                                allow_direct_unscanned=False,
                            )
                            if next_ch is None:
                                logger.info(f'自动主线收集品跨章扫描结束，累计耗时 {watch}。')
                                return
                            self.scene_controller.difficulty_target = (next_ch, self.current_difficulty)
                            self.observer.reset_tracking()
                            self.scene_controller.activate()
                            continue

                        cleared_ok, cleared_reason = verify_chapter_cleared_for_collectibles(
                            self,
                            page_session,
                            collectible_store,
                            self.current_difficulty,
                            chapter,
                        )
                        if not cleared_ok:
                            logger.info(
                                f'第 {chapter} 章（{self.current_difficulty.upper()}）停止收集：'
                                f'{cleared_reason}，累计耗时 {watch}。'
                            )
                            return

                    session = CampaignSession(
                        self,
                        world,
                        state,
                        purpose=purpose,
                        collectible_store=collectible_store,
                    )
                    session.start()
                    result = session.execute_chapter(initial_obs=self.last_observation)
                    logger.info(f'第 {chapter} 章（{self.current_difficulty.upper()}）执行结束：{result}，累计耗时 {watch}。')
                    if purpose == 'collectible':
                        # 章节结束后复核一次小地图进度并落盘，若仍未满且仅剩历史 likely_collected 则自动补跑一轮复核
                        end_bgr = session.capture_field()
                        end_prog = read_minimap_relic_progress(
                            end_bgr,
                            self.chapter_ocr,
                            expected_total=len(world.items) if world.items else None,
                        )
                        if end_prog is not None:
                            state.record_collectible_progress(end_prog[0], end_prog[1])
                        state.reconcile_likely_collectibles()
                        session.sync_collectible_store()
                        if (
                            result == 'done'
                            and not state.is_collectible_chapter_satisfied()
                            and chapter not in visited_collectible_chapters
                            and state.allow_blocked_collectible_replan() > 0
                        ):
                            logger.info(f'第 {chapter} 章仍有暂时受阻点位，重新定位后再规划一次。')
                            self.observer.reset_tracking()
                            self.last_observation = None
                            continue
                        if (
                            result == 'done'
                            and not state.is_collectible_chapter_satisfied()
                            and state.reopen_likely_collectibles() > 0
                            and chapter not in visited_collectible_chapters
                        ):
                            logger.info(f'第 {chapter} 章仍有缺口，对历史“可能已收集”点位执行一轮补漏复核。')
                            visited_collectible_chapters.add(chapter)
                            continue
                        visited_collectible_chapters.add(chapter)
                        next_ch = scan_and_enter_next_chapter(
                            self,
                            page_session,
                            collectible_store,
                            self.current_difficulty,
                            visited_collectible_chapters,
                            current_chapter=chapter,
                        )
                        if next_ch is None:
                            logger.info(f'自动主线收集品全部可扫描章节已处理完毕，累计耗时 {watch}。')
                            return
                        self.scene_controller.difficulty_target = (next_ch, self.current_difficulty)
                        self.observer.reset_tracking()
                        self.scene_controller.activate()
                        continue

                    if result == 'done':
                        remaining_alive = state.alive_combat_stages()
                        if remaining_alive:
                            raise RuntimeError(
                                f'第 {chapter} 章仍有 {len(remaining_alive)} 个存活目标无法到达或机关失败耗尽，终止空转循环'
                            )
                        if purpose == 'cleanup':
                            visited_cleanup_chapters.add(chapter)
                            cleanup_next_chapter = chapter + 1
                            cleanup_select = True
                            logger.info(f'第 {chapter} 章补漏处理结束，从缓存选择下一补漏章节。')
                        # 普通/困难/剧情主线清空后交由场景控制器检查 MISSION CLEAR / 换章
                        self.scene_controller.activate()
                        continue
                    raise RuntimeError(f'第 {chapter} 章 推图导航终止：{result}')
                except SceneRequired:
                    logger.info('画面离开野外，交回场景控制器处理剧情、换章或弹窗。')
                    if state is not None:
                        state.collectible_blocked_retried = False
                    self.observer.reset_tracking()
                    continue
                except BattleFailed as exc:
                    logger.error(str(exc))
                    raise RequestHumanTakeover from exc
                except (TaskEnd, RequestHumanTakeover, WindowChanged):
                    raise
                except Exception as exc:
                    if home_restarts >= CAMPAIGN_HOME_RESTART_LIMIT:
                        logger.error(f'自动主线异常且已用尽重启次数：{exc}')
                        raise RequestHumanTakeover from exc
                    home_restarts += 1
                    logger.warning(f'自动主线异常（{exc}），返回主页重新进入（第 {home_restarts} 次）。')
                    states_by_key.clear()
                    self.observer.reset_tracking()
                    self.scene_controller.return_home(str(exc))
                finally:
                    if session is not None:
                        session.close()
        finally:
            page_session.close()
