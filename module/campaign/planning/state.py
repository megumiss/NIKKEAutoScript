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
COLLECTIBLE_BLOCKED_REASON = '受未开光幕门或单向电梯阻断，当前位置无法解锁'
# 阴性判定已清空需要连续观测到的有效帧数，避免单帧漏检把存活敌人误判为已清。
CLEAR_CONFIRM_FRAMES = 2
# 已确认存活的 Boss 图标更大且易受边缘遮挡，提高阴性清空门槛避免战前误判已清。
BOSS_CLEAR_CONFIRM_FRAMES = 4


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
    rechecked_empty: bool = False


@dataclass
class DoorRecord:
    """单扇光幕门的拓扑状态记录（由真值初态、踩机关与卡阻自愈驱动）。"""

    door_id: str
    status: str = 'closed'          # 'closed' | 'open'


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
    failures: int = 0


@dataclass
class ItemRecord:
    """单个野外收集品的动态状态记录。

    状态语义：
    - unknown：本轮尚未检查或仍待补漏；
    - confirmed：确定已收集（计数递增、拾取弹窗确认、章节进度满额核销或用户手动确认）；
    - likely_collected：可能已收集（小队精准到位且无收集提示或弹窗，疑似此前已拾取）；
    - blocked_ex：紧邻未清 EX 关卡多次触发弹窗而跳过；
    - unreachable：地形离网、局部定位失败（疑似旋转地形）、门/电梯不可达或连续导航失败。
    """

    item_id: str
    status: str = 'unknown'         # 'unknown' | 'confirmed' | 'likely_collected' | 'blocked_ex' | 'unreachable'
    failures: int = 0
    ex_hits: int = 0
    reason: str = ''
    manual: bool = False


# 收集品模式视觉辅助校准设施的置信度门槛（主线模式不启用视觉改写拓扑）
COLLECTIBLE_CURTAIN_CONFIRM_CONF = 0.65
COLLECTIBLE_TRIGGER_ON_CONFIRM_CONF = 0.72


class WorldState:
    """单章单难度的跨帧动态事实记忆。"""

    def __init__(self, world: ChapterWorld, purpose: str = 'story', clear_side_stages: Optional[bool] = None):
        self.world = world
        self.purpose = purpose  # 'story' | 'collectible' | 'cleanup'
        self.clear_side_stages = bool(purpose == 'cleanup' if clear_side_stages is None else clear_side_stages)
        self.chapter = world.chapter
        self.difficulty = world.difficulty
        self.tick = 0
        self.last_squad_xyz: Optional[Tuple[float, float, float]] = None
        # 收集品模式实时追踪本章小地图/章节列表进度，用于满额早停与实拾增量确认
        self.collectible_progress: Optional[Tuple[int, int]] = None
        # 补漏章节卡片给出的剩余目标数；None 表示卡片未识别，按全部未知目标处理
        self.cleanup_ex_remaining: Optional[int] = None
        self.cleanup_main_remaining: Optional[int] = None
        self.collectible_session_confirmed: int = 0
        self.collectible_target_delta: Optional[int] = None
        self.collectible_blocked_retried = False
        # 本章所有主线必经机关集合（仅收集品模式区分主线门与支线门时使用）
        self._main_route_triggers: Set[str] = set()
        if world.route is not None:
            for step in world.route.trigger_steps():
                if step.blocks_main:
                    self._main_route_triggers.add(step.id)
        if purpose == 'collectible' and world.squad_spawners and world.doors:
            bosses = [st for st in world.stages if st.is_boss]
            if bosses:
                sp0 = world.squad_spawners[0]
                boss_pos = bosses[-1].pos
                for tr in world.triggers:
                    if tr.id in self._main_route_triggers:
                        continue
                    tr_doors = [
                        world.door_by_id[did]
                        for did in world.doors_by_trigger.get(tr.id, ())
                        if did in world.door_by_id
                        and not world.door_by_id[did].repeatable
                        and world.door_by_id[did].start_state == 0
                    ]
                    if tr_doors and not world.navmesh.can_reach(
                        sp0, boss_pos, closed_doors=tr_doors, portal_pairs=world.portal_sets
                    ):
                        self._main_route_triggers.add(tr.id)
        self._initial_portal_sync_done: bool = False
        self._physically_used_portals: Set[str] = set()
        self._portal_probe_attempts: Set[Tuple[str, bool]] = set()
        self._confirmed_closed_doors: Set[str] = set()

        self.stages: Dict[int, StageRecord] = {
            st.stage_id: StageRecord(
                stage_id=st.stage_id,
                # 已通关章节补漏时后波关卡可能已在场上，全部标为待观测；收集品模式至少提前防护 EX
                status=(
                    'empty'
                    if purpose == 'cleanup' and st.is_boss
                    else 'unknown'
                    if st.awake_load or purpose == 'cleanup' or (purpose == 'collectible' and st.is_ex)
                    else 'dormant'
                ),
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
        self.scouted_stages: Set[int] = set()
        # 展开小地图因跨度超限或视角抵边暂未覆盖的关卡，跨传送门/电梯后自动清除以允许近距重扫
        self.pan_unreachable_scout_stages: Set[int] = set()
        # 误触 EX 准备弹窗后记录的强化避让半径（stage_id -> radius），防止路线反复擦边弹窗
        self.ex_avoid_boost: Dict[int, float] = {}

        # 基于 NavMesh 精确 BFS 计算各三角面与机关所属拓扑分区，供贴门定位与中途接手自动同步
        start_pos = (
            world.squad_spawners[0]
            if world.squad_spawners
            else (world.stages[0].pos if world.stages else None)
        )
        if start_pos is not None:
            self._tri_zones, _ = world.navmesh.compute_tri_zones(
                start_pos, world.doors, world.triggers, world.portal_sets
            )
        else:
            self._tri_zones = {}

        # 所有机关分区与 _tri_zones 严格同源（均出自 NavMesh BFS），禁止混用静态路线 zone 编号导致跨门误解锁
        self._trigger_zones: Dict[str, int] = {}
        for tr in world.triggers:
            ti = world.navmesh.locate_triangle(tr.pos)
            self._trigger_zones[tr.id] = self._tri_zones.get(ti, 0)
        self._highest_squad_zone: int = 0
        # 仅记录本会话中由小队脚下 3D 坐标确认踩实的机关，供门旁卡阻自愈优先区分“实踩开门”与“跨区推断开门”
        self._activated_triggers: Set[str] = set()

    @property
    def highest_squad_zone(self) -> int:
        """返回小队已抵达过的最高拓扑分区编号。"""
        return self._highest_squad_zone

    def set_cleanup_progress(self, info: dict) -> None:
        """记录补漏卡片中的 EX 与主线剩余数量，供侦察达到发现数量后停止对应类别。

        任一完成数或总数缺失时仅将该类别置为未知，不影响另一类；数值下限为零，
        防止跨页 OCR 抖动产生负剩余量。自动 EX 关闭时 EX 剩余量直接记为零。
        此信息只用于补漏，不改变收集品状态。
        """
        def remaining(done, total):
            if done is None or total is None:
                return None
            return max(0, int(total) - int(done))

        self.cleanup_ex_remaining = (
            remaining(info.get('ex_done'), info.get('ex_total')) if self.clear_side_stages else 0
        )
        self.cleanup_main_remaining = remaining(info.get('stage_done'), info.get('stage_total'))

    def trigger_zone(self, trigger_id: str) -> int:
        """返回机关所在 NavMesh 拓扑分区编号（与 squad_zone / highest_squad_zone 同源）。"""
        return self._trigger_zones.get(trigger_id, 0)

    def is_door_physically_opened(self, door_id: str) -> bool:
        """判断指定光幕门是否已有任一绑定机关在本会话中被小队实际踩实。"""
        dobj = self.world.door_by_id.get(door_id)
        if dobj is None or not dobj.bind_trigger_ids:
            return False
        return any(tid in self._activated_triggers for tid in dobj.bind_trigger_ids)

    def squad_zone(self, squad_xyz: Sequence[float]) -> int:
        """按小队当前所处 NavMesh 三角面返回精确拓扑分区编号（隔墙/贴门绝不误判高分区）。"""
        ti = self.world.navmesh.locate_triangle(squad_xyz)
        if ti < 0:
            projected = self.world.navmesh.project_to_walkable(squad_xyz, max_dist=4.5)
            if projected is not None:
                ti = self.world.navmesh.locate_triangle(projected)
        if ti >= 0 and ti in self._tri_zones:
            zone = self._tri_zones[ti]
            # 狭长跨门三角面覆盖关门两侧，单靠三角索引可能读到门后高分区，禁止凭此推高分区
            if zone > self._highest_squad_zone and self.world.navmesh.is_tri_straddling_doors(
                ti, self.blocking_doors()
            ):
                return self._highest_squad_zone
            return zone
        return self._highest_squad_zone

    def _infer_initial_flip_portals(self, squad_xyz: Sequence[float]) -> None:
        """首次定位若小队已位于单向翻转电梯（portal_type=1）的桥接对侧，反推对应电梯已翻转。

        玩家推完主线后小队常停在 Boss 岛（即翻转电梯 exit 侧），此时游戏内桥接电梯已处于
        exit->enter 方向；若不反推初始朝向，小队不在电梯视野内时会被误判无法返回前半张图。
        仅对“不经过该电梯则无法从出生点到达当前位置”的拓扑必经翻转电梯执行一次反推。
        """
        if self._initial_portal_sync_done:
            return
        self._initial_portal_sync_done = True
        if not self.world.squad_spawners:
            return
        flip_portals = [ps for ps in self.world.portal_sets if ps.portal_type == 1]
        if not flip_portals:
            return
        routing_sq = squad_xyz
        if self.world.navmesh.locate_triangle(routing_sq) < 0:
            projected = self.world.navmesh.project_to_walkable(routing_sq, max_dist=4.5)
            if projected is None:
                return
            routing_sq = projected
        spawn = self.world.squad_spawners[0]
        if not self.world.navmesh.can_reach(spawn, routing_sq, closed_doors=(), portal_pairs=self.world.portal_sets):
            return
        if self.world.navmesh.can_reach(routing_sq, spawn, closed_doors=(), portal_pairs=self.world.portal_sets):
            return
        for ps in flip_portals:
            if ps.id in self._physically_used_portals:
                continue
            prec = self.portal_sets.get(ps.id)
            if prec is None or prec.reversed:
                continue
            others = [p for p in self.world.portal_sets if p.id != ps.id]
            if not self.world.navmesh.can_reach(spawn, routing_sq, closed_doors=(), portal_pairs=others):
                prec.reversed = True
                self.collectible_blocked_retried = False

    def sync_facilities_for_squad(self, squad_xyz: Sequence[float]) -> List[str]:
        """中途接手或跨区后自动同步：小队已身处更高分区时，将前置分区的非重复门/电梯标为已解锁。

        收集品模式下不凭高分区盲猜支线门（`blocks_main=False`）已开，避免玩家主线通关时
        从未踩过的支线机关门被误判为开启；仅放行主线必经门，支线门交由视觉观测与门旁卡阻自愈处理。
        """
        self._infer_initial_flip_portals(squad_xyz)
        cur_zone = self.squad_zone(squad_xyz)
        if cur_zone <= self._highest_squad_zone:
            return []
        self._highest_squad_zone = cur_zone
        self.collectible_blocked_retried = False
        unlocked: List[str] = []
        for tr in self.world.triggers:
            if self._trigger_zones.get(tr.id, 0) >= cur_zone:
                continue
            door_ids = self.world.doors_by_trigger.get(tr.id, ())
            portal_ids = self.world.portals_by_trigger.get(tr.id, ())
            # 可重复互斥门（如 Ch16 Door_D_1/D_2）不凭分区硬猜朝向，交给门旁卡阻自愈处理
            if any(self.world.door_by_id[did].repeatable for did in door_ids if did in self.world.door_by_id):
                continue
            # 收集品模式下，玩家可能只推过主线而未开支线门；若静态路线存在主线标注，仅乐观解锁主线必经机关
            if self.purpose == 'collectible' and self._main_route_triggers and tr.id not in self._main_route_triggers:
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
                self.scouted_stages.discard(child_sid)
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

    def _sync_route_facilities_from_progress(self) -> None:
        """按主线通关位置和小队当前位置恢复必经永久门与机关电梯。

        分别分析出生点到静态路线最后一个非 Boss 主线关、以及到小队当前位置的阻断设施；
        主线历史使用原生电梯初始方向，当前位置使用实测当前方向，不能用当前方向反推历史。
        主线已通证明主线必经设施已解锁，小队进入支线区域同样证明其必经永久门曾开启。
        与两条路径无关的门、可重复翻转门及暂避电梯均不参与；普通推图仍逐步踩机关解锁。
        """
        route = self.world.route
        if self.purpose not in ('cleanup', 'collectible') or route is None or not self.world.squad_spawners:
            return
        main_stages = [
            stage for stage in self.world.stages
            if stage.stage_type_name == 'main' and not stage.is_boss
        ]
        if not main_stages:
            return
        frontier_stage = max(
            main_stages,
            key=lambda stage: route.stage_order.get(stage.stage_id, stage.stage_id),
        )

        targets = [(frontier_stage.pos, True)]
        if self.last_squad_xyz is not None:
            targets.append((self.last_squad_xyz, False))
        closed_doors = self.blocking_doors()
        doors = []
        portals = []
        for target, historical in targets:
            if historical:
                all_portals = list(self.world.portal_sets)
                active_portals = [pair for pair in all_portals if not pair.bind_trigger_ids]
            else:
                all_portals = self.all_effective_portal_sets()
                active_portals = self.active_portal_sets()
            target_doors, target_portals = self.world.navmesh.find_blocking_facilities(
                self.world.squad_spawners[0],
                target,
                closed_doors,
                all_portal_sets=all_portals,
                active_portal_sets=active_portals,
            )
            doors.extend(target_doors)
            portals.extend(target_portals)
        changed = False
        affected_triggers: Set[str] = set()
        for door in doors:
            if door.repeatable or door.id in self._confirmed_closed_doors:
                continue
            rec = self.doors.get(door.id)
            if rec is not None and rec.status == 'closed':
                rec.status = 'open'
                affected_triggers.update(door.bind_trigger_ids)
                changed = True
        for pair in portals:
            rec = self.portal_sets.get(pair.id)
            if rec is not None and rec.status == 'locked':
                rec.status = 'active'
                affected_triggers.update(pair.bind_trigger_ids)
                changed = True
        if changed:
            for trigger_id in affected_triggers:
                trigger = self.triggers.get(trigger_id)
                if trigger is not None:
                    trigger.status = 'on'
            self.collectible_blocked_retried = False

    def _sync_collectible_visual_facilities(self, obs: FrameObservation) -> None:
        """收集品模式下利用高置信度主场景视觉检测校准未知初始态的光幕门与支线机关。

        仅在 purpose == 'collectible' 且存在可信主场景观测时调用，不改动主线推图模式既有契约：
        - 检到高置信度能量幕且门当前标为 open（且非本会话实踩开启）-> 标回 closed；
        - 检到高置信度已激活地面机关 -> 同步解锁其绑定的非重复门/电梯。
        """
        if self.purpose != 'collectible' or obs.minimap_mode != 'compact':
            return

        for d_obs in obs.doors:
            if d_obs.state != 'closed' or d_obs.confidence < COLLECTIBLE_CURTAIN_CONFIRM_CONF:
                continue
            drec = self.doors.get(d_obs.door_id)
            if drec is not None and drec.status == 'open' and not self.is_door_physically_opened(d_obs.door_id):
                self.mark_door_closed(d_obs.door_id)

        for t_obs in obs.triggers:
            if t_obs.state != 'on' or t_obs.confidence < COLLECTIBLE_TRIGGER_ON_CONFIRM_CONF:
                continue
            trec = self.triggers.get(t_obs.trigger_id)
            if trec is None or trec.status == 'on':
                continue
            door_ids = self.world.doors_by_trigger.get(t_obs.trigger_id, ())
            if any(self.world.door_by_id[did].repeatable for did in door_ids if did in self.world.door_by_id):
                continue
            trec.status = 'on'
            unlocked_any = False
            for did in door_ids:
                drec = self.doors.get(did)
                if drec is not None and drec.status == 'closed':
                    drec.status = 'open'
                    self._confirmed_closed_doors.discard(did)
                    unlocked_any = True
            for pid in self.world.portals_by_trigger.get(t_obs.trigger_id, ()):
                prec = self.portal_sets.get(pid)
                if prec is not None and prec.status == 'locked':
                    prec.status = 'active'
                    unlocked_any = True
            if unlocked_any:
                self.collectible_blocked_retried = False

    def update(self, obs: FrameObservation) -> None:
        """并入单帧 3D 观测，更新关卡、设施、小队拓扑分区及收集品状态。"""
        self.tick += 1
        if not obs.accepted:
            return

        if obs.squad_xyz is not None:
            self.last_squad_xyz = obs.squad_xyz
            self.sync_facilities_for_squad(obs.squad_xyz)

        self._sync_collectible_visual_facilities(obs)

        # 1. 更新小地图检出的存活敌人（阳性证据）
        seen_stage_ids: Set[int] = set()
        for enemy in obs.enemies:
            if enemy.stage_id is not None and enemy.stage_id in self.stages:
                seen_stage_ids.add(enemy.stage_id)
                rec = self.stages[enemy.stage_id]
                was_alive = rec.status == 'alive'
                rec.status = 'alive'
                rec.last_seen_tick = self.tick
                rec.absent_confirm = 0
                if not was_alive:
                    self._sync_ancestors_on_alive(enemy.stage_id)

        # 2. 更新落在小地图可靠视野内却未检出的已知关卡（dormant 跳过，unknown -> empty，alive/engaged -> cleared）
        for sid in obs.visible_stage_ids:
            if sid in seen_stage_ids:
                continue
            rec = self.stages.get(sid)
            if rec is None or rec.status in ('dormant', 'cleared', 'empty'):
                continue
            st_node = self.world.stage_by_id.get(sid)
            if rec.status == 'engaged':
                needed = 1
            elif rec.status == 'alive' and st_node is not None and st_node.is_boss:
                needed = BOSS_CLEAR_CONFIRM_FRAMES
            else:
                needed = CLEAR_CONFIRM_FRAMES
            rec.absent_confirm += 1
            if rec.absent_confirm >= needed:
                if rec.status in ('alive', 'engaged'):
                    rec.status = 'cleared'
                    self._wake_children(sid, from_combat_clear=True)
                else:
                    rec.status = 'empty'
                    self._wake_children(sid, from_combat_clear=False)

        self._sync_route_facilities_from_progress()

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
        self._activated_triggers.add(trigger_id)
        rec = self.triggers.get(trigger_id)
        if rec is not None:
            rec.status = 'on'
            rec.failures = 0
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
                self._confirmed_closed_doors.discard(door_id)
                affected.append(f'{dobj.game_object}:open')
        for portal_id in self.world.portals_by_trigger.get(trigger_id, ()):
            prec = self.portal_sets.get(portal_id)
            pobj = self.world.portal_set_by_id.get(portal_id)
            if prec is not None:
                prec.status = 'active'
                if pobj is not None:
                    affected.append(f'{pobj.game_object}:active')
        if affected:
            self.collectible_blocked_retried = False
        for sid, srec in self.stages.items():
            if srec.status == 'unknown':
                self.scouted_stages.discard(sid)
        return affected

    def mark_door_closed(self, door_id: str) -> bool:
        """门旁卡阻几何自愈：将疑似仍关闭的门重新标回 closed 并允许重踩其绑定机关。"""
        drec = self.doors.get(door_id)
        dobj = self.world.door_by_id.get(door_id)
        if drec is None or dobj is None:
            return False
        drec.status = 'closed'
        self._confirmed_closed_doors.add(door_id)
        for tid in dobj.bind_trigger_ids:
            self._activated_triggers.discard(tid)
            trec = self.triggers.get(tid)
            if trec is not None:
                trec.status = 'unknown'
                trec.failures = 0
        return True

    def mark_stage_scout_unreachable(self, stage_id: int):
        """标记展开小地图在当前区域无法拖屏覆盖的关卡，避免反复开关小地图死循环。

        关卡会同步加入 scouted_stages 与 pan_unreachable_scout_stages；待小队通过传送门或电梯进入新区域后，
        `mark_portal_used()` 会自动清除该暂跳标记，允许在新区域重新侦察。
        """
        self.scouted_stages.add(stage_id)
        self.pan_unreachable_scout_stages.add(stage_id)

    def mark_portal_used(self, portal_set_id: str, used_reversed: Optional[bool] = None) -> bool:
        """确认实际跃迁后清除暂跳标记，并按真实入口方向更新单向电梯。

        used_reversed 为本次实际使用的方向；缺失时兼容旧调用，直接翻转当前状态。
        """
        if self.pan_unreachable_scout_stages:
            self.scouted_stages.difference_update(self.pan_unreachable_scout_stages)
            self.pan_unreachable_scout_stages.clear()
        self._physically_used_portals.add(portal_set_id)
        self.collectible_blocked_retried = False
        pobj = self.world.portal_set_by_id.get(portal_set_id)
        prec = self.portal_sets.get(portal_set_id)
        if pobj is None or prec is None or pobj.portal_type != 1:
            return False
        prec.reversed = not prec.reversed if used_reversed is None else not used_reversed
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

    def mark_portal_stalled_flip(self, portal_set_id: str, used_reversed: Optional[bool] = None) -> bool:
        """记录单向电梯入口实测失败并切换到另一方向。

        used_reversed 指明刚失败的入口方向，供规划器避免重复检查同一入口；
        未提供时按当前记录方向翻转，保持既有调用行为。
        """
        pobj = self.world.portal_set_by_id.get(portal_set_id)
        prec = self.portal_sets.get(portal_set_id)
        if pobj is None or prec is None or pobj.portal_type != 1:
            return False
        attempted = prec.reversed if used_reversed is None else bool(used_reversed)
        self._portal_probe_attempts.add((portal_set_id, attempted))
        prec.reversed = not attempted
        return True

    def portal_probe_attempted(self, portal_set_id: str, used_reversed: bool) -> bool:
        """判断指定电梯的某一方向是否已经识别并实测失败。"""
        return (portal_set_id, bool(used_reversed)) in self._portal_probe_attempts

    def mark_trigger_failed(self, trigger_id: str):
        rec = self.triggers.get(trigger_id)
        if rec is not None:
            rec.failures += 1

    def hydrate_collectibles(self, saved_items: Dict[str, dict], *, retry_likely: bool = False) -> None:
        """从持久化存储水合本章已确定收集或用户手动确认的点位，避免重复往返已收集目标。

        默认仅跳过已确认（confirmed）点位；若 retry_likely 为 False 且章节内已有 likely_collected
        记录，本轮仅在仍有未查点或尚未满额时按需复查。
        """
        for item_id, rec in self.items.items():
            saved = saved_items.get(item_id)
            if not isinstance(saved, dict):
                continue
            status = str(saved.get('status') or 'uncollected')
            manual = bool(saved.get('manual', False))
            reason = str(saved.get('reason') or '')
            if status in ('confirmed', 'collected'):
                rec.status = 'confirmed'
                rec.reason = reason
                rec.manual = manual
            elif status == 'likely_collected' and not retry_likely:
                rec.status = 'likely_collected'
                rec.reason = reason
                rec.manual = manual

    def record_collectible_progress(self, collected: int, total: int) -> None:
        """同步本章最新读取到的收集品进度，并初始化本轮仍需补齐的剩余缺口。"""
        if total <= 0 or collected < 0 or collected > total:
            return
        prev = self.collectible_progress
        self.collectible_progress = (int(collected), int(total))
        if prev is None and self.collectible_target_delta is None:
            self.collectible_target_delta = max(0, int(total) - int(collected))

    def is_collectible_chapter_satisfied(self) -> bool:
        """判断本章收集品是否已达满额或已完成本轮应补缺口（允许提前结束本章）。"""
        if self.collectible_progress is not None:
            done, total = self.collectible_progress
            if total > 0 and done >= total:
                return True
        if self.collectible_target_delta is not None and self.collectible_target_delta >= 0:
            if self.collectible_session_confirmed >= self.collectible_target_delta:
                return True
        return False

    def mark_item_status(self, item_id: str, status: str, reason: str = '', *, confirmed_now: bool = False):
        """显式设置收集品动态状态与原因，并在本次实拾确认时累加本轮实拾计数。"""
        rec = self.items.get(item_id)
        if rec is None:
            return
        if status == 'collected':
            status = 'confirmed'
        elif status == 'skipped':
            status = 'unreachable'
        was_confirmed = rec.status == 'confirmed'
        rec.status = status
        if reason:
            rec.reason = reason
        if status == 'confirmed' and confirmed_now and not was_confirmed:
            self.collectible_session_confirmed += 1

    def mark_item_collected(self, item_id: str, reason: str = '已确认拾取', *, confirmed_now: bool = True):
        """兼容接口：将收集品标为确定已收集（confirmed）。"""
        self.mark_item_status(item_id, 'confirmed', reason, confirmed_now=confirmed_now)

    def mark_item_likely_collected(self, item_id: str, reason: str = '已到位无收集提示，疑似此前已收集'):
        """将已精准到位但无光点与弹窗的收集品标为可能已收集（likely_collected）。"""
        self.mark_item_status(item_id, 'likely_collected', reason)

    def mark_item_ex_hit(self, item_id: str, ex_label: str = '', max_hits: int = 3) -> bool:
        """记录靠近收集品时误触 EX 弹窗次数；达到上限后标记 blocked_ex 并返回 True。"""
        rec = self.items.get(item_id)
        if rec is None:
            return False
        rec.ex_hits += 1
        if rec.ex_hits >= max_hits:
            suffix = f'（{ex_label}）' if ex_label else ''
            rec.status = 'blocked_ex'
            rec.reason = f'紧邻未清 EX 关卡{suffix}，连续触发弹窗已跳过'
            return True
        return False

    def mark_item_blocked(self, item_id: str, reason: str = COLLECTIBLE_BLOCKED_REASON):
        """记录收集品在当前位置暂时无路可达，但不累计导航失败或改变未收集状态。

        仅用于规划器无法找到通路或解锁机关的分支；转场、电梯换向或一次补规划后仍可重新选择该点。
        实际执行导航后的失败仍由 `mark_item_failed` 计数，避免原地不可达被误写成永久失败。
        """
        rec = self.items.get(item_id)
        if rec is None or rec.status != 'unknown':
            return
        rec.reason = reason

    def mark_item_failed(self, item_id: str, reason: str = '导航到达失败', *, immediate: bool = False):
        """累加收集品失败计数，超限或显式不可达时标为 unreachable。"""
        rec = self.items.get(item_id)
        if rec is None:
            return
        rec.failures += 1
        if reason:
            rec.reason = reason
        if immediate or rec.failures >= MAX_TARGET_FAILURES:
            rec.status = 'unreachable'

    def confirmed_item_count(self) -> int:
        """返回本章已确定收集（confirmed）的点位数量。"""
        return sum(1 for rec in self.items.values() if rec.status == 'confirmed')

    def can_be_likely_collected(self) -> bool:
        """结合小地图已收集计数判断本章是否仍存在“此前已收集”的未解释配额。

        当已确认数（confirmed）已达到或超过小地图已收计数时，剩余未确认点位在数学上
        不可能已被提前收集，禁止再标为 `likely_collected`。
        """
        if self.collectible_progress is None:
            return True
        done, _ = self.collectible_progress
        return self.confirmed_item_count() < int(done)

    def reconcile_likely_collectibles(self) -> int:
        """当已确认数已等于小地图已收计数且本章未满时，将不可能为“此前已收”的 likely_collected 改为 unreachable。"""
        if self.collectible_progress is None:
            return 0
        done, total = self.collectible_progress
        if total <= 0 or done >= total or self.confirmed_item_count() < done:
            return 0
        changed = 0
        for rec in self.items.values():
            if rec.status == 'likely_collected' and not rec.manual:
                rec.status = 'unreachable'
                rec.reason = f'本章计数 {done}/{total} 表明该点位尚未收集，但到位后未触发拾取提示'
                changed += 1
        return changed

    def allow_blocked_collectible_replan(self) -> int:
        """允许本章暂时受阻的未收集点进行一次额外规划，并返回参与重规划的点位数。

        每个连续场景最多放行一次，防止无路线时反复结束并重进章节；转场、跨区、机关解锁或
        电梯换向后会重置该额度。这里只处理仍为 `unknown` 的点位，实际导航失败形成的 `unreachable` 不重开。
        """
        if self.collectible_blocked_retried:
            return 0
        count = 0
        for rec in self.items.values():
            if rec.status == 'unknown' and rec.reason == COLLECTIBLE_BLOCKED_REASON:
                rec.reason = ''
                count += 1
        if count:
            self.collectible_blocked_retried = True
        return count

    def reopen_likely_collectibles(self) -> int:
        """当本章进度仍未满且已无未查点位时，重开一轮历史 likely_collected 点位进行复核。"""
        count = 0
        for rec in self.items.values():
            if rec.status == 'likely_collected' and not rec.manual and rec.failures < MAX_TARGET_FAILURES:
                rec.status = 'unknown'
                count += 1
        return count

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

    def alive_combat_stages(self) -> List[StageNode]:
        """返回当前已确认存活的可处理关卡；自动 EX 开启时包含 EX，否则维持 EX 规避。"""
        out: List[StageNode] = []
        for st in self.world.stages:
            rec = self.stages[st.stage_id]
            if rec.status != 'alive' or rec.failures >= MAX_TARGET_FAILURES:
                continue
            if self.purpose == 'cleanup' and st.is_boss:
                continue
            if (
                st.is_combat
                or (self.clear_side_stages and st.is_ex)
                or (st.is_scenario and st.stage_type_name == 'main')
            ):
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
        prev = self.ex_avoid_boost.get(st.stage_id, 0.0)
        # 每次重复误触同一 EX 渐进放宽避让半径（7.5 -> 8.5 -> 9.5），推动外缘绕行拐点继续外移
        next_radius = min(9.5, max(boost_radius, prev + 1.0)) if prev > 0.0 else boost_radius
        self.ex_avoid_boost[st.stage_id] = next_radius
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
        """返回预期已刷出但尚未观测的目标；补漏包含全部支线小怪，自动 EX 开启时另包含 EX。"""
        out = []
        for st in self.world.stages:
            if self.purpose == 'cleanup' and st.is_boss:
                continue
            if not (
                st.is_combat
                or (self.clear_side_stages and st.is_ex)
                or (st.is_scenario and st.stage_type_name == 'main')
            ):
                continue
            rec = self.stages[st.stage_id]
            if rec.status == 'unknown' and rec.failures < MAX_TARGET_FAILURES:
                out.append(st)
        out.sort(key=lambda s: (0 if s.stage_type_name == 'main' else 1, s.stage_id))
        return out

    def reopen_pending_for_recheck(self) -> List[StageNode]:
        """防提前 done 兜底：在关底 Boss 未确认清空前，按顺序重开未复核的 dormant/empty 主线关。

        每个关卡最多触发一次兜底复核（由 rechecked_empty 标记保证不死循环）。
        补漏以主线 Boss 已清为前提，不重开 Boss 或围绕 Boss 状态推回主线关卡。
        """
        if self.purpose == 'cleanup':
            return []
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
                self.scouted_stages.discard(st.stage_id)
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
            self.scouted_stages.discard(st.stage_id)
        return empty_after

    def summary_text(self) -> str:
        if self.purpose == 'collectible':
            confirmed = sum(1 for rec in self.items.values() if rec.status == 'confirmed')
            likely = sum(1 for rec in self.items.values() if rec.status == 'likely_collected')
            ex_blk = sum(1 for rec in self.items.values() if rec.status == 'blocked_ex')
            unreach = sum(1 for rec in self.items.values() if rec.status == 'unreachable')
            prog = f'，进度 {self.collectible_progress[0]}/{self.collectible_progress[1]}' if self.collectible_progress else ''
            return (
                f'第 {self.chapter} 章({self.difficulty.upper()}) 收集品第 {self.tick} 拍：'
                f'确认 {confirmed}，可能 {likely}，EX阻挡 {ex_blk}，不可达 {unreach}/{len(self.items)}{prog}'
            )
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
