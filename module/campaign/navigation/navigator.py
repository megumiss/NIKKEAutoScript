"""3D NavMesh 步进导航器：沿 3D 路点精确点击走位、安全拖屏、传送门跳转与门旁卡阻自愈。"""

from dataclasses import dataclass
import time
from typing import List, Optional, Sequence, Tuple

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
# 步进途经普通中间路点的通过半径
WAYPOINT_TOL_WORLD = 3.5
# 进入传送门/电梯前的步行靠近容差（世界单位）
PORTAL_APPROACH_TOL_WORLD = 2.2
# 判定小队已停稳的相邻帧位移门槛（世界单位）
SETTLE_DELTA_WORLD = 0.45
# 点击避开小队脚下的最小像素距离（防游戏视为原地无效点击）
MIN_CLICK_FROM_SQUAD_PX = 18.0
# 最多连续无位移步数，超出判定受阻/卡死
MAX_STALL_STEPS = 3
# 步行卡阻时用于判定“是否撞上误以为已开的门”的 3D 搜索半径（世界单位）
DOOR_STALL_HEAL_RADIUS = 4.5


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


def _remaining_points(points: Sequence[Tuple[float, float, float]], squad_xyz: np.ndarray) -> List[Tuple[float, float, float]]:
    """截取折线上从小队当前位置向后的剩余前方路点，用于实时撞门检测。"""
    if len(points) <= 1:
        return [tuple(float(v) for v in squad_xyz)] + list(points)
    pts = [np.asarray(p, dtype=np.float64) for p in points]
    sq = np.asarray(squad_xyz, dtype=np.float64)
    best_dist2 = float('inf')
    best_seg = 0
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
    return [tuple(float(v) for v in sq)] + list(points[best_seg + 1:])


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
        """若目标 3D 坐标落在主画面安全点击区外，用 3D 解析雅可比安全拖屏将其拉入画面。

        拖屏后携带 expected_cam_xz 先验观测，避免拖过空白路面无锚点退化为 zero_fit 时镜头回弹至小队坐标而原地空拖。
        """
        cur_obs = obs
        expected_cam_xz: Optional[Tuple[float, float]] = None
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
            next_xz = prev_xz + np.asarray(exp_dcam, dtype=np.float64)
            expected_cam_xz = (float(next_xz[0]), float(next_xz[1]))
            self.session.drag_client(p1, p2, speed=1.2)
            self.session.pause(0.75)
            field = self.session.capture_field()
            self.session.raise_if_nonfield(field)
            new_obs = self.session.observe(
                field,
                use_warm_start=True,
                expected_camera_xz=expected_cam_xz,
            )
            if new_obs.accepted:
                self.session.merge_observation(new_obs)
                if new_obs.field_camera is not None:
                    # 仅在真实锚点拟合成功时更新拖屏增益，避免 zero_fit 先验自喂把增益拉偏
                    if new_obs.field_camera.method != 'zero_fit':
                        act_dcam = np.asarray(new_obs.field_camera.target_xz, dtype=np.float64) - prev_xz
                        self.pan.update_gain(exp_dcam, act_dcam)
                        expected_cam_xz = new_obs.field_camera.target_xz
                cur_obs = new_obs
        return None, cur_obs

    def _try_heal_stalled_door(self, squad_xyz: np.ndarray, step_target: Tuple[float, float, float]) -> Optional[str]:
        """步行连续停滞时，检查前进方向或身旁是否存在标为 open 的门挡路；命中则标回 closed 自愈。"""
        open_doors = [
            self.session.world.door_by_id[did]
            for did, rec in self.session.state.doors.items()
            if rec.status == 'open' and self.session.world.door_by_id[did].bind_trigger_ids
        ]
        if not open_doors:
            return None
        # 优先检查当前小队到落点的连线是否直接穿过某扇标为 open 的门
        hit = self.session.world.navmesh.path_blocked_by_doors(
            [tuple(float(v) for v in squad_xyz), step_target], open_doors
        )
        candidates = hit if hit else [
            d for d in open_doors
            if float(np.linalg.norm(np.asarray(d.pos, dtype=np.float64) - squad_xyz)) <= DOOR_STALL_HEAL_RADIUS
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda d: float(np.linalg.norm(np.asarray(d.pos, dtype=np.float64) - squad_xyz)))
        door = candidates[0]
        self.session.state.mark_door_closed(door.id)
        logger.warning(f'小队在光幕门 {door.game_object} 旁连续停滞，已重新标为关闭并转由规划器去踩对应机关。')
        return door.game_object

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

        for seg_idx, seg in enumerate(path.segments):
            if seg.kind == 'portal' and seg.enter_pos is not None and seg.exit_pos is not None:
                outcome = self._cross_portal(
                    seg.portal_id, seg.enter_pos, seg.exit_pos, obs, stop_on_battle=stop_on_battle
                )
                if outcome.status != 'arrived':
                    return outcome
                obs = outcome.observation
                continue

            # 步行段：若下一段是传送门，收紧靠近容差至 2.2u 确保可直接点击入口
            seg_goal = np.asarray(seg.points[-1], dtype=np.float64)
            is_final_seg = (seg_idx == len(path.segments) - 1)
            next_is_portal = (seg_idx + 1 < len(path.segments) and path.segments[seg_idx + 1].kind == 'portal')
            if is_final_seg:
                seg_tol = arrival_tol
            elif next_is_portal:
                seg_tol = PORTAL_APPROACH_TOL_WORLD
            else:
                seg_tol = WAYPOINT_TOL_WORLD

            while steps < max_steps:
                if not obs.accepted or obs.squad_xyz is None:
                    return MoveOutcome(status='lost', observation=obs, steps_taken=steps, reason='lost_localization')
                sq = np.asarray(obs.squad_xyz, dtype=np.float64)
                rem = float(np.linalg.norm(seg_goal - sq))
                if rem <= seg_tol:
                    break

                # 若当前剩余步行折线直接撞上关闭光幕门，立即中止返回让规划器重算/先踩机关
                closed_doors = self.session.state.blocking_doors()
                if closed_doors:
                    rem_pts = _remaining_points(seg.points, sq)
                    if self.session.world.navmesh.path_blocked_by_doors(rem_pts, closed_doors):
                        return MoveOutcome(
                            status='blocked', observation=obs, distance_remaining=rem,
                            steps_taken=steps, reason='blocked_by_closed_door',
                        )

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
                        healed = self._try_heal_stalled_door(np.asarray(obs.squad_xyz, dtype=np.float64), step_target)
                        if healed is not None:
                            return MoveOutcome(
                                status='blocked', observation=obs,
                                distance_remaining=float(np.linalg.norm(goal_xyz - np.asarray(obs.squad_xyz))),
                                steps_taken=steps, reason=f'stalled_at_door_{healed}',
                            )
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

    def _observed_portal_click(
        self,
        portal_set_id: Optional[str],
        enter_pos: Tuple[float, float, float],
        obs: FrameObservation,
    ) -> Optional[Tuple[float, float]]:
        """优先从本帧实测 obs.portals 中查找该入口底座的安全屏幕坐标，避免相机漂移点偏。"""
        if not obs.portals:
            return None
        target_node_id = None
        if portal_set_id is not None:
            pair = self.session.world.portal_set_by_id.get(portal_set_id)
            if pair is not None:
                e_arr = np.asarray(enter_pos, dtype=np.float64)
                d_en = float(np.linalg.norm(np.asarray(pair.enter_pos, dtype=np.float64) - e_arr))
                d_ex = float(np.linalg.norm(np.asarray(pair.exit_pos, dtype=np.float64) - e_arr))
                target_node_id = pair.enter_id if d_en <= d_ex else pair.exit_id
        for p in obs.portals:
            if target_node_id is not None and p.portal_id != target_node_id:
                continue
            if inside_bounds(p.screen_uv, FIELD_SAFE_BOUNDS):
                return (float(p.screen_uv[0]), float(p.screen_uv[1]))
        return None

    def _cross_portal(
        self,
        portal_set_id: Optional[str],
        enter_pos: Tuple[float, float, float],
        exit_pos: Tuple[float, float, float],
        obs: FrameObservation,
        *,
        stop_on_battle: bool = True,
    ) -> MoveOutcome:
        """点击传送门/电梯入口并按 3D 坐标跃迁验收；支持实测框微调、补点一次与未通电自愈。"""
        enter_arr = np.asarray(enter_pos, dtype=np.float64)
        exit_arr = np.asarray(exit_pos, dtype=np.float64)
        cur_obs = obs

        for attempt in range(1, 3):
            click_uv = self._observed_portal_click(portal_set_id, enter_pos, cur_obs)
            if click_uv is None:
                click_uv, cur_obs = self._bring_into_view(enter_pos, cur_obs)
            if click_uv is None:
                return MoveOutcome(status='stalled', observation=cur_obs, reason='portal_not_in_view')

            logger.info(
                f'通过传送门（第 {attempt}/2 次）：点击入口 ({click_uv[0]:.0f}, {click_uv[1]:.0f})，'
                f'等待跃迁至 {np.round(exit_pos, 1).tolist()}'
            )
            self.session.click_client(click_uv[0], click_uv[1])
            self.observer.reset_tracking()

            for _ in range(4):
                self.session.pause(0.8)
                field = self.session.capture_field()
                if stop_on_battle and self.session.battle_popup_visible(field):
                    return MoveOutcome(status='triggered_battle', observation=cur_obs)
                self.session.raise_if_nonfield(field)
                new_obs = self.session.observe(field, use_warm_start=False)
                if new_obs.accepted and new_obs.squad_xyz is not None:
                    self.session.merge_observation(new_obs)
                    cur_obs = new_obs
                    sq = np.asarray(new_obs.squad_xyz, dtype=np.float64)
                    dist_exit = float(np.linalg.norm(sq - exit_arr))
                    dist_enter = float(np.linalg.norm(sq - enter_arr))
                    if dist_exit <= 10.0 and (dist_enter > 4.0 or dist_exit < dist_enter):
                        logger.info(f'传送门跃迁完成：小队已抵达出口附近 {np.round(sq, 1).tolist()}（距出口 {dist_exit:.1f}）。')
                        return MoveOutcome(status='arrived', observation=new_obs)

        # 若两次点击均未传送且该电梯绑定了地面机关，自动标回 locked 让规划器先去踩绑定机关
        if portal_set_id is not None and self.session.state.mark_portal_locked(portal_set_id):
            logger.warning(f'传送门 {portal_set_id} 两次点击未触发跃迁，已标回未通电状态并重算先踩绑定机关。')
            return MoveOutcome(status='blocked', observation=cur_obs, reason='portal_locked_recheck')
        return MoveOutcome(status='stalled', observation=cur_obs, reason='portal_transfer_timeout')
