"""基于游戏真值 3D 实体的高层交互动作：交战、踩机关解封、拾取收集品与定点展开侦察。"""

import time
from typing import Optional

import numpy as np

from module.campaign.navigation.camera_pan import CameraPan
from module.campaign.navigation.navigator import MoveOutcome, Navigator
from module.campaign.noncombat import SceneRequired
from module.campaign.planning.planner import PlannedAction
from module.campaign.planning.scout import choose_scout_target
from module.campaign.vision.observer import FrameObservation
from module.logger import logger

MAX_BATTLE_RETRIES = 2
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
        # 已走到附近但未自动弹战斗窗时补点一次敌人精确 3D 投影坐标
        uv, _, ok = session.observer.field_cam.world_to_screen(
            np.asarray(action.target_xyz, dtype=np.float64).reshape(1, 3),
            cur_obs.field_camera,
        )
        if ok[0]:
            session.click_client(float(uv[0, 0]), float(uv[0, 1]))
            session.pause(1.2)
            field = session.capture_field()
            if session.battle_popup_visible(field):
                session.state.mark_stage_engaged(action.stage_id)
                won = session.run_battle_loop(max_retries=MAX_BATTLE_RETRIES)
                if not won:
                    raise BattleFailed(f'关卡 {action.label}（{action.stage_id}）战败达到上限。')
                session.state.mark_stage_cleared(action.stage_id)
                session.observer.reset_tracking()
                return session.relocalize_after_transition()

    if outcome.status != 'blocked':
        session.state.mark_stage_failed(action.stage_id)
        logger.warning(f'前往敌人 {action.label} 未能触发战斗（状态 {outcome.status}，原因 {outcome.reason}）。')
    return cur_obs


def activate_trigger(session, navigator: Navigator, action: PlannedAction, obs: FrameObservation) -> FrameObservation:
    """导航踩踏指定地面机关（由 Door.bind_trigger_ids 精确反查）以解封对应光幕门。"""
    assert action.path is not None
    logger.info(f'前往地面机关 {action.label}（解锁光幕 {action.blocking_door_id}，距离 {action.path.distance:.1f}）')
    outcome = navigator.move_along_path(action.path, obs, arrival_tol=2.2, stop_on_battle=False)
    cur_obs = outcome.observation or obs

    if outcome.status == 'arrived':
        # 等待机关触发与光幕解除动画
        session.pause(1.2)
        field = session.capture_field()
        session.raise_if_nonfield(field)
        new_obs = session.observe(field, use_warm_start=True)
        if new_obs.accepted:
            session.merge_observation(new_obs)
            cur_obs = new_obs
        session.state.mark_trigger_activated(action.target_id)
        logger.info(f'已到达并触发地面机关 {action.label}。')
    else:
        session.state.mark_trigger_failed(action.target_id)
        logger.warning(f'未能抵达机关 {action.label}（状态 {outcome.status}）。')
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


def scout_target(session, action: PlannedAction, obs: FrameObservation) -> FrameObservation:
    """单次展开小地图连续侦察多个未观测关卡（前向优先），一旦发现存活目标立即收起执行。"""
    assert action.target_xyz is not None
    squad_xyz = obs.squad_xyz if obs.squad_xyz is not None else action.target_xyz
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

                # 一旦发现任何可打存活目标，立即结束连扫去推进战斗
                if session.state.alive_combat_stages():
                    logger.info(
                        f'展开连扫已发现 {len(session.state.alive_combat_stages())} 个存活目标，立即收起小地图前往执行。'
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

            if cur_stage_id is not None:
                session.state.scouted_clusters.add(cur_stage_id)
                visited_ids.add(cur_stage_id)
            clusters_done += 1

            if session.state.alive_combat_stages() or not covered or last_root is None:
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
