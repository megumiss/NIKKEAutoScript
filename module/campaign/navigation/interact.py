"""基于游戏真值 3D 实体的高层交互动作：交战、踩机关解封、拾取收集品与定点展开侦察。"""

from typing import Optional, Sequence, Tuple

import numpy as np

from module.campaign.navigation.camera_pan import FIELD_SAFE_BOUNDS, inside_bounds
from module.campaign.navigation.navigator import FIELD_CLAMPED_BOUNDS, Navigator
from module.campaign.noncombat import SceneRequired
from module.campaign.planning.planner import PlannedAction
from module.campaign.planning.scout import choose_scout_target
from module.campaign.vision.frame import is_hud_point
from module.campaign.vision.observer import FrameObservation
from module.logger import logger

MAX_BATTLE_RETRIES = 2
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
        if not (st.is_combat or (st.is_scenario and st.stage_type_name == 'main')):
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
        # 已走到附近但未自动弹战斗窗时，先确保落点在安全点击区内再补点一次敌人 3D 坐标
        click_uv, cur_obs = navigator.bring_into_view(action.target_xyz, cur_obs)
        if click_uv is not None:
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

    # 踩机关途中若撞到拦路小怪触发战斗，先正常打完，不误判机关失败也不提前标已踩
    if outcome.status == 'triggered_battle' or session.battle_popup_visible(session.capture_field()):
        return finish_battle_takeover(
            session,
            fail_message=f'前往机关 {action.label} 途中遇敌战败达到上限，停止自动推图。',
        )

    trig_arr = np.asarray(action.target_xyz, dtype=np.float64)
    dist = (
        float(np.linalg.norm(np.asarray(cur_obs.squad_xyz, dtype=np.float64) - trig_arr))
        if cur_obs.squad_xyz is not None else float('inf')
    )

    # 若停在机关边缘（1.8u ~ 5.5u），再精准补点一次机关中心确保小队真正踩上按钮（优先 YOLO 实测框）
    if outcome.status != 'blocked' and TRIGGER_CONFIRM_RADIUS < dist <= 5.5:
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
        if click_uv is not None:
            logger.info(
                f'机关 {action.label} 距中心 {dist:.1f}，补点精准落点 '
                f'({click_uv[0]:.0f}, {click_uv[1]:.0f}) [{click_source}] 踩实。'
            )
            session.click_client(click_uv[0], click_uv[1])
            wait_state, new_obs = navigator.wait_settled(
                expected_root=cur_obs.localization.root_xyz if cur_obs.localization else None,
                timeout=4.5,
                stop_on_battle=True,
            )
            if wait_state == 'triggered_battle':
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


def collect_item(session, navigator: Navigator, action: PlannedAction, obs: FrameObservation) -> FrameObservation:
    """导航至野外遗物 3D 位置并触发拾取。"""
    assert action.path is not None
    logger.info(f'前往收集品 {action.label}（3D 距离 {action.path.distance:.1f}）')
    outcome = navigator.move_along_path(action.path, obs, arrival_tol=2.2, stop_on_battle=False)
    cur_obs = outcome.observation or obs
    if outcome.status == 'arrived':
        session.pause(1.0)
        session.state.mark_item_collected(action.target_id)
        logger.info(f'收集品 {action.label} 已到位处理。')
    else:
        session.state.mark_item_failed(action.target_id)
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
