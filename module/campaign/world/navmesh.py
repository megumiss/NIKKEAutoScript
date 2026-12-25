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
# 跨门三角边避开光幕门线的最小垂直安全距与可通行开口子段最小宽度（世界单位）。
DOOR_EDGE_CLEARANCE = 0.6
DOOR_OPEN_SUBEDGE_MIN_LEN = 0.8
# 传送门跳边的等效步行代价，鼓励直走同层道路、需要跨区时再走传送门。
PORTAL_EDGE_COST = 8.0
# 可行走三角面法线 Y 分量最小绝对值：剔除 bg_navi 沿路缘向上挤出的竖直空气墙（全章侧墙 |ny|<=0.172，真实坡面 >=0.440）。
WALKABLE_MIN_NORMAL_Y = 0.25
# 水平退化 T 型缝合面允许的最大垂直跨度（世界单位）：保留共线缝合面避免断连，同时剔除竖直退化边片。
FLAT_SLIVER_MAX_Y_SPAN = 0.1


def _open_edge_subintervals(
    pu2: np.ndarray,
    pv2: np.ndarray,
    b1: np.ndarray,
    b2: np.ndarray,
    clearance: float = DOOR_EDGE_CLEARANCE,
    min_len: float = DOOR_OPEN_SUBEDGE_MIN_LEN,
) -> List[Tuple[float, float]]:
    """计算共享边 pu2→pv2 扣除门线段阻挡带后剩余的可通行参数子区间列表 `[(t0, t1), ...]`。

    点到线段的欧氏距离关于参数 t 凸，故距门 <= clearance 的阻挡带必为单一连续区间；
    当大三角的长边斜穿 T 字路口或长廊门线时，仅扣除穿过门线的一小段，保留门侧宽阔开口，
    避免把整条共享边切死导致同侧主路或机关不可达。
    """
    e_vec = pv2 - pu2
    e_len = float(np.linalg.norm(e_vec))
    if e_len < min_len:
        return []
    n = max(16, int(math.ceil(e_len / 0.25)))
    ts = np.linspace(0.0, 1.0, n + 1)
    pts = pu2[None, :] + ts[:, None] * e_vec[None, :]
    ab = b2 - b1
    ab2 = float(np.dot(ab, ab))
    if ab2 < 1e-12:
        dists = np.linalg.norm(pts - b1[None, :], axis=1)
    else:
        proj_t = np.clip(np.sum((pts - b1[None, :]) * ab[None, :], axis=1) / ab2, 0.0, 1.0)
        proj = b1[None, :] + proj_t[:, None] * ab[None, :]
        dists = np.linalg.norm(pts - proj, axis=1)

    blocked_mask = dists <= clearance
    if not np.any(blocked_mask):
        return [(0.0, 1.0)]
    if np.all(blocked_mask):
        return []

    idx = np.flatnonzero(blocked_mask)
    i0, i1 = int(idx[0]), int(idx[-1])
    res: List[Tuple[float, float]] = []
    if i0 > 0:
        t0, t1 = 0.0, float(ts[i0 - 1])
        if (t1 - t0) * e_len >= min_len:
            res.append((t0, t1))
    if i1 < n:
        t0, t1 = float(ts[i1 + 1]), 1.0
        if (t1 - t0) * e_len >= min_len:
            res.append((t0, t1))
    return res


def _filter_walkable_triangles(triangles: np.ndarray) -> np.ndarray:
    """过滤 bg_navi 沿路缘挤出的竖直空气墙三角面，仅保留可行走路面及水平 T 型缝合面。

    游戏原生 bg_navi 在所有可行走道路外轮廓垂直向上拉起约 3.7u 空气墙（|ny| <= 0.172），
    若保留会导致小地图斜向射线先击中墙顶抬高 Y 坐标，以及寻路沿侧墙绕过关闭光幕门。
    零面积但完全水平的共线退化面（y 跨度 <= 0.1）承担相邻三角 T 型缝合作用，必须保留。
    若输入不含可行走路面则原样回退，避免构造空网格。
    """
    tris = np.ascontiguousarray(triangles, dtype=np.float64)
    if len(tris) == 0:
        return tris
    e1 = tris[:, 1, :] - tris[:, 0, :]
    e2 = tris[:, 2, :] - tris[:, 0, :]
    normals = np.cross(e1, e2)
    lens = np.linalg.norm(normals, axis=1)
    y_span = tris[:, :, 1].max(axis=1) - tris[:, :, 1].min(axis=1)
    is_wall = (
        ((lens > 1e-6) & (np.abs(normals[:, 1]) < WALKABLE_MIN_NORMAL_Y * lens))
        | ((lens <= 1e-6) & (y_span > FLAT_SLIVER_MAX_Y_SPAN))
    )
    kept = tris[~is_wall]
    return kept if len(kept) > 0 else tris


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
        self.tris = _filter_walkable_triangles(triangles)              # (N, 3, 3)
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

    def _inside_triangles_2d(self, x: float, z: float) -> Tuple[np.ndarray, np.ndarray]:
        """计算 XZ 平面上包含 (x, z) 的全部有效三角面索引及其插值高度 y。"""
        a = np.where(
            self._valid_2d,
            ((self._z1 - self._z2) * (x - self._x2) + (self._x2 - self._x1) * (z - self._z2)) / self._safe_denom,
            -1.0,
        )
        b = np.where(
            self._valid_2d,
            ((self._z2 - self._z0) * (x - self._x2) + (self._x0 - self._x2) * (z - self._z2)) / self._safe_denom,
            -1.0,
        )
        c = 1.0 - a - b
        inside = self._valid_2d & (a >= -1e-3) & (b >= -1e-3) & (c >= -1e-3)
        if not np.any(inside):
            return np.empty(0, dtype=np.intp), np.empty(0, dtype=np.float64)
        idxs = np.flatnonzero(inside)
        ys = a[idxs] * self.v0[idxs, 1] + b[idxs] * self.v1[idxs, 1] + c[idxs] * self.v2[idxs, 1]
        return idxs, ys

    def point_on_mesh(self, xz: Sequence[float], ref_y: Optional[float] = None, tol_xz: float = 0.8) -> Tuple[bool, float]:
        """判断 XZ 坐标是否位于可行走三角面内，返回 (on_mesh, ground_y)。"""
        if self.num_tris == 0:
            return False, self.median_y
        x, z = float(xz[0]), float(xz[1])
        idxs, ys = self._inside_triangles_2d(x, z)
        if len(idxs):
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
        idxs, ys = self._inside_triangles_2d(x, z)
        if len(idxs):
            best = int(np.argmin(np.abs(ys - y)))
            if abs(float(ys[best]) - y) <= 3.5:
                return int(idxs[best])

        # 未落入精确面内时吸附到最近三维三角中心（处理路边点或微小偏移）
        d3 = np.linalg.norm(self.centers - np.array([x, y, z]), axis=1)
        best_i = int(np.argmin(d3))
        return best_i if float(d3[best_i]) <= max_dist else -1

    @staticmethod
    def _closest_point_on_triangle(p: np.ndarray, a: np.ndarray, b: np.ndarray, c: np.ndarray) -> np.ndarray:
        """计算 3D 点 p 到三角形 (a, b, c) 表面的欧氏最近点（Ericson Real-Time Collision Detection 算法）。"""
        ab = b - a
        ac = c - a
        ap = p - a
        d1 = float(np.dot(ab, ap))
        d2 = float(np.dot(ac, ap))
        if d1 <= 0.0 and d2 <= 0.0:
            return a

        bp = p - b
        d3 = float(np.dot(ab, bp))
        d4 = float(np.dot(ac, bp))
        if d3 >= 0.0 and d4 <= d3:
            return b

        vc = d1 * d4 - d3 * d2
        if vc <= 0.0 and d1 >= 0.0 and d3 <= 0.0:
            v = d1 / (d1 - d3) if abs(d1 - d3) > 1e-12 else 0.0
            return a + v * ab

        cp = p - c
        d5 = float(np.dot(ab, cp))
        d6 = float(np.dot(ac, cp))
        if d6 >= 0.0 and d5 <= d6:
            return c

        vb = d5 * d2 - d1 * d6
        if vb <= 0.0 and d2 >= 0.0 and d6 <= 0.0:
            w = d2 / (d2 - d6) if abs(d2 - d6) > 1e-12 else 0.0
            return a + w * ac

        va = d3 * d6 - d5 * d4
        if va <= 0.0 and (d4 - d3) >= 0.0 and (d5 - d6) >= 0.0:
            denom = (d4 - d3) + (d5 - d6)
            w = (d4 - d3) / denom if abs(denom) > 1e-12 else 0.0
            return b + w * (c - b)

        denom = 1.0 / (va + vb + vc) if abs(va + vb + vc) > 1e-12 else 0.0
        v = vb * denom
        w = vc * denom
        return a + ab * v + ac * w

    def project_to_walkable(
        self,
        xyz: Sequence[float],
        max_dist: float = 4.5,
        inset: float = 0.25,
    ) -> Optional[Tuple[float, float, float]]:
        """将略偏出路边的 3D 点投影到最近可行走三角面上（略向三角中心内缩），超出 max_dist 返回 None。

        用于在收集品位于草丛/路沿外侧但距路面 <= max_dist 时生成可寻路、可安全停靠的路边坐标；
        若点已在可行走三角面内，直接返回贴面坐标。
        """
        if self.num_tris == 0:
            return None
        p = np.asarray(xyz, dtype=np.float64)
        idxs, ys = self._inside_triangles_2d(float(p[0]), float(p[2]))
        if len(idxs):
            best = int(np.argmin(np.abs(ys - float(p[1]))))
            if abs(float(ys[best]) - float(p[1])) <= 3.5:
                return (float(p[0]), float(ys[best]), float(p[2]))

        # 先按三角外接球粗筛候选，再逐个计算精确表面最近点（单次调用 <0.5ms）
        d_center = np.linalg.norm(self.centers - p[None, :], axis=1)
        cand_mask = d_center <= (max_dist + 25.0)
        cand_idxs = np.flatnonzero(cand_mask)
        if len(cand_idxs) == 0:
            cand_idxs = np.argsort(d_center)[:min(32, self.num_tris)]

        best_pt: Optional[np.ndarray] = None
        best_tri = -1
        best_dist = float('inf')
        for ti in cand_idxs.tolist():
            tri = self.tris[ti]
            q = self._closest_point_on_triangle(p, tri[0], tri[1], tri[2])
            d = float(np.linalg.norm(q - p))
            if d < best_dist:
                best_dist = d
                best_pt = q
                best_tri = ti
        if best_pt is None or best_dist > max_dist:
            return None
        if inset > 0.0 and best_tri >= 0:
            to_center = self.centers[best_tri] - best_pt
            tc_len = float(np.linalg.norm(to_center))
            if tc_len > 1e-4:
                best_pt = best_pt + to_center * min(inset, tc_len * 0.35) / tc_len
        return (round(float(best_pt[0]), 3), round(float(best_pt[1]), 3), round(float(best_pt[2]), 3))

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
        Dict[Tuple[int, int], Tuple[np.ndarray, ...]],
    ]:
        """按关闭门集合缓存门线段、整边阻断集、跨门三角形映射与跨门边切分通行点。

        共享边若仅与门线段斜交（如 T 字路口或长廊大三角对角边），不再整边切死，而是扣除门阻挡带后
        为门两侧剩余宽阔开口各自生成 3D 通行中点；后续遍历时仍受跨门侧别与线段防穿门双重约束。
        """
        closed_list = list(closed_doors)
        if not closed_list:
            return [], set(), {}, {}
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

        # 仅在门 AABB 附近候选三角形邻接边上收集受门影响的共享边，统一做整边阻断或开口切分
        blocked: Set[Tuple[int, int]] = set()
        split_portals: Dict[Tuple[int, int], Tuple[np.ndarray, ...]] = {}
        edge_hits: Dict[Tuple[int, int], List[Tuple[np.ndarray, np.ndarray, bool, np.ndarray, np.ndarray]]] = defaultdict(list)
        for di, (b1, b2, door_y) in enumerate(door_segs):
            bx0 = min(float(b1[0]), float(b2[0])) - 0.65
            bx1 = max(float(b1[0]), float(b2[0])) + 0.65
            bz0 = min(float(b1[1]), float(b2[1])) - 0.65
            bz1 = max(float(b1[1]), float(b2[1])) + 0.65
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
                    if ekey in seen_edges:
                        continue
                    seen_edges.add(ekey)
                    if abs(float(mid[1]) - door_y) > DOOR_VERTICAL_TOL:
                        continue
                    pu_2d = pu[[0, 2]]
                    pv_2d = pv[[0, 2]]
                    cj_2d = self.centers[tj][[0, 2]]
                    edge_cut = (
                        _segments_intersect_2d(pu_2d, pv_2d, b1, b2)
                        or _point_to_segment_dist_2d(mid[[0, 2]], b1, b2) <= DOOR_EDGE_CLEARANCE
                    )
                    centroid_cut = (
                        ti not in strad_by_door[di]
                        and tj not in strad_by_door[di]
                        and _segments_intersect_2d(ci_2d, cj_2d, b1, b2)
                    )
                    if edge_cut or centroid_cut:
                        edge_hits[ekey].append((b1, b2, centroid_cut, pu, pv))

        for (ti, tj), hits in edge_hits.items():
            if any(c_cut for _, _, c_cut, _, _ in hits):
                blocked.add((ti, tj))
                blocked.add((tj, ti))
                continue
            pu, pv = hits[0][3], hits[0][4]
            pu2, pv2 = pu[[0, 2]], pv[[0, 2]]
            edge_len = float(np.linalg.norm(pv2 - pu2))
            intervals: List[Tuple[float, float]] = [(0.0, 1.0)]
            for b1, b2, _, _, _ in hits:
                door_open = _open_edge_subintervals(pu2, pv2, b1, b2)
                nxt_intervals: List[Tuple[float, float]] = []
                for a0, a1 in intervals:
                    for o0, o1 in door_open:
                        x0, x1 = max(a0, o0), min(a1, o1)
                        if (x1 - x0) * edge_len >= DOOR_OPEN_SUBEDGE_MIN_LEN:
                            nxt_intervals.append((x0, x1))
                intervals = nxt_intervals
                if not intervals:
                    break
            if not intervals:
                blocked.add((ti, tj))
                blocked.add((tj, ti))
            else:
                pts3 = tuple(pu + (0.5 * (t0 + t1)) * (pv - pu) for t0, t1 in intervals)
                split_portals[(ti, tj)] = pts3
                split_portals[(tj, ti)] = pts3

        result = (door_segs, blocked, dict(straddling), split_portals)
        if len(self._door_cache) >= 128:
            self._door_cache.clear()
        self._door_cache[cache_key] = result
        return result

    def is_tri_straddling_doors(
        self,
        tri_idx: int,
        closed_doors: Iterable[DoorObj],
        margin: float = DOOR_CUT_MARGIN,
    ) -> bool:
        """判断给定三角面索引是否横跨任一当前关闭光幕门（复用门拓扑缓存）。"""
        if tri_idx < 0:
            return False
        _, _, straddling, _ = self._door_topology(closed_doors, margin=margin)
        return tri_idx in straddling

    @staticmethod
    def _side_key(
        straddling: Dict[int, List[Tuple[np.ndarray, np.ndarray, float]]],
        ti: int,
        pt2: np.ndarray,
    ) -> Tuple[int, ...]:
        """计算点在跨门三角形内相对每扇横穿光幕门的侧别签名。"""
        dlist = straddling.get(ti)
        if not dlist:
            return ()
        return tuple(_point_side_2d(pt2, b1, b2) for b1, b2, _ in dlist)

    def _iter_state_transitions(
        self,
        cur_ti: int,
        cur_pt: np.ndarray,
        blocked_edges: Set[Tuple[int, int]],
        straddling: Dict[int, List[Tuple[np.ndarray, np.ndarray, float]]],
        portal_edges: Dict[int, List[Tuple[int, PortalPair, bool]]],
        split_portals: Dict[Tuple[int, int], Tuple[np.ndarray, ...]],
    ):
        """遍历当前跨门状态的所有合法步行与传送门邻接转移。

        统一产出 `(nxt_state, nxt_pt_2d, edge_cost, portal_info, trans_pt_3d)`，
        避免连通判定、分区计算与 A* 寻路各写一份跨门边过滤逻辑。
        """
        cur_strad = straddling.get(cur_ti)
        for nxt, edge_cost, _, _, mid in self.adj[cur_ti]:
            if (cur_ti, nxt) in blocked_edges:
                continue
            custom_pts = split_portals.get((cur_ti, nxt))
            if custom_pts is None:
                mid_2d = mid[[0, 2]]
                if cur_strad and any(_segments_intersect_2d(cur_pt, mid_2d, b1, b2) for b1, b2, _ in cur_strad):
                    continue
                yield (nxt, self._side_key(straddling, nxt, mid_2d)), mid_2d, edge_cost, None, mid
            else:
                for pt3 in custom_pts:
                    pt2 = pt3[[0, 2]]
                    if cur_strad and any(_segments_intersect_2d(cur_pt, pt2, b1, b2) for b1, b2, _ in cur_strad):
                        continue
                    step_cost = max(0.1, float(np.linalg.norm(pt2 - cur_pt)))
                    yield (nxt, self._side_key(straddling, nxt, pt2)), pt2, step_cost, None, pt3

        for nxt, pair, reverse in portal_edges.get(cur_ti, ()):
            enter_2d = np.asarray(pair.exit_pos if reverse else pair.enter_pos, dtype=np.float64)[[0, 2]]
            if cur_strad and any(_segments_intersect_2d(cur_pt, enter_2d, b1, b2) for b1, b2, _ in cur_strad):
                continue
            exit_3d = np.asarray(pair.enter_pos if reverse else pair.exit_pos, dtype=np.float64)
            exit_2d = exit_3d[[0, 2]]
            yield (nxt, self._side_key(straddling, nxt, exit_2d)), exit_2d, PORTAL_EDGE_COST, (pair, reverse), exit_3d

    def _bfs_reachable_states(
        self,
        t_start: int,
        start_2d: np.ndarray,
        blocked_edges: Set[Tuple[int, int]],
        straddling: Dict[int, List[Tuple[np.ndarray, np.ndarray, float]]],
        portal_edges: Dict[int, List[Tuple[int, PortalPair, bool]]],
        split_portals: Dict[Tuple[int, int], Tuple[np.ndarray, ...]],
    ) -> Tuple[Set[Tuple[int, Tuple[int, ...]]], Dict[Tuple[int, Tuple[int, ...]], np.ndarray], Set[int]]:
        """从起始三角面与侧别出发执行单源 BFS，返回可达状态集、落点表与三角面集。"""
        start_state = (t_start, self._side_key(straddling, t_start, start_2d))
        visited: Set[Tuple[int, Tuple[int, ...]]] = {start_state}
        state_pt: Dict[Tuple[int, Tuple[int, ...]], np.ndarray] = {start_state: start_2d}
        vis_tris: Set[int] = {t_start}
        q = deque([start_state])
        while q:
            cur_state = q.popleft()
            for nxt_state, nxt_pt, _, _, _ in self._iter_state_transitions(
                cur_state[0], state_pt[cur_state], blocked_edges, straddling, portal_edges, split_portals
            ):
                if nxt_state in visited:
                    continue
                visited.add(nxt_state)
                state_pt[nxt_state] = nxt_pt
                vis_tris.add(nxt_state[0])
                q.append(nxt_state)
        return visited, state_pt, vis_tris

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
            _, blocked, straddling, split_portals = self._door_topology(cur_closed)
            p_adj = self._portal_graph_edges(cur_portals)
            vis_states, _, vis_tris = self._bfs_reachable_states(
                t_start, start_2d, blocked, straddling, p_adj, split_portals
            )

            for ti in vis_tris:
                if ti not in tri_zone:
                    tri_zone[ti] = zone_idx

            reach_tids = {
                tr.id for tr in triggers
                if trig_tris.get(tr.id, -1) in vis_tris
                and (
                    not straddling.get(trig_tris[tr.id])
                    or (
                        trig_tris[tr.id],
                        self._side_key(straddling, trig_tris[tr.id], np.asarray(tr.pos, dtype=np.float64)[[0, 2]]),
                    ) in vis_states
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

    @staticmethod
    def _normalize_avoid(
        avoid_points: Sequence[Sequence[float]],
        avoid_radius: float = 0.0,
        avoid_radii: Optional[Sequence[float]] = None,
    ) -> Tuple[np.ndarray, np.ndarray]:
        """将避让点与标量/逐点半径统一规整为等长正半径数组，支持 EX 与电梯使用各自半径。"""
        if not len(avoid_points):
            return np.zeros((0, 3), dtype=np.float64), np.zeros((0,), dtype=np.float64)
        avoid_arr = np.asarray(avoid_points, dtype=np.float64).reshape(-1, 3)
        if avoid_radii is not None:
            radii_arr = np.asarray(avoid_radii, dtype=np.float64).reshape(-1)
            if len(radii_arr) != len(avoid_arr):
                raise ValueError(f'avoid_radii 长度 ({len(radii_arr)}) 与 avoid_points ({len(avoid_arr)}) 不一致')
        else:
            radii_arr = np.full(len(avoid_arr), max(0.0, float(avoid_radius)), dtype=np.float64)
        mask = radii_arr > 0.0
        if not bool(np.any(mask)):
            return np.zeros((0, 3), dtype=np.float64), np.zeros((0,), dtype=np.float64)
        return avoid_arr[mask], radii_arr[mask]

    def _segment_walkable_3d(self, p_start: np.ndarray, p_end: np.ndarray,
                             blocked_door_segs: Sequence[Tuple[np.ndarray, np.ndarray, float]],
                             avoid_arr: np.ndarray, avoid_radius: float,
                             avoid_radii: Optional[np.ndarray] = None) -> bool:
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
        if len(avoid_arr) and (avoid_radii is not None or avoid_radius > 0.0):
            alphas_all = np.arange(1, steps, dtype=np.float64) / steps
            pts_all = p_start[None, :] * (1.0 - alphas_all[:, None]) + p_end[None, :] * alphas_all[:, None]
            diff = pts_all[:, None, :] - avoid_arr[None, :, :]
            d2 = np.einsum('ijk,ijk->ij', diff, diff)
            if avoid_radii is not None:
                req2 = np.square(avoid_radii)[None, :]
                if bool(np.any(d2 < req2)):
                    return False
            elif bool(np.any(d2 < avoid_radius * avoid_radius)):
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
                              avoid_arr: np.ndarray, avoid_radii: np.ndarray) -> List[Tuple[float, float, float]]:
        """对同层三角中心序列做贪心视线拉直（String Pulling），得到平滑简洁路点。

        当原折线因走廊宽度限制或末端贴近不得不落入各点对应避让半径内时，按子段实际最小安全距
        动态限定拉直下界，确保拉直不会比原折线更靠近避让点，也不会因死卡固定半径而保留锯齿质心。
        """
        if len(raw_pts) <= 2:
            return [tuple(float(v) for v in p) for p in raw_pts]
        has_avoid = len(avoid_arr) > 0 and len(avoid_radii) > 0
        raw_avoid_dists: Optional[np.ndarray] = None
        if has_avoid:
            pts_arr = np.asarray(raw_pts, dtype=np.float64)
            raw_avoid_dists = np.linalg.norm(pts_arr[:, None, :] - avoid_arr[None, :, :], axis=2)

        out = [raw_pts[0]]
        anchor = 0
        n = len(raw_pts)
        while anchor < n - 1:
            farthest = anchor + 1
            for cand in range(n - 1, anchor + 1, -1):
                req_radii = None
                if raw_avoid_dists is not None:
                    sub_min = raw_avoid_dists[anchor:cand + 1].min(axis=0)
                    req_radii = np.maximum(0.0, np.minimum(avoid_radii, sub_min - 0.05))
                if self._segment_walkable_3d(
                    raw_pts[anchor],
                    raw_pts[cand],
                    blocked_door_segs,
                    avoid_arr,
                    0.0,
                    avoid_radii=req_radii,
                ):
                    farthest = cand
                    break
            out.append(raw_pts[farthest])
            anchor = farthest
        if has_avoid:
            out = self._push_path_around_avoid(out, blocked_door_segs, avoid_arr, avoid_radii)
        return [tuple(float(v) for v in p) for p in out]

    def _push_path_around_avoid(
        self,
        pts: List[np.ndarray],
        blocked_door_segs: Sequence[Tuple[np.ndarray, np.ndarray, float]],
        avoid_arr: np.ndarray,
        avoid_radii: np.ndarray,
    ) -> List[np.ndarray]:
        """对粗三角网拉直后仍擦近避让点（如大三角形质心偏内）的线段，沿径向外推插入安全绕行拐点。"""
        if len(pts) < 2 or len(avoid_arr) == 0 or len(avoid_radii) == 0:
            return pts
        empty_avoid = np.zeros((0, 3), dtype=np.float64)
        cur = list(pts)
        for _ in range(2):
            changed = False
            nxt: List[np.ndarray] = [cur[0]]
            for i in range(len(cur) - 1):
                a = cur[i]
                b = cur[i + 1]
                ab = b - a
                ab_xz = np.array([ab[0], ab[2]], dtype=np.float64)
                ab_len2 = float(np.dot(ab_xz, ab_xz))
                inserted = None
                if ab_len2 >= 1.0:
                    # 找出本段中段相对自身避让半径侵入最深的避让点
                    worst_deficit = 0.0
                    worst_d = 0.0
                    worst_rad = 0.0
                    worst_ap = None
                    worst_proj = None
                    for ap, ap_rad_raw in zip(avoid_arr, avoid_radii):
                        ap_rad = float(ap_rad_raw)
                        if ap_rad <= 0.0 or abs(float(ap[1]) - 0.5 * (float(a[1]) + float(b[1]))) > 3.5:
                            continue
                        ap_xz = np.array([ap[0], ap[2]], dtype=np.float64)
                        a_xz = np.array([a[0], a[2]], dtype=np.float64)
                        t = float(np.clip(np.dot(ap_xz - a_xz, ab_xz) / ab_len2, 0.0, 1.0))
                        # 仅对线段内部靠近避让点的情况外推；起点或终点本身贴近时交由相邻段或端点处理
                        if t < 0.05 or t > 0.95:
                            continue
                        proj = a + ab * t
                        d = float(np.hypot(proj[0] - ap[0], proj[2] - ap[2]))
                        deficit = ap_rad - d
                        if deficit > worst_deficit:
                            worst_deficit = deficit
                            worst_d = d
                            worst_rad = ap_rad
                            worst_ap = ap
                            worst_proj = proj

                    if worst_ap is not None and worst_proj is not None:
                        rad_vec = np.array([worst_proj[0] - worst_ap[0], worst_proj[2] - worst_ap[2]], dtype=np.float64)
                        rad_norm = float(np.linalg.norm(rad_vec))
                        perp = np.array([-ab_xz[1], ab_xz[0]], dtype=np.float64)
                        perp_norm = float(np.linalg.norm(perp))
                        perp_u = perp / perp_norm if perp_norm > 1e-6 else np.array([1.0, 0.0])
                        if rad_norm > 0.25:
                            base_dir = rad_vec / rad_norm
                            dirs = [
                                base_dir,
                                np.array([base_dir[0] * 0.906 - base_dir[1] * 0.423, base_dir[0] * 0.423 + base_dir[1] * 0.906]),
                                np.array([base_dir[0] * 0.906 + base_dir[1] * 0.423, -base_dir[0] * 0.423 + base_dir[1] * 0.906]),
                                perp_u,
                                -perp_u,
                            ]
                        else:
                            dirs = [perp_u, -perp_u]

                        ref_y = float(worst_proj[1])
                        target_radii = [
                            worst_rad + 0.6,
                            worst_rad,
                            max(worst_d + 1.5, worst_rad - 1.0),
                            max(worst_d + 0.8, worst_rad - 2.0),
                        ]
                        best_cand = None
                        best_clear = worst_d + 0.35
                        for r_try in target_radii:
                            if r_try <= best_clear:
                                continue
                            for d_vec in dirs:
                                cx = float(worst_ap[0] + d_vec[0] * r_try)
                                cz = float(worst_ap[2] + d_vec[1] * r_try)
                                on_m, gy = self.point_on_mesh([cx, cz], ref_y=ref_y, tol_xz=0.45)
                                if not on_m or abs(gy - ref_y) > 1.5:
                                    continue
                                cand = np.array([cx, gy, cz], dtype=np.float64)
                                if not (
                                    self._segment_walkable_3d(a, cand, blocked_door_segs, empty_avoid, 0.0)
                                    and self._segment_walkable_3d(cand, b, blocked_door_segs, empty_avoid, 0.0)
                                ):
                                    continue
                                # 评估新两段相对 worst_ap 的实际最小净空，必须严格大于原线段净空
                                seg_clear = float('inf')
                                for sa, sb in ((a, cand), (cand, b)):
                                    sab = sb - sa
                                    sab_xz = np.array([sab[0], sab[2]], dtype=np.float64)
                                    l2 = float(np.dot(sab_xz, sab_xz))
                                    tt = 0.0 if l2 < 1e-9 else float(np.clip(
                                        np.dot(np.array([worst_ap[0] - sa[0], worst_ap[2] - sa[2]]), sab_xz) / l2,
                                        0.0, 1.0,
                                    ))
                                    pp = sa + sab * tt
                                    seg_clear = min(seg_clear, float(np.hypot(pp[0] - worst_ap[0], pp[2] - worst_ap[2])))
                                if seg_clear > best_clear:
                                    best_clear = seg_clear
                                    best_cand = cand
                            if best_cand is not None and best_clear >= worst_rad - 0.1:
                                break
                        inserted = best_cand
                if inserted is not None:
                    nxt.append(inserted)
                    changed = True
                nxt.append(b)
            cur = nxt
            if not changed:
                break
        return cur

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

        _, blocked_edges, straddling, split_portals = self._door_topology(closed_doors)
        portal_edges = self._portal_graph_edges(portal_pairs)

        start_2d = start[[0, 2]]
        goal_2d = goal[[0, 2]]
        start_state = (t_start, self._side_key(straddling, t_start, start_2d))
        goal_state = (t_goal, self._side_key(straddling, t_goal, goal_2d))
        goal_strad = straddling.get(t_goal)

        if t_start == t_goal:
            if not goal_strad or not any(_segments_intersect_2d(start_2d, goal_2d, b1, b2) for b1, b2, _ in goal_strad):
                return True

        visited: Set[Tuple[int, Tuple[int, ...]]] = {start_state}
        state_pt: Dict[Tuple[int, Tuple[int, ...]], np.ndarray] = {start_state: start_2d}
        q = deque([start_state])

        while q:
            cur_state = q.popleft()
            for nxt_state, nxt_pt, _, _, _ in self._iter_state_transitions(
                cur_state[0], state_pt[cur_state], blocked_edges, straddling, portal_edges, split_portals
            ):
                if nxt_state == goal_state and nxt_state != start_state:
                    if not goal_strad or not any(_segments_intersect_2d(nxt_pt, goal_2d, b1, b2) for b1, b2, _ in goal_strad):
                        return True
                if nxt_state in visited:
                    continue
                visited.add(nxt_state)
                state_pt[nxt_state] = nxt_pt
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

        _, blocked_edges, straddling, split_portals = self._door_topology(closed_doors)
        portal_edges = self._portal_graph_edges(portal_pairs)

        start_2d = start[[0, 2]]
        visited, state_pt, _ = self._bfs_reachable_states(
            t_start, start_2d, blocked_edges, straddling, portal_edges, split_portals
        )

        reachable: Set[int] = set()
        for idx, g_xyz in enumerate(goals_xyz):
            goal = np.asarray(g_xyz, dtype=np.float64)
            t_goal = self.locate_triangle(goal)
            if t_goal < 0:
                continue
            goal_2d = goal[[0, 2]]
            goal_strad = straddling.get(t_goal)
            g_state = (t_goal, self._side_key(straddling, t_goal, goal_2d))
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
        avoid_radii: Optional[Sequence[float]] = None,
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

        door_segs, blocked_edges, straddling, split_portals = self._door_topology(closed_doors)
        portal_edges = self._portal_graph_edges(portal_pairs)
        avoid_arr, radii_arr = self._normalize_avoid(avoid_points, avoid_radius, avoid_radii)

        # 预处理避让惩罚：按各避让点自身半径与单位步长加权并随距离连续递增（核心禁区极高斜率、外围平方衰减），
        # 避免平坦步进惩罚在避让半径大于走廊宽度时反而奖励“穿 EX 中心少踩三角形”的反转路线。
        has_avoid = len(avoid_arr) > 0
        avoid_specs: List[Tuple[np.ndarray, float, float, float]] = []
        tri_penalty_rate = np.zeros(self.num_tris, dtype=np.float64)
        if has_avoid:
            for ap, r_raw in zip(avoid_arr, radii_arr):
                r_ap = float(r_raw)
                core_r = min(5.4, r_ap * 0.85)
                buf_span = max(r_ap - core_r, 1.0)
                avoid_specs.append((ap, r_ap, core_r, buf_span))
                d = np.linalg.norm(self.centers - ap[None, :], axis=1)
                inside = d < r_ap
                if np.any(inside):
                    norm_buf = np.clip((r_ap - d) / buf_span, 0.0, 1.0)
                    core_extra = np.clip((core_r - d) / max(core_r, 1.0), 0.0, 1.0)
                    rate = 18.0 * (norm_buf ** 2) + np.where(d < core_r, 80.0 + 180.0 * core_extra, 0.0)
                    tri_penalty_rate = np.where(inside, tri_penalty_rate + rate, tri_penalty_rate)

        def _point_avoid_rate(pt: np.ndarray) -> float:
            total = 0.0
            for ap, r_ap, core_r, buf_span in avoid_specs:
                dist_ap = float(np.linalg.norm(pt - ap))
                if dist_ap < r_ap:
                    nb = (r_ap - dist_ap) / buf_span
                    total += 18.0 * nb * nb
                    if dist_ap < core_r:
                        total += 80.0 + 180.0 * (core_r - dist_ap) / max(core_r, 1.0)
            return total

        start_2d = start[[0, 2]]
        goal_2d = goal[[0, 2]]
        start_state = (t_start, self._side_key(straddling, t_start, start_2d))
        goal_state = (t_goal, self._side_key(straddling, t_goal, goal_2d))

        # 若起终点位于同一跨门三角形且直线本身穿过关门，禁止直接短接，强制 A* 尝试绕行或判不可达
        if t_start == t_goal:
            g_strad = straddling.get(t_goal)
            if not g_strad or not any(_segments_intersect_2d(start_2d, goal_2d, b1, b2) for b1, b2, _ in g_strad):
                pts = (
                    self._simplify_walk_points([start, goal], door_segs, avoid_arr, radii_arr)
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

            for nxt_state, nxt_pt, step_cost, pinfo, trans_pt in self._iter_state_transitions(
                cur_ti, cur_pt, blocked_edges, straddling, portal_edges, split_portals
            ):
                if nxt_state in closed_set:
                    continue
                nxt_ti = nxt_state[0]
                if pinfo is not None or not has_avoid:
                    avoid_cost = 0.0
                else:
                    edge_rate = max(
                        0.5 * (float(tri_penalty_rate[cur_ti]) + float(tri_penalty_rate[nxt_ti])),
                        _point_avoid_rate(trans_pt),
                    )
                    avoid_cost = edge_rate * max(step_cost, 0.5)
                ng = cur_g + step_cost + avoid_cost
                if ng < g_score.get(nxt_state, math.inf):
                    g_score[nxt_state] = ng
                    state_pt[nxt_state] = nxt_pt
                    parent[nxt_state] = (cur_state, pinfo, trans_pt)
                    h = (float(np.linalg.norm(self.centers[nxt_ti] - goal_c)) if (use_h and pinfo is None) else 0.0)
                    heapq.heappush(heap, (ng + h, nxt_state))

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

        segments: List[NavSegment] = []
        walk_buf: List[np.ndarray] = [start]
        uses_portal = False

        def _pack_walk(buf: List[np.ndarray]) -> List[Tuple[float, float, float]]:
            if simplify:
                return self._simplify_walk_points(buf, door_segs, avoid_arr, radii_arr)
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
        fixed_closed_doors: Sequence[DoorObj] = (),
    ) -> Tuple[List[DoorObj], List[PortalPair]]:
        """当目标在当前门/电梯限制下不可达、但全开放可达时，返回阻断路径的光幕门与未通电电梯。

        按单设施解锁优先；需串联多设施（如先开门再乘机关电梯）时，沿全开路径顺序返回最先遇到的阻断项。
        `fixed_closed_doors` 中的门视为不可移除障碍（例如递归反查某扇门的绑定开关时，不能通过
        先打开这扇门本身去踩它自己的开关），从而迫使搜索绕行真正的前置门链。
        """
        closed_list = list(closed_doors)
        fixed_list = list(fixed_closed_doors)
        fixed_ids = {d.id for d in fixed_list}
        closed_ids = {d.id for d in closed_list}
        effective_closed = closed_list + [d for d in fixed_list if d.id not in closed_ids]
        removable_doors = [d for d in effective_closed if d.id not in fixed_ids]

        all_portals = list(all_portal_sets)
        active_portals = list(active_portal_sets)
        active_ids = {p.id for p in active_portals}
        locked_portals = [p for p in all_portals if p.id not in active_ids]
        if not removable_doors and not locked_portals:
            return [], []
        if self.can_reach(start_xyz, goal_xyz, closed_doors=effective_closed, portal_pairs=active_portals):
            return [], []
        uncut = self.find_path(start_xyz, goal_xyz, closed_doors=fixed_list, portal_pairs=all_portals, simplify=False)
        if uncut is None:
            return [], []

        # 1. 单设施试撤：在保持 fixed_closed_doors 关闭的前提下，单独打开一扇门或激活一组电梯即可贯通的为直接阻断设施
        culprit_doors: List[DoorObj] = []
        for idx, door in enumerate(removable_doors):
            others = fixed_list + removable_doors[:idx] + removable_doors[idx + 1:]
            if self.can_reach(start_xyz, goal_xyz, closed_doors=others, portal_pairs=active_portals):
                culprit_doors.append(door)
        culprit_portals: List[PortalPair] = []
        for pair in locked_portals:
            if self.can_reach(start_xyz, goal_xyz, closed_doors=effective_closed, portal_pairs=active_portals + [pair]):
                culprit_portals.append(pair)
        if culprit_doors or culprit_portals:
            return culprit_doors, culprit_portals

        # 2. 多设施串联：沿绕开 fixed_closed_doors 的全开最短路径按遇阻顺序收集经过的关门与未激活电梯
        locked_by_id = {p.id: p for p in locked_portals}
        crossed_doors: List[DoorObj] = []
        crossed_door_ids: Set[str] = set()
        used_locked_portals: List[PortalPair] = []
        used_portal_ids: Set[str] = set()
        for seg in uncut.segments:
            if seg.kind == 'walk':
                for door in self.path_blocked_by_doors(seg.points, removable_doors):
                    if door.id not in crossed_door_ids:
                        crossed_door_ids.add(door.id)
                        crossed_doors.append(door)
            elif seg.kind == 'portal' and seg.portal_id in locked_by_id and seg.portal_id not in used_portal_ids:
                used_portal_ids.add(seg.portal_id)
                used_locked_portals.append(locked_by_id[seg.portal_id])
        return crossed_doors, used_locked_portals

    def simplify_path(
        self,
        path: NavPath,
        closed_doors: Iterable[DoorObj] = (),
        avoid_points: Sequence[Sequence[float]] = (),
        avoid_radius: float = 0.0,
        avoid_radii: Optional[Sequence[float]] = None,
    ) -> NavPath:
        """对 `find_path(..., simplify=False)` 返回的原始路径原地执行步行段视线拉直，避免重复跑 A*。"""
        door_segs, _, _, _ = self._door_topology(closed_doors)
        avoid_arr, radii_arr = self._normalize_avoid(avoid_points, avoid_radius, avoid_radii)
        new_segments: List[NavSegment] = []
        all_pts: List[Tuple[float, float, float]] = []
        total_dist = 0.0
        for seg in path.segments:
            if seg.kind == 'walk':
                buf = [np.asarray(p, dtype=np.float64) for p in seg.points]
                pts = tuple(self._simplify_walk_points(buf, door_segs, avoid_arr, radii_arr))
                new_seg = NavSegment(kind='walk', points=pts)
                for i in range(len(pts) - 1):
                    total_dist += float(np.linalg.norm(np.asarray(pts[i + 1]) - np.asarray(pts[i])))
            else:
                new_seg = seg
            new_segments.append(new_seg)
            for pt in new_seg.points:
                if not all_pts or all_pts[-1] != pt:
                    all_pts.append(pt)
        return NavPath(
            points=tuple(all_pts),
            segments=tuple(new_segments),
            distance=round(total_dist, 2),
            uses_portal=path.uses_portal,
        )
