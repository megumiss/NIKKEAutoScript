"""把 NikkeHub 迷失地区完整导出数据转换为 NKAS v2 逐帧攻略包。

数据源为 `lost-sector-solver.zip` 中的 `manifest.json` 与 `levels/*.json`，也可直接
传入已解压目录。本脚本只做确定性结构化整理：使用仓库内置的 OpenCC 词表将攻略文案
转换为简体中文，保留所有稳定 ID，把源帧的稀疏运行时快照消解为完整状态并重编码为
初始状态加逐帧增量补丁，同时生成无需加载整关即可服务目录页的 `catalog.json`。

用法：
    python dev_tools/lost_sector/import_nikkehub.py
    python dev_tools/lost_sector/import_nikkehub.py --source <zip或解压目录> --output <输出目录>
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import zipfile
from collections import Counter
from pathlib import Path
from typing import Any

LEVEL_IDS = [str(index) for index in range(1, 32)] + [f'ex-{index:02d}' for index in range(1, 18)]
SECTOR_ORDER = [
    '1', '2', '3', '4', '5', 'ex-01', '6', '7', '8', '9', '10', 'ex-02',
    '11', '12', '13', 'ex-03', '14', 'ex-04', 'ex-05', '15', '16', '17', '18', 'ex-06',
    '19', '20', '21', 'ex-07', '22', 'ex-08', '23', '24', '25', 'ex-09', '26', 'ex-10',
    'ex-11', 'ex-12', 'ex-13', 'ex-14', '27', 'ex-15', '28', 'ex-16', '29', 'ex-17', '30', '31',
]

TILE_CHARS = {'floor': '.', 'flight': '~', 'void': ' '}
ROBOT_NAMES = {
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
ROBOT_COLORS = {
    'basic': '#9fb3c8',
    'flyCarry': '#62d0ff',
    'punch': '#ff8a70',
    'hack': '#c792ea',
    'transport': '#ffd166',
    'repair': '#70dfa0',
    'insulator': '#75a7ff',
    'bridgeWalker': '#d6b778',
    'bridgeFlyer': '#64e5ff',
}
SQUAD_COLORS = ['#48b8ff', '#b28dff', '#5ee6a8', '#ff9f68']
KIND_LABELS = {
    'basic': '基本机器人',
    'flyCarry': '飞行搬运',
    'punch': '拳击机器人',
    'hack': '黑客机器人',
    'transport': '运输机器人',
    'repair': '修理机器人',
    'insulator': '绝缘机器人',
    'bridgeWalker': '地面架桥',
    'bridgeFlyer': '飞行架桥',
    'squad': '小队',
}

DICTIONARY_DIR = Path(__file__).resolve().parent / 'dictionaries'
DEFAULT_SOURCE = Path(__file__).resolve().parents[2].parent / 'scan-reports' / 'lost-sector-solver.zip'
DEFAULT_OUTPUT = Path(__file__).resolve().parents[2] / 'data' / 'resources' / 'lost-sector'
DEFAULT_MAPS = Path(__file__).resolve().parents[3] / 'lost-sector-map' / 'data' / 'maps.js'


def load_portal_sets() -> dict[str, list[dict[str, Any]]]:
    """读取本地地图查看器中的成对电梯方向数据；文件缺失时返回空映射。"""
    if not DEFAULT_MAPS.is_file():
        return {}
    text = DEFAULT_MAPS.read_text(encoding='utf-8-sig')
    start, end = text.find('['), text.rfind(']')
    if start < 0 or end < start:
        return {}
    try:
        maps = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return {}
    result: dict[str, list[dict[str, Any]]] = {}
    for item in maps:
        sets = item.get('portalSets') if isinstance(item, dict) else None
        if not isinstance(sets, list):
            continue
        result[str(item.get('id', ''))] = [
            {
                'enter': str(entry.get('enter', '')),
                'exit': str(entry.get('exit', '')),
                'portalType': int(entry.get('portalType', 0) or 0),
                'reverseState': int(entry.get('reverseState', 0) or 0),
            }
            for entry in sets if isinstance(entry, dict) and entry.get('enter') and entry.get('exit')
        ]
    return result


class TraditionalToSimplified:
    """基于 OpenCC 发行词表实现无第三方运行时依赖的繁转简器。

    TSPhrases 采用最长短语优先匹配，剩余字符通过 TSCharacters 单字映射转换。
    英文、数字、标点和 P-1、D-2 等稳定 ID 不会被改动。
    """

    def __init__(self, dictionary_dir: Path = DICTIONARY_DIR) -> None:
        self.phrases: dict[str, str] = {}
        self.chars: dict[str, str] = {}
        phrases_path = dictionary_dir / 'TSPhrases.txt'
        chars_path = dictionary_dir / 'TSCharacters.txt'
        if phrases_path.exists():
            for line in phrases_path.read_text(encoding='utf-8').splitlines():
                if not line.strip() or '\t' not in line:
                    continue
                source, target = line.split('\t', 1)
                if source and target:
                    self.phrases[source] = target.split()[0]
        if chars_path.exists():
            for line in chars_path.read_text(encoding='utf-8').splitlines():
                if not line.strip() or '\t' not in line:
                    continue
                source, target = line.split('\t', 1)
                if len(source) == 1 and target:
                    self.chars[source] = target.split()[0]
        self.max_phrase = max((len(key) for key in self.phrases), default=1)

    def convert(self, value: Any) -> str:
        """将任意标量转为字符串并输出简体中文，None 返回空字符串。"""
        if value is None:
            return ''
        text = str(value)
        if not text:
            return ''
        output: list[str] = []
        index = 0
        length = len(text)
        while index < length:
            matched = False
            upper = min(self.max_phrase, length - index)
            for size in range(upper, 1, -1):
                token = text[index:index + size]
                replacement = self.phrases.get(token)
                if replacement is not None:
                    output.append(replacement)
                    index += size
                    matched = True
                    break
            if matched:
                continue
            char = text[index]
            output.append(self.chars.get(char, char))
            index += 1
        return ''.join(output)


def raw_list(value: Any) -> list[Any]:
    """只接受真实 JSON 数组，把 `$undefined` 和缺失字段统一视为空列表。"""
    return value if isinstance(value, list) else []


def raw_number(value: Any) -> int | float | None:
    """读取真实数字并排除 `$undefined`、布尔值和 NaN。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float('inf'), float('-inf')):
        return None
    return value


def rounded(value: float) -> float:
    """把源数据中浮点误差较大的时间值压缩到三位小数，便于静态 JSON 重复生成。"""
    return round(float(value), 3)


def compact_point(value: dict[str, Any], *, keep_size: bool = False) -> dict[str, Any]:
    """提取坐标点；路线点可选择保留原 2×2 或门框宽高用于动画锚点。"""
    result: dict[str, Any] = {'x': int(value.get('x', 0)), 'y': int(value.get('y', 0))}
    if keep_size:
        width = raw_number(value.get('w'))
        height = raw_number(value.get('h'))
        if width is not None:
            result['w'] = int(width)
        if height is not None:
            result['h'] = int(height)
    return result


def relative_cell(value: dict[str, Any]) -> dict[str, int]:
    """将对象内部格子压成纯 x/y 坐标，去掉重复且无用的 zoneId。"""
    return {'x': int(value.get('x', 0)), 'y': int(value.get('y', 0))}


def translate_optional(value: Any, translator: TraditionalToSimplified) -> str | None:
    """转换可选攻略文案，空值保持 None 以减小导出体积。"""
    if value is None or value == '':
        return None
    return translator.convert(value)


def convert_terminal(terminal: dict[str, Any]) -> dict[str, Any]:
    """规范控制台定义，保留旋转桥与骰子机关的全部几何和颜色信息。"""
    result: dict[str, Any] = {
        'id': str(terminal['id']),
        'x': int(terminal.get('x', 0)),
        'y': int(terminal.get('y', 0)),
    }
    rotate = terminal.get('rotate')
    if isinstance(rotate, dict):
        bridges: list[dict[str, Any]] = []
        for bridge in raw_list(rotate.get('bridges')):
            area = bridge.get('area') or {}
            bridges.append({
                'area': {
                    'x': int(area.get('x', 0)),
                    'y': int(area.get('y', 0)),
                    'size': int(area.get('size', 0)),
                },
                'cells': [relative_cell(cell) for cell in raw_list(bridge.get('cells'))],
            })
        entry: dict[str, Any] = {'bridges': bridges}
        if isinstance(rotate.get('direction'), str):
            entry['direction'] = rotate['direction']
        result['rotate'] = entry
    dice = terminal.get('dice')
    if isinstance(dice, dict):
        area = dice.get('area') or {}
        faces_list: list[dict[str, Any]] = []
        for die in raw_list(dice.get('dice')):
            faces_list.append({
                'x': int(die.get('x', 0)),
                'y': int(die.get('y', 0)),
                'faces': {str(key): str(value) for key, value in (die.get('faces') or {}).items()},
            })
        tiles: list[dict[str, Any]] = []
        for tile in raw_list(dice.get('tiles')):
            item: dict[str, Any] = {
                'x': int(tile.get('x', 0)),
                'y': int(tile.get('y', 0)),
                'color': str(tile.get('color', '')),
            }
            if raw_number(tile.get('order')) is not None:
                item['order'] = int(tile['order'])
            tiles.append(item)
        result['dice'] = {
            'area': {
                'x': int(area.get('x', 0)),
                'y': int(area.get('y', 0)),
                'w': int(area.get('w', 0)),
                'h': int(area.get('h', 0)),
            },
            'dice': faces_list,
            'tiles': tiles,
        }
    return result


def convert_map(source: dict[str, Any]) -> dict[str, Any]:
    """把源地图拆分为强类型数组，同时将地形压缩为每行一个字符的字符串。"""
    zones = raw_list(source.get('zones'))
    zone = zones[0] if zones else {'width': 0, 'height': 0, 'tiles': []}
    rows = [
        ''.join(TILE_CHARS.get(tile, ' ') for tile in row)
        for row in raw_list(zone.get('tiles'))
    ]

    plates: list[dict[str, Any]] = []
    for plate in raw_list(source.get('plates')):
        item: dict[str, Any] = {
            'id': str(plate['id']),
            'x': int(plate.get('x', 0)),
            'y': int(plate.get('y', 0)),
            'kind': str(plate.get('kind', 'latch')),
        }
        for field in ('requiredMembers', 'initialColor', 'initialOpenColor'):
            if plate.get(field) not in (None, '$undefined'):
                item[field] = plate[field]
        timed = plate.get('timed')
        if isinstance(timed, dict):
            timed_item: dict[str, Any] = {}
            seconds = raw_number(timed.get('seconds'))
            if seconds is not None:
                timed_item['seconds'] = seconds
            if timed.get('color'):
                timed_item['color'] = str(timed['color'])
            item['timed'] = timed_item
        if plate.get('broken') is True:
            item['broken'] = True
        plates.append(item)

    doors: list[dict[str, Any]] = []
    for door in raw_list(source.get('doors')):
        item = {
            'id': str(door['id']),
            'x': int(door.get('x', 0)),
            'y': int(door.get('y', 0)),
            'kind': str(door.get('kind', 'plain')),
            'orientation': str(door.get('orientation', 'horizontal')),
            'defaultOpen': bool(door.get('defaultOpen')),
        }
        if door.get('timedColor') not in (None, '$undefined'):
            item['timedColor'] = str(door['timedColor'])
        doors.append(item)

    portals = [
        {'id': str(portal['id']), 'x': int(portal.get('x', 0)), 'y': int(portal.get('y', 0))}
        for portal in raw_list(source.get('portals'))
    ]

    terminals = [convert_terminal(terminal) for terminal in raw_list(source.get('terminals'))]

    rock_clusters = [
        {
            'id': str(cluster['id']),
            'cells': [relative_cell(cell) for cell in raw_list(cluster.get('cells'))],
        }
        for cluster in raw_list(source.get('rockClusters'))
    ]

    hard_rocks = [
        {'id': str(rock['id']), 'x': int(rock.get('x', 0)), 'y': int(rock.get('y', 0))}
        for rock in raw_list(source.get('hardRocks'))
    ]

    bridges: list[dict[str, Any]] = []
    for bridge in raw_list(source.get('bridges')):
        item = {
            'id': str(bridge['id']),
            'color': str(bridge.get('color', 'blue')),
            'buttonX': int(bridge.get('buttonX', 0)),
            'buttonY': int(bridge.get('buttonY', 0)),
            'presentCells': [relative_cell(cell) for cell in raw_list(bridge.get('presentCells'))],
            'absentCells': [relative_cell(cell) for cell in raw_list(bridge.get('absentCells'))],
        }
        bridges.append(item)

    raptures: list[dict[str, Any]] = []
    for cluster in raw_list(source.get('raptureClusters')):
        item = {
            'id': str(cluster['id']),
            'blocks': [relative_cell(block) for block in raw_list(cluster.get('blocks'))],
        }
        if raw_number(cluster.get('requiredMembers')) is not None:
            item['requiredMembers'] = int(cluster['requiredMembers'])
        if raw_number(cluster.get('power')) is not None:
            item['power'] = int(cluster['power'])
        raptures.append(item)

    def simple_boxes(key: str) -> list[dict[str, Any]]:
        return [
            {'id': str(box['id']), 'x': int(box.get('x', 0)), 'y': int(box.get('y', 0))}
            for box in raw_list(source.get(key))
        ]

    capacity_pads = [
        {
            'id': str(pad['id']),
            'x': int(pad.get('x', 0)),
            'y': int(pad.get('y', 0)),
            'members': int(pad.get('members', 0)),
        }
        for pad in raw_list(source.get('capacityPads'))
    ]

    goals = [
        {
            'id': str(goal['id']),
            'x': int(goal.get('x', 0)),
            'y': int(goal.get('y', 0)),
            'kind': str(goal.get('kind', 'normal')),
        }
        for goal in raw_list(source.get('goals'))
    ]

    result: dict[str, Any] = {
        'width': int(zone.get('width', 0)),
        'height': int(zone.get('height', 0)),
        'rows': rows,
        'version': str(source.get('version', '')),
        'plates': plates,
        'doors': doors,
        'portals': portals,
        'terminals': terminals,
        'rockClusters': rock_clusters,
        'hardRocks': hard_rocks,
        'bridges': bridges,
        'raptureClusters': raptures,
        'carryBoxes': simple_boxes('carryBoxes'),
        'hackBoxes': simple_boxes('hackBoxes'),
        'bombBoxes': simple_boxes('bombBoxes'),
        'capacityPads': capacity_pads,
        'goals': goals,
    }
    maximum = raw_number(source.get('initialMaxMembers'))
    if isinstance(maximum, int):
        result['initialMaxMembers'] = maximum
    timed_cell = raw_number(source.get('timedSecondsPerCell'))
    if timed_cell is not None:
        result['timedSecondsPerCell'] = timed_cell
    result['id'] = str(source.get('id', ''))
    result['robotsAvailable'] = [str(robot) for robot in raw_list(source.get('robotsAvailable'))]
    for key in ('plateGroups', 'effects', 'walls', 'wallCells', 'portalEdges', 'transportLinks', 'electricCells'):
        values = raw_list(source.get(key))
        if values:
            result[key] = copy.deepcopy(values)
    return result


ROBOT_WEIGHTS = {'punch': 3}
RUNTIME_FIELDS = (
    'rocksBroken',
    'bombBoxesArmed',
    'boxesCollected',
    'latchActivated',
    'terminalsHacked',
    'defeatedRaptures',
    'hackBoxesCharged',
    'andLatchActivated',
)
POSITION_FIELDS = ('bombBoxPositions', 'hackBoxPositions', 'carryBoxPositions')
CARRIED_FIELDS = ('carriedBombBoxes', 'carriedHackBoxes')


def build_squad_names(frames: list[Any], translator: TraditionalToSimplified) -> dict[str, str]:
    """收集源攻略各帧出现的编队显示名，保留首次出现的中文名称并转为简体。"""
    names: dict[str, str] = {}
    for frame in frames:
        if not isinstance(frame, dict):
            continue
        for squad in raw_list(frame.get('squad')):
            actor_id = str(squad.get('id', ''))
            raw_name = squad.get('name')
            if actor_id and raw_name not in (None, '', '$undefined') and actor_id not in names:
                names[actor_id] = translator.convert(raw_name)
    return names


def build_initial_squad_members(frames: list[Any]) -> dict[str, int]:
    """读取第零帧中的编队人数；未给出时返回空表，由角色定义使用五人默认值。"""
    members: dict[str, int] = {}
    if not frames or not isinstance(frames[0], dict):
        return members
    for squad in raw_list(frames[0].get('squad')):
        actor_id = str(squad.get('id', ''))
        count = raw_number(squad.get('members'))
        if actor_id and count is not None:
            members[actor_id] = int(count)
    return members


def convert_actors(
    raw_actors: list[Any],
    frames: list[Any],
    translator: TraditionalToSimplified,
) -> list[dict[str, Any]]:
    """把实际出场单位规范为带中文名、主题色和重量语义的角色定义。"""
    squad_names = build_squad_names(frames, translator)
    initial_members = build_initial_squad_members(frames)
    kind_totals = Counter(str(actor.get('kind', 'basic')) for actor in raw_actors)
    squad_index = 0
    result: list[dict[str, Any]] = []

    for actor in raw_actors:
        actor_id = str(actor.get('id', ''))
        kind = str(actor.get('kind', 'basic'))
        suffix = actor_id.rsplit('-', 1)[-1]
        count_value = raw_number(actor.get('count'))
        count = int(count_value) if count_value is not None else None

        if kind == 'squad':
            name = squad_names.get(actor_id)
            if not name:
                name = f'小队 {suffix}' if suffix.isdigit() else '小队'
            members = initial_members.get(actor_id, 5)
            color = SQUAD_COLORS[squad_index % len(SQUAD_COLORS)]
            squad_index += 1
            result.append({
                'id': actor_id,
                'kind': kind,
                'role': 'squad',
                'name': name,
                'x': int(actor.get('x', 0)),
                'y': int(actor.get('y', 0)),
                'color': color,
                'members': members,
                'weight': members,
                'count': None,
            })
            continue

        base_name = ROBOT_NAMES.get(kind, KIND_LABELS.get(kind, kind))
        name = base_name
        if kind_totals[kind] > 1 and suffix.isdigit() and suffix != '1':
            name = f'{base_name} {suffix}'
        unit_weight = count if count is not None else ROBOT_WEIGHTS.get(kind, 1)
        result.append({
            'id': actor_id,
            'kind': kind,
            'role': 'robot',
            'robotType': kind,
            'name': name,
            'x': int(actor.get('x', 0)),
            'y': int(actor.get('y', 0)),
            'color': ROBOT_COLORS.get(kind, '#9fb3c8'),
            'members': None,
            'weight': unit_weight,
            'count': count,
        })
    return result


def create_initial_state(map_data: dict[str, Any], actors: list[dict[str, Any]]) -> dict[str, Any]:
    """构造消解源帧之前的运行时基线，所有键保持固定顺序便于稳定差分。"""
    color_states: dict[str, str] = {}
    for plate in raw_list(map_data.get('plates')):
        if plate.get('kind') == 'toggleColor' and plate.get('initialColor') not in (None, '$undefined'):
            color_states[str(plate['id'])] = str(plate['initialColor'])
    return {
        'actors': {actor['id']: {'x': actor['x'], 'y': actor['y']} for actor in actors},
        'squads': {
            actor['id']: {'name': actor['name'], 'members': int(actor.get('members') or 5)}
            for actor in actors if actor.get('role') == 'squad'
        },
        'embarked': {actor['id']: None for actor in actors},
        'colorStates': color_states,
        'rocksBroken': [],
        'bombBoxesArmed': [],
        'boxesCollected': [],
        'latchActivated': [],
        'terminalsHacked': [],
        'bombBoxPositions': {},
        'carriedBombBoxes': {},
        'carriedHackBoxes': {},
        'defeatedRaptures': [],
        'hackBoxPositions': {},
        'hackBoxesCharged': [],
        'andLatchActivated': [],
        'carryBoxPositions': {},
        'open': [],
        'maxMembers': 0,
        'goalMet': False,
    }


def apply_source_frame(
    state: dict[str, Any],
    frame: dict[str, Any],
    actor_ids: list[str],
    translator: TraditionalToSimplified,
) -> None:
    """把源帧的稀疏运行时快照原地叠加到完整状态；列表字段在出现时整体替换。"""
    runtime = frame.get('rt') if isinstance(frame.get('rt'), dict) else {}

    for actor in raw_list(runtime.get('actors')):
        actor_id = str(actor.get('id', ''))
        if actor_id in state['actors']:
            state['actors'][actor_id] = {'x': int(actor.get('x', 0)), 'y': int(actor.get('y', 0))}

    if isinstance(frame.get('squad'), list):
        for squad in frame['squad']:
            if not isinstance(squad, dict):
                continue
            actor_id = str(squad.get('id', ''))
            if actor_id not in state['squads']:
                continue
            entry = state['squads'][actor_id]
            if squad.get('name') not in (None, '', '$undefined'):
                entry['name'] = translator.convert(squad['name'])
            members = raw_number(squad.get('members'))
            if members is not None:
                entry['members'] = int(members)

    latches = runtime.get('latchActivated')
    if isinstance(latches, list):
        state['latchActivated'] = [str(item) for item in latches if item is not None]
        for token in state['latchActivated']:
            if not token.startswith('fm:'):
                continue
            parts = token.split(':', 2)
            if len(parts) != 3 or parts[1] not in state['squads']:
                continue
            members = raw_number(parts[2])
            if members is not None:
                state['squads'][parts[1]]['members'] = int(members)

    for field in RUNTIME_FIELDS:
        if field == 'latchActivated' or not isinstance(runtime.get(field), list):
            continue
        state[field] = [str(item) for item in runtime[field] if item is not None]

    if isinstance(runtime.get('colorStates'), dict):
        state['colorStates'] = {
            str(key): str(value) for key, value in runtime['colorStates'].items()
            if value not in (None, '$undefined')
        }

    if isinstance(runtime.get('embarked'), dict):
        embarked: dict[str, str | None] = {actor_id: None for actor_id in actor_ids}
        for actor_id, carrier_id in runtime['embarked'].items():
            if str(actor_id) in embarked:
                embarked[str(actor_id)] = str(carrier_id) if carrier_id not in (None, '$undefined') else None
        state['embarked'] = embarked

    for field in POSITION_FIELDS:
        value = runtime.get(field)
        if not isinstance(value, dict):
            continue
        positions: dict[str, dict[str, int] | None] = {}
        for box_id, point in value.items():
            valid_point = (
                isinstance(point, dict)
                and raw_number(point.get('x')) is not None
                and raw_number(point.get('y')) is not None
            )
            positions[str(box_id)] = (
                {'x': int(point['x']), 'y': int(point['y'])} if valid_point else None
            )
        state[field] = positions

    for field in CARRIED_FIELDS:
        value = runtime.get(field)
        if not isinstance(value, dict):
            continue
        state[field] = {
            str(carrier_id): str(box_id) for carrier_id, box_id in value.items()
            if box_id not in (None, '$undefined')
        }

    if isinstance(frame.get('open'), list):
        state['open'] = [str(item) for item in frame['open'] if item is not None]


def compute_max_members(state: dict[str, Any], base_capacity: int, pads_by_id: dict[str, Any]) -> int:
    """按初始容量与当前已激活扩容格计算编队人数上限；多块扩容格取可用最大值。"""
    maximum = max(int(base_capacity), 0)
    for token in state.get('latchActivated', []):
        pad = pads_by_id.get(token)
        if pad is not None:
            maximum = max(maximum, int(pad.get('members', 0)))
    return maximum


def diff_state(previous: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """生成相邻完整运行时状态之间的最小顶层增量，数组和字典值均为完整快照。"""
    return {
        key: copy.deepcopy(value)
        for key, value in current.items()
        if previous.get(key) != value
    }


def materialize_frames(
    map_data: dict[str, Any],
    raw_frames: list[Any],
    actors: list[dict[str, Any]],
    translator: TraditionalToSimplified,
    goal_met: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """消解全部源帧并返回完整状态序列与首帧全量加后续增量的补丁序列。"""
    state = create_initial_state(map_data, actors)
    actor_ids = [actor['id'] for actor in actors]
    pads_by_id = {
        str(pad.get('id')): pad for pad in raw_list(map_data.get('capacityPads'))
        if pad.get('id') is not None
    }
    initial_max = raw_number(map_data.get('initialMaxMembers'))
    base_capacity: int | None = int(initial_max) if initial_max is not None else None
    states: list[dict[str, Any]] = []
    patches: list[dict[str, Any]] = []
    previous: dict[str, Any] | None = None

    for index, frame in enumerate(raw_frames):
        safe_frame = frame if isinstance(frame, dict) else {}
        apply_source_frame(state, safe_frame, actor_ids, translator)
        if base_capacity is None:
            base_capacity = sum(int(squad.get('members') or 0) for squad in state['squads'].values())
        state['maxMembers'] = compute_max_members(state, base_capacity, pads_by_id)
        state['goalMet'] = bool(goal_met and index == len(raw_frames) - 1)
        snapshot = copy.deepcopy(state)
        states.append(snapshot)
        patches.append(copy.deepcopy(snapshot) if previous is None else diff_state(previous, snapshot))
        previous = snapshot

    return states, patches


def convert_segments(raw_value: Any, translator: TraditionalToSimplified) -> list[dict[str, Any]]:
    """规范步骤富文本分段；文字和中文标签转简体，稳定 ID 与 locate 保持原样。"""
    result: list[dict[str, Any]] = []
    for segment in raw_list(raw_value):
        if not isinstance(segment, dict):
            continue
        item: dict[str, Any] = {}
        if segment.get('text') not in (None, '$undefined'):
            item['text'] = translator.convert(segment['text'])
        if segment.get('chip') not in (None, '$undefined'):
            item['chip'] = translator.convert(segment['chip'])
        for key in ('role', 'locate', 'tint'):
            if segment.get(key) not in (None, '$undefined'):
                item[key] = str(segment[key])
        if item:
            result.append(item)
    return result


def convert_pre_moves(raw_value: Any) -> list[dict[str, Any]]:
    """把步骤附带的预移动目标压成角色 ID 与坐标，供地图高亮和目标面板消费。"""
    result: list[dict[str, Any]] = []
    for move in raw_list(raw_value):
        if not isinstance(move, dict):
            continue
        point = move.get('at') if isinstance(move.get('at'), dict) else {}
        if raw_number(point.get('x')) is None or raw_number(point.get('y')) is None:
            continue
        item: dict[str, Any] = {
            'x': int(point['x']),
            'y': int(point['y']),
        }
        actor_id = move.get('actorId') or move.get('actor')
        if actor_id not in (None, '$undefined'):
            item['actorId'] = str(actor_id)
        result.append(item)
    return result


def convert_index_list(raw_value: Any) -> list[int]:
    """过滤源步骤中的路径或箭头索引，只保留真实整数坐标之外的序号数组。"""
    result: list[int] = []
    for value in raw_list(raw_value):
        number = raw_number(value)
        if number is not None:
            result.append(int(number))
    return result


def convert_steps(
    raw_steps: list[Any],
    raw_dice: Any,
    translator: TraditionalToSimplified,
) -> list[dict[str, Any]]:
    """转换全部攻略步骤并把骰子指令按 step 序号挂到对应步骤卡片。"""
    dice_by_step: dict[int, list[dict[str, str]]] = {}
    for entry in raw_list(raw_dice):
        if not isinstance(entry, dict):
            continue
        number = raw_number(entry.get('step'))
        if number is None:
            continue
        rolls = entry.get('rolls')
        console_id = entry.get('consoleId')
        if rolls in (None, '$undefined') or console_id in (None, '$undefined'):
            continue
        dice_by_step.setdefault(int(number), []).append({
            'rolls': str(rolls),
            'consoleId': str(console_id),
            'label': translator.convert(rolls),
        })

    result: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_list(raw_steps)):
        step: dict[str, Any] = {
            'index': index,
            'text': translator.convert(raw.get('text', '')),
            'segments': convert_segments(raw.get('segments'), translator),
        }
        if raw.get('actorId') not in (None, '$undefined'):
            step['actorId'] = str(raw['actorId'])
        hint = translate_optional(raw.get('hint'), translator)
        if hint:
            step['hint'] = hint
        part = raw.get('part')
        if isinstance(part, str):
            step['part'] = part
        else:
            number = raw_number(part)
            if number is not None:
                step['part'] = int(number) if float(number).is_integer() else number
        pre_moves = convert_pre_moves(raw.get('preMoves'))
        if pre_moves:
            step['preMoves'] = pre_moves
        for source_key, target_key in (('pathIndices', 'pathIndices'), ('arrowIndices', 'arrowIndices')):
            indices = convert_index_list(raw.get(source_key))
            if indices:
                step[target_key] = indices
        if index in dice_by_step:
            step['dice'] = dice_by_step[index]
        result.append(step)
    return result


def collect_raw_path_segments(frame: dict[str, Any]) -> list[dict[str, Any]]:
    """展开单帧 paths 下的路线分段并保留源顺序，供轨道分组和角色匹配使用。"""
    paths = frame.get('paths')
    if not isinstance(paths, dict):
        return []
    segments: list[dict[str, Any]] = []
    for path in paths.values():
        if not isinstance(path, dict):
            continue
        for segment in raw_list(path.get('segments')):
            if isinstance(segment, dict) and raw_list(segment.get('points')):
                segments.append(segment)
    return segments


def group_path_segments(segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按源数据 track 拆分同帧并行路线；未标 track 的普通帧合并为单组。"""
    if not segments:
        return []
    if not any('track' in segment for segment in segments):
        return [{'track': None, 'segments': segments}]

    groups: dict[int, list[dict[str, Any]]] = {}
    for segment in segments:
        number = raw_number(segment.get('track'))
        key = int(number) if number is not None else 0
        groups.setdefault(key, []).append(segment)
    return [{'track': key, 'segments': groups[key]} for key in sorted(groups)]


def route_group_points(group: dict[str, Any]) -> list[dict[str, Any]]:
    """按顺序拼接一组路线段的全部路径点，用于起点、终点和角色匹配评分。"""
    points: list[dict[str, Any]] = []
    for segment in group['segments']:
        for point in raw_list(segment.get('points')):
            if isinstance(point, dict):
                points.append(compact_point(point, keep_size=True))
    return points


def effective_actor_position(state: dict[str, Any], actor_id: str) -> dict[str, Any]:
    """返回角色在画面上的有效位置；搭载状态下使用运输工具当前位置，避免沿用旧坐标。"""
    actors = state.get('actors') if isinstance(state.get('actors'), dict) else {}
    embarked = state.get('embarked') if isinstance(state.get('embarked'), dict) else {}
    carrier_id = embarked.get(actor_id)
    if carrier_id and carrier_id in actors:
        return actors[carrier_id]
    return actors.get(actor_id) or {}


def route_actor_score(
    actor_id: str,
    start: dict[str, Any],
    end: dict[str, Any],
    before_state: dict[str, Any],
    after_state: dict[str, Any],
    preferred_actor: str | None,
) -> float:
    """按有效起终点距离和本帧位移给候选角色打分，分值越低越可能是路线执行者。"""
    origin = effective_actor_position(before_state, actor_id)
    destination = effective_actor_position(after_state, actor_id) or origin
    sx, sy = int(origin.get('x', 0)), int(origin.get('y', 0))
    ex, ey = int(destination.get('x', 0)), int(destination.get('y', 0))
    start_dist = abs(sx - int(start.get('x', 0))) + abs(sy - int(start.get('y', 0)))
    end_dist = abs(ex - int(end.get('x', 0))) + abs(ey - int(end.get('y', 0)))
    moved = abs(ex - sx) + abs(ey - sy)
    score = start_dist * 1.25 + end_dist * 2.0 + (0.0 if moved > 0 else 4.0)
    if preferred_actor and actor_id == preferred_actor:
        score -= 1.2
    return score


def match_group_actor(
    group: dict[str, Any],
    step: dict[str, Any] | None,
    before_state: dict[str, Any],
    after_state: dict[str, Any],
    *,
    prefer_step_actor: bool = True,
) -> str | None:
    """为一组路线挑选实际执行角色；单轨步骤优先信任源步骤 actorId，多轨并行时按有效起终点评分。"""
    points = route_group_points(group)
    preferred = step.get('actorId') if step else None
    before_actors = before_state.get('actors') if isinstance(before_state.get('actors'), dict) else {}
    if not points:
        return preferred
    if prefer_step_actor and preferred and preferred in before_actors:
        return preferred
    candidates = [
        (route_actor_score(actor_id, points[0], points[-1], before_state, after_state, preferred), actor_id)
        for actor_id in before_actors
    ]
    return min(candidates)[1] if candidates else preferred


def convert_routes(
    frame: dict[str, Any],
    step: dict[str, Any] | None,
    before_state: dict[str, Any],
    after_state: dict[str, Any],
    translator: TraditionalToSimplified,
) -> list[dict[str, Any]]:
    """把一帧 paths 转成带匹配角色、可保留轨道、虚线和时间轴的路线段列表。"""
    routes: list[dict[str, Any]] = []
    groups = group_path_segments(collect_raw_path_segments(frame))
    for group in groups:
        actor_id = match_group_actor(
            group,
            step,
            before_state,
            after_state,
            prefer_step_actor=len(groups) == 1,
        )
        for segment in group['segments']:
            points = [
                compact_point(point, keep_size=True)
                for point in raw_list(segment.get('points')) if isinstance(point, dict)
            ]
            if not points:
                continue
            route: dict[str, Any] = {
                'actorId': actor_id,
                'dashed': bool(segment.get('dashed')),
                'points': points,
            }
            if segment.get('pre') is True:
                route['pre'] = True
            if raw_number(segment.get('track')) is not None:
                route['track'] = int(segment['track'])
            times = [rounded(value) for value in raw_list(segment.get('times')) if raw_number(value) is not None]
            if times:
                route['times'] = times
            label = translate_optional(segment.get('label'), translator)
            if label:
                route['label'] = label
            routes.append(route)
    return routes


def convert_callouts(frame: dict[str, Any], translator: TraditionalToSimplified) -> list[dict[str, Any]]:
    """规范帧内目标框并翻译显示标签，保留 key 与 role 以便匹配实体和路线终点。"""
    result: list[dict[str, Any]] = []
    for raw in raw_list(frame.get('callouts')):
        if not isinstance(raw, dict):
            continue
        result.append({
            'x': int(raw.get('x', 0)),
            'y': int(raw.get('y', 0)),
            'w': int(raw.get('w', 1)),
            'h': int(raw.get('h', 1)),
            'key': str(raw.get('key', '')),
            'role': str(raw.get('role', 'target')),
            'label': translator.convert(raw.get('label', '')),
        })
    return result


def translate_deep(value: Any, translator: TraditionalToSimplified) -> Any:
    """递归翻译可选说明结构中的字符串，同时完整保留布尔值、数字、数组与对象层级。"""
    if isinstance(value, str):
        return translator.convert(value)
    if isinstance(value, list):
        return [translate_deep(item, translator) for item in value]
    if isinstance(value, dict):
        return {str(key): translate_deep(item, translator) for key, item in value.items()}
    return value


def count_map_objects(map_data: dict[str, Any]) -> int:
    """统计地图实体定义总数，供目录卡片在不加载整关时展示复杂度。"""
    keys = (
        'plates', 'doors', 'portals', 'terminals', 'rockClusters', 'hardRocks', 'bridges',
        'raptureClusters', 'carryBoxes', 'hackBoxes', 'bombBoxes', 'capacityPads', 'goals',
    )
    return sum(len(raw_list(map_data.get(key))) for key in keys)


def build_features(map_data: dict[str, Any], actors: list[dict[str, Any]]) -> list[str]:
    """根据实际出场角色与地图机关生成目录筛选用短标签，不把可用机器人混入实际阵容。"""
    features: list[str] = []
    kinds = {str(actor.get('kind')) for actor in actors}
    if sum(1 for actor in actors if actor.get('role') == 'squad') > 1:
        features.append('多小队')
    if 'transport' in kinds:
        features.append('运输')
    if 'flyCarry' in kinds:
        features.append('空运')
    if map_data.get('bridges'):
        features.append('动态桥')
    if map_data.get('capacityPads'):
        features.append('扩编格')
    terminals = raw_list(map_data.get('terminals'))
    if any(isinstance(terminal.get('rotate'), dict) for terminal in terminals):
        features.append('旋转桥')
    if any(isinstance(terminal.get('dice'), dict) for terminal in terminals):
        features.append('骰子')
    if map_data.get('bombBoxes'):
        features.append('炸弹')
    if map_data.get('raptureClusters'):
        features.append('战斗')
    return features


def build_terrain_preview(rows: list[str], columns: int = 14, lines: int = 8) -> list[str]:
    """把完整地形降采样成窄字符缩略图，目录卡片以真实地图轮廓而非装饰图展示关卡。"""
    points = [(x, y) for y, row in enumerate(rows) for x, value in enumerate(row) if value != ' ']
    if not points:
        return []
    min_x = min(point[0] for point in points)
    max_x = max(point[0] for point in points)
    min_y = min(point[1] for point in points)
    max_y = max(point[1] for point in points)
    width = max_x - min_x + 1
    height = max_y - min_y + 1
    scale = min(columns / width, lines / height)
    out_width = max(1, round(width * scale))
    out_height = max(1, round(height * scale))
    preview: list[str] = []
    for py in range(out_height):
        line: list[str] = []
        y0 = min_y + (py * height) // out_height
        y1 = min_y + max(1, -(-((py + 1) * height) // out_height))
        y1 = min(y1, max_y + 1)
        for px in range(out_width):
            x0 = min_x + (px * width) // out_width
            x1 = min_x + max(1, -(-((px + 1) * width) // out_width))
            x1 = min(x1, max_x + 1)
            has_floor = False
            has_flight = False
            for y in range(y0, y1):
                row = rows[y]
                for x in range(x0, x1):
                    if row[x] == '.':
                        has_floor = True
                    elif row[x] == '~':
                        has_flight = True
            line.append('.' if has_floor else ('~' if has_flight else ' '))
        preview.append(''.join(line))
    return preview


def normalize_source(raw_level: dict[str, Any], meta: dict[str, Any]) -> dict[str, Any]:
    """整理攻略来源元数据，保留地图版本、导出 schema 与原站链接以便溯源。"""
    raw_source = raw_level.get('source') if isinstance(raw_level.get('source'), dict) else {}
    source: dict[str, Any] = {
        'name': str(raw_source.get('name') or 'NikkeHub'),
        'url': str(raw_source.get('url') or ''),
        'mapVersion': str(raw_source.get('mapVersion') or meta.get('mapVersion') or ''),
    }
    schema_version = raw_number(raw_level.get('schemaVersion'))
    if schema_version is not None:
        source['exportSchemaVersion'] = int(schema_version)
    return source


def convert_level(
    level_id: str,
    meta: dict[str, Any],
    raw_level: dict[str, Any],
    translator: TraditionalToSimplified,
    fallback_order: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """把单个导出关卡转换成 v2 静态攻略包，并返回目录摘要与逐帧增量编码。"""
    raw_map = raw_level.get('map') if isinstance(raw_level.get('map'), dict) else {}
    solution = raw_level.get('solution') if isinstance(raw_level.get('solution'), dict) else {}
    guide = solution.get('guide') if isinstance(solution.get('guide'), dict) else {}
    raw_frames = [frame for frame in raw_list(solution.get('frames')) if isinstance(frame, dict)]
    raw_steps = raw_list(guide.get('steps'))
    initial = raw_level.get('initialState') if isinstance(raw_level.get('initialState'), dict) else {}
    raw_actors = raw_list(initial.get('actors'))
    if not raw_actors and raw_frames:
        runtime = raw_frames[0].get('rt') if isinstance(raw_frames[0].get('rt'), dict) else {}
        raw_actors = raw_list(runtime.get('actors'))

    map_data = convert_map(raw_map)
    actors = convert_actors(raw_actors, raw_frames, translator)
    steps = convert_steps(raw_steps, solution.get('dice'), translator)
    goal_met = solution.get('goalMet') is True
    states, patches = materialize_frames(map_data, raw_frames, actors, translator, goal_met)
    if len(raw_frames) != len(steps) + 1:
        raise ValueError(f'关卡 {level_id} 的 frames 数量应为 steps + 1，实际 {len(raw_frames)} / {len(steps)}')

    frames: list[dict[str, Any]] = []
    for index, raw_frame in enumerate(raw_frames):
        before_state = states[index]
        after_state = states[index + 1] if index + 1 < len(states) else before_state
        step = steps[index] if index < len(steps) else None
        frames.append({
            'index': index,
            'patch': patches[index],
            'routes': convert_routes(raw_frame, step, before_state, after_state, translator),
            'callouts': convert_callouts(raw_frame, translator),
        })

    order_value = raw_number(meta.get('order'))
    order = int(order_value) if order_value is not None else fallback_order
    kind = 'ex' if level_id.startswith('ex-') else 'normal'
    title = f'EX-{level_id[3:]}' if kind == 'ex' else f'SECTOR {level_id}'
    summary = translator.convert(guide.get('summary') or '')
    route_count = sum(len(frame['routes']) for frame in frames)
    object_count = count_map_objects(raw_map)
    dice_raw = raw_list(solution.get('dice'))
    dice = [
        {
            **({'step': int(raw_number(item.get('step')))} if raw_number(item.get('step')) is not None else {}),
            'rolls': str(item.get('rolls', '')),
            'consoleId': str(item.get('consoleId', '')),
        }
        for item in dice_raw if isinstance(item, dict)
    ]
    level: dict[str, Any] = {
        'schemaVersion': 2,
        'id': level_id,
        'order': order,
        'kind': kind,
        'title': title,
        'summary': summary,
        'source': normalize_source(raw_level, meta),
        'map': map_data,
        'actors': actors,
        'steps': steps,
        'frames': frames,
        'goalMet': goal_met,
        'dice': dice,
        'stats': {
            'steps': len(steps),
            'frames': len(frames),
            'actors': len(actors),
            'routes': route_count,
            'objects': object_count,
            'goals': len(map_data.get('goals', [])),
        },
    }
    advice = solution.get('squadAdvice')
    if advice not in (None, [], {}, '$undefined'):
        level['squadAdvice'] = translate_deep(advice, translator)

    catalog_entry: dict[str, Any] = {
        'id': level_id,
        'order': order,
        'kind': kind,
        'title': title,
        'file': f'{level_id}.json',
        'mapVersion': level['source']['mapVersion'],
        'summary': summary,
        'width': map_data['width'],
        'height': map_data['height'],
        'steps': len(steps),
        'frames': len(frames),
        'actors': len(actors),
        'routes': route_count,
        'objects': object_count,
        'goals': len(map_data.get('goals', [])),
        'features': build_features(map_data, actors),
        'robotTypes': sorted({str(actor.get('kind')) for actor in actors}),
        'preview': build_terrain_preview(map_data['rows']),
    }
    return level, catalog_entry


def load_json_bytes(payload: bytes) -> Any:
    """解码 UTF-8（兼容 BOM）JSON 字节，供 zip 与磁盘两种数据源共用。"""
    return json.loads(payload.decode('utf-8-sig'))


def load_source_bundle(source_path: Path) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """从导出 zip 或已解压目录读取 manifest 与全部关卡，缺少清单时按稳定关卡顺序补建。"""
    if source_path.is_file():
        with zipfile.ZipFile(source_path) as archive:
            names = set(archive.namelist())
            if 'manifest.json' in names:
                manifest = load_json_bytes(archive.read('manifest.json'))
            else:
                ids = [Path(name).stem for name in names if name.startswith('levels/') and name.endswith('.json')]
                ids.sort(key=lambda item: (SECTOR_ORDER.index(item) if item in SECTOR_ORDER else 999, item))
                manifest = {
                    'levels': [
                        {'id': level_id, 'order': index + 1, 'file': f'levels/{level_id}.json'}
                        for index, level_id in enumerate(ids)
                    ],
                }
            levels: dict[str, dict[str, Any]] = {}
            for index, meta in enumerate(raw_list(manifest.get('levels'))):
                level_id = str(meta.get('id') or Path(str(meta.get('file') or '')).stem)
                member = str(meta.get('file') or f'levels/{level_id}.json')
                if member not in names:
                    member = f'levels/{level_id}.json'
                if member not in names:
                    raise FileNotFoundError(f'压缩包中缺少关卡文件：{level_id}')
                levels[level_id] = load_json_bytes(archive.read(member))
            return manifest, levels

    if not source_path.exists():
        raise FileNotFoundError(f'数据源不存在：{source_path}')
    base = source_path.parent if source_path.name == 'levels' else source_path
    manifest_path = base / 'manifest.json'
    if manifest_path.is_file():
        manifest = load_json_bytes(manifest_path.read_bytes())
    else:
        direct_dir = source_path if source_path.name == 'levels' else base / 'levels'
        ids = [path.stem for path in direct_dir.glob('*.json')]
        ids.sort(key=lambda item: (SECTOR_ORDER.index(item) if item in SECTOR_ORDER else 999, item))
        manifest = {
            'levels': [
                {'id': level_id, 'order': index + 1, 'file': f'levels/{level_id}.json'}
                for index, level_id in enumerate(ids)
            ],
        }

    levels = {}
    for meta in raw_list(manifest.get('levels')):
        level_id = str(meta.get('id') or Path(str(meta.get('file') or '')).stem)
        explicit = meta.get('file')
        candidates = [
            base / str(explicit) if explicit else None,
            base / 'levels' / f'{level_id}.json',
            source_path / f'{level_id}.json',
        ]
        level_path = next((candidate for candidate in candidates if candidate and candidate.is_file()), None)
        if level_path is None:
            raise FileNotFoundError(f'解压目录中缺少关卡文件：{level_id}')
        levels[level_id] = load_json_bytes(level_path.read_bytes())
    return manifest, levels


def write_json(path: Path, value: Any, *, pretty: bool = False) -> None:
    """以 UTF-8、无多余空格且末尾换行的确定性格式写出 JSON，方便复用与查看差异。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    if pretty:
        text = json.dumps(value, ensure_ascii=False, indent=2)
    else:
        text = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    with path.open('w', encoding='utf-8', newline='\n') as handle:
        handle.write(text + '\n')


def parse_arguments(argv: list[str] | None = None) -> argparse.Namespace:
    """解析导入器参数；默认读取工作区上级目录的攻略 zip 并写入 SPA 静态目录。"""
    parser = argparse.ArgumentParser(description='把 NikkeHub 迷失地区导出包转换为 NKAS v2 攻略数据')
    parser.add_argument('--source', type=Path, default=DEFAULT_SOURCE, help='lost-sector-solver.zip 或解压目录')
    parser.add_argument('--output', type=Path, default=DEFAULT_OUTPUT, help='lost-sector 静态数据根目录')
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """执行全量转换，生成 48 关 v2 JSON 与目录 catalog，并输出核对后的规模摘要。"""
    args = parse_arguments(argv)
    translator = TraditionalToSimplified()
    manifest, raw_levels = load_source_bundle(args.source.resolve())
    metadata_by_id = {
        str(meta.get('id')): meta for meta in raw_list(manifest.get('levels'))
        if isinstance(meta, dict) and meta.get('id') is not None
    }
    portal_sets = load_portal_sets()
    ordered_ids = list(metadata_by_id)
    if not ordered_ids:
        ordered_ids = sorted(raw_levels, key=lambda item: (SECTOR_ORDER.index(item) if item in SECTOR_ORDER else 999, item))

    sectors_dir = args.output / 'sectors'
    catalog_levels: list[dict[str, Any]] = []
    total_steps = total_frames = total_actors = total_routes = total_objects = 0
    for index, level_id in enumerate(ordered_ids):
        if level_id not in raw_levels:
            raise KeyError(f'清单中的关卡 {level_id} 没有对应数据')
        level, entry = convert_level(
            level_id,
            metadata_by_id.get(level_id, {'id': level_id, 'order': index + 1}),
            raw_levels[level_id],
            translator,
            index + 1,
        )
        if level_id in portal_sets:
            level['map']['portalSets'] = portal_sets[level_id]
        write_json(sectors_dir / f'{level_id}.json', level)
        catalog_levels.append(entry)
        total_steps += entry['steps']
        total_frames += entry['frames']
        total_actors += entry['actors']
        total_routes += entry['routes']
        total_objects += entry['objects']

    catalog = {
        'schemaVersion': 2,
        'source': translate_deep(manifest.get('source') or {'name': 'NikkeHub'}, translator),
        'contents': translate_deep(manifest.get('contents') or {}, translator),
        'counts': {
            'levels': len(catalog_levels),
            'steps': total_steps,
            'frames': total_frames,
            'actors': total_actors,
            'routes': total_routes,
            'objects': total_objects,
        },
        'levels': catalog_levels,
    }
    write_json(args.output / 'catalog.json', catalog, pretty=True)
    print(
        f'已生成 {len(catalog_levels)} 关：{total_steps} 步，{total_frames} 帧，'
        f'{total_actors} 个角色，{total_routes} 段路线。'
    )
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
