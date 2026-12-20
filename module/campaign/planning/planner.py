"""基于游戏真值拓扑的确定性 3D 目标规划器。

规划优先级（自动主线）：
1. 当前已确认存活且 NavMesh 可达的普通敌人（优先主线且路径最短）；
2. 若无存活普通敌，处理已确认存活且可达的 Boss；
3. 若存在存活战斗目标被已知关闭光幕门阻断 -> 读取 Door.bind_trigger_ids 精准定位对应机关，
   优先规划去踩该机关（零盲扫找机关）；
4. 若当前视野内已无存活战斗目标，但本章仍有未观测战斗关卡 -> 规划定点展开侦察，
   必要时沿 NavMesh 推进至未观测区附近。

收集品模式（collectible）：
优先规划可达且未收集的 ItemSpawner；遇门阻断同样自动先去踩绑定机关。
"""

from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

import numpy as np

from module.campaign.planning.scout import choose_scout_target
from module.campaign.planning.state import MAX_TARGET_FAILURES, WorldState
from module.campaign.world.navmesh import NavPath
from module.campaign.world.schema import DoorObj, StageNode

# 避让 EX 关的 3D 安全半径（世界单位）
EX_AVOID_RADIUS = 5.5


@dataclass(frozen=True)
class PlannedAction:
    """规划器输出的下一可执行 3D 动作目标。"""

    kind: str                       # 'enemy' | 'trigger' | 'collectible' | 'scout' | 'advance' | 'done' | 'none'
    target_id: str
    label: str
    target_xyz: Optional[Tuple[float, float, float]]
    path: Optional[NavPath]
    reason: str
    enemy_kind: Optional[str] = None
    blocking_door_id: Optional[str] = None
    stage_id: Optional[int] = None


class GoalPlanner:
    """结合 3D NavMesh 与游戏实体真值拓扑的确定性规划器。"""

    def __init__(self, state: WorldState, purpose: str = 'story'):
        self.state = state
        self.world = state.world
        self.navmesh = self.world.navmesh
        self.purpose = purpose  # 'story' | 'collectible'

    def _route(self, squad_xyz: Sequence[float], target_xyz: Sequence[float], *, avoid_ex: bool = True) -> Optional[NavPath]:
        closed_doors = self.state.blocking_doors()
        avoid_pts = self.state.alive_ex_positions() if avoid_ex else ()
        return self.navmesh.find_path(
            squad_xyz,
            target_xyz,
            closed_doors=closed_doors,
            portal_pairs=self.world.portal_sets,
            avoid_points=avoid_pts,
            avoid_radius=EX_AVOID_RADIUS if avoid_ex else 0.0,
        )

    def _plan_unlock_for_blocked(self, squad_xyz: Sequence[float], goal_xyz: Sequence[float], reason_prefix: str) -> Optional[PlannedAction]:
        """目标被关门阻断时，反查具体阻断门并精准规划去踩其绑定的未开启机关。"""
        closed_doors = self.state.blocking_doors()
        if not closed_doors:
            return None
        culprits: List[DoorObj] = self.navmesh.find_blocking_doors(
            squad_xyz, goal_xyz, closed_doors, portal_pairs=self.world.portal_sets
        )
        for door in culprits:
            for tid in door.bind_trigger_ids:
                trig = self.world.trigger_by_id.get(tid)
                trec = self.state.triggers.get(tid)
                if trig is None or trec is None:
                    continue
                if trec.status == 'on' or trec.failures >= MAX_TARGET_FAILURES:
                    continue
                path = self._route(squad_xyz, trig.pos)
                if path is not None:
                    return PlannedAction(
                        kind='trigger',
                        target_id=trig.id,
                        label=trig.game_object,
                        target_xyz=trig.pos,
                        path=path,
                        reason=f'{reason_prefix}_unlock_{door.game_object}',
                        blocking_door_id=door.id,
                    )
        return None

    def plan(self, squad_xyz: Sequence[float]) -> PlannedAction:
        """根据当前小队 3D 位置与跨帧状态计算最优下一步动作。"""
        if self.purpose == 'collectible':
            return self._plan_collectible(squad_xyz)
        return self._plan_story(squad_xyz)

    def _plan_story(self, squad_xyz: Sequence[float]) -> PlannedAction:
        alive = self.state.alive_combat_stages()
        boss_ok = self.state.boss_ready()
        candidates = [
            st for st in alive
            if st.category_name in ('normal', 'scenario') or (st.is_boss and boss_ok)
        ]

        # 1. 在所有可战活敌中，优先主线且 路径最短的可达目标
        reachable: List[Tuple[int, float, StageNode, NavPath]] = []
        blocked: List[StageNode] = []
        for st in candidates:
            path = self._route(squad_xyz, st.pos)
            if path is not None:
                prio = 0 if st.stage_type_name == 'main' else 1
                if st.is_boss:
                    prio += 2
                reachable.append((prio, path.distance, st, path))
            else:
                blocked.append(st)

        if reachable:
            reachable.sort(key=lambda item: (item[0], item[1]))
            _, _, st, path = reachable[0]
            return PlannedAction(
                kind='enemy',
                target_id=str(st.stage_id),
                label=st.game_object,
                target_xyz=st.pos,
                path=path,
                reason='reachable_boss' if st.is_boss else 'reachable_main_enemy',
                enemy_kind=st.category_name,
                stage_id=st.stage_id,
            )

        # 2. 有存活敌人被已知关门阻断 -> 按门-机关绑定直奔对应机关
        for st in blocked:
            unlock = self._plan_unlock_for_blocked(squad_xyz, st.pos, 'enemy')
            if unlock is not None:
                return unlock

        # 3. 当前无已知可达活敌 -> 定点侦察未观测关卡集群，或向最近未观测主线关卡推进
        scout = choose_scout_target(self.state, squad_xyz)
        if scout is not None:
            # 距未观测目标很远且路网可达时先推进接近，近处或已定位集群先展开小地图定点侦察
            if scout.cluster_id not in self.state.scouted_clusters:
                return PlannedAction(
                    kind='scout',
                    target_id=f'scout_{scout.stage_id}',
                    label=scout.label,
                    target_xyz=scout.world_xyz,
                    path=None,
                    reason='scout_unobserved_stage',
                    stage_id=scout.stage_id,
                )
            path = self._route(squad_xyz, scout.world_xyz)
            if path is not None:
                return PlannedAction(
                    kind='advance',
                    target_id=f'advance_{scout.stage_id}',
                    label=scout.label,
                    target_xyz=scout.world_xyz,
                    path=path,
                    reason='advance_toward_unobserved_stage',
                    stage_id=scout.stage_id,
                )
            unlock = self._plan_unlock_for_blocked(squad_xyz, scout.world_xyz, 'advance')
            if unlock is not None:
                return unlock

        return PlannedAction(
            kind='done',
            target_id='chapter_complete',
            label='本章无剩余可处理目标',
            target_xyz=None,
            path=None,
            reason='no_remaining_targets',
        )

    def _plan_collectible(self, squad_xyz: Sequence[float]) -> PlannedAction:
        pending = [
            it for it in self.world.items
            if self.state.items[it.id].status == 'unknown'
            and self.state.items[it.id].failures < MAX_TARGET_FAILURES
        ]
        if not pending:
            return PlannedAction(
                kind='done',
                target_id='collectibles_done',
                label='本章收集品已全部处理',
                target_xyz=None,
                path=None,
                reason='all_collectibles_processed',
            )

        reachable = []
        blocked = []
        for it in pending:
            path = self._route(squad_xyz, it.pos)
            if path is not None:
                reachable.append((path.distance, it, path))
            else:
                blocked.append(it)

        if reachable:
            reachable.sort(key=lambda item: item[0])
            _, it, path = reachable[0]
            return PlannedAction(
                kind='collectible',
                target_id=it.id,
                label=it.game_object,
                target_xyz=it.pos,
                path=path,
                reason='nearest_collectible',
            )

        for it in blocked:
            unlock = self._plan_unlock_for_blocked(squad_xyz, it.pos, 'collectible')
            if unlock is not None:
                return unlock

        return PlannedAction(
            kind='none',
            target_id='collectibles_blocked',
            label='剩余收集品均不可达',
            target_xyz=None,
            path=None,
            reason='collectibles_unreachable',
        )
