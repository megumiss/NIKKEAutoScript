"""3D NavMesh 步进导航器：沿 3D 路点精确点击走位、安全拖屏、传送门跳转与门旁卡阻自愈。"""

from dataclasses import dataclass
import time
from typing import Callable, List, Optional, Sequence, Tuple

import numpy as np

from module.campaign.navigation.camera_pan import (
    CameraPan,
    EX_ICON_SCREEN_RADIUS_PX,
    FIELD_SAFE_BOUNDS,
    inside_bounds,
    project_world_to_screen,
)
from module.campaign.navigation.recovery import ensure_localized_frame, pan_usable_observation
from module.campaign.planning.planner import EX_AVOID_RADIUS
from module.campaign.vision import battle
from module.campaign.vision.frame import is_hud_point
from module.campaign.vision.observer import FrameObservation
from module.campaign.world.navmesh import NavPath
from module.logger import logger

# 远距直点未产生位移时回退使用的近距中间步长（世界单位）
STEP_FALLBACK_WORLD = 18.0
# 到达目标点的 3D 判定半径（世界单位）
ARRIVAL_TOL_WORLD = 2.6
# 进入传送门/电梯前的步行靠近容差（世界单位）
PORTAL_APPROACH_TOL_WORLD = 2.2
# 判定小队已停稳的相邻帧位移门槛（世界单位）
SETTLE_DELTA_WORLD = 0.45
# 最多连续无位移步数，超出判定受阻/卡死
MAX_STALL_STEPS = 3
# 跨屏拖屏把远距目标拉入视野的最大单次拖屏次数（配合 720px 拖幅可覆盖全图对角 200u+）
MAX_BRING_INTO_VIEW_PANS = 14
# 镜头抵边无法继续拖屏时允许接受的宽松非 HUD 屏幕边界
FIELD_CLAMPED_BOUNDS = (60.0, 90.0, 1716.0, 910.0)
# 步行卡阻时用于判定“是否撞上误以为已开的门”的 3D 搜索半径（世界单位）
DOOR_STALL_HEAL_RADIUS = 4.5
# 实际经过电梯时，ONNX 起终点状态用于直接放行的置信度门槛
PORTAL_ROLE_CONFIRM_CONF = 0.75


@dataclass(frozen=True)
class MoveOutcome:
    """一次 3D 导航移动尝试的结束状态。"""

    status: str                                 # 'arrived' | 'triggered_battle' | 'blocked' | 'stalled' | 'lost'
    observation: Optional[FrameObservation]
    reason: str = ''


def _closest_segment(pts: Sequence[np.ndarray], sq: np.ndarray) -> Tuple[int, np.ndarray]:
    """将小队坐标投影到折线最近分段，返回 (分段下标, 投影点 3D 坐标)。"""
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
    return best_seg, best_proj


def _pick_step_point(points: Sequence[Tuple[float, float, float]], squad_xyz: np.ndarray, max_step: float) -> Tuple[float, float, float]:
    """将小队投影到折线最近分段，再严格沿剩余前方折线截取不超过 max_step 的落点。"""
    if len(points) == 1:
        return points[0]
    pts = [np.asarray(p, dtype=np.float64) for p in points]
    sq = np.asarray(squad_xyz, dtype=np.float64)
    best_seg, best_proj = _closest_segment(pts, sq)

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


def _polyline_length(points: Sequence[Tuple[float, float, float]]) -> float:
    """计算 3D 折线的累计欧氏长度。"""
    if len(points) < 2:
        return 0.0
    arr = np.asarray(points, dtype=np.float64)
    return float(np.linalg.norm(arr[1:] - arr[:-1], axis=1).sum())


def _remaining_points(points: Sequence[Tuple[float, float, float]], squad_xyz: np.ndarray) -> List[Tuple[float, float, float]]:
    """截取折线上从小队当前位置向后的剩余前方路点，用于实时撞门检测。"""
    if len(points) <= 1:
        return [tuple(float(v) for v in squad_xyz)] + list(points)
    pts = [np.asarray(p, dtype=np.float64) for p in points]
    sq = np.asarray(squad_xyz, dtype=np.float64)
    best_seg, _ = _closest_segment(pts, sq)
    return [tuple(float(v) for v in sq)] + list(points[best_seg + 1:])


def _segment_clear_of_points(
    p_start: Sequence[float],
    p_end: Sequence[float],
    avoid_points: Sequence[Sequence[float]],
    clear_radius: float = 0.0,
    avoid_radii: Optional[Sequence[float]] = None,
) -> bool:
    """判断 3D 直线段 p_start -> p_end 是否远离所有避让点（用于决定能否跨屏直点目标而不擦碰 EX/电梯）。

    若起点本身已落在对应缓冲圈内，允许沿远离或切向脱困的线段（不比起点显著更靠近障碍
    且不深踩核心区），避免在障碍附近拒绝全部前向路点而原地卡死。
    """
    if not avoid_points:
        return True
    if avoid_radii is None and clear_radius <= 0.0:
        return True
    a = np.asarray(p_start, dtype=np.float64)
    b = np.asarray(p_end, dtype=np.float64)
    ab_xz = np.array([b[0] - a[0], b[2] - a[2]], dtype=np.float64)
    ab2 = float(np.dot(ab_xz, ab_xz))
    mid_y = 0.5 * (float(a[1]) + float(b[1]))
    for idx, ap in enumerate(avoid_points):
        r_i = float(avoid_radii[idx]) if avoid_radii is not None else float(clear_radius)
        if r_i <= 0.0:
            continue
        p = np.asarray(ap, dtype=np.float64)
        if abs(float(p[1]) - mid_y) > 3.5:
            continue
        t = 0.0 if ab2 < 1e-9 else float(np.clip(
            np.dot(np.array([p[0] - a[0], p[2] - a[2]], dtype=np.float64), ab_xz) / ab2,
            0.0,
            1.0,
        ))
        proj_x = float(a[0]) + float(ab_xz[0]) * t
        proj_z = float(a[2]) + float(ab_xz[1]) * t
        d_min = float(np.hypot(float(p[0]) - proj_x, float(p[2]) - proj_z))
        d_start = float(np.hypot(float(p[0]) - float(a[0]), float(p[2]) - float(a[2])))
        if d_start >= r_i:
            if d_min < r_i:
                return False
        else:
            # 起点已在缓冲圈内：允许不更靠近障碍的脱困步进，禁止往中心切近
            allow_min = max(min(d_start - 0.35, r_i), min(d_start - 0.1, min(4.6, r_i)))
            if d_min < allow_min:
                return False
    return True


def _subpath_near_points(
    pts: Sequence[Sequence[float]],
    avoid_points: Sequence[Sequence[float]],
    radius: float = 0.0,
    avoid_radii: Optional[Sequence[float]] = None,
) -> bool:
    """判断折线 pts 是否存在任何分段进入 avoid_points 的对应影响范围内。"""
    if not avoid_points or len(pts) < 2:
        return False
    if avoid_radii is None and radius <= 0.0:
        return False
    for a, b in zip(pts[:-1], pts[1:]):
        if not _segment_clear_of_points(a, b, avoid_points, radius, avoid_radii=avoid_radii):
            return True
    return False


def _pick_direct_target(
    points: Sequence[Tuple[float, float, float]],
    squad_xyz: np.ndarray,
    avoid_points: Sequence[Sequence[float]] = (),
    avoid_radius: float = 0.0,
    avoid_radii: Optional[Sequence[float]] = None,
) -> Tuple[float, float, float]:
    """跨屏直点选点：优先直接以本段终点为点击目标；若折线绕障且途经 EX/电梯附近则沿绕行拐点分段推进。

    同时过滤与小队脚下重合（< 1.2u）的已抵达中间拐点，避免选中脚下点触发 0 步停滞。
    """
    if len(points) <= 1:
        return points[0]
    sq = np.asarray(squad_xyz, dtype=np.float64)
    raw_rem = _remaining_points(points, sq)
    # 剔除与当前站位过近的中间点（保留终点），防止回退落点贴在脚下
    rem_pts = [raw_rem[0]]
    for pt in raw_rem[1:-1]:
        if float(np.linalg.norm(np.asarray(pt, dtype=np.float64) - sq)) >= 1.2:
            rem_pts.append(pt)
    rem_pts.append(raw_rem[-1])

    goal = rem_pts[-1]
    if avoid_radii is not None:
        clear_radii = tuple(float(r) + 2.0 if float(r) > 0.0 else 0.0 for r in avoid_radii)
        if not avoid_points or not any(r > 0.0 for r in clear_radii):
            return goal
        watch_radii = tuple(r + 6.0 if r > 0.0 else 0.0 for r in clear_radii)
        ex_clear = 0.0
        near_ex_watch = 0.0
    else:
        ex_clear = avoid_radius + 2.0 if avoid_radius > 0.0 else 0.0
        if not avoid_points or ex_clear <= 0.0:
            return goal
        clear_radii = None
        watch_radii = None
        near_ex_watch = ex_clear + 6.0

    # 由远及近寻找既不擦碰避让点、又不因跨障直点把绕行折线交给游戏默认最短路的最远安全拐点
    for idx in range(len(rem_pts) - 1, 0, -1):
        cand = rem_pts[idx]
        if not _segment_clear_of_points(sq, cand, avoid_points, ex_clear, avoid_radii=clear_radii):
            continue
        if idx > 1:
            sub = rem_pts[:idx + 1]
            sub_len = _polyline_length(sub)
            direct_len = float(np.linalg.norm(np.asarray(cand, dtype=np.float64) - sq))
            if sub_len > direct_len + 3.0 and _subpath_near_points(
                sub, avoid_points, near_ex_watch, avoid_radii=watch_radii
            ):
                continue
        return cand
    return rem_pts[1] if len(rem_pts) > 1 else goal


class Navigator:
    """执行 3D NavPath（先拖屏移动视角再直接点击目标 + 传送门跳转）的闭环移动引擎。"""

    def __init__(self, session):
        self.session = session
        self.observer = session.observer
        self.pan = CameraPan(self.observer.field_cam, self.observer.mm_cam)

    def wait_settled(
        self,
        expected_root: Optional[Sequence[float]] = None,
        timeout: float = 6.5,
        stop_on_battle: bool = True,
        verify_global_on_settle: bool = False,
    ) -> Tuple[str, Optional[FrameObservation]]:
        """等待小队停止移动并持续观测；移动轮询期间跳过 scene.onnx，停稳返回前补全主场景位姿。

        当 verify_global_on_settle=True（如步行逼近传送门可能自动跃迁）或途中发生过定位丢失/全局回退时，
        停稳返回前强制做一次无 Warm-Start 的全局定位复核；若全局定位落入对称地形歧义则返回 `'ambiguous'`，
        交由上层展开大地图多帧消歧，避免被旧入口侧 Warm-Start 误吸附。
        `timeout` 限制连续无有效定位进展的等待；观测到新的站位会重新计时，避免绕障移动被固定总时长提前打断。
        """
        last_progress_at = time.monotonic()
        last_sq: Optional[np.ndarray] = None
        stable = 0
        no_squad_polls = 0
        last_obs: Optional[FrameObservation] = None
        last_field: Optional[np.ndarray] = None
        warm = expected_root
        had_lost_frame = False

        def _finalize(field_bgr: np.ndarray, cur_obs: FrameObservation, status_name: str):
            if verify_global_on_settle or had_lost_frame:
                global_obs = self.session.observe(field_bgr, use_warm_start=False, skip_scene=True)
                if global_obs.accepted:
                    full_obs = self.session.enrich_scene(field_bgr, global_obs)
                    self.session.merge_observation(full_obs)
                    if full_obs.squad_xyz is None:
                        return 'offscreen', full_obs
                    return status_name, full_obs
                self.observer.reset_tracking()
                loc = global_obs.localization
                logger.info(
                    '停稳后全局复核未确认唯一位置，触发大地图消歧'
                    f'（status={loc.status if loc else "none"}，'
                    f'iou={loc.iou if loc else 0:.3f}，margin={loc.margin if loc else None}，'
                    f'reason={loc.reason if loc else ""}）。'
                )
                return 'ambiguous', global_obs
            full_obs = self.session.enrich_scene(field_bgr, cur_obs)
            return status_name, full_obs

        while time.monotonic() - last_progress_at < timeout:
            self.session.pause(0.38)
            field = self.session.capture_field()
            if stop_on_battle and self.session.battle_popup_visible(field):
                return 'triggered_battle', last_obs
            if stop_on_battle and not battle.field_visible(field):
                # 战斗准备弹窗淡入约 0.3~0.4s，先短暂复核避免被 raise_if_nonfield 抢走接管
                self.session.pause(0.35)
                field = self.session.capture_field()
                if self.session.battle_popup_visible(field):
                    return 'triggered_battle', last_obs
            self.session.raise_if_nonfield(field)

            obs = self.session.observe(field, expected_root=warm, skip_scene=True)
            if not obs.accepted:
                had_lost_frame = True
                # 跨屏点击后游戏镜头会从目标切回小队，warm-start 失配时立即全局定位跟上
                obs = self.session.observe(field, use_warm_start=False, skip_scene=True)
            elif obs.localization is not None and obs.localization.mode == 'global':
                had_lost_frame = True
            last_obs = obs
            last_field = field
            if not obs.accepted:
                continue
            if not (verify_global_on_settle or had_lost_frame):
                self.session.merge_observation(obs)
            warm = obs.localization.root_xyz
            if obs.squad_xyz is None:
                no_squad_polls += 1
                # 若镜头一直停在远端且超过 ~3.5s 未见小队进入或切回，提前退出交由调用方回正镜头
                if no_squad_polls >= 8 and last_sq is None:
                    return 'offscreen', obs
                continue
            no_squad_polls = 0
            sq = np.asarray(obs.squad_xyz, dtype=np.float64)
            if last_sq is not None and float(np.linalg.norm(sq - last_sq)) <= SETTLE_DELTA_WORLD:
                stable += 1
                if stable >= 2:
                    return _finalize(field, obs, 'settled')
            else:
                stable = 0
                last_progress_at = time.monotonic()
            last_sq = sq
        if last_obs is not None and last_field is not None and last_obs.accepted:
            if verify_global_on_settle or had_lost_frame:
                return _finalize(last_field, last_obs, 'timeout')
            if last_obs.field_camera is None:
                last_obs = self.session.enrich_scene(last_field, last_obs)
        return 'timeout', last_obs

    def _ex_screen_points(self, obs: FrameObservation) -> list:
        """返回当前可能存活的 EX 关卡在主场景中的投影坐标，缺主相机位姿时返回空列表。"""
        if obs.field_camera is None:
            return []
        return project_world_to_screen(self.observer, obs.field_camera, self.session.state.alive_ex_positions())

    def _click_on_ex_icon(
        self,
        uv: Sequence[float],
        target_xyz: Sequence[float],
        obs: FrameObservation,
    ) -> bool:
        """判断其他目标的点击落点是否被 EX 图标遮挡，主动攻击该 EX 时返回 False。"""
        ex_positions = self.session.state.alive_ex_positions()
        if self.session.state.clear_side_stages:
            target = np.asarray(target_xyz, dtype=np.float64)
            if any(float(np.linalg.norm(target - np.asarray(pos, dtype=np.float64))) <= 2.0 for pos in ex_positions):
                return False
        for ex_uv in self._ex_screen_points(obs):
            if float(np.hypot(float(uv[0]) - ex_uv[0], float(uv[1]) - ex_uv[1])) <= EX_ICON_SCREEN_RADIUS_PX:
                return True
        return False

    def _project_clamped_click(
        self,
        target_xyz: Sequence[float],
        obs: FrameObservation,
    ) -> Optional[Tuple[float, float]]:
        """将 3D 目标投影到主画面宽松非 HUD 安全区，供镜头抵边或拖屏耗尽时直接点击。"""
        if obs.field_camera is None:
            return None
        uv, _, ok = self.observer.field_cam.world_to_screen(
            np.asarray(target_xyz, dtype=np.float64).reshape(1, 3),
            obs.field_camera,
        )
        if (
            ok[0]
            and inside_bounds(uv[0], FIELD_CLAMPED_BOUNDS)
            and not is_hud_point(float(uv[0, 0]), float(uv[0, 1]))
            and not self._click_on_ex_icon(uv[0], target_xyz, obs)
        ):
            return (float(uv[0, 0]), float(uv[0, 1]))
        return None

    def bring_into_view(
        self,
        target_xyz: Sequence[float],
        obs: FrameObservation,
        max_pans: int = MAX_BRING_INTO_VIEW_PANS,
    ) -> Tuple[Optional[Tuple[float, float]], FrameObservation]:
        """将目标 3D 坐标通过 3D 解析雅可比安全拖屏移入主画面安全点击区（支持多屏连续拖屏）。

        拖屏后透传 expected_root 与 expected_camera_xz，跨屏拖离小队时优先用小地图实测 root_xyz
        闭环校正镜头位置；若镜头抵达地图边界无法继续移动且目标已落入非 HUD 画面内，直接放行点击。
        """
        cur_obs = obs
        for _ in range(max_pans + 1):
            if cur_obs.field_camera is None:
                return None, cur_obs
            uv, _, ok = self.observer.field_cam.world_to_screen(
                np.asarray(target_xyz, dtype=np.float64).reshape(1, 3),
                cur_obs.field_camera,
            )
            if (
                ok[0]
                and inside_bounds(uv[0], FIELD_SAFE_BOUNDS)
                and not self._click_on_ex_icon(uv[0], target_xyz, cur_obs)
            ):
                return (float(uv[0, 0]), float(uv[0, 1])), cur_obs
            p1, p2, exp_dcam = self.pan.compute_scene_drag(
                cur_obs.field_camera,
                target_xyz,
                squad_foot=cur_obs.squad_screen_foot,
                avoid_screen_points=self._ex_screen_points(cur_obs),
            )
            prev_xz = np.asarray(cur_obs.field_camera.target_xz, dtype=np.float64)
            prev_root = (
                np.asarray(cur_obs.localization.root_xyz, dtype=np.float64)
                if cur_obs.localization is not None and cur_obs.localization.root_xyz is not None
                else None
            )
            next_xz = prev_xz + np.asarray(exp_dcam, dtype=np.float64)
            expected_cam_xz = (float(next_xz[0]), float(next_xz[1]))
            expected_root = (
                (float(prev_root[0] + exp_dcam[0]), float(prev_root[1]), float(prev_root[2] + exp_dcam[1]))
                if prev_root is not None
                else None
            )
            self.session.drag_client(p1, p2, speed=1.2)
            self.session.pause(0.45)
            field = self.session.capture_field()
            self.session.raise_if_nonfield(field)
            new_obs = self.session.observe(
                field,
                use_warm_start=True,
                expected_root=expected_root,
                expected_camera_xz=expected_cam_xz,
            )
            if not new_obs.accepted:
                new_obs = self.session.observe(
                    field,
                    use_warm_start=False,
                    expected_camera_xz=expected_cam_xz,
                )
            cam_moved = float('inf')
            if new_obs.accepted:
                self.session.merge_observation(new_obs)
                if new_obs.field_camera is not None:
                    if new_obs.field_camera.method != 'zero_fit':
                        act_dcam = np.asarray(new_obs.field_camera.target_xz, dtype=np.float64) - prev_xz
                        self.pan.update_gain(exp_dcam, act_dcam)
                        cam_moved = float(np.linalg.norm(act_dcam))
                    elif prev_root is not None and new_obs.localization is not None and new_obs.localization.root_xyz is not None:
                        new_root = np.asarray(new_obs.localization.root_xyz, dtype=np.float64)
                        act_dcam = new_root[[0, 2]] - prev_root[[0, 2]]
                        if new_obs.squad_xyz is None:
                            self.pan.update_gain(exp_dcam, act_dcam)
                        cam_moved = float(np.linalg.norm(act_dcam))
                cur_obs = new_obs
            elif pan_usable_observation(new_obs):
                # 跨屏经过低特征空白路段出现高精度 needs_review 时，不写入 WorldState，但推进位姿避免原地踏步
                if prev_root is not None and new_obs.localization is not None and new_obs.localization.root_xyz is not None:
                    new_root = np.asarray(new_obs.localization.root_xyz, dtype=np.float64)
                    cam_moved = float(np.linalg.norm(new_root[[0, 2]] - prev_root[[0, 2]]))
                cur_obs = new_obs
            else:
                continue

            # 镜头已抵地图边界无法继续拖动时，若目标已在非 HUD 可点击画面内直接放行
            if cam_moved < 1.0:
                clamped = self._project_clamped_click(target_xyz, cur_obs)
                if clamped is not None:
                    return clamped, cur_obs

        # 拖屏次数耗尽时，若目标已落入非 HUD 宽松画面区直接点击，避免白白回正再重拖
        if pan_usable_observation(cur_obs):
            clamped = self._project_clamped_click(target_xyz, cur_obs)
            if clamped is not None:
                return clamped, cur_obs
        return None, cur_obs

    def _try_heal_stalled_portal(
        self,
        portal_set_id: Optional[str],
        obs: FrameObservation,
        context: str,
        used_reversed: Optional[bool] = None,
    ) -> Optional[MoveOutcome]:
        """电梯受阻或点击无跃迁时统一执行未通电标回 / 单向翻转电梯方向自愈。"""
        if portal_set_id is None:
            return None
        if self.session.state.mark_portal_locked(portal_set_id):
            logger.warning(f'电梯 {portal_set_id} {context}，已标回未通电状态并重算先踩绑定机关。')
            return MoveOutcome(status='blocked', observation=obs, reason='portal_locked_recheck')
        if self.session.state.mark_portal_stalled_flip(portal_set_id, used_reversed=used_reversed):
            logger.warning(f'单向翻转电梯 {portal_set_id} {context}，已翻转有效方向并重新规划。')
            return MoveOutcome(status='blocked', observation=obs, reason='portal_direction_flipped')
        return None

    def _try_heal_stalled_door(
        self,
        squad_xyz: np.ndarray,
        step_target: Tuple[float, float, float],
        path_points: Sequence[Tuple[float, float, float]] = (),
    ) -> Optional[str]:
        """步行连续停滞时，检查直连线段、计划折线或身旁是否存在标为 open 的门挡路；命中则标回 closed 自愈。

        跨崖/绕路直点终点时，小队常被游戏寻路带到离门较远的断崖边停滞；额外检查本段计划步行折线
        `path_points` 是否穿越任一标为 open 的门，且优先回滚未经实踩的推断开门，避免误回滚已踩开的旧门。
        """
        open_doors = [
            self.session.world.door_by_id[did]
            for did, rec in self.session.state.doors.items()
            if rec.status == 'open' and self.session.world.door_by_id[did].bind_trigger_ids
        ]
        if not open_doors:
            return None
        # 1. 优先检查当前小队到落点的直连线段是否穿过某扇标为 open 的门
        hit = self.session.world.navmesh.path_blocked_by_doors(
            [tuple(float(v) for v in squad_xyz), step_target], open_doors
        )
        # 2. 次选检查整段计划步行折线是否穿越某扇标为 open 的门（覆盖跨崖直点停在远处悬崖边的情形）
        if not hit and len(path_points) >= 2:
            hit = self.session.world.navmesh.path_blocked_by_doors(path_points, open_doors)
        candidates = hit if hit else [
            d for d in open_doors
            if float(np.linalg.norm(np.asarray(d.pos, dtype=np.float64) - squad_xyz)) <= DOOR_STALL_HEAL_RADIUS
        ]
        if not candidates:
            return None
        candidates.sort(
            key=lambda d: (
                1 if self.session.state.is_door_physically_opened(d.id) else 0,
                float(np.linalg.norm(np.asarray(d.pos, dtype=np.float64) - squad_xyz)),
            )
        )
        door = candidates[0]
        self.session.state.mark_door_closed(door.id)
        logger.warning(f'小队前往目标连续停滞，疑似光幕门 {door.game_object} 仍关闭，已重新标为关闭并转由规划器去踩对应机关。')
        return door.game_object

    def move_along_path(
        self,
        path: NavPath,
        initial_obs: FrameObservation,
        *,
        arrival_tol: float = ARRIVAL_TOL_WORLD,
        max_steps: int = 16,
        stop_on_battle: bool = True,
        goal_click_resolver: Optional[
            Callable[[FrameObservation, bool], Optional[Tuple[Tuple[float, float], str]]]
        ] = None,
        additional_avoid_points: Sequence[Sequence[float]] = (),
        additional_avoid_radius: float = 0.0,
    ) -> MoveOutcome:
        """沿 3D NavPath 执行步进步行与传送门跳转，直到抵达终点、触发战斗或受阻。

        可选传入 `goal_click_resolver(obs, allow_clamped)`：当当前步行步的目标即整条路径的最终终点时，
        优先使用解析器返回的实测屏幕坐标（例如地面机关的 YOLO 检测框中心），未命中再回退 3D 投影坐标。
        `additional_avoid_points` 用于叠加规划阶段的临时障碍（如收集品旁电梯），确保直点选点
        与 NavPath 使用同一组避让条件，不把已生成的绕行折线重新拉直穿过障碍。
        """
        obs = initial_obs
        if not obs.accepted or obs.squad_xyz is None:
            return MoveOutcome(status='lost', observation=obs, reason='no_initial_squad')

        goal_xyz = np.asarray(path.points[-1], dtype=np.float64)
        steps = 0
        stalls = 0
        skip_next_portal = False

        def _teleported_to_portal_exit(sq_arr: np.ndarray, portal_seg) -> Optional[float]:
            if portal_seg.enter_pos is None or portal_seg.exit_pos is None:
                return None
            d_exit = float(np.linalg.norm(sq_arr - np.asarray(portal_seg.exit_pos, dtype=np.float64)))
            d_enter = float(np.linalg.norm(sq_arr - np.asarray(portal_seg.enter_pos, dtype=np.float64)))
            if d_exit <= 15.0 and d_enter > 8.0 and d_exit < d_enter * 0.5:
                return d_exit
            return None

        for seg_idx, seg in enumerate(path.segments):
            if seg.kind == 'portal' and seg.enter_pos is not None and seg.exit_pos is not None:
                if skip_next_portal:
                    skip_next_portal = False
                    continue
                outcome = self._cross_portal(
                    seg.portal_id, seg.enter_pos, seg.exit_pos, obs, stop_on_battle=stop_on_battle
                )
                if outcome.status != 'arrived':
                    return outcome
                obs = outcome.observation
                continue

            # 步行段：若下一段是传送门，收紧靠近容差至 2.2u 确保可直接点击入口
            seg_goal = np.asarray(seg.points[-1], dtype=np.float64)
            next_seg = path.segments[seg_idx + 1] if seg_idx + 1 < len(path.segments) else None
            next_is_portal = next_seg is not None and next_seg.kind == 'portal'
            seg_tol = PORTAL_APPROACH_TOL_WORLD if next_is_portal else arrival_tol

            if next_is_portal and next_seg.enter_pos is not None:
                role = self._observed_portal_role(next_seg.portal_id, next_seg.enter_pos, obs)
                if role == 'end' and self.session.state.mark_portal_stalled_flip(
                    next_seg.portal_id,
                    used_reversed=self._portal_used_reversed(next_seg.portal_id, next_seg.enter_pos),
                ):
                    logger.warning(f'电梯 {next_seg.portal_id} 当前入口经 ONNX 确认为 end，翻转方向并重新规划。')
                    return MoveOutcome(status='blocked', observation=obs, reason='portal_entry_closed')

            while steps < max_steps:
                if not obs.accepted or obs.squad_xyz is None:
                    return MoveOutcome(status='lost', observation=obs, reason='lost_localization')
                sq = np.asarray(obs.squad_xyz, dtype=np.float64)
                if steps > 0 and next_is_portal and next_seg is not None:
                    d_exit = _teleported_to_portal_exit(sq, next_seg)
                    if d_exit is not None:
                        logger.info(
                            f'步行直抵传送门已自动完成跃迁：小队位于出口附近 {np.round(sq, 1).tolist()}'
                            f'（距出口 {d_exit:.1f}），跳过后续传送段。'
                        )
                        if next_seg.portal_id is not None:
                            self.session.state.mark_portal_used(
                                next_seg.portal_id,
                                used_reversed=self._portal_used_reversed(next_seg.portal_id, next_seg.enter_pos),
                            )
                        skip_next_portal = True
                        break
                rem = float(np.linalg.norm(seg_goal - sq))
                if rem <= seg_tol:
                    break

                # 若当前剩余步行折线直接撞上关闭光幕门，立即中止返回让规划器重算/先踩机关
                closed_doors = self.session.state.blocking_doors()
                if closed_doors:
                    rem_pts = _remaining_points(seg.points, sq)
                    if self.session.world.navmesh.path_blocked_by_doors(rem_pts, closed_doors):
                        return MoveOutcome(status='blocked', observation=obs, reason='blocked_by_closed_door')

                # 优先先拖屏移动视角直点本段终点（若直连经过 EX/临时避让区则取绕行拐点）；
                # 直点停滞时，只要距离较远或存在绕行折线（如隔墙/隔崖），立即回退沿折线近距步进
                path_rem = _polyline_length(_remaining_points(seg.points, sq)) if len(seg.points) > 2 else rem
                if stalls > 0 and (rem > STEP_FALLBACK_WORLD or path_rem > rem + 4.0):
                    step_target = _pick_step_point(seg.points, sq, STEP_FALLBACK_WORLD)
                else:
                    ex_avoid_pts = tuple(self.session.state.alive_ex_positions())
                    ex_avoid_rad = self.session.state.ex_avoid_radius(EX_AVOID_RADIUS) if ex_avoid_pts else 0.0
                    extra_avoid_pts = tuple(additional_avoid_points) if additional_avoid_radius > 0.0 else ()
                    if next_is_portal and next_seg is not None and next_seg.enter_pos is not None and extra_avoid_pts:
                        ent = np.asarray(next_seg.enter_pos, dtype=np.float64)
                        extra_avoid_pts = tuple(
                            pt for pt in extra_avoid_pts
                            if float(np.linalg.norm(np.asarray(pt, dtype=np.float64) - ent)) > 1.5
                        )
                    avoid_pts = ex_avoid_pts + extra_avoid_pts
                    avoid_radii = (ex_avoid_rad,) * len(ex_avoid_pts) + (float(additional_avoid_radius),) * len(extra_avoid_pts)
                    step_target = _pick_direct_target(
                        seg.points,
                        sq,
                        avoid_pts,
                        avoid_radii=avoid_radii if avoid_pts else None,
                    )

                is_final_goal_step = (
                    goal_click_resolver is not None
                    and not next_is_portal
                    and seg_idx == len(path.segments) - 1
                    and float(np.linalg.norm(np.asarray(step_target, dtype=np.float64) - goal_xyz)) <= 1e-2
                )
                click_uv: Optional[Tuple[float, float]] = None
                click_source = ''
                if is_final_goal_step:
                    resolved = goal_click_resolver(obs, False)
                    if resolved is not None:
                        click_uv, click_source = resolved
                if click_uv is None:
                    click_uv, obs = self.bring_into_view(step_target, obs)
                    if is_final_goal_step:
                        resolved = goal_click_resolver(obs, True)
                        if resolved is not None:
                            click_uv, click_source = resolved
                if click_uv is not None and self._click_on_ex_icon(click_uv, step_target, obs):
                    click_uv = None
                if click_uv is None:
                    # 远距落点不可点击或盖住 EX 时，沿既定绕行折线改取近距路点，避免直接点中图标。
                    near_target = _pick_step_point(seg.points, sq, 4.0)
                    if float(np.linalg.norm(np.asarray(near_target, dtype=np.float64) - np.asarray(step_target))) > 1e-2:
                        logger.info('导航落点与 EX 图标重叠或不可点击，改用近距路点避让。')
                        step_target = near_target
                        click_uv, obs = self.bring_into_view(step_target, obs)
                        if click_uv is not None and self._click_on_ex_icon(click_uv, step_target, obs):
                            click_uv = None
                if click_uv is None:
                    return MoveOutcome(status='stalled', observation=obs, reason='target_cannot_pan_into_view')

                steps += 1
                step_dist = float(np.linalg.norm(np.asarray(step_target, dtype=np.float64) - sq))
                wait_timeout = max(6.5, min(30.0, step_dist / 3.2 + 5.5))
                source_suffix = f' [{click_source}]' if click_source else ''
                logger.info(
                    f'导航第 {steps} 步：小队 {np.round(sq, 1).tolist()} → '
                    f'目标 {np.round(step_target, 1).tolist()}（距目标 {step_dist:.1f}，段余 {rem:.1f}），'
                    f'点击 ({click_uv[0]:.0f}, {click_uv[1]:.0f}){source_suffix}'
                )
                self.session.click_client(click_uv[0], click_uv[1])
                wait_state, new_obs = self.wait_settled(
                    expected_root=obs.localization.root_xyz if obs.localization else None,
                    timeout=wait_timeout,
                    stop_on_battle=stop_on_battle,
                    verify_global_on_settle=next_is_portal,
                )
                if wait_state == 'triggered_battle':
                    return MoveOutcome(status='triggered_battle', observation=new_obs or obs)
                if (
                    wait_state in ('offscreen', 'ambiguous')
                    or new_obs is None
                    or not new_obs.accepted
                    or new_obs.squad_xyz is None
                ):
                    # 跨屏直点后镜头未回正，或对称地形/低 margin 导致全局复核未确认时，
                    # 交由 ensure_localized_frame（含展开大地图拖动多帧消歧）确认真实位置
                    recentered = ensure_localized_frame(
                        self.session,
                        prefer_expanded=(wait_state == 'ambiguous'),
                    )
                    if recentered is not None and recentered.accepted and recentered.squad_xyz is not None:
                        new_obs = recentered
                if new_obs is None or not new_obs.accepted or new_obs.squad_xyz is None:
                    self.observer.reset_tracking()
                    return MoveOutcome(status='lost', observation=new_obs or obs, reason='lost_after_click')

                moved = float(np.linalg.norm(np.asarray(new_obs.squad_xyz) - sq))
                obs = new_obs
                if moved < 0.8:
                    stalls += 1
                    if stalls >= MAX_STALL_STEPS:
                        sq_now = np.asarray(obs.squad_xyz, dtype=np.float64)
                        if next_is_portal and next_seg is not None and rem <= 8.0:
                            healed_portal = self._try_heal_stalled_portal(
                                next_seg.portal_id,
                                obs,
                                '入口旁连续停滞',
                                used_reversed=self._portal_used_reversed(next_seg.portal_id, next_seg.enter_pos),
                            )
                            if healed_portal is not None:
                                return healed_portal
                        healed = self._try_heal_stalled_door(sq_now, step_target, path_points=seg.points)
                        if healed is not None:
                            return MoveOutcome(status='blocked', observation=obs, reason=f'stalled_at_door_{healed}')
                        return MoveOutcome(status='stalled', observation=obs, reason='squad_stalled')
                else:
                    stalls = 0

        final_rem = (
            float(np.linalg.norm(goal_xyz - np.asarray(obs.squad_xyz)))
            if obs and obs.squad_xyz is not None else None
        )
        status = 'arrived' if (final_rem is not None and final_rem <= arrival_tol + 1.0) else 'stalled'
        return MoveOutcome(status=status, observation=obs)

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

    def _portal_used_reversed(self, portal_set_id: Optional[str], enter_pos: Sequence[float]) -> Optional[bool]:
        """按实际入口坐标判断本次使用的是电梯原生方向还是翻转方向。"""
        pair = self.session.world.portal_set_by_id.get(portal_set_id)
        if pair is None or pair.portal_type != 1:
            return None
        enter = np.asarray(enter_pos, dtype=np.float64)
        dist_enter = float(np.linalg.norm(np.asarray(pair.enter_pos, dtype=np.float64) - enter))
        dist_exit = float(np.linalg.norm(np.asarray(pair.exit_pos, dtype=np.float64) - enter))
        return bool(dist_exit < dist_enter)

    def _observed_portal_role(
        self,
        portal_set_id: Optional[str],
        enter_pos: Tuple[float, float, float],
        obs: FrameObservation,
    ) -> Optional[str]:
        """返回本次规划入口的实测 start/end；仅接受高置信度且端点 ID 匹配的结果。"""
        pair = self.session.world.portal_set_by_id.get(portal_set_id)
        if pair is None or not obs.portals:
            return None
        enter = np.asarray(enter_pos, dtype=np.float64)
        dist_enter = float(np.linalg.norm(np.asarray(pair.enter_pos, dtype=np.float64) - enter))
        dist_exit = float(np.linalg.norm(np.asarray(pair.exit_pos, dtype=np.float64) - enter))
        target_id = pair.enter_id if dist_enter <= dist_exit else pair.exit_id
        for portal in obs.portals:
            if portal.portal_id != target_id or portal.confidence < PORTAL_ROLE_CONFIRM_CONF:
                continue
            if portal.role in ('start', 'end'):
                return portal.role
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
        """点击传送门/电梯入口并按 3D 坐标跃迁验收；支持实测框微调、最多补点至 3 次与未通电自愈。"""
        enter_arr = np.asarray(enter_pos, dtype=np.float64)
        exit_arr = np.asarray(exit_pos, dtype=np.float64)
        cur_obs = obs
        max_portal_attempts = 3

        for attempt in range(1, max_portal_attempts + 1):
            click_uv = self._observed_portal_click(portal_set_id, enter_pos, cur_obs)
            if click_uv is None:
                click_uv, cur_obs = self.bring_into_view(enter_pos, cur_obs)
            if click_uv is None:
                return MoveOutcome(status='stalled', observation=cur_obs, reason='portal_not_in_view')

            role = self._observed_portal_role(portal_set_id, enter_pos, cur_obs)
            if role == 'end':
                if self.session.state.mark_portal_stalled_flip(
                    portal_set_id,
                    used_reversed=self._portal_used_reversed(portal_set_id, enter_pos),
                ):
                    logger.warning(f'电梯 {portal_set_id} 当前入口经 ONNX 确认为 end，翻转方向并重新规划。')
                    return MoveOutcome(status='blocked', observation=cur_obs, reason='portal_entry_closed')
            else:
                if role is None:
                    logger.info(f'电梯 {portal_set_id} 当前入口未获得可靠 ONNX 状态，点击实测。')

            logger.info(
                f'通过传送门（第 {attempt}/{max_portal_attempts} 次）：点击入口 ({click_uv[0]:.0f}, {click_uv[1]:.0f})，'
                f'等待跃迁至 {np.round(exit_pos, 1).tolist()}'
            )
            self.session.click_client(click_uv[0], click_uv[1])
            self.observer.reset_tracking()

            last_poll_accepted = False
            for _ in range(6):
                self.session.pause(0.5)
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
                    if dist_exit <= 15.0 and (dist_enter > 4.0 or dist_exit < dist_enter):
                        logger.info(f'传送门跃迁完成：小队已抵达出口附近 {np.round(sq, 1).tolist()}（距出口 {dist_exit:.1f}）。')
                        if portal_set_id is not None:
                            self.session.state.mark_portal_used(
                                portal_set_id,
                                used_reversed=self._portal_used_reversed(portal_set_id, enter_pos),
                            )
                        return MoveOutcome(status='arrived', observation=new_obs)
                    last_poll_accepted = True
                else:
                    last_poll_accepted = False

            # 对称出口常使末尾紧凑小地图连续 needs_review；补点前先展开大地图多帧确认是否已跃迁，避免误点回乘
            if not last_poll_accepted:
                resolved = ensure_localized_frame(self.session, prefer_expanded=True)
                if resolved is not None and resolved.accepted and resolved.squad_xyz is not None:
                    cur_obs = resolved
                    sq = np.asarray(resolved.squad_xyz, dtype=np.float64)
                    dist_exit = float(np.linalg.norm(sq - exit_arr))
                    dist_enter = float(np.linalg.norm(sq - enter_arr))
                    if dist_exit <= 15.0 and (dist_enter > 4.0 or dist_exit < dist_enter):
                        logger.info(
                            f'传送门跃迁经大地图消歧确认完成：小队已抵达出口附近 {np.round(sq, 1).tolist()}'
                            f'（距出口 {dist_exit:.1f}）。'
                        )
                        if portal_set_id is not None:
                            self.session.state.mark_portal_used(
                                portal_set_id,
                                used_reversed=self._portal_used_reversed(portal_set_id, enter_pos),
                            )
                        return MoveOutcome(status='arrived', observation=resolved)

        # 若三次点击均未传送：优先对机关绑定电梯标回 locked，否则对 portal_type=1 单向翻转电梯翻转朝向
        healed_portal = self._try_heal_stalled_portal(
            portal_set_id,
            cur_obs,
            '三次点击未触发跃迁',
            used_reversed=self._portal_used_reversed(portal_set_id, enter_pos),
        )
        if healed_portal is not None:
            return healed_portal
        return MoveOutcome(status='stalled', observation=cur_obs, reason='portal_transfer_timeout')
