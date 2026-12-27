"""基于游戏真值 3D 实体的高层交互动作：交战、踩机关解封、拾取收集品与定点展开侦察。"""

import time
from typing import Optional, Sequence, Tuple

import cv2
import numpy as np

from module.campaign.navigation.camera_pan import FIELD_SAFE_BOUNDS, inside_bounds
from module.campaign.navigation.navigator import FIELD_CLAMPED_BOUNDS, Navigator
from module.campaign.noncombat import SceneRequired
from module.campaign.planning.planner import (
    COLLECTIBLE_PORTAL_AVOID_RADIUS,
    PlannedAction,
    collectible_nearby_portal_positions,
)
from module.campaign.planning.scout import choose_scout_target
from module.campaign.scene_session import ENTRY_CLOSE_POINT, SETTLE_TAP_INTERVAL
from module.campaign.vision import battle
from module.campaign.vision.frame import is_hud_point, minimap_state
from module.campaign.vision.observer import FrameObservation
from module.campaign.vision.relic_ocr import read_minimap_relic_progress
from module.logger import logger

MAX_BATTLE_RETRIES = 2
# 到位后贴近补点与交互点击的统一最大重试次数（覆盖推图遇敌/踩机关与收集品贴近/点光点）
MAX_APPROACH_RETRIES = 3
# 踩机关步行到位与最终 3D 确认半径（世界单位）：不依赖 YOLO 猜 off/on，纯以小队 3D 坐标踩中为准
TRIGGER_ARRIVAL_TOL = 1.5
TRIGGER_CONFIRM_RADIUS = 1.8
# 目标为地面机关时，从主场景原始检测框回退匹配目标投影的最大像素容差（覆盖跨屏 zero_fit 误差）
TRIGGER_YOLO_FALLBACK_MAX_PX = 170.0
# 战后按小队实际 3D 站位识别途经拦截战的距离上限与差值门槛（世界单位）
INTERCEPT_CLEAR_MAX_DIST = 7.5
INTERCEPT_CLEAR_MARGIN = 2.5
PLANNED_CLEAR_MAX_DIST = 12.0
# 单次展开小地图连扫最多连续核验的未观测目标数、总拖拽步数与单站拖拽上限
MAX_SCOUT_STAGES = 5
MAX_SCOUT_TOTAL_PANS = 14
MAX_SCOUT_PANS_PER_STAGE = 8
# 展开小地图拖拽后视角位移低于该值视为抵边停滞，连续达到上限后跳过本站避免死循环
SCOUT_PAN_STALL_WORLD = 2.0
MAX_SCOUT_STALL_PANS = 2


class BattleFailed(RuntimeError):
    """连续战败达到重试上限，立即停止交人工处理（不触发主页重启）。"""


def _resolve_cleared_stage(
    session,
    obs: FrameObservation,
    *,
    planned_stage_id: Optional[int],
    planned_label: str,
) -> Optional[tuple]:
    """依据战后小队实际 3D 位置判定本次胜利真正清空的关卡，避免途经拦截战误清远端目标。

    若战后小队实际停在另一未清非 EX 主线/普通关卡旁（距该关 <= 7.5u 且比原计划目标近超过 2.5u），
    则仅清空实际交战的拦路关卡并保留原计划目标；若无法定位则回退清空原计划目标。
    """
    world = session.world
    state = session.state
    planned_node = world.stage_by_id.get(planned_stage_id) if planned_stage_id is not None else None
    if obs is None or not obs.accepted or obs.squad_xyz is None:
        return (planned_node.stage_id, planned_label or planned_node.game_object) if planned_node is not None else None

    sq = np.asarray(obs.squad_xyz, dtype=np.float64)
    planned_dist = (
        float(np.linalg.norm(np.asarray(planned_node.pos, dtype=np.float64) - sq))
        if planned_node is not None else float('inf')
    )

    nearest_pending = None
    nearest_any = None
    for st in world.stages:
        if not (
            st.is_combat
            or (state.clear_side_stages and st.is_ex)
            or (st.is_scenario and st.stage_type_name == 'main')
        ):
            continue
        rec = state.stages.get(st.stage_id)
        if rec is None or rec.status == 'dormant':
            continue
        d = float(np.linalg.norm(np.asarray(st.pos, dtype=np.float64) - sq))
        if nearest_any is None or d < nearest_any[0]:
            nearest_any = (d, st)
        if rec.status != 'cleared' and (nearest_pending is None or d < nearest_pending[0]):
            nearest_pending = (d, st)

    if planned_node is None:
        if nearest_pending is not None and nearest_pending[0] <= INTERCEPT_CLEAR_MAX_DIST:
            return (nearest_pending[1].stage_id, nearest_pending[1].game_object)
        return None

    # 途经拦截战：小队实际停在另一未清关卡旁，远未到达原计划目标
    if (
        nearest_pending is not None
        and nearest_pending[1].stage_id != planned_node.stage_id
        and nearest_pending[0] <= INTERCEPT_CLEAR_MAX_DIST
        and planned_dist > nearest_pending[0] + INTERCEPT_CLEAR_MARGIN
    ):
        logger.info(
            f'途经拦截战已清 {nearest_pending[1].game_object}（距小队 {nearest_pending[0]:.1f}），'
            f'保留原目标 {planned_label or planned_node.game_object}（距小队 {planned_dist:.1f}）。'
        )
        return (nearest_pending[1].stage_id, nearest_pending[1].game_object)

    if planned_dist <= PLANNED_CLEAR_MAX_DIST:
        return (planned_node.stage_id, planned_label or planned_node.game_object)

    # 战后离原目标过远且旁边有已清/候选关卡时，绝不误清远端原目标
    if nearest_any is not None and nearest_any[1].stage_id != planned_node.stage_id and nearest_any[0] <= INTERCEPT_CLEAR_MAX_DIST:
        logger.info(
            f'战后小队距原目标 {planned_label or planned_node.game_object} 达 {planned_dist:.1f}，'
            f'不误标原目标已清（最近关卡 {nearest_any[1].game_object} 距 {nearest_any[0]:.1f}）。'
        )
        return None

    return (planned_node.stage_id, planned_label or planned_node.game_object)


def finish_battle_takeover(
    session,
    *,
    fail_message: str,
    stage_id: Optional[int] = None,
    stage_label: str = '',
) -> FrameObservation:
    """接管战斗弹窗至结算并重定位野外，按战后实际站位更新真正清空的关卡与后续波次。"""
    result = session.run_battle_loop(max_retries=MAX_BATTLE_RETRIES)
    if result == 'defeat':
        raise BattleFailed(fail_message)

    session.observer.reset_tracking()
    new_obs = session.relocalize_after_transition()

    if result != 'victory':
        logger.info('本次战斗接管未产生胜利结算（如误触 EX 弹窗已关闭），保持目标状态并重新规划。')
        return new_obs

    resolved = _resolve_cleared_stage(session, new_obs, planned_stage_id=stage_id, planned_label=stage_label)
    if resolved is not None:
        cleared_id, cleared_label = resolved
        spawned = session.state.mark_stage_cleared(cleared_id)
        if spawned:
            logger.info(f'关卡 {cleared_label} 已清，唤醒后续波次 {len(spawned)} 个：{", ".join(spawned[:6])}')
        if new_obs is not None and new_obs.accepted:
            session.publish_webui(new_obs, session.last_action)
    return new_obs


def engage_enemy(session, navigator: Navigator, action: PlannedAction, obs: FrameObservation) -> FrameObservation:
    """导航至存活敌人或主线剧情点 3D 位置并接管战斗/剧情，事后复核并更新 WorldState。"""
    assert action.path is not None and action.stage_id is not None
    logger.info(f'前往目标 {action.label}（stage_id={action.stage_id}，距离 {action.path.distance:.1f}）')
    try:
        outcome = navigator.move_along_path(action.path, obs, arrival_tol=3.2, stop_on_battle=True)
    except SceneRequired:
        # 走到主线剧情点或直接切入非野外过场时标记为已交互，回野外后首帧阴性即可立即清标
        session.state.mark_stage_engaged(action.stage_id)
        raise
    cur_obs = outcome.observation or obs

    if outcome.status == 'triggered_battle' or session.battle_popup_visible(session.capture_field()):
        return finish_battle_takeover(
            session,
            stage_id=action.stage_id,
            stage_label=action.label,
            fail_message=f'关卡 {action.label}（{action.stage_id}）战败达到上限，停止自动推图。',
        )

    if outcome.status == 'arrived' and cur_obs.field_camera is not None and action.target_xyz is not None:
        # 已走到附近但未自动弹战斗窗时，最多补点贴近 3 次敌人 3D 坐标（每轮重观测刷新视角与站位）
        for attempt in range(1, MAX_APPROACH_RETRIES + 1):
            click_uv, cur_obs = navigator.bring_into_view(action.target_xyz, cur_obs)
            if click_uv is None:
                break
            logger.info(
                f'敌人 {action.label} 到位未触发战斗（第 {attempt}/{MAX_APPROACH_RETRIES} 次补点），'
                f'点击 ({click_uv[0]:.0f}, {click_uv[1]:.0f}) 贴近。'
            )
            session.click_client(click_uv[0], click_uv[1])
            session.pause(1.2)
            field = session.capture_field()
            if session.battle_popup_visible(field):
                return finish_battle_takeover(
                    session,
                    stage_id=action.stage_id,
                    stage_label=action.label,
                    fail_message=f'关卡 {action.label}（{action.stage_id}）战败达到上限，停止自动推图。',
                )
            try:
                session.raise_if_nonfield(field)
            except SceneRequired:
                session.state.mark_stage_engaged(action.stage_id)
                raise
            new_obs = session.observe(field, use_warm_start=True)
            if new_obs.accepted:
                session.merge_observation(new_obs, publish=False)
                cur_obs = new_obs

    if outcome.status != 'blocked':
        session.state.mark_stage_failed(action.stage_id)
        logger.warning(f'前往敌人 {action.label} 未能触发战斗（状态 {outcome.status}，原因 {outcome.reason}）。')
    return cur_obs


def _trigger_uv_clickable(uv: Sequence[float], *, allow_clamped: bool) -> bool:
    """判断地面机关点击坐标是否位于安全可点击区（allow_clamped 时放宽至非 HUD 宽松区）。"""
    if inside_bounds(uv, FIELD_SAFE_BOUNDS):
        return True
    return bool(
        allow_clamped
        and inside_bounds(uv, FIELD_CLAMPED_BOUNDS)
        and not is_hud_point(float(uv[0]), float(uv[1]))
    )


def _observed_trigger_click(
    session,
    trigger_id: str,
    target_xyz: Sequence[float],
    obs: FrameObservation,
    *,
    allow_clamped: bool = False,
) -> Optional[Tuple[Tuple[float, float], str]]:
    """优先返回本帧 YOLO 检出的目标地面机关中心与来源说明，避免跨屏 zero_fit 或高差造成 3D 投影偏点。

    先查已按 trigger_id 绑定好的 `obs.triggers`；若因跨屏投影偏差略超一对一阈值而未绑定，
    再从 `obs.scene_detections` 的地面机关检测框中按最近投影匹配（170px 内且不更靠近其他已知机关）。
    """
    for trig in obs.triggers:
        if trig.trigger_id == trigger_id and _trigger_uv_clickable(trig.screen_uv, allow_clamped=allow_clamped):
            return (
                (float(trig.screen_uv[0]), float(trig.screen_uv[1])),
                f'YOLO 机关框({trig.state}, conf={trig.confidence:.2f})',
            )

    if obs.field_camera is None or not obs.scene_detections:
        return None
    sw_dets = [
        d for d in obs.scene_detections
        if d.label in ('scene_ground_mechanism_off', 'scene_ground_mechanism_on')
    ]
    if not sw_dets:
        return None

    field_cam = session.observer.field_cam
    uv_target, _, ok_target = field_cam.world_to_screen(
        np.asarray(target_xyz, dtype=np.float64).reshape(1, 3),
        obs.field_camera,
    )
    if not ok_target[0]:
        return None
    tu, tv = float(uv_target[0, 0]), float(uv_target[0, 1])

    other_pts = [t.pos for t in session.world.triggers if t.id != trigger_id]
    other_uvs = []
    if other_pts:
        ouvs, _, ook = field_cam.world_to_screen(
            np.asarray(other_pts, dtype=np.float64),
            obs.field_camera,
        )
        other_uvs = [(float(u[0]), float(u[1])) for u, valid in zip(ouvs, ook) if valid]

    best = None
    for det in sw_dets:
        if not _trigger_uv_clickable((det.cx, det.cy), allow_clamped=allow_clamped):
            continue
        err = float(np.hypot(det.cx - tu, det.cy - tv))
        if err > TRIGGER_YOLO_FALLBACK_MAX_PX:
            continue
        # 避免双机关同屏时误吸到另一座更近的已知机关框
        if any(float(np.hypot(det.cx - ou, det.cy - ov)) <= err for ou, ov in other_uvs):
            continue
        key = (err, -det.confidence)
        if best is None or key < best[0]:
            best = (key, err, det)
    if best is None:
        return None
    _, err, det = best
    state = 'on' if det.label.endswith('_on') else 'off'
    return (
        (float(det.cx), float(det.cy)),
        f'YOLO 机关近邻({state}, conf={det.confidence:.2f}, Δ={err:.0f}px)',
    )


def activate_trigger(session, navigator: Navigator, action: PlannedAction, obs: FrameObservation) -> FrameObservation:
    """导航踩踏指定地面机关（优先使用 YOLO 实测机关中心点击，最终仍以小队 3D 坐标踩中半径确认）。"""
    assert action.path is not None and action.target_xyz is not None
    logger.info(f'前往地面机关 {action.label}（解锁 {action.blocking_door_id}，距离 {action.path.distance:.1f}）')

    def _resolve_trigger_click(
        frame_obs: FrameObservation,
        allow_clamped: bool,
    ) -> Optional[Tuple[Tuple[float, float], str]]:
        return _observed_trigger_click(
            session,
            action.target_id,
            action.target_xyz,
            frame_obs,
            allow_clamped=allow_clamped,
        )

    outcome = navigator.move_along_path(
        action.path,
        obs,
        arrival_tol=TRIGGER_ARRIVAL_TOL,
        stop_on_battle=True,
        goal_click_resolver=_resolve_trigger_click,
    )
    cur_obs = outcome.observation or obs

    # 踩机关途中若撞到拦路小怪触发战斗，先正常打完；若误触 EX 准备弹窗则直接关闭、计入失败次数防止死循环
    cur_field = session.capture_field()
    if outcome.status == 'triggered_battle' or session.battle_popup_visible(cur_field):
        if battle.ex_stage(cur_field) and not session.state.clear_side_stages:
            session.popup(cur_field)
            session.pause(0.6)
            session.state.mark_trigger_failed(action.target_id)
            logger.warning(f'前往机关 {action.label} 途中误触 EX 准备弹窗，已关闭并计入重试计数。')
            session.observer.reset_tracking()
            return session.relocalize_after_transition()
        return finish_battle_takeover(
            session,
            fail_message=f'前往机关 {action.label} 途中遇敌战败达到上限，停止自动推图。',
        )

    trig_arr = np.asarray(action.target_xyz, dtype=np.float64)
    dist = (
        float(np.linalg.norm(np.asarray(cur_obs.squad_xyz, dtype=np.float64) - trig_arr))
        if cur_obs.squad_xyz is not None else float('inf')
    )

    # 若停在机关边缘（1.8u ~ 5.5u），最多精准补点 3 次机关中心确保小队真正踩上按钮（优先 YOLO 实测框）
    if outcome.status != 'blocked':
        for attempt in range(1, MAX_APPROACH_RETRIES + 1):
            if not (TRIGGER_CONFIRM_RADIUS < dist <= 5.5):
                break
            resolved = _resolve_trigger_click(cur_obs, True)
            click_uv: Optional[Tuple[float, float]] = None
            click_source = '3D 投影'
            if resolved is not None:
                click_uv, click_source = resolved
            else:
                click_uv, cur_obs = navigator.bring_into_view(action.target_xyz, cur_obs)
                resolved_after = _resolve_trigger_click(cur_obs, True)
                if resolved_after is not None:
                    click_uv, click_source = resolved_after
            if click_uv is None:
                break
            logger.info(
                f'机关 {action.label} 距中心 {dist:.1f}（第 {attempt}/{MAX_APPROACH_RETRIES} 次补点），'
                f'点击 ({click_uv[0]:.0f}, {click_uv[1]:.0f}) [{click_source}] 踩实。'
            )
            session.click_client(click_uv[0], click_uv[1])
            wait_state, new_obs = navigator.wait_settled(
                expected_root=cur_obs.localization.root_xyz if cur_obs.localization else None,
                timeout=4.5,
                stop_on_battle=True,
            )
            if wait_state == 'triggered_battle':
                retry_field = session.capture_field()
                if battle.ex_stage(retry_field) and not session.state.clear_side_stages:
                    session.popup(retry_field)
                    session.pause(0.6)
                    session.state.mark_trigger_failed(action.target_id)
                    logger.warning(f'补踩机关 {action.label} 时误触 EX 准备弹窗，已关闭并计入重试计数。')
                    session.observer.reset_tracking()
                    return session.relocalize_after_transition()
                return finish_battle_takeover(
                    session,
                    fail_message=f'补踩机关 {action.label} 时遇敌战败达到上限，停止自动推图。',
                )
            if new_obs is not None and new_obs.accepted and new_obs.squad_xyz is not None:
                cur_obs = new_obs
                dist = float(np.linalg.norm(np.asarray(cur_obs.squad_xyz, dtype=np.float64) - trig_arr))

    if dist <= TRIGGER_CONFIRM_RADIUS:
        session.pause(0.5)
        field = session.capture_field()
        session.raise_if_nonfield(field)
        new_obs = session.observe(field, use_warm_start=True)
        if new_obs.accepted:
            session.merge_observation(new_obs)
            cur_obs = new_obs
        affected = session.state.mark_trigger_activated(action.target_id)
        detail = f'，同步更新 [{", ".join(affected)}]' if affected else ''
        logger.info(f'已到位踩踏地面机关 {action.label}（距中心 {dist:.2f}）{detail}。')
    elif outcome.status != 'blocked':
        session.state.mark_trigger_failed(action.target_id)
        logger.warning(f'未能踩实机关 {action.label}（状态 {outcome.status}，距中心 {dist:.1f}）。')
    return cur_obs


# 收集品附近匹配 scene_collectible_indicator 的最大屏幕像素误差
COLLECTIBLE_INDICATOR_MAX_PX = 240.0
# HIDDEN REWARD 弹窗蓝底「确认」按钮（1776×999 客户区实测中心 (888, 605)，宽 208×高 52）
COLLECTIBLE_CONFIRM_DEFAULT_POINT = (888.0, 605.0)
# 通用收集品/剧情提示弹窗空白关闭点击点（1776×999 下方中央安全区，避开底部导航按钮）
COLLECTIBLE_POPUP_DISMISS_POINT = (888.0, 860.0)
# HIDDEN REWARD 弹窗蓝底按钮检索区与 HSV 阈值
COLLECTIBLE_CONFIRM_ROI = (600, 500, 1176, 860)
COLLECTIBLE_CONFIRM_HSV_LOW = (88, 135, 135)
COLLECTIBLE_CONFIRM_HSV_HIGH = (118, 255, 255)


def _find_collectible_confirm_button(image) -> Optional[Tuple[float, float, str]]:
    """在非野外弹窗画面中定位蓝底「确认」按钮，返回 `(cx, cy, kind)`。

    仅应在确认画面处于弹窗态（紧凑小地图不可见且非战斗准备弹窗）时调用：
    - 居中单按钮（如 HIDDEN REWARD 的 `✓ 确认`，|cx - 888| <= 65）：返回 `'confirm'` 与按钮中心；
    - 偏右双按钮（左侧取消/关闭 + 右侧蓝底前往）：返回 `'cancel_left'` 与左镜像位置，避免误点跳离野外。
    """
    if image is None or image.ndim != 3:
        return None
    h, w = image.shape[:2]
    x1, y1, x2, y2 = COLLECTIBLE_CONFIRM_ROI
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(w, x2), min(h, y2)
    if x2 <= x1 or y2 <= y1:
        return None
    hsv = cv2.cvtColor(image[y1:y2, x1:x2], cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, COLLECTIBLE_CONFIRM_HSV_LOW, COLLECTIBLE_CONFIRM_HSV_HIGH)
    num, _, stats, centroids = cv2.connectedComponentsWithStats(mask)
    best = None
    for idx in range(1, num):
        area = int(stats[idx, cv2.CC_STAT_AREA])
        bw = int(stats[idx, cv2.CC_STAT_WIDTH])
        bh = int(stats[idx, cv2.CC_STAT_HEIGHT])
        if area < 4200 or not (130 <= bw <= 360) or not (34 <= bh <= 86):
            continue
        fill = area / float(max(bw * bh, 1))
        if fill < 0.65:
            continue
        cx = float(x1 + centroids[idx][0])
        cy = float(y1 + centroids[idx][1])
        if best is None or area > best[0]:
            best = (area, cx, cy)
    if best is None:
        return None
    _, cx, cy = best
    center_x = w * 0.5
    if abs(cx - center_x) <= 65.0:
        return (cx, cy, 'confirm')
    if cx > center_x + 65.0:
        # 双按钮弹窗右偏蓝底按钮多为“前往查看”，点左侧对称取消/关闭区以留在野外
        return (float(w - cx), cy, 'cancel_left')
    return (cx, cy, 'confirm')


def _find_nearby_collectible_indicator(
    session,
    target_xyz: Sequence[float],
    obs: Optional[FrameObservation],
) -> Optional[Tuple[float, float]]:
    """在主场景 YOLO 检测框中查找紧邻目标 3D 投屏或小队脚下的收集品提示光点（scene_collectible_indicator）。"""
    if obs is None or obs.field_camera is None or not obs.scene_detections:
        return None
    ind_dets = [d for d in obs.scene_detections if d.label == 'scene_collectible_indicator']
    if not ind_dets:
        return None
    anchors = []
    uv, _, ok = session.observer.field_cam.world_to_screen(
        np.asarray(target_xyz, dtype=np.float64).reshape(1, 3),
        obs.field_camera,
    )
    if ok[0]:
        anchors.append((float(uv[0, 0]), float(uv[0, 1])))
    if obs.squad_xyz is not None:
        suv, _, sok = session.observer.field_cam.world_to_screen(
            np.asarray(obs.squad_xyz, dtype=np.float64).reshape(1, 3),
            obs.field_camera,
        )
        if sok[0]:
            anchors.append((float(suv[0, 0]), float(suv[0, 1])))
    if not anchors:
        return None
    best = None
    for det in ind_dets:
        if not _trigger_uv_clickable((det.cx, det.cy), allow_clamped=True):
            continue
        err = min(float(np.hypot(det.cx - au, det.cy - av)) for au, av in anchors)
        if err > COLLECTIBLE_INDICATOR_MAX_PX:
            continue
        key = (err, -det.confidence)
        if best is None or key < best[0]:
            best = (key, det)
    if best is None:
        return None
    det = best[1]
    return (float(det.cx), float(det.cy))


def _handle_collectible_popup_or_battle(
    session,
    action: PlannedAction,
    field,
    *,
    wait_seconds: float = 2.0,
) -> Tuple[str, Optional[FrameObservation]]:
    """处理拾取收集品后可能出现的奖励弹窗（含 HIDDEN REWARD 确认按钮）、剧情、EX 误触或普通怪战斗弹窗。

    返回 `(event, latest_obs)`，event 取值：
    - `'reward_popup'`：捕获并关闭了非战斗拾取奖励/继续弹窗；
    - `'ex_hit'`：误触 EX 准备弹窗并已关闭；
    - `'battle_cleared'`：触发普通怪准备弹窗并已自动打完；
    - `'nonfield'`：检测到必须交回上层场景控制器的已知非野外/换章页面；
    - `'none'`：未见弹窗，画面保持紧凑野外。
    """
    now = time.monotonic()
    deadline = now + float(wait_seconds)
    hard_deadline = now + max(float(wait_seconds) + 10.0, 12.0)
    saw_reward = False
    field_frames = 0
    fallback_taps = 0
    cur_field = field
    controller = getattr(session.owner, 'scene_controller', None)

    while True:
        if controller is not None and controller.is_known_nonfield(cur_field):
            return 'nonfield', None

        if session.battle_popup_visible(cur_field):
            if battle.ex_stage(cur_field):
                session.popup(cur_field)
                session.pause(0.6)
                hit_limit = session.state.mark_item_ex_hit(action.target_id, action.near_ex_label or '')
                if hit_limit:
                    logger.warning(f'收集品 {action.label} 连续触发 EX 准备弹窗，标记 EX 阻挡并跳过。')
                else:
                    logger.warning(f'收集品 {action.label} 触发 EX 准备弹窗，已关闭并准备换角重试。')
                return 'ex_hit', None
            if controller is not None and controller.active and not controller.resume_field(cur_field, allow_battle_entry=True):
                return 'nonfield', None
            new_obs = finish_battle_takeover(
                session,
                fail_message=f'收集品 {action.label} 附近遇普通敌人战败达到上限，停止任务。',
            )
            return 'battle_cleared', new_obs

        skip_score, skip_pt = battle.story_skip(cur_field)
        if skip_pt is not None and skip_score >= battle.STORY_SKIP_THRESHOLD:
            session.tap(tuple(skip_pt), 1.0)
            saw_reward = True
            field_frames = 0
            deadline = min(hard_deadline, max(deadline, time.monotonic() + 2.5))
            session.pause(0.55)
            cur_field = session.capture_field()
            continue

        cont_score, cont_pt = battle.continue_prompt(cur_field)
        if cont_pt is not None and cont_score >= battle.CONTINUE_THRESHOLD:
            session.tap(tuple(cont_pt), SETTLE_TAP_INTERVAL)
            saw_reward = True
            field_frames = 0
            deadline = min(hard_deadline, max(deadline, time.monotonic() + 2.5))
            session.pause(0.55)
            cur_field = session.capture_field()
            continue

        if minimap_state(cur_field) == 'compact':
            field_frames += 1
            if saw_reward and field_frames >= 2:
                return 'reward_popup', None
            if not saw_reward and time.monotonic() >= deadline:
                return 'none', None
        else:
            # 紧凑小地图被拾取奖励弹窗遮盖（且非战斗准备弹窗）：优先点击检测到的蓝底「确认」按钮
            field_frames = 0
            saw_reward = True
            confirm_hit = _find_collectible_confirm_button(cur_field)
            if confirm_hit is not None:
                cx, cy, btn_kind = confirm_hit
                logger.info(
                    f'收集品 {action.label} 检测到拾取奖励弹窗按钮（{btn_kind}），点击 ({cx:.0f}, {cy:.0f}) 关闭。'
                )
                session.tap((cx, cy), 0.9)
            else:
                # 弹窗淡入或无蓝底按钮时交替点击标准确认区与下方空白关闭区
                fallback_pt = (
                    COLLECTIBLE_CONFIRM_DEFAULT_POINT
                    if fallback_taps % 2 == 0
                    else COLLECTIBLE_POPUP_DISMISS_POINT
                )
                fallback_taps += 1
                session.tap(fallback_pt, 0.9)
            deadline = min(hard_deadline, max(deadline, time.monotonic() + 2.5))

        if time.monotonic() >= hard_deadline:
            logger.warning(f'收集品 {action.label} 弹窗清理达到上限时间，结束当前等待。')
            return ('reward_popup' if saw_reward else 'none'), None
        session.pause(0.45)
        cur_field = session.capture_field()


def _read_progress_safe(session, field) -> Optional[Tuple[int, int]]:
    """读取当前紧凑小地图右下角收集品进度并同步状态机。"""
    reader = getattr(session.owner, 'chapter_ocr', None)
    if reader is None:
        return None
    expected_total = len(session.world.items) if session.world.items else None
    prog = read_minimap_relic_progress(field, reader, expected_total=expected_total)
    if prog is not None:
        session.state.record_collectible_progress(prog[0], prog[1])
    return prog


def _collectible_probe_xyz(
    raw_xyz: Sequence[float],
    target_xyz: Sequence[float],
    squad_xyz: Optional[Sequence[float]],
    step_index: int,
) -> Optional[Tuple[float, float, float]]:
    """生成第 `step_index`（0-based）次收集品贴近微调的 3D 地面落点。

    部分遗失物元数据存在负高度（如 y=-0.6 埋在地面下），直接按原始 y 投影到屏幕会向画面下方偏移，
    反而把小队往远离点位的方向点走；因此贴近投影统一压平至当前可行走地面高度 `ground_y`，
    并在后续尝试沿接近方向及切向做小幅探步以踩进岩缝/路缘触发半径。
    """
    ground_y = float(squad_xyz[1]) if squad_xyz is not None else float(target_xyz[1])
    rx, rz = float(raw_xyz[0]), float(raw_xyz[2])
    tx, tz = float(target_xyz[0]), float(target_xyz[2])
    sx = float(squad_xyz[0]) if squad_xyz is not None else tx
    sz = float(squad_xyz[2]) if squad_xyz is not None else tz

    dx, dz = rx - sx, rz - sz
    horiz = float(np.hypot(dx, dz))
    if horiz > 4.8:
        return None

    if step_index == 0:
        return (rx, ground_y, rz)

    if horiz >= 0.2:
        ux, uz = dx / horiz, dz / horiz
    else:
        ux, uz = 0.0, 1.0

    if step_index == 1:
        # 沿小队->遗失物方向额外前推 0.9u，越过小队碰撞半径压进岩缝或路边
        return (rx + ux * 0.9, ground_y, rz + uz * 0.9)

    if step_index == 2:
        # 若投影可走点与原始点有明显偏移则补踩可走点，否则做切向小幅探步
        if float(np.hypot(tx - rx, tz - rz)) >= 0.35:
            return (tx, ground_y, tz)
        return (rx - uz * 0.9, ground_y, rz + ux * 0.9)
    return None


def collect_item(session, navigator: Navigator, action: PlannedAction, obs: FrameObservation) -> FrameObservation:
    """导航至野外收集品 3D 位置并执行多步到位 + 三级验证拾取（计数递增/弹窗/光点消失 -> 确定收集）。"""
    assert action.path is not None and action.target_xyz is not None
    raw_xyz = action.raw_target_xyz or action.target_xyz
    portal_avoid_points = collectible_nearby_portal_positions(session.world, raw_xyz)
    logger.info(
        f'前往收集品 {action.label}（3D 距离 {action.path.distance:.1f}'
        f'{f"，紧邻 EX {action.near_ex_label}" if action.near_ex_label else ""}'
        f'{"，绕行邻近电梯" if portal_avoid_points else ""}）'
    )

    before_field = session.capture_field()
    before_prog = _read_progress_safe(session, before_field)
    if session.state.is_collectible_chapter_satisfied():
        logger.info('出发前复核小地图计数已满额，提前结束本章收集。')
        session.sync_collectible_store()
        return obs

    try:
        outcome = navigator.move_along_path(
            action.path,
            obs,
            arrival_tol=2.4,
            stop_on_battle=True,
            additional_avoid_points=portal_avoid_points,
            additional_avoid_radius=COLLECTIBLE_PORTAL_AVOID_RADIUS if portal_avoid_points else 0.0,
        )
    except SceneRequired:
        # 途经触发剧情或奖励弹窗，先尝试就地清理非战斗弹窗；若是换章/解锁/已知非野外页则交回上层
        cur_field = session.capture_field()
        controller = getattr(session.owner, 'scene_controller', None)
        if controller is not None and controller.is_known_nonfield(cur_field):
            raise
        event, battle_obs = _handle_collectible_popup_or_battle(session, action, cur_field, wait_seconds=1.5)
        if event == 'nonfield':
            raise
        if event == 'battle_cleared' and battle_obs is not None:
            return battle_obs
        if event == 'ex_hit':
            session.sync_collectible_store()
        after_field = session.capture_field()
        if minimap_state(after_field) != 'compact':
            raise
        if controller is not None and not controller.resume_field(after_field):
            raise
        if event == 'ex_hit':
            return session.relocalize_after_transition()
        new_obs = session.relocalize_after_transition()
        after_field = session.capture_field()
        after_prog = _read_progress_safe(session, after_field)
        counter_increased = bool(
            before_prog is not None
            and after_prog is not None
            and after_prog[0] > before_prog[0]
        )
        if counter_increased:
            session.state.mark_item_collected(
                action.target_id,
                f'转场前后小地图计数由 {before_prog[0]}/{before_prog[1]} 增至 {after_prog[0]}/{after_prog[1]} 确认拾取',
                confirmed_now=True,
            )
        elif event == 'reward_popup':
            session.state.mark_item_collected(action.target_id, '触发拾取弹窗确认已收集', confirmed_now=True)
        session.sync_collectible_store()
        return new_obs

    cur_obs = outcome.observation or obs
    cur_field = session.capture_field()

    # 1. 途中触发战斗弹窗：EX 直接关闭并计次，普通怪自动打掉
    if outcome.status == 'triggered_battle' or session.battle_popup_visible(cur_field):
        event, battle_obs = _handle_collectible_popup_or_battle(session, action, cur_field, wait_seconds=0.8)
        if event == 'nonfield':
            session.raise_if_nonfield(session.capture_field())
            raise SceneRequired('收集品交互途中进入非野外场景，交由上层场景接管。')
        if event == 'battle_cleared' and battle_obs is not None:
            return battle_obs
        session.sync_collectible_store()
        return session.relocalize_after_transition()

    # 2. 门/翻转电梯自愈触发：不计收集品失败，下一轮自动踩机关或换方向重规划
    if outcome.status == 'blocked':
        return cur_obs

    # 3. 局部定位失败（疑似旋转地图）或地形持续卡阻：记录清晰原因，不触发整章重启
    if outcome.status != 'arrived':
        reason = (
            '局部定位失败（疑似地图旋转区域）'
            if outcome.status == 'lost'
            else f'导航未到位（{outcome.reason or outcome.status}）'
        )
        session.state.mark_item_failed(action.target_id, reason)
        logger.warning(f'收集品 {action.label} 未能到达：{reason}。')
        session.sync_collectible_store()
        return cur_obs

    # 4. 已到达目标附近：循环执行“贴近唤出收集光点 -> 点击光点拾取 -> 处理 HIDDEN REWARD 弹窗”
    # 实机中常在贴近一步后才弹出放大镜提示，因此贴近（最多 3 次）后必须重新观测并点击新出现的光点（最多 3 次）。
    had_indicator = False
    saw_reward_popup = False
    probe_idx = 0
    fine_clicks = 0
    waited_idle = False
    indicator_clicks = 0
    after_prog = before_prog

    for _ in range(MAX_APPROACH_RETRIES * 2 + 2):
        ind_uv = _find_nearby_collectible_indicator(session, raw_xyz, cur_obs)
        if ind_uv is not None and indicator_clicks < MAX_APPROACH_RETRIES:
            had_indicator = True
            indicator_clicks += 1
            logger.info(
                f'收集品 {action.label} 检到收集提示光点（第 {indicator_clicks}/{MAX_APPROACH_RETRIES} 次），'
                f'点击 ({ind_uv[0]:.0f}, {ind_uv[1]:.0f}) 拾取。'
            )
            session.click_client(ind_uv[0], ind_uv[1])
            session.pause(0.85)
            cur_field = session.capture_field()
            event, battle_obs = _handle_collectible_popup_or_battle(session, action, cur_field, wait_seconds=2.2)
            if event == 'nonfield':
                session.raise_if_nonfield(session.capture_field())
                raise SceneRequired('收集品拾取途中进入非野外场景，交由上层场景接管。')
            if event == 'ex_hit':
                session.sync_collectible_store()
                return session.relocalize_after_transition()
            if event == 'battle_cleared' and battle_obs is not None:
                return battle_obs
            if event == 'reward_popup':
                saw_reward_popup = True

            cur_field = session.capture_field()
            after_prog = _read_progress_safe(session, cur_field)
            new_obs = session.observe(cur_field, use_warm_start=True)
            if new_obs.accepted:
                session.merge_observation(new_obs, publish=False)
                cur_obs = new_obs
            counter_inc = bool(before_prog is not None and after_prog is not None and after_prog[0] > before_prog[0])
            still_ind = _find_nearby_collectible_indicator(session, raw_xyz, cur_obs) is not None
            if saw_reward_popup or counter_inc or not still_ind:
                break
            continue

        if probe_idx < MAX_APPROACH_RETRIES:
            stepped = False
            if cur_obs.squad_xyz is not None and action.near_ex_label is None and cur_obs.field_camera is not None:
                while probe_idx < MAX_APPROACH_RETRIES:
                    probe_xyz = _collectible_probe_xyz(raw_xyz, action.target_xyz, cur_obs.squad_xyz, probe_idx)
                    probe_idx += 1
                    if probe_xyz is None:
                        break
                    if collectible_nearby_portal_positions(session.world, probe_xyz, radius=3.2):
                        logger.info(
                            f'收集品 {action.label} 第 {probe_idx}/{MAX_APPROACH_RETRIES} 个贴近落点位于电梯交互范围，'
                            '跳过该点并改试下一探步位置。'
                        )
                        continue
                    horiz_dist = float(
                        np.hypot(
                            float(cur_obs.squad_xyz[0]) - float(raw_xyz[0]),
                            float(cur_obs.squad_xyz[2]) - float(raw_xyz[2]),
                        )
                    )
                    uv, _, ok = session.observer.field_cam.world_to_screen(
                        np.asarray(probe_xyz, dtype=np.float64).reshape(1, 3),
                        cur_obs.field_camera,
                    )
                    if ok[0] and _trigger_uv_clickable((float(uv[0, 0]), float(uv[0, 1])), allow_clamped=True):
                        fine_clicks += 1
                        logger.info(
                            f'收集品 {action.label} 尚未弹出光点（水平距 {horiz_dist:.2f}，'
                            f'第 {fine_clicks}/{MAX_APPROACH_RETRIES} 次贴近），'
                            f'点击 ({float(uv[0, 0]):.0f}, {float(uv[0, 1]):.0f}) 进一步贴近。'
                        )
                        session.click_client(float(uv[0, 0]), float(uv[0, 1]))
                        stepped = True
                        session.pause(1.15)
                        break
            if not stepped:
                # 紧邻 EX/电梯不便前移或落点不可点击时，仅原地短等复核一次，避免空等 3 轮
                if waited_idle:
                    break
                waited_idle = True
                session.pause(0.55)

            cur_field = session.capture_field()
            event, battle_obs = _handle_collectible_popup_or_battle(session, action, cur_field, wait_seconds=0.8)
            if event == 'nonfield':
                session.raise_if_nonfield(session.capture_field())
                raise SceneRequired('收集品贴近途中进入非野外场景，交由上层场景接管。')
            if event == 'ex_hit':
                session.sync_collectible_store()
                return session.relocalize_after_transition()
            if event == 'battle_cleared' and battle_obs is not None:
                return battle_obs
            if event == 'reward_popup':
                saw_reward_popup = True
                cur_field = session.capture_field()
                after_prog = _read_progress_safe(session, cur_field)
                new_obs = session.observe(cur_field, use_warm_start=True)
                if new_obs.accepted:
                    session.merge_observation(new_obs, publish=False)
                    cur_obs = new_obs
                break

            cur_field = session.capture_field()
            after_prog = _read_progress_safe(session, cur_field)
            new_obs = session.observe(cur_field, use_warm_start=True)
            if new_obs.accepted:
                session.merge_observation(new_obs, publish=False)
                cur_obs = new_obs
            continue

        break

    # 5. 回到紧凑野外后核对小地图计数变化与光点是否消失，给出三级结论
    if after_prog is None:
        after_field = session.capture_field()
        after_prog = _read_progress_safe(session, after_field)
    counter_increased = bool(
        before_prog is not None
        and after_prog is not None
        and after_prog[0] > before_prog[0]
    )
    indicator_still_present = _find_nearby_collectible_indicator(session, raw_xyz, cur_obs) is not None

    if counter_increased:
        session.state.mark_item_collected(
            action.target_id,
            f'小地图计数由 {before_prog[0]}/{before_prog[1]} 增至 {after_prog[0]}/{after_prog[1]} 确认拾取',
            confirmed_now=True,
        )
        logger.info(f'收集品 {action.label} 确定已收集（计数 {before_prog[0]} -> {after_prog[0]}/{after_prog[1]}）。')
    elif saw_reward_popup:
        session.state.mark_item_collected(action.target_id, '触发拾取奖励弹窗确认已收集', confirmed_now=True)
        logger.info(f'收集品 {action.label} 确定已收集（拾取弹窗确认）。')
    elif had_indicator and not indicator_still_present:
        session.state.mark_item_collected(action.target_id, '交互后收集光点消失确认已收集', confirmed_now=True)
        logger.info(f'收集品 {action.label} 确定已收集（收集光点已消失）。')
    elif had_indicator and indicator_still_present:
        session.state.mark_item_failed(action.target_id, '点击收集光点后提示仍未消失')
        logger.warning(f'收集品 {action.label} 点击光点后仍存在，记一次重试。')
    elif session.state.can_be_likely_collected():
        session.state.mark_item_likely_collected(action.target_id, '已到位且视野无收集光点与弹窗，疑似此前已收集')
        logger.info(f'收集品 {action.label} 标记为可能已收集（已到位无提示）。')
    else:
        prog_text = f'{after_prog[0]}/{after_prog[1]}' if after_prog is not None else '未知'
        reason = f'章节计数 {prog_text} 表明尚未收集，但到位贴近 {fine_clicks} 次未触发拾取提示'
        session.state.mark_item_status(action.target_id, 'unreachable', reason)
        logger.warning(f'收集品 {action.label} 标记为不可达/待补漏（{reason}）。')

    session.state.reconcile_likely_collectibles()
    session.sync_collectible_store()
    return cur_obs


def _reachable_combat_stages(session, squad_xyz) -> list:
    """返回当前已开放门与已通电电梯下、可直接交战的存活目标列表，避免门后高分区活怪打断侦察。"""
    alive = session.state.alive_combat_stages()
    if not alive:
        return []
    boss_ok = session.state.boss_ready()
    candidates = [st for st in alive if not st.is_boss or boss_ok]
    if not candidates:
        return []
    closed_doors = session.state.blocking_doors()
    active_portals = session.state.active_portal_sets()
    reach_idx = session.world.navmesh.reachable_indices(
        squad_xyz,
        [st.pos for st in candidates],
        closed_doors=closed_doors,
        portal_pairs=active_portals,
    )
    return [candidates[i] for i in range(len(candidates)) if i in reach_idx]


def _has_route_ready_combat_target(session, squad_xyz, cur_stage_id: Optional[int]) -> int:
    """判断当前是否已发现足以提前结束本站侦察的可达存活目标数量。

    若本次侦察定点指向静态路线中的某一前序主线关卡（cur_stage_id），只有发现路线序不晚于
    该目标的可达活怪（或该目标自身已确认存活）时才提前中止本站拖屏，防止远处后序活怪打断前序侦察。
    """
    reachable = _reachable_combat_stages(session, squad_xyz)
    if not reachable:
        return 0
    route = session.world.route
    if cur_stage_id is None or route is None or cur_stage_id not in route.stage_order:
        return len(reachable)
    cur_key = (route.stage_zone.get(cur_stage_id, 0), route.stage_order[cur_stage_id])
    matched = [
        st for st in reachable
        if st.stage_id == cur_stage_id
        or (route.stage_zone.get(st.stage_id, 0), route.stage_order.get(st.stage_id, 10**9)) <= cur_key
    ]
    return len(matched)


def scout_target(session, action: PlannedAction, obs: FrameObservation) -> FrameObservation:
    """单次展开小地图连续侦察多个未观测关卡（前向优先），发现符合路线序的可达存活目标立即收起执行。"""
    assert action.target_xyz is not None
    squad_xyz = (
        obs.squad_xyz
        if obs.squad_xyz is not None
        else (session.state.last_squad_xyz or action.target_xyz)
    )
    pan = session.navigator.pan
    session.win.reset_minimap(expanded=True, reset=True)
    session.observer.reset_tracking()

    cur_stage_id = action.stage_id
    cur_label = action.label
    cur_xyz = action.target_xyz
    visited_ids = set()
    total_pans = 0
    stages_done = 0
    first_obs = True

    try:
        while stages_done < MAX_SCOUT_STAGES:
            logger.info(
                f'展开连扫第 {stages_done + 1} 站：目标 {cur_label}'
                f'（3D {np.round(cur_xyz, 1).tolist()}）'
            )
            stage_pans = 0
            covered = False
            pan_stalled = False
            stalled_pans = 0
            prev_root = None
            last_root = None
            last_dist_xz = float('inf')

            while stage_pans <= MAX_SCOUT_PANS_PER_STAGE:
                field = session.capture_field()
                exp_obs = session.observe(field, use_warm_start=(not first_obs))
                first_obs = False
                if not (exp_obs.accepted and exp_obs.localization is not None and exp_obs.localization.root_xyz is not None):
                    break
                session.merge_observation(exp_obs)
                last_root = exp_obs.localization.root_xyz
                last_dist_xz = float(np.hypot(last_root[0] - cur_xyz[0], last_root[2] - cur_xyz[2]))

                if stage_pans > 0 and prev_root is not None:
                    moved_xz = float(np.hypot(last_root[0] - prev_root[0], last_root[2] - prev_root[2]))
                    if moved_xz < SCOUT_PAN_STALL_WORLD:
                        stalled_pans += 1
                    else:
                        stalled_pans = 0

                # 仅在发现不晚于本站路线序的可达活怪时提前结束本站拖屏，避免后序活怪打断前序侦察
                ready_count = _has_route_ready_combat_target(session, squad_xyz, cur_stage_id)
                if ready_count > 0:
                    logger.info(
                        f'展开连扫已发现 {ready_count} 个路线序匹配的可达存活目标，立即收起小地图前往执行。'
                    )
                    covered = True
                    break

                if (cur_stage_id is not None and cur_stage_id in exp_obs.visible_stage_ids) or last_dist_xz <= 12.0:
                    logger.info(f'展开连扫已覆盖 {cur_label}（本站拖拽 {stage_pans} 次），补采一帧复核阴性状态。')
                    session.pause(0.35)
                    confirm_obs = session.observe(session.capture_field(), use_warm_start=True)
                    if confirm_obs.accepted:
                        session.merge_observation(confirm_obs)
                    covered = True
                    break

                if stalled_pans >= MAX_SCOUT_STALL_PANS:
                    pan_stalled = True
                    break

                if stage_pans >= MAX_SCOUT_PANS_PER_STAGE or total_pans >= MAX_SCOUT_TOTAL_PANS:
                    break
                prev_root = last_root
                p1, p2 = pan.compute_expanded_pan(last_root, cur_xyz)
                session.drag_client(p1, p2, speed=1.2)
                session.pause(0.55)
                stage_pans += 1
                total_pans += 1

            # 仅在真正覆盖目标，或定位正常但本站耗尽拖屏上限/抵边停滞时标记跳过，避免反复开关小地图死循环
            if cur_stage_id is not None and covered:
                session.state.scouted_stages.add(cur_stage_id)
                session.state.pan_unreachable_scout_stages.discard(cur_stage_id)
            elif (
                cur_stage_id is not None
                and last_root is not None
                and (stage_pans >= MAX_SCOUT_PANS_PER_STAGE or pan_stalled)
            ):
                reason = '视角已抵边界' if pan_stalled else f'已达单站拖屏上限 {stage_pans} 次'
                logger.warning(
                    f'展开连扫未能覆盖 {cur_label}（{reason}，最近距离 {last_dist_xz:.1f}），'
                    f'暂跳过本次侦察并继续推进。'
                )
                session.state.mark_stage_scout_unreachable(cur_stage_id)
            if cur_stage_id is not None:
                visited_ids.add(cur_stage_id)
            stages_done += 1

            if (
                _has_route_ready_combat_target(session, squad_xyz, cur_stage_id) > 0
                or not covered
                or last_root is None
                or total_pans >= MAX_SCOUT_TOTAL_PANS
            ):
                break

            next_target = choose_scout_target(
                session.state,
                squad_xyz,
                view_xyz=last_root,
                exclude_ids=visited_ids,
            )
            if next_target is None:
                break
            cur_stage_id = next_target.stage_id
            cur_label = next_target.label
            cur_xyz = next_target.world_xyz
    finally:
        session.win.reset_minimap(expanded=False, reset=False)
        session.observer.reset_tracking()

    field = session.capture_field()
    back_obs = session.observe(field, use_warm_start=False)
    if back_obs.accepted:
        session.merge_observation(back_obs)
        return back_obs
    return obs
