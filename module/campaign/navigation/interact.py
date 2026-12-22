"""基于游戏真值 3D 实体的高层交互动作：交战、踩机关解封、拾取收集品与定点展开侦察。"""

from typing import Optional

import numpy as np

from module.campaign.navigation.camera_pan import CameraPan, FIELD_SAFE_BOUNDS, inside_bounds
from module.campaign.navigation.navigator import Navigator
from module.campaign.noncombat import SceneRequired
from module.campaign.planning.planner import PlannedAction
from module.campaign.planning.scout import choose_scout_target
from module.campaign.vision.observer import FrameObservation
from module.logger import logger

MAX_BATTLE_RETRIES = 2
# 踩机关步行到位与最终 3D 确认半径（世界单位）：不依赖 YOLO 猜 off/on，纯以小队 3D 坐标踩中为准
TRIGGER_ARRIVAL_TOL = 1.5
TRIGGER_CONFIRM_RADIUS = 1.8
# 单次展开小地图连扫最多连续核验的未观测目标集群数与总拖拽步数
MAX_SCOUT_CLUSTERS = 5
MAX_SCOUT_TOTAL_PANS = 10
MAX_SCOUT_PANS_PER_CLUSTER = 4


class BattleFailed(RuntimeError):
    """连续战败达到重试上限，立即停止交人工处理（不触发主页重启）。"""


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
        session.state.mark_stage_engaged(action.stage_id)
        won = session.run_battle_loop(max_retries=MAX_BATTLE_RETRIES)
        if not won:
            raise BattleFailed(f'关卡 {action.label}（{action.stage_id}）战败达到上限，停止自动推图。')
        spawned = session.state.mark_stage_cleared(action.stage_id)
        if spawned:
            logger.info(f'关卡 {action.label} 已清，唤醒后续波次 {len(spawned)} 个：{", ".join(spawned[:6])}')
        session.observer.reset_tracking()
        return session.relocalize_after_transition()

    if outcome.status == 'arrived' and cur_obs.field_camera is not None and action.target_xyz is not None:
        # 已走到附近但未自动弹战斗窗时，先确保落点在安全点击区内再补点一次敌人 3D 坐标
        click_uv, cur_obs = navigator._bring_into_view(action.target_xyz, cur_obs)
        if click_uv is not None:
            session.click_client(click_uv[0], click_uv[1])
            session.pause(1.2)
            field = session.capture_field()
            if session.battle_popup_visible(field):
                session.state.mark_stage_engaged(action.stage_id)
                won = session.run_battle_loop(max_retries=MAX_BATTLE_RETRIES)
                if not won:
                    raise BattleFailed(f'关卡 {action.label}（{action.stage_id}）战败达到上限。')
                spawned = session.state.mark_stage_cleared(action.stage_id)
                if spawned:
                    logger.info(f'关卡 {action.label} 已清，唤醒后续波次 {len(spawned)} 个：{", ".join(spawned[:6])}')
                session.observer.reset_tracking()
                return session.relocalize_after_transition()

    if outcome.status != 'blocked':
        session.state.mark_stage_failed(action.stage_id)
        logger.warning(f'前往敌人 {action.label} 未能触发战斗（状态 {outcome.status}，原因 {outcome.reason}）。')
    return cur_obs


def _observed_trigger_click(trigger_id: str, obs: FrameObservation) -> Optional[tuple]:
    """若本帧主场景检出对应机关且落点安全，返回实测检测框中心用于最后一步精准踩踏。"""
    for trig in obs.triggers:
        if trig.trigger_id == trigger_id and inside_bounds(trig.screen_uv, FIELD_SAFE_BOUNDS):
            return (float(trig.screen_uv[0]), float(trig.screen_uv[1]))
    return None


def activate_trigger(session, navigator: Navigator, action: PlannedAction, obs: FrameObservation) -> FrameObservation:
    """导航踩踏指定地面机关（不依赖 YOLO 判 off/on，纯以小队 3D 坐标踩中中心半径确认）。"""
    assert action.path is not None and action.target_xyz is not None
    logger.info(f'前往地面机关 {action.label}（解锁 {action.blocking_door_id}，距离 {action.path.distance:.1f}）')
    outcome = navigator.move_along_path(
        action.path, obs, arrival_tol=TRIGGER_ARRIVAL_TOL, stop_on_battle=True
    )
    cur_obs = outcome.observation or obs

    # 踩机关途中若撞到拦路小怪触发战斗，先正常打完，不误判机关失败也不提前标已踩
    if outcome.status == 'triggered_battle' or session.battle_popup_visible(session.capture_field()):
        won = session.run_battle_loop(max_retries=MAX_BATTLE_RETRIES)
        if not won:
            raise BattleFailed(f'前往机关 {action.label} 途中遇敌战败达到上限，停止自动推图。')
        session.observer.reset_tracking()
        return session.relocalize_after_transition()

    trig_arr = np.asarray(action.target_xyz, dtype=np.float64)
    dist = (
        float(np.linalg.norm(np.asarray(cur_obs.squad_xyz, dtype=np.float64) - trig_arr))
        if cur_obs.squad_xyz is not None else float('inf')
    )

    # 若停在机关边缘（1.8u ~ 5.5u），再精准补点一次机关中心确保小队真正踩上按钮
    if outcome.status != 'blocked' and TRIGGER_CONFIRM_RADIUS < dist <= 5.5:
        click_uv = _observed_trigger_click(action.target_id, cur_obs)
        if click_uv is None:
            click_uv, cur_obs = navigator._bring_into_view(action.target_xyz, cur_obs)
        if click_uv is not None:
            logger.info(f'机关 {action.label} 距中心 {dist:.1f}，补点精准落点 ({click_uv[0]:.0f}, {click_uv[1]:.0f}) 踩实。')
            session.click_client(click_uv[0], click_uv[1])
            wait_state, new_obs = navigator._wait_settled(
                expected_root=cur_obs.localization.root_xyz if cur_obs.localization else None,
                timeout=4.5,
                stop_on_battle=True,
            )
            if wait_state == 'triggered_battle':
                won = session.run_battle_loop(max_retries=MAX_BATTLE_RETRIES)
                if not won:
                    raise BattleFailed(f'补踩机关 {action.label} 时遇敌战败达到上限，停止自动推图。')
                session.observer.reset_tracking()
                return session.relocalize_after_transition()
            if new_obs is not None and new_obs.accepted and new_obs.squad_xyz is not None:
                cur_obs = new_obs
                dist = float(np.linalg.norm(np.asarray(cur_obs.squad_xyz, dtype=np.float64) - trig_arr))

    if dist <= TRIGGER_CONFIRM_RADIUS:
        session.pause(0.8)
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


def _count_reachable_combat_stages(session, squad_xyz) -> int:
    """统计当前已开放门与已通电电梯下、可直接交战的存活目标数量，避免门后高分区活怪打断侦察。"""
    alive = session.state.alive_combat_stages()
    if not alive:
        return 0
    boss_ok = session.state.boss_ready()
    closed_doors = session.state.blocking_doors()
    active_portals = session.state.active_portal_sets()
    count = 0
    for st in alive:
        if st.is_boss and not boss_ok:
            continue
        if session.world.navmesh.find_path(
            squad_xyz,
            st.pos,
            closed_doors=closed_doors,
            portal_pairs=active_portals,
        ) is not None:
            count += 1
    return count


def scout_target(session, action: PlannedAction, obs: FrameObservation) -> FrameObservation:
    """单次展开小地图连续侦察多个未观测关卡（前向优先），一旦发现当前可达的存活目标立即收起执行。"""
    assert action.target_xyz is not None
    squad_xyz = (
        obs.squad_xyz
        if obs.squad_xyz is not None
        else (session.state.last_squad_xyz or action.target_xyz)
    )
    pan = CameraPan(session.observer.field_cam, session.observer.mm_cam)
    session.win.reset_minimap(expanded=True, reset=True)
    session.observer.reset_tracking()

    cur_stage_id = action.stage_id
    cur_label = action.label
    cur_xyz = action.target_xyz
    visited_ids = set()
    total_pans = 0
    clusters_done = 0
    first_obs = True

    try:
        while clusters_done < MAX_SCOUT_CLUSTERS and total_pans <= MAX_SCOUT_TOTAL_PANS:
            logger.info(
                f'展开连扫第 {clusters_done + 1} 站：目标 {cur_label}'
                f'（3D {np.round(cur_xyz, 1).tolist()}）'
            )
            cluster_pans = 0
            covered = False
            last_root = None

            while cluster_pans <= MAX_SCOUT_PANS_PER_CLUSTER and total_pans <= MAX_SCOUT_TOTAL_PANS:
                field = session.capture_field()
                exp_obs = session.observe(field, use_warm_start=(not first_obs))
                first_obs = False
                if not (exp_obs.accepted and exp_obs.localization is not None and exp_obs.localization.root_xyz is not None):
                    break
                session.merge_observation(exp_obs)
                last_root = exp_obs.localization.root_xyz

                # 仅在发现当前可达且可打的存活目标时才提前结束连扫，避免门后未解锁分区活怪打断侦察
                reachable_count = _count_reachable_combat_stages(session, squad_xyz)
                if reachable_count > 0:
                    logger.info(
                        f'展开连扫已发现 {reachable_count} 个可达存活目标，立即收起小地图前往执行。'
                    )
                    covered = True
                    break

                dist_xz = float(np.hypot(last_root[0] - cur_xyz[0], last_root[2] - cur_xyz[2]))
                if (cur_stage_id is not None and cur_stage_id in exp_obs.visible_stage_ids) or dist_xz <= 12.0:
                    logger.info(f'展开连扫已覆盖 {cur_label}（本站拖拽 {cluster_pans} 次），补采一帧复核阴性状态。')
                    session.pause(0.35)
                    confirm_obs = session.observe(session.capture_field(), use_warm_start=True)
                    if confirm_obs.accepted:
                        session.merge_observation(confirm_obs)
                    covered = True
                    break

                if cluster_pans >= MAX_SCOUT_PANS_PER_CLUSTER or total_pans >= MAX_SCOUT_TOTAL_PANS:
                    break
                p1, p2 = pan.compute_expanded_pan(last_root, cur_xyz)
                session.drag_client(p1, p2, speed=1.2)
                session.pause(0.9)
                cluster_pans += 1
                total_pans += 1

            # 仅在真正覆盖目标后才写入 scouted_clusters，避免定位失败导致跳过侦察
            if cur_stage_id is not None and covered:
                session.state.scouted_clusters.add(cur_stage_id)
            if cur_stage_id is not None:
                visited_ids.add(cur_stage_id)
            clusters_done += 1

            if _count_reachable_combat_stages(session, squad_xyz) > 0 or not covered or last_root is None:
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
