"""3D 章节世界的数据模型定义。

所有空间坐标均采用 Unity 游戏原生 3D 世界坐标 (x, y, z)，其中 y 为高程轴，
全 51 章保持统一物理尺度；实体均以游戏内唯一标识建索引。
"""

from dataclasses import dataclass, field
import math
from typing import Dict, List, Optional, Tuple

import numpy as np


Vec3 = Tuple[float, float, float]


@dataclass(frozen=True)
class CameraSpec:
    """章节主场景透视相机参数（直接来自游戏 CameraPoint）。"""

    yaw_deg: float
    pitch_deg: float
    fov_deg: float
    zoom_min: float
    zoom_max: float
    initial_pos: Vec3
    default_dist: float


@dataclass(frozen=True)
class MinimapCameraSpec:
    """全局小地图透视相机与 1776×999 HUD 参数（来自 MiniMapCamera Prefab）。"""

    local_xyz: Vec3
    pitch_deg: float
    fov_deg: float
    near: float
    far: float
    extension_scale: float
    lerp_speed: float
    chroma_threshold: float
    compact_box_ltrb: Tuple[int, int, int, int]
    expanded_roi_ltrb: Tuple[int, int, int, int]
    expanded_center_px: Tuple[float, float]
    expanded_full_h_px: float
    marker_offsets_y: Dict[str, float]


@dataclass(frozen=True)
class StageNode:
    """关卡实体（StageSpawner 与 CampaignStageTable 联结结果）。"""

    stage_id: int
    game_object: str
    position_id: str
    pos: Vec3
    category: int
    category_name: str      # 'normal' | 'scenario' | 'ex' | 'boss'
    stage_type: int
    stage_type_name: str    # 'main' | 'sub'
    stage_child: int
    parents_id: int
    group_id: int
    quick_battle: bool
    has_scenario: bool
    name_key: str
    awake_load: bool = True
    spawn_after_stage_ids: Tuple[int, ...] = ()

    @property
    def is_combat(self) -> bool:
        """普通敌与 Boss 均可自动进入战斗；EX 与纯剧情点不计入普通战斗。"""
        return self.category_name in ('normal', 'boss')

    @property
    def is_ex(self) -> bool:
        """是否为 EX 挑战关（自动主线默认规避）。"""
        return self.category_name == 'ex'

    @property
    def is_boss(self) -> bool:
        """是否为章节关底 Boss。"""
        return self.category_name == 'boss'

    @property
    def is_scenario(self) -> bool:
        """是否为纯剧情触发点（不进战斗）。"""
        return self.category_name == 'scenario'


@dataclass(frozen=True)
class DoorObj:
    """光幕屏障门（精确中心、朝向、门宽、初始态及绑定机关 ID 列表）。"""

    id: str
    game_object: str
    position_id: str
    pos: Vec3
    yaw_deg: float
    width: float
    door_type: int
    repeatable: bool
    bind_trigger_ids: Tuple[str, ...]
    start_state: int = 0            # 0: 初始关闭 | 1: 初始开启

    def segment_3d(self, extra_margin: float = 0.0) -> Tuple[np.ndarray, np.ndarray]:
        """返回门横跨道路的两端 3D 坐标；对异常 0 宽门采用 6.0 保底宽，extra_margin 用于防漏切。"""
        eff_width = self.width if self.width >= 2.0 else 6.0
        half = eff_width * 0.5 + float(extra_margin)
        rad = math.radians(self.yaw_deg)
        # Unity 门对象本地 X 轴为两根立柱连线方向，绕 Y 轴旋转 yaw_deg 得世界向量 (cos, 0, -sin)
        dx = math.cos(rad) * half
        dz = -math.sin(rad) * half
        center = np.array(self.pos, dtype=np.float64)
        delta = np.array([dx, 0.0, dz], dtype=np.float64)
        return center - delta, center + delta


@dataclass(frozen=True)
class TriggerObj:
    """地面踩踏机关（LevelTrigger）。"""

    id: str
    game_object: str
    position_id: str
    pos: Vec3
    switch_type: int
    repeatable: bool


@dataclass(frozen=True)
class PortalObj:
    """单个传送门/电梯节点（Portal）。"""

    id: str
    game_object: str
    position_id: str
    pos: Vec3
    portal_type: int


@dataclass(frozen=True)
class PortalPair:
    """成对传送门拓扑连接（PortalSet）。

    portal_type 遵循游戏原生定义：
    - 0：双向传送门（Enter ⇄ Exit）；
    - 1：单向翻转电梯（初始 Enter -> Exit，每次乘坐后方向翻转，原入口闭合）；
    - 2：固定单向传送门（永久仅 Enter -> Exit）。
    """

    id: str
    game_object: str
    enter_id: str
    exit_id: str
    enter_pos: Vec3
    exit_pos: Vec3
    directed: bool = False
    bind_trigger_ids: Tuple[str, ...] = ()
    portal_type: int = 0

    def flipped(self) -> 'PortalPair':
        """返回入口与出口互换后的配对副本，供 portal_type=1 电梯在乘坐翻转后构建有效导航边。"""
        return PortalPair(
            id=self.id,
            game_object=self.game_object,
            enter_id=self.exit_id,
            exit_id=self.enter_id,
            enter_pos=self.exit_pos,
            exit_pos=self.enter_pos,
            directed=self.directed,
            bind_trigger_ids=self.bind_trigger_ids,
            portal_type=self.portal_type,
        )


@dataclass(frozen=True)
class RouteStep:
    """静态推算路线中的单个主线关卡或解封机关步骤。"""

    order: int
    zone: int
    kind: str                               # 'stage' | 'trigger'
    id: str
    label: str
    pos: Vec3
    stage_id: Optional[int] = None
    category: str = ''
    unlocks_doors: Tuple[str, ...] = ()
    after_stage_id: Optional[int] = None
    blocks_main: bool = False
    via_portal: bool = False
    wave: int = 0
    spawn_after_stage_ids: Tuple[int, ...] = ()


@dataclass(frozen=True)
class ChapterRoute:
    """单章单难度的静态推图路线与分区骨架（来自 data/resources/campaign/routes.json）。"""

    zone_count: int
    stage_order: Dict[int, int]
    trigger_order: Dict[str, int]
    stage_zone: Dict[int, int]
    trigger_zone: Dict[str, int]
    trigger_unlocks: Dict[str, Tuple[str, ...]]
    steps: Tuple[RouteStep, ...]

    def trigger_steps(self) -> Tuple[RouteStep, ...]:
        """按推算顺序返回全部解封机关步骤。"""
        return tuple(s for s in self.steps if s.kind == 'trigger')


@dataclass(frozen=True)
class ItemObj:
    """野外遗物/BGM/剧情收集品（ItemSpawner）。"""

    id: str
    game_object: str
    position_id: str
    pos: Vec3
    item_type: str


@dataclass
class ChapterWorld:
    """单章单难度的完整 3D 静态世界，进程内只读缓存。"""

    chapter: int
    difficulty: str
    key: str
    field_id: str
    camera: CameraSpec
    minimap: MinimapCameraSpec
    triangles: np.ndarray               # shape (N, 3, 3), float32,只读
    navi_min: Vec3
    navi_max: Vec3
    median_y: float
    squad_spawners: Tuple[Vec3, ...]
    stages: Tuple[StageNode, ...]
    doors: Tuple[DoorObj, ...]
    triggers: Tuple[TriggerObj, ...]
    portals: Tuple[PortalObj, ...]
    portal_sets: Tuple[PortalPair, ...]
    items: Tuple[ItemObj, ...]
    digest: str
    route: Optional[ChapterRoute] = None

    stage_by_id: Dict[int, StageNode] = field(init=False, repr=False)
    door_by_id: Dict[str, DoorObj] = field(init=False, repr=False)
    trigger_by_id: Dict[str, TriggerObj] = field(init=False, repr=False)
    portal_by_id: Dict[str, PortalObj] = field(init=False, repr=False)
    portal_set_by_id: Dict[str, PortalPair] = field(init=False, repr=False)
    item_by_id: Dict[str, ItemObj] = field(init=False, repr=False)
    doors_by_trigger: Dict[str, Tuple[str, ...]] = field(init=False, repr=False)
    portals_by_trigger: Dict[str, Tuple[str, ...]] = field(init=False, repr=False)
    spawns_by_stage: Dict[int, Tuple[int, ...]] = field(init=False, repr=False)
    _navmesh: Optional[object] = field(default=None, init=False, repr=False)

    def __post_init__(self):
        self.triangles.setflags(write=False)
        self.stage_by_id = {item.stage_id: item for item in self.stages}
        self.door_by_id = {item.id: item for item in self.doors}
        self.trigger_by_id = {item.id: item for item in self.triggers}
        self.portal_by_id = {item.id: item for item in self.portals}
        self.portal_set_by_id = {item.id: item for item in self.portal_sets}
        self.item_by_id = {item.id: item for item in self.items}
        mapping: Dict[str, List[str]] = {}
        for door in self.doors:
            for tid in door.bind_trigger_ids:
                mapping.setdefault(tid, []).append(door.id)
        self.doors_by_trigger = {tid: tuple(ids) for tid, ids in mapping.items()}
        pmapping: Dict[str, List[str]] = {}
        for ps in self.portal_sets:
            for tid in ps.bind_trigger_ids:
                pmapping.setdefault(tid, []).append(ps.id)
        self.portals_by_trigger = {tid: tuple(ids) for tid, ids in pmapping.items()}
        spawn_map: Dict[int, List[int]] = {}
        for st in self.stages:
            for parent_sid in st.spawn_after_stage_ids:
                if parent_sid in self.stage_by_id and parent_sid != st.stage_id:
                    spawn_map.setdefault(parent_sid, []).append(st.stage_id)
        self.spawns_by_stage = {pid: tuple(sorted(set(cids))) for pid, cids in spawn_map.items()}

    @property
    def navmesh(self):
        """惰性构建并缓存本章 3D NavMesh（耗时 <5 ms）。"""
        if self._navmesh is None:
            from module.campaign.world.navmesh import NavMesh

            self._navmesh = NavMesh(self.triangles)
        return self._navmesh

    def match_stage(self, world_xyz, max_dist: float = 4.5, *, combat_only: bool = False) -> Optional[Tuple[StageNode, float]]:
        """按 3D 欧氏距离查找最近的关卡节点；超出 max_dist 返回 None。"""
        p = np.asarray(world_xyz, dtype=np.float64)
        best_node, best_dist = None, float(max_dist)
        for node in self.stages:
            if combat_only and not node.is_combat:
                continue
            dist = float(np.linalg.norm(p - np.asarray(node.pos, dtype=np.float64)))
            if dist <= best_dist:
                best_node, best_dist = node, dist
        return (best_node, best_dist) if best_node is not None else None
