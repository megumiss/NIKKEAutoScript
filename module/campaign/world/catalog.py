"""campaign 统一数据包路径、校验与按章节/难度加载。

所有 51 章的 3D 导航网格共用 navi.npz，每章逻辑元数据存放在 chapters/chXX.json；
自动主线支持 normal、hard 与 story 难度，自动收集品仅支持 normal 与 hard 难度。
"""

from functools import lru_cache
import hashlib
import json
import math
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np

from module.campaign.world.schema import (
    CameraSpec,
    ChapterRoute,
    ChapterWorld,
    DoorObj,
    ItemObj,
    MinimapCameraSpec,
    PortalObj,
    PortalPair,
    RouteStep,
    StageNode,
    TriggerObj,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
RESOURCE_ROOT = REPO_ROOT / 'data/resources'
DEFAULT_CAMPAIGN_DATA_ROOT = RESOURCE_ROOT / 'campaign'
DEFAULT_CAMPAIGN_MODELS_ROOT = RESOURCE_ROOT / 'models/campaign'
DEFAULT_LOST_SECTOR_ROOT = RESOURCE_ROOT / 'lost-sector'
CHAPTER_NAMES_FILE = Path(__file__).with_name('chapter_names.json')

SUPPORTED_DIFFICULTIES = ('normal', 'hard', 'story')
COLLECTIBLE_DIFFICULTIES = ('normal', 'hard')


def _opt_int(value, default: int = 0) -> int:
    return default if value is None else int(value)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b''):
            digest.update(chunk)
    return digest.hexdigest()


@lru_cache(maxsize=4)
def load_manifest(root: Path = DEFAULT_CAMPAIGN_DATA_ROOT) -> dict:
    """读取并缓存 campaign/manifest.json；文件缺失或结构异常时抛 ValueError/FileNotFoundError。"""
    root = Path(root)
    manifest_path = root / 'manifest.json'
    if not manifest_path.is_file():
        raise FileNotFoundError(f'缺少 3D 推图数据包清单：{manifest_path}')
    data = json.loads(manifest_path.read_text(encoding='utf-8'))
    if int(data.get('schema_version', 0)) != 1:
        raise ValueError(f'不支持的 campaign schema_version: {data.get("schema_version")}')
    return data


def _parse_minimap_spec(manifest: dict) -> MinimapCameraSpec:
    cam = manifest['minimap_camera']
    hud = manifest['minimap_hud']
    qx, _, _, qw = cam['local_quat_xyzw']
    pitch_deg = float(math.degrees(2.0 * math.atan2(qx, qw)))
    return MinimapCameraSpec(
        local_xyz=tuple(float(v) for v in cam['local_xyz']),
        pitch_deg=pitch_deg,
        fov_deg=float(cam['fov_deg']),
        near=float(cam['near']),
        far=float(cam['far']),
        extension_scale=float(cam['extension_scale']),
        lerp_speed=float(cam['lerp_speed']),
        chroma_threshold=float(cam.get('chroma_threshold', 89.25)),
        compact_box_ltrb=tuple(int(v) for v in hud['compact_box_ltrb']),
        expanded_roi_ltrb=tuple(int(v) for v in hud['expanded_roi_ltrb']),
        expanded_center_px=tuple(float(v) for v in hud['expanded_center_px']),
        expanded_full_h_px=float(hud['expanded_full_h_px']),
        marker_offsets_y={k: float(v) for k, v in manifest['marker_offsets_y'].items()},
    )


@lru_cache(maxsize=4)
def _load_navi_archive(root: Path = DEFAULT_CAMPAIGN_DATA_ROOT) -> Dict[str, np.ndarray]:
    """一次性将 navi.npz 全部 51 章三角网解入只读内存字典（约 2.2 MB，耗时 ~3 ms）。"""
    root = Path(root)
    navi_path = root / 'navi.npz'
    if not navi_path.is_file():
        raise FileNotFoundError(f'缺少 3D 导航网格文件：{navi_path}')
    arrays: Dict[str, np.ndarray] = {}
    with np.load(navi_path, allow_pickle=False) as archive:
        for key in archive.files:
            arr = np.ascontiguousarray(archive[key], dtype=np.float32)
            arr.setflags(write=False)
            arrays[key] = arr
    return arrays


def load_chapter_triangles(chapter: int, root: Path = DEFAULT_CAMPAIGN_DATA_ROOT) -> np.ndarray:
    """按章节号返回只读 (N, 3, 3) float32 导航三角网。"""
    key = f'ch{int(chapter):02d}'
    archive = _load_navi_archive(Path(root))
    if key not in archive:
        raise KeyError(f'navi.npz 中不存在章节 {key}')
    return archive[key]


@lru_cache(maxsize=4)
def _load_routes_archive(root: Path = DEFAULT_CAMPAIGN_DATA_ROOT) -> Optional[dict]:
    """加载并缓存静态推图路线文件 routes.json；缺失时返回 None 降级为无预设路线模式。"""
    routes_path = Path(root) / 'routes.json'
    if not routes_path.is_file():
        return None
    return json.loads(routes_path.read_text(encoding='utf-8'))


def _parse_chapter_route(key: str, difficulty: str, root: Path) -> Optional[ChapterRoute]:
    archive = _load_routes_archive(root)
    if not archive:
        return None
    raw = archive.get('chapters', {}).get(key, {}).get(difficulty)
    if not raw:
        return None
    steps = tuple(
        RouteStep(
            order=int(s['order']),
            zone=int(s['zone']),
            kind=str(s['kind']),
            id=str(s['id']),
            label=str(s['label']),
            pos=tuple(float(v) for v in s['pos']),
            stage_id=int(s['stage_id']) if s.get('stage_id') is not None else None,
            category=str(s.get('category') or ''),
            unlocks_doors=tuple(str(did) for did in s.get('unlocks_doors', ())),
            after_stage_id=int(s['after_stage_id']) if s.get('after_stage_id') is not None else None,
            blocks_main=bool(s.get('blocks_main', False)),
            via_portal=bool(s.get('via_portal', False)),
            wave=int(s.get('wave', 0)),
            spawn_after_stage_ids=tuple(int(p) for p in s.get('spawn_after_stage_ids', ())),
        )
        for s in raw.get('steps', ())
    )
    return ChapterRoute(
        zone_count=int(raw.get('zone_count', 1)),
        stage_order={int(k): int(v) for k, v in raw.get('stage_order', {}).items()},
        trigger_order={str(k): int(v) for k, v in raw.get('trigger_order', {}).items()},
        stage_zone={int(k): int(v) for k, v in raw.get('stage_zone', {}).items()},
        trigger_zone={str(k): int(v) for k, v in raw.get('trigger_zone', {}).items()},
        trigger_unlocks={str(k): tuple(str(x) for x in v) for k, v in raw.get('trigger_unlocks', {}).items()},
        steps=steps,
    )


def verify_package(root: Path = DEFAULT_CAMPAIGN_DATA_ROOT) -> Tuple[bool, List[str]]:
    """逐文件核验 manifest.json 中记录的 navi.npz、routes.json 与全部章节 JSON SHA-256。"""
    root = Path(root)
    issues: List[str] = []
    try:
        manifest = load_manifest(root)
    except (OSError, ValueError, KeyError) as exc:
        return False, [f'清单读取失败：{exc}']

    navi_path = root / manifest['navi_file']
    if not navi_path.is_file():
        issues.append(f'缺少导航网格文件：{navi_path.name}')
    elif _sha256(navi_path) != manifest.get('navi_sha256'):
        issues.append(f'导航网格 SHA-256 校验不匹配：{navi_path.name}')

    routes_rel = manifest.get('routes_file')
    if routes_rel:
        routes_path = root / routes_rel
        if not routes_path.is_file():
            issues.append(f'缺少静态路线文件：{routes_rel}')
        elif _sha256(routes_path) != manifest.get('routes_sha256'):
            issues.append(f'静态路线 SHA-256 校验不匹配：{routes_rel}')

    for entry in manifest.get('chapters', []):
        rel = entry['file']
        path = root / rel
        if not path.is_file():
            issues.append(f'缺少章节文件：{rel}')
        elif _sha256(path) != entry.get('sha256'):
            issues.append(f'章节文件 SHA-256 校验不匹配：{rel}')
    return len(issues) == 0, issues


@lru_cache(maxsize=16)
def load_chapter_world(
    chapter: int,
    difficulty: str = 'normal',
    root: Path = DEFAULT_CAMPAIGN_DATA_ROOT,
) -> ChapterWorld:
    """加载并缓存单章单难度的完整 3D 世界对象。

    difficulty 接受 'normal'、'hard' 或 'story'；加载结果进程内缓存且数组只读。
    当 `routes.json` 未包含该难度路线（如剧情模式）时，基于本章 3D NavMesh 动态构建等效路线骨架。
    """
    chapter = int(chapter)
    difficulty = str(difficulty).lower()
    if difficulty not in SUPPORTED_DIFFICULTIES:
        raise ValueError(f'自动推图仅支持 normal/hard/story 难度，收到：{difficulty!r}')

    root = Path(root)
    manifest = load_manifest(root)
    key = f'ch{chapter:02d}'
    ch_path = root / 'chapters' / f'{key}.json'
    if not ch_path.is_file():
        raise FileNotFoundError(f'缺少章节 3D 数据文件：{ch_path}')

    raw_bytes = ch_path.read_bytes()
    ch_data = json.loads(raw_bytes.decode('utf-8'))
    diff_data = ch_data['difficulties'][difficulty]
    tris = load_chapter_triangles(chapter, root)

    cam_raw = ch_data['camera']
    camera = CameraSpec(
        yaw_deg=float(cam_raw['yaw_deg']),
        pitch_deg=float(cam_raw['pitch_deg']),
        fov_deg=float(cam_raw['fov_deg']),
        zoom_min=float(cam_raw['zoom_min']),
        zoom_max=float(cam_raw['zoom_max']),
        initial_pos=tuple(float(v) for v in cam_raw['initial_pos']),
        default_dist=float(cam_raw['default_dist']),
    )

    stages = tuple(
        StageNode(
            stage_id=_opt_int(s.get('stage_id'), 0),
            game_object=str(s['game_object']),
            position_id=str(s['position_id']),
            pos=tuple(float(v) for v in s['pos']),
            category=_opt_int(s.get('category'), 0),
            category_name=str(s.get('category_name') or 'normal'),
            stage_type=_opt_int(s.get('stage_type'), 1),
            stage_type_name=str(s.get('stage_type_name') or 'main'),
            stage_child=_opt_int(s.get('stage_child'), 0),
            parents_id=_opt_int(s.get('parents_id'), 0),
            group_id=_opt_int(s.get('group_id'), 0),
            quick_battle=bool(s.get('quick_battle', False)),
            has_scenario=bool(s.get('has_scenario', False)),
            name_key=str(s.get('name_key') or ''),
            awake_load=bool(s.get('awake_load', True)),
            spawn_after_stage_ids=tuple(int(p) for p in s.get('spawn_after_stage_ids', ())),
        )
        for s in diff_data.get('stages', [])
    )

    doors = tuple(
        DoorObj(
            id=str(d['position_id']),
            game_object=str(d['game_object']),
            position_id=str(d['position_id']),
            pos=tuple(float(v) for v in d['pos']),
            yaw_deg=float(d['yaw_deg']),
            width=float(d['width']),
            door_type=int(d.get('door_type', 0)),
            repeatable=bool(d.get('repeatable', False)),
            bind_trigger_ids=tuple(str(tid) for tid in d.get('bind_trigger_ids', [])),
            start_state=int(d.get('start_state', 0)),
        )
        for d in diff_data.get('doors', [])
    )

    triggers = tuple(
        TriggerObj(
            id=str(t['position_id']),
            game_object=str(t['game_object']),
            position_id=str(t['position_id']),
            pos=tuple(float(v) for v in t['pos']),
            switch_type=int(t.get('switch_type', 0)),
            repeatable=bool(t.get('repeatable', False)),
        )
        for t in diff_data.get('triggers', [])
    )

    portals = tuple(
        PortalObj(
            id=str(p['position_id']),
            game_object=str(p['game_object']),
            position_id=str(p['position_id']),
            pos=tuple(float(v) for v in p['pos']),
            portal_type=int(p.get('portal_type', 0)),
        )
        for p in diff_data.get('portals', [])
    )

    portal_sets = tuple(
        PortalPair(
            id=str(ps['position_id']),
            game_object=str(ps['game_object']),
            enter_id=str(ps['enter_id']),
            exit_id=str(ps['exit_id']),
            enter_pos=tuple(float(v) for v in ps['enter_pos']),
            exit_pos=tuple(float(v) for v in ps['exit_pos']),
            directed=(int(ps.get('portal_type', 0) or 0) != 0),
            bind_trigger_ids=tuple(str(tid) for tid in ps.get('bind_trigger_ids', ())),
            portal_type=int(ps.get('portal_type', 0) or 0),
        )
        for ps in diff_data.get('portal_sets', [])
        if ps.get('enter_pos') and ps.get('exit_pos')
    )

    items = tuple(
        ItemObj(
            id=str(it['position_id']),
            game_object=str(it['game_object']),
            position_id=str(it['position_id']),
            pos=tuple(float(v) for v in it['pos']),
            item_type=str(it.get('item_type', 'unknown')),
        )
        for it in diff_data.get('items', [])
    )

    squad_spawners = tuple(
        tuple(float(v) for v in sp['pos'])
        for sp in diff_data.get('squad_spawners', [])
    )

    navi_meta = ch_data['navi']
    digest = hashlib.sha256(raw_bytes + manifest['navi_sha256'].encode('ascii')).hexdigest()[:16]
    route = _parse_chapter_route(key, difficulty, root)

    world = ChapterWorld(
        chapter=chapter,
        difficulty=difficulty,
        key=key,
        field_id=str(diff_data.get('field_id', '')),
        camera=camera,
        minimap=_parse_minimap_spec(manifest),
        triangles=tris,
        navi_min=tuple(float(v) for v in navi_meta['min_xyz']),
        navi_max=tuple(float(v) for v in navi_meta['max_xyz']),
        median_y=float(navi_meta['median_y']),
        squad_spawners=squad_spawners,
        stages=stages,
        doors=doors,
        triggers=triggers,
        portals=portals,
        portal_sets=portal_sets,
        items=items,
        digest=digest,
        route=route,
    )
    if world.route is None and world.stages:
        from module.campaign.world.route_builder import build_chapter_route

        world.route = build_chapter_route(world)
    return world
