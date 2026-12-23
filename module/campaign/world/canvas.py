"""基于 bg_navi 3D 三角网的 WebUI 正射底图渲染与画布坐标换算。

底图按本章相机朝向 -yaw_deg 旋转，保证 WebUI 上看到的地图方向与游戏主视角、小地图完全一致，
并按地形高程着青蓝渐变色；全部 51 章均在内存中实时生成，无需磁盘静态 map.png。
"""

from functools import lru_cache
import hashlib
import math
from pathlib import Path
from typing import Sequence, Tuple

import cv2
import numpy as np

from module.campaign.world.catalog import (
    DEFAULT_CAMPAIGN_DATA_ROOT,
    load_chapter_triangles,
    load_manifest,
)

# 正射画布目标长边上限与留白（像素），兼顾清晰度与前端渲染带宽。
CANVAS_TARGET_MAX = 1400
CANVAS_PADDING_PX = 48


class ChapterCanvas:
    """单章 3D 世界坐标与 WebUI 2D 正射画布像素之间的确定性映射。"""

    def __init__(self, chapter: int, yaw_deg: float, triangles: np.ndarray):
        self.chapter = int(chapter)
        self.yaw_deg = float(yaw_deg)
        self.tris = np.asarray(triangles, dtype=np.float64)

        rad = math.radians(-self.yaw_deg)
        c, s = math.cos(rad), math.sin(rad)
        self._rot_y = np.array([[c, 0.0, s], [0.0, 1.0, 0.0], [-s, 0.0, c]], dtype=np.float64)

        pts = self.tris.reshape(-1, 3) @ self._rot_y.T
        self.min_x = float(pts[:, 0].min())
        self.max_x = float(pts[:, 0].max())
        self.min_z = float(pts[:, 2].min())
        self.max_z = float(pts[:, 2].max())
        self.min_y = float(pts[:, 1].min())
        self.max_y = float(pts[:, 1].max())

        span_x = max(self.max_x - self.min_x, 1.0)
        span_z = max(self.max_z - self.min_z, 1.0)
        usable = CANVAS_TARGET_MAX - 2 * CANVAS_PADDING_PX
        self.scale = usable / max(span_x, span_z)
        self.width = int(math.ceil(span_x * self.scale)) + 2 * CANVAS_PADDING_PX
        self.height = int(math.ceil(span_z * self.scale)) + 2 * CANVAS_PADDING_PX
        self.size: Tuple[int, int] = (self.width, self.height)

    def world_to_canvas(self, xyz: Sequence[float]) -> Tuple[float, float]:
        """将 3D 世界坐标 (x, y, z) 映射到 WebUI 底图画布像素 (cx, cy)。"""
        p = np.asarray(xyz, dtype=np.float64)
        rot = self._rot_y @ p
        cx = (rot[0] - self.min_x) * self.scale + CANVAS_PADDING_PX
        cy = (self.max_z - rot[2]) * self.scale + CANVAS_PADDING_PX
        return (round(float(cx), 1), round(float(cy), 1))

    def render_png(self) -> Tuple[bytes, str]:
        """实时渲染带网格背景与高程青蓝着色的正射 PNG 字节流与短摘要。"""
        canvas = np.full((self.height, self.width, 3), (24, 18, 13), dtype=np.uint8)  # BGR 深蓝灰底

        # 轻量化参考网格（每 10 世界单位一条细线）
        step_px = max(24, int(round(10.0 * self.scale)))
        for x in range(CANVAS_PADDING_PX, self.width, step_px):
            cv2.line(canvas, (x, 0), (x, self.height), (34, 27, 20), 1)
        for y in range(CANVAS_PADDING_PX, self.height, step_px):
            cv2.line(canvas, (0, y), (self.width, y), (34, 27, 20), 1)

        # 按三角面平均高程从低到高绘制，高架/上层自然覆盖下层
        tri_rot = (self.tris.reshape(-1, 3) @ self._rot_y.T).reshape(-1, 3, 3)
        tri_y = tri_rot[:, :, 1].mean(axis=1)
        order = np.argsort(tri_y)
        y_span = max(self.max_y - self.min_y, 1e-3)

        road_mask = np.zeros((self.height, self.width), dtype=np.uint8)
        px = np.rint((tri_rot[:, :, 0] - self.min_x) * self.scale + CANVAS_PADDING_PX).astype(np.int32)
        py = np.rint((self.max_z - tri_rot[:, :, 2]) * self.scale + CANVAS_PADDING_PX).astype(np.int32)
        polys = np.stack([px, py], axis=2)

        for ti in order:
            t = max(0.0, min(1.0, (float(tri_y[ti]) - self.min_y) / y_span))
            # BGR 渐变：低地深海蓝 -> 高台亮青蓝
            b = int(round(145 + 75 * t))
            g = int(round(88 + 92 * t))
            r = int(round(20 + 48 * t))
            cv2.fillPoly(canvas, [polys[ti]], (b, g, r))
            cv2.fillPoly(road_mask, [polys[ti]], 255)

        # 外轮廓亮边，提升小路与边缘辨识度
        contours, _ = cv2.findContours(road_mask, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
        cv2.drawContours(canvas, contours, -1, (245, 210, 120), 2, cv2.LINE_AA)

        ok, encoded = cv2.imencode('.png', canvas)
        if not ok:
            raise RuntimeError(f'第 {self.chapter} 章正射底图编码失败。')
        data = encoded.tobytes()
        digest = hashlib.sha256(data).hexdigest()[:16]
        return data, digest


@lru_cache(maxsize=32)
def get_chapter_canvas(chapter: int, root: Path = DEFAULT_CAMPAIGN_DATA_ROOT) -> ChapterCanvas:
    """获取单章缓存的 ChapterCanvas 坐标映射器。"""
    chapter = int(chapter)
    root = Path(root)
    manifest = load_manifest(root)
    yaw_deg = None
    for entry in manifest.get('chapters', []):
        if int(entry['chapter']) == chapter:
            yaw_deg = float(entry['yaw_deg'])
            break
    if yaw_deg is None:
        raise KeyError(f'manifest.json 中未找到第 {chapter} 章的相机朝向。')
    tris = load_chapter_triangles(chapter, root)
    return ChapterCanvas(chapter, yaw_deg, tris)


@lru_cache(maxsize=16)
def render_chapter_map_png(chapter: int, root: Path = DEFAULT_CAMPAIGN_DATA_ROOT) -> Tuple[bytes, str, Tuple[int, int]]:
    """渲染并缓存单章 WebUI 正射 PNG，返回 (png_bytes, sha256_prefix, (width, height))。"""
    canvas = get_chapter_canvas(chapter, root)
    data, digest = canvas.render_png()
    return data, digest, canvas.size
