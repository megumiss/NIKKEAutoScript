"""单帧 3D 综合观测器：融合小地图 3D 定位、射线实体匹配与主场景正向投屏状态识别。

输出纯 3D 强类型 FrameObservation，所有敌人、光幕门、机关、传送门与收集品均携带游戏权威 ID，
不再输出旧 2D 底图单应矩阵或启发式坐标猜测。
"""

import base64
from dataclasses import dataclass, field
import time
from typing import Dict, List, Optional, Sequence, Tuple

import cv2
import numpy as np
from scipy.optimize import linear_sum_assignment

from module.campaign.vision.camera import (
    ARROW_GROUND_OFFSET_PX,
    FieldCamera,
    FieldCameraPose,
    MiniMapCamera,
)
from module.campaign.vision.detector import CampaignDetectors, Detection, get_detectors
from module.campaign.vision.frame import (
    CLIENT_H,
    CLIENT_W,
    crop_panel,
    minimap_closed as is_minimap_closed,
    minimap_state,
    validate_client_frame,
)
from module.campaign.vision.localizer import LocalizationResult, MinimapLocalizer
from module.campaign.world.catalog import DEFAULT_CAMPAIGN_DATA_ROOT, load_chapter_world
from module.campaign.world.schema import ChapterWorld, StageNode

# 小地图射线求交与已知 StageSpawner 关联的最大三维误差（世界单位）
STAGE_MATCH_MAX_DIST = 5.0
# 当射线未命中网格时，允许依赖小地图正向投影等距误差兜底关联的放宽 3D 上限
STAGE_MATCH_OFFMESH_MAX_DIST = 6.5
# 正向小地图投影折算成世界单位后的最大允许误差
STAGE_MATCH_MAX_PROJ_WORLD = 6.5
# 二分图匹配中虚拟未匹配槽位代价：高于该阈值宁可保持未匹配也不强行错绑远处/已清关卡
STAGE_MATCH_UNMATCHED_COST = 6.2
# 状态先验惩罚（世界单位等价）：解决 0.83u~2.55u 不同波次同位重叠时新旧波次错绑
STAGE_STATUS_PENALTY: Dict[str, float] = {
    'alive': 0.0,
    'engaged': 0.0,
    'unknown': 0.2,
    'empty': 2.0,
    'cleared': 3.4,
    'dormant': 3.8,
}
# 主场景正向投屏与 scene.onnx 框中心配对的最大像素容差
SCENE_MATCH_MAX_PX = 95.0
# 面板边缘安全内缩（像素），用于判定哪些已知 StageNode 在本帧视野内可靠可见
VIEW_FOOTPRINT_MARGIN_PX = 24.0


@dataclass(frozen=True)
class ObservedEnemy:
    """本帧小地图检出的存活敌人（已尽量绑定游戏 stage_id）。"""

    kind: str                                   # 'normal' | 'ex' | 'boss'
    confidence: float
    panel_px: Tuple[float, float]
    world_xyz: Tuple[float, float, float]
    on_mesh: bool
    stage_id: Optional[int] = None
    stage_name: str = ''
    match_dist_3d: Optional[float] = None


@dataclass(frozen=True)
class ObservedDoor:
    """主场景中观测到的已知光幕门状态。"""

    door_id: str
    game_object: str
    state: str                                  # 'closed' | 'open'
    screen_uv: Tuple[float, float]
    confidence: float = 0.0


@dataclass(frozen=True)
class ObservedTrigger:
    """主场景中观测到的已知地面机关状态。"""

    trigger_id: str
    game_object: str
    state: str                                  # 'off' | 'on'
    screen_uv: Tuple[float, float]
    confidence: float = 0.0


@dataclass(frozen=True)
class ObservedPortal:
    """主场景中观测到的已知传送门/电梯。"""

    portal_id: str
    game_object: str
    screen_uv: Tuple[float, float]
    confidence: float = 0.0


@dataclass(frozen=True)
class FrameObservation:
    """单帧完整 3D 观测快照。"""

    chapter: int
    difficulty: str
    captured_at: float
    minimap_mode: Optional[str]                 # 'compact' | 'expanded' | None
    minimap_closed: bool
    localization: Optional[LocalizationResult]
    squad_xyz: Optional[Tuple[float, float, float]] = None
    squad_on_mesh: bool = False
    squad_panel_px: Optional[Tuple[float, float]] = None
    squad_screen_foot: Optional[Tuple[float, float]] = None
    enemies: Tuple[ObservedEnemy, ...] = ()
    doors: Tuple[ObservedDoor, ...] = ()
    triggers: Tuple[ObservedTrigger, ...] = ()
    portals: Tuple[ObservedPortal, ...] = ()
    scene_detections: Tuple[Detection, ...] = ()
    field_camera: Optional[FieldCameraPose] = None
    panel_footprint_xz: Optional[np.ndarray] = None
    panel_size: Optional[Tuple[int, int]] = None
    panel_jpeg_b64: Optional[str] = None
    visible_stage_ids: Tuple[int, ...] = ()

    @property
    def accepted(self) -> bool:
        return self.localization is not None and self.localization.status == 'accepted'


def _enemy_kind_from_label(label: str) -> str:
    low = label.lower()
    if 'boss' in low:
        return 'boss'
    if 'ex' in low:
        return 'ex'
    return 'normal'


def _category_mismatch_penalty(det_kind: str, stage: StageNode) -> float:
    """计算小地图检测类别与游戏关卡真值类别的一致性惩罚（兼容剧情图标常被检为 normal）。"""
    cat = stage.category_name
    if det_kind == cat or (det_kind == 'normal' and cat == 'scenario'):
        return 0.0
    if det_kind == 'ex' or cat == 'ex':
        return 2.8
    if det_kind == 'boss' or cat == 'boss':
        return 2.4
    return 2.6


def match_enemies_to_stages(
    world: ChapterWorld,
    mm_cam: MiniMapCamera,
    root_xyz: np.ndarray,
    expanded: bool,
    raw_enemies: Sequence[Tuple[Detection, str, np.ndarray, bool]],
    *,
    stage_statuses: Optional[Dict[int, str]] = None,
    y_offset: float = 0.01,
) -> List[ObservedEnemy]:
    """用小地图正向投影与 3D 射线双域代价，对全部检出敌人执行状态感知的全局一对一匈牙利匹配。

    设计要点：
    - 同时融合 3D 射线距与正向投影透视折算距，消除斜坡/高台射线放大畸变；
    - 引入 6 态波次先验惩罚与类别一致性惩罚，避免 Ch13/Ch47(0.83~0.88u) 同位波次错绑与 Ch18(2.55u) 普通/EX 混淆；
    - 全局一对一分配保证 Ch43/Ch50(2.82~3.18u) 紧邻同波多怪绝不坍缩到同一 stage_id。
    """
    n_det = len(raw_enemies)
    if n_det == 0:
        return []
    stages = world.stages
    n_st = len(stages)
    if n_st == 0:
        return [
            ObservedEnemy(
                kind=kind,
                confidence=det.confidence,
                panel_px=(det.cx, det.cy),
                world_xyz=(round(float(pt[0]), 3), round(float(pt[1]), 3), round(float(pt[2]), 3)),
                on_mesh=on_m,
            )
            for det, kind, pt, on_m in raw_enemies
        ]

    focal, _, _, _, _ = mm_cam.intrinsics(expanded=expanded)
    st_pts = np.asarray([st.pos for st in stages], dtype=np.float64)
    st_pts_marker = st_pts.copy()
    st_pts_marker[:, 1] += y_offset
    st_uv, st_depth, st_valid = mm_cam.world_to_panel(st_pts_marker, root_xyz, expanded=expanded)
    px_per_unit = np.where(st_valid & (st_depth > 0.5), focal / np.maximum(st_depth, 0.5), 1.0)

    # 扩展列 [0..n_st-1] 为真实 StageNode，[n_st..n_st+n_det-1] 为每个检测的专属未匹配槽位
    inf_cost = 1e6
    cost = np.full((n_det, n_st + n_det), inf_cost, dtype=np.float64)
    dist_3d_mat = np.full((n_det, n_st), np.inf, dtype=np.float64)

    for i, (det, kind, pt, on_m) in enumerate(raw_enemies):
        cost[i, n_st + i] = STAGE_MATCH_UNMATCHED_COST
        det_uv = np.array([det.cx, det.cy], dtype=np.float64)
        dists_3d = np.linalg.norm(st_pts - pt[None, :], axis=1)
        dist_3d_mat[i] = dists_3d
        px_errs_world = np.where(
            st_valid,
            np.linalg.norm(st_uv - det_uv[None, :], axis=1) / px_per_unit,
            np.inf,
        )
        max_3d = STAGE_MATCH_MAX_DIST if on_m else STAGE_MATCH_OFFMESH_MAX_DIST
        for j, st in enumerate(stages):
            d3 = float(dists_3d[j])
            dp = float(px_errs_world[j])
            if not st_valid[j]:
                continue
            if d3 > max_3d or dp > STAGE_MATCH_MAX_PROJ_WORLD:
                continue
            if stage_statuses is not None and st.stage_id in stage_statuses:
                status = stage_statuses[st.stage_id]
            else:
                status = 'unknown' if st.awake_load else 'dormant'
            geom_cost = 0.55 * d3 + 0.45 * dp
            status_pen = STAGE_STATUS_PENALTY.get(status, 0.2)
            cat_pen = _category_mismatch_penalty(kind, st)
            cost[i, j] = geom_cost + status_pen + cat_pen

    row_ind, col_ind = linear_sum_assignment(cost)
    assigned: Dict[int, Optional[int]] = {}
    for r, c in zip(row_ind, col_ind):
        if c < n_st and cost[r, c] < STAGE_MATCH_UNMATCHED_COST:
            assigned[int(r)] = int(c)
        else:
            assigned[int(r)] = None

    observed: List[ObservedEnemy] = []
    for i, (det, kind, pt, on_m) in enumerate(raw_enemies):
        j = assigned.get(i)
        if j is not None:
            st = stages[j]
            resolved_kind = st.category_name if st.category_name in ('normal', 'ex', 'boss') else kind
            observed.append(
                ObservedEnemy(
                    kind=resolved_kind,
                    confidence=det.confidence,
                    panel_px=(det.cx, det.cy),
                    world_xyz=(round(float(pt[0]), 3), round(float(pt[1]), 3), round(float(pt[2]), 3)),
                    on_mesh=on_m,
                    stage_id=st.stage_id,
                    stage_name=st.game_object,
                    match_dist_3d=round(float(dist_3d_mat[i, j]), 2),
                )
            )
        else:
            observed.append(
                ObservedEnemy(
                    kind=kind,
                    confidence=det.confidence,
                    panel_px=(det.cx, det.cy),
                    world_xyz=(round(float(pt[0]), 3), round(float(pt[1]), 3), round(float(pt[2]), 3)),
                    on_mesh=on_m,
                )
            )
    return observed


def _point_in_quad_2d(point_xz: Tuple[float, float], quad: np.ndarray) -> bool:
    contour = quad.astype(np.float32).reshape(-1, 1, 2)
    return cv2.pointPolygonTest(contour, (float(point_xz[0]), float(point_xz[1])), False) >= 0


class CampaignObserver:
    """跨帧复用章节 3D 世界、定位器、相机与 ONNX 模型的观测引擎。"""

    def __init__(self, root=DEFAULT_CAMPAIGN_DATA_ROOT, detectors: Optional[CampaignDetectors] = None):
        self.root = root
        self._detectors = detectors
        self._key: Optional[Tuple[int, str]] = None
        self.world: Optional[ChapterWorld] = None
        self.mm_cam: Optional[MiniMapCamera] = None
        self.field_cam: Optional[FieldCamera] = None
        self.localizer: Optional[MinimapLocalizer] = None
        self._last_root: Optional[Tuple[float, float, float]] = None
        self._last_expanded: Optional[bool] = None

    @property
    def detectors(self) -> CampaignDetectors:
        if self._detectors is None:
            self._detectors = get_detectors()
        return self._detectors

    def bind(self, chapter: int, difficulty: str) -> ChapterWorld:
        """切换到指定章节与难度，仅在换章或换难度时重建 3D 相机与定位器缓存。"""
        key = (int(chapter), str(difficulty).lower())
        if self._key == key and self.world is not None:
            return self.world
        world = load_chapter_world(key[0], key[1], root=self.root)
        mm_cam = MiniMapCamera(world)
        self.world = world
        self.mm_cam = mm_cam
        self.field_cam = FieldCamera(world)
        self.localizer = MinimapLocalizer(world, camera=mm_cam)
        self._key = key
        self._last_root = None
        self._last_expanded = None
        return world

    def reset_tracking(self):
        """丢弃 Warm-Start 初值（切章、进出战斗或大幅切屏后调用）。"""
        self._last_root = None
        self._last_expanded = None

    def minimap_closed(self, image_bgr: np.ndarray) -> bool:
        return is_minimap_closed(image_bgr)

    def observe(
        self,
        client_bgr: np.ndarray,
        identity: Tuple[int, str],
        captured_at: Optional[float] = None,
        *,
        use_warm_start: bool = True,
        encode_panel: bool = False,
        expected_root: Optional[Sequence[float]] = None,
        stage_statuses: Optional[Dict[int, str]] = None,
        expected_camera_xz: Optional[Tuple[float, float]] = None,
        skip_scene: bool = False,
    ) -> FrameObservation:
        """执行完整单帧 3D 观测与实体状态融合。

        - stage_statuses：可选的关卡 6 态字典，供小地图匈牙利匹配与主场景敌环锚点剔除 dormant/cleared；
        - expected_camera_xz：拖屏后传入的镜头中心 XZ 先验，防止空白路段无锚点退化 zero_fit 时回弹至小队坐标；
        - skip_scene：为 True 时仅执行小地图 3D 定位与小地图目标检测，跳过 scene.onnx 与主相机拟合，
          供步行停稳轮询提速；停稳后可调用 enrich_scene() 零重复定位地补全主场景观测。
        """
        validate_client_frame(client_bgr)
        now = time.time() if captured_at is None else float(captured_at)
        chapter, difficulty = int(identity[0]), str(identity[1]).lower()
        world = self.bind(chapter, difficulty)

        mode = minimap_state(client_bgr)
        closed = False if mode is not None else is_minimap_closed(client_bgr)
        if mode not in ('compact', 'expanded'):
            return FrameObservation(
                chapter=chapter, difficulty=difficulty, captured_at=now,
                minimap_mode=None, minimap_closed=closed, localization=None,
            )

        expanded = (mode == 'expanded')
        panel = crop_panel(client_bgr, expanded=expanded)
        panel_size = (int(panel.shape[1]), int(panel.shape[0]))
        panel_b64 = None
        if encode_panel:
            ok, buf = cv2.imencode('.jpg', panel, [cv2.IMWRITE_JPEG_QUALITY, 82])
            if ok:
                panel_b64 = 'data:image/jpeg;base64,' + base64.b64encode(buf.tobytes()).decode('ascii')

        warm = None
        if expected_root is not None:
            warm = expected_root
        elif use_warm_start and self._last_root is not None and self._last_expanded == expanded:
            warm = self._last_root

        loc = self.localizer.localize(panel, expanded=expanded, warm_root=warm)
        if loc.status == 'rejected' or loc.root_xyz is None:
            return FrameObservation(
                chapter=chapter, difficulty=difficulty, captured_at=now,
                minimap_mode=mode, minimap_closed=False, localization=loc,
                panel_size=panel_size, panel_jpeg_b64=panel_b64,
            )

        if loc.status == 'accepted':
            self._last_root = loc.root_xyz
            self._last_expanded = expanded

        root_xyz = np.asarray(loc.root_xyz, dtype=np.float64)
        mm_dets = (
            self.detectors.detect_expanded(panel) if expanded
            else self.detectors.detect_compact(client_bgr)
        )

        # 1. 小地图目标射线求交到 bg_navi，全部敌人经双域状态感知匈牙利匹配一对一绑定游戏 StageNode
        squad_xyz = None
        squad_on_mesh = False
        squad_px = None
        squad_conf = -1.0
        raw_enemies: List[Tuple[Detection, str, np.ndarray, bool]] = []
        y_sq = float(world.minimap.marker_offsets_y.get('squad_ring', 0.10))
        y_mon = float(world.minimap.marker_offsets_y.get('enemy_normal', 0.01))

        for det in mm_dets:
            low = det.label.lower()
            if 'squad' in low or 'player' in low:
                pt, on_m = self.mm_cam.panel_to_world(det.cx, det.cy, root_xyz, expanded=expanded, y_offset=y_sq)
                if pt is not None and det.confidence > squad_conf:
                    squad_xyz = (round(float(pt[0]), 3), round(float(pt[1]), 3), round(float(pt[2]), 3))
                    squad_on_mesh = on_m
                    squad_px = (det.cx, det.cy)
                    squad_conf = det.confidence
            elif any(k in low for k in ('enemy', 'boss', 'ex')):
                pt, on_m = self.mm_cam.panel_to_world(det.cx, det.cy, root_xyz, expanded=expanded, y_offset=y_mon)
                if pt is None:
                    continue
                raw_enemies.append((det, _enemy_kind_from_label(det.label), pt, on_m))

        enemies = match_enemies_to_stages(
            world,
            self.mm_cam,
            root_xyz,
            expanded,
            raw_enemies,
            stage_statuses=stage_statuses,
            y_offset=y_mon,
        )

        # 计算本帧小地图有效可视多边形及落在可视区内的已知 StageNode ID（用于阴性判定已清空关卡）
        footprint = self.mm_cam.panel_footprint_xz(root_xyz, expanded=expanded, margin_px=VIEW_FOOTPRINT_MARGIN_PX)
        visible_stage_ids: List[int] = []
        if footprint is not None and loc.status == 'accepted':
            for st in world.stages:
                if _point_in_quad_2d((st.pos[0], st.pos[2]), footprint):
                    visible_stage_ids.append(st.stage_id)

        base_obs = FrameObservation(
            chapter=chapter, difficulty=difficulty, captured_at=now,
            minimap_mode=mode, minimap_closed=False, localization=loc,
            squad_xyz=squad_xyz, squad_on_mesh=squad_on_mesh, squad_panel_px=squad_px,
            enemies=tuple(enemies), panel_footprint_xz=footprint,
            panel_size=panel_size, panel_jpeg_b64=panel_b64,
            visible_stage_ids=tuple(visible_stage_ids),
        )

        # 展开小地图态会遮挡中央主场景且蓝色网格易误检为光幕，严格跳过 scene.onnx；停稳轮询同样按需跳过
        if expanded or skip_scene:
            return base_obs

        return self.enrich_scene(
            client_bgr,
            base_obs,
            stage_statuses=stage_statuses,
            expected_camera_xz=expected_camera_xz,
        )

    def enrich_scene(
        self,
        client_bgr: np.ndarray,
        obs: FrameObservation,
        *,
        stage_statuses: Optional[Dict[int, str]] = None,
        expected_camera_xz: Optional[Tuple[float, float]] = None,
        encode_panel: bool = False,
    ) -> FrameObservation:
        """在已有小地图定位结果的紧凑帧上补全 scene.onnx、FieldCamera 拟合与正向投屏实体状态。"""
        if obs.minimap_mode != 'compact' or obs.localization is None or obs.localization.root_xyz is None:
            return obs
        if obs.field_camera is not None and (not encode_panel or obs.panel_jpeg_b64 is not None):
            return obs

        world = self.bind(obs.chapter, obs.difficulty)
        loc = obs.localization
        squad_xyz = obs.squad_xyz
        enemies = obs.enemies

        panel_b64 = obs.panel_jpeg_b64
        if encode_panel and panel_b64 is None:
            panel = crop_panel(client_bgr, expanded=False)
            ok, buf = cv2.imencode('.jpg', panel, [cv2.IMWRITE_JPEG_QUALITY, 82])
            if ok:
                panel_b64 = 'data:image/jpeg;base64,' + base64.b64encode(buf.tobytes()).decode('ascii')

        # 2. 紧凑态主场景观测 + FieldCamera 位姿估计 + 真值正向投屏匹配
        scene_dets = self.detectors.detect_scene(client_bgr)
        anchor_xyz = np.asarray(squad_xyz if squad_xyz is not None else loc.root_xyz, dtype=np.float64)
        # 跨屏拖离小队后（squad_xyz 为 None），已确认的 loc.root_xyz 即真实镜头中心，优于纯推算先验防累积漂移
        if squad_xyz is None and loc.status == 'accepted':
            init_cam_xz = (float(loc.root_xyz[0]), float(loc.root_xyz[2]))
        elif expected_camera_xz is not None:
            init_cam_xz = (float(expected_camera_xz[0]), float(expected_camera_xz[1]))
        else:
            init_cam_xz = (float(anchor_xyz[0]), float(anchor_xyz[2]))
        pose0 = self.field_cam.pose_from_target(init_cam_xz, float(anchor_xyz[1]))

        anchors: List[Tuple[np.ndarray, np.ndarray]] = []
        squad_foot: Optional[Tuple[float, float]] = None
        pose_init = pose0

        # 2a. 小队箭头脚点（优先修正镜头偏离初值时的平移，防止邻近关卡误关联）
        if squad_xyz is not None:
            sq_uv0, _, sq_ok = self.field_cam.world_to_screen(anchor_xyz, pose0)
            if sq_ok[0]:
                for det in scene_dets:
                    if 'squad_arrow' in det.label:
                        foot = np.array([det.cx, det.cy + ARROW_GROUND_OFFSET_PX], dtype=np.float64)
                        if float(np.linalg.norm(foot - sq_uv0[0])) < 450.0:
                            squad_foot = (round(float(foot[0]), 1), round(float(foot[1]), 1))
                            anchors.append((anchor_xyz.copy(), foot))
                            duv = foot - sq_uv0[0]
                            if float(np.linalg.norm(duv)) > 25.0:
                                j0 = self.field_cam.screen_jacobian(anchor_xyz, pose0)
                                dcam = np.linalg.solve(j0, duv)
                                pose_init = self.field_cam.pose_from_target(
                                    (pose0.target_xz[0] + float(dcam[0]), pose0.target_xz[1] + float(dcam[1])),
                                    float(anchor_xyz[1]),
                                )
                            break

        # 2b. 主场景敌环（优先匹配小地图确认存活的 StageNode；无阳性时仅限未清活跃关卡，防 cleared/dormant 污染）
        alive_ids = {e.stage_id for e in enemies if e.stage_id is not None}
        if alive_ids:
            cand_stages = [s for s in world.stages if s.stage_id in alive_ids]
        elif stage_statuses is not None:
            cand_stages = [
                s for s in world.stages
                if stage_statuses.get(s.stage_id, 'unknown' if s.awake_load else 'dormant') in ('alive', 'engaged', 'unknown')
            ]
        else:
            awake_stages = [s for s in world.stages if s.awake_load]
            cand_stages = awake_stages if awake_stages else list(world.stages)
        ring_dets = [d for d in scene_dets if d.label == 'scene_enemy_ring']
        if cand_stages and ring_dets:
            st_pts = np.asarray([s.pos for s in cand_stages], dtype=np.float64)
            st_uv, _, st_ok = self.field_cam.world_to_screen(st_pts, pose_init)
            pairs = []
            for di, det in enumerate(ring_dets):
                obs_uv = np.array([det.cx, det.cy], dtype=np.float64)
                for si in range(len(cand_stages)):
                    if not st_ok[si]:
                        continue
                    err = float(np.linalg.norm(st_uv[si] - obs_uv))
                    if err < 130.0:
                        pairs.append((err, di, si, obs_uv))
            pairs.sort(key=lambda item: item[0])
            used_d, used_s = set(), set()
            for _, di, si, obs_uv in pairs:
                if di in used_d or si in used_s:
                    continue
                used_d.add(di)
                used_s.add(si)
                anchors.append((st_pts[si], obs_uv))

        # 2c. 地面机关与传送门作为补充锚点（一对一匹配防邻近实体串扰）
        sw_dets = [d for d in scene_dets if d.label in ('scene_ground_mechanism_off', 'scene_ground_mechanism_on')]
        if world.triggers and sw_dets:
            tr_pts = np.asarray([t.pos for t in world.triggers], dtype=np.float64)
            tr_uv, _, tr_ok = self.field_cam.world_to_screen(tr_pts, pose_init)
            pairs = []
            for di, det in enumerate(sw_dets):
                obs_uv = np.array([det.cx, det.cy], dtype=np.float64)
                for ti in range(len(world.triggers)):
                    if not tr_ok[ti]:
                        continue
                    err = float(np.linalg.norm(tr_uv[ti] - obs_uv))
                    if err < 130.0:
                        pairs.append((err, di, ti, obs_uv))
            pairs.sort(key=lambda item: item[0])
            used_d, used_t = set(), set()
            for _, di, ti, obs_uv in pairs:
                if di in used_d or ti in used_t:
                    continue
                used_d.add(di)
                used_t.add(ti)
                anchors.append((tr_pts[ti], obs_uv))

        pt_dets = [d for d in scene_dets if d.label in ('scene_elevator_start', 'scene_elevator_end')]
        if world.portals and pt_dets:
            p_pts = np.asarray([p.pos for p in world.portals], dtype=np.float64)
            p_uv, _, p_ok = self.field_cam.world_to_screen(p_pts, pose_init)
            pairs = []
            for di, det in enumerate(pt_dets):
                obs_uv = np.array([det.cx, det.cy], dtype=np.float64)
                for pi in range(len(world.portals)):
                    if not p_ok[pi]:
                        continue
                    err = float(np.linalg.norm(p_uv[pi] - obs_uv))
                    if err < 150.0:
                        pairs.append((err, di, pi, obs_uv))
            pairs.sort(key=lambda item: item[0])
            used_d, used_p = set(), set()
            for _, di, pi, obs_uv in pairs:
                if di in used_d or pi in used_p:
                    continue
                used_d.add(di)
                used_p.add(pi)
                anchors.append((p_pts[pi], obs_uv))

        field_pose = self.field_cam.fit_pose(
            (pose_init.target_xz[0], pose_init.target_y, pose_init.target_xz[1]),
            anchors,
        )

        # 3. 用精配准后的主相机将全部已知 Door / Trigger / Portal 正向投屏并关联实时状态
        doors_obs = self._observe_doors(world, field_pose, scene_dets)
        triggers_obs = self._observe_triggers(world, field_pose, sw_dets)
        portals_obs = self._observe_portals(world, field_pose, pt_dets)

        return FrameObservation(
            chapter=obs.chapter, difficulty=obs.difficulty, captured_at=obs.captured_at,
            minimap_mode=obs.minimap_mode, minimap_closed=False, localization=loc,
            squad_xyz=squad_xyz, squad_on_mesh=obs.squad_on_mesh, squad_panel_px=obs.squad_panel_px,
            squad_screen_foot=squad_foot,
            enemies=enemies, doors=tuple(doors_obs), triggers=tuple(triggers_obs),
            portals=tuple(portals_obs), scene_detections=tuple(scene_dets),
            field_camera=field_pose, panel_footprint_xz=obs.panel_footprint_xz,
            panel_size=obs.panel_size, panel_jpeg_b64=panel_b64,
            visible_stage_ids=obs.visible_stage_ids,
        )

    def _observe_doors(self, world: ChapterWorld, pose: FieldCameraPose, scene_dets: List[Detection]) -> List[ObservedDoor]:
        """正向投屏已知光幕门，按近邻是否检到能量幕判断 closed / open（仅对完整落入安全视野的门做阴性判定）。"""
        if not world.doors:
            return []
        curtains = [d for d in scene_dets if d.label == 'scene_barrier_curtain']
        pillars = [d for d in scene_dets if d.label == 'scene_barrier_pillar']
        door_pts = np.asarray([d.pos for d in world.doors], dtype=np.float64)
        uvs, _, ok = self.field_cam.world_to_screen(door_pts, pose)

        results: List[ObservedDoor] = []
        for door, uv, valid in zip(world.doors, uvs, ok):
            if not valid:
                continue
            u, v = float(uv[0]), float(uv[1])
            if not (260.0 <= u <= CLIENT_W - 140.0 and 120.0 <= v <= CLIENT_H - 120.0):
                continue
            best_curtain = None
            for c in curtains:
                # 能量幕框底部或中心覆盖门中心附近即视为挡路
                cx, cy = c.cx, c.cy
                in_box = (c.xyxy[0] - 40.0 <= u <= c.xyxy[2] + 40.0 and c.xyxy[1] - 40.0 <= v <= c.xyxy[3] + 55.0)
                dist = float(np.hypot(cx - u, cy - v))
                if in_box or dist <= 125.0:
                    if best_curtain is None or c.confidence > best_curtain.confidence:
                        best_curtain = c
            if best_curtain is not None:
                results.append(ObservedDoor(door.id, door.game_object, 'closed', (round(u, 1), round(v, 1)), best_curtain.confidence))
            else:
                # 若镜头正视门区域且检到了立柱（或门完全在视野中央无遮挡）而无能量幕，视为已开启
                has_pillar = any(float(np.hypot(p.cx - u, p.xyxy[3] - v)) <= 180.0 for p in pillars)
                in_core = (360.0 <= u <= CLIENT_W - 220.0 and 180.0 <= v <= CLIENT_H - 180.0)
                if has_pillar or in_core:
                    results.append(ObservedDoor(door.id, door.game_object, 'open', (round(u, 1), round(v, 1)), 0.0))
        return results

    def _observe_triggers(self, world: ChapterWorld, pose: FieldCameraPose, sw_dets: List[Detection]) -> List[ObservedTrigger]:
        """一对一关联主场景检出的地面机关，返回实测检测框中心供精准点击微调。"""
        if not world.triggers or not sw_dets:
            return []
        pts = np.asarray([t.pos for t in world.triggers], dtype=np.float64)
        uvs, _, ok = self.field_cam.world_to_screen(pts, pose)
        pairs = []
        for ti, (trig, uv, valid) in enumerate(zip(world.triggers, uvs, ok)):
            if not valid:
                continue
            u, v = float(uv[0]), float(uv[1])
            for di, det in enumerate(sw_dets):
                d = float(np.hypot(det.cx - u, det.cy - v))
                if d < SCENE_MATCH_MAX_PX:
                    pairs.append((d, -det.confidence, ti, di))
        pairs.sort()
        used_t, used_d = set(), set()
        results: List[ObservedTrigger] = []
        for _, _, ti, di in pairs:
            if ti in used_t or di in used_d:
                continue
            used_t.add(ti)
            used_d.add(di)
            trig = world.triggers[ti]
            det = sw_dets[di]
            state = 'on' if det.label.endswith('_on') else 'off'
            results.append(ObservedTrigger(trig.id, trig.game_object, state, (round(det.cx, 1), round(det.cy, 1)), det.confidence))
        return results

    def _observe_portals(self, world: ChapterWorld, pose: FieldCameraPose, pt_dets: List[Detection]) -> List[ObservedPortal]:
        """一对一关联主场景检出的电梯/传送门底座，返回实测检测框中心供过电梯精准点击。"""
        if not world.portals or not pt_dets:
            return []
        pts = np.asarray([p.pos for p in world.portals], dtype=np.float64)
        uvs, _, ok = self.field_cam.world_to_screen(pts, pose)
        max_px = SCENE_MATCH_MAX_PX + 25.0
        pairs = []
        for pi, (portal, uv, valid) in enumerate(zip(world.portals, uvs, ok)):
            if not valid:
                continue
            u, v = float(uv[0]), float(uv[1])
            for di, det in enumerate(pt_dets):
                d = float(np.hypot(det.cx - u, det.cy - v))
                if d < max_px:
                    pairs.append((d, -det.confidence, pi, di))
        pairs.sort()
        used_p, used_d = set(), set()
        results: List[ObservedPortal] = []
        for _, _, pi, di in pairs:
            if pi in used_p or di in used_d:
                continue
            used_p.add(pi)
            used_d.add(di)
            portal = world.portals[pi]
            det = pt_dets[di]
            results.append(ObservedPortal(portal.id, portal.game_object, (round(det.cx, 1), round(det.cy, 1)), det.confidence))
        return results
