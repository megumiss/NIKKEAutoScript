"""把本地离线求解器结果转换为 NKAS 迷失地区 v2 攻略包并更新目录索引。

本脚本读取既有 `assets/lost-sector/sectors/*.json` 中的地图与角色基础定义，使用
`lost-sector-map/private/shared/*.json` 中的本地求解动作与帧快照重建步骤、分段芯片、
路线、标注和逐帧增量补丁，并将复合动作 `ride` 与 `bomb` 拆分为带搭载/武装中间帧的
两步动画，确保 WebUI 播放器无瞬移和状态脱节。

用法：
    python dev_tools/lost_sector/import_local_solver.py
    python dev_tools/lost_sector/import_local_solver.py --source <本地求解目录> --output <输出目录>
"""

from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path
from typing import Any

DEFAULT_SOLVER_DIR = Path(__file__).resolve().parents[3] / 'lost-sector-map' / 'private' / 'shared'
DEFAULT_MAPS_JS = Path(__file__).resolve().parents[3] / 'lost-sector-map' / 'data' / 'maps.js'
DEFAULT_OUTPUT = Path(__file__).resolve().parents[2] / 'data' / 'resources' / 'lost-sector'

TIMED_SECONDS_PER_CELL = 0.17

ROBOT_KIND_LABELS: dict[str, str] = {
    'basic': '基本机器人',
    'flyCarry': '飞行搬运机器人',
    'punch': '拳击机器人',
    'hack': '黑客机器人',
    'transport': '运输机器人',
    'repair': '修理机器人',
    'insulator': '绝缘机器人',
    'bridgeWalker': '桥梁机器人',
    'bridgeFlyer': '飞行桥梁机器人',
}


def compress_path(points: list[list[int]]) -> list[dict[str, int]]:
    """将逐格路径压缩为拐点折线，并附带 2×2 单位占位宽高。"""
    if not points:
        return []
    result = [points[0]]
    for idx in range(1, len(points) - 1):
        dx1 = points[idx][0] - points[idx - 1][0]
        dy1 = points[idx][1] - points[idx - 1][1]
        dx2 = points[idx + 1][0] - points[idx][0]
        dy2 = points[idx + 1][1] - points[idx][1]
        if (dx1, dy1) != (dx2, dy2):
            result.append(points[idx])
    if len(points) > 1 and points[-1] != result[-1]:
        result.append(points[-1])
    return [{'x': int(x), 'y': int(y), 'w': 2, 'h': 2} for x, y in result]


def route_times(points: list[dict[str, int]], seconds_per_cell: float = TIMED_SECONDS_PER_CELL) -> list[float]:
    """按曼哈顿格距生成拐点累计时间序列，用于限时路线动画节奏。"""
    if not points:
        return []
    times = [0.0]
    elapsed = 0.0
    for idx in range(1, len(points)):
        dist = abs(points[idx]['x'] - points[idx - 1]['x']) + abs(points[idx]['y'] - points[idx - 1]['y'])
        elapsed += dist * seconds_per_cell
        times.append(round(elapsed, 3))
    return times


def diff_state(previous: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """计算相邻完整运行时状态之间的最小顶层增量补丁。"""
    return {
        key: copy.deepcopy(value)
        for key, value in current.items()
        if previous.get(key) != value
    }


def load_fixed_portal_sets(maps_js_path: Path) -> dict[str, list[dict[str, Any]]]:
    """校正分区打包图的水平传送门配对（与 solver-map.cjs 的行内按世界坐标排序一致）。"""
    if not maps_js_path.is_file():
        return {}
    text = maps_js_path.read_text(encoding='utf-8-sig')
    start, end = text.find('['), text.rfind(']')
    if start < 0 or end < start:
        return {}
    maps = json.loads(text[start:end + 1])
    fixed: dict[str, list[dict[str, Any]]] = {}
    for item in maps:
        lid = str(item.get('id', ''))
        portals = item.get('portals') or []
        psets = item.get('portalSets') or []
        if not portals or not psets:
            continue
        by_cid = {
            str(o['mechanism']['componentId']): str(o['id'])
            for o in portals
            if isinstance(o.get('mechanism'), dict) and o['mechanism'].get('componentId')
        }
        rows: dict[int, list[dict[str, Any]]] = {}
        for o in portals:
            if isinstance(o.get('pos'), list) and len(o['pos']) >= 3:
                rows.setdefault(int(o['y']), []).append(o)
        for row in rows.values():
            if len(row) < 2:
                continue
            zs = [float(o['pos'][2]) for o in row]
            if max(zs) - min(zs) > 1.0:
                continue
            ids_sorted = [str(o['id']) for o in sorted(row, key=lambda a: int(a['x']))]
            for o, new_id in zip(sorted(row, key=lambda a: float(a['pos'][0])), ids_sorted):
                cid = str((o.get('mechanism') or {}).get('componentId', ''))
                if cid:
                    by_cid[cid] = new_id
        # 仅当原始映射存在变化时才需要读取逻辑包中的组件引用；此处用原 portalSets 做同 ID 重映射
        orig_by_id = {
            str(o['id']): str(o['mechanism']['componentId'])
            for o in portals
            if isinstance(o.get('mechanism'), dict) and o['mechanism'].get('componentId')
        }
        remapped = []
        changed = False
        for ps in psets:
            ent = str(ps.get('enter', ''))
            ext = str(ps.get('exit', ''))
            new_ent = by_cid.get(orig_by_id.get(ent, ''), ent)
            new_ext = by_cid.get(orig_by_id.get(ext, ''), ext)
            if new_ent != ent or new_ext != ext:
                changed = True
            remapped.append({
                'enter': new_ent,
                'exit': new_ext,
                'portalType': int(ps.get('portalType', 0) or 0),
                'reverseState': int(ps.get('reverseState', 0) or 0),
            })
        if changed:
            fixed[lid] = remapped
    return fixed


def build_object_lookup(level_map: dict[str, Any]) -> dict[str, tuple[int, int, int, int]]:
    """构建地图所有稳定 ID 到包围盒 `(x, y, w, h)` 的查找表，供 callouts 使用。"""
    boxes: dict[str, tuple[int, int, int, int]] = {}
    for field in ('plates', 'portals', 'terminals', 'goals', 'capacityPads', 'hardRocks'):
        for obj in level_map.get(field, []):
            boxes[str(obj['id'])] = (int(obj['x']), int(obj['y']), 2, 2)
    for field in ('carryBoxes', 'hackBoxes', 'bombBoxes'):
        for obj in level_map.get(field, []):
            boxes[str(obj['id'])] = (int(obj['x']), int(obj['y']), 1, 1)
    for obj in level_map.get('doors', []):
        w, h = (4, 2) if obj.get('orientation') == 'horizontal' else (2, 4)
        boxes[str(obj['id'])] = (int(obj['x']), int(obj['y']), w, h)
    for obj in level_map.get('bridges', []):
        boxes[str(obj['id'])] = (int(obj['buttonX']), int(obj['buttonY']), 2, 2)
    for obj in level_map.get('raptureClusters', []):
        blocks = obj.get('blocks') or []
        if blocks:
            xs = [int(b['x']) for b in blocks]
            ys = [int(b['y']) for b in blocks]
            boxes[str(obj['id'])] = (min(xs), min(ys), max(xs) - min(xs) + 2, max(ys) - min(ys) + 2)
    for obj in level_map.get('rockClusters', []):
        cells = obj.get('cells') or []
        if cells:
            xs = [int(c['x']) for c in cells]
            ys = [int(c['y']) for c in cells]
            boxes[str(obj['id'])] = (min(xs), min(ys), max(xs) - min(xs) + 1, max(ys) - min(ys) + 1)
    return boxes


def build_segments(
    actor_name: str,
    action: dict[str, Any],
    actor_names: dict[str, str],
    goals_by_id: dict[str, dict[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    """根据本地求解动作生成简洁简体步骤文案与可点击定位的富文本 segments。"""
    kind = str(action['kind'])
    tid = str(action['id'])
    via = [str(d) for d in action.get('via') or []]
    segs: list[dict[str, Any]] = [{'text': actor_name}]

    def add_via() -> None:
        if not via:
            return
        segs.append({'text': '穿过'})
        for i, did in enumerate(via):
            if i:
                segs.append({'text': '、'})
            segs.append({'chip': did, 'role': 'via', 'locate': f'door:{did}'})
        segs.append({'text': '门，'})

    if kind == 'latch':
        add_via()
        segs.extend([{'text': '踩下'}, {'chip': tid, 'role': 'target', 'locate': f'latch:{tid}'}, {'text': '踏板'}])
    elif kind == 'assist':
        add_via()
        segs.extend([
            {'text': '踩下'}, {'chip': tid, 'role': 'target', 'locate': f'assist:{tid}'}, {'text': '踏板唤醒辅助单位'},
        ])
    elif kind == 'hold':
        add_via()
        segs.extend([{'text': '站上'}, {'chip': tid, 'role': 'target', 'locate': f'hold:{tid}'}, {'text': '踏板并保持'}])
    elif kind == 'gather':
        add_via()
        segs.extend([{'text': '前往'}, {'chip': tid, 'role': 'target', 'locate': f'hold:{tid}'}, {'text': '踏板集合'}])
    elif kind == 'timed':
        add_via()
        sec = action.get('seconds')
        suffix = f'限时踏板（{sec}秒）' if sec else '限时踏板'
        segs.extend([{'text': '踩下'}, {'chip': tid, 'role': 'target', 'locate': f'timed:{tid}'}, {'text': suffix}])
    elif kind == 'toggleColor':
        add_via()
        segs.extend([
            {'text': '踩下'}, {'chip': tid, 'role': 'target', 'locate': f'toggleColor:{tid}'},
            {'text': '变色踏板，切换门的颜色'},
        ])
    elif kind == 'openBox':
        add_via()
        label = '最终箱' if goals_by_id.get(tid, {}).get('kind') == 'final' else '箱子'
        segs.extend([{'text': '打开'}, {'chip': tid, 'role': 'target', 'locate': f'openBox:{tid}'}, {'text': label}])
    elif kind == 'attack':
        add_via()
        segs.extend([
            {'text': '前往'}, {'chip': tid, 'role': 'target', 'locate': f'attack:{tid}'}, {'text': '异构体群前方并击倒'},
        ])
    elif kind == 'punch':
        add_via()
        segs.extend([{'text': '击碎'}, {'chip': tid, 'role': 'target', 'locate': f'punch:{tid}'}, {'text': '岩石群'}])
    elif kind == 'repair':
        add_via()
        segs.extend([{'text': '修复'}, {'chip': tid, 'role': 'target', 'locate': f'repair:{tid}'}, {'text': '踏板'}])
    elif kind == 'portal':
        add_via()
        exit_id = str(action.get('exit', ''))
        segs.extend([
            {'text': '进入'}, {'chip': tid, 'role': 'target', 'locate': f'portal:{tid}'}, {'text': '传送门，从'},
            {'chip': exit_id, 'role': 'exit', 'locate': f'portal:{exit_id}'}, {'text': '传送门出来'},
        ])
    elif kind == 'bridge':
        add_via()
        segs.extend([{'text': '站上'}, {'chip': tid, 'role': 'target', 'locate': f'bridge:{tid}'}, {'text': '动态桥按钮'}])
    elif kind == 'rotate':
        add_via()
        direction = str(action.get('direction', '顺时针'))
        segs.extend([
            {'text': '操作'}, {'chip': tid, 'role': 'target', 'locate': f'rotate:{tid}'},
            {'text': f'主控台，{direction}旋转 90°'},
        ])
    elif kind == 'dice':
        add_via()
        rolls = str(action.get('rolls', ''))
        segs.extend([
            {'text': '操作'}, {'chip': tid, 'role': 'target', 'locate': f'dice:{tid}'},
            {'text': f'骰子控制台（{rolls}）'},
        ])
    elif kind == 'hack':
        add_via()
        segs.extend([{'text': '破解'}, {'chip': tid, 'role': 'target', 'locate': f'hack:{tid}'}, {'text': '终端'}])
    elif kind == 'charge':
        add_via()
        box_id = str(action.get('box', ''))
        segs.extend([
            {'text': '携带'}, {'chip': box_id, 'role': 'via', 'locate': f'hackBox:{box_id}'}, {'text': '在'},
            {'chip': tid, 'role': 'target', 'locate': f'terminal:{tid}'}, {'text': '充能'},
        ])
    elif kind == 'blast':
        add_via()
        removed = [str(r) for r in action.get('removed') or []]
        segs.extend([{'text': '引爆'}, {'chip': tid, 'role': 'target', 'locate': f'bombBox:{tid}'}])
        if removed:
            segs.append({'text': f'（清除 {len(removed)} 处障碍）'})
    elif kind == 'pickup':
        add_via()
        segs.extend([{'text': '拾取'}, {'chip': tid, 'role': 'target', 'locate': f'box:{tid}'}])
    elif kind == 'drop':
        add_via()
        box_id = str(action.get('box', ''))
        segs.extend([
            {'text': '将'}, {'chip': box_id, 'role': 'via', 'locate': f'box:{box_id}'}, {'text': '放到'},
            {'chip': tid, 'role': 'target', 'locate': f'plate:{tid}'}, {'text': '踏板上'},
        ])
    elif kind == 'dropGround':
        add_via()
        to = action.get('to') or [0, 0]
        segs.extend([
            {'text': '将'}, {'chip': tid, 'role': 'target', 'locate': f'box:{tid}'},
            {'text': f'放回地面 ({to[0]}, {to[1]})'},
        ])
    elif kind == 'capacity':
        add_via()
        sizes = action.get('size') or []
        size_txt = '/'.join(str(x) for x in sizes)
        segs.extend([
            {'text': '踩下'}, {'chip': tid, 'role': 'target', 'locate': f'capacity:{tid}'},
            {'text': f'编队扩充格（编队 {size_txt} 人）'},
        ])
    elif kind == 'join':
        add_via()
        other_name = actor_names.get(tid, tid)
        sizes = action.get('size') or []
        size_txt = '/'.join(str(x) for x in sizes)
        segs.append({'text': f'与{other_name}会合，重新分配人数为 {size_txt}'})
    elif kind == 'move':
        add_via()
        to = action.get('to') or [0, 0]
        segs.append({'text': f'移动到待命位置 ({to[0]}, {to[1]})'})
    else:
        return str(action.get('text', '')), [{'text': str(action.get('text', ''))}]

    text = ''.join(seg.get('text') or seg.get('chip') or '' for seg in segs)
    return text, segs


def materialize_local_state(
    lf: dict[str, Any],
    level_map: dict[str, Any],
    actors: list[dict[str, Any]],
    base_max_members: int,
    is_final_goal: bool,
) -> dict[str, Any]:
    """把本地求解器的单帧快照映射为 NKAS schema v2 的完整 RuntimeState。"""
    actor_ids = [str(a['id']) for a in actors]
    actor_by_id = {str(a['id']): a for a in actors}
    done = set(str(x) for x in lf.get('done', []))
    open_doors = [str(x) for x in lf.get('open', [])]
    open_door_set = set(open_doors)
    flipped_colors = set(str(x) for x in lf.get('colorsFlipped', []))

    # 结合开门集合推导颜色踏板实时颜色，兼容 ex-06 初始红门开启的场景
    color_states: dict[str, str] = {}
    red_open = any(d['kind'] == 'red' and d['id'] in open_door_set for d in level_map.get('doors', []))
    blue_open = any(d['kind'] == 'blue' and d['id'] in open_door_set for d in level_map.get('doors', []))
    for pl in level_map.get('plates', []):
        if pl.get('kind') != 'toggleColor':
            continue
        pid = str(pl['id'])
        if red_open and not blue_open:
            color_states[pid] = 'red'
        elif blue_open and not red_open:
            color_states[pid] = 'blue'
        else:
            init_c = str(pl.get('initialOpenColor') or pl.get('initialColor') or 'blue')
            other_c = 'red' if init_c == 'blue' else 'blue'
            color_states[pid] = other_c if pid in flipped_colors else init_c

    ps_by_enter = {str(ps['enter']): ps for ps in level_map.get('portalSets') or []}
    latches: list[str] = []
    for pl in level_map.get('plates', []):
        if str(pl['id']) in done:
            latches.append(str(pl['id']))
    for cp in level_map.get('capacityPads', []):
        if str(cp['id']) in done:
            latches.append(str(cp['id']))
    for rid in lf.get('repaired', []):
        latches.append(f'repaired:{rid}')
    for ent in lf.get('liftAtExit', []):
        ps = ps_by_enter.get(str(ent))
        if ps:
            latches.append(f"portal-flip:{ps['enter']}>{ps['exit']}")

    open_list = list(open_doors)
    active_bridges = set(str(b) for b in lf.get('bridge', []))
    for br in level_map.get('bridges', []):
        if str(br['id']) in active_bridges:
            open_list.append(f"~b:{br['id']}:p")
    rotors = [t for t in level_map.get('terminals', []) if t.get('rotate')]
    angles = lf.get('angles') or []
    for idx, term in enumerate(rotors):
        ang = int(angles[idx]) if idx < len(angles) else 0
        direction = (term.get('rotate') or {}).get('direction')
        turns = (4 - ang) % 4 if direction == 'ccw' else ang % 4
        open_list.append(f"~r:{term['id']}:0:{turns}")

    carry_ids = {str(o['id']) for o in level_map.get('carryBoxes', [])}
    hack_ids = {str(o['id']) for o in level_map.get('hackBoxes', [])}
    bomb_ids = {str(o['id']) for o in level_map.get('bombBoxes', [])}
    carry_pos: dict[str, Any] = {}
    hack_pos: dict[str, Any] = {}
    bomb_pos: dict[str, Any] = {}
    carried_hack: dict[str, str] = {}
    carried_bomb: dict[str, str] = {}
    for bid, val in (lf.get('boxes') or {}).items():
        bid_s = str(bid)
        if isinstance(val, str):
            if bid_s in bomb_ids:
                bomb_pos[bid_s] = None
                carried_bomb[val] = bid_s
            elif bid_s in hack_ids:
                hack_pos[bid_s] = None
                carried_hack[val] = bid_s
            elif bid_s in carry_ids:
                carry_pos[bid_s] = None
                carried_hack[val] = bid_s
        elif isinstance(val, list) and len(val) == 2:
            pt = {'x': int(val[0]), 'y': int(val[1])}
            if bid_s in bomb_ids:
                bomb_pos[bid_s] = pt
            elif bid_s in hack_ids:
                hack_pos[bid_s] = pt
            elif bid_s in carry_ids:
                carry_pos[bid_s] = pt

    rock_ids = {str(o['id']) for o in level_map.get('rockClusters', [])}
    hard_rock_ids = {str(o['id']) for o in level_map.get('hardRocks', [])}
    st_actors: dict[str, dict[str, int]] = {}
    st_squads: dict[str, dict[str, Any]] = {}
    for aid in actor_ids:
        info = lf['actors'][aid]
        st_actors[aid] = {'x': int(info['xy'][0]), 'y': int(info['xy'][1])}
        if actor_by_id[aid].get('role') == 'squad':
            st_squads[aid] = {'name': str(actor_by_id[aid]['name']), 'members': int(info['size'])}

    max_mem = base_max_members
    for cp in level_map.get('capacityPads', []):
        if str(cp['id']) in done:
            max_mem = max(max_mem, int(cp['members']))

    return {
        'actors': st_actors,
        'squads': st_squads,
        'embarked': {aid: None for aid in actor_ids},
        'colorStates': color_states,
        'rocksBroken': sorted(x for x in done if x in rock_ids or x in hard_rock_ids),
        'bombBoxesArmed': [],
        'boxesCollected': [str(g['id']) for g in level_map.get('goals', []) if str(g['id']) in done],
        'latchActivated': latches,
        'terminalsHacked': [str(t['id']) for t in level_map.get('terminals', []) if str(t['id']) in done],
        'bombBoxPositions': bomb_pos,
        'carriedBombBoxes': carried_bomb,
        'carriedHackBoxes': carried_hack,
        'defeatedRaptures': [str(r['id']) for r in level_map.get('raptureClusters', []) if str(r['id']) in done],
        'hackBoxPositions': hack_pos,
        'hackBoxesCharged': [str(x) for x in lf.get('charged', [])],
        'andLatchActivated': [],
        'carryBoxPositions': carry_pos,
        'open': open_list,
        'maxMembers': max_mem,
        'goalMet': is_final_goal,
    }


def convert_level(
    nkas_level: dict[str, Any],
    local_solution: dict[str, Any],
    fixed_portal_sets: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """用本地求解步骤替换单关 NKAS schema v2 攻略中的步骤、状态帧、路线与标注。"""
    out = copy.deepcopy(nkas_level)
    level_map = out['map']
    if fixed_portal_sets is not None:
        level_map['portalSets'] = fixed_portal_sets

    actors = out['actors']
    f0_local = local_solution['frames'][0]['actors']
    for actor in actors:
        if actor.get('role') == 'squad' and actor['id'] in f0_local:
            members = int(f0_local[actor['id']]['size'])
            actor['members'] = members
            actor['weight'] = members

    actor_names = {str(a['id']): str(a['name']) for a in actors}
    goals_by_id = {str(g['id']): g for g in level_map.get('goals', [])}
    portals_by_id = {str(o['id']): o for o in level_map.get('portals', [])}
    terminals_by_id = {str(o['id']): o for o in level_map.get('terminals', [])}
    obj_boxes = build_object_lookup(level_map)

    base_max_members = int(
        level_map.get('initialMaxMembers')
        or sum(int(a.get('members') or 0) for a in actors if a.get('role') == 'squad')
    )
    local_frames = local_solution['frames']
    local_actions = local_solution['actions']
    goal_met = bool(local_solution.get('found'))

    base_states = [
        materialize_local_state(
            lf, level_map, actors, base_max_members,
            is_final_goal=bool(goal_met and idx == len(local_frames) - 1),
        )
        for idx, lf in enumerate(local_frames)
    ]

    # 展开复合动作 ride / bomb，构造对齐的 (states, step_specs)
    expanded_states: list[dict[str, Any]] = [base_states[0]]
    step_specs: list[dict[str, Any]] = []
    dice_list: list[dict[str, Any]] = []

    for idx, action in enumerate(local_actions):
        st_before = base_states[idx]
        st_after = base_states[idx + 1]
        aid = str(action['actor'])
        aname = actor_names.get(aid, aid)
        kind = str(action['kind'])
        tid = str(action['id'])

        if kind == 'ride':
            carrier = str(action.get('carrier') or 'transport-1')
            cname = actor_names.get(carrier, '运输机器人')
            board_xy = action['path'][-1] if action.get('path') else [
                st_before['actors'][aid]['x'], st_before['actors'][aid]['y'],
            ]
            land_xy = action.get('to') or [st_after['actors'][aid]['x'], st_after['actors'][aid]['y']]

            # 子步骤 1：运输机接近（如有）+ 乘客登机，中间帧设置 embarked
            mid_state = copy.deepcopy(st_before)
            mid_state['actors'][aid] = {'x': int(board_xy[0]), 'y': int(board_xy[1])}
            mid_state['actors'][carrier] = {'x': int(board_xy[0]), 'y': int(board_xy[1])}
            mid_state['embarked'][aid] = carrier
            mid_state['goalMet'] = False

            routes_board: list[dict[str, Any]] = []
            if action.get('approach') and len(action['approach']) > 1:
                routes_board.append({
                    'actorId': carrier, 'dashed': False, 'pre': True,
                    'points': compress_path(action['approach']),
                })
            if action.get('path') and len(action['path']) > 1:
                routes_board.append({
                    'actorId': aid, 'dashed': False,
                    'points': compress_path(action['path']),
                })
            elif not routes_board and action.get('path'):
                routes_board.append({
                    'actorId': aid, 'dashed': False,
                    'points': compress_path(action['path']),
                })
            callouts_board = [
                {
                    'x': st_before['actors'][aid]['x'], 'y': st_before['actors'][aid]['y'],
                    'w': 2, 'h': 2, 'key': 'start', 'role': 'start', 'label': '出发',
                },
                {
                    'x': int(board_xy[0]), 'y': int(board_xy[1]),
                    'w': 2, 'h': 2, 'key': f'board:{carrier}', 'role': 'target', 'label': '登机',
                },
            ]
            step_specs.append({
                'text': f'{aname}搭乘{cname}',
                'segments': [{'text': f'{aname}搭乘{cname}'}],
                'actorId': aid,
                'routes': routes_board,
                'callouts': callouts_board,
            })
            expanded_states.append(mid_state)

            # 子步骤 2：运输机搭载飞行并在落点下机
            flight_pts = compress_path(action.get('flight') or [board_xy, land_xy])
            routes_fly = [{'actorId': carrier, 'dashed': False, 'points': flight_pts}]
            callouts_fly = [
                {
                    'x': int(board_xy[0]), 'y': int(board_xy[1]),
                    'w': 2, 'h': 2, 'key': 'start', 'role': 'start', 'label': '出发',
                },
                {
                    'x': int(land_xy[0]), 'y': int(land_xy[1]),
                    'w': 2, 'h': 2, 'key': f'land:{land_xy[0]},{land_xy[1]}', 'role': 'target',
                    'label': f'{land_xy[0]},{land_xy[1]}',
                },
            ]
            step_specs.append({
                'text': f'{cname}搭载{aname}飞往 ({land_xy[0]}, {land_xy[1]}) 并下机',
                'segments': [{'text': f'{cname}搭载{aname}飞往 ({land_xy[0]}, {land_xy[1]}) 并下机'}],
                'actorId': carrier,
                'routes': routes_fly,
                'callouts': callouts_fly,
            })
            expanded_states.append(st_after)
            continue

        if kind == 'bomb':
            term_id = str(action.get('terminal', ''))
            term = terminals_by_id.get(term_id)
            arm_pts = action.get('arming') or []
            term_xy = arm_pts[-1] if arm_pts else (
                [int(term['x']), int(term['y'])] if term else [
                    st_before['actors'][aid]['x'], st_before['actors'][aid]['y'],
                ]
            )
            blast_xy = action.get('to') or [st_after['actors'][aid]['x'], st_after['actors'][aid]['y']]
            removed = [str(r) for r in action.get('removed') or []]

            # 子步骤 1：拾取炸弹箱并在终端武装
            mid_state = copy.deepcopy(st_before)
            mid_state['actors'][aid] = {'x': int(term_xy[0]), 'y': int(term_xy[1])}
            mid_state['carriedBombBoxes'] = {**mid_state['carriedBombBoxes'], aid: tid}
            mid_state['bombBoxPositions'] = {**mid_state['bombBoxPositions'], tid: None}
            mid_state['bombBoxesArmed'] = sorted(set(mid_state['bombBoxesArmed']) | {tid})
            mid_state['goalMet'] = False

            routes_arm: list[dict[str, Any]] = []
            if action.get('path') and len(action['path']) > 1:
                routes_arm.append({'actorId': aid, 'dashed': False, 'points': compress_path(action['path'])})
            if arm_pts and len(arm_pts) > 1:
                routes_arm.append({'actorId': aid, 'dashed': False, 'points': compress_path(arm_pts)})
            elif not routes_arm:
                routes_arm.append({'actorId': aid, 'dashed': False, 'points': compress_path([term_xy])})

            callouts_arm = [
                {
                    'x': st_before['actors'][aid]['x'], 'y': st_before['actors'][aid]['y'],
                    'w': 2, 'h': 2, 'key': 'start', 'role': 'start', 'label': '出发',
                },
            ]
            if term_id in obj_boxes:
                bx, by, bw, bh = obj_boxes[term_id]
                callouts_arm.append({
                    'x': bx, 'y': by, 'w': bw, 'h': bh,
                    'key': f'terminal:{term_id}', 'role': 'target', 'label': term_id,
                })
            segs_arm = [
                {'text': f'{aname}拾取'}, {'chip': tid, 'role': 'via', 'locate': f'bombBox:{tid}'},
                {'text': '炸弹并在'}, {'chip': term_id, 'role': 'target', 'locate': f'terminal:{term_id}'},
                {'text': '武装'},
            ]
            step_specs.append({
                'text': ''.join(s.get('text') or s.get('chip') or '' for s in segs_arm),
                'segments': segs_arm,
                'actorId': aid,
                'routes': routes_arm,
                'callouts': callouts_arm,
            })
            expanded_states.append(mid_state)

            # 子步骤 2：3 秒内飞往爆点引爆并清除硬岩
            fly_pts = compress_path(action.get('flight') or [term_xy, blast_xy])
            routes_blast = [{
                'actorId': aid, 'dashed': True, 'points': fly_pts, 'times': route_times(fly_pts),
            }]
            callouts_blast = [
                {
                    'x': int(term_xy[0]), 'y': int(term_xy[1]),
                    'w': 2, 'h': 2, 'key': 'start', 'role': 'start', 'label': '出发',
                },
                {
                    'x': int(blast_xy[0]), 'y': int(blast_xy[1]),
                    'w': 2, 'h': 2, 'key': f'blast:{tid}', 'role': 'target', 'label': '爆破点',
                },
            ]
            sec = action.get('seconds', 3)
            blast_txt = f'{aname}在 {sec} 秒内将炸弹运至 ({blast_xy[0]}, {blast_xy[1]}) 引爆'
            if removed:
                blast_txt += f'，清除 {len(removed)} 处硬岩'
            step_specs.append({
                'text': blast_txt,
                'segments': [{'text': blast_txt}],
                'actorId': aid,
                'routes': routes_blast,
                'callouts': callouts_blast,
            })
            expanded_states.append(st_after)
            continue

        # 常规单步动作
        text, segs = build_segments(aname, action, actor_names, goals_by_id)
        routes: list[dict[str, Any]] = []
        pts = compress_path(action.get('path') or [])
        if pts:
            route_entry: dict[str, Any] = {'actorId': aid, 'dashed': False, 'points': pts}
            if local_frames[idx].get('remainingCells') or kind == 'timed':
                route_entry['times'] = route_times(pts)
            routes.append(route_entry)
        if kind == 'portal' and str(action.get('exit', '')) in portals_by_id:
            ex = portals_by_id[str(action['exit'])]
            start_p = pts[-1] if pts else {
                'x': st_before['actors'][aid]['x'], 'y': st_before['actors'][aid]['y'], 'w': 2, 'h': 2,
            }
            routes.append({
                'actorId': aid, 'dashed': True,
                'points': [start_p, {'x': int(ex['x']), 'y': int(ex['y']), 'w': 2, 'h': 2}],
            })

        callouts: list[dict[str, Any]] = [{
            'x': st_before['actors'][aid]['x'], 'y': st_before['actors'][aid]['y'],
            'w': 2, 'h': 2, 'key': 'start', 'role': 'start', 'label': '出发',
        }]
        if tid in obj_boxes:
            bx, by, bw, bh = obj_boxes[tid]
            callouts.append({
                'x': bx, 'y': by, 'w': bw, 'h': bh, 'key': f'{kind}:{tid}', 'role': 'target', 'label': tid,
            })
        elif kind == 'move' and action.get('to'):
            tx, ty = action['to']
            callouts.append({
                'x': int(tx), 'y': int(ty), 'w': 2, 'h': 2,
                'key': f'move:{tx},{ty}', 'role': 'target', 'label': f'{tx},{ty}',
            })
        if kind == 'portal' and str(action.get('exit', '')) in portals_by_id:
            ex = portals_by_id[str(action['exit'])]
            callouts.append({
                'x': int(ex['x']), 'y': int(ex['y']), 'w': 2, 'h': 2,
                'key': f"exit:{action['exit']}", 'role': 'exit', 'label': str(action['exit']),
            })

        spec: dict[str, Any] = {
            'text': text,
            'segments': segs,
            'actorId': aid,
            'routes': routes,
            'callouts': callouts,
        }
        if kind == 'dice' and action.get('rolls'):
            rolls_str = str(action['rolls'])
            step_idx = len(step_specs)
            dice_list.append({'step': step_idx, 'rolls': rolls_str, 'consoleId': tid, 'label': rolls_str})
            spec['dice'] = [{'rolls': rolls_str, 'consoleId': tid, 'label': rolls_str}]
        step_specs.append(spec)
        expanded_states.append(st_after)

    steps: list[dict[str, Any]] = []
    frames: list[dict[str, Any]] = []
    total_routes = 0

    for fi, st in enumerate(expanded_states):
        patch = copy.deepcopy(st) if fi == 0 else diff_state(expanded_states[fi - 1], st)
        if fi < len(step_specs):
            sp = step_specs[fi]
            routes = sp['routes']
            callouts = sp['callouts']
            total_routes += len(routes)
            step_item: dict[str, Any] = {
                'index': fi,
                'text': sp['text'],
                'segments': sp['segments'],
                'actorId': sp['actorId'],
                'pathIndices': list(range(len(routes))),
            }
            if 'dice' in sp:
                step_item['dice'] = sp['dice']
            steps.append(step_item)
        else:
            routes = []
            callouts = []
        frames.append({'index': fi, 'patch': patch, 'routes': routes, 'callouts': callouts})

    squad_count = sum(1 for a in actors if a.get('role') == 'squad')
    robots = [a for a in actors if a.get('role') != 'squad']
    summary_text = f'共{len(steps)}步, 小队{squad_count}个'
    if robots:
        labels = list(dict.fromkeys(
            ROBOT_KIND_LABELS.get(str(r.get('kind', '')), str(r.get('name', '')))
            for r in robots
        ))
        summary_text += f', 机器人{len(robots)}台（{", ".join(labels)}）'
    out['source'] = {
        'name': 'LocalSolver',
        'url': 'local://lost-sector-map/private/shared',
        'mapVersion': str(level_map.get('version', '')),
        'exportSchemaVersion': 2,
    }
    out['summary'] = summary_text
    out['steps'] = steps
    out['frames'] = frames
    out['goalMet'] = goal_met
    out['dice'] = dice_list
    out['stats'] = {
        **out.get('stats', {}),
        'steps': len(steps),
        'frames': len(frames),
        'actors': len(actors),
        'routes': total_routes,
    }
    return out


def update_catalog(output_dir: Path, levels_by_id: dict[str, dict[str, Any]]) -> None:
    """根据更新后的 48 关静态 JSON 同步刷新 `catalog.json` 的统计与单关摘要。"""
    catalog_path = output_dir / 'catalog.json'
    catalog = json.loads(catalog_path.read_text(encoding='utf-8'))
    catalog['source'] = {
        'name': 'LocalSolver',
        'url': 'local://lost-sector-map/private/shared',
    }
    total_steps = 0
    total_frames = 0
    total_actors = 0
    total_routes = 0
    total_objects = 0
    for entry in catalog.get('levels', []):
        lid = str(entry['id'])
        lvl = levels_by_id[lid]
        entry['summary'] = lvl['summary']
        entry['steps'] = lvl['stats']['steps']
        entry['frames'] = lvl['stats']['frames']
        entry['actors'] = lvl['stats']['actors']
        entry['routes'] = lvl['stats']['routes']
        total_steps += entry['steps']
        total_frames += entry['frames']
        total_actors += entry['actors']
        total_routes += entry['routes']
        total_objects += entry['objects']
    catalog['counts'] = {
        'levels': len(catalog.get('levels', [])),
        'steps': total_steps,
        'frames': total_frames,
        'actors': total_actors,
        'routes': total_routes,
        'objects': total_objects,
    }
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def main() -> None:
    """命令行入口：批量替换 NKAS 迷失地区全部 48 关求解步骤并刷新目录。"""
    parser = argparse.ArgumentParser(description='Import local lost-sector solver outputs into NKAS schema v2.')
    parser.add_argument('--source', type=Path, default=DEFAULT_SOLVER_DIR, help='本地求解器 shared 目录路径')
    parser.add_argument('--output', type=Path, default=DEFAULT_OUTPUT, help='NKAS assets/lost-sector 目录路径')
    parser.add_argument('--maps-js', type=Path, default=DEFAULT_MAPS_JS, help='lost-sector-map/data/maps.js 路径')
    args = parser.parse_args()

    sectors_dir = args.output / 'sectors'
    fixed_psets = load_fixed_portal_sets(args.maps_js)
    levels_by_id: dict[str, dict[str, Any]] = {}

    for sector_file in sorted(sectors_dir.glob('*.json')):
        lid = sector_file.stem
        solver_file = args.source / f'{lid}.json'
        if not solver_file.is_file():
            raise FileNotFoundError(f'Missing local solver output: {solver_file}')
        nkas_level = json.loads(sector_file.read_text(encoding='utf-8'))
        local_sol = json.loads(solver_file.read_text(encoding='utf-8'))
        converted = convert_level(nkas_level, local_sol, fixed_psets.get(lid))
        sector_file.write_text(json.dumps(converted, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
        levels_by_id[lid] = converted

    update_catalog(args.output, levels_by_id)
    print(f'Imported {len(levels_by_id)} local solver levels into {sectors_dir}')


if __name__ == '__main__':
    main()
