"""基于游戏权威真值 ID 与拓扑分区的推图运行状态机（WorldState）。

核心约定：
- 关卡按游戏原生 StageSpawner._isAwakeLoad 与 _spawnObjectsFromDead 维护 6 态分波生命期；
- 光幕门与绑定机关的电梯不依赖 YOLO 视觉状态猜测，而是按游戏真值 start_state / bind_trigger_ids
  建初始拓扑态，中途接手时按小队精确 NavMesh 拓扑分区自动解锁前置设施，本区及前方设施通过主动
  踩踏地面机关（3D 坐标到位确认）解锁，辅以门旁卡阻/传送超时几何自愈。
"""

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Set, Tuple

import numpy as np

from module.campaign.vision.observer import FrameObservation
from module.campaign.world.schema import ChapterWorld, DoorObj, PortalPair, StageNode

# 同一目标连续失败达该次数后本轮跳过，防止原地死循环。
MAX_TARGET_FAILURES = 3
# 阴性判定已清空需要连续观测到的有效帧数，避免单帧漏检把存活敌人误判为已清。
CLEAR_CONFIRM_FRAMES = 2


@dataclass
class StageRecord:
    """单个游戏关卡的动态状态记录。

    状态语义：
    - dormant：场景原生 _isAwakeLoad=False，前置关卡未完成前尚未刷出，路过空地绝不误标已清；
    - unknown：预期已刷出但尚未观测；
    - empty：小地图覆盖确认当前为空，但从未亲眼见过活怪也未交战（可能开跑前已清，或需战后兜底复核）；
    - alive：小地图阳性检出存活；
    - engaged：刚交战/交互结束，等待战后复核；
    - cleared：经亲眼交战或阳性后消失确认已清空。
    """

    stage_id: int
    status: str = 'unknown'         # 'dormant' | 'unknown' | 'empty' | 'alive' | 'engaged' | 'cleared'
    last_seen_tick: int = 0
    absent_confirm: int = 0
    failures: int = 0
    confidence: float = 0.0
    observed_xyz: Optional[Tuple[float, float, float]] = None
    rechecked_empty: bool = False


@dataclass
class DoorRecord:
    """单扇光幕门的拓扑状态记录（由真值初态、踩机关与卡阻自愈驱动）。"""

    door_id: str
    status: str = 'closed'          # 'closed' | 'open'
    last_seen_tick: int = 0


@dataclass
class PortalSetRecord:
    """单组成对传送门/电梯的解锁与当前朝向状态记录。

    reversed 仅对 portal_type=1（单向翻转电梯）生效：False 表示初始 Enter->Exit，
    乘坐一次后翻转为 True（Exit->Enter），原入口处于闭合态不可再次进入。
    """

    portal_set_id: str
    status: str = 'active'          # 'active' | 'locked'
    reversed: bool = False


@dataclass
class TriggerRecord:
    """单个地面机关的触发状态记录。"""

    trigger_id: str
    status: str = 'unknown'         # 'unknown' | 'on'
    last_seen_tick: int = 0
    failures: int = 0


@dataclass
class ItemRecord:
    """单个野外收集品的动态状态记录。"""

    item_id: str
    status: str = 'unknown'         # 'unknown' | 'collected' | 'skipped'
    failures: int = 0


class WorldState:
    """单章单难度的跨帧动态事实记忆。"""

    def __init__(self, world: ChapterWorld):
        self.world = world
        self.chapter = world.chapter
        self.difficulty = world.difficulty
        self.tick = 0
        self.unlocated_ticks = 0
        self.last_squad_xyz: Optional[Tuple[float, float, float]] = None

        self.stages: Dict[int, StageRecord] = {
            st.stage_id: StageRecord(
                stage_id=st.stage_id,
                status='unknown' if st.awake_load else 'dormant',
            )
            for st in world.stages
        }
        # 门按游戏原生 start_state 初始化（0=初始关，1=初始开）；绑定机关的电梯初始为 locked
        self.doors: Dict[str, DoorRecord] = {
            d.id: DoorRecord(door_id=d.id, status='open' if d.start_state == 1 else 'closed')
            for d in world.doors
        }
        self.portal_sets: Dict[str, PortalSetRecord] = {
            ps.id: PortalSetRecord(
                portal_set_id=ps.id,
                status='locked' if ps.bind_trigger_ids else 'active',
            )
            for ps in world.portal_sets
        }
        self.triggers: Dict[str, TriggerRecord] = {
            t.id: TriggerRecord(trigger_id=t.id) for t in world.triggers
        }
        self.items: Dict[str, ItemRecord] = {
            it.id: ItemRecord(item_id=it.id) for it in world.items
        }
        # 小地图检出但未能匹配到已知 StageSpawner 的兜底游离敌人（通常为空）
        self.unmatched_enemies: Dict[str, Tuple[str, Tuple[float, float, float], int]] = {}
        self.observed_stage_ids: Set[int] = set()
        self.scouted_clusters: Set[int] = set()
        # 误触 EX 准备弹窗后记录的强化避让半径（stage_id -> radius），防止路线反复擦边弹窗
        self.ex_avoid_boost: Dict[int, float] = {}

        # 基于 NavMesh 精确 BFS 计算各三角面与机关所属拓扑分区，供贴门定位与中途接手自动同步
        start_pos = (
            world.squad_spawners[0]
            if world.squad_spawners
            else (world.stages[0].pos if world.stages else None)
        )
        if start_pos is not None:
            self._tri_zones, self._zone_count = world.navmesh.compute_tri_zones(
                start_pos, world.doors, world.triggers, world.portal_sets
            )
        else:
            self._tri_zones, self._zone_count = {}, 1

        self._trigger_zones: Dict[str, int] = {}
        for tr in world.triggers:
            route = world.route
            if route is not None and tr.id in route.trigger_zone:
                self._trigger_zones[tr.id] = route.trigger_zone[tr.id]
            else:
                ti = world.navmesh.locate_triangle(tr.pos)
                self._trigger_zones[tr.id] = self._tri_zones.get(ti, 0)
        self._highest_squad_zone: int = 0

    def squad_zone(self, squad_xyz: Sequence[float]) -> int:
        """按小队当前所处 NavMesh 三角面返回精确拓扑分区编号（隔墙/贴门绝不误判高分区）。"""
        ti = self.world.navmesh.locate_triangle(squad_xyz)
        if ti >= 0 and ti in self._tri_zones:
            return self._tri_zones[ti]
        return self._highest_squad_zone

    def sync_facilities_for_squad(self, squad_xyz: Sequence[float]) -> List[str]:
        """中途接手或跨区后自动同步：小队已身处更高分区时，将前置分区的非重复门/电梯标为已解锁。"""
        cur_zone = self.squad_zone(squad_xyz)
        if cur_zone <= self._highest_squad_zone:
            return []
        self._highest_squad_zone = cur_zone
        unlocked: List[str] = []
        for tr in self.world.triggers:
            if self._trigger_zones.get(tr.id, 0) >= cur_zone:
                continue
            door_ids = self.world.doors_by_trigger.get(tr.id, ())
            portal_ids = self.world.portals_by_trigger.get(tr.id, ())
            # 可重复互斥门（如 Ch16 Door_D_1/D_2）不凭分区硬猜朝向，交给门旁卡阻自愈处理
            if any(self.world.door_by_id[did].repeatable for did in door_ids if did in self.world.door_by_id):
                continue
            changed = False
            for did in door_ids:
                drec = self.doors.get(did)
                if drec is not None and drec.status == 'closed':
                    drec.status = 'open'
                    changed = True
                    unlocked.append(self.world.door_by_id[did].game_object)
            for pid in portal_ids:
                prec = self.portal_sets.get(pid)
                if prec is not None and prec.status == 'locked':
                    prec.status = 'active'
                    changed = True
                    unlocked.append(self.world.portal_set_by_id[pid].game_object)
            if changed:
                self.triggers[tr.id].status = 'on'
        return unlocked

    def _wake_children(self, parent_sid: int, *, from_combat_clear: bool) -> List[str]:
        """前置关卡确认已清或为空后，按场景原生 _spawnObjectsFromDead 依赖链唤醒下游波次关卡。"""
        spawned: List[str] = []
        for child_sid in self.world.spawns_by_stage.get(parent_sid, ()):
            child_node = self.world.stage_by_id.get(child_sid)
            child_rec = self.stages.get(child_sid)
            if child_node is None or child_rec is None:
                continue
            all_parents_done = all(
                self.stages[pid].status in ('cleared', 'empty')
                for pid in child_node.spawn_after_stage_ids
                if pid in self.stages
            )
            if not all_parents_done:
                continue
            if child_rec.status == 'dormant' or (from_combat_clear and child_rec.status == 'empty'):
                child_rec.status = 'unknown'
                child_rec.absent_confirm = 0
                child_rec.rechecked_empty = False
                self.scouted_clusters.discard(child_sid)
                spawned.append(child_node.game_object)
        return spawned

    def _sync_ancestors_on_alive(self, stage_id: int) -> List[str]:
        """中途接手看到后期波次活怪时，同步补全前置祖先为 empty 并唤醒同波兄弟关卡。"""
        node = self.world.stage_by_id.get(stage_id)
        if node is None or not node.spawn_after_stage_ids:
            return []
        spawned: List[str] = []
        stack = list(node.spawn_after_stage_ids)
        visited: Set[int] = set()
        while stack:
            pid = stack.pop()
            if pid in visited or pid not in self.stages:
                continue
            visited.add(pid)
            prec = self.stages[pid]
            if prec.status in ('dormant', 'unknown'):
                prec.status = 'empty'
                prec.absent_confirm = 0
            pnode = self.world.stage_by_id.get(pid)
            if pnode is not None:
                stack.extend(pnode.spawn_after_stage_ids)
        for pid in visited:
            spawned.extend(self._wake_children(pid, from_combat_clear=False))
        return spawned

    def update(self, obs: FrameObservation) -> Dict[str, object]:
        """并入单帧 3D 观测，返回本帧状态变更摘要供日志输出。

        光幕门与地面机关不再由 YOLO 视觉分类改写状态，避免个别视角/遮挡误判污染拓扑。
        """
        self.tick += 1
        changes: Dict[str, object] = {}
        if not obs.accepted:
            self.unlocated_ticks += 1
            return {'skipped': 'localization'}

        self.unlocated_ticks = 0
        if obs.squad_xyz is not None:
            self.last_squad_xyz = obs.squad_xyz
            synced = self.sync_facilities_for_squad(obs.squad_xyz)
            if synced:
                changes['facilities_synced'] = synced

        # 1. 更新小地图检出的存活敌人（阳性证据）
        seen_stage_ids: Set[int] = set()
        added_enemies: List[str] = []
        spawned_names: List[str] = []
        refreshed = 0
        for enemy in obs.enemies:
            if enemy.stage_id is not None and enemy.stage_id in self.stages:
                seen_stage_ids.add(enemy.stage_id)
                rec = self.stages[enemy.stage_id]
                was_alive = rec.status == 'alive'
                rec.status = 'alive'
                rec.last_seen_tick = self.tick
                rec.absent_confirm = 0
                rec.confidence = enemy.confidence
                rec.observed_xyz = enemy.world_xyz
                self.observed_stage_ids.add(enemy.stage_id)
                if not was_alive:
                    added_enemies.append(enemy.stage_name or str(enemy.stage_id))
                    spawned_names.extend(self._sync_ancestors_on_alive(enemy.stage_id))
                else:
                    refreshed += 1
            else:
                key = f'{enemy.kind}_{int(round(enemy.world_xyz[0] / 3.0))}_{int(round(enemy.world_xyz[2] / 3.0))}'
                self.unmatched_enemies[key] = (enemy.kind, enemy.world_xyz, self.tick)

        if added_enemies:
            changes['enemies_added'] = added_enemies
        if refreshed:
            changes['enemies_refreshed'] = refreshed

        # 2. 更新落在小地图可靠视野内却未检出的已知关卡（dormant 跳过，unknown -> empty，alive/engaged -> cleared）
        cleared_names: List[str] = []
        for sid in obs.visible_stage_ids:
            self.observed_stage_ids.add(sid)
            if sid in seen_stage_ids:
                continue
            rec = self.stages.get(sid)
            if rec is None or rec.status in ('dormant', 'cleared', 'empty'):
                continue
            node = self.world.stage_by_id[sid]
            needed = 1 if rec.status == 'engaged' else CLEAR_CONFIRM_FRAMES
            rec.absent_confirm += 1
            if rec.absent_confirm >= needed:
                if rec.status in ('alive', 'engaged'):
                    rec.status = 'cleared'
                    cleared_names.append(node.game_object)
                    spawned_names.extend(self._wake_children(sid, from_combat_clear=True))
                else:
                    rec.status = 'empty'
                    spawned_names.extend(self._wake_children(sid, from_combat_clear=False))
        if cleared_names:
            changes['enemies_cleared'] = cleared_names
        if spawned_names:
            changes['stages_spawned'] = list(dict.fromkeys(spawned_names))

        return changes

    def mark_stage_engaged(self, stage_id: int):
        """战斗触发或完成后标记该关卡已交战，重置阴性确认计数等待战后复核。"""
        rec = self.stages.get(stage_id)
        if rec is not None:
            rec.status = 'engaged'
            rec.absent_confirm = 0

    def mark_stage_cleared(self, stage_id: int) -> List[str]:
        """显式标记某关卡已清空，并立即唤醒其 _spawnObjectsFromDead 下游波次。"""
        rec = self.stages.get(stage_id)
        if rec is None:
            return []
        rec.status = 'cleared'
        rec.absent_confirm = 0
        return self._wake_children(stage_id, from_combat_clear=True)

    def mark_stage_failed(self, stage_id: int):
        rec = self.stages.get(stage_id)
        if rec is not None:
            rec.failures += 1

    def mark_trigger_activated(self, trigger_id: str) -> List[str]:
        """3D 坐标确认小队已踩到机关后调用：永久解锁普通门与绑定电梯，翻转互斥可重复门。"""
        rec = self.triggers.get(trigger_id)
        if rec is not None:
            rec.status = 'on'
            rec.failures = 0
            rec.last_seen_tick = self.tick
        affected: List[str] = []
        for door_id in self.world.doors_by_trigger.get(trigger_id, ()):
            dobj = self.world.door_by_id.get(door_id)
            drec = self.doors.get(door_id)
            if dobj is None or drec is None:
                continue
            if dobj.repeatable:
                drec.status = 'open' if drec.status == 'closed' else 'closed'
                affected.append(f'{dobj.game_object}:{drec.status}')
            else:
                drec.status = 'open'
                affected.append(f'{dobj.game_object}:open')
        for portal_id in self.world.portals_by_trigger.get(trigger_id, ()):
            prec = self.portal_sets.get(portal_id)
            pobj = self.world.portal_set_by_id.get(portal_id)
            if prec is not None:
                prec.status = 'active'
                if pobj is not None:
                    affected.append(f'{pobj.game_object}:active')
        for sid, srec in self.stages.items():
            if srec.status == 'unknown':
                self.scouted_clusters.discard(sid)
        return affected

    def mark_door_closed(self, door_id: str) -> bool:
        """门旁卡阻几何自愈：将疑似仍关闭的门重新标回 closed 并允许重踩其绑定机关。"""
        drec = self.doors.get(door_id)
        dobj = self.world.door_by_id.get(door_id)
        if drec is None or dobj is None:
            return False
        drec.status = 'closed'
        for tid in dobj.bind_trigger_ids:
            trec = self.triggers.get(tid)
            if trec is not None:
                trec.status = 'unknown'
                trec.failures = 0
        return True

    def mark_portal_used(self, portal_set_id: str) -> bool:
        """确认通过传送门后更新状态：portal_type=1 单向翻转电梯翻转当前有效通行方向。"""
        pobj = self.world.portal_set_by_id.get(portal_set_id)
        prec = self.portal_sets.get(portal_set_id)
        if pobj is None or prec is None or pobj.portal_type != 1:
            return False
        prec.reversed = not prec.reversed
        return True

    def mark_portal_locked(self, portal_set_id: str) -> bool:
        """电梯点击无传送自愈：对带绑定机关的电梯标回 locked 并允许重踩其绑定机关。"""
        pobj = self.world.portal_set_by_id.get(portal_set_id)
        prec = self.portal_sets.get(portal_set_id)
        if pobj is None or prec is None or not pobj.bind_trigger_ids:
            return False
        prec.status = 'locked'
        for tid in pobj.bind_trigger_ids:
            trec = self.triggers.get(tid)
            if trec is not None:
                trec.status = 'unknown'
                trec.failures = 0
        return True

    def mark_portal_stalled_flip(self, portal_set_id: str) -> bool:
        """单向翻转电梯入口受阻自愈：若当前入口已闭合无法乘坐，翻转朝向避免死磕闭合底座。"""
        pobj = self.world.portal_set_by_id.get(portal_set_id)
        prec = self.portal_sets.get(portal_set_id)
        if pobj is None or prec is None or pobj.portal_type != 1:
            return False
        prec.reversed = not prec.reversed
        return True

    def mark_trigger_failed(self, trigger_id: str):
        rec = self.triggers.get(trigger_id)
        if rec is not None:
            rec.failures += 1

    def mark_item_collected(self, item_id: str):
        rec = self.items.get(item_id)
        if rec is not None:
            rec.status = 'collected'

    def mark_item_failed(self, item_id: str):
        rec = self.items.get(item_id)
        if rec is not None:
            rec.failures += 1
            if rec.failures >= MAX_TARGET_FAILURES:
                rec.status = 'skipped'

    def blocking_doors(self) -> List[DoorObj]:
        """返回当前处于关闭态的光幕门列表。"""
        return [
            self.world.door_by_id[did]
            for did, rec in self.doors.items()
            if rec.status == 'closed'
        ]

    def effective_portal_pair(self, pair: PortalPair) -> PortalPair:
        """结合运行时翻转态返回当前有效方向的 PortalPair（portal_type=1 翻转时互换出入口）。"""
        rec = self.portal_sets.get(pair.id)
        if pair.portal_type == 1 and rec is not None and rec.reversed:
            return pair.flipped()
        return pair

    def all_effective_portal_sets(self) -> List[PortalPair]:
        """返回全部传送门按当前运行时方向生效的 PortalPair 列表，供阻断设施反查使用。"""
        return [self.effective_portal_pair(ps) for ps in self.world.portal_sets]

    def active_portal_sets(self) -> List[PortalPair]:
        """返回当前已解锁可通行的电梯/传送门列表（按当前有效方向输出）。"""
        return [
            self.effective_portal_pair(self.world.portal_set_by_id[pid])
            for pid, rec in self.portal_sets.items()
            if rec.status == 'active'
        ]

    def locked_portal_sets(self) -> List[PortalPair]:
        """返回当前绑定机关尚未激活的电梯/传送门列表（按当前有效方向输出）。"""
        return [
            self.effective_portal_pair(self.world.portal_set_by_id[pid])
            for pid, rec in self.portal_sets.items()
            if rec.status == 'locked'
        ]

    def alive_combat_stages(self) -> List[StageNode]:
        """返回当前已确认存活、未超失败上限的普通敌、Boss 及主线剧情交互点。"""
        out: List[StageNode] = []
        for st in self.world.stages:
            rec = self.stages[st.stage_id]
            if rec.status != 'alive' or rec.failures >= MAX_TARGET_FAILURES:
                continue
            if st.is_combat or (st.is_scenario and st.stage_type_name == 'main'):
                out.append(st)
        return out

    def stage_status_map(self) -> Dict[int, str]:
        """导出当前全部关卡的 6 态映射，供观测器执行状态感知匈牙利匹配与主场景敌环筛选。"""
        return {sid: rec.status for sid, rec in self.stages.items()}

    def mark_ex_encountered(
        self,
        squad_xyz: Optional[Sequence[float]],
        max_dist: float = 10.0,
        boost_radius: float = 7.5,
    ) -> Optional[StageNode]:
        """误触 EX 准备弹窗时，把小队附近最近的 EX 关卡恢复为 alive 并扩大其避让半径。"""
        if squad_xyz is None:
            return None
        sq = np.asarray(squad_xyz, dtype=np.float64)
        best: Optional[Tuple[float, StageNode]] = None
        for st in self.world.stages:
            if not st.is_ex:
                continue
            d = float(np.linalg.norm(np.asarray(st.pos, dtype=np.float64) - sq))
            if d <= max_dist and (best is None or d < best[0]):
                best = (d, st)
        if best is None:
            return None
        st = best[1]
        rec = self.stages[st.stage_id]
        rec.status = 'alive'
        rec.absent_confirm = 0
        rec.last_seen_tick = self.tick
        self.ex_avoid_boost[st.stage_id] = max(boost_radius, self.ex_avoid_boost.get(st.stage_id, 0.0))
        return st

    def ex_avoid_radius(self, default: float = 5.5) -> float:
        """返回当前寻路应使用的 EX 安全避让半径（有误触强化记录时自动放宽）。"""
        active_boosts = [
            rad for sid, rad in self.ex_avoid_boost.items()
            if sid in self.stages and self.stages[sid].status in ('unknown', 'alive', 'engaged')
        ]
        return max([default, *active_boosts]) if active_boosts else default

    def alive_ex_positions(self) -> List[Tuple[float, float, float]]:
        """返回可能已在场上的 EX 关卡 3D 坐标（已清或尚未刷出的 dormant 无需避让）。"""
        out = []
        for st in self.world.stages:
            if not st.is_ex:
                continue
            rec = self.stages[st.stage_id]
            if rec.status in ('unknown', 'alive', 'engaged'):
                out.append(st.pos)
        return out

    def boss_ready(self) -> bool:
        """没有可处理的存活普通敌人或主线剧情点时放行 Boss。"""
        return not any(st.category_name in ('normal', 'scenario') for st in self.alive_combat_stages())

    def unobserved_combat_stages(self) -> List[StageNode]:
        """返回预期已刷出但尚未观测的战斗与主线剧情关卡（跳过尚未唤醒的 dormant）。"""
        out = []
        for st in self.world.stages:
            if not (st.is_combat or (st.is_scenario and st.stage_type_name == 'main')):
                continue
            rec = self.stages[st.stage_id]
            if rec.status == 'unknown' and rec.failures < MAX_TARGET_FAILURES:
                out.append(st)
        out.sort(key=lambda s: (0 if s.stage_type_name == 'main' else 1, s.stage_id))
        return out

    def reopen_pending_for_recheck(self) -> List[StageNode]:
        """防提前 done 兜底：在关底 Boss 未确认清空前，按顺序重开未复核的 dormant/empty 主线关。

        每个关卡最多触发一次兜底复核（由 rechecked_empty 标记保证不死循环）。
        """
        bosses = [st for st in self.world.stages if st.is_boss]
        if bosses and all(self.stages[b.stage_id].status == 'cleared' for b in bosses):
            return []

        route = self.world.route

        def _order_key(st: StageNode) -> int:
            if route is not None and st.stage_id in route.stage_order:
                return route.stage_order[st.stage_id]
            return 10**6 + st.stage_id

        dormant_main = [
            st for st in self.world.stages
            if (st.is_boss or (st.stage_type_name == 'main' and (st.is_combat or st.is_scenario)))
            and self.stages[st.stage_id].status == 'dormant'
            and self.stages[st.stage_id].failures < MAX_TARGET_FAILURES
            and not self.stages[st.stage_id].rechecked_empty
        ]
        if dormant_main:
            dormant_main.sort(key=_order_key)
            first_parents = dormant_main[0].spawn_after_stage_ids
            batch = [st for st in dormant_main if st.spawn_after_stage_ids == first_parents]
            for st in batch:
                rec = self.stages[st.stage_id]
                rec.status = 'unknown'
                rec.absent_confirm = 0
                rec.rechecked_empty = True
                self.scouted_clusters.discard(st.stage_id)
            return batch

        max_cleared_order = -1
        for st in self.world.stages:
            if self.stages[st.stage_id].status == 'cleared' and st.stage_type_name == 'main':
                max_cleared_order = max(max_cleared_order, _order_key(st))
        if max_cleared_order < 0:
            return []

        empty_after = [
            st for st in self.world.stages
            if (st.is_boss or (st.stage_type_name == 'main' and (st.is_combat or st.is_scenario)))
            and self.stages[st.stage_id].status == 'empty'
            and self.stages[st.stage_id].failures < MAX_TARGET_FAILURES
            and not self.stages[st.stage_id].rechecked_empty
            and (_order_key(st) > max_cleared_order or st.is_boss)
        ]
        if not empty_after:
            return []
        empty_after.sort(key=_order_key)
        for st in empty_after:
            rec = self.stages[st.stage_id]
            rec.status = 'unknown'
            rec.absent_confirm = 0
            rec.rechecked_empty = True
            self.scouted_clusters.discard(st.stage_id)
        return empty_after

    def summary_text(self) -> str:
        alive_n = sum(1 for st in self.alive_combat_stages() if st.category_name in ('normal', 'scenario'))
        alive_b = sum(1 for st in self.alive_combat_stages() if st.is_boss)
        cleared = sum(1 for rec in self.stages.values() if rec.status in ('cleared', 'empty'))
        dormant = sum(1 for rec in self.stages.values() if rec.status == 'dormant')
        closed_d = sum(1 for rec in self.doors.values() if rec.status == 'closed')
        locked_p = sum(1 for rec in self.portal_sets.values() if rec.status == 'locked')
        extra = f'，未通电电梯 {locked_p}' if locked_p else ''
        return (
            f'第 {self.chapter} 章({self.difficulty.upper()}) 第 {self.tick} 拍：'
            f'存活目标 {alive_n}，Boss {alive_b}，已过/清 {cleared}/{len(self.stages)}，'
            f'未刷 {dormant}，未开门 {closed_d}{extra}'
        )
