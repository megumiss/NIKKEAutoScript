"""将 NikkeHub 公开迷失地区结构数据转换为 NKAS 播放格式。

输入只包含地图、初始角色、攻略步骤和播放帧，不复制原站脚本或界面实现。默认复用本地缓存，
缺少缓存时按关卡顺序低速读取公开页面。输出为每关一个 JSON，供 SPA 按路由动态加载。
"""

import argparse
import json
import re
import time
from pathlib import Path
from urllib.request import Request, urlopen

LEVEL_IDS = [str(index) for index in range(1, 32)] + [f'ex-{index:02d}' for index in range(1, 18)]
SECTOR_ORDER = [
    '1', '2', '3', '4', '5', 'ex-01', '6', '7', '8', '9', '10', 'ex-02',
    '11', '12', '13', 'ex-03', '14', 'ex-04', 'ex-05', '15', '16', '17', '18', 'ex-06',
    '19', '20', '21', 'ex-07', '22', 'ex-08', '23', '24', '25', 'ex-09', '26', 'ex-10',
    'ex-11', 'ex-12', 'ex-13', 'ex-14', '27', 'ex-15', '28', 'ex-16', '29', 'ex-17', '30', '31',
]
ROBOT_TYPES = {
    'basic': 'basic', 'flyCarry': 'flyingCarrier', 'punch': 'punch', 'hack': 'hack',
    'transport': 'transport', 'repair': 'repair', 'insulator': 'insulator',
    'bridgeWalker': 'bridge', 'bridgeFlyer': 'flyingBridge',
}
ROBOT_NAMES = {
    'basic': '基本机器人', 'flyCarry': '飞行搬运机器人', 'punch': '拳击机器人', 'hack': '黑客机器人',
    'transport': '运输机器人', 'repair': '修理机器人', 'insulator': '绝缘机器人',
    'bridgeWalker': '桥梁机器人', 'bridgeFlyer': '飞行桥梁机器人',
}
ROBOT_WEIGHTS = {'punch': 3}
ROBOT_COLORS = {
    'basic': '#9fb3c8', 'flyCarry': '#62d0ff', 'punch': '#ff8a70', 'hack': '#c792ea',
    'transport': '#ffd166', 'repair': '#70dfa0', 'insulator': '#75a7ff',
    'bridgeWalker': '#d6b778', 'bridgeFlyer': '#64e5ff',
}
TILE_CHARS = {'floor': '.', 'flight': '~', 'void': ' '}


def localized(value):
    """把源步骤短文本包装成三语字段；未翻译语言由界面回退同一功能说明。"""
    value = str(value or '')
    return {'zh-CN': value, 'en-US': value, 'ja-JP': value}


def point(value):
    """只保留网格坐标，过滤源路线点的显示宽高，避免坐标对象混入渲染属性。"""
    return {'x': value['x'], 'y': value['y']}


def items(value):
    """兼容 RSC 的 `$undefined` 字符串，列表字段只有真实数组才参与转换。"""
    return value if isinstance(value, list) else []


def fetch_payload(level, cache, refresh=False):
    """读取一关公开 RSC 数据并缓存原始 map/playback，离线重跑不会再次访问网络。"""
    path = cache / f'{level}.json'
    if path.exists() and not refresh:
        return json.loads(path.read_text(encoding='utf-8'))
    url = f'https://nikkehub.com/zh-tw/tools/lost-sector/{level}'
    request = Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    html = urlopen(request, timeout=45).read().decode('utf-8')
    for raw in re.findall(r'self\.__next_f\.push\(\[1,(".*?")\]\)</script>', html, re.S):
        text = json.loads(raw)
        start = text.find('{"view":{"map":')
        if start < 0:
            continue
        payload, _ = json.JSONDecoder().raw_decode(text[start:])
        cache.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
        time.sleep(.25)
        return payload
    raise ValueError(f'关卡 {level} 未找到结构化地图数据')


def entity(entity_id, kind, label, position, **extra):
    """生成统一实体字段，源对象额外属性放进 meta 供专用图标和后续规则使用。"""
    result = {'id': entity_id, 'kind': kind, 'label': label or entity_id, 'position': point(position)}
    initial = extra.pop('initial', None)
    cells = extra.pop('cells', None)
    if cells:
        result['cells'] = [point(cell) for cell in cells]
    if initial:
        result['initial'] = initial
    for key in ['variant', 'requiredMembers', 'seconds', 'orientation', 'targetId', 'targetIds']:
        value = extra.pop(key, None)
        if value is not None:
            result[key] = value
    if extra:
        result['meta'] = extra
    return result


def convert_entities(source):
    """转换全部地图对象，包括故障踏板、多格敌人、动态桥、骰子和旋转控制台。"""
    result = []
    for plate in items(source.get('plates')):
        timed = plate.get('timed') or {}
        result.append(entity(plate['id'], 'plate', plate['id'], plate, variant=plate.get('kind'),
                             requiredMembers=plate.get('requiredMembers'), seconds=timed.get('seconds'),
                             color=timed.get('color') or plate.get('initialColor'),
                             initial={'broken': bool(plate.get('broken')), 'repaired': False}))
    for door in items(source.get('doors')):
        result.append(entity(door['id'], 'door', door['id'], door, variant=door.get('kind'),
                             orientation=door.get('orientation'), color=door.get('timedColor'),
                             initial={'open': bool(door.get('defaultOpen'))}))
    for portal in items(source.get('portals')):
        result.append(entity(portal['id'], 'portal', portal['id'], portal))
    for terminal in items(source.get('terminals')):
        variant = 'dice' if terminal.get('dice') else 'rotate' if terminal.get('rotate') else 'terminal'
        result.append(entity(terminal['id'], 'terminal', terminal['id'], terminal, variant=variant,
                             dice=terminal.get('dice'), rotate=terminal.get('rotate')))
        for index, bridge in enumerate(items((terminal.get('rotate') or {}).get('bridges'))):
            result.append(entity(f"{terminal['id']}-bridge-{index}", 'bridge', terminal['id'], bridge['area'],
                                 variant='rotate', cells=bridge.get('cells'), area=bridge.get('area'),
                                 terminalId=terminal['id'], bridgeIndex=index, initial={'present': True, 'angle': 0}))
    for cluster in items(source.get('rockClusters')):
        position = cluster['cells'][0]
        result.append(entity(cluster['id'], 'rock', cluster['id'], position, variant='cluster', cells=cluster.get('cells')))
    for rock in items(source.get('hardRocks')):
        result.append(entity(rock['id'], 'rock', rock['id'], rock, variant='hard'))
    for cluster in items(source.get('raptureClusters')):
        position = cluster['blocks'][0]
        result.append(entity(cluster['id'], 'enemy', cluster['id'], position, cells=cluster.get('blocks'),
                             requiredMembers=cluster.get('requiredMembers'), power=cluster.get('power')))
    for key, variant in [('carryBoxes', 'carry'), ('hackBoxes', 'hack'), ('bombBoxes', 'bomb')]:
        for box in items(source.get(key)):
            result.append(entity(box['id'], 'box', box['id'], box, variant=variant))
    for pad in items(source.get('capacityPads')):
        result.append(entity(pad['id'], 'capacity', pad['id'], pad, members=pad.get('members')))
    for bridge in items(source.get('bridges')):
        cells = bridge.get('presentCells') or bridge.get('absentCells')
        position = cells[0]
        result.append(entity(bridge['id'], 'bridge', bridge['id'], position, variant='dynamic', cells=cells,
                             absentCells=bridge.get('absentCells'), color=bridge.get('color'),
                             initial={'present': True}))
        result.append(entity(f"{bridge['id']}-button", 'plate', bridge['id'],
                             {'x': bridge['buttonX'], 'y': bridge['buttonY']}, variant='bridgeButton',
                             bridgeId=bridge['id'], color=bridge.get('color')))
    for goal in items(source.get('goals')):
        result.append(entity(goal['id'], 'goal', goal['id'], goal, variant=goal.get('kind')))
    return result


def squad_names(playback):
    """从帧编队信息提取实际显示编号，解决内部 squad ID 与游戏显示编号不一致。"""
    names = {}
    for frame in playback['frames']:
        for squad in items(frame.get('squad')):
            names.setdefault(squad['id'], squad.get('name'))
    return names


def convert_actors(payload):
    """生成实际出场角色，不使用 robotsAvailable 可用列表冒充初始角色。"""
    source = payload['view']['initialState']['actors']
    playback = payload['playback']
    names = squad_names(playback)
    members = {}
    for squad in items(playback['frames'][0].get('squad')):
        members[squad['id']] = squad.get('members')
    result = []
    for actor in source:
        kind = actor['kind']
        is_squad = kind == 'squad'
        count = actor.get('count')
        name = names.get(actor['id']) if is_squad else ROBOT_NAMES.get(kind, kind)
        suffix = '' if is_squad or actor['id'].endswith('-1') else actor['id'].rsplit('-', 1)[-1]
        display = f"{name or '小队'}{suffix}"
        result.append({
            'id': actor['id'], 'kind': 'squad' if is_squad else 'robot',
            'name': localized(display), 'position': point(actor),
            'robotType': None if is_squad else ROBOT_TYPES[kind],
            'members': members.get(actor['id'], 5) if is_squad else None,
            'weight': members.get(actor['id'], 5) if is_squad else count or ROBOT_WEIGHTS.get(kind, 1),
            'color': '#40b0ff' if actor['id'] == 'squad-1' else '#c792ea' if actor['id'] == 'squad-2' else '#70dfa0' if is_squad else ROBOT_COLORS[kind],
        })
    return result


def set_states(patch, entities, ids, kind, field, value=True, prefix=None):
    """把源累计 ID 列表映射为实体布尔状态，非目标内部键仍由专用转换处理。"""
    wanted = set(ids)
    for item in entities:
        if item['kind'] != kind or (prefix and not item['id'].startswith(prefix)):
            continue
        current = wanted if isinstance(wanted, set) else set()
        active = item['id'] in current
        if active == value:
            patch['entities'][item['id']] = {field: active}


def convert_open(patch, entities, open_ids):
    """转换门、桥与旋转控制台的完整开放状态，保留源特殊键的实际含义。"""
    opened = set(open_ids)
    for item in entities:
        if item['kind'] == 'door':
            patch['entities'][item['id']] = {'open': item['id'] in opened}
        elif item['kind'] == 'bridge' and item.get('variant') == 'dynamic':
            present = f"~b:{item['id']}:p" in opened
            absent = f"~b:{item['id']}:a" in opened
            if present or absent:
                patch['entities'][item['id']] = {'present': present}
    for value in opened:
        match = re.fullmatch(r'~r:(RC-\d+):(\d+):(\d+)', value)
        if not match:
            continue
        terminal, index, angle = match.groups()
        patch['entities'][f'{terminal}-bridge-{index}'] = {'present': True, 'angle': int(angle) * 90}
        patch['entities'][terminal] = {'value': int(angle)}


def convert_positions(patch, entities, positions, actor_id=None, carried=None, variant=None):
    """转换箱体地图位置与携带状态；源 null 表示随机器人携带而非删除。"""
    carrier_by_box = {box: actor for actor, box in (carried or {}).items()}
    for item in entities:
        if item['kind'] != 'box' or (variant and item.get('variant') != variant):
            continue
        state = {}
        if item['id'] in positions:
            position = positions[item['id']]
            if position is not None:
                state['position'] = point(position)
            state['carrierId'] = actor_id if position is None else None
        if item['id'] in carrier_by_box:
            state['carrierId'] = carrier_by_box[item['id']]
        elif carried is not None:
            state['carrierId'] = None
        if state:
            patch['entities'][item['id']] = state


def runtime_patch(frame, payload, entities, actors):
    """把一帧稀疏源状态映射为 NKAS 实体和角色补丁，并处理修复、扩编及唤醒内部键。"""
    patch = {'actors': {}, 'entities': {}}
    rt = frame.get('rt') or {}
    for actor in items(rt.get('actors')):
        patch['actors'][actor['id']] = {'position': point(actor)}
    if 'embarked' in rt:
        for actor in actors:
            patch['actors'].setdefault(actor['id'], {})['carrierId'] = (rt['embarked'] or {}).get(actor['id'])
    for squad in items(frame.get('squad')):
        patch['actors'].setdefault(squad['id'], {})['members'] = squad.get('members')
    if 'colorStates' in rt:
        for entity_id, color in (rt['colorStates'] or {}).items():
            patch['entities'][entity_id] = {'color': color}
    for key, kind, field in [
        ('rocksBroken', 'rock', 'broken'), ('boxesCollected', 'goal', 'collected'),
        ('defeatedRaptures', 'enemy', 'defeated'), ('terminalsHacked', 'terminal', 'active'),
    ]:
        if key in rt:
            set_states(patch, entities, rt[key] or [], kind, field)
    for key, field in [('bombBoxesArmed', 'armed'), ('hackBoxesCharged', 'charged')]:
        if key in rt:
            wanted = set(rt[key] or [])
            for item in entities:
                if item['kind'] == 'box' and (key != 'hackBoxesCharged' or item.get('variant') == 'hack'):
                    patch['entities'][item['id']] = {field: item['id'] in wanted}
    if 'latchActivated' in rt:
        activated = set(rt['latchActivated'] or [])
        for item in entities:
            if item['kind'] == 'plate' and item.get('variant') == 'latch':
                patch['entities'][item['id']] = {'active': item['id'] in activated}
            if item['kind'] == 'capacity':
                patch['entities'][item['id']] = {'active': item['id'] in activated}
                if item['id'] in activated and item.get('meta', {}).get('members'):
                    patch['maxMembers'] = item['meta']['members']
        for value in activated:
            if value.startswith('repaired:'):
                entity_id = value.split(':', 1)[1]
                patch['entities'][entity_id] = {'repaired': True, 'active': True}
            if value.startswith('~wk:'):
                actor_id = value.split(':', 1)[1]
                patch['actors'].setdefault(actor_id, {})['asleep'] = False
    fly_carry = next((actor['id'] for actor in actors if actor.get('robotType') == 'flyingCarrier'), None)
    if 'carryBoxPositions' in rt:
        convert_positions(patch, entities, rt['carryBoxPositions'] or {}, fly_carry, variant='carry')
    if 'hackBoxPositions' in rt or 'carriedHackBoxes' in rt:
        convert_positions(patch, entities, rt.get('hackBoxPositions') or {}, carried=rt.get('carriedHackBoxes') or {}, variant='hack')
    if 'bombBoxPositions' in rt or 'carriedBombBoxes' in rt:
        convert_positions(patch, entities, rt.get('bombBoxPositions') or {}, carried=rt.get('carriedBombBoxes') or {}, variant='bomb')
    if 'open' in frame:
        convert_open(patch, entities, frame['open'] or [])
    return patch


def route_actor(step, segment, frame):
    """优先按轨道起点匹配角色，覆盖旋转桥步骤中小队与机器人双轨动画。"""
    if 'track' not in segment:
        return step.get('actorId')
    points = segment.get('points') or []
    if points:
        start = points[0]
        for actor in items((frame.get('rt') or {}).get('actors')):
            if actor['x'] == start['x'] and actor['y'] == start['y']:
                return actor['id']
    return step.get('actorId')


def convert_routes(frame, step, frame_index):
    """转换当前帧全部路径段，保留 pre、track、times 和虚线跳跃，不猜传送门编号配对。"""
    routes = []
    for path_key, path in (frame.get('paths') or {}).items():
        for segment_index, segment in enumerate(items(path.get('segments'))):
            points = []
            times = segment.get('times') or []
            for index, value in enumerate(segment.get('points') or []):
                converted = point(value)
                if index < len(times):
                    converted['time'] = times[index]
                points.append(converted)
            if not points:
                continue
            actor_id = route_actor(step, segment, frame)
            route_id = f'f{frame_index}-{path_key}-{segment_index}'
            routes.append({
                'id': route_id, 'actorId': actor_id, 'kind': 'jump' if segment.get('dashed') else 'walk',
                'points': points, 'phase': 'pre' if segment.get('pre') else 'main',
                'track': segment.get('track', 0), 'label': localized(segment.get('label')) if segment.get('label') else None,
            })
    return routes


def convert_level(level, payload):
    """生成一关完整 NKAS JSON，并确保帧数、步骤数和来源版本一致。"""
    source = payload['view']['map']
    playback = payload['playback']
    zone = source['zones'][0]
    rows = [''.join(TILE_CHARS.get(tile, ' ') for tile in row) for row in zone['tiles']]
    entities = convert_entities(source)
    actors = convert_actors(payload)
    steps = []
    frames = []
    for index, step in enumerate(playback['guide']['steps']):
        frame = playback['frames'][index]
        routes = convert_routes(frame, step, index)
        steps.append({
            'title': localized(step.get('text')), 'detail': localized(step['hint']) if step.get('hint') else None,
            'actorId': step.get('actorId'), 'routeIds': [route['id'] for route in routes],
            'part': step.get('part'), 'timelineId': ':'.join(map(str, step.get('pathIndices') or [])),
        })
    for index, frame in enumerate(playback['frames']):
        step = playback['guide']['steps'][index] if index < len(steps) else {'actorId': actors[0]['id']}
        converted = {'routes': convert_routes(frame, step, index)}
        if index:
            converted['patch'] = runtime_patch(frame, payload, entities, actors)
        frames.append(converted)
    initial = runtime_patch(playback['frames'][0], payload, entities, actors)
    initial_activated = set(playback['frames'][0].get('rt', {}).get('latchActivated') or [])
    for actor in actors:
        wake_key = f"~wk:{actor['id']}"
        needs_wake = any(wake_key in (frame.get('rt', {}).get('latchActivated') or []) for frame in playback['frames'][1:])
        if needs_wake and wake_key not in initial_activated:
            initial['actors'][actor['id']] = {'asleep': True}
    maximum = source.get('initialMaxMembers')
    initial['maxMembers'] = maximum if isinstance(maximum, int) else sum(actor.get('members') or 0 for actor in actors)
    if frames:
        frames[-1].setdefault('patch', {})['goalMet'] = bool(playback.get('goalMet'))
    title = f"SECTOR {level.upper()}"
    return {
        'schemaVersion': 1, 'id': level, 'order': SECTOR_ORDER.index(level) + 1,
        'title': localized(title), 'subtitle': localized(f"完整地图与 {len(steps)} 步路线"),
        'source': {'name': 'NikkeHub', 'url': f'https://nikkehub.com/zh-tw/tools/lost-sector/{level}', 'version': source['version']},
        'map': {'width': zone['width'], 'height': zone['height'], 'rows': rows, 'entities': entities},
        'actors': actors, 'initialState': initial, 'steps': steps, 'frames': frames,
    }


def clean(value):
    """递归去掉空显示字段，减少 48 关构建体积，不删除 false、0 或空路线等业务状态。"""
    if isinstance(value, dict):
        return {key: clean(item) for key, item in value.items()}
    if isinstance(value, list):
        return [clean(item) for item in value]
    return value


def main():
    """按普通与 EX 关卡清单生成全部 JSON，并在结束时报告步骤、路线和文件总量。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cache', type=Path, default=Path('tmp/lost_sector_source'))
    parser.add_argument('--output', type=Path, default=Path('webui/public/lost-sector/sectors'))
    parser.add_argument('--offline', action='store_true')
    parser.add_argument('--refresh', action='store_true')
    args = parser.parse_args()
    if args.offline and not args.cache.exists():
        raise SystemExit('离线模式缺少缓存目录')
    args.output.mkdir(parents=True, exist_ok=True)
    total_steps = 0
    total_routes = 0
    for level in LEVEL_IDS:
        if args.offline:
            payload = json.loads((args.cache / f'{level}.json').read_text(encoding='utf-8'))
        else:
            payload = fetch_payload(level, args.cache, args.refresh)
        converted = clean(convert_level(level, payload))
        (args.output / f'{level}.json').write_text(json.dumps(converted, ensure_ascii=False, separators=(',', ':')), encoding='utf-8')
        total_steps += len(converted['steps'])
        total_routes += sum(len(frame.get('routes') or []) for frame in converted['frames'])
        print(f"{level}: {len(converted['steps'])} steps, {len(converted['actors'])} actors")
    print(f'完成 {len(LEVEL_IDS)} 关，{total_steps} 步，{total_routes} 条路线段')


if __name__ == '__main__':
    main()
