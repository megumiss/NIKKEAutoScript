"""基于游戏权威真值 ID 的 3D 推图运行状态机（WorldState）。

彻底取消旧 2D 体系的像素距离合并（ENEMY_MERGE_RADIUS / CURTAIN_MATCH_RADIUS）：
所有关卡、光幕门、地面机关与遗物均按游戏内唯一 ID 建索引，跨帧只追踪它们的动态状态
（alive/cleared/failed、open/closed、off/on、observed）。换章或换难度时新建实例。
"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Set, Tuple

import numpy as np

from module.campaign.vision.observer import FrameObservation
from module.campaign.world.schema import ChapterWorld, DoorObj, StageNode

# 同一目标连续失败达该次数后本轮跳过，防止原地死循环。
MAX_TARGET_FAILURES = 3
# 阴性判定已清空需要连续观测到的有效帧数，避免单帧漏检把存活敌人误判为已清。
CLEAR_CONFIRM_FRAMES = 2
# 已确认关闭的光幕门需要连续阴性未见光幕的帧数，防止被敌人特效/红光柱遮挡单帧误翻为已开。
DOOR_OPEN_CONFIRM_FRAMES = 4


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
    """单扇光幕门的动态状态记录。"""

    door_id: str
    status: str = 'unknown'         # 'unknown' | 'closed' | 'open'
    last_seen_tick: int = 0
    confidence: float = 0.0
    open_confirm: int = 0


@dataclass
class TriggerRecord:
    """单个地面机关的动态状态记录。"""

    trigger_id: str
    status: str = 'unknown'         # 'unknown' | 'off' | 'on'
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
        self.doors: Dict[str, DoorRecord] = {
            d.id: DoorRecord(door_id=d.id) for d in world.doors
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

    def _wake_children(self, parent_sid: int, *, from_combat_clear: bool) -> List[str]:
        """前置关卡确认已清或为空后，按场景原生 _spawnObjectsFromDead 依赖链唤醒下游波次关卡。"""
        spawned: List[str] = []
        for child_sid in self.world.spawns_by_stage.get(parent_sid, ()):
            child_node = self.world.stage_by_id.get(child_sid)
            child_rec = self.stages.get(child_sid)
            if child_node is None or child_rec is None:
                continue
            # 多前置时要求所有前置均已 cleared 或 empty 才唤醒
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
        """并入单帧 3D 观测，返回本帧状态变更摘要供日志输出。"""
        self.tick += 1
        changes: Dict[str, object] = {}
        if not obs.accepted:
            self.unlocated_ticks += 1
            return {'skipped': 'localization'}

        self.unlocated_ticks = 0
        if obs.squad_xyz is not None:
            self.last_squad_xyz = obs.squad_xyz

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
            # 刚交战/交互过的点只需 1 帧无标志即确认已清；其他点需连续 CLEAR_CONFIRM_FRAMES 帧确认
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

        # 3. 先更新主场景地面机关状态：若机关确认处于 off，同步将尚未探明的绑定门记为 closed
        triggers_on: List[str] = []
        doors_closed: List[str] = []
        doors_opened: List[str] = []
        for tob in obs.triggers:
            rec = self.triggers.get(tob.trigger_id)
            if rec is None:
                continue
            prev = rec.status
            rec.status = tob.state
            rec.last_seen_tick = self.tick
            if tob.state == 'on' and prev != 'on':
                triggers_on.append(tob.game_object)
            elif tob.state == 'off':
                for did in self.world.doors_by_trigger.get(tob.trigger_id, ()):
                    drec = self.doors.get(did)
                    if drec is not None and drec.status == 'unknown':
                        drec.status = 'closed'
                        drec.open_confirm = 0
                        dobj = self.world.door_by_id.get(did)
                        if dobj is not None:
                            doors_closed.append(dobj.game_object)
        if triggers_on:
            changes['triggers_on'] = triggers_on

        # 4. 更新主场景正向投屏关联的光幕门状态（对 closed -> open 做多帧确认与绑定机关交叉校验）
        for dob in obs.doors:
            rec = self.doors.get(dob.door_id)
            if rec is None:
                continue
            prev = rec.status
            rec.last_seen_tick = self.tick
            if dob.state == 'closed':
                rec.status = 'closed'
                rec.confidence = dob.confidence
                rec.open_confirm = 0
                if prev != 'closed':
                    doors_closed.append(dob.game_object)
            else:
                # 若该门绑定的任意机关仍明确处于 off 状态，禁止仅凭未检到光幕（如被红光柱遮挡）误翻为 open
                dobj = self.world.door_by_id.get(dob.door_id)
                bound_still_off = bool(
                    dobj is not None
                    and any(
                        self.triggers.get(tid) is not None and self.triggers[tid].status == 'off'
                        for tid in dobj.bind_trigger_ids
                    )
                )
                if bound_still_off:
                    rec.open_confirm = 0
                    continue
                if prev == 'closed':
                    rec.open_confirm += 1
                    if rec.open_confirm >= DOOR_OPEN_CONFIRM_FRAMES:
                        rec.status = 'open'
                        rec.confidence = dob.confidence
                        rec.open_confirm = 0
                        doors_opened.append(dob.game_object)
                else:
                    rec.status = 'open'
                    rec.confidence = dob.confidence
                    rec.open_confirm = 0
        if doors_closed:
            changes['doors_closed'] = doors_closed
        if doors_opened:
            changes['doors_opened'] = doors_opened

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

    def mark_trigger_activated(self, trigger_id: str):
        rec = self.triggers.get(trigger_id)
        if rec is not None:
            rec.status = 'on'
        # 若该机关绑定了门，将对应门状态重置为 unknown 并允许重新侦察尚未确认的后续关卡
        for door_id in self.world.doors_by_trigger.get(trigger_id, ()):
            drec = self.doors.get(door_id)
            if drec is not None and drec.status == 'closed':
                drec.status = 'unknown'
        for sid, srec in self.stages.items():
            if srec.status == 'unknown':
                self.scouted_clusters.discard(sid)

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
        """返回当前已知处于关闭挡路态的光幕门对象列表（仅已确认 closed 的门才阻断寻路）。"""
        return [
            self.world.door_by_id[did]
            for did, rec in self.doors.items()
            if rec.status == 'closed'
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

        # 1. 若仍有主线/Boss 停留在 dormant（例如极端漏匹配导致前置未传播），放开当前最靠前的一批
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

        # 2. 若本轮已实打实清过怪且关底 Boss 未 cleared，对排在最高已清进度之后的 empty 主线/Boss 做一次定向复核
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
        return (
            f'第 {self.chapter} 章({self.difficulty.upper()}) 第 {self.tick} 拍：'
            f'存活目标 {alive_n}，Boss {alive_b}，已过/清 {cleared}/{len(self.stages)}，'
            f'未刷 {dormant}，挡路光幕 {closed_d}'
        )
