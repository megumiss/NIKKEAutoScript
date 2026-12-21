"""按游戏真值 StageNode 进度前沿定点选择展开小地图侦察目标。

取代旧 2D 体系盲目四向扫描与纯欧氏距离回扫：
依据已清关卡与小队当前位置对应的最大 stage_id 建立主线进度前沿，优先向前侦察更高序号的
未观测主线关卡（必要时再回扫更低序号点位），支持展开小地图连续多点连扫时动态切目标。
"""

from dataclasses import dataclass
from typing import AbstractSet, Optional, Sequence, Tuple

import numpy as np

from module.campaign.planning.state import WorldState

# 小队落在某关卡该 3D 半径内时，将该关卡序号视为当前进度锚点之一（世界单位）
FRONTIER_ANCHOR_RADIUS = 16.0


@dataclass(frozen=True)
class ScoutTarget:
    """一次展开小地图定点侦察目标。"""

    cluster_id: int
    stage_id: int
    label: str
    world_xyz: Tuple[float, float, float]
    distance: float


def _stage_rank(state: WorldState, stage_id: int) -> int:
    """优先使用静态推算路线顺序号，缺失时回退原生 stage_id。"""
    route = state.world.route
    if route is not None and stage_id in route.stage_order:
        return route.stage_order[stage_id]
    return stage_id


def _estimate_frontier_rank(state: WorldState, squad_xyz: np.ndarray) -> int:
    """估算当前推图进度前沿顺序号：取已清/已过最高顺序与小队身旁最近已激活主线关卡顺序的较大值。"""
    frontier = -1
    for sid, rec in state.stages.items():
        if rec.status in ('cleared', 'empty'):
            st = state.world.stage_by_id.get(sid)
            if st is not None and st.stage_type_name == 'main':
                r = _stage_rank(state, sid)
                if r > frontier:
                    frontier = r

    nearest_dist = FRONTIER_ANCHOR_RADIUS
    nearest_rank = -1
    for st in state.world.stages:
        if st.stage_type_name != 'main' or st.is_ex:
            continue
        # 尚未刷出的返程高序号关卡（dormant）绝不能拉高当前进度前沿
        if state.stages[st.stage_id].status == 'dormant':
            continue
        d = float(np.linalg.norm(np.asarray(st.pos, dtype=np.float64) - squad_xyz))
        if d < nearest_dist:
            nearest_dist = d
            nearest_rank = _stage_rank(state, st.stage_id)
    return max(frontier, nearest_rank)


def choose_scout_target(
    state: WorldState,
    squad_xyz: Sequence[float],
    *,
    view_xyz: Optional[Sequence[float]] = None,
    exclude_ids: AbstractSet[int] = frozenset(),
) -> Optional[ScoutTarget]:
    """选择下一个最值得展开小地图侦察的未观测关卡（沿静态路线前向主线优先，其次才回扫旧点）。

    squad_xyz 用于计算进度前沿，view_xyz（连扫时为当前展开视口中心）用于同级目标的距离排序。
    """
    candidates = [st for st in state.unobserved_combat_stages() if st.stage_id not in exclude_ids]
    if not candidates:
        return None
    sq = np.asarray(squad_xyz, dtype=np.float64)
    ref = np.asarray(view_xyz, dtype=np.float64) if view_xyz is not None else sq
    frontier_rank = _estimate_frontier_rank(state, sq)

    scored = []
    for st in candidates:
        dist = float(np.linalg.norm(np.asarray(st.pos, dtype=np.float64) - ref))
        is_main = st.stage_type_name == 'main'
        rank = _stage_rank(state, st.stage_id)
        is_forward = rank >= frontier_rank
        if is_forward and is_main:
            # Tier 0：前沿及前方的未观测主线，按静态路线顺序顺推
            key = (0, rank, dist)
        elif is_forward:
            # Tier 1：前沿及前方的支线
            key = (1, rank, dist)
        elif is_main:
            # Tier 2：落后于前沿的未观测主线，从靠近前沿处往回核验
            key = (2, -rank, dist)
        else:
            # Tier 3：落后于前沿的支线
            key = (3, dist, rank)
        scored.append((key, dist, st))

    scored.sort(key=lambda item: item[0])
    _, dist, st = scored[0]
    return ScoutTarget(
        cluster_id=st.stage_id,
        stage_id=st.stage_id,
        label=st.game_object,
        world_xyz=st.pos,
        distance=round(dist, 2),
    )
