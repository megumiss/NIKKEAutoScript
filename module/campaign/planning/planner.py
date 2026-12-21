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
# 顺路直接踩下当前视野确认未开启地面机关的最大 NavMesh 距离（世界单位）
OPPORTUNISTIC_TRIGGER_DIST = 24.0
# 按静态推算路线抢在更靠后敌人之前先踩解封机关的最大 NavMesh 距离（世界单位）
ROUTE_TRIGGER_LEAD_DIST = 30.0
# 同分区内优先就近清理极近敌人的距离门槛（世界单位）
NEARBY_ENEMY_OVERRIDE_DIST = 12.0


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

    def _estimate_squad_zone(self, squad_xyz: Sequence[float]) -> int:
        """结合静态路线中距离小队最近的已知节点，推断小队当前所处拓扑分区编号。"""
        route = self.world.route
        if route is None or not route.steps:
            return 0
        sq = np.asarray(squad_xyz, dtype=np.float64)
        best_dist = float('inf')
        best_zone = 0
        for step in route.steps:
            d = float(np.linalg.norm(np.asarray(step.pos, dtype=np.float64) - sq))
            if d < best_dist:
                best_dist = d
                best_zone = step.zone
        return best_zone

    def _plan_route_or_nearby_trigger(
        self,
        squad_xyz: Sequence[float],
        best_enemy: Optional[Tuple[int, int, int, float, StageNode, NavPath]],
        has_blocked: bool,
    ) -> Optional[PlannedAction]:
        """参考静态路线与实时观测，在路过未开机关或该机关排在下一敌人之前时主动顺路踩下。

        避免清完路尽头关卡后直接折返打门前小怪、白白绕远路，也避免中途进入高分区时回踩早期已开分区的旧机关。
        """
        route = self.world.route
        best_zone = best_enemy[0] if best_enemy is not None else 10**9
        best_order = best_enemy[2] if best_enemy is not None else 10**9
        squad_zone = self._estimate_squad_zone(squad_xyz)

        # 第一优先级：主画面已清晰检出为 off 且身旁 24 单位内可达的任意有效机关，立刻顺手踩下
        for trig in self.world.triggers:
            trec = self.state.triggers.get(trig.id)
            if trec is None or trec.status != 'off' or trec.failures >= MAX_TARGET_FAILURES:
                continue
            bound_doors = self.world.doors_by_trigger.get(trig.id, ())
            if not bound_doors or all(
                self.state.doors[did].status == 'open' for did in bound_doors if did in self.state.doors
            ):
                continue
            tpath = self._route(squad_xyz, trig.pos)
            if tpath is not None and tpath.distance <= OPPORTUNISTIC_TRIGGER_DIST:
                return PlannedAction(
                    kind='trigger',
                    target_id=trig.id,
                    label=trig.game_object,
                    target_xyz=trig.pos,
                    path=tpath,
                    reason='opportunistic_nearby_trigger',
                    blocking_door_id=bound_doors[0],
                )

        if route is not None:
            for step in route.trigger_steps():
                trig = self.world.trigger_by_id.get(step.id)
                trec = self.state.triggers.get(step.id)
                if trig is None or trec is None:
                    continue
                if trec.status == 'on' or trec.failures >= MAX_TARGET_FAILURES:
                    continue
                door_ids = [did for did in step.unlocks_doors if did in self.state.doors]
                if door_ids and all(self.state.doors[did].status == 'open' for did in door_ids):
                    continue
                # 若小队已身处更高分区且该旧分区的门未被观测为 closed，说明旧分区早已解锁，绝不倒退回踩
                any_door_closed = any(self.state.doors[did].status == 'closed' for did in door_ids)
                if step.zone < squad_zone and not any_door_closed:
                    continue

                tpath = self._route(squad_xyz, trig.pos)
                if tpath is None and any_door_closed:
                    # 小队紧贴关闭光幕门时（距离门线 < 5 单位），可能落在门缝临界三角面上导致向门前机关寻路被误切
                    sq_arr = np.asarray(squad_xyz, dtype=np.float64)
                    near_door_ids = {
                        did for did in door_ids
                        if did in self.world.door_by_id
                        and float(np.linalg.norm(np.asarray(self.world.door_by_id[did].pos, dtype=np.float64) - sq_arr)) <= 5.5
                    }
                    if near_door_ids:
                        other_closed = [d for d in self.state.blocking_doors() if d.id not in near_door_ids]
                        tpath = self.navmesh.find_path(
                            squad_xyz,
                            trig.pos,
                            closed_doors=other_closed,
                            portal_pairs=self.world.portal_sets,
                            avoid_points=self.state.alive_ex_positions(),
                            avoid_radius=EX_AVOID_RADIUS,
                        )
                if tpath is None:
                    continue

                # 条件 2a：下一敌人位于该机关解封后的更高分区，且该机关绑定的门已明确观测为 closed -> 必须先踩机关
                if any_door_closed and step.blocks_main and best_enemy is not None and best_zone > step.zone:
                    return PlannedAction(
                        kind='trigger',
                        target_id=trig.id,
                        label=trig.game_object,
                        target_xyz=trig.pos,
                        path=tpath,
                        reason='route_unlock_blocked_zone',
                        blocking_door_id=door_ids[0] if door_ids else None,
                    )

                # 条件 2b：当前分区的静态路线解封机关排在下一敌人之前、守门关已非 alive 且距离不远
                after_ok = (
                    step.after_stage_id is None
                    or self.state.stages.get(step.after_stage_id) is None
                    or self.state.stages[step.after_stage_id].status != 'alive'
                )
                if (
                    step.blocks_main
                    and step.zone == squad_zone
                    and after_ok
                    and best_enemy is not None
                    and step.order < best_order
                    and tpath.distance <= ROUTE_TRIGGER_LEAD_DIST
                ):
                    return PlannedAction(
                        kind='trigger',
                        target_id=trig.id,
                        label=trig.game_object,
                        target_xyz=trig.pos,
                        path=tpath,
                        reason='route_scheduled_trigger',
                        blocking_door_id=door_ids[0] if door_ids else None,
                    )

                # 条件 3：无可达敌人但存在受阻敌人时，踩下当前分区对应主线解封机关
                if best_enemy is None and has_blocked and step.blocks_main and (step.zone == squad_zone or any_door_closed):
                    return PlannedAction(
                        kind='trigger',
                        target_id=trig.id,
                        label=trig.game_object,
                        target_xyz=trig.pos,
                        path=tpath,
                        reason='route_unlock_blocked_zone',
                        blocking_door_id=door_ids[0] if door_ids else None,
                    )
        return None

    def _plan_story(self, squad_xyz: Sequence[float]) -> PlannedAction:
        alive = self.state.alive_combat_stages()
        boss_ok = self.state.boss_ready()
        candidates = [
            st for st in alive
            if st.category_name in ('normal', 'scenario') or (st.is_boss and boss_ok)
        ]

        route = self.world.route
        # 1. 结合静态路线分区与顺序评估全部可达存活敌人
        reachable: List[Tuple[int, int, int, float, StageNode, NavPath]] = []
        blocked: List[StageNode] = []
        for st in candidates:
            path = self._route(squad_xyz, st.pos)
            if path is not None:
                zone = route.stage_zone.get(st.stage_id, 0) if route is not None else 0
                order = route.stage_order.get(st.stage_id, 10**6 + st.stage_id) if route is not None else st.stage_id
                prio = 0 if st.stage_type_name == 'main' else 1
                if st.is_boss:
                    prio += 2
                reachable.append((zone, prio, order, path.distance, st, path))
            else:
                blocked.append(st)

        best_enemy = None
        if reachable:
            def _enemy_sort_key(item):
                zone, prio, order, dist, _, _ = item
                near_bucket = 0 if dist <= NEARBY_ENEMY_OVERRIDE_DIST else 1
                return (zone, prio, near_bucket, dist if near_bucket == 0 else order, dist)

            reachable.sort(key=_enemy_sort_key)
            best_enemy = reachable[0]

        # 2. 先检查身旁未开机关或按静态路线排在下一敌人之前的解封机关（例如清完 50-21 后紧接踩 Switch_B）
        trig_action = self._plan_route_or_nearby_trigger(squad_xyz, best_enemy, bool(blocked))
        if trig_action is not None:
            return trig_action

        if best_enemy is not None:
            _, _, _, _, st, path = best_enemy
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

        # 3. 有存活敌人被已知关门阻断 -> 按门-机关绑定直奔对应机关
        for st in blocked:
            unlock = self._plan_unlock_for_blocked(squad_xyz, st.pos, 'enemy')
            if unlock is not None:
                return unlock

        # 4. 当前无已知可达活敌 -> 沿静态路线定点侦察未观测关卡集群，或向目标方向推进
        scout = choose_scout_target(self.state, squad_xyz)
        recheck_triggered = False
        if scout is None:
            reopened = self.state.reopen_pending_for_recheck()
            if reopened:
                recheck_triggered = True
                scout = choose_scout_target(self.state, squad_xyz)
        if scout is not None:
            if scout.cluster_id not in self.state.scouted_clusters:
                return PlannedAction(
                    kind='scout',
                    target_id=f'scout_{scout.stage_id}',
                    label=scout.label,
                    target_xyz=scout.world_xyz,
                    path=None,
                    reason='scout_recheck_spawned_stage' if recheck_triggered else 'scout_unobserved_stage',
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
