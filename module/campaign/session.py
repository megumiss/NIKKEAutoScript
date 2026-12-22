"""纯 3D 自动推图章节会话：串联观测、状态机、NavMesh 规划、交互执行与 WebUI 快照推送。"""

from pathlib import Path
import time
from typing import Dict, Optional, Sequence, Tuple

import cv2
import numpy as np

from module.base.utils import publish_preview_frame
from module.campaign.navigation.interact import (
    BattleFailed,
    activate_trigger,
    collect_item,
    engage_enemy,
    scout_target,
)
from module.campaign.navigation.navigator import Navigator
from module.campaign.navigation.recovery import ensure_localized_frame
from module.campaign.planning.planner import GoalPlanner, PlannedAction
from module.campaign.planning.state import WorldState
from module.campaign.report import GOAL_REASONS, LOCALIZATION, MINIMAP_MODES, label, points_text
from module.campaign.scene_session import (
    CampaignBattleActions,
    CampaignInput,
    DEFEAT_BACK_POINT,
    DEFEAT_RETRY_POINT,
    ENTRY_CLOSE_POINT,
    SETTLE_TAP_INTERVAL,
)
from module.campaign.trace import CampaignTrace
from module.campaign.vision import battle
from module.campaign.vision.observer import CampaignObserver, FrameObservation
from module.campaign.window import CampaignWindow, WindowChanged
from module.campaign.world.canvas import get_chapter_canvas
from module.campaign.world.schema import ChapterWorld
from module.config.config import TaskEnd
from module.logger import logger

# 调度器假死计时续期间隔（秒）：推图全程使用 3D 视觉循环，需定期续期防 GameStuckError。
# 定时续期设备 stuck_timer 的间隔（秒）：必须明显小于设备默认 60s 卡死阈值，防止长战斗/重试误抛 Wait too long
STUCK_REFRESH_SECONDS = 25.0
# 战斗轮询间隔与最长等待（秒）。battle_state 使用 ROI 后单帧 <20ms，缩短轮询间隔加快弹窗与结算响应。
BATTLE_POLL_SECONDS = 0.35
BATTLE_TIMEOUT_SECONDS = 600.0


def describe_observation(obs: FrameObservation) -> str:
    """将单帧 3D 观测压成一行客观可读日志。"""
    if obs.minimap_mode is None:
        return '小地图关闭' if obs.minimap_closed else '未检测到小地图'
    loc = obs.localization
    if loc is None:
        return f'{label(MINIMAP_MODES, obs.minimap_mode)}小地图，未执行定位'
    parts = [
        f'{label(MINIMAP_MODES, obs.minimap_mode)}小地图',
        f'定位 {label(LOCALIZATION, loc.status)}({loc.mode}, IoU={loc.iou:.3f}, prec={loc.precision:.3f}, {loc.elapsed_ms:.0f}ms)',
    ]
    if obs.squad_xyz is not None:
        parts.append(f'小队 3D {points_text(obs.squad_xyz)}')
    if obs.enemies:
        names = [e.stage_name or e.kind for e in obs.enemies]
        parts.append(f'可见敌人 {len(obs.enemies)}({", ".join(names)})')
    if obs.doors:
        d_txt = ', '.join(f'{d.game_object}:{d.state}' for d in obs.doors)
        parts.append(f'光幕[{d_txt}]')
    if obs.triggers:
        t_txt = ', '.join(f'{t.game_object}:{t.state}' for t in obs.triggers)
        parts.append(f'机关[{t_txt}]')
    return '，'.join(parts)


def build_webui_snapshot(
    world: ChapterWorld,
    obs: FrameObservation,
    state: Optional[WorldState] = None,
    action: Optional[PlannedAction] = None,
) -> dict:
    """将 3D 观测、状态机与规划路径投影到本章正射画布，生成 WebUI 监控快照。"""
    canvas = get_chapter_canvas(world.chapter)
    w2c = canvas.world_to_canvas

    squad_2d = list(w2c(obs.squad_xyz)) if obs.squad_xyz is not None else None
    enemies_2d = [
        {
            'kind': e.kind,
            'position': list(w2c(e.world_xyz)),
            'confidence': e.confidence,
        }
        for e in obs.enemies
    ]

    minimap_payload = None
    if obs.minimap_mode is not None and obs.panel_size is not None:
        minimap_payload = {
            'image': obs.panel_jpeg_b64 or '',
            'size': [int(obs.panel_size[0]), int(obs.panel_size[1])],
            'squad': [round(obs.squad_panel_px[0], 1), round(obs.squad_panel_px[1], 1)] if obs.squad_panel_px else None,
            'enemies': [
                {'kind': e.kind, 'position': [round(e.panel_px[0], 1), round(e.panel_px[1], 1)], 'confidence': e.confidence}
                for e in obs.enemies
            ],
            'mode': obs.minimap_mode,
        }

    # 静态真值设施（机关与传送门直接从游戏解包数据投影）
    ann_points = [
        {'id': t.id, 'label': t.game_object, 'category': 'ground_mechanism', 'position': list(w2c(t.pos))}
        for t in world.triggers
    ] + [
        {'id': p.id, 'label': p.game_object, 'category': 'ground_elevator', 'position': list(w2c(p.pos))}
        for p in world.portals
    ]
    ann_transfers = [
        {
            'id': ps.game_object,
            'entry': list(w2c(ps.enter_pos)),
            'exit': list(w2c(ps.exit_pos)),
            'directed': ps.directed,
        }
        for ps in world.portal_sets
    ]

    snapshot = {
        'chapter': world.chapter,
        'difficulty': world.difficulty,
        'captured_at': obs.captured_at,
        'map': {'size': [canvas.width, canvas.height], 'image_sha256': world.digest},
        'minimap': minimap_payload,
        'localization': obs.localization.status if obs.localization else 'rejected',
        'squad': squad_2d,
        'enemies': enemies_2d,
        'annotations': {'points': ann_points, 'transfers': ann_transfers},
    }

    if state is not None:
        remembered = []
        for st in world.stages:
            rec = state.stages[st.stage_id]
            if rec.status == 'alive' or rec.status == 'engaged':
                remembered.append({
                    'id': st.game_object,
                    'kind': st.category_name if st.category_name in ('normal', 'ex', 'boss') else 'normal',
                    'position': list(w2c(st.pos)),
                    'status': 'engaged' if rec.status == 'engaged' else 'pending',
                    'confirmed': True,
                    'visible': rec.last_seen_tick == state.tick,
                })
        blocks = []
        for door in state.blocking_doors():
            p1, p2 = door.segment_3d()
            blocks.append({
                'id': door.game_object,
                'kind': 'curtain',
                'point': list(w2c(door.pos)),
                'segment': [list(w2c(p1)), list(w2c(p2))],
                'status': 'active',
            })
        mechanisms = [
            {
                'id': tid,
                'state': rec.status,
                'completed': rec.status == 'on',
            }
            for tid, rec in state.triggers.items()
        ]
        memory: Dict[str, object] = {
            'tick': state.tick,
            'enemy_confirmation': 'current_turn',
            'enemies': remembered,
            'blocks': blocks,
            'mechanisms': mechanisms,
        }
        if action is not None and action.target_xyz is not None and action.kind not in ('done', 'none'):
            goal_dict = {
                'kind': 'mechanism' if action.kind == 'trigger' else action.kind,
                'id': action.label,
                'enemy_kind': action.enemy_kind,
                'reason_text': label(GOAL_REASONS, action.reason),
                'position': list(w2c(action.target_xyz)),
            }
            memory['goal'] = goal_dict
            memory['route_goal'] = goal_dict
            if action.path is not None and len(action.path.points) >= 2:
                pts_2d = [list(w2c(p)) for p in action.path.points]
                memory['routes'] = {
                    'execution': {
                        'target_id': action.label,
                        'points': pts_2d,
                        'distance': action.path.distance,
                    }
                }
        snapshot['memory'] = memory
    return {'campaign': snapshot}


class CampaignSession(CampaignBattleActions):
    """单章 3D 推图运行会话：统一封装安全输入、观测、战斗接管与目标循环。"""

    def __init__(self, owner, world: ChapterWorld, state: WorldState, purpose: str = 'story'):
        self.owner = owner
        self.world = world
        self.state = state
        self.purpose = purpose
        self.observer: CampaignObserver = owner.observer
        self.observer.bind(world.chapter, world.difficulty)

        self.win = CampaignWindow(owner, require_foreground=True)
        self.debug_mode = getattr(owner.config, 'CampaignSettings_DebugMode', False)
        self.trace = CampaignTrace(
            Path(__file__).resolve().parents[2] / 'log/campaign/runs',
            dict(
                instance=getattr(owner.config, 'config_name', None),
                task=owner.config.task.command,
                chapter=world.chapter,
                difficulty=world.difficulty,
                client_size=[1776, 999],
                purpose=purpose,
            ),
        )
        self.win.trace = self.trace
        self.raw_handler = self.win.handler
        self.handler = CampaignInput(self, self.raw_handler) if self.raw_handler is not None else None
        self.win.handler = self.handler
        self.inputs = 0
        self.gestures = 0
        self.tap_times: Dict[Tuple[float, float], float] = {}
        self.auto_taps: Dict[str, int] = {key: 0 for key in battle.AUTO_CONTROLS}
        self.auto_off_frames: Dict[str, int] = {key: 0 for key in battle.AUTO_CONTROLS}
        self.auto_skip_logged: set = set()
        self.auto_last_points: Dict[str, Sequence[float]] = {}
        self._stuck_clear_at = time.monotonic() + STUCK_REFRESH_SECONDS
        self.last_obs: Optional[FrameObservation] = None
        self.last_action: Optional[PlannedAction] = None
        self.navigator = Navigator(self)
        self.planner = GoalPlanner(state, purpose=purpose)

    def start(self):
        self.win.stop_check = self.check_stop
        self.win.input_check = self.before_input
        self.win.pause = self.pause
        if self.debug_mode:
            self.trace.start()
        self.win.focus()

    def close(self):
        try:
            if self.raw_handler is not None:
                self.raw_handler.mouse_up()
        finally:
            self.trace.finish(inputs=self.inputs, gestures=self.gestures)
            self.win.close()

    def check_stop(self):
        if self.owner.config.stop_event is not None and self.owner.config.stop_event.is_set():
            raise TaskEnd

    def check(self):
        self.check_stop()
        self.win.check()
        now = time.monotonic()
        if now >= self._stuck_clear_at:
            self.owner.device.stuck_record_clear()
            self._stuck_clear_at = now + STUCK_REFRESH_SECONDS

    def before_input(self):
        self.check()

    def pause(self, seconds: float):
        deadline = time.monotonic() + float(seconds)
        while True:
            self.check_stop()
            rem = deadline - time.monotonic()
            if rem <= 0:
                return
            time.sleep(min(0.2, rem))

    def record(self, event: str, field=None, force: bool = False, **payload):
        self.trace.record(event, field=field, force=force, **payload)

    def count_input(self, scene: bool = True, moves_squad: bool = False):
        self.inputs += 1
        if scene:
            self.gestures += 1

    def capture_field(self) -> np.ndarray:
        return self.win.client()

    def raise_if_nonfield(self, field_bgr: np.ndarray, known_only: bool = False):
        controller = getattr(self.owner, 'scene_controller', None)
        if controller is not None:
            controller.raise_if_needed(field_bgr, known_only=known_only)

    def battle_popup_visible(self, field_bgr: np.ndarray) -> bool:
        return battle.score(battle.ENTER_BATTLE_TPL, field_bgr, battle.ENTRY_ROI) >= battle.ENTRY_THRESHOLD

    def popup(self, field_bgr: np.ndarray):
        """关闭 EX 关卡准备弹窗，并将邻近 EX 关卡回写存活与强化避让半径，避免反复擦边弹窗。"""
        if battle.ex_stage(field_bgr):
            squad_xyz = (
                self.last_obs.squad_xyz
                if self.last_obs is not None and self.last_obs.squad_xyz is not None
                else self.state.last_squad_xyz
            )
            prev_boost = dict(self.state.ex_avoid_boost)
            hit = self.state.mark_ex_encountered(squad_xyz)
            if hit is not None and hit.stage_id not in prev_boost:
                logger.warning(f'触发 EX 关卡 {hit.game_object} 准备弹窗，已关闭并扩大绕行避让半径。')
            self.tap(ENTRY_CLOSE_POINT, SETTLE_TAP_INTERVAL)

    def click_client(self, cx, cy=None, *, camera_only: bool = False):
        """发送客户区点击；兼容 (cx, cy) 两参数与 (point,) 单元组两种调用方式。"""
        if cy is None:
            px, py = float(cx[0]), float(cx[1])
        else:
            px, py = float(cx), float(cy)
        self.before_input()
        ox, oy = self.win.origin
        sx, sy = int(round(ox + px)), int(round(oy + py))
        if self.handler is not None:
            options = {'_campaign_camera_only': True} if camera_only else {}
            self.handler.mouse_click(sx, sy, **options)
        else:
            self.owner.device.click_xy(int(round(px)), int(round(py)))

    def drag_client(self, p1: Sequence[float], p2: Sequence[float], speed: float = 1.2):
        self.before_input()
        ox, oy = self.win.origin
        s1 = (int(round(ox + p1[0])), int(round(oy + p1[1])))
        s2 = (int(round(ox + p2[0])), int(round(oy + p2[1])))
        if self.handler is not None:
            self.handler.mouse_swipe(s1, s2, speed=speed)
        else:
            self.owner.device.drag_xy((int(round(p1[0])), int(round(p1[1]))), (int(round(p2[0])), int(round(p2[1]))))

    def observe(
        self,
        field_bgr: np.ndarray,
        *,
        use_warm_start: bool = True,
        expected_root: Optional[Sequence[float]] = None,
        expected_camera_xz: Optional[Tuple[float, float]] = None,
        skip_scene: bool = False,
    ) -> FrameObservation:
        obs = self.observer.observe(
            field_bgr,
            (self.world.chapter, self.world.difficulty),
            time.time(),
            use_warm_start=use_warm_start,
            encode_panel=not skip_scene,
            expected_root=expected_root,
            stage_statuses=self.state.stage_status_map(),
            expected_camera_xz=expected_camera_xz,
            skip_scene=skip_scene,
        )
        self.last_obs = obs
        return obs

    def enrich_scene(
        self,
        field_bgr: np.ndarray,
        obs: FrameObservation,
        *,
        expected_camera_xz: Optional[Tuple[float, float]] = None,
    ) -> FrameObservation:
        """在已有小地图定位结果的紧凑帧上补全 scene.onnx 与 FieldCamera 位姿。"""
        enriched = self.observer.enrich_scene(
            field_bgr,
            obs,
            stage_statuses=self.state.stage_status_map(),
            expected_camera_xz=expected_camera_xz,
            encode_panel=True,
        )
        self.last_obs = enriched
        return enriched

    def merge_observation(self, obs: FrameObservation) -> Dict[str, object]:
        changes = self.state.update(obs)
        if obs.accepted:
            self.publish_webui(obs, self.last_action)
        return changes

    def publish_webui(self, obs: FrameObservation, action: Optional[PlannedAction] = None):
        source = build_webui_snapshot(self.world, obs, self.state, action)
        publish_preview_frame(self.owner.device.image, interval=0, source=source)

    def relocalize_after_transition(self) -> FrameObservation:
        obs = ensure_localized_frame(self, settle_timeout=2.5)
        if obs is not None and obs.accepted:
            self.merge_observation(obs)
            return obs
        field = self.capture_field()
        return self.observe(field, use_warm_start=False)

    def run_battle_loop(self, max_retries: int = 2) -> bool:
        """接管战斗准备弹窗直至胜利/剧情结算返回野外，战败超过 max_retries 返回 False。"""
        logger.info('触发战斗接管流程。')
        self.auto_taps = {key: 0 for key in battle.AUTO_CONTROLS}
        self.auto_off_frames = {key: 0 for key in battle.AUTO_CONTROLS}
        self.auto_skip_logged.clear()
        self.auto_last_points.clear()
        defeats = 0
        deadline = time.monotonic() + BATTLE_TIMEOUT_SECONDS
        seen_combat = False
        seen_settlement = False
        field_frames = 0

        while time.monotonic() < deadline:
            step = self.battle_step(close_entry=False)
            state_name = step.get('state')
            if state_name == 'field':
                if seen_settlement:
                    field_frames += 1
                    if field_frames >= 2:
                        logger.info('战斗/剧情结算完毕并已连续确认返回野外画面。')
                        return True
                elif seen_combat:
                    # 战斗中爆裂演出可能单帧隐藏 HUD，需连续 5 帧确认野外才允许退出（如 EX 关被关闭）
                    field_frames += 1
                    if field_frames >= 5:
                        logger.warning('未见胜利结算但已连续确认回到野外，结束本次战斗接管。')
                        return False
            else:
                field_frames = 0
                if state_name in ('entry', 'battle'):
                    seen_combat = True
                elif state_name in ('continue', 'story'):
                    seen_combat = True
                    seen_settlement = True
                elif state_name == 'victory':
                    if not seen_settlement:
                        logger.info('战斗胜利结算，继续返回野外。')
                    seen_combat = True
                    seen_settlement = True
                elif state_name == 'defeat':
                    defeats += 1
                    seen_settlement = False
                    logger.warning(f'战斗失败（第 {defeats}/{max_retries} 次）。')
                    if defeats > max_retries:
                        self.click_client(*DEFEAT_BACK_POINT)
                        self.pause(SETTLE_TAP_INTERVAL)
                        return False
                    self.click_client(*DEFEAT_RETRY_POINT)
                    self.pause(1.5)
                    continue
            self.pause(BATTLE_POLL_SECONDS)

        logger.warning('战斗接管超时。')
        return False

    def execute_chapter(self, initial_obs: Optional[FrameObservation] = None, max_rounds: int = 120) -> str:
        """执行当前章节的 3D 推图主循环，返回终止原因 ('done' | 'stalled' | 'lost')。"""
        obs = ensure_localized_frame(self, initial_obs=initial_obs)
        if obs is None or not obs.accepted or obs.squad_xyz is None:
            logger.warning('首帧定位失败，无法建立小队起点。')
            return 'lost'
        self.merge_observation(obs)
        logger.info(f'推图会话就绪：{describe_observation(obs)}')

        consecutive_lost = 0
        obs_fresh = True
        for round_idx in range(1, max_rounds + 1):
            self.check()
            if obs_fresh and obs is not None and obs.accepted and obs.squad_xyz is not None and obs.minimap_mode == 'compact' and obs.field_camera is not None:
                # 复用刚完成定位与 WorldState 合并的新鲜紧凑帧，避免战后/导航/连扫结束立即重复截图观测
                if self.trace.last_field is not None:
                    self.raise_if_nonfield(self.trace.last_field)
                obs_fresh = False
            else:
                field = self.capture_field()
                self.raise_if_nonfield(field)
                obs = self.observe(field, use_warm_start=True)
                if not obs.accepted or obs.squad_xyz is None:
                    obs = ensure_localized_frame(self)
                if obs is None or not obs.accepted or obs.squad_xyz is None:
                    consecutive_lost += 1
                    if consecutive_lost >= 3:
                        return 'lost'
                    continue
                consecutive_lost = 0
                self.merge_observation(obs)

            action = self.planner.plan(obs.squad_xyz)
            self.last_action = action
            self.publish_webui(obs, action)
            logger.info(
                f'第 {round_idx} 轮决策：{action.kind} / {action.label}（{label(GOAL_REASONS, action.reason)}）'
                f' | {self.state.summary_text()}'
            )

            if action.kind == 'done':
                return 'done'
            if action.kind == 'none':
                return 'stalled'

            prev_obs = obs
            if action.kind == 'enemy':
                obs = engage_enemy(self, self.navigator, action, obs)
            elif action.kind == 'trigger':
                obs = activate_trigger(self, self.navigator, action, obs)
            elif action.kind == 'collectible':
                obs = collect_item(self, self.navigator, action, obs)
            elif action.kind == 'scout':
                obs = scout_target(self, action, obs)
            elif action.kind == 'advance' and action.path is not None:
                outcome = self.navigator.move_along_path(action.path, obs, arrival_tol=4.5, max_steps=4)
                obs = outcome.observation or obs
                if outcome.status == 'triggered_battle':
                    won = self.run_battle_loop()
                    if not won:
                        raise BattleFailed('推进途中遇敌战败达到上限。')
                    self.observer.reset_tracking()
                    obs = self.relocalize_after_transition()

            obs_fresh = (
                obs is not None
                and obs is not prev_obs
                and obs.accepted
                and obs.squad_xyz is not None
                and obs.minimap_mode == 'compact'
                and obs.field_camera is not None
                and (time.time() - obs.captured_at) <= 3.0
            )

        return 'stalled'
