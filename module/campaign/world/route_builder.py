"""运行时 3D 推图静态路线构建器。

当数据包 `routes.json` 未预生成某难度（例如 `story` 剧情模式）的路线骨架时，
基于 `ChapterWorld` 已加载的 3D NavMesh、关卡、光幕门、地面机关与传送门数据，
按与离线工具一致的分区拓扑算法在内存中实时推算 `ChapterRoute`（单章耗时约数毫秒）。
"""

from collections import defaultdict, deque
import heapq
from typing import Dict, List, Optional, Sequence, Set, Tuple

import numpy as np

from module.campaign.world.navmesh import NavMesh
from module.campaign.world.schema import (
    ChapterRoute,
    ChapterWorld,
    DoorObj,
    PortalPair,
    RouteStep,
    StageNode,
    TriggerObj,
)


def _connected_components(navmesh: NavMesh) -> Dict[int, int]:
    """计算不经过传送门时的纯步行连通分量编号，用于标注需要跨传送门的步骤。"""
    comp_id: Dict[int, int] = {}
    cid = 0
    for u in range(navmesh.num_tris):
        if u in comp_id:
            continue
        q = deque([u])
        comp_id[u] = cid
        while q:
            cur = q.popleft()
            for v, _, _, _, _ in navmesh.adj[cur]:
                if v not in comp_id:
                    comp_id[v] = cid
                    q.append(v)
        cid += 1
    return comp_id


def _dijkstra_tri_dists(
    navmesh: NavMesh,
    start_pos: Sequence[float],
    closed_doors: Sequence[DoorObj],
    active_portals: Sequence[PortalPair],
) -> Dict[int, float]:
    """在指定关门与已通电传送门集合下计算单源网格最短距离（状态增广，不穿闭合光幕门）。"""
    t_start = navmesh.locate_triangle(start_pos)
    if t_start < 0:
        return {}
    _, blocked, straddling, split_portals = navmesh._door_topology(closed_doors)
    p_adj = navmesh._portal_graph_edges(active_portals)
    start_2d = np.asarray(start_pos, dtype=np.float64)[[0, 2]]
    start_sk = navmesh._side_key(straddling, t_start, start_2d)
    start_st = (t_start, start_sk)

    state_dist: Dict[Tuple[int, Tuple[int, ...]], float] = {start_st: 0.0}
    state_pt: Dict[Tuple[int, Tuple[int, ...]], np.ndarray] = {start_st: start_2d}
    tri_dist: Dict[int, float] = {t_start: 0.0}
    pq: List[Tuple[float, Tuple[int, Tuple[int, ...]]]] = [(0.0, start_st)]

    while pq:
        d, cur_st = heapq.heappop(pq)
        if d > state_dist.get(cur_st, float('inf')):
            continue
        u = cur_st[0]
        cur_pt = state_pt[cur_st]
        for nst, nxt_pt, edge_cost, _, _ in navmesh._iter_state_transitions(
            u, cur_pt, blocked, straddling, p_adj, split_portals
        ):
            nd = d + edge_cost
            if nd < state_dist.get(nst, float('inf')):
                state_dist[nst] = nd
                state_pt[nst] = nxt_pt
                v = nst[0]
                if nd < tri_dist.get(v, float('inf')):
                    tri_dist[v] = nd
                heapq.heappush(pq, (nd, nst))
    return tri_dist


def _point_reachable(
    navmesh: NavMesh,
    tri_idx: int,
    pos: Sequence[float],
    vis_tris: Set[int],
    vis_states: Set[Tuple[int, Tuple[int, ...]]],
    straddling: dict,
) -> bool:
    if tri_idx < 0 or tri_idx not in vis_tris:
        return False
    if not straddling.get(tri_idx):
        return True
    p2 = np.asarray(pos, dtype=np.float64)[[0, 2]]
    return (tri_idx, navmesh._side_key(straddling, tri_idx, p2)) in vis_states


def _calc_stage_waves(stages: Sequence[StageNode]) -> Dict[int, int]:
    """依据 _isAwakeLoad 与 _spawnObjectsFromDead 计算每个关卡的刷怪波次深度。"""
    by_sid = {st.stage_id: st for st in stages}
    waves: Dict[int, int] = {}

    def _depth(sid: int, visiting: Set[int]) -> int:
        if sid in waves:
            return waves[sid]
        st = by_sid.get(sid)
        if st is None or st.awake_load:
            waves[sid] = 0
            return 0
        parents = [pid for pid in st.spawn_after_stage_ids if pid in by_sid and pid not in visiting]
        if not parents:
            waves[sid] = 0
            return 0
        visiting.add(sid)
        w = 1 + max(_depth(pid, visiting) for pid in parents)
        visiting.remove(sid)
        waves[sid] = w
        return w

    for sid in by_sid:
        _depth(sid, set())
    return waves


def build_chapter_route(world: ChapterWorld) -> Optional[ChapterRoute]:
    """为未预置静态路线的章节世界在内存中构建分区骨架与顺路步骤序列。

    仅纳入主线非 EX 关卡及用于解锁后续分区的地面机关，严格尊重初始关门状态、
    可重复互斥双光幕（先开初始关门，清完当前分区再二次切换）及绑定机关的传送门。
    """
    navmesh = world.navmesh
    all_non_ex = sorted([st for st in world.stages if not st.is_ex], key=lambda s: s.stage_id)
    main_stages = [st for st in all_non_ex if st.stage_type_name == 'main']
    if not all_non_ex:
        return None

    start_pos = (
        world.squad_spawners[0]
        if world.squad_spawners
        else (main_stages[0].pos if main_stages else all_non_ex[0].pos)
    )
    t_start = navmesh.locate_triangle(start_pos)
    if t_start < 0:
        return None

    start_2d = np.asarray(start_pos, dtype=np.float64)[[0, 2]]
    stage_tris: Dict[int, int] = {st.stage_id: navmesh.locate_triangle(st.pos) for st in all_non_ex}
    trig_tris: Dict[str, int] = {tr.id: navmesh.locate_triangle(tr.pos) for tr in world.triggers}

    # 互斥可重复双光幕（一扇 start_state=0、一扇 start_state=1）：首轮暂缓初始开门，清完分支后再切回
    deferred_toggle_doors: Dict[str, List[str]] = {}
    toggle_closed_doors: Dict[str, List[str]] = {}
    for tid, dids in world.doors_by_trigger.items():
        dlist = [world.door_by_id[did] for did in dids if did in world.door_by_id]
        closed_rep = [d.id for d in dlist if d.repeatable and d.start_state == 0]
        open_rep = [d.id for d in dlist if d.repeatable and d.start_state == 1]
        if closed_rep and open_rep:
            deferred_toggle_doors[tid] = open_rep
            toggle_closed_doors[tid] = closed_rep
    deferred_open_ids: Set[str] = {did for dids in deferred_toggle_doors.values() for did in dids}

    open_door_ids: Set[str] = {
        d.id for d in world.doors if d.start_state == 1 and d.id not in deferred_open_ids
    }
    unlocked_portal_ids: Set[str] = {ps.id for ps in world.portal_sets if not ps.bind_trigger_ids}

    all_bound_by_trigger: Dict[str, List[str]] = defaultdict(list)
    for d in world.doors:
        for tid in d.bind_trigger_ids:
            all_bound_by_trigger[tid].append(d.id)
    for ps in world.portal_sets:
        for tid in ps.bind_trigger_ids:
            all_bound_by_trigger[tid].append(ps.id)

    stage_zone: Dict[int, int] = {}
    trigger_zone: Dict[str, int] = {}
    zone_closed_doors: Dict[int, List[DoorObj]] = {}
    zone_active_portals: Dict[int, List[PortalPair]] = {}
    zone_unlock_triggers: Dict[int, List[Tuple[TriggerObj, List[str], bool]]] = {}

    zone_idx = 0
    while True:
        cur_closed = [d for d in world.doors if d.id not in open_door_ids]
        cur_portals = [ps for ps in world.portal_sets if ps.id in unlocked_portal_ids]
        zone_closed_doors[zone_idx] = cur_closed
        zone_active_portals[zone_idx] = cur_portals

        _, blocked, straddling, split_portals = navmesh._door_topology(cur_closed)
        p_adj = navmesh._portal_graph_edges(cur_portals)
        vis_states, _, vis_tris = navmesh._bfs_reachable_states(
            t_start, start_2d, blocked, straddling, p_adj, split_portals
        )

        for st in all_non_ex:
            if st.stage_id not in stage_zone and _point_reachable(
                navmesh, stage_tris[st.stage_id], st.pos, vis_tris, vis_states, straddling
            ):
                stage_zone[st.stage_id] = zone_idx

        for tr in world.triggers:
            if tr.id not in trigger_zone and _point_reachable(
                navmesh, trig_tris[tr.id], tr.pos, vis_tris, vis_states, straddling
            ):
                trigger_zone[tr.id] = zone_idx

        reach_tids = set(trigger_zone.keys())
        newly_doors = [
            d for d in cur_closed
            if d.id not in deferred_open_ids and any(tid in reach_tids for tid in d.bind_trigger_ids)
        ]
        ready_deferred: Dict[str, List[str]] = {}
        for tid, dids in list(deferred_toggle_doors.items()):
            if tid in reach_tids and all(cid in open_door_ids for cid in toggle_closed_doors.get(tid, ())):
                still_closed = [did for did in dids if did not in open_door_ids]
                if still_closed:
                    ready_deferred[tid] = still_closed
        newly_portals = [
            ps for ps in world.portal_sets
            if ps.id not in unlocked_portal_ids and any(tid in reach_tids for tid in ps.bind_trigger_ids)
        ]

        trig_entries: List[Tuple[TriggerObj, List[str], bool]] = []
        seen_tids_zone: Set[str] = set()
        for d in newly_doors:
            for tid in d.bind_trigger_ids:
                if tid in reach_tids and tid not in seen_tids_zone and tid in world.trigger_by_id:
                    seen_tids_zone.add(tid)
                    uids = [uid for uid in all_bound_by_trigger.get(tid, ()) if uid not in deferred_open_ids]
                    trig_entries.append((world.trigger_by_id[tid], uids, False))
        for ps in newly_portals:
            for tid in ps.bind_trigger_ids:
                if tid in reach_tids and tid not in seen_tids_zone and tid in world.trigger_by_id:
                    seen_tids_zone.add(tid)
                    trig_entries.append((world.trigger_by_id[tid], list(all_bound_by_trigger.get(tid, ())), False))
        for tid, dids in ready_deferred.items():
            if tid in world.trigger_by_id:
                trig_entries.append((world.trigger_by_id[tid], list(dids), True))

        if trig_entries:
            zone_unlock_triggers[zone_idx] = trig_entries

        if not newly_doors and not newly_portals and not ready_deferred:
            break

        for d in newly_doors:
            open_door_ids.add(d.id)
        for dids in ready_deferred.values():
            for did in dids:
                open_door_ids.add(did)
                deferred_open_ids.discard(did)
        for tid in ready_deferred:
            deferred_toggle_doors.pop(tid, None)
        for ps in newly_portals:
            unlocked_portal_ids.add(ps.id)
        zone_idx += 1

    zone_count = zone_idx + 1
    for st in all_non_ex:
        stage_zone.setdefault(st.stage_id, zone_count - 1)
    for tr in world.triggers:
        trigger_zone.setdefault(tr.id, zone_count - 1)

    stage_waves = _calc_stage_waves(world.stages)
    raw_steps: List[dict] = []
    trigger_unlocks: Dict[str, List[str]] = {}
    used_triggers: Set[str] = set()

    for z in range(zone_count):
        z_main = [st for st in main_stages if stage_zone.get(st.stage_id) == z]
        z_closed = zone_closed_doors.get(z, [])
        z_portals = zone_active_portals.get(z, [])
        z_trigs_raw = zone_unlock_triggers.get(z, [])

        z_items: List[dict] = [
            {
                'zone': z,
                'kind': 'stage',
                'id': str(st.stage_id),
                'label': st.game_object,
                'pos': st.pos,
                'stage_id': st.stage_id,
                'category': st.category_name,
                'unlocks_doors': (),
                'after_stage_id': None,
                'blocks_main': False,
                'wave': stage_waves.get(st.stage_id, 0),
                'spawn_after_stage_ids': st.spawn_after_stage_ids,
            }
            for st in z_main
        ]
        next_zone_stages = [st for st in main_stages if stage_zone.get(st.stage_id, -1) > z]

        for tr, unlocked_ids, is_repeat_toggle in z_trigs_raw:
            if tr.id in used_triggers and not is_repeat_toggle:
                continue
            used_triggers.add(tr.id)
            prev_u = trigger_unlocks.get(tr.id, [])
            trigger_unlocks[tr.id] = list(dict.fromkeys([*prev_u, *unlocked_ids]))

            if not z_items:
                best_idx = 0
                after_sid = None
            elif is_repeat_toggle:
                stage_indices = [idx for idx, it in enumerate(z_items) if it['kind'] == 'stage']
                best_idx = len(z_items)
                after_sid = z_items[stage_indices[-1]]['stage_id'] if stage_indices else None
            else:
                d_from_tr = _dijkstra_tri_dists(navmesh, tr.pos, z_closed, z_portals)
                best_stage_idx = 0
                best_dist = float('inf')
                tr_arr = np.asarray(tr.pos, dtype=np.float64)
                for idx, it in enumerate(z_items):
                    if it['kind'] != 'stage':
                        continue
                    t_item = stage_tris.get(it['stage_id'], -1)
                    dist_tr = d_from_tr.get(t_item)
                    if dist_tr is None:
                        dist_tr = float(np.linalg.norm(tr_arr - np.asarray(it['pos'], dtype=np.float64)))
                    if dist_tr < best_dist:
                        best_dist = dist_tr
                        best_stage_idx = idx
                best_idx = best_stage_idx + 1
                after_sid = z_items[best_stage_idx]['stage_id']

            if not next_zone_stages:
                is_blocking_main = False
            elif len(z_trigs_raw) == 1:
                is_blocking_main = True
            else:
                other_uids = {
                    uid for o_tr, o_uids, _ in z_trigs_raw if o_tr.id != tr.id for uid in o_uids
                }
                test_closed = [d for d in z_closed if d.id not in other_uids]
                test_portals = list(z_portals) + [
                    ps for ps in world.portal_sets if ps.id in other_uids and ps not in z_portals
                ]
                _, t_blk, t_strad, t_split = navmesh._door_topology(test_closed)
                t_padj = navmesh._portal_graph_edges(test_portals)
                t_states, _, t_tris = navmesh._bfs_reachable_states(
                    t_start, start_2d, t_blk, t_strad, t_padj, t_split
                )
                is_blocking_main = any(
                    not _point_reachable(navmesh, stage_tris[st.stage_id], st.pos, t_tris, t_states, t_strad)
                    for st in next_zone_stages
                )

            z_items.insert(best_idx, {
                'zone': z,
                'kind': 'trigger',
                'id': tr.id,
                'label': tr.game_object,
                'pos': tr.pos,
                'stage_id': None,
                'category': '',
                'unlocks_doors': tuple(unlocked_ids),
                'after_stage_id': after_sid,
                'blocks_main': is_blocking_main,
                'wave': 0,
                'spawn_after_stage_ids': (),
            })

        raw_steps.extend(z_items)

    comp_id = _connected_components(navmesh)
    stage_order: Dict[int, int] = {}
    trigger_order: Dict[str, int] = {}
    steps: List[RouteStep] = []
    prev_comp = comp_id.get(t_start, -1)

    for order, item in enumerate(raw_steps):
        if item['kind'] == 'stage' and item['stage_id'] is not None:
            stage_order[item['stage_id']] = order
        elif item['kind'] == 'trigger':
            trigger_order.setdefault(item['id'], order)
        cur_tri = navmesh.locate_triangle(item['pos'])
        cur_comp = comp_id.get(cur_tri, -1)
        via_portal = bool(cur_comp != prev_comp and world.portal_sets)
        prev_comp = cur_comp
        steps.append(
            RouteStep(
                order=order,
                zone=item['zone'],
                kind=item['kind'],
                id=item['id'],
                label=item['label'],
                pos=item['pos'],
                stage_id=item['stage_id'],
                category=item['category'],
                unlocks_doors=item['unlocks_doors'],
                after_stage_id=item['after_stage_id'],
                blocks_main=item['blocks_main'],
                via_portal=via_portal,
                wave=item['wave'],
                spawn_after_stage_ids=item['spawn_after_stage_ids'],
            )
        )

    return ChapterRoute(
        zone_count=zone_count,
        stage_order=stage_order,
        trigger_order=trigger_order,
        stage_zone=stage_zone,
        trigger_zone=trigger_zone,
        trigger_unlocks={k: tuple(v) for k, v in trigger_unlocks.items()},
        steps=tuple(steps),
    )
