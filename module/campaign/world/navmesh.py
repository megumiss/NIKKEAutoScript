"""基于游戏原生 bg_navi 3D 三角网的 NavMesh 射线求交、动态光幕断边与 3D A* 寻路。

立体交叉道路（高架桥、上下层平台）的三维顶点 y 值不同，顶点焊接按三维空间哈希进行，
天然保持上下层独立连通、绝不误连通。传送门作为带动作标记的跨区图边接入 A*。
"""

from collections import defaultdict, deque
from dataclasses import dataclass
import heapq
import math
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

import numpy as np

from module.campaign.world.schema import DoorObj, PortalPair, TriggerObj

# 三维顶点空间焊接精度（世界单位）：吸收导出时的微小浮点抖动，同时不合并不同高程层。
VERTEX_WELD_TOL = 0.05
# 门宽度两侧外扩余量（世界单位），防止窄路门边缘留出斜向缝隙。
DOOR_CUT_MARGIN = 0.8
# 判定门线段与三角边属于同一高程层的最大垂直差（世界单位）。
DOOR_VERTICAL_TOL = 2.5
# 传送门跳边的等效步行代价，鼓励直走同层道路、需要跨区时再走传送门。
PORTAL_EDGE_COST = 8.0


@dataclass(frozen=True)
class NavSegment:
    """一段连续步行路点，或一次传送门跳转。"""

    kind: str                       # 'walk' | 'portal'
    points: Tuple[Tuple[float, float, float], ...]
    portal_id: Optional[str] = None
    enter_pos: Optional[Tuple[float, float, float]] = None
    exit_pos: Optional[Tuple[float, float, float]] = None


@dataclass(frozen=True)
class NavPath:
    """完整的 3D 寻路结果（已按同层通道做拉直简化）。"""

    points: Tuple[Tuple[float, float, float], ...]
    segments: Tuple[NavSegment, ...]
    distance: float
    uses_portal: bool


def _segments_intersect_2d(a1: np.ndarray, a2: np.ndarray, b1: np.ndarray, b2: np.ndarray) -> bool:
    """判断 2D 平面上两闭合线段 a1-a2 与 b1-b2 是否相交（含端点接触）。"""
    def cross(o, p, q):
        return (p[0] - o[0]) * (q[1] - o[1]) - (p[1] - o[1]) * (q[0] - o[0])

    if (max(a1[0], a2[0]) < min(b1[0], b2[0]) - 1e-6 or
            max(b1[0], b2[0]) < min(a1[0], a2[0]) - 1e-6 or
            max(a1[1], a2[1]) < min(b1[1], b2[1]) - 1e-6 or
            max(b1[1], b2[1]) < min(a1[1], a2[1]) - 1e-6):
        return False
    d1 = cross(a1, a2, b1)
    d2 = cross(a1, a2, b2)
    d3 = cross(b1, b2, a1)
    d4 = cross(b1, b2, a2)
    if ((d1 > 0 and d2 < 0) or (d1 < 0 and d2 > 0)) and ((d3 > 0 and d4 < 0) or (d3 < 0 and d4 > 0)):
        return True
    eps = 1e-6
    return abs(d1) <= eps or abs(d2) <= eps or abs(d3) <= eps or abs(d4) <= eps


def _point_to_segment_dist_2d(p: np.ndarray, a: np.ndarray, b: np.ndarray) -> float:
    ab = b - a
    denom = float(ab[0] * ab[0] + ab[1] * ab[1])
    if denom < 1e-9:
        return float(np.hypot(p[0] - a[0], p[1] - a[1]))
    t = max(0.0, min(1.0, float(((p[0] - a[0]) * ab[0] + (p[1] - a[1]) * ab[1]) / denom)))
    proj = a + t * ab
    return float(np.hypot(p[0] - proj[0], p[1] - proj[1]))


def _point_side_2d(p: np.ndarray, b1: np.ndarray, b2: np.ndarray) -> int:
    """返回 2D 点 p 相对有向线段 b1->b2 的侧别（+1 / -1 / 0），用于切分跨门大三角形。"""
    cross = float((b2[0] - b1[0]) * (p[1] - b1[1]) - (b2[1] - b1[1]) * (p[0] - b1[0]))
    if cross > 1e-4:
        return 1
    if cross < -1e-4:
        return -1
    return 0


class NavMesh:
    """单章 bg_navi 3D 三角网几何查询与图寻路引擎。"""

    def __init__(self, triangles: np.ndarray):
        self.tris = np.ascontiguousarray(triangles, dtype=np.float64)   # (N, 3, 3)
        self.num_tris = int(len(self.tris))
        self.v0 = self.tris[:, 0, :]
        self.v1 = self.tris[:, 1, :]
        self.v2 = self.tris[:, 2, :]
        self.e1 = self.v1 - self.v0
        self.e2 = self.v2 - self.v0
        self.centers = self.tris.mean(axis=1)                           # (N, 3)
        self.median_y = float(np.median(self.tris[:, :, 1])) if self.num_tris else 0.0

        # 预计算 2D 重心坐标分母与三角 2D AABB，加速 point_on_mesh、locate_triangle 与门断边筛选
        self._x0, self._z0 = self.v0[:, 0], self.v0[:, 2]
        self._x1, self._z1 = self.v1[:, 0], self.v1[:, 2]
        self._x2, self._z2 = self.v2[:, 0], self.v2[:, 2]
        self._denom = (self._z1 - self._z2) * (self._x0 - self._x2) + (self._x2 - self._x1) * (self._z0 - self._z2)
        self._valid_2d = np.abs(self._denom) > 1e-6
        self._safe_denom = np.where(self._valid_2d, self._denom, 1.0)
        self._tri_xmin = np.minimum(np.minimum(self._x0, self._x1), self._x2)
        self._tri_xmax = np.maximum(np.maximum(self._x0, self._x1), self._x2)
        self._tri_zmin = np.minimum(np.minimum(self._z0, self._z1), self._z2)
        self._tri_zmax = np.maximum(np.maximum(self._z0, self._z1), self._z2)

        # 按关闭门集合与传送门组合缓存拓扑断边与图边，避免同轮多次寻路重复全网扫描
        self._door_cache: Dict[
            Tuple[Tuple[str, ...], float],
            Tuple[
                List[Tuple[np.ndarray, np.ndarray, float]],
                Set[Tuple[int, int]],
                Dict[int, List[Tuple[np.ndarray, np.ndarray, float]]],
            ],
        ] = {}
        self._portal_cache: Dict[
            Tuple[Tuple[str, Tuple[float, float, float], Tuple[float, float, float], bool], ...],
            Dict[int, List[Tuple[int, PortalPair, bool]]],
        ] = {}

        # 构建共享边三角邻接表: adj[ti] = [(neighbor_ti, cost, p_left, p_right, edge_mid), ...]
        self.adj: List[List[Tuple[int, float, np.ndarray, np.ndarray, np.ndarray]]] = [[] for _ in range(self.num_tris)]
        self._build_adjacency()

    def _build_adjacency(self):
        """按三维空间哈希焊接顶点并建立共享边邻接表。"""
        inv_tol = 1.0 / VERTEX_WELD_TOL
        vertex_map: Dict[Tuple[int, int, int], int] = {}
        tri_vids = np.empty((self.num_tris, 3), dtype=np.int32)
        verts_list: List[np.ndarray] = []

        for ti in range(self.num_tris):
            for k in range(3):
                pt = self.tris[ti, k]
                key = (int(round(pt[0] * inv_tol)), int(round(pt[1] * inv_tol)), int(round(pt[2] * inv_tol)))
                vid = vertex_map.get(key)
                if vid is None:
                    vid = len(verts_list)
                    vertex_map[key] = vid
                    verts_list.append(pt)
                tri_vids[ti, k] = vid

        edge_to_tris: Dict[Tuple[int, int], List[int]] = defaultdict(list)
        for ti in range(self.num_tris):
            a, b, c = int(tri_vids[ti, 0]), int(tri_vids[ti, 1]), int(tri_vids[ti, 2])
            for u, v in ((a, b), (b, c), (c, a)):
                if u == v:
                    continue
                ekey = (u, v) if u < v else (v, u)
                edge_to_tris[ekey].append(ti)

        for (u, v), owners in edge_to_tris.items():
            if len(owners) < 2:
                continue
            pu = verts_list[u]
            pv = verts_list[v]
            mid = (pu + pv) * 0.5
            for i in range(len(owners)):
                ti = owners[i]
                ci = self.centers[ti]
                for j in range(i + 1, len(owners)):
                    tj = owners[j]
                    cj = self.centers[tj]
                    cost = float(np.linalg.norm(ci - cj))
                    self.adj[ti].append((tj, cost, pu, pv, mid))
                    self.adj[tj].append((ti, cost, pu, pv, mid))

    # ------------------------------------------------------------------
    # 空间几何查询
    # ------------------------------------------------------------------

    def raycast(self, origin: np.ndarray, direction: np.ndarray, y_offset: float = 0.0):
        """向量化 Möller–Trumbore 射线求交，返回 (hit_xyz, tri_idx, on_mesh)。

        y_offset 用于将导航网格整体向上偏移到小地图标记图层高度后再求交，
        命中后自动减回 y_offset 还原地面坐标。未命中时退回与 y=median_y 平面的交点。
        """
        cam = np.asarray(origin, dtype=np.float64)
        ray = np.asarray(direction, dtype=np.float64)
        norm = float(np.linalg.norm(ray))
        if norm < 1e-12 or self.num_tris == 0:
            return None, -1, False
        ray = ray / norm

        v0 = self.v0 if y_offset == 0.0 else (self.v0 + np.array([0.0, y_offset, 0.0]))
        pvec = np.cross(ray[None, :], self.e2)
        det = np.einsum('ij,ij->i', self.e1, pvec)
        valid = np.abs(det) > 1e-8
        inv_det = np.where(valid, 1.0 / np.where(valid, det, 1.0), 0.0)
        tvec = cam[None, :] - v0
        u = np.einsum('ij,ij->i', tvec, pvec) * inv_det
        qvec = np.cross(tvec, self.e1)
        v = np.einsum('ij,j->i', qvec, ray) * inv_det
        t = np.einsum('ij,ij->i', self.e2, qvec) * inv_det

        hit = valid & (u >= -1e-4) & (v >= -1e-4) & (u + v <= 1.0 + 1e-4) & (t > 0.1)
        if np.any(hit):
            idx = int(np.argmin(np.where(hit, t, np.inf)))
            pt = cam + t[idx] * ray
            pt[1] -= y_offset
            return pt, idx, True

        if abs(ray[1]) > 1e-6:
            t_plane = (self.median_y + y_offset - cam[1]) / ray[1]
            if t_plane > 0.1:
                pt = cam + t_plane * ray
                pt[1] -= y_offset
                return pt, -1, False
        return None, -1, False

    def point_on_mesh(self, xz: Sequence[float], ref_y: Optional[float] = None, tol_xz: float = 0.8) -> Tuple[bool, float]:
        """判断 XZ 坐标是否位于可行走三角面内，返回 (on_mesh, ground_y)。"""
        if self.num_tris == 0:
            return False, self.median_y
        x, z = float(xz[0]), float(xz[1])
        a = np.where(self._valid_2d, ((self._z1 - self._z2) * (x - self._x2) + (self._x2 - self._x1) * (z - self._z2)) / self._safe_denom, -1.0)
        b = np.where(self._valid_2d, ((self._z2 - self._z0) * (x - self._x2) + (self._x0 - self._x2) * (z - self._z2)) / self._safe_denom, -1.0)
        c = 1.0 - a - b
        inside = self._valid_2d & (a >= -1e-3) & (b >= -1e-3) & (c >= -1e-3)
        if np.any(inside):
            idxs = np.flatnonzero(inside)
            ys = a[idxs] * self.v0[idxs, 1] + b[idxs] * self.v1[idxs, 1] + c[idxs] * self.v2[idxs, 1]
            if ref_y is not None:
                pick = int(np.argmin(np.abs(ys - float(ref_y))))
                return True, float(ys[pick])
            return True, float(np.median(ys))

        d_xz = np.hypot(self.centers[:, 0] - x, self.centers[:, 2] - z)
        if ref_y is not None:
            near = np.flatnonzero(d_xz <= max(tol_xz, 2.5))
            if len(near):
                pick = near[int(np.argmin(d_xz[near] + np.abs(self.centers[near, 1] - float(ref_y)) * 0.5))]
                return bool(d_xz[pick] <= tol_xz), float(self.centers[pick, 1])
        nearest = int(np.argmin(d_xz))
        return bool(d_xz[nearest] <= tol_xz), float(self.centers[nearest, 1])

    def locate_triangle(self, xyz: Sequence[float], max_dist: float = 6.0) -> int:
        """定位 3D 点所属（或最近）的三角面索引；超出 max_dist 返回 -1。"""
        if self.num_tris == 0:
            return -1
        x, y, z = float(xyz[0]), float(xyz[1]), float(xyz[2])
        a = np.where(self._valid_2d, ((self._z1 - self._z2) * (x - self._x2) + (self._x2 - self._x1) * (z - self._z2)) / self._safe_denom, -1.0)
        b = np.where(self._valid_2d, ((self._z2 - self._z0) * (x - self._x2) + (self._x0 - self._x2) * (z - self._z2)) / self._safe_denom, -1.0)
        c = 1.0 - a - b
        inside = self._valid_2d & (a >= -1e-3) & (b >= -1e-3) & (c >= -1e-3)
        if np.any(inside):
            idxs = np.flatnonzero(inside)
            ys = a[idxs] * self.v0[idxs, 1] + b[idxs] * self.v1[idxs, 1] + c[idxs] * self.v2[idxs, 1]
            best = int(np.argmin(np.abs(ys - y)))
            if abs(float(ys[best]) - y) <= 3.5:
                return int(idxs[best])

        # 未落入精确面内时吸附到最近三维三角中心（处理路边点或微小偏移）
        d3 = np.linalg.norm(self.centers - np.array([x, y, z]), axis=1)
        best_i = int(np.argmin(d3))
        return best_i if float(d3[best_i]) <= max_dist else -1

    # ------------------------------------------------------------------
    # 动态光幕断边与 3D A* 寻路
    # ------------------------------------------------------------------

    def _door_segments(self, closed_doors: Iterable[DoorObj], margin: float = DOOR_CUT_MARGIN) -> List[Tuple[np.ndarray, np.ndarray, float]]:
        segs = []
        for door in closed_doors:
            p1, p2 = door.segment_3d(extra_margin=margin)
            segs.append((p1[[0, 2]], p2[[0, 2]], float(door.pos[1])))
        return segs

    def _door_topology(
        self,
        closed_doors: Iterable[DoorObj],
        margin: float = DOOR_CUT_MARGIN,
    ) -> Tuple[
        List[Tuple[np.ndarray, np.ndarray, float]],
        Set[Tuple[int, int]],
        Dict[int, List[Tuple[np.ndarray, np.ndarray, float]]],
    ]:
        """按关闭门集合缓存门线段、切断的三角邻接边与跨门三角形映射，避免同轮重复全网扫描。"""
        closed_list = list(closed_doors)
        if not closed_list:
            return [], set(), {}
        cache_key = (tuple(sorted(d.id for d in closed_list)), float(margin))
        cached = self._door_cache.get(cache_key)
        if cached is not None:
            return cached

        door_segs = self._door_segments(closed_list, margin=margin)
        straddling: Dict[int, List[Tuple[np.ndarray, np.ndarray, float]]] = defaultdict(list)
        strad_by_door: List[Set[int]] = [set() for _ in door_segs]

        for di, (b1, b2, door_y) in enumerate(door_segs):
            bx0 = min(float(b1[0]), float(b2[0])) - 1e-4
            bx1 = max(float(b1[0]), float(b2[0])) + 1e-4
            bz0 = min(float(b1[1]), float(b2[1])) - 1e-4
            bz1 = max(float(b1[1]), float(b2[1])) + 1e-4
            cand_tris = np.flatnonzero(
                (np.abs(self.centers[:, 1] - door_y) <= DOOR_VERTICAL_TOL)
                & (self._tri_xmax >= bx0) & (self._tri_xmin <= bx1)
                & (self._tri_zmax >= bz0) & (self._tri_zmin <= bz1)
            )
            for ti in cand_tris.tolist():
                pts2 = self.tris[ti][:, [0, 2]]
                if (
                    _segments_intersect_2d(pts2[0], pts2[1], b1, b2)
                    or _segments_intersect_2d(pts2[1], pts2[2], b1, b2)
                    or _segments_intersect_2d(pts2[2], pts2[0], b1, b2)
                ):
                    straddling[ti].append((b1, b2, door_y))
                    strad_by_door[di].add(ti)

        # 仅在门 AABB 附近候选三角形邻接边上执行精确断边检测，结果与全图扫描严格一致
        blocked: Set[Tuple[int, int]] = set()
        for di, (b1, b2, door_y) in enumerate(door_segs):
            bx0 = min(float(b1[0]), float(b2[0])) - 0.65
            bx1 = max(float(b1[0]), float(b2[0])) + 0.65
            bz0 = min(float(b1[1]), float(b2[1])) - 0.65
            bz1 = max(float(b1[1]), float(b2[1])) + 0.65
            # 质心连线穿越门的两相邻三角至少有一方或共享边位于门邻域；放宽至邻接三角的并集包围盒
            near_tris = np.flatnonzero(
                (np.abs(self.centers[:, 1] - door_y) <= DOOR_VERTICAL_TOL + 3.0)
                & (self._tri_xmax >= bx0 - 8.0) & (self._tri_xmin <= bx1 + 8.0)
                & (self._tri_zmax >= bz0 - 8.0) & (self._tri_zmin <= bz1 + 8.0)
            )
            seen_edges: Set[Tuple[int, int]] = set()
            for ti in near_tris.tolist():
                ci_2d = self.centers[ti][[0, 2]]
                for tj, _, pu, pv, mid in self.adj[ti]:
                    ekey = (ti, tj) if ti < tj else (tj, ti)
                    if ekey in seen_edges or ekey in blocked:
                        continue
                    seen_edges.add(ekey)
                    if abs(float(mid[1]) - door_y) > DOOR_VERTICAL_TOL:
                        continue
                    pu_2d = pu[[0, 2]]
                    pv_2d = pv[[0, 2]]
                    cj_2d = self.centers[tj][[0, 2]]
                    edge_cut = (
                        _segments_intersect_2d(pu_2d, pv_2d, b1, b2)
                        or _point_to_segment_dist_2d(mid[[0, 2]], b1, b2) <= 0.6
                    )
                    centroid_cut = (
                        ti not in strad_by_door[di]
                        and tj not in strad_by_door[di]
                        and _segments_intersect_2d(ci_2d, cj_2d, b1, b2)
                    )
                    if edge_cut or centroid_cut:
                        blocked.add((ti, tj))
                        blocked.add((tj, ti))

        result = (door_segs, blocked, dict(straddling))
        if len(self._door_cache) >= 128:
            self._door_cache.clear()
        self._door_cache[cache_key] = result
        return result

    def _straddling_doors_by_tri(
        self,
        door_segs: Sequence[Tuple[np.ndarray, np.ndarray, float]],
    ) -> Dict[int, List[Tuple[np.ndarray, np.ndarray, float]]]:
        """找出被关门线段横穿的三角面，防止单块巨型三角面内部穿门而过。"""
        if not door_segs:
            return {}
        straddling: Dict[int, List[Tuple[np.ndarray, np.ndarray, float]]] = defaultdict(list)
        for b1, b2, door_y in door_segs:
            bx0 = min(float(b1[0]), float(b2[0])) - 1e-4
            bx1 = max(float(b1[0]), float(b2[0])) + 1e-4
            bz0 = min(float(b1[1]), float(b2[1])) - 1e-4
            bz1 = max(float(b1[1]), float(b2[1])) + 1e-4
            cand_tris = np.flatnonzero(
                (np.abs(self.centers[:, 1] - door_y) <= DOOR_VERTICAL_TOL)
                & (self._tri_xmax >= bx0) & (self._tri_xmin <= bx1)
                & (self._tri_zmax >= bz0) & (self._tri_zmin <= bz1)
            )
            for ti in cand_tris.tolist():
                pts2 = self.tris[ti][:, [0, 2]]
                if (
                    _segments_intersect_2d(pts2[0], pts2[1], b1, b2)
                    or _segments_intersect_2d(pts2[1], pts2[2], b1, b2)
                    or _segments_intersect_2d(pts2[2], pts2[0], b1, b2)
                ):
                    straddling[ti].append((b1, b2, door_y))
        return straddling

    def blocked_edges_for_doors(self, closed_doors: Iterable[DoorObj], margin: float = DOOR_CUT_MARGIN) -> Set[Tuple[int, int]]:
        """计算关闭状态光幕门在 3D NavMesh 上切断的三角邻接边集合。

        对被某扇门横穿的跨门三角形（straddling），仅切断真正与门相交或紧贴门体的共享边，
        不对其套用粗粒度的质心连线断边——避免像 Ch24 Normal 出生点三角形那样把门同侧的安全通行边一并封死，
        跨门三角形内部的穿门隔离交由状态增广 (tri_idx, side_key) 精确处理。
        """
        _, blocked, _ = self._door_topology(closed_doors, margin=margin)
        return blocked

    def path_blocked_by_doors(
        self,
        points: Sequence[Sequence[float]],
        closed_doors: Sequence[DoorObj],
        margin: float = DOOR_CUT_MARGIN,
    ) -> List[DoorObj]:
        """判断给定 3D 折线是否直接穿过任何一扇同层关闭光幕门，返回撞上的门列表。"""
        closed_list = list(closed_doors)
        if not closed_list or len(points) < 2:
            return []
        pts = [np.asarray(p, dtype=np.float64) for p in points]
        hit: List[DoorObj] = []
        for door in closed_list:
            d1, d2 = door.segment_3d(extra_margin=margin)
            b1, b2 = d1[[0, 2]], d2[[0, 2]]
            dy = float(door.pos[1])
            for i in range(len(pts) - 1):
                if abs(0.5 * (pts[i][1] + pts[i + 1][1]) - dy) <= DOOR_VERTICAL_TOL:
                    if _segments_intersect_2d(pts[i][[0, 2]], pts[i + 1][[0, 2]], b1, b2):
                        hit.append(door)
                        break
        return hit

    def compute_tri_zones(
        self,
        start_xyz: Sequence[float],
        doors: Sequence[DoorObj],
        triggers: Sequence[TriggerObj],
        portal_sets: Sequence[PortalPair],
    ) -> Tuple[Dict[int, int], int]:
        """按开局关门 + 绑定机关逐层解锁做精确 BFS 分区，返回 (tri_idx -> zone_idx, zone_count)。

        与静态路线同源，且使用跨门三角形防穿墙判定，确保贴门/隔墙时小队分区号严格准确。
        """
        t_start = self.locate_triangle(start_xyz)
        if t_start < 0:
            return {}, 1
        trig_tris: Dict[str, int] = {tr.id: self.locate_triangle(tr.pos) for tr in triggers}
        # 同机关互斥可重复双光幕（一扇 start_state=0、一扇 start_state=1）暂缓初始开门至次轮释放，与静态路线同源
        doors_by_trig: Dict[str, List[DoorObj]] = defaultdict(list)
        for d in doors:
            for tid in d.bind_trigger_ids:
                doors_by_trig[tid].append(d)
        deferred_toggle_doors: Dict[str, List[str]] = {}
        toggle_closed_doors: Dict[str, List[str]] = {}
        for tid, dlist in doors_by_trig.items():
            closed_rep = [d.id for d in dlist if d.repeatable and d.start_state == 0]
            open_rep = [d.id for d in dlist if d.repeatable and d.start_state == 1]
            if closed_rep and open_rep:
                deferred_toggle_doors[tid] = open_rep
                toggle_closed_doors[tid] = closed_rep
        deferred_open_ids: Set[str] = {did for dids in deferred_toggle_doors.values() for did in dids}

        open_door_ids: Set[str] = {
            d.id for d in doors if d.start_state == 1 and d.id not in deferred_open_ids
        }
        unlocked_portal_ids: Set[str] = {ps.id for ps in portal_sets if not ps.bind_trigger_ids}
        tri_zone: Dict[int, int] = {}
        start_2d = np.asarray(start_xyz, dtype=np.float64)[[0, 2]]

        zone_idx = 0
        while True:
            cur_closed = [d for d in doors if d.id not in open_door_ids]
            cur_portals = [ps for ps in portal_sets if ps.id in unlocked_portal_ids]
            _, blocked, straddling = self._door_topology(cur_closed)
            p_adj = self._portal_graph_edges(cur_portals)

            def _side_key(ti: int, pt2: np.ndarray) -> Tuple[int, ...]:
                dlist = straddling.get(ti)
                if not dlist:
                    return ()
                return tuple(_point_side_2d(pt2, b1, b2) for b1, b2, _ in dlist)

            start_sk = _side_key(t_start, start_2d)
            vis_states: Set[Tuple[int, Tuple[int, ...]]] = {(t_start, start_sk)}
            state_pt: Dict[Tuple[int, Tuple[int, ...]], np.ndarray] = {(t_start, start_sk): start_2d}
            vis_tris: Set[int] = {t_start}
            q = deque([(t_start, start_sk)])
            while q:
                cur, cur_sk = q.popleft()
                cur_pt = state_pt[(cur, cur_sk)]
                cur_strad = straddling.get(cur)
                for nxt, _, _, _, mid in self.adj[cur]:
                    if (cur, nxt) in blocked:
                        continue
                    mid_2d = mid[[0, 2]]
                    if cur_strad and any(_segments_intersect_2d(cur_pt, mid_2d, b1, b2) for b1, b2, _ in cur_strad):
                        continue
                    nxt_sk = _side_key(nxt, mid_2d)
                    nst = (nxt, nxt_sk)
                    if nst in vis_states:
                        continue
                    vis_states.add(nst)
                    state_pt[nst] = mid_2d
                    vis_tris.add(nxt)
                    q.append(nst)
                for nxt, pair, reverse in p_adj.get(cur, ()):
                    enter_p = np.asarray(pair.exit_pos if reverse else pair.enter_pos, dtype=np.float64)[[0, 2]]
                    if cur_strad and any(_segments_intersect_2d(cur_pt, enter_p, b1, b2) for b1, b2, _ in cur_strad):
                        continue
                    exit_p = np.asarray(pair.enter_pos if reverse else pair.exit_pos, dtype=np.float64)[[0, 2]]
                    nxt_sk = _side_key(nxt, exit_p)
                    nst = (nxt, nxt_sk)
                    if nst in vis_states:
                        continue
                    vis_states.add(nst)
                    state_pt[nst] = exit_p
                    vis_tris.add(nxt)
                    q.append(nst)

            for ti in vis_tris:
                if ti not in tri_zone:
                    tri_zone[ti] = zone_idx

            reach_tids = {
                tr.id for tr in triggers
                if trig_tris.get(tr.id, -1) in vis_tris
                and (
                    not straddling.get(trig_tris[tr.id])
                    or (trig_tris[tr.id], _side_key(trig_tris[tr.id], np.asarray(tr.pos, dtype=np.float64)[[0, 2]])) in vis_states
                )
            }
            new_doors = [
                d for d in cur_closed
                if d.id not in deferred_open_ids and any(tid in reach_tids for tid in d.bind_trigger_ids)
            ]
            ready_deferred: List[Tuple[str, List[str]]] = []
            for tid, dids in list(deferred_toggle_doors.items()):
                if tid in reach_tids and all(cid in open_door_ids for cid in toggle_closed_doors.get(tid, ())):
                    still_closed = [did for did in dids if did not in open_door_ids]
                    if still_closed:
                        ready_deferred.append((tid, still_closed))
            new_portals = [
                ps for ps in portal_sets
                if ps.id not in unlocked_portal_ids and any(tid in reach_tids for tid in ps.bind_trigger_ids)
            ]
            if not new_doors and not new_portals and not ready_deferred:
                break
            for d in new_doors:
                open_door_ids.add(d.id)
            for tid, dids in ready_deferred:
                for did in dids:
                    open_door_ids.add(did)
                    deferred_open_ids.discard(did)
                deferred_toggle_doors.pop(tid, None)
            for ps in new_portals:
                unlocked_portal_ids.add(ps.id)
            zone_idx += 1

        return tri_zone, zone_idx + 1

    def _portal_graph_edges(self, portal_pairs: Iterable[PortalPair]) -> Dict[int, List[Tuple[int, PortalPair, bool]]]:
        """将成对传送门映射到三角面索引之间的跨区跳转边（按传送门配置缓存）。"""
        pairs = list(portal_pairs)
        if not pairs:
            return {}
        cache_key = tuple(
            (p.id, tuple(p.enter_pos), tuple(p.exit_pos), bool(p.directed))
            for p in pairs
        )
        cached = self._portal_cache.get(cache_key)
        if cached is not None:
            return cached
        edges: Dict[int, List[Tuple[int, PortalPair, bool]]] = defaultdict(list)
        for pair in pairs:
            t_enter = self.locate_triangle(pair.enter_pos, max_dist=5.0)
            t_exit = self.locate_triangle(pair.exit_pos, max_dist=5.0)
            if t_enter < 0 or t_exit < 0 or t_enter == t_exit:
                continue
            edges[t_enter].append((t_exit, pair, False))
            if not pair.directed:
                edges[t_exit].append((t_enter, pair, True))
        res = dict(edges)
        if len(self._portal_cache) >= 64:
            self._portal_cache.clear()
        self._portal_cache[cache_key] = res
        return res

    def _segment_walkable_3d(self, p_start: np.ndarray, p_end: np.ndarray,
                             blocked_door_segs: Sequence[Tuple[np.ndarray, np.ndarray, float]],
                             avoid_arr: np.ndarray, avoid_radius: float) -> bool:
        """检查 3D 直线段是否全程贴合导航网格且未穿过关门线段或避让区（用于路径拉直）。"""
        dist = float(np.linalg.norm(p_end - p_start))
        if dist < 1e-4:
            return True
        if abs(p_end[1] - p_start[1]) > 2.0 and dist < 2.0:
            return False
        a2, b2 = p_start[[0, 2]], p_end[[0, 2]]
        mid_y = 0.5 * (p_start[1] + p_end[1])
        for d1, d2, dy in blocked_door_segs:
            if abs(mid_y - dy) <= DOOR_VERTICAL_TOL and _segments_intersect_2d(a2, b2, d1, d2):
                return False

        steps = max(2, int(math.ceil(dist / 0.8)))
        if len(avoid_arr) and avoid_radius > 0.0:
            alphas_all = np.arange(1, steps, dtype=np.float64) / steps
            pts_all = p_start[None, :] * (1.0 - alphas_all[:, None]) + p_end[None, :] * alphas_all[:, None]
            diff = pts_all[:, None, :] - avoid_arr[None, :, :]
            if bool(np.any(np.einsum('ijk,ijk->ij', diff, diff) < avoid_radius * avoid_radius)):
                return False

        def _points_on_mesh_batch(batch_pts: np.ndarray) -> bool:
            """对一小批采样点用紧凑 2D AABB 筛候选三角形并批量校验贴合。"""
            xmin = float(batch_pts[:, 0].min()) - 0.6
            xmax = float(batch_pts[:, 0].max()) + 0.6
            zmin = float(batch_pts[:, 2].min()) - 0.6
            zmax = float(batch_pts[:, 2].max()) + 0.6
            cand = np.flatnonzero(
                (self._tri_xmax >= xmin) & (self._tri_xmin <= xmax)
                & (self._tri_zmax >= zmin) & (self._tri_zmin <= zmax)
            )
            if len(cand) == 0:
                return False
            xs = batch_pts[:, 0:1]
            ys = batch_pts[:, 1:2]
            zs = batch_pts[:, 2:3]
            x0 = self._x0[cand][None, :]
            z0 = self._z0[cand][None, :]
            x1 = self._x1[cand][None, :]
            z1 = self._z1[cand][None, :]
            x2 = self._x2[cand][None, :]
            z2 = self._z2[cand][None, :]
            sd = self._safe_denom[cand][None, :]
            valid = self._valid_2d[cand][None, :]
            a = ((z1 - z2) * (xs - x2) + (x2 - x1) * (zs - z2)) / sd
            b = ((z2 - z0) * (xs - x2) + (x0 - x2) * (zs - z2)) / sd
            c = 1.0 - a - b
            inside = valid & (a >= -1e-3) & (b >= -1e-3) & (c >= -1e-3)
            gy = a * self.v0[cand, 1][None, :] + b * self.v1[cand, 1][None, :] + c * self.v2[cand, 1][None, :]
            ok_inside = np.any(inside & (np.abs(gy - ys) <= 1.2), axis=1)
            if bool(np.all(ok_inside)):
                return True
            for idx in np.flatnonzero(~ok_inside).tolist():
                pt = batch_pts[idx]
                on_m, ground_y = self.point_on_mesh([pt[0], pt[2]], ref_y=pt[1], tol_xz=0.55)
                if not on_m or abs(ground_y - pt[1]) > 1.2:
                    return False
            return True

        # 快速早停：对跨空地的长无效连线先抽查中点与四分位点，避免展开全段采样
        if steps > 6:
            for frac in (0.5, 0.25, 0.75):
                pt = p_start * (1.0 - frac) + p_end * frac
                on_m, gy = self.point_on_mesh([pt[0], pt[2]], ref_y=pt[1], tol_xz=0.55)
                if not on_m or abs(gy - pt[1]) > 1.2:
                    return False

        # 按小段分块验证（每块最多 16 个点），使每块 AABB 紧凑、仅匹配邻近极少量三角形并尽早短路
        chunk = 16
        for start_k in range(1, steps, chunk):
            end_k = min(steps, start_k + chunk)
            alphas = np.arange(start_k, end_k, dtype=np.float64) / steps
            batch = p_start[None, :] * (1.0 - alphas[:, None]) + p_end[None, :] * alphas[:, None]
            if not _points_on_mesh_batch(batch):
                return False
        return True

    def _simplify_walk_points(self, raw_pts: List[np.ndarray],
                              blocked_door_segs: Sequence[Tuple[np.ndarray, np.ndarray, float]],
                              avoid_arr: np.ndarray, avoid_radius: float) -> List[Tuple[float, float, float]]:
        """对同层三角中心序列做贪心视线拉直（String Pulling），得到平滑简洁路点。"""
        if len(raw_pts) <= 2:
            return [tuple(float(v) for v in p) for p in raw_pts]
        out = [raw_pts[0]]
        anchor = 0
        n = len(raw_pts)
        while anchor < n - 1:
            farthest = anchor + 1
            for cand in range(n - 1, anchor + 1, -1):
                if self._segment_walkable_3d(raw_pts[anchor], raw_pts[cand], blocked_door_segs, avoid_arr, avoid_radius):
                    farthest = cand
                    break
            out.append(raw_pts[farthest])
            anchor = farthest
        return [tuple(float(v) for v in p) for p in out]

    def can_reach(
        self,
        start_xyz: Sequence[float],
        goal_xyz: Sequence[float],
        closed_doors: Iterable[DoorObj] = (),
        portal_pairs: Iterable[PortalPair] = (),
    ) -> bool:
        """轻量 3D NavMesh 连通性判定（复用门断边缓存与跨门侧别状态，不做路径回溯与拉直）。"""
        start = np.asarray(start_xyz, dtype=np.float64)
        goal = np.asarray(goal_xyz, dtype=np.float64)
        t_start = self.locate_triangle(start)
        t_goal = self.locate_triangle(goal)
        if t_start < 0 or t_goal < 0:
            return False

        _, blocked_edges, straddling = self._door_topology(closed_doors)
        portal_edges = self._portal_graph_edges(portal_pairs)

        def _side_key(ti: int, pt2: np.ndarray) -> Tuple[int, ...]:
            dlist = straddling.get(ti)
            if not dlist:
                return ()
            return tuple(_point_side_2d(pt2, b1, b2) for b1, b2, _ in dlist)

        start_2d = start[[0, 2]]
        goal_2d = goal[[0, 2]]
        start_state = (t_start, _side_key(t_start, start_2d))
        goal_state = (t_goal, _side_key(t_goal, goal_2d))
        goal_strad = straddling.get(t_goal)

        if t_start == t_goal:
            if not goal_strad or not any(_segments_intersect_2d(start_2d, goal_2d, b1, b2) for b1, b2, _ in goal_strad):
                return True

        visited: Set[Tuple[int, Tuple[int, ...]]] = {start_state}
        state_pt: Dict[Tuple[int, Tuple[int, ...]], np.ndarray] = {start_state: start_2d}
        q = deque([start_state])

        while q:
            cur_state = q.popleft()
            cur_ti = cur_state[0]
            cur_pt = state_pt[cur_state]
            cur_strad = straddling.get(cur_ti)

            for nxt, _, _, _, mid in self.adj[cur_ti]:
                if (cur_ti, nxt) in blocked_edges:
                    continue
                mid_2d = mid[[0, 2]]
                if cur_strad and any(_segments_intersect_2d(cur_pt, mid_2d, b1, b2) for b1, b2, _ in cur_strad):
                    continue
                nxt_state = (nxt, _side_key(nxt, mid_2d))
                if nxt_state == goal_state and nxt_state != start_state:
                    if not goal_strad or not any(_segments_intersect_2d(mid_2d, goal_2d, b1, b2) for b1, b2, _ in goal_strad):
                        return True
                if nxt_state in visited:
                    continue
                visited.add(nxt_state)
                state_pt[nxt_state] = mid_2d
                q.append(nxt_state)

            for nxt, pair, reverse in portal_edges.get(cur_ti, ()):
                enter_2d = np.asarray(pair.exit_pos if reverse else pair.enter_pos, dtype=np.float64)[[0, 2]]
                if cur_strad and any(_segments_intersect_2d(cur_pt, enter_2d, b1, b2) for b1, b2, _ in cur_strad):
                    continue
                exit_2d = np.asarray(pair.enter_pos if reverse else pair.exit_pos, dtype=np.float64)[[0, 2]]
                nxt_state = (nxt, _side_key(nxt, exit_2d))
                if nxt_state == goal_state and nxt_state != start_state:
                    if not goal_strad or not any(_segments_intersect_2d(exit_2d, goal_2d, b1, b2) for b1, b2, _ in goal_strad):
                        return True
                if nxt_state in visited:
                    continue
                visited.add(nxt_state)
                state_pt[nxt_state] = exit_2d
                q.append(nxt_state)

        return False

    def reachable_indices(
        self,
        start_xyz: Sequence[float],
        goals_xyz: Sequence[Sequence[float]],
        closed_doors: Iterable[DoorObj] = (),
        portal_pairs: Iterable[PortalPair] = (),
    ) -> Set[int]:
        """单源 BFS 一次批量判定多个 3D 目标点的连通性，返回所有可达目标的索引集合。"""
        if not goals_xyz:
            return set()
        start = np.asarray(start_xyz, dtype=np.float64)
        t_start = self.locate_triangle(start)
        if t_start < 0:
            return set()

        _, blocked_edges, straddling = self._door_topology(closed_doors)
        portal_edges = self._portal_graph_edges(portal_pairs)

        def _side_key(ti: int, pt2: np.ndarray) -> Tuple[int, ...]:
            dlist = straddling.get(ti)
            if not dlist:
                return ()
            return tuple(_point_side_2d(pt2, b1, b2) for b1, b2, _ in dlist)

        start_2d = start[[0, 2]]
        start_state = (t_start, _side_key(t_start, start_2d))
        visited: Set[Tuple[int, Tuple[int, ...]]] = {start_state}
        state_pt: Dict[Tuple[int, Tuple[int, ...]], np.ndarray] = {start_state: start_2d}
        q = deque([start_state])

        while q:
            cur_state = q.popleft()
            cur_ti = cur_state[0]
            cur_pt = state_pt[cur_state]
            cur_strad = straddling.get(cur_ti)

            for nxt, _, _, _, mid in self.adj[cur_ti]:
                if (cur_ti, nxt) in blocked_edges:
                    continue
                mid_2d = mid[[0, 2]]
                if cur_strad and any(_segments_intersect_2d(cur_pt, mid_2d, b1, b2) for b1, b2, _ in cur_strad):
                    continue
                nxt_state = (nxt, _side_key(nxt, mid_2d))
                if nxt_state in visited:
                    continue
                visited.add(nxt_state)
                state_pt[nxt_state] = mid_2d
                q.append(nxt_state)

            for nxt, pair, reverse in portal_edges.get(cur_ti, ()):
                enter_2d = np.asarray(pair.exit_pos if reverse else pair.enter_pos, dtype=np.float64)[[0, 2]]
                if cur_strad and any(_segments_intersect_2d(cur_pt, enter_2d, b1, b2) for b1, b2, _ in cur_strad):
                    continue
                exit_2d = np.asarray(pair.enter_pos if reverse else pair.exit_pos, dtype=np.float64)[[0, 2]]
                nxt_state = (nxt, _side_key(nxt, exit_2d))
                if nxt_state in visited:
                    continue
                visited.add(nxt_state)
                state_pt[nxt_state] = exit_2d
                q.append(nxt_state)

        reachable: Set[int] = set()
        for idx, g_xyz in enumerate(goals_xyz):
            goal = np.asarray(g_xyz, dtype=np.float64)
            t_goal = self.locate_triangle(goal)
            if t_goal < 0:
                continue
            goal_2d = goal[[0, 2]]
            goal_strad = straddling.get(t_goal)
            g_state = (t_goal, _side_key(t_goal, goal_2d))
            if t_start == t_goal:
                if not goal_strad or not any(_segments_intersect_2d(start_2d, goal_2d, b1, b2) for b1, b2, _ in goal_strad):
                    reachable.add(idx)
                    continue
                # 同一跨门三角形对侧需校验能否经绕路到达
                if self.can_reach(start, goal, closed_doors=closed_doors, portal_pairs=portal_pairs):
                    reachable.add(idx)
                continue
            if g_state in visited:
                cur_pt = state_pt[g_state]
                if not goal_strad or not any(_segments_intersect_2d(cur_pt, goal_2d, b1, b2) for b1, b2, _ in goal_strad):
                    reachable.add(idx)
                elif self.can_reach(start, goal, closed_doors=closed_doors, portal_pairs=portal_pairs):
                    reachable.add(idx)
        return reachable

    def find_path(
        self,
        start_xyz: Sequence[float],
        goal_xyz: Sequence[float],
        closed_doors: Iterable[DoorObj] = (),
        portal_pairs: Iterable[PortalPair] = (),
        avoid_points: Sequence[Sequence[float]] = (),
        avoid_radius: float = 0.0,
        *,
        simplify: bool = True,
    ) -> Optional[NavPath]:
        """在 3D NavMesh 上搜索从 start_xyz 到 goal_xyz 的最短可行路径；不可达返回 None。

        simplify=False 时跳过视线拉直，仅保留三角跨边中点折线，供阻断设施反查与候选初筛提速。
        """
        start = np.asarray(start_xyz, dtype=np.float64)
        goal = np.asarray(goal_xyz, dtype=np.float64)
        t_start = self.locate_triangle(start)
        t_goal = self.locate_triangle(goal)
        if t_start < 0 or t_goal < 0:
            return None

        door_segs, blocked_edges, straddling = self._door_topology(closed_doors)
        portal_edges = self._portal_graph_edges(portal_pairs)
        avoid_arr = np.asarray(avoid_points, dtype=np.float64).reshape(-1, 3) if len(avoid_points) else np.zeros((0, 3))

        # 预处理避让惩罚（如 EX 关周围加高通行代价而非彻底抹除，必要时允许绕行）
        tri_penalty = np.zeros(self.num_tris, dtype=np.float64)
        if len(avoid_arr) and avoid_radius > 0.0:
            for ap in avoid_arr:
                d = np.linalg.norm(self.centers - ap[None, :], axis=1)
                tri_penalty = np.where(d < avoid_radius, tri_penalty + 80.0, tri_penalty)

        def _side_key(ti: int, pt2: np.ndarray) -> Tuple[int, ...]:
            dlist = straddling.get(ti)
            if not dlist:
                return ()
            return tuple(_point_side_2d(pt2, b1, b2) for b1, b2, _ in dlist)

        start_2d = start[[0, 2]]
        goal_2d = goal[[0, 2]]
        start_state = (t_start, _side_key(t_start, start_2d))
        goal_state = (t_goal, _side_key(t_goal, goal_2d))

        # 若起终点位于同一跨门三角形且直线本身穿过关门，禁止直接短接，强制 A* 尝试绕行或判不可达
        if t_start == t_goal:
            g_strad = straddling.get(t_goal)
            if not g_strad or not any(_segments_intersect_2d(start_2d, goal_2d, b1, b2) for b1, b2, _ in g_strad):
                pts = (
                    self._simplify_walk_points([start, goal], door_segs, avoid_arr, avoid_radius)
                    if simplify
                    else [tuple(float(v) for v in start), tuple(float(v) for v in goal)]
                )
                dist_direct = float(np.linalg.norm(goal - start))
                return NavPath(
                    points=tuple(pts),
                    segments=(NavSegment(kind='walk', points=tuple(pts)),),
                    distance=round(dist_direct, 2),
                    uses_portal=False,
                )

        # 有传送门时启发函数退化为 0 以保证 A* 最优性，仅 ~1200 个节点耗时仍 <1 ms
        use_h = not bool(portal_edges)
        goal_c = self.centers[t_goal]

        StateKey = Tuple[int, Tuple[int, ...]]
        g_score: Dict[StateKey, float] = {start_state: 0.0}
        state_pt: Dict[StateKey, np.ndarray] = {start_state: start_2d}
        # parent[st] = (prev_st, portal_info_or_None, transition_pt_3d)
        parent: Dict[StateKey, Tuple[StateKey, Optional[Tuple[PortalPair, bool]], np.ndarray]] = {}
        heap: List[Tuple[float, StateKey]] = [
            (float(np.linalg.norm(self.centers[t_start] - goal_c)) if use_h else 0.0, start_state)
        ]
        closed_set: Set[StateKey] = set()
        reached_goal: Optional[StateKey] = None
        goal_strad = straddling.get(t_goal)

        while heap:
            _, cur_state = heapq.heappop(heap)
            if cur_state in closed_set:
                continue
            cur_ti = cur_state[0]
            cur_pt = state_pt[cur_state]
            if cur_state == goal_state and cur_state != start_state:
                if not goal_strad or not any(_segments_intersect_2d(cur_pt, goal_2d, b1, b2) for b1, b2, _ in goal_strad):
                    reached_goal = cur_state
                    break
            closed_set.add(cur_state)
            cur_g = g_score[cur_state]
            cur_strad = straddling.get(cur_ti)

            for nxt, edge_cost, _, _, mid in self.adj[cur_ti]:
                if (cur_ti, nxt) in blocked_edges:
                    continue
                mid_2d = mid[[0, 2]]
                if cur_strad and any(_segments_intersect_2d(cur_pt, mid_2d, b1, b2) for b1, b2, _ in cur_strad):
                    continue
                nxt_state = (nxt, _side_key(nxt, mid_2d))
                if nxt_state in closed_set:
                    continue
                ng = cur_g + edge_cost + float(tri_penalty[nxt])
                if ng < g_score.get(nxt_state, math.inf):
                    g_score[nxt_state] = ng
                    state_pt[nxt_state] = mid_2d
                    parent[nxt_state] = (cur_state, None, mid)
                    h = float(np.linalg.norm(self.centers[nxt] - goal_c)) if use_h else 0.0
                    heapq.heappush(heap, (ng + h, nxt_state))

            for nxt, pair, reverse in portal_edges.get(cur_ti, ()):
                enter_2d = np.asarray(pair.exit_pos if reverse else pair.enter_pos, dtype=np.float64)[[0, 2]]
                if cur_strad and any(_segments_intersect_2d(cur_pt, enter_2d, b1, b2) for b1, b2, _ in cur_strad):
                    continue
                exit_3d = np.asarray(pair.enter_pos if reverse else pair.exit_pos, dtype=np.float64)
                exit_2d = exit_3d[[0, 2]]
                nxt_state = (nxt, _side_key(nxt, exit_2d))
                if nxt_state in closed_set:
                    continue
                ng = cur_g + PORTAL_EDGE_COST
                if ng < g_score.get(nxt_state, math.inf):
                    g_score[nxt_state] = ng
                    state_pt[nxt_state] = exit_2d
                    parent[nxt_state] = (cur_state, (pair, reverse), exit_3d)
                    heapq.heappush(heap, (ng, nxt_state))

        if reached_goal is None:
            return None

        # 回溯三角链与传送步骤：步行过渡优先使用跨边中点而非跨门三角形质心，防止路点跳到门对侧
        chain: List[Tuple[int, Optional[Tuple[PortalPair, bool]], np.ndarray]] = []
        cur_s = reached_goal
        while cur_s != start_state:
            prev_s, pinfo, trans_pt = parent[cur_s]
            chain.append((cur_s[0], pinfo, trans_pt))
            cur_s = prev_s
        chain.append((t_start, None, start))
        chain.reverse()

        blocked_door_segs = door_segs

        segments: List[NavSegment] = []
        walk_buf: List[np.ndarray] = [start]
        uses_portal = False

        def _pack_walk(buf: List[np.ndarray]) -> List[Tuple[float, float, float]]:
            if simplify:
                return self._simplify_walk_points(buf, blocked_door_segs, avoid_arr, avoid_radius)
            return [tuple(float(v) for v in p) for p in buf]

        for idx in range(1, len(chain)):
            ti, pinfo, trans_pt = chain[idx]
            if pinfo is None:
                walk_buf.append(trans_pt)
            else:
                pair, reverse = pinfo
                uses_portal = True
                enter_p = np.asarray(pair.exit_pos if reverse else pair.enter_pos, dtype=np.float64)
                exit_p = np.asarray(pair.enter_pos if reverse else pair.exit_pos, dtype=np.float64)
                walk_buf.append(enter_p)
                pts = _pack_walk(walk_buf)
                segments.append(NavSegment(kind='walk', points=tuple(pts)))
                segments.append(NavSegment(
                    kind='portal',
                    points=(tuple(float(v) for v in enter_p), tuple(float(v) for v in exit_p)),
                    portal_id=pair.id,
                    enter_pos=tuple(float(v) for v in enter_p),
                    exit_pos=tuple(float(v) for v in exit_p),
                ))
                walk_buf = [exit_p]

        walk_buf.append(goal)
        pts = _pack_walk(walk_buf)
        segments.append(NavSegment(kind='walk', points=tuple(pts)))

        all_pts: List[Tuple[float, float, float]] = []
        total_dist = 0.0
        for seg in segments:
            if seg.kind == 'walk':
                for i in range(len(seg.points) - 1):
                    total_dist += float(np.linalg.norm(np.asarray(seg.points[i + 1]) - np.asarray(seg.points[i])))
            for pt in seg.points:
                if not all_pts or all_pts[-1] != pt:
                    all_pts.append(pt)

        return NavPath(
            points=tuple(all_pts),
            segments=tuple(segments),
            distance=round(total_dist, 2),
            uses_portal=uses_portal,
        )

    def find_blocking_facilities(
        self,
        start_xyz: Sequence[float],
        goal_xyz: Sequence[float],
        closed_doors: Sequence[DoorObj],
        all_portal_sets: Sequence[PortalPair] = (),
        active_portal_sets: Sequence[PortalPair] = (),
    ) -> Tuple[List[DoorObj], List[PortalPair]]:
        """当目标在当前门/电梯限制下不可达、但全开放可达时，返回阻断路径的光幕门与未通电电梯。

        按单设施解锁优先；需串联多设施（如先开门再乘机关电梯）时，沿全开路径顺序返回最先遇到的阻断项。
        """
        closed_list = list(closed_doors)
        all_portals = list(all_portal_sets)
        active_portals = list(active_portal_sets)
        active_ids = {p.id for p in active_portals}
        locked_portals = [p for p in all_portals if p.id not in active_ids]
        if not closed_list and not locked_portals:
            return [], []
        if self.can_reach(start_xyz, goal_xyz, closed_doors=closed_list, portal_pairs=active_portals):
            return [], []
        uncut = self.find_path(start_xyz, goal_xyz, closed_doors=(), portal_pairs=all_portals, simplify=False)
        if uncut is None:
            return [], []

        # 1. 单设施试撤：单独打开一扇门或激活一组电梯即可贯通的即为直接阻断设施
        culprit_doors: List[DoorObj] = []
        for idx, door in enumerate(closed_list):
            others = closed_list[:idx] + closed_list[idx + 1:]
            if self.can_reach(start_xyz, goal_xyz, closed_doors=others, portal_pairs=active_portals):
                culprit_doors.append(door)
        culprit_portals: List[PortalPair] = []
        for pair in locked_portals:
            if self.can_reach(start_xyz, goal_xyz, closed_doors=closed_list, portal_pairs=active_portals + [pair]):
                culprit_portals.append(pair)
        if culprit_doors or culprit_portals:
            return culprit_doors, culprit_portals

        # 2. 多设施串联：沿全开最短路径按遇阻顺序收集经过的关门与未激活电梯
        locked_by_id = {p.id: p for p in locked_portals}
        crossed_doors: List[DoorObj] = []
        crossed_door_ids: Set[str] = set()
        used_locked_portals: List[PortalPair] = []
        used_portal_ids: Set[str] = set()
        for seg in uncut.segments:
            if seg.kind == 'walk':
                for door in self.path_blocked_by_doors(seg.points, closed_list):
                    if door.id not in crossed_door_ids:
                        crossed_door_ids.add(door.id)
                        crossed_doors.append(door)
            elif seg.kind == 'portal' and seg.portal_id in locked_by_id and seg.portal_id not in used_portal_ids:
                used_portal_ids.add(seg.portal_id)
                used_locked_portals.append(locked_by_id[seg.portal_id])
        return crossed_doors, used_locked_portals

    def find_blocking_doors(
        self,
        start_xyz: Sequence[float],
        goal_xyz: Sequence[float],
        closed_doors: Sequence[DoorObj],
        portal_pairs: Iterable[PortalPair] = (),
    ) -> List[DoorObj]:
        """兼容接口：返回阻断路径的光幕门列表。"""
        plist = list(portal_pairs)
        doors, _ = self.find_blocking_facilities(
            start_xyz, goal_xyz, closed_doors, all_portal_sets=plist, active_portal_sets=plist
        )
        return doors
