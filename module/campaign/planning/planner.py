"""基于游戏真值拓扑与静态路线的确定性 3D 目标规划器。

规划优先级（自动主线）：
1. 评估当前在已开放门与已通电电梯下全部可达的存活普通敌人与 Boss；
2. 结合静态路线检查是否应先踩解封机关（下一敌人位于未解锁更高分区、或本区路线排在下一敌人之前）；
3. 若有可达存活普通敌/主线剧情点，按分区 -> 极近优先 -> 路线顺序执行；无普通敌时放行 Boss；
4. 若存在存活目标被关闭光幕门或未通电机关电梯阻断 -> 统一反查 bind_trigger_ids 直奔对应机关
   （不受近距门槛限制，直接交互不依赖 YOLO 设施状态识别）；
5. 若当前无已知可达活敌，按静态路线前向展开小地图连扫，或沿路推进（被门/电梯挡住时先踩机关）。

收集品模式（collectible）：
优先规划可达且未收集的 ItemSpawner；遇门或未通电电梯阻断同样自动先踩绑定机关。

推图模式（story）在自动 EX 开启时把 EX 并入既有观测、侦察与战斗规划，Boss 放行条件保持原逻辑。
补漏模式（cleanup）处理普通小怪及可选 EX，Boss 视为已完成。
"""

from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

import numpy as np

from module.campaign.planning.scout import choose_scout_target, estimate_frontier_rank
from module.campaign.planning.state import COLLECTIBLE_BLOCKED_REASON, MAX_TARGET_FAILURES, WorldState
from module.campaign.world.navmesh import NavPath, NavSegment
from module.campaign.world.schema import StageNode
from module.logger import logger

# 避让 EX 关的 3D 安全半径（世界单位）
EX_AVOID_RADIUS = 5.5
# 避让收集品旁同层电梯的 3D 安全半径与层高容差（世界单位）
COLLECTIBLE_PORTAL_AVOID_RADIUS = 4.0
COLLECTIBLE_PORTAL_VERTICAL_TOL = 3.5
# 同分区内优先就近清理极近敌人的距离门槛（世界单位）
NEARBY_ENEMY_OVERRIDE_DIST = 12.0


@dataclass(frozen=True)
class PlannedAction:
    """规划器输出的下一可执行 3D 动作目标。

    当本次动作属于绕行解封（如先踩地面机关再前往受阻关卡/收集品）时，destination_* 字段记录
    解封后的最终路程目的地，供 WebUI 区分绘制本段执行路线与后续目的地路线。
    """

    kind: str                       # 'enemy' | 'trigger' | 'collectible' | 'scout' | 'advance' | 'done' | 'none'
    target_id: str
    label: str
    target_xyz: Optional[Tuple[float, float, float]]
    path: Optional[NavPath]
    reason: str
    enemy_kind: Optional[str] = None
    blocking_door_id: Optional[str] = None
    stage_id: Optional[int] = None
    destination_kind: Optional[str] = None
    destination_id: Optional[str] = None
    destination_label: Optional[str] = None
    destination_xyz: Optional[Tuple[float, float, float]] = None
    destination_enemy_kind: Optional[str] = None
    raw_target_xyz: Optional[Tuple[float, float, float]] = None
    near_ex_label: Optional[str] = None


def collectible_nearby_portal_positions(
    world,
    target_xyz: Sequence[float],
    *,
    radius: float = 7.5,
) -> Tuple[Tuple[float, float, float], ...]:
    """返回收集品同层指定水平半径内的电梯坐标，供路径规划与贴近点击共同避让。

    高差超过 3.5u 的电梯不参与，避免把其他楼层的入口误判为当前目标的障碍。
    """
    target = np.asarray(target_xyz, dtype=np.float64)
    positions = []
    for portal in world.portals:
        pos = np.asarray(portal.pos, dtype=np.float64)
        if abs(float(target[1] - pos[1])) > COLLECTIBLE_PORTAL_VERTICAL_TOL:
            continue
        if float(np.hypot(target[0] - pos[0], target[2] - pos[2])) <= radius:
            positions.append(portal.pos)
    return tuple(positions)


class GoalPlanner:
    """结合 3D NavMesh 与游戏实体真值拓扑的确定性规划器。"""

    def __init__(self, state: WorldState, purpose: str = 'story'):
        self.state = state
        self.world = state.world
        self.navmesh = self.world.navmesh
        self.purpose = purpose  # 'story' | 'collectible'

    def _route(
        self,
        squad_xyz: Sequence[float],
        target_xyz: Sequence[float],
        *,
        avoid_ex: bool = True,
        simplify: bool = True,
    ) -> Optional[NavPath]:
        closed_doors = self.state.blocking_doors()
        active_portals = self.state.active_portal_sets()
        avoid_pts = self.state.alive_ex_positions() if avoid_ex else ()
        avoid_rad = self.state.ex_avoid_radius(EX_AVOID_RADIUS) if avoid_ex else 0.0
        return self.navmesh.find_path(
            squad_xyz,
            target_xyz,
            closed_doors=closed_doors,
            portal_pairs=active_portals,
            avoid_points=avoid_pts,
            avoid_radius=avoid_rad,
            simplify=simplify,
        )

    def _simplify_route(self, path: NavPath, *, avoid_ex: bool = True) -> NavPath:
        """对初筛未拉直的 NavPath 执行原地视线拉直，避免重复运行 A*。"""
        closed_doors = self.state.blocking_doors()
        avoid_pts = self.state.alive_ex_positions() if avoid_ex else ()
        avoid_rad = self.state.ex_avoid_radius(EX_AVOID_RADIUS) if avoid_ex else 0.0
        return self.navmesh.simplify_path(
            path,
            closed_doors=closed_doors,
            avoid_points=avoid_pts,
            avoid_radius=avoid_rad,
        )

    def _route_to_trigger(
        self,
        squad_xyz: Sequence[float],
        trig_pos: Sequence[float],
        related_door_ids: Sequence[str] = (),
        *,
        simplify: bool = True,
    ) -> Optional[NavPath]:
        """计算到指定地面机关的路径，并保护小队紧贴门缝临界三角面时的寻路可达性。"""
        path = self._route(squad_xyz, trig_pos, simplify=simplify)
        if path is not None or not related_door_ids:
            return path
        sq_arr = np.asarray(squad_xyz, dtype=np.float64)
        near_door_ids = {
            did for did in related_door_ids
            if did in self.world.door_by_id
            and float(np.linalg.norm(np.asarray(self.world.door_by_id[did].pos, dtype=np.float64) - sq_arr)) <= 5.5
        }
        if not near_door_ids:
            return None
        other_closed = [d for d in self.state.blocking_doors() if d.id not in near_door_ids]
        return self.navmesh.find_path(
            squad_xyz,
            trig_pos,
            closed_doors=other_closed,
            portal_pairs=self.state.active_portal_sets(),
            avoid_points=self.state.alive_ex_positions(),
            avoid_radius=self.state.ex_avoid_radius(EX_AVOID_RADIUS),
            simplify=simplify,
        )

    def _post_path_portals(self, path: NavPath, active_portals: Sequence) -> List:
        """模拟沿 `path` 移动并翻转沿途 `portal_type == 1` 单向电梯后的活跃电梯列表。"""
        flip_counts = {}
        for seg in path.segments:
            if seg.kind == 'portal' and seg.portal_id:
                ps = self.world.portal_set_by_id.get(seg.portal_id)
                if ps is not None and ps.portal_type == 1:
                    flip_counts[seg.portal_id] = flip_counts.get(seg.portal_id, 0) + 1
        if not flip_counts:
            return list(active_portals)
        return [
            ps.flipped() if (flip_counts.get(ps.id, 0) % 2 == 1) else ps
            for ps in active_portals
        ]

    @staticmethod
    def _concat_portal_paths(leg1: NavPath, portal_pair, leg2: NavPath) -> NavPath:
        """拼接「步行至电梯入口 -> 乘单向翻转电梯 -> 步行至目标」三段式 NavPath。"""
        portal_seg = NavSegment(
            kind='portal',
            points=(portal_pair.enter_pos, portal_pair.exit_pos),
            portal_id=portal_pair.id,
            enter_pos=portal_pair.enter_pos,
            exit_pos=portal_pair.exit_pos,
        )
        segments = tuple(leg1.segments) + (portal_seg,) + tuple(leg2.segments)
        all_pts: List[Tuple[float, float, float]] = []
        for seg in segments:
            for pt in seg.points:
                if not all_pts or all_pts[-1] != pt:
                    all_pts.append(pt)
        return NavPath(
            points=tuple(all_pts),
            segments=segments,
            distance=round(float(leg1.distance) + float(leg2.distance), 2),
            uses_portal=True,
        )

    def _resolve_repeatable_trigger_path(
        self,
        squad_xyz: Sequence[float],
        trig,
        goal_xyz: Sequence[float],
        default_path: NavPath,
        closed_doors: Sequence,
        active_portals: Sequence,
    ) -> Optional[NavPath]:
        """校验互斥可重复机关的踩踏收益，避免反复开关死循环；必要时绕乘单向翻转电梯再踩机关。

        例如第 16 章中 `LevelTrigger_D` 同时切换 `Door_D_1` 与 `Door_D_2`：若从当前路径直奔
        `LevelTrigger_D` 会在踩下后关闭 `Door_D_1` 将小队困在未翻转电梯一侧，则自动规划先乘
        单向翻转电梯反转朝向再踩机关的路线，或拒绝无进展的来回踩踏。
        """
        rep_doors = [
            self.world.door_by_id[did]
            for did in self.world.doors_by_trigger.get(trig.id, ())
            if did in self.world.door_by_id and self.world.door_by_id[did].repeatable
        ]
        if not rep_doors:
            return default_path

        doors_to_close = [d for d in rep_doors if self.state.doors[d.id].status == 'open']
        if not doors_to_close:
            return default_path

        doors_to_open_ids = {d.id for d in rep_doors if self.state.doors[d.id].status != 'open'}
        post_closed = [d for d in closed_doors if d.id not in doors_to_open_ids] + doors_to_close

        # 1. 按当前路径踩下机关后若目标立即可达，直接沿用原路径
        post_portals = self._post_path_portals(default_path, active_portals)
        if self.navmesh.can_reach(trig.pos, goal_xyz, closed_doors=post_closed, portal_pairs=post_portals):
            return default_path

        # 2. 若顺路先乘某部 portal_type=1 单向翻转电梯即可让踩完机关后直达目标，构造经电梯绕行路径
        avoid_pts = self.state.alive_ex_positions()
        avoid_rad = self.state.ex_avoid_radius(EX_AVOID_RADIUS)
        for ps in active_portals:
            if ps.portal_type != 1:
                continue
            flipped_portals = [p.flipped() if p.id == ps.id else p for p in active_portals]
            if not self.navmesh.can_reach(trig.pos, goal_xyz, closed_doors=post_closed, portal_pairs=flipped_portals):
                continue
            leg1 = self._route(squad_xyz, ps.enter_pos, simplify=True)
            if leg1 is None or any(seg.kind == 'portal' and seg.portal_id == ps.id for seg in leg1.segments):
                continue
            leg2 = self.navmesh.find_path(
                ps.exit_pos,
                trig.pos,
                closed_doors=closed_doors,
                portal_pairs=flipped_portals,
                avoid_points=avoid_pts,
                avoid_radius=avoid_rad,
                simplify=True,
            )
            if leg2 is not None and not any(seg.kind == 'portal' and seg.portal_id == ps.id for seg in leg2.segments):
                return self._concat_portal_paths(leg1, ps, leg2)

        # 3. 若当前无法触达该翻转电梯入口、但先踩一次机关能打开通往入口的通道（为下步绕乘电梯铺路），允许本次踩踏
        for ps in active_portals:
            if ps.portal_type != 1:
                continue
            flipped_portals = [p.flipped() if p.id == ps.id else p for p in active_portals]
            if not self.navmesh.can_reach(trig.pos, goal_xyz, closed_doors=closed_doors, portal_pairs=flipped_portals):
                continue
            if (
                not self.navmesh.can_reach(squad_xyz, ps.enter_pos, closed_doors=closed_doors, portal_pairs=active_portals)
                and self.navmesh.can_reach(trig.pos, ps.enter_pos, closed_doors=post_closed, portal_pairs=active_portals)
            ):
                return default_path

        return None

    def _plan_unlock_for_blocked(
        self,
        squad_xyz: Sequence[float],
        goal_xyz: Sequence[float],
        tried_triggers: Optional[set] = None,
        *,
        dest_kind: Optional[str] = None,
        dest_id: Optional[str] = None,
        dest_label: Optional[str] = None,
        dest_enemy_kind: Optional[str] = None,
        _depth: int = 0,
        _visiting_triggers: Optional[set] = None,
    ) -> Optional[PlannedAction]:
        """目标被关闭光幕门或未通电电梯阻断时，统一反查其绑定机关并规划去踩（支持多层串联机关递归解锁）。

        优先解锁非重复（永久性）光幕门/电梯，再考虑翻转互斥可重复门；递归反查前置机关时将
        已在当前依赖栈中的机关所绑定的门固定为不可移除障碍，避免绕不开「自锁近路门」环路。
        """
        closed_doors = self.state.blocking_doors()
        active_portals = self.state.active_portal_sets()
        visiting = _visiting_triggers if _visiting_triggers is not None else set()
        fixed_closed = [
            d for d in closed_doors
            if visiting and d.bind_trigger_ids and all(tid in visiting for tid in d.bind_trigger_ids)
        ]
        active_portal_ids = {ps.id for ps in active_portals}
        usable_all_portals = [
            ps for ps in self.state.all_effective_portal_sets()
            if ps.id in active_portal_ids
            or not (visiting and ps.bind_trigger_ids and all(tid in visiting for tid in ps.bind_trigger_ids))
        ]
        culprit_doors, culprit_portals = self.navmesh.find_blocking_facilities(
            squad_xyz,
            goal_xyz,
            closed_doors,
            all_portal_sets=usable_all_portals,
            active_portal_sets=active_portals,
            fixed_closed_doors=fixed_closed,
        )

        # 统一组织待解锁设施候选：(is_repeatable, facility_id, bind_trigger_ids, allow_repeat)
        # 永久性设施优先于互斥可重复门，避免先翻转互斥门又因永久门未开反复折返
        facilities = [
            (bool(door.repeatable), door.id, door.bind_trigger_ids, door.repeatable)
            for door in culprit_doors
        ] + [
            (False, ps.id, ps.bind_trigger_ids, False)
            for ps in culprit_portals
        ]
        facilities.sort(key=lambda item: item[0])

        dest_xyz = tuple(float(v) for v in goal_xyz) if dest_label is not None else None
        blocked_triggers: List[Tuple[str, object]] = []

        # 第一轮：优先直接走向当前可达的绑定机关（永久门机关优先于可重复门机关）
        for _, fac_id, bind_tids, allow_repeat in facilities:
            for tid in bind_tids:
                if tid in visiting:
                    continue
                if tried_triggers is not None and tid in tried_triggers:
                    continue
                trig = self.world.trigger_by_id.get(tid)
                trec = self.state.triggers.get(tid)
                if trig is None or trec is None:
                    continue
                if trec.failures >= MAX_TARGET_FAILURES:
                    continue
                if trec.status == 'on' and not allow_repeat:
                    continue
                rel_doors = (fac_id,) if fac_id in self.world.door_by_id else ()
                path = self._route_to_trigger(squad_xyz, trig.pos, related_door_ids=rel_doors)
                if path is not None:
                    if allow_repeat:
                        path = self._resolve_repeatable_trigger_path(
                            squad_xyz, trig, goal_xyz, path, closed_doors, active_portals
                        )
                        if path is None:
                            continue
                    return PlannedAction(
                        kind='trigger',
                        target_id=trig.id,
                        label=trig.game_object,
                        target_xyz=trig.pos,
                        path=path,
                        reason='unlock_blocked_facility',
                        blocking_door_id=fac_id,
                        destination_kind=dest_kind,
                        destination_id=dest_id,
                        destination_label=dest_label,
                        destination_xyz=dest_xyz,
                        destination_enemy_kind=dest_enemy_kind,
                    )
                blocked_triggers.append((tid, trig))

        # 第二轮：直接机关自身被前置门/电梯挡住时，沿依赖链递归查找当前可达的前置机关
        if _depth < 8:
            for tid, trig in blocked_triggers:
                nested = self._plan_unlock_for_blocked(
                    squad_xyz,
                    trig.pos,
                    tried_triggers=tried_triggers,
                    dest_kind=dest_kind,
                    dest_id=dest_id,
                    dest_label=dest_label,
                    dest_enemy_kind=dest_enemy_kind,
                    _depth=_depth + 1,
                    _visiting_triggers=visiting | {tid},
                )
                if nested is not None:
                    return nested
                if tried_triggers is not None and not visiting:
                    tried_triggers.add(tid)
        elif tried_triggers is not None and not visiting:
            for tid, _ in blocked_triggers:
                tried_triggers.add(tid)
        return None

    def _resolve_routing_squad(self, squad_xyz: Sequence[float]) -> Optional[Tuple[float, float, float]]:
        """解析仅用于 NavMesh 寻路的小队起点，不改写原始观测坐标或状态记录。

        当原始观测因狭长三角面质心偏远或微小定位偏移导致 `locate_triangle < 0` 时，
        在 4.5u 容差内投影到最近可行走三角面；超出容差返回 None 交上层触发重定位。
        """
        if self.navmesh.locate_triangle(squad_xyz) >= 0:
            return (float(squad_xyz[0]), float(squad_xyz[1]), float(squad_xyz[2]))
        projected = self.navmesh.project_to_walkable(squad_xyz, max_dist=4.5)
        if projected is not None:
            dist = float(np.linalg.norm(np.asarray(projected, dtype=np.float64) - np.asarray(squad_xyz, dtype=np.float64)))
            logger.info(
                f'小队起点略偏离导航网格（偏移 {dist:.2f}u），'
                f'寻路临时投影至 {np.round(projected, 2).tolist()}。'
            )
        return projected

    def plan(self, squad_xyz: Sequence[float]) -> PlannedAction:
        """根据当前小队 3D 位置与跨帧状态计算最优下一步动作。"""
        routing_squad = self._resolve_routing_squad(squad_xyz)
        if routing_squad is None:
            return PlannedAction(
                kind='none',
                target_id='squad_off_mesh',
                label='小队起点严重偏离导航网格，需重新定位',
                target_xyz=None,
                path=None,
                reason='squad_off_mesh',
            )
        if self.purpose == 'collectible':
            return self._plan_collectible(routing_squad)
        return self._plan_story(routing_squad)

    def _plan_route_trigger(
        self,
        squad_xyz: Sequence[float],
        best_enemy: Optional[Tuple[int, int, int, float, StageNode, NavPath]],
        has_blocked: bool,
    ) -> Optional[PlannedAction]:
        """依据静态路线与当前设施拓扑态，在必要或顺路时主动规划踩踏未解锁机关（同时覆盖光幕门与机关电梯）。"""
        route = self.world.route
        if route is None:
            return None

        best_zone = best_enemy[0] if best_enemy is not None else 10**9
        best_order = best_enemy[2] if best_enemy is not None else 10**9
        squad_zone = self.state.squad_zone(squad_xyz)
        frontier_rank = estimate_frontier_rank(self.state, np.asarray(squad_xyz, dtype=np.float64))

        for step in route.trigger_steps():
            trig = self.world.trigger_by_id.get(step.id)
            trec = self.state.triggers.get(step.id)
            if trig is None or trec is None:
                continue

            # 统一收集该机关本步解锁的门与机关电梯，判断其中是否仍有未解锁设施
            door_ids = [uid for uid in step.unlocks_doors if uid in self.state.doors]
            portal_ids = [uid for uid in step.unlocks_doors if uid in self.state.portal_sets]
            if not door_ids and not portal_ids:
                door_ids = list(self.world.doors_by_trigger.get(trig.id, ()))
                portal_ids = list(self.world.portals_by_trigger.get(trig.id, ()))

            has_repeatable = any(
                self.world.door_by_id[did].repeatable
                for did in door_ids
                if did in self.world.door_by_id
            )
            if (trec.status == 'on' and not has_repeatable) or trec.failures >= MAX_TARGET_FAILURES:
                continue

            any_locked = (
                any(self.state.doors[did].status == 'closed' for did in door_ids)
                or any(self.state.portal_sets[pid].status == 'locked' for pid in portal_ids)
            )
            if not any_locked:
                continue

            # 小队已身处更高分区时，绝不倒退回踩旧分区的机关；互斥可重复机关亦绝不回踩已推进过的历史分区
            # 与 squad_zone / highest_squad_zone 比较时统一使用同源 NavMesh 分区号，避免和静态路线 zone 错位
            trig_nav_zone = self.state.trigger_zone(trig.id)
            if trig_nav_zone < squad_zone:
                continue
            if has_repeatable and trig_nav_zone < self.state.highest_squad_zone:
                continue

            tpath = self._route_to_trigger(squad_xyz, trig.pos, related_door_ids=door_ids)
            if tpath is None:
                continue

            primary_fac = (door_ids[0] if door_ids else (portal_ids[0] if portal_ids else None))
            dest_stage = best_enemy[4] if best_enemy is not None else None
            dest_kwargs = (
                dict(
                    destination_kind='enemy',
                    destination_id=str(dest_stage.stage_id),
                    destination_label=dest_stage.game_object,
                    destination_xyz=dest_stage.pos,
                    destination_enemy_kind=dest_stage.category_name,
                )
                if dest_stage is not None
                else {}
            )

            # 条件 1：下一敌人处于该机关解锁后的更高分区，且该机关的门或电梯仍未解锁 -> 必须先踩
            if step.blocks_main and best_enemy is not None and best_zone > step.zone:
                return PlannedAction(
                    kind='trigger',
                    target_id=trig.id,
                    label=trig.game_object,
                    target_xyz=trig.pos,
                    path=tpath,
                    reason='route_unlock_blocked_zone',
                    blocking_door_id=primary_fac,
                    **dest_kwargs,
                )

            # 条件 2：严格按静态路线顺序在下一敌人之前踩踏本分区机关（不靠硬编码距离阈值过滤）
            # 由「前置锚点关已清 + 未落后于进度前沿 + 未越过同分区后序关卡」共同保证只顺路按序踩、绝不回头补踩
            after_rec = self.state.stages.get(step.after_stage_id) if step.after_stage_id is not None else None
            after_done = after_rec is not None and after_rec.status in ('cleared', 'empty')
            passed_non_main = (
                not step.blocks_main
                and any(
                    route.stage_zone.get(sid) == step.zone
                    and route.stage_order.get(sid, -1) > step.order
                    and rec.status in ('cleared', 'empty')
                    for sid, rec in self.state.stages.items()
                )
            )
            if (
                not passed_non_main
                and trig_nav_zone == squad_zone
                and step.order >= frontier_rank
                and (after_done or step.after_stage_id is None)
                and best_enemy is not None
                and step.order < best_order
            ):
                return PlannedAction(
                    kind='trigger',
                    target_id=trig.id,
                    label=trig.game_object,
                    target_xyz=trig.pos,
                    path=tpath,
                    reason='route_scheduled_trigger',
                    blocking_door_id=primary_fac,
                    **dest_kwargs,
                )

            # 条件 3：无可达敌人且精确反查失败时的兜底，踩下当前分区对应主线解封机关
            if best_enemy is None and has_blocked and step.blocks_main and trig_nav_zone == squad_zone:
                return PlannedAction(
                    kind='trigger',
                    target_id=trig.id,
                    label=trig.game_object,
                    target_xyz=trig.pos,
                    path=tpath,
                    reason='route_unlock_blocked_zone',
                    blocking_door_id=primary_fac,
                    **dest_kwargs,
                )
        return None

    def _plan_earlier_reachable_scout(
        self,
        squad_xyz: Sequence[float],
        ref_zone: int,
        ref_order: int,
    ) -> Optional[PlannedAction]:
        """当待执行/受阻目标位于静态路线更靠后位置，且当前进度前沿前方仍有未侦察的可达主线时，先按路线顺序侦察。"""
        route = self.world.route
        if route is None:
            return None
        sq = np.asarray(squad_xyz, dtype=np.float64)
        frontier_rank = estimate_frontier_rank(self.state, sq)
        ref_key = (ref_zone, ref_order)

        candidates: List[Tuple[int, int, StageNode]] = []
        for st in self.state.unobserved_combat_stages():
            if st.stage_type_name != 'main' or st.stage_id in self.state.scouted_stages:
                continue
            s_order = route.stage_order.get(st.stage_id, 10**9)
            s_zone = route.stage_zone.get(st.stage_id, 0)
            if s_order < frontier_rank:
                continue
            if (s_zone, s_order) >= ref_key:
                continue
            candidates.append((s_zone, s_order, st))

        candidates.sort(key=lambda item: (item[0], item[1]))
        if not candidates:
            return None
        closed_doors = self.state.blocking_doors()
        active_portals = self.state.active_portal_sets()
        reach_idx = self.navmesh.reachable_indices(
            squad_xyz,
            [st.pos for _, _, st in candidates],
            closed_doors=closed_doors,
            portal_pairs=active_portals,
        )
        for idx, (_, _, st) in enumerate(candidates):
            if idx in reach_idx:
                return PlannedAction(
                    kind='scout',
                    target_id=f'scout_{st.stage_id}',
                    label=st.game_object,
                    target_xyz=st.pos,
                    path=None,
                    reason='scout_unobserved_stage',
                    stage_id=st.stage_id,
                )
        return None

    def _plan_story(self, squad_xyz: Sequence[float]) -> PlannedAction:
        alive = self.state.alive_combat_stages()
        boss_ok = self.state.boss_ready()
        candidates = [
            st for st in alive
            if st.category_name in ('normal', 'scenario')
            or (self.state.clear_side_stages and st.is_ex)
            or (st.is_boss and boss_ok)
        ]

        route = self.world.route
        # 1. 先单源 BFS 批量区分可达与受阻，避免对关门后大量不可达目标逐个跑空 A*
        closed_doors = self.state.blocking_doors()
        active_portals = self.state.active_portal_sets()
        reach_idx = self.navmesh.reachable_indices(
            squad_xyz,
            [st.pos for st in candidates],
            closed_doors=closed_doors,
            portal_pairs=active_portals,
        )
        reachable: List[Tuple[int, int, int, float, StageNode, Optional[NavPath]]] = []
        blocked: List[StageNode] = []
        for idx, st in enumerate(candidates):
            if idx not in reach_idx:
                blocked.append(st)
                continue
            path = self._route(
                squad_xyz,
                st.pos,
                avoid_ex=not (self.state.clear_side_stages and st.is_ex),
                simplify=False,
            )
            if path is not None:
                # 仅对未拉直距离接近极近门槛的候选做精确拉直，保证 near_bucket 判定严格一致
                if path.distance <= NEARBY_ENEMY_OVERRIDE_DIST + 4.0:
                    path = self._simplify_route(path, avoid_ex=not (self.state.clear_side_stages and st.is_ex))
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
                if self.purpose == 'cleanup':
                    return (dist, zone, prio, order)
                near_bucket = 0 if dist <= NEARBY_ENEMY_OVERRIDE_DIST else 1
                return (zone, prio, near_bucket, dist if near_bucket == 0 else order, dist)

            reachable.sort(key=_enemy_sort_key)
            best_enemy = reachable[0]

        # 2. 普通推图可先补查前序主线；补漏已有存活目标时直接执行，避免反复展开小地图
        if best_enemy is not None:
            best_zone, _, best_order, best_dist, st, path = best_enemy
            if best_dist > NEARBY_ENEMY_OVERRIDE_DIST and self.purpose != 'cleanup':
                earlier_scout = self._plan_earlier_reachable_scout(squad_xyz, best_zone, best_order)
                if earlier_scout is not None:
                    return earlier_scout
            trig_action = self._plan_route_trigger(squad_xyz, best_enemy, bool(blocked))
            if trig_action is not None:
                return trig_action
            # 仅对最终选中的执行目标执行原地路径拉直，不重复跑 A*
            final_path = (
                path
                if best_dist <= NEARBY_ENEMY_OVERRIDE_DIST + 4.0
                else self._simplify_route(path, avoid_ex=not (self.state.clear_side_stages and st.is_ex))
            )
            return PlannedAction(
                kind='enemy',
                target_id=str(st.stage_id),
                label=st.game_object,
                target_xyz=st.pos,
                path=final_path,
                reason='reachable_boss' if st.is_boss else 'reachable_main_enemy',
                enemy_kind=st.category_name,
                stage_id=st.stage_id,
            )

        # 3. 普通推图受阻时可先补查前序主线；补漏直接反查解锁机关，无法执行时才继续侦察
        if blocked:
            if route is not None and self.purpose != 'cleanup':
                min_zone, min_order = min(
                    (route.stage_zone.get(st.stage_id, 0), route.stage_order.get(st.stage_id, 10**9))
                    for st in blocked
                )
                earlier_scout = self._plan_earlier_reachable_scout(squad_xyz, min_zone, min_order)
                if earlier_scout is not None:
                    return earlier_scout

            # 统一反查真正阻断该敌人的关闭门或未通电电梯并去踩绑定机关（去重已失败/不可达机关）
            tried_triggers: set = set()
            for st in blocked:
                unlock = self._plan_unlock_for_blocked(
                    squad_xyz,
                    st.pos,
                    tried_triggers=tried_triggers,
                    dest_kind='enemy',
                    dest_id=str(st.stage_id),
                    dest_label=st.game_object,
                    dest_enemy_kind=st.category_name,
                )
                if unlock is not None:
                    return unlock

            # 精确反查未命中（如多门级联阻断）时，回退至静态路线本分区主线解封机关
            trig_action = self._plan_route_trigger(squad_xyz, None, True)
            if trig_action is not None:
                return trig_action

        # 4. 当前无已知可达活敌 -> 沿静态路线定点侦察未观测关卡，或向目标方向推进
        scout = choose_scout_target(self.state, squad_xyz)
        recheck_triggered = False
        if scout is None:
            reopened = self.state.reopen_pending_for_recheck()
            if reopened:
                recheck_triggered = True
                scout = choose_scout_target(self.state, squad_xyz)
        if scout is not None:
            if scout.stage_id not in self.state.scouted_stages:
                return PlannedAction(
                    kind='scout',
                    target_id=f'scout_{scout.stage_id}',
                    label=scout.label,
                    target_xyz=scout.world_xyz,
                    path=None,
                    reason='scout_recheck_spawned_stage' if recheck_triggered else 'scout_unobserved_stage',
                    stage_id=scout.stage_id,
                )
            scout_stage = self.world.stage_by_id.get(scout.stage_id)
            path = self._route(
                squad_xyz,
                scout.world_xyz,
                avoid_ex=not (self.state.clear_side_stages and scout_stage is not None and scout_stage.is_ex),
            )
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
            unlock = self._plan_unlock_for_blocked(
                squad_xyz,
                scout.world_xyz,
                dest_kind='advance',
                dest_id=f'advance_{scout.stage_id}',
                dest_label=scout.label,
            )
            if unlock is not None:
                return unlock

        if self.purpose == 'cleanup' and self.state.alive_combat_stages():
            probe = self._plan_portal_inspection(squad_xyz)
            if probe is not None:
                return probe

        return PlannedAction(
            kind='done',
            target_id='chapter_complete',
            label='本章无剩余可处理目标',
            target_xyz=None,
            path=None,
            reason='no_remaining_targets',
        )

    def _plan_portal_inspection(self, squad_xyz: Sequence[float]) -> Optional[PlannedAction]:
        """为尚未实测失败的单向电梯入口生成观察路线。

        两个方向分别独立记录，只生成到入口的步行路线，不直接生成进入动作。
        实际到达后由 Navigator 先执行 ONNX 识别，再决定进入、重规划或点击实测。
        """
        for pair in self.world.portal_sets:
            if pair.portal_type != 1 or self.state.portal_sets[pair.id].status != 'active':
                continue
            for used_reversed in (False, True):
                if self.state.portal_probe_attempted(pair.id, used_reversed):
                    continue
                candidate = pair.flipped() if used_reversed else pair
                path = self._route(squad_xyz, candidate.enter_pos)
                if path is None:
                    continue
                return PlannedAction(
                    kind='inspect',
                    target_id=f'inspect_{pair.id}_{int(used_reversed)}',
                    label=f'识别电梯 {pair.game_object}',
                    target_xyz=candidate.enter_pos,
                    path=path,
                    reason='inspect_portal',
                    blocking_door_id=pair.id,
                )
        return None

    def _resolve_collectible_approach(
        self,
        item_pos: Tuple[float, float, float],
        *,
        ex_hits: int = 0,
    ) -> Tuple[Optional[Tuple[float, float, float]], Optional[Tuple[float, float, float]], Optional[str]]:
        """计算收集品的可行停靠点、近邻未清 EX 坐标与名称；离网过远返回 None。

        对偏出路边但在 4.5u 内的贴边收集品自动投影到最近可行走三角面；若目标紧邻未清 EX
        （<= 6.5u），向背离 EX 一侧偏移生成安全切入点；若此前已触发过 EX 弹窗（ex_hits > 0），
        按次数切换切向偏角并拉远偏移，避免在相同角度反复擦碰 EX 触发圈。停靠点仍保持
        收集品附近的可行走位置；同层 7.5u 内的电梯由后续路径规划作为临时障碍绕行。
        """
        walk_pos = self.navmesh.project_to_walkable(item_pos, max_dist=4.5)
        if walk_pos is None:
            return None, None, None

        w_arr = np.asarray(walk_pos, dtype=np.float64)
        nearest_ex_pos: Optional[Tuple[float, float, float]] = None
        nearest_ex_label: Optional[str] = None
        nearest_ex_dist = float('inf')
        for st in self.world.stages:
            if not st.is_ex:
                continue
            rec = self.state.stages.get(st.stage_id)
            if rec is not None and rec.status in ('cleared', 'empty', 'dormant'):
                continue
            d = float(np.linalg.norm(w_arr - np.asarray(st.pos, dtype=np.float64)))
            if d < nearest_ex_dist:
                nearest_ex_dist = d
                nearest_ex_pos = st.pos
                nearest_ex_label = st.game_object

        if nearest_ex_pos is not None and nearest_ex_dist <= 6.5:
            ex_arr = np.asarray(nearest_ex_pos, dtype=np.float64)
            away = w_arr - ex_arr
            away_xz = np.array([away[0], 0.0, away[2]], dtype=np.float64)
            norm = float(np.linalg.norm(away_xz))
            if norm > 1e-3:
                base_u = away_xz / norm
                if ex_hits <= 0:
                    angle_specs = ((0.0, 1.6, 2.4),)
                elif ex_hits == 1:
                    angle_specs = ((28.0, 2.3, 3.0), (-28.0, 2.3, 3.0), (0.0, 2.2, 3.0))
                else:
                    angle_specs = ((-28.0, 2.3, 3.0), (28.0, 2.3, 3.0), (0.0, 2.5, 3.2))
                best_pt = None
                best_ex_d = nearest_ex_dist
                for deg, offset_r, max_shift in angle_specs:
                    rad = float(np.deg2rad(deg))
                    c_ang, s_ang = float(np.cos(rad)), float(np.sin(rad))
                    rot = np.array(
                        [base_u[0] * c_ang - base_u[2] * s_ang, 0.0, base_u[0] * s_ang + base_u[2] * c_ang],
                        dtype=np.float64,
                    )
                    cand = w_arr + rot * offset_r
                    safe_pt = self.navmesh.project_to_walkable(
                        (float(cand[0]), float(cand[1]), float(cand[2])),
                        max_dist=2.5,
                    )
                    if safe_pt is None:
                        continue
                    sp_arr = np.asarray(safe_pt, dtype=np.float64)
                    if float(np.linalg.norm(sp_arr - w_arr)) > max_shift:
                        continue
                    ex_d = float(np.linalg.norm(sp_arr - ex_arr))
                    if ex_d > best_ex_d:
                        best_ex_d = ex_d
                        best_pt = safe_pt
                        if ex_hits > 0 and deg != 0.0:
                            break
                if best_pt is not None:
                    walk_pos = best_pt
            return walk_pos, nearest_ex_pos, nearest_ex_label
        return walk_pos, None, None

    def _path_uses_flip_portal(self, path: NavPath) -> bool:
        """判断规划路径是否经过 portal_type=1 的单向翻转电梯。"""
        for seg in path.segments:
            if seg.kind == 'portal' and seg.portal_id:
                ps = self.world.portal_set_by_id.get(seg.portal_id)
                if ps is not None and ps.portal_type == 1:
                    return True
        return False

    def _plan_collectible(self, squad_xyz: Sequence[float]) -> PlannedAction:
        if self.state.is_collectible_chapter_satisfied():
            return PlannedAction(
                kind='done',
                target_id='collectibles_full',
                label='本章收集品进度已满',
                target_xyz=None,
                path=None,
                reason='collectibles_chapter_full',
            )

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

        # 1. 为待处理收集品解析路边可行停靠点与近 EX 信息；明显离网点直接标记不可达并跳过
        resolved = []
        for it in pending:
            item_rec = self.state.items[it.id]
            approach_pos, near_ex_pos, near_ex_label = self._resolve_collectible_approach(
                it.pos,
                ex_hits=item_rec.ex_hits,
            )
            if approach_pos is None:
                self.state.mark_item_failed(it.id, '距离可行走导航网格过远，地形不可达', immediate=True)
                continue
            resolved.append((it, approach_pos, near_ex_pos, near_ex_label))

        if not resolved:
            return PlannedAction(
                kind='done',
                target_id='collectibles_done',
                label='本章收集品已全部处理',
                target_xyz=None,
                path=None,
                reason='all_collectibles_processed',
            )

        # 2. 若小地图已观测到存活普通敌人紧邻小队或与待收集品高度重合（<= 5.0u），顺手清掉防拦路
        alive_normals = [
            st for st in self.state.alive_combat_stages()
            if st.category_name == 'normal'
        ]
        if alive_normals:
            sq = np.asarray(squad_xyz, dtype=np.float64)
            for st in alive_normals:
                st_arr = np.asarray(st.pos, dtype=np.float64)
                near_item = any(
                    float(np.linalg.norm(st_arr - np.asarray(ap, dtype=np.float64))) <= 5.0
                    for _, ap, _, _ in resolved
                )
                if near_item or float(np.linalg.norm(st_arr - sq)) <= 6.5:
                    epath = self._route(squad_xyz, st.pos, simplify=True)
                    if epath is not None:
                        return PlannedAction(
                            kind='enemy',
                            target_id=str(st.stage_id),
                            label=st.game_object,
                            target_xyz=st.pos,
                            path=epath,
                            reason='collectible_clear_blocking_enemy',
                            enemy_kind=st.category_name,
                            stage_id=st.stage_id,
                        )

        closed_doors = self.state.blocking_doors()
        active_portals = self.state.active_portal_sets()
        reach_idx = self.navmesh.reachable_indices(
            squad_xyz,
            [ap for _, ap, _, _ in resolved],
            closed_doors=closed_doors,
            portal_pairs=active_portals,
        )
        reachable = []
        blocked = []
        ex_avoid_pts = tuple(self.state.alive_ex_positions())
        ex_avoid_rad = self.state.ex_avoid_radius(EX_AVOID_RADIUS) if ex_avoid_pts else 0.0
        for idx, (it, approach_pos, near_ex_pos, near_ex_label) in enumerate(resolved):
            if idx not in reach_idx:
                blocked.append((it, approach_pos))
                continue
            portal_avoid_pts = collectible_nearby_portal_positions(self.world, it.pos)
            avoid_pts = ex_avoid_pts + portal_avoid_pts
            avoid_radii = (ex_avoid_rad,) * len(ex_avoid_pts) + (COLLECTIBLE_PORTAL_AVOID_RADIUS,) * len(portal_avoid_pts)
            # 收集品紧邻 EX 或电梯时按各自半径保留绕行折线，防止直点穿过交互范围且互不放大半径
            path = self.navmesh.find_path(
                squad_xyz,
                approach_pos,
                closed_doors=closed_doors,
                portal_pairs=active_portals,
                avoid_points=avoid_pts,
                avoid_radii=avoid_radii if avoid_pts else None,
                simplify=False,
            )
            if path is not None:
                uses_flip = 1 if self._path_uses_flip_portal(path) else 0
                reachable.append(
                    (uses_flip, path.distance, it, approach_pos, near_ex_pos, near_ex_label, path, avoid_pts, avoid_radii)
                )
            else:
                blocked.append((it, approach_pos))

        if reachable:
            # 严格先清完当前连通区（不跨翻转电梯），再跨翻转电梯，减少单向翻转后折返
            reachable.sort(key=lambda item: (item[0], item[1]))
            uses_flip, _, it, approach_pos, near_ex_pos, near_ex_label, path, avoid_pts, avoid_radii = reachable[0]
            final_path = self.navmesh.simplify_path(
                path,
                closed_doors=closed_doors,
                avoid_points=avoid_pts,
                avoid_radii=avoid_radii if avoid_pts else None,
            )
            return PlannedAction(
                kind='collectible',
                target_id=it.id,
                label=it.game_object,
                target_xyz=approach_pos,
                path=final_path,
                reason='collectible_after_flip_portal' if uses_flip else 'nearest_collectible',
                raw_target_xyz=it.pos,
                near_ex_label=near_ex_label,
            )

        tried_triggers: set = set()
        for it, approach_pos in blocked:
            unlock = self._plan_unlock_for_blocked(
                squad_xyz,
                approach_pos,
                tried_triggers=tried_triggers,
                dest_kind='collectible',
                dest_id=it.id,
                dest_label=it.game_object,
            )
            if unlock is not None:
                return unlock

        # 当前位置无路可达不等于点位永久不可达；保留未收集状态，由转场或一次补规划重新评估
        for it, _ in blocked:
            self.state.mark_item_blocked(it.id, COLLECTIBLE_BLOCKED_REASON)
        return PlannedAction(
            kind='done',
            target_id='collectibles_done',
            label='本章可到达收集品已处理完毕',
            target_xyz=None,
            path=None,
            reason='collectibles_unreachable',
        )
