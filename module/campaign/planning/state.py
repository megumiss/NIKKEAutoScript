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
    """单个游戏关卡的动态状态记录。"""

    stage_id: int
    status: str = 'unknown'         # 'unknown' | 'alive' | 'cleared' | 'engaged'
    last_seen_tick: int = 0
    absent_confirm: int = 0
    failures: int = 0
    confidence: float = 0.0
    observed_xyz: Optional[Tuple[float, float, float]] = None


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
            st.stage_id: StageRecord(stage_id=st.stage_id) for st in world.stages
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
                else:
                    refreshed += 1
            else:
                key = f'{enemy.kind}_{int(round(enemy.world_xyz[0] / 3.0))}_{int(round(enemy.world_xyz[2] / 3.0))}'
                self.unmatched_enemies[key] = (enemy.kind, enemy.world_xyz, self.tick)

        if added_enemies:
            changes['enemies_added'] = added_enemies
        if refreshed:
            changes['enemies_refreshed'] = refreshed

        # 2. 更新落在小地图可靠视野内却未检出的已知关卡（阴性确认已清空）
        cleared_names: List[str] = []
        for sid in obs.visible_stage_ids:
            self.observed_stage_ids.add(sid)
            if sid in seen_stage_ids:
                continue
            rec = self.stages.get(sid)
            if rec is None or rec.status == 'cleared':
                continue
            node = self.world.stage_by_id[sid]
            # 刚交战/交互过的点只需 1 帧无标志即确认已清；未观测点需连续 CLEAR_CONFIRM_FRAMES 帧确认
            needed = 1 if rec.status == 'engaged' else CLEAR_CONFIRM_FRAMES
            rec.absent_confirm += 1
            if rec.absent_confirm >= needed:
                if rec.status in ('alive', 'engaged'):
                    cleared_names.append(node.game_object)
                rec.status = 'cleared'
        if cleared_names:
            changes['enemies_cleared'] = cleared_names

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

    def mark_stage_cleared(self, stage_id: int):
        rec = self.stages.get(stage_id)
        if rec is not None:
            rec.status = 'cleared'

    def mark_stage_failed(self, stage_id: int):
        rec = self.stages.get(stage_id)
        if rec is not None:
            rec.failures += 1

    def mark_trigger_activated(self, trigger_id: str):
        rec = self.triggers.get(trigger_id)
        if rec is not None:
            rec.status = 'on'
        # 若该机关绑定了门，将对应门状态重置为 unknown 以触发过门前复核（或已开）
        for door_id in self.world.doors_by_trigger.get(trigger_id, ()):
            drec = self.doors.get(door_id)
            if drec is not None and drec.status == 'closed':
                drec.status = 'unknown'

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
        """返回已知存活 EX 关卡的 3D 坐标，供 NavMesh 避让惩罚使用。"""
        out = []
        for st in self.world.stages:
            if not st.is_ex:
                continue
            rec = self.stages[st.stage_id]
            if rec.status != 'cleared':
                out.append(st.pos)
        return out

    def boss_ready(self) -> bool:
        """没有可处理的存活普通敌人或主线剧情点时放行 Boss。"""
        return not any(st.category_name in ('normal', 'scenario') for st in self.alive_combat_stages())

    def unobserved_combat_stages(self) -> List[StageNode]:
        """返回尚未被小地图覆盖确认过的战斗与主线剧情关卡（按主线序号排序，供定点展开侦察）。"""
        out = []
        for st in self.world.stages:
            if not (st.is_combat or (st.is_scenario and st.stage_type_name == 'main')):
                continue
            rec = self.stages[st.stage_id]
            if rec.status == 'unknown' and rec.failures < MAX_TARGET_FAILURES:
                out.append(st)
        out.sort(key=lambda s: (0 if s.stage_type_name == 'main' else 1, s.stage_id))
        return out

    def summary_text(self) -> str:
        alive_n = sum(1 for st in self.alive_combat_stages() if st.category_name in ('normal', 'scenario'))
        alive_b = sum(1 for st in self.alive_combat_stages() if st.is_boss)
        cleared = sum(1 for rec in self.stages.values() if rec.status == 'cleared')
        closed_d = sum(1 for rec in self.doors.values() if rec.status == 'closed')
        return (
            f'第 {self.chapter} 章({self.difficulty.upper()}) 第 {self.tick} 拍：'
            f'存活目标 {alive_n}，Boss {alive_b}，已清 {cleared}/{len(self.stages)}，'
            f'挡路光幕 {closed_d}'
        )
