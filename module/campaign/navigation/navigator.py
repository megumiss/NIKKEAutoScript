"""3D NavMesh 步进导航器：沿 3D 路点精确点击走位、安全拖屏与传送门跳转。"""

from dataclasses import dataclass
import time
from typing import Optional, Sequence, Tuple

import numpy as np

from module.campaign.navigation.camera_pan import CameraPan, FIELD_SAFE_BOUNDS, inside_bounds
from module.campaign.vision import battle
from module.campaign.vision.observer import FrameObservation
from module.campaign.world.navmesh import NavPath
from module.logger import logger

# 单步点击前进的目标距离区间（世界单位）：实测 8~14 世界单位一点击即可稳定直达
STEP_MAX_WORLD = 14.0
# 到达目标点的 3D 判定半径（世界单位）
ARRIVAL_TOL_WORLD = 2.6
# 步进途经中间路点的宽松通过半径
WAYPOINT_TOL_WORLD = 3.5
# 判定小队已停稳的相邻帧位移门槛（世界单位）
SETTLE_DELTA_WORLD = 0.45
# 点击避开小队脚下的最小像素距离（防游戏视为原地无效点击）
MIN_CLICK_FROM_SQUAD_PX = 18.0
# 最多连续无位移步数，超出判定受阻/卡死
MAX_STALL_STEPS = 3


@dataclass(frozen=True)
class MoveOutcome:
    """一次 3D 导航移动尝试的结束状态。"""

    status: str                                 # 'arrived' | 'triggered_battle' | 'blocked' | 'stalled' | 'lost'
    observation: Optional[FrameObservation]
    distance_remaining: Optional[float] = None
    steps_taken: int = 0
    reason: str = ''


def _pick_step_point(points: Sequence[Tuple[float, float, float]], squad_xyz: np.ndarray, max_step: float) -> Tuple[float, float, float]:
    """将小队投影到折线最近分段，再严格沿剩余前方折线截取不超过 max_step 的落点。"""
    if len(points) == 1:
        return points[0]
    pts = [np.asarray(p, dtype=np.float64) for p in points]
    sq = np.asarray(squad_xyz, dtype=np.float64)

    # 找到小队在折线各段上的最近投影，丢弃已经走过的后方路段，避免来回折返
    best_dist2 = float('inf')
    best_seg = 0
    best_proj = pts[0]
    for i in range(len(pts) - 1):
        a, b = pts[i], pts[i + 1]
        ab = b - a
        ab2 = float(np.dot(ab, ab))
        t = 0.0 if ab2 < 1e-9 else float(np.clip(np.dot(sq - a, ab) / ab2, 0.0, 1.0))
        proj = a + ab * t
        d2 = float(np.dot(sq - proj, sq - proj))
        if d2 <= best_dist2:
            best_dist2 = d2
            best_seg = i
            best_proj = proj

    acc = 0.0
    prev = best_proj
    for cur in pts[best_seg + 1:]:
        seg = float(np.linalg.norm(cur - prev))
        if acc + seg >= max_step and seg > 1e-6:
            ratio = (max_step - acc) / seg
            interp = prev + (cur - prev) * ratio
            return (float(interp[0]), float(interp[1]), float(interp[2]))
        acc += seg
        prev = cur
    return points[-1]


class Navigator:
    """执行 3D NavPath（含步行段与传送门段）的闭环移动引擎。"""

    def __init__(self, session):
        self.session = session
        self.observer = session.observer
        self.pan = CameraPan(self.observer.field_cam, self.observer.mm_cam)

    def _wait_settled(
        self,
        expected_root: Optional[Sequence[float]] = None,
        timeout: float = 6.5,
        stop_on_battle: bool = True,
    ) -> Tuple[str, Optional[FrameObservation]]:
        """等待小队停止移动并持续观测；若中途触发战斗弹窗或离开野外立即返回。"""
        t0 = time.monotonic()
        last_sq: Optional[np.ndarray] = None
        stable = 0
        last_obs: Optional[FrameObservation] = None
        warm = expected_root

        while time.monotonic() - t0 < timeout:
            self.session.pause(0.55)
            field = self.session.capture_field()
            if stop_on_battle and self.session.battle_popup_visible(field):
                return 'triggered_battle', last_obs
            if stop_on_battle and not battle.field_visible(field):
                # 战斗准备弹窗淡入约 0.3~0.4s，先短暂复核避免被 raise_if_nonfield 抢走接管
                self.session.pause(0.45)
                field = self.session.capture_field()
                if self.session.battle_popup_visible(field):
                    return 'triggered_battle', last_obs
            self.session.raise_if_nonfield(field)

            obs = self.session.observe(field, expected_root=warm)
            last_obs = obs
            if not obs.accepted or obs.squad_xyz is None:
                continue
            self.session.merge_observation(obs)
            warm = obs.localization.root_xyz
            sq = np.asarray(obs.squad_xyz, dtype=np.float64)
            if last_sq is not None and float(np.linalg.norm(sq - last_sq)) <= SETTLE_DELTA_WORLD:
                stable += 1
                if stable >= 2:
                    return 'settled', obs
            else:
                stable = 0
            last_sq = sq
        return 'timeout', last_obs

    def _bring_into_view(self, target_xyz: Sequence[float], obs: FrameObservation, max_pans: int = 3) -> Tuple[Optional[Tuple[float, float]], FrameObservation]:
        """若目标 3D 坐标落在主画面安全点击区外，用 3D 解析雅可比安全拖屏将其拉入画面。"""
        cur_obs = obs
        for _ in range(max_pans + 1):
            if cur_obs.field_camera is None:
                return None, cur_obs
            uv, _, ok = self.observer.field_cam.world_to_screen(
                np.asarray(target_xyz, dtype=np.float64).reshape(1, 3),
                cur_obs.field_camera,
            )
            if ok[0] and inside_bounds(uv[0], FIELD_SAFE_BOUNDS):
                return (float(uv[0, 0]), float(uv[0, 1])), cur_obs
            p1, p2, exp_dcam = self.pan.compute_scene_drag(
                cur_obs.field_camera, target_xyz, squad_foot=cur_obs.squad_screen_foot
            )
            prev_xz = np.asarray(cur_obs.field_camera.target_xz, dtype=np.float64)
            self.session.drag_client(p1, p2, speed=1.2)
            self.session.pause(0.75)
            field = self.session.capture_field()
            self.session.raise_if_nonfield(field)
            new_obs = self.session.observe(field, use_warm_start=True)
            if new_obs.accepted:
                self.session.merge_observation(new_obs)
                if new_obs.field_camera is not None:
                    act_dcam = np.asarray(new_obs.field_camera.target_xz, dtype=np.float64) - prev_xz
                    self.pan.update_gain(exp_dcam, act_dcam)
                cur_obs = new_obs
        return None, cur_obs

    def move_along_path(
        self,
        path: NavPath,
        initial_obs: FrameObservation,
        *,
        arrival_tol: float = ARRIVAL_TOL_WORLD,
        max_steps: int = 16,
        stop_on_battle: bool = True,
    ) -> MoveOutcome:
        """沿 3D NavPath 执行步进步行与传送门跳转，直到抵达终点、触发战斗或受阻。"""
        obs = initial_obs
        if not obs.accepted or obs.squad_xyz is None:
            return MoveOutcome(status='lost', observation=obs, reason='no_initial_squad')

        goal_xyz = np.asarray(path.points[-1], dtype=np.float64)
        steps = 0
        stalls = 0

        for seg in path.segments:
            if seg.kind == 'portal' and seg.enter_pos is not None and seg.exit_pos is not None:
                # 传送段：点击传送门入口等待 3D 坐标跃迁到出口附近
                outcome = self._cross_portal(seg.enter_pos, seg.exit_pos, obs)
                if outcome.status != 'arrived':
                    return outcome
                obs = outcome.observation
                continue

            # 步行段：分步推进至本段终点
            seg_goal = np.asarray(seg.points[-1], dtype=np.float64)
            is_final_seg = (seg is path.segments[-1])
            seg_tol = arrival_tol if is_final_seg else WAYPOINT_TOL_WORLD

            while steps < max_steps:
                if not obs.accepted or obs.squad_xyz is None:
                    return MoveOutcome(status='lost', observation=obs, steps_taken=steps, reason='lost_localization')
                sq = np.asarray(obs.squad_xyz, dtype=np.float64)
                rem = float(np.linalg.norm(seg_goal - sq))
                if rem <= seg_tol:
                    break

                # 若本帧新发现路径前方有活跃光幕门挡路，立即中止返回让规划器重算（去踩对应机关）
                if self.session.state.blocking_doors():
                    repath = self.session.world.navmesh.find_path(
                        obs.squad_xyz,
                        tuple(float(v) for v in goal_xyz),
                        closed_doors=self.session.state.blocking_doors(),
                        portal_pairs=self.session.world.portal_sets,
                    )
                    if repath is None:
                        return MoveOutcome(status='blocked', observation=obs, distance_remaining=rem,
                                           steps_taken=steps, reason='blocked_by_newly_observed_door')

                step_target = _pick_step_point(seg.points, sq, STEP_MAX_WORLD)
                click_uv, obs = self._bring_into_view(step_target, obs)
                if click_uv is None:
                    return MoveOutcome(status='stalled', observation=obs, distance_remaining=rem,
                                       steps_taken=steps, reason='target_cannot_pan_into_view')

                # 防止点在小队脚下过近被忽略
                if obs.squad_screen_foot is not None:
                    if float(np.hypot(click_uv[0] - obs.squad_screen_foot[0], click_uv[1] - obs.squad_screen_foot[1])) < MIN_CLICK_FROM_SQUAD_PX:
                        break

                steps += 1
                logger.info(
                    f'导航第 {steps} 步：小队 {np.round(sq, 1).tolist()} → '
                    f'路点 {np.round(step_target, 1).tolist()}（余 {rem:.1f}），点击 ({click_uv[0]:.0f}, {click_uv[1]:.0f})'
                )
                self.session.click_client(click_uv[0], click_uv[1])
                wait_state, new_obs = self._wait_settled(
                    expected_root=obs.localization.root_xyz if obs.localization else None,
                    stop_on_battle=stop_on_battle,
                )
                if wait_state == 'triggered_battle':
                    return MoveOutcome(status='triggered_battle', observation=new_obs or obs, steps_taken=steps)
                if new_obs is None or not new_obs.accepted or new_obs.squad_xyz is None:
                    self.observer.reset_tracking()
                    return MoveOutcome(status='lost', observation=new_obs or obs, steps_taken=steps, reason='lost_after_click')

                moved = float(np.linalg.norm(np.asarray(new_obs.squad_xyz) - sq))
                obs = new_obs
                if moved < 0.8:
                    stalls += 1
                    if stalls >= MAX_STALL_STEPS:
                        return MoveOutcome(status='stalled', observation=obs,
                                           distance_remaining=float(np.linalg.norm(goal_xyz - np.asarray(obs.squad_xyz))),
                                           steps_taken=steps, reason='squad_stalled')
                else:
                    stalls = 0

        final_rem = (
            float(np.linalg.norm(goal_xyz - np.asarray(obs.squad_xyz)))
            if obs and obs.squad_xyz is not None else None
        )
        status = 'arrived' if (final_rem is not None and final_rem <= arrival_tol + 1.0) else 'stalled'
        return MoveOutcome(status=status, observation=obs, distance_remaining=final_rem, steps_taken=steps)

    def _cross_portal(
        self,
        enter_pos: Tuple[float, float, float],
        exit_pos: Tuple[float, float, float],
        obs: FrameObservation,
    ) -> MoveOutcome:
        """点击传送门入口并等待小队 3D 坐标跃迁至出口附近（自动禁用 Warm-Start 全局重定位）。"""
        click_uv, obs = self._bring_into_view(enter_pos, obs)
        if click_uv is None:
            return MoveOutcome(status='stalled', observation=obs, reason='portal_not_in_view')

        logger.info(f'通过传送门：点击入口 ({click_uv[0]:.0f}, {click_uv[1]:.0f})，等待传送至 {np.round(exit_pos, 1).tolist()}')
        self.session.click_client(click_uv[0], click_uv[1])
        self.observer.reset_tracking()
        exit_arr = np.asarray(exit_pos, dtype=np.float64)

        for _ in range(8):
            self.session.pause(0.8)
            field = self.session.capture_field()
            self.session.raise_if_nonfield(field)
            new_obs = self.session.observe(field, use_warm_start=False)
            if new_obs.accepted and new_obs.squad_xyz is not None:
                self.session.merge_observation(new_obs)
                if float(np.linalg.norm(np.asarray(new_obs.squad_xyz) - exit_arr)) <= 10.0:
                    return MoveOutcome(status='arrived', observation=new_obs)
                obs = new_obs
        return MoveOutcome(status='stalled', observation=obs, reason='portal_transfer_timeout')
