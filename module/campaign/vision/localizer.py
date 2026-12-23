"""小地图 3D 定位器：已知章节 yaw 单角度粗搜 + 等距单纯形 3-DOF 精配准 + Warm-Start 跟踪。

核心保障（均经 8 章跨朝向/大高差实机与 46 帧展开压测验证）：
1. 粗搜正射栅格外扩 half/density + 55 世界单位，确保展开面板拖至地图边缘角落依然可搜；
2. 种子按当地网格高程初始化 root_y = local_y + 1.4，并使用各轴等距初始单纯形 (2.5, 2.5, 2.5)，
   彻底避免高台地形下 Nelder-Mead 沿 Y 轴停滞；
3. 精配准极值按 8.0 世界单位去重后再算 margin；
4. 清晰场景与战争迷雾场景采用双门槛接受判据（IoU 与去迷雾 visible_iou + precision）。
"""

from dataclasses import dataclass
import math
import time
from typing import Dict, Optional, Sequence, Tuple

import cv2
import numpy as np
from scipy.optimize import minimize

from module.campaign.vision.camera import MiniMapCamera, rot_y
from module.campaign.vision.frame import extract_road_and_valid
from module.campaign.world.schema import ChapterWorld

COMPACT_MIN_ROAD_PIXELS = 350
EXPANDED_MIN_ROAD_PIXELS = 1500
COARSE_PAD_WORLD = 55.0
OPTIMUM_DEDUP_WORLD = 8.0


@dataclass(frozen=True)
class LocalizationResult:
    """单帧小地图 3D 定位结果。"""

    status: str                                 # 'accepted' | 'needs_review' | 'rejected'
    mode: str                                   # 'warm' | 'global' | 'none'
    expanded: bool
    root_xyz: Optional[Tuple[float, float, float]]
    iou: float
    precision: float
    visible_iou: float
    margin: Optional[float]
    obs_pixels: int
    elapsed_ms: float
    reason: str = ''


class MinimapLocalizer:
    """绑定单章 3D 导航网格与小地图相机的高速定位器。"""

    def __init__(self, world: ChapterWorld, camera: Optional[MiniMapCamera] = None):
        self.world = world
        self.camera = camera or MiniMapCamera(world)
        self._coarse_cache: Dict[bool, Tuple[np.ndarray, float, float, float, int]] = {}

    def _coarse_raster(self, expanded: bool) -> Tuple[np.ndarray, float, float, float, int]:
        """预构建旋转至相机正向的道路正射栅格（每章每种形态只构建一次，耗时 <3 ms）。"""
        cached = self._coarse_cache.get(expanded)
        if cached is not None:
            return cached
        density = 2.0 if expanded else 3.0
        half_tpl = 90 if expanded else 70
        ry_inv = rot_y(-self.world.camera.yaw_deg)
        pts = self.world.triangles.reshape(-1, 3).astype(np.float64)
        rot = pts @ ry_inv.T
        rx, rz = rot[:, 0], rot[:, 2]
        pad_world = half_tpl / density + COARSE_PAD_WORLD
        x_min, x_max = float(rx.min() - pad_world), float(rx.max() + pad_world)
        z_min, z_max = float(rz.min() - pad_world), float(rz.max() + pad_world)
        w = int(math.ceil((x_max - x_min) * density)) + 2
        h = int(math.ceil((z_max - z_min) * density)) + 2
        canvas = np.zeros((h, w), dtype=np.uint8)
        tri_rot = rot.reshape(-1, 3, 3)
        px = np.rint((tri_rot[:, :, 0] - x_min) * density).astype(np.int32)
        py = np.rint((z_max - tri_rot[:, :, 2]) * density).astype(np.int32)
        cv2.fillPoly(canvas, list(np.stack([px, py], axis=2)), 1)
        data = (canvas.astype(np.float32), x_min, z_max, density, half_tpl)
        self._coarse_cache[expanded] = data
        return data

    def localize(
        self,
        panel_bgr: np.ndarray,
        expanded: bool = False,
        warm_root: Optional[Sequence[float]] = None,
        top_k: int = 5,
    ) -> LocalizationResult:
        """对单帧小地图面板执行 3D 位姿定位，优先尝试 Warm-Start 局部精化，未过线时退回全局粗搜。"""
        t0 = time.perf_counter()
        road, valid, fog = extract_road_and_valid(
            panel_bgr, expanded=expanded, chroma_threshold=self.world.minimap.chroma_threshold
        )
        obs_v = (road > 0) & (valid > 0)
        obs_pixels = int(obs_v.sum())
        min_pixels = EXPANDED_MIN_ROAD_PIXELS if expanded else COMPACT_MIN_ROAD_PIXELS
        if obs_pixels < min_pixels:
            return LocalizationResult(
                status='rejected', mode='none', expanded=expanded, root_xyz=None,
                iou=0.0, precision=0.0, visible_iou=0.0, margin=None,
                obs_pixels=obs_pixels, elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                reason='too_few_road_pixels',
            )

        vis_mask = (valid > 0) & (fog == 0)

        def score_root(root_xyz: np.ndarray) -> Tuple[float, float, float]:
            ren = self.camera.render_road_mask(root_xyz, expanded=expanded)
            ren_v = (ren > 0) & (valid > 0)
            inter = int((obs_v & ren_v).sum())
            union = int((obs_v | ren_v).sum())
            iou = inter / max(union, 1)
            prec = inter / max(obs_pixels, 1)
            inter_vis = int((obs_v & (ren > 0) & vis_mask).sum())
            union_vis = int(((obs_v | ((ren > 0) & vis_mask)) & vis_mask).sum())
            vis_iou = inter_vis / max(union_vis, 1)
            return iou, prec, vis_iou

        def refine_seed(init_root: Sequence[float], step_size: float = 2.5, maxiter: int = 90):
            init_arr = np.asarray(init_root, dtype=np.float64)
            simplex = np.vstack([init_arr, init_arr + np.diag([step_size, step_size, step_size])])

            def obj(x):
                iou, prec, _ = score_root(x)
                return -(0.85 * iou + 0.15 * prec)

            res = minimize(
                obj, init_arr, method='Nelder-Mead',
                options={'initial_simplex': simplex, 'xatol': 0.08, 'fatol': 1e-4, 'maxiter': maxiter},
            )
            iou, prec, vis_iou = score_root(res.x)
            return res.x, iou, prec, vis_iou

        # 1. Warm-Start 快速连续跟踪（省去全局模板匹配，兼顾迷雾章节）
        if warm_root is not None:
            r_x, iou, prec, vis_iou = refine_seed(warm_root, step_size=1.8, maxiter=55)
            if (iou >= 0.78 and prec >= 0.90) or (vis_iou >= 0.78 and prec >= 0.92):
                return LocalizationResult(
                    status='accepted', mode='warm', expanded=expanded,
                    root_xyz=(round(float(r_x[0]), 3), round(float(r_x[1]), 3), round(float(r_x[2]), 3)),
                    iou=round(iou, 4), precision=round(prec, 4), visible_iou=round(vis_iou, 4),
                    margin=None, obs_pixels=obs_pixels,
                    elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                )

        # 2. 已知 yaw 全局单角度粗搜
        canvas, x_min, z_max, density, half_tpl = self._coarse_raster(expanded)
        focal, cx, cy, out_w, out_h = self.camera.intrinsics(expanded=expanded)
        scale = self.world.minimap.extension_scale if expanded else 1.0
        c0 = np.asarray(self.world.minimap.local_xyz, dtype=np.float64) * scale
        c0[1] += self.world.median_y

        ys_p, xs_p = np.nonzero(obs_v)
        ray_cam = np.stack([(xs_p - cx) / focal, (cy - ys_p) / focal, np.ones_like(xs_p, dtype=np.float64)], axis=1)
        ray_z0 = ray_cam @ self.camera.r_cam_zero.T
        t_p = (self.world.median_y - c0[1]) / np.where(np.abs(ray_z0[:, 1]) > 1e-6, ray_z0[:, 1], -1.0)
        ok_p = t_p > 0.5
        wx = c0[0] + t_p[ok_p] * ray_z0[ok_p, 0]
        wz = c0[2] + t_p[ok_p] * ray_z0[ok_p, 2]

        tpl_sz = half_tpl * 2 + 1
        tpl = np.zeros((tpl_sz, tpl_sz), dtype=np.float32)
        tx = np.rint(wx * density + half_tpl).astype(np.int32)
        tz = np.rint(-wz * density + half_tpl).astype(np.int32)
        in_b = (tx >= 0) & (tx < tpl_sz) & (tz >= 0) & (tz < tpl_sz)
        tpl[tz[in_b], tx[in_b]] = 1.0

        yy_v, xx_v = np.mgrid[0:out_h:2, 0:out_w:2]
        m_v = valid[0:out_h:2, 0:out_w:2] > 0
        rc_v = np.stack([(xx_v[m_v] - cx) / focal, (cy - yy_v[m_v]) / focal, np.ones(int(m_v.sum()))], axis=1)
        rz_v = rc_v @ self.camera.r_cam_zero.T
        tv = (self.world.median_y - c0[1]) / np.where(np.abs(rz_v[:, 1]) > 1e-6, rz_v[:, 1], -1.0)
        ok_v = tv > 0.5
        vx = np.rint((c0[0] + tv[ok_v] * rz_v[ok_v, 0]) * density + half_tpl).astype(np.int32)
        vz = np.rint(-(c0[2] + tv[ok_v] * rz_v[ok_v, 2]) * density + half_tpl).astype(np.int32)
        in_v = (vx >= 0) & (vx < tpl_sz) & (vz >= 0) & (vz < tpl_sz)
        wgt = np.zeros((tpl_sz, tpl_sz), dtype=np.float32)
        wgt[vz[in_v], vx[in_v]] = 1.0

        wgt = cv2.dilate(wgt, np.ones((5, 5), np.uint8)).astype(np.float32)
        tpl = cv2.dilate(tpl, np.ones((3, 3), np.uint8)).astype(np.float32)

        inter_map = cv2.matchTemplate(canvas, tpl, cv2.TM_CCORR)
        ren_in_view = cv2.matchTemplate(canvas, wgt, cv2.TM_CCORR)
        score_map = inter_map / np.maximum(float(tpl.sum()) + ren_in_view - inter_map, 1.0)

        sm = score_map.copy()
        seeds = []
        nms_r = max(8, int(round(12.0 * density)))
        ry = self.camera.ry
        for _ in range(top_k):
            _, val, _, loc = cv2.minMaxLoc(sm)
            if val <= 0.05:
                break
            mx, my = loc
            rot_x = x_min + (mx + half_tpl) / density
            rot_z = z_max - (my + half_tpl) / density
            world_p = ry @ np.array([rot_x, self.world.median_y, rot_z], dtype=np.float64)
            _, local_y = self.world.navmesh.point_on_mesh([world_p[0], world_p[2]])
            world_p[1] = local_y + 1.4
            seeds.append(world_p)
            x0, x1 = max(0, mx - nms_r), min(sm.shape[1], mx + nms_r + 1)
            y0, y1 = max(0, my - nms_r), min(sm.shape[0], my + nms_r + 1)
            sm[y0:y1, x0:x1] = -1.0

        if not seeds:
            return LocalizationResult(
                status='rejected', mode='global', expanded=expanded, root_xyz=None,
                iou=0.0, precision=0.0, visible_iou=0.0, margin=None,
                obs_pixels=obs_pixels, elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 1),
                reason='no_coarse_seeds',
            )

        refined = []
        for s_root in seeds:
            r_x, iou, prec, vis_iou = refine_seed(s_root)
            refined.append((iou, prec, vis_iou, r_x))
        refined.sort(key=lambda item: item[0] * 0.85 + item[1] * 0.15, reverse=True)

        unique = []
        for item in refined:
            if all(np.hypot(item[3][0] - u[3][0], item[3][2] - u[3][2]) > OPTIMUM_DEDUP_WORLD for u in unique):
                unique.append(item)

        best = unique[0]
        second_iou = unique[1][0] if len(unique) > 1 else 0.0
        margin = best[0] - second_iou
        accepted = (
            (best[0] >= 0.72 and margin >= 0.10)
            or (best[2] >= 0.78 and best[1] >= 0.92 and margin >= 0.08)
        )
        return LocalizationResult(
            status='accepted' if accepted else 'needs_review',
            mode='global',
            expanded=expanded,
            root_xyz=(round(float(best[3][0]), 3), round(float(best[3][1]), 3), round(float(best[3][2]), 3)),
            iou=round(best[0], 4),
            precision=round(best[1], 4),
            visible_iou=round(best[2], 4),
            margin=round(margin, 4),
            obs_pixels=obs_pixels,
            elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 1),
            reason='' if accepted else 'low_iou_or_margin',
        )
