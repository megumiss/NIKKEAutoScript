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
from module.campaign.world.schema import ChapterWorld

# 小地图射线求交与已知 StageSpawner 关联的最大三维误差（世界单位）
STAGE_MATCH_MAX_DIST = 5.0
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
    ) -> FrameObservation:
        """执行完整单帧 3D 观测与实体状态融合。"""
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

        # 1. 小地图目标射线求交到 bg_navi，敌人直接关联游戏权威 StageNode
        squad_xyz = None
        squad_on_mesh = False
        squad_px = None
        enemies: List[ObservedEnemy] = []
        y_sq = float(world.minimap.marker_offsets_y.get('squad_ring', 0.10))
        y_mon = float(world.minimap.marker_offsets_y.get('enemy_normal', 0.01))

        for det in mm_dets:
            low = det.label.lower()
            if 'squad' in low or 'player' in low:
                pt, on_m = self.mm_cam.panel_to_world(det.cx, det.cy, root_xyz, expanded=expanded, y_offset=y_sq)
                if pt is not None and (squad_xyz is None or det.confidence > 0.5):
                    squad_xyz = (round(float(pt[0]), 3), round(float(pt[1]), 3), round(float(pt[2]), 3))
                    squad_on_mesh = on_m
                    squad_px = (det.cx, det.cy)
            elif any(k in low for k in ('enemy', 'boss', 'ex')):
                pt, on_m = self.mm_cam.panel_to_world(det.cx, det.cy, root_xyz, expanded=expanded, y_offset=y_mon)
                if pt is None:
                    continue
                kind = _enemy_kind_from_label(det.label)
                matched = world.match_stage(pt, max_dist=STAGE_MATCH_MAX_DIST)
                enemies.append(
                    ObservedEnemy(
                        kind=matched[0].category_name if matched and matched[0].category_name in ('normal', 'ex', 'boss') else kind,
                        confidence=det.confidence,
                        panel_px=(det.cx, det.cy),
                        world_xyz=(round(float(pt[0]), 3), round(float(pt[1]), 3), round(float(pt[2]), 3)),
                        on_mesh=on_m,
                        stage_id=matched[0].stage_id if matched else None,
                        stage_name=matched[0].game_object if matched else '',
                        match_dist_3d=round(matched[1], 2) if matched else None,
                    )
                )

        # 计算本帧小地图有效可视多边形及落在可视区内的已知 StageNode ID（用于阴性判定已清空关卡）
        footprint = self.mm_cam.panel_footprint_xz(root_xyz, expanded=expanded, margin_px=VIEW_FOOTPRINT_MARGIN_PX)
        visible_stage_ids: List[int] = []
        if footprint is not None and loc.status == 'accepted':
            for st in world.stages:
                if _point_in_quad_2d((st.pos[0], st.pos[2]), footprint):
                    visible_stage_ids.append(st.stage_id)

        # 展开小地图态会遮挡中央主场景且蓝色网格易误检为光幕，严格跳过 scene.onnx
        if expanded:
            return FrameObservation(
                chapter=chapter, difficulty=difficulty, captured_at=now,
                minimap_mode=mode, minimap_closed=False, localization=loc,
                squad_xyz=squad_xyz, squad_on_mesh=squad_on_mesh, squad_panel_px=squad_px,
                enemies=tuple(enemies), panel_footprint_xz=footprint,
                panel_size=panel_size, panel_jpeg_b64=panel_b64,
                visible_stage_ids=tuple(visible_stage_ids),
            )

        # 2. 紧凑态主场景观测 + FieldCamera 位姿估计 + 真值正向投屏匹配
        scene_dets = self.detectors.detect_scene(client_bgr)
        anchor_xyz = np.asarray(squad_xyz if squad_xyz is not None else loc.root_xyz, dtype=np.float64)
        pose0 = self.field_cam.pose_from_target((anchor_xyz[0], anchor_xyz[2]), float(anchor_xyz[1]))

        anchors: List[Tuple[np.ndarray, np.ndarray]] = []
        squad_foot: Optional[Tuple[float, float]] = None
        pose_init = pose0

        # 2a. 小队箭头脚点（优先修正镜头偏离小队时的初始平移，防止邻近关卡误关联）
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
                                    (anchor_xyz[0] + float(dcam[0]), anchor_xyz[2] + float(dcam[1])),
                                    float(anchor_xyz[1]),
                                )
                            break

        # 2b. 主场景敌环（优先匹配小地图确认存活的 StageNode）
        alive_ids = {e.stage_id for e in enemies if e.stage_id is not None}
        cand_stages = [s for s in world.stages if s.stage_id in alive_ids] if alive_ids else list(world.stages)
        ring_dets = [d for d in scene_dets if d.label == 'scene_enemy_ring']
        if cand_stages and ring_dets:
            st_pts = np.asarray([s.pos for s in cand_stages], dtype=np.float64)
            st_uv, _, st_ok = self.field_cam.world_to_screen(st_pts, pose_init)
            used = set()
            for det in ring_dets:
                obs_uv = np.array([det.cx, det.cy], dtype=np.float64)
                best_i, best_err = None, 130.0
                for i in range(len(cand_stages)):
                    if i in used or not st_ok[i]:
                        continue
                    err = float(np.linalg.norm(st_uv[i] - obs_uv))
                    if err < best_err:
                        best_err, best_i = err, i
                if best_i is not None:
                    used.add(best_i)
                    anchors.append((st_pts[best_i], obs_uv))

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
            chapter=chapter, difficulty=difficulty, captured_at=now,
            minimap_mode=mode, minimap_closed=False, localization=loc,
            squad_xyz=squad_xyz, squad_on_mesh=squad_on_mesh, squad_panel_px=squad_px,
            squad_screen_foot=squad_foot,
            enemies=tuple(enemies), doors=tuple(doors_obs), triggers=tuple(triggers_obs),
            portals=tuple(portals_obs), scene_detections=tuple(scene_dets),
            field_camera=field_pose, panel_footprint_xz=footprint,
            panel_size=panel_size, panel_jpeg_b64=panel_b64,
            visible_stage_ids=tuple(visible_stage_ids),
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
