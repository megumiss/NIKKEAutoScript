"""小地图与主场景双 3D 透视相机解析模型。

两套相机共用游戏原生 Unity 左手系 3D 世界坐标 (x, y, z) 与每章精确 CameraPoint yaw_deg：
- MiniMapCamera: fov=60°, pitch=55°, local=(0, 25, -18) * scale (紧凑 1.0 / 展开 1.5)
- FieldCamera:   fov=40°, pitch=45°, 固定焦距 dist（实际推图不执行滚轮缩放）
"""

from dataclasses import dataclass
import math
from typing import List, Optional, Sequence, Tuple

import cv2
import numpy as np
from scipy.optimize import least_squares

from module.campaign.vision.frame import CLIENT_H, CLIENT_W
from module.campaign.world.schema import ChapterWorld
from module.logger import logger

# 主场景小队头顶箭头中心到小队脚下地面的垂直像素偏移（1776×999 客户区实测值）
ARROW_GROUND_OFFSET_PX = 90.0
# 当前与历史留档共 380 次射线遗漏：p99=7.41px、最大 7.95px，按最大误差约 25% 余量设置
MARKER_MESH_MAX_ERROR_PX = 10.0


def rot_y(deg: float) -> np.ndarray:
    """绕世界 Y 轴旋转矩阵（Unity 左手系）。"""
    rad = math.radians(deg)
    c, s = math.cos(rad), math.sin(rad)
    return np.array([[c, 0.0, s], [0.0, 1.0, 0.0], [-s, 0.0, c]], dtype=np.float64)


def rot_x(deg: float) -> np.ndarray:
    """绕相机本地 X 轴俯仰旋转矩阵。"""
    rad = math.radians(deg)
    c, s = math.cos(rad), math.sin(rad)
    return np.array([[1.0, 0.0, 0.0], [0.0, c, -s], [0.0, s, c]], dtype=np.float64)


def project_perspective(
    points_world: np.ndarray,
    cam_pos: np.ndarray,
    r_cam: np.ndarray,
    focal: float,
    cx: float,
    cy: float,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """将一组 3D 世界点透视投影到像素平面，返回 (uv[N,2], depth[N], valid[N])。"""
    pts = np.asarray(points_world, dtype=np.float64).reshape(-1, 3)
    rel = (pts - cam_pos[None, :]) @ r_cam
    depth = rel[:, 2]
    valid = depth > 0.1
    safe_z = np.where(valid, depth, 1.0)
    u = np.where(valid, cx + focal * rel[:, 0] / safe_z, np.nan)
    v = np.where(valid, cy - focal * rel[:, 1] / safe_z, np.nan)
    return np.column_stack([u, v]), depth, valid


class MiniMapCamera:
    """单章小地图 3D 透视相机（同时支持紧凑 1.0× 与展开 1.5× 两种形态）。"""

    def __init__(self, world: ChapterWorld):
        self.world = world
        self.mm = world.minimap
        self.yaw_deg = world.camera.yaw_deg
        self.ry = rot_y(self.yaw_deg)
        self.r_cam = self.ry @ rot_x(self.mm.pitch_deg)
        self.r_cam_zero = rot_x(self.mm.pitch_deg)
        self._tris_flat = world.triangles.reshape(-1, 3).astype(np.float64)

    def intrinsics(self, expanded: bool = False) -> Tuple[float, float, float, int, int]:
        """返回小地图相机内参 (focal, cx, cy, out_w, out_h)。"""
        if expanded:
            h_img = self.mm.expanded_full_h_px
            roi = self.mm.expanded_roi_ltrb
            cx = self.mm.expanded_center_px[0] - roi[0]
            cy = self.mm.expanded_center_px[1] - roi[1]
            out_w = roi[2] - roi[0]
            out_h = roi[3] - roi[1]
        else:
            box = self.mm.compact_box_ltrb
            out_w = box[2] - box[0]
            out_h = box[3] - box[1]
            h_img = float(out_h)
            cx = out_w * 0.5
            cy = out_h * 0.5
        focal = h_img / (2.0 * math.tan(math.radians(self.mm.fov_deg * 0.5)))
        return focal, cx, cy, out_w, out_h

    def cam_position(self, root_xyz: Sequence[float], expanded: bool = False) -> np.ndarray:
        """由小地图跟随中心 root_xyz 计算相机光心 3D 位置。"""
        scale = self.mm.extension_scale if expanded else 1.0
        local = np.asarray(self.mm.local_xyz, dtype=np.float64) * scale
        return np.asarray(root_xyz, dtype=np.float64) + self.ry @ local

    def world_to_panel(self, pts_world: np.ndarray, root_xyz: Sequence[float], expanded: bool = False):
        """将 3D 世界点投影到小地图面板像素坐标。"""
        focal, cx, cy, _, _ = self.intrinsics(expanded=expanded)
        cam_pos = self.cam_position(root_xyz, expanded=expanded)
        return project_perspective(pts_world, cam_pos, self.r_cam, focal, cx, cy)

    def _project_marker_to_walkable(
        self,
        u: float,
        v: float,
        root_xyz: Sequence[float],
        expanded: bool,
        y_offset: float,
    ) -> Tuple[Optional[np.ndarray], float]:
        """在小队标记射线未命中时，求全部可见网格边上的最优回投点及像素误差。

        对每条 3D 边 `p(t)=a+t(b-a)`，利用透视投影为直线的性质解析求误差驻点，再裁剪到
        `0<=t<=1`，因此无需固定候选数量或逐边数值迭代。`y_offset` 用于补偿标记图层离地高度；
        网格为空或所有边均不可见时返回 `(None, inf)`，成功点位于实际可行走网格边上。
        """
        nav = self.world.navmesh
        if nav.num_tris == 0:
            return None, float('inf')
        shifted = nav.tris + np.array([0.0, y_offset, 0.0])
        focal, cx, cy, _, _ = self.intrinsics(expanded=expanded)
        cam_pos = self.cam_position(root_xyz, expanded=expanded)
        rel = (shifted - cam_pos[None, None, :]) @ self.r_cam
        starts = rel
        ends = np.roll(rel, -1, axis=1)
        delta = ends - starts
        valid_tri = (rel[:, :, 2] > 0.1).all(axis=1)

        normal_u = delta[:, :, 0] * starts[:, :, 2] - starts[:, :, 0] * delta[:, :, 2]
        normal_v = delta[:, :, 1] * starts[:, :, 2] - starts[:, :, 1] * delta[:, :, 2]
        marker_u = float(u) - cx
        marker_v = float(v) - cy
        p0 = focal * starts[:, :, 0] - marker_u * starts[:, :, 2]
        q0 = focal * starts[:, :, 1] + marker_v * starts[:, :, 2]
        p1 = focal * delta[:, :, 0] - marker_u * delta[:, :, 2]
        q1 = focal * delta[:, :, 1] + marker_v * delta[:, :, 2]
        numerator = p0 * normal_u + q0 * normal_v
        denominator = p1 * normal_u + q1 * normal_v
        fractions = np.zeros_like(denominator)
        np.divide(
            -numerator,
            denominator,
            out=fractions,
            where=np.abs(denominator) > 1e-9,
        )
        fractions = np.clip(fractions, 0.0, 1.0)

        closest = starts + fractions[:, :, None] * delta
        depth = closest[:, :, 2]
        safe_depth = np.where(depth > 0.1, depth, 1.0)
        uv = np.empty((nav.num_tris, 3, 2), dtype=np.float64)
        uv[:, :, 0] = cx + focal * closest[:, :, 0] / safe_depth
        uv[:, :, 1] = cy - focal * closest[:, :, 1] / safe_depth
        dist2 = np.sum((uv - np.array([u, v])[None, None, :]) ** 2, axis=2)
        valid_edges = valid_tri[:, None] & (depth > 0.1) & np.isfinite(closest).all(axis=2)
        dist2[~valid_edges] = np.inf

        best_index = int(np.argmin(dist2))
        best_error = float(np.sqrt(dist2.flat[best_index]))
        if not np.isfinite(best_error):
            return None, float('inf')
        tri_idx, edge_idx = np.unravel_index(best_index, dist2.shape)
        fraction = float(fractions[tri_idx, edge_idx])
        a = shifted[tri_idx, edge_idx]
        b = shifted[tri_idx, (edge_idx + 1) % 3]
        point = a + fraction * (b - a)
        point[1] -= y_offset
        return point, best_error

    def panel_to_world(
        self,
        u: float,
        v: float,
        root_xyz: Sequence[float],
        expanded: bool = False,
        y_offset: float = 0.0,
        project_to_mesh: bool = False,
    ) -> Tuple[Optional[np.ndarray], bool]:
        """将小地图面板像素 (u, v) 反投到 bg_navi，返回 `(world_xyz, on_mesh)`。

        默认沿用射线未命中时的中位数平面估计。`project_to_mesh=True` 用于小队定位：未命中时
        改用屏幕空间网格反投影，仍无法可靠确认则返回 `(None, False)`，不输出错误高度坐标。
        """
        focal, cx, cy, _, _ = self.intrinsics(expanded=expanded)
        cam_pos = self.cam_position(root_xyz, expanded=expanded)
        ray_cam = np.array([(u - cx) / focal, (cy - v) / focal, 1.0], dtype=np.float64)
        ray_world = self.r_cam @ ray_cam
        pt, _, on_mesh = self.world.navmesh.raycast(cam_pos, ray_world, y_offset=y_offset)
        if on_mesh or not project_to_mesh:
            return pt, on_mesh
        projected, projection_error = self._project_marker_to_walkable(u, v, root_xyz, expanded, y_offset)
        if projected is None or projection_error > MARKER_MESH_MAX_ERROR_PX:
            logger.warning(f'小队标记网格反投影未确认：最佳回投误差 {projection_error:.2f}px。')
            return None, False
        logger.info(
            f'小队标记射线未命中，网格反投影恢复至 {np.round(projected, 2).tolist()}，'
            f'回投误差 {projection_error:.2f}px。'
        )
        return projected, True

    def render_road_mask(self, root_xyz: Sequence[float], expanded: bool = False) -> np.ndarray:
        """将本章 bg_navi 3D 导航网格光栅化到当前小地图面板，返回二值 uint8 掩码。"""
        focal, cx, cy, out_w, out_h = self.intrinsics(expanded=expanded)
        cam_pos = self.cam_position(root_xyz, expanded=expanded)
        rel = (self._tris_flat - cam_pos[None, :]) @ self.r_cam
        rel3 = rel.reshape(-1, 3, 3)
        ok = np.all(rel3[:, :, 2] > 0.5, axis=1)
        rel3 = rel3[ok]
        mask = np.zeros((out_h, out_w), dtype=np.uint8)
        if len(rel3) == 0:
            return mask
        u = cx + focal * rel3[:, :, 0] / rel3[:, :, 2]
        py = cy - focal * rel3[:, :, 1] / rel3[:, :, 2]
        keep = (u.max(axis=1) >= 0) & (u.min(axis=1) < out_w) & (py.max(axis=1) >= 0) & (py.min(axis=1) < out_h)
        if not np.any(keep):
            return mask
        polys = np.rint(np.stack([u[keep], py[keep]], axis=2)).astype(np.int32)
        cv2.fillPoly(mask, list(polys), 1)
        return mask

    def panel_footprint_xz(self, root_xyz: Sequence[float], expanded: bool = False, margin_px: float = 16.0) -> Optional[np.ndarray]:
        """将内缩 margin_px 后的面板四角反投至 3D 地面，返回 (4, 2) 世界 XZ 凸四边形。"""
        _, _, _, out_w, out_h = self.intrinsics(expanded=expanded)
        if min(out_w, out_h) <= 2.0 * margin_px:
            return None
        corners = (
            (margin_px, margin_px),
            (out_w - margin_px, margin_px),
            (out_w - margin_px, out_h - margin_px),
            (margin_px, out_h - margin_px),
        )
        pts = []
        for u, v in corners:
            pt, _ = self.panel_to_world(u, v, root_xyz, expanded=expanded, y_offset=0.0)
            if pt is None or not np.isfinite(pt).all():
                return None
            pts.append([float(pt[0]), float(pt[2])])
        return np.asarray(pts, dtype=np.float64)


@dataclass(frozen=True)
class FieldCameraPose:
    """主场景 3D 透视相机单帧位姿。"""

    target_xz: Tuple[float, float]
    target_y: float
    dist: float
    cam_pos: Tuple[float, float, float]
    method: str                 # 'zero_fit' | 'anchor_2dof' | 'huber_3dof'
    n_anchors: int
    median_err_px: Optional[float] = None


class FieldCamera:
    """单章主场景 3D 透视相机（读取 CameraPoint，不含滚轮缩放）。"""

    def __init__(self, world: ChapterWorld):
        self.world = world
        self.cam = world.camera
        self.ry = rot_y(self.cam.yaw_deg)
        self.r_cam = self.ry @ rot_x(self.cam.pitch_deg)
        self.forward = self.r_cam[:, 2]
        self.focal = CLIENT_H / (2.0 * math.tan(math.radians(self.cam.fov_deg * 0.5)))
        self.cx = CLIENT_W * 0.5
        self.cy = CLIENT_H * 0.5
        # 锁定后的本章实机视角距离；未锁定时使用解包默认值
        self.locked_dist: Optional[float] = None
        # 锁定后若连续多帧多锚点残差超标（如过场后游戏视距变化），自动解锁重估
        self._high_err_streak: int = 0

    @property
    def active_dist(self) -> float:
        return self.locked_dist if self.locked_dist is not None else self.cam.default_dist

    def pose_from_target(
        self,
        target_xz: Sequence[float],
        target_y: float,
        dist: Optional[float] = None,
        *,
        method: str = 'zero_fit',
        n_anchors: int = 0,
        median_err_px: Optional[float] = None,
    ) -> FieldCameraPose:
        use_dist = self.active_dist if dist is None else float(dist)
        target = np.array([float(target_xz[0]), float(target_y), float(target_xz[1])], dtype=np.float64)
        cam_pos = target - self.forward * use_dist
        return FieldCameraPose(
            target_xz=(round(float(target_xz[0]), 3), round(float(target_xz[1]), 3)),
            target_y=round(float(target_y), 3),
            dist=round(use_dist, 3),
            cam_pos=(float(cam_pos[0]), float(cam_pos[1]), float(cam_pos[2])),
            method=method,
            n_anchors=n_anchors,
            median_err_px=median_err_px,
        )

    def world_to_screen(self, points_world: np.ndarray, pose: FieldCameraPose):
        """将 3D 世界坐标投影到 1776×999 主画面像素坐标。"""
        cam_pos = np.asarray(pose.cam_pos, dtype=np.float64)
        return project_perspective(points_world, cam_pos, self.r_cam, self.focal, self.cx, self.cy)

    def screen_jacobian(self, ground_xyz: Sequence[float], pose: FieldCameraPose, eps: float = 0.25) -> np.ndarray:
        """计算主镜头平移时地面点的 2×2 屏幕雅可比 d(u,v) / d(cam_x, cam_z)。"""
        cam_pos = np.asarray(pose.cam_pos, dtype=np.float64)
        p = np.asarray(ground_xyz, dtype=np.float64).reshape(1, 3)
        uv_xp, _, _ = project_perspective(p, cam_pos + np.array([eps, 0.0, 0.0]), self.r_cam, self.focal, self.cx, self.cy)
        uv_xm, _, _ = project_perspective(p, cam_pos - np.array([eps, 0.0, 0.0]), self.r_cam, self.focal, self.cx, self.cy)
        uv_zp, _, _ = project_perspective(p, cam_pos + np.array([0.0, 0.0, eps]), self.r_cam, self.focal, self.cx, self.cy)
        uv_zm, _, _ = project_perspective(p, cam_pos - np.array([0.0, 0.0, eps]), self.r_cam, self.focal, self.cx, self.cy)
        return np.column_stack([(uv_xp[0] - uv_xm[0]) / (2.0 * eps), (uv_zp[0] - uv_zm[0]) / (2.0 * eps)])

    def fit_pose(
        self,
        init_target_xyz: Sequence[float],
        anchors: List[Tuple[np.ndarray, np.ndarray]],
        *,
        allow_dist_fit: bool = True,
    ) -> FieldCameraPose:
        """按可见锚点数量执行分级位姿估计（0 锚点零拟合 / 1 锚点 2-DOF / ≥2 锚点 Huber 鲁棒拟合）。

        首次多锚点高置信度拟合后会锁定本章 locked_dist，后续直接走更稳更快的 2-DOF 拟合。
        """
        tx0, ty0, tz0 = float(init_target_xyz[0]), float(init_target_xyz[1]), float(init_target_xyz[2])
        if not anchors:
            return self.pose_from_target((tx0, tz0), ty0, method='zero_fit', n_anchors=0)

        pts_arr = np.asarray([a[0] for a in anchors], dtype=np.float64)
        uvs_arr = np.asarray([a[1] for a in anchors], dtype=np.float64)

        fit_3dof = allow_dist_fit and self.locked_dist is None and len(anchors) >= 2
        if fit_3dof:
            d0 = self.active_dist

            def resid3(x):
                pose = self.pose_from_target((x[0], x[1]), ty0, dist=x[2])
                uv, _, _ = self.world_to_screen(pts_arr, pose)
                return (uv - uvs_arr).ravel()

            lb = np.array([tx0 - 45.0, tz0 - 45.0, self.cam.zoom_min - 2.0])
            ub = np.array([tx0 + 45.0, tz0 + 45.0, self.cam.zoom_max + 2.0])
            lsq = least_squares(resid3, np.array([tx0, tz0, d0]), bounds=(lb, ub),
                                loss='huber', f_scale=12.0, max_nfev=100)
            pose = self.pose_from_target((lsq.x[0], lsq.x[1]), ty0, dist=lsq.x[2],
                                         method='huber_3dof', n_anchors=len(anchors))
            uv_fit, _, _ = self.world_to_screen(pts_arr, pose)
            med_err = round(float(np.median(np.linalg.norm(uv_fit - uvs_arr, axis=1))), 1)
            # 3 个及以上锚点且中位残差 <= 10px 时锁定本章实机焦距（不涉滚轮）
            if len(anchors) >= 3 and med_err <= 10.0:
                self.locked_dist = float(lsq.x[2])
                self._high_err_streak = 0
            return self.pose_from_target((lsq.x[0], lsq.x[1]), ty0, dist=lsq.x[2],
                                         method='huber_3dof', n_anchors=len(anchors), median_err_px=med_err)

        # 固定 dist 的 2-DOF (target_x, target_z) 鲁棒拟合
        use_dist = self.active_dist

        def resid2(x):
            pose = self.pose_from_target((x[0], x[1]), ty0, dist=use_dist)
            uv, _, _ = self.world_to_screen(pts_arr, pose)
            return (uv - uvs_arr).ravel()

        lsq = least_squares(
            resid2,
            np.array([tx0, tz0]),
            bounds=([tx0 - 45.0, tz0 - 45.0], [tx0 + 45.0, tz0 + 45.0]),
            loss='huber' if len(anchors) >= 2 else 'linear',
            f_scale=12.0,
            max_nfev=80,
        )
        pose = self.pose_from_target((lsq.x[0], lsq.x[1]), ty0, dist=use_dist,
                                     method='anchor_2dof', n_anchors=len(anchors))
        uv_fit, _, _ = self.world_to_screen(pts_arr, pose)
        med_err = round(float(np.median(np.linalg.norm(uv_fit - uvs_arr, axis=1))), 1)
        if self.locked_dist is not None and len(anchors) >= 3:
            if med_err > 22.0:
                self._high_err_streak += 1
                if self._high_err_streak >= 3 and allow_dist_fit:
                    self.locked_dist = None
                    self._high_err_streak = 0
                    return self.fit_pose(init_target_xyz, anchors, allow_dist_fit=True)
            else:
                self._high_err_streak = 0
        return self.pose_from_target((lsq.x[0], lsq.x[1]), ty0, dist=use_dist,
                                     method='anchor_2dof', n_anchors=len(anchors), median_err_px=med_err)
