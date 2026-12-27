"""基于 3D 解析屏幕雅可比的主场景安全拖屏与展开小地图定点平移。

完全替代旧 2D 体系的 Ch38 硬编码 A_INV：跨 8 章 (-50.6°~+48.8° 朝向与 ΔY=22.42) 实机验证，
解析雅可比预测方向余弦 0.964~1.000，客户区跟手增益稳定在 0.43~0.50（初始取 0.47 并在线微调）。
"""

from typing import Optional, Sequence, Tuple

import numpy as np

from module.campaign.vision.camera import FieldCamera, FieldCameraPose, MiniMapCamera
from module.campaign.vision.frame import EXPANDED_ROI

# 主场景安全可点击区域（避开小地图、顶部栏、底部按钮与右下章节角标）
FIELD_SAFE_BOUNDS = (280.0, 175.0, 1480.0, 845.0)
# 允许发送拖屏手势的客户区矩形（宽幅横带避开左下 EX/返回按钮 + 中部纵带避开左右边缘 HUD）
PAN_REGIONS = ((60.0, 320.0, 1710.0, 740.0), (270.0, 110.0, 1490.0, 860.0))
# 小队脚下排除半宽/半高（按下点避开小队角色，防止拖屏被游戏误读成原地点击）
SQUAD_EXCLUDE_HALF = np.array([150.0, 180.0], dtype=np.float64)
# 主场景 EX 图标及悬空标记的屏幕避让半径，点击和拖屏按下点共用
EX_ICON_SCREEN_RADIUS_PX = 72.0
# 单次拖屏最大像素长度与默认跟手增益
MAX_SCENE_DRAG_PX = 720.0
DEFAULT_PAN_GAIN = 0.47
PAN_GAIN_BOUNDS = (0.35, 0.65)


def inside_bounds(uv: Sequence[float], bounds: Tuple[float, float, float, float] = FIELD_SAFE_BOUNDS) -> bool:
    """判断 2D 像素点是否落在安全闭合矩形内。"""
    u, v = float(uv[0]), float(uv[1])
    return bool(np.isfinite([u, v]).all() and bounds[0] <= u <= bounds[2] and bounds[1] <= v <= bounds[3])


def project_world_to_screen(observer, pose, world_points: Sequence[Sequence[float]]) -> list:
    """将一组 3D 世界点投影为主场景客户区像素坐标，丢弃位于相机后方的点。"""
    if len(world_points) == 0:
        return []
    uv, _, valid = observer.field_cam.world_to_screen(
        np.asarray(world_points, dtype=np.float64).reshape(-1, 3),
        pose,
    )
    return [(float(point[0]), float(point[1])) for point, ok in zip(uv, valid) if ok]


def _choose_pan_endpoints(
    drag_px: np.ndarray,
    squad_foot: Optional[Sequence[float]] = None,
    lateral_offset_px: float = 0.0,
    avoid_points: Sequence[Sequence[float]] = (),
) -> Tuple[Tuple[int, int], Tuple[int, int]]:
    """选择容纳 drag_px 且按下点避开小队脚部与动态 EX 图标的安全拖屏起止坐标。

    lateral_offset_px 沿 drag_px 的法向平移整条拖拽线段并钳位在安全矩形内，
    用于在镜头回正时绕开位于「画面中心→离屏小队」射线边缘的离屏头像 UI 按钮。
    avoid_points 为主场景客户区像素坐标；仅要求按下点避开，滑动经过图标不按点击处理。
    """
    dx, dy = float(drag_px[0]), float(drag_px[1])
    length = float(np.hypot(dx, dy))
    if length > MAX_SCENE_DRAG_PX:
        scale = MAX_SCENE_DRAG_PX / length
        dx, dy = dx * scale, dy * scale

    # 选择余量更大的拖屏矩形，并按矩形可用宽高做等比裁剪，确保起止点绝不越界碰 HUD
    def room(reg):
        return min((reg[2] - reg[0]) - abs(dx), (reg[3] - reg[1]) - abs(dy))

    region = max(PAN_REGIONS, key=room)
    l, t, r, b = region
    max_w = max(1.0, (r - l) - 40.0)
    max_h = max(1.0, (b - t) - 40.0)
    fit_scale = min(
        1.0,
        max_w / abs(dx) if abs(dx) > 1e-6 else 1.0,
        max_h / abs(dy) if abs(dy) > 1e-6 else 1.0,
    )
    if fit_scale < 1.0:
        dx, dy = dx * fit_scale, dy * fit_scale

    cx, cy = (l + r) * 0.5, (t + b) * 0.5
    start = np.array([cx - dx * 0.5, cy - dy * 0.5], dtype=np.float64)
    end = np.array([cx + dx * 0.5, cy + dy * 0.5], dtype=np.float64)

    seg_len = float(np.hypot(dx, dy))
    if abs(lateral_offset_px) > 1e-3 and seg_len > 1e-6:
        perp = np.array([-dy / seg_len, dx / seg_len], dtype=np.float64)
        shift = perp * float(lateral_offset_px)
        min_x, max_x = min(start[0], end[0]), max(start[0], end[0])
        min_y, max_y = min(start[1], end[1]), max(start[1], end[1])
        shift[0] = float(np.clip(shift[0], l - min_x, r - max_x))
        shift[1] = float(np.clip(shift[1], t - min_y, b - max_y))
        start = start + shift
        end = end + shift

    avoid = [np.asarray(point, dtype=np.float64) for point in avoid_points]

    def start_blocked(point):
        if squad_foot is not None and np.all(
            np.abs(point - np.asarray(squad_foot, dtype=np.float64)) <= SQUAD_EXCLUDE_HALF
        ):
            return True
        return any(float(np.linalg.norm(point - ex_point)) <= EX_ICON_SCREEN_RADIUS_PX for ex_point in avoid)

    if start_blocked(start):
        # 在矩形内网格搜索离中心最近且起点避开小队排除盒与 EX 图标的平移位置
        best = None
        for ox in range(-480, 500, 40):
            for oy in range(-320, 340, 40):
                s_cand = start + np.array([ox, oy], dtype=np.float64)
                e_cand = end + np.array([ox, oy], dtype=np.float64)
                if not (l <= s_cand[0] <= r and t <= s_cand[1] <= b and l <= e_cand[0] <= r and t <= e_cand[1] <= b):
                    continue
                if start_blocked(s_cand):
                    continue
                cost = ox * ox + oy * oy
                if best is None or cost < best[0]:
                    best = (cost, s_cand, e_cand)
        if best is not None:
            start, end = best[1], best[2]

    return (int(round(start[0])), int(round(start[1]))), (int(round(end[0])), int(round(end[1])))


class CameraPan:
    """结合 3D 屏幕雅可比与在线增益自适应的镜头拖屏控制器。"""

    def __init__(self, field_cam: FieldCamera, mm_cam: MiniMapCamera):
        self.field_cam = field_cam
        self.mm_cam = mm_cam
        self.pan_gain = DEFAULT_PAN_GAIN

    def compute_scene_drag(
        self,
        pose: FieldCameraPose,
        desired_target_xyz: Sequence[float],
        squad_foot: Optional[Sequence[float]] = None,
        lateral_offset_px: float = 0.0,
        avoid_screen_points: Sequence[Sequence[float]] = (),
    ) -> Tuple[Tuple[int, int], Tuple[int, int], np.ndarray]:
        """计算把主镜头中心移向 desired_target_xyz 所需的客户区安全拖屏起止点。

        返回 (p1, p2, dtarget_xz_expected)。
        """
        cur_xz = np.asarray(pose.target_xz, dtype=np.float64)
        want_xz = np.array([float(desired_target_xyz[0]), float(desired_target_xyz[2])], dtype=np.float64)
        dcam = want_xz - cur_xz
        # J: d(screen_uv) = J @ d(cam_xz)；实机跟手增益 pan_gain ≈ 0.47，故所需拖屏向量 = (J @ dcam) / pan_gain
        j_mat = self.field_cam.screen_jacobian([cur_xz[0], pose.target_y, cur_xz[1]], pose)
        drag_px = (j_mat @ dcam) / self.pan_gain
        p1, p2 = _choose_pan_endpoints(
            drag_px,
            squad_foot=squad_foot,
            lateral_offset_px=lateral_offset_px,
            avoid_points=avoid_screen_points,
        )
        actual_drag = np.array([p2[0] - p1[0], p2[1] - p1[1]], dtype=np.float64)
        expected_dcam = np.linalg.solve(j_mat, actual_drag * self.pan_gain)
        return p1, p2, expected_dcam

    def update_gain(self, expected_dcam: np.ndarray, actual_dcam: np.ndarray):
        """根据拖屏前后实测相机中心位移在线平滑更新跟手增益，限制在安全区间内。"""
        exp_norm = float(np.linalg.norm(expected_dcam))
        act_norm = float(np.linalg.norm(actual_dcam))
        if exp_norm < 1.5 or act_norm < 0.8:
            return
        cos_sim = float(np.dot(expected_dcam, actual_dcam) / (exp_norm * act_norm))
        if cos_sim < 0.75:
            return
        ratio = act_norm / exp_norm
        observed_gain = self.pan_gain * ratio
        if PAN_GAIN_BOUNDS[0] <= observed_gain <= PAN_GAIN_BOUNDS[1]:
            self.pan_gain = 0.65 * self.pan_gain + 0.35 * observed_gain

    def compute_expanded_pan(
        self,
        current_root_xyz: Sequence[float],
        desired_world_xyz: Sequence[float],
        max_drag_px: float = 320.0,
    ) -> Tuple[Tuple[int, int], Tuple[int, int]]:
        """在展开小地图面板内计算把 desired_world_xyz 拖至面板中央所需的安全拖动起止点。"""
        uv, _, valid = self.mm_cam.world_to_panel(
            np.asarray(desired_world_xyz, dtype=np.float64).reshape(1, 3),
            current_root_xyz,
            expanded=True,
        )
        l, t, r, b = EXPANDED_ROI
        panel_cx, panel_cy = (r - l) * 0.5, (b - t) * 0.5
        client_cx, client_cy = (l + r) * 0.5, (t + b) * 0.5

        if valid[0] and np.isfinite(uv[0]).all():
            # 目标位于 (u, v)，往 (panel_cx, panel_cy) 拖即可将其拉到中央
            drag = np.array([panel_cx - float(uv[0, 0]), panel_cy - float(uv[0, 1])], dtype=np.float64)
        else:
            # 目标在视角背后或极远时，按世界向量旋至相机本地 XZ 估计方向
            delta = np.asarray(desired_world_xyz, dtype=np.float64) - np.asarray(current_root_xyz, dtype=np.float64)
            local = self.mm_cam.ry.T @ delta
            drag = np.array([-local[0], local[2]], dtype=np.float64) * 14.0

        dist = float(np.hypot(drag[0], drag[1]))
        if dist > max_drag_px:
            drag = drag * (max_drag_px / dist)
        p1 = (int(round(client_cx - drag[0] * 0.5)), int(round(client_cy - drag[1] * 0.5)))
        p2 = (int(round(client_cx + drag[0] * 0.5)), int(round(client_cy + drag[1] * 0.5)))
        return p1, p2
