"""Export unified 51-chapter 3D campaign map package (normal + hard + story) to NIKKEAutoScript/data/resources/campaign/.

Reads already-extracted CDB logic bundles (normal-logic, hard-logic, story-logic), static tables,
minimap_world_xyz.npz, and minimap_assets_report.json, and writes a compact, self-contained,
SHA-256 verified runtime resource package.
"""
import hashlib
import json
import math
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

import numpy as np
import UnityPy

PROBE = Path(r'E:\NKAS\scan-reports\campaign-story-probe')
POS_TEST = PROBE / 'pos_test'
OUT_ROOT = Path(r'E:\NKAS\NIKKEAutoScript\data\resources\campaign')
CHAPTERS_DIR = OUT_ROOT / 'chapters'

sys.path.insert(0, str(PROBE))
import scene_reader
import static_reader

STAGE_CATEGORY_NAMES = {
    0: 'normal',
    2: 'scenario',
    3: 'ex',
    4: 'boss',
}
STAGE_TYPE_NAMES = {
    1: 'main',
    2: 'sub',
}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def round_vec(vec, ndigits=4):
    return [round(float(v), ndigits) for v in vec]


def matrix_yaw_pitch(m):
    if not m:
        return None, None
    yaw = math.degrees(math.atan2(m[0][2], m[2][2]))
    pitch = math.degrees(math.asin(max(-1.0, min(1.0, -m[1][2]))))
    return round(yaw, 4), round(pitch, 4)


def read_camera_fov(bundle_path: Path, cam_path_id: int) -> float:
    """Read CameraPoint vertical FOV from the scene bundle (defaults to 40.0)."""
    env = UnityPy.load(str(bundle_path))
    for obj in env.objects:
        if obj.type.name == 'Camera':
            if cam_path_id and obj.path_id == cam_path_id:
                tt = obj.read_typetree()
                return float(tt.get('field of view', 40.0))
    # Fallback: look for Camera on GameObject named CameraPoint
    for obj in env.objects:
        if obj.type.name == 'Camera':
            go = obj.read().m_GameObject.read()
            if getattr(go, 'm_Name', '') == 'CameraPoint':
                tt = obj.read_typetree()
                return float(tt.get('field of view', 40.0))
    return 40.0


def parse_difficulty_bundle(bundle_path: Path, field_id: str, fm_record: dict, stages_table: dict):
    """Parse one (chapter, difficulty) logic bundle and resolve all object links."""
    sc = scene_reader.load_scene_bundle(bundle_path)
    objs = sc['position_objects']
    by_oid = {o['object_id']: o for o in objs}
    by_script = {}
    for o in objs:
        by_script.setdefault(o['script'], []).append(o)

    def resolve_pptr_pid(ref):
        if not isinstance(ref, dict):
            return None
        pid_path = ref.get('m_PathID', 0)
        if not pid_path:
            return None
        target = by_oid.get(pid_path)
        return target['position_id'] if target else None

    def resolve_pptr_list(refs):
        out = []
        for ref in (refs or []):
            resolved = resolve_pptr_pid(ref)
            if resolved and resolved not in out:
                out.append(resolved)
        return out

    # CameraPoint
    cp_obj = by_script.get('CameraPoint', [None])[0]
    cam_info = None
    if cp_obj:
        yaw, pitch = matrix_yaw_pitch(cp_obj.get('world_matrix'))
        sf = cp_obj.get('script_fields', {})
        cam_comp_id = (sf.get('_cameraComponent') or {}).get('m_PathID', 0)
        fov = read_camera_fov(bundle_path, cam_comp_id)
        cam_info = {
            'position_id': cp_obj['position_id'],
            'initial_pos': round_vec(cp_obj['world_position'], 3),
            'yaw_deg': yaw,
            'pitch_deg': pitch,
            'fov_deg': round(fov, 3),
            'zoom_min': round(float(sf.get('ZoomMinDistance', 39.0)), 3),
            'zoom_max': round(float(sf.get('ZoomMaxDistance', 72.0)), 3),
        }

    # Static table lookups
    stage_by_pos = {sp['PositionId']: sp for sp in (fm_record.get('StageSpawner') or []) if isinstance(sp, dict)}
    door_by_pos = {d['PositionId']: d for d in (fm_record.get('Door') or []) if isinstance(d, dict)}
    trig_by_pos = {t['PositionId']: t for t in (fm_record.get('LevelTrigger') or []) if isinstance(t, dict)}
    item_by_pos = {it['PositionId']: it for it in (fm_record.get('ItemSpawner') or []) if isinstance(it, dict)}

    # SquadSpawner
    squad_spawners = [
        {
            'game_object': o['game_object'],
            'position_id': o['position_id'],
            'pos': round_vec(o['world_position']),
        }
        for o in by_script.get('SquadSpawner', [])
    ]

    # StageSpawner
    stages = []
    for o in by_script.get('StageSpawner', []):
        pid = o['position_id']
        sp = stage_by_pos.get(pid, {})
        sid = sp.get('StageId')
        st = stages_table.get(sid, {}) if sid else {}
        cat = st.get('StageCategory')
        stype = st.get('StageType')
        enter_sc = st.get('EnterScenario')
        exit_sc = st.get('ExitScenario')
        stages.append({
            'game_object': o['game_object'],
            'position_id': pid,
            'pos': round_vec(o['world_position']),
            'stage_id': sid,
            'category': cat,
            'category_name': STAGE_CATEGORY_NAMES.get(cat, 'unknown') if cat is not None else None,
            'stage_type': stype,
            'stage_type_name': STAGE_TYPE_NAMES.get(stype, 'unknown') if stype is not None else None,
            'stage_child': st.get('StageChild') or 0,
            'parents_id': st.get('ParentsId') or 0,
            'group_id': st.get('GroupId') or 0,
            'quick_battle': bool(st.get('IsUseQuickBattle', False)),
            'has_scenario': bool((enter_sc and enter_sc != '0') or (exit_sc and exit_sc != '0')),
            'name_key': st.get('NameLocalkey'),
        })
    stages.sort(key=lambda s: (s['stage_id'] or 0, s['game_object']))

    # Doors (barriers / gates)
    doors = []
    for o in by_script.get('Door', []):
        pid = o['position_id']
        sf = o.get('script_fields', {})
        tbl = door_by_pos.get(pid, {})
        dyaw, _ = matrix_yaw_pitch(o.get('world_matrix'))
        doors.append({
            'game_object': o['game_object'],
            'position_id': pid,
            'pos': round_vec(o['world_position']),
            'yaw_deg': dyaw,
            'width': round(float(sf.get('_distanceBetweenDoors', 6.0)), 3),
            'door_type': int(sf.get('_doorType', 0)),
            'start_state': int(sf.get('_startState', 0)),
            'repeatable': bool(sf.get('_isRepeatable', 0)),
            'on_trigger_default': bool(tbl.get('OnTrigger', False)),
            'bind_trigger_ids': resolve_pptr_list(sf.get('bindTriggers')),
        })
    doors.sort(key=lambda d: (d['game_object'], d['position_id']))

    # LevelTriggers (ground switches / mechanisms)
    triggers = []
    for o in by_script.get('LevelTrigger', []):
        pid = o['position_id']
        sf = o.get('script_fields', {})
        tbl = trig_by_pos.get(pid, {})
        triggers.append({
            'game_object': o['game_object'],
            'position_id': pid,
            'pos': round_vec(o['world_position']),
            'switch_type': int(tbl.get('SwitchType', sf.get('_switchType', 0))),
            'repeatable': bool(sf.get('_isRepeatable', 0)),
            'on_trigger_default': bool(tbl.get('OnTrigger', False)),
            'bind_stage_ids': resolve_pptr_list(sf.get('_stageSpawners')),
        })
    triggers.sort(key=lambda t: (t['game_object'], t['position_id']))

    # Portals & PortalSets
    portals_by_pid = {}
    portals = []
    for o in by_script.get('Portal', []):
        pid = o['position_id']
        sf = o.get('script_fields', {})
        entry = {
            'game_object': o['game_object'],
            'position_id': pid,
            'pos': round_vec(o['world_position']),
            'portal_type': int(sf.get('_portalType', 0)),
        }
        portals.append(entry)
        portals_by_pid[pid] = entry
    portals.sort(key=lambda p: (p['game_object'], p['position_id']))

    portal_sets = []
    for o in by_script.get('PortalSet', []):
        sf = o.get('script_fields', {})
        enter_id = resolve_pptr_pid(sf.get('_enterPortal'))
        exit_id = resolve_pptr_pid(sf.get('_exitPortal'))
        portal_sets.append({
            'game_object': o['game_object'],
            'position_id': o['position_id'],
            'portal_type': int(sf.get('_portalType', 0)),
            'enter_id': enter_id,
            'exit_id': exit_id,
            'enter_pos': portals_by_pid[enter_id]['pos'] if enter_id in portals_by_pid else None,
            'exit_pos': portals_by_pid[exit_id]['pos'] if exit_id in portals_by_pid else None,
            'bind_trigger_ids': resolve_pptr_list(sf.get('_bindTriggers')),
        })
    portal_sets.sort(key=lambda ps: (ps['game_object'], ps['position_id']))

    # Items (collectibles / relics)
    items = []
    for o in by_script.get('ItemSpawner', []):
        pid = o['position_id']
        tbl = item_by_pos.get(pid, {})
        items.append({
            'game_object': o['game_object'],
            'position_id': pid,
            'pos': round_vec(o['world_position']),
            'item_id': tbl.get('ItemId'),
            'is_complete_reward': bool(tbl.get('IsCompleteReward', False)),
        })
    items.sort(key=lambda it: (it['item_id'] or 0, it['game_object']))

    return cam_info, {
        'field_id': field_id,
        'squad_spawners': squad_spawners,
        'stages': stages,
        'doors': doors,
        'triggers': triggers,
        'portals': portals,
        'portal_sets': portal_sets,
        'items': items,
    }


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    t0 = time.perf_counter()

    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    CHAPTERS_DIR.mkdir(parents=True, exist_ok=True)

    # Load shared assets & static tables
    assets = json.loads((PROBE / 'minimap_assets_report.json').read_text('utf-8'))
    cam_prefab = assets['camera']
    road_rgba = assets['ch50_navigation']['material']['rgba']
    ch_rows = sorted(
        static_reader.load_table(PROBE / 'static_tables/CampaignChapterTable.mpk', 'CampaignChapterRecord'),
        key=lambda r: r['Chapter'],
    )
    st_rows = {
        r['Id']: r
        for r in static_reader.load_table(PROBE / 'static_tables/CampaignStageTable.mpk', 'CampaignStageRecord')
    }

    # Load and re-save navi.npz (verified identical across normal/hard/story)
    src_navi = np.load(PROBE / 'minimap_world_xyz.npz')
    hard_navi_path = POS_TEST / 'hard_minimap_world_xyz.npz'
    hard_navi = np.load(hard_navi_path) if hard_navi_path.exists() else None
    navi_arrays = {}
    for ch in range(len(ch_rows)):
        key = f'ch{ch:02d}'
        arr = src_navi[key].astype('<f4')
        assert arr.ndim == 3 and arr.shape[1:] == (3, 3) and np.isfinite(arr).all(), key
        if hard_navi is not None:
            np.testing.assert_allclose(arr, hard_navi[key], atol=1e-4, rtol=0)
        navi_arrays[key] = arr

    navi_out_path = OUT_ROOT / 'navi.npz'
    np.savez_compressed(navi_out_path, **navi_arrays)
    navi_sha256 = sha256_file(navi_out_path)

    diff_dirs = {
        'normal': ('FieldId', PROBE / 'normal-logic'),
        'hard': ('HardFieldId', PROBE / 'hard-logic'),
        'story': ('StoryFieldId', PROBE / 'story-logic'),
    }

    manifest_chapters = []
    totals = {d: {'stages': 0, 'doors': 0, 'triggers': 0, 'portals': 0, 'portal_sets': 0, 'items': 0} for d in diff_dirs}

    for row in ch_rows:
        ch = int(row['Chapter'])
        key = f'ch{ch:02d}'
        tris = navi_arrays[key]
        navi_meta = {
            'triangles': int(len(tris)),
            'min_xyz': round_vec(tris.min((0, 1)), 4),
            'max_xyz': round_vec(tris.max((0, 1)), 4),
            'median_y': round(float(np.median(tris[:, :, 1])), 4),
        }

        difficulties = {}
        cam_by_diff = {}
        field_ids = {}
        for dname, (field_col, logic_dir) in diff_dirs.items():
            fid = row[field_col]
            field_ids[dname] = fid
            matches = list(logic_dir.glob(f'*_{fid}_*.bundle'))
            assert len(matches) == 1, f'Expected 1 bundle for {key}/{dname} ({fid}), got {len(matches)}'
            fm_path = PROBE / 'static_tables' / f'FieldMapData_{fid}.mpk'
            fm = static_reader.load_table(fm_path, 'FieldMapRecord')[0] if fm_path.exists() else {}
            cam_info, diff_data = parse_difficulty_bundle(matches[0], fid, fm, st_rows)
            cam_by_diff[dname] = cam_info
            difficulties[dname] = diff_data
            for k in totals[dname]:
                totals[dname][k] += len(diff_data[k])

        # Verify normal and hard camera yaw match; use normal camera as canonical chapter camera
        cam_main = cam_by_diff['normal'] or cam_by_diff['hard'] or cam_by_diff['story']
        assert cam_main is not None, f'Missing CameraPoint in {key}'
        for dname in ('hard', 'story'):
            c2 = cam_by_diff.get(dname)
            if c2 and c2['yaw_deg'] is not None and cam_main['yaw_deg'] is not None:
                delta = abs(((c2['yaw_deg'] - cam_main['yaw_deg'] + 180.0) % 360.0) - 180.0)
                if delta > 0.05:
                    print(f'  NOTE: {key} {dname} yaw differs by {delta:.2f} deg ({c2["yaw_deg"]} vs {cam_main["yaw_deg"]})')
                    # Store difficulty-specific camera override when different
                    difficulties[dname]['camera_override'] = c2

        # Estimate default main camera distance from initial_pos.y - median_y at pitch
        pitch_rad = math.radians(cam_main['pitch_deg'])
        default_dist = round((cam_main['initial_pos'][1] - navi_meta['median_y']) / max(0.1, math.sin(pitch_rad)), 3)
        camera_block = dict(cam_main, default_dist=default_dist)

        ch_doc = {
            'schema_version': 1,
            'chapter': ch,
            'key': key,
            'name_key': row.get('NameLocalkey'),
            'field_ids': field_ids,
            'camera': camera_block,
            'navi': navi_meta,
            'difficulties': difficulties,
        }
        ch_path = CHAPTERS_DIR / f'{key}.json'
        ch_path.write_text(json.dumps(ch_doc, ensure_ascii=False, indent=2) + '\n', encoding='utf-8', newline='\n')
        ch_sha = sha256_file(ch_path)

        manifest_chapters.append({
            'chapter': ch,
            'key': key,
            'file': f'chapters/{key}.json',
            'sha256': ch_sha,
            'field_ids': field_ids,
            'yaw_deg': camera_block['yaw_deg'],
            'pitch_deg': camera_block['pitch_deg'],
            'fov_deg': camera_block['fov_deg'],
            'navi_triangles': navi_meta['triangles'],
            'counts': {
                dname: {
                    'stages': len(difficulties[dname]['stages']),
                    'doors': len(difficulties[dname]['doors']),
                    'triggers': len(difficulties[dname]['triggers']),
                    'portals': len(difficulties[dname]['portals']),
                    'portal_sets': len(difficulties[dname]['portal_sets']),
                    'items': len(difficulties[dname]['items']),
                }
                for dname in ('normal', 'hard', 'story')
            },
        })

    tz8 = timezone(timedelta(hours=8))
    manifest = {
        'schema_version': 1,
        'version': datetime.now(tz8).strftime('%Y.%m.%d.1'),
        'generated_at': datetime.now(tz8).isoformat(timespec='seconds'),
        'chapter_count': len(manifest_chapters),
        'difficulties': ['normal', 'hard', 'story'],
        'navi_file': 'navi.npz',
        'navi_sha256': navi_sha256,
        'total_navi_triangles': int(sum(len(a) for a in navi_arrays.values())),
        'minimap_camera': {
            'local_xyz': [round(float(v), 6) for v in cam_prefab['local_xyz']],
            'local_quat_xyzw': [round(float(v), 8) for v in cam_prefab['local_quat_xyzw']],
            'fov_deg': float(cam_prefab['fov']),
            'near': float(cam_prefab['near']),
            'far': float(cam_prefab['far']),
            'extension_scale': float(cam_prefab['extension']),
            'lerp_speed': float(cam_prefab['lerp']),
            'road_rgba': [round(float(v), 6) for v in road_rgba],
            'chroma_threshold': round(0.5 * (road_rgba[2] - road_rgba[0]) * 255.0, 3),
        },
        'minimap_hud': {
            'reference_client_wh': [1776, 999],
            'compact_raw_ui': [380.0, 380.0],
            'expanded_raw_ui': [940.0, 940.0],
            'compact_box_ltrb': [27, 87, 225, 285],
            'expanded_roi_ltrb': [644, 280, 1130, 742],
            'expanded_center_px': [888.0, 499.5],
            'expanded_full_h_px': round(940.0 * (999.0 / 1920.0), 5),
        },
        'marker_offsets_y': {
            'squad_ring': 0.10,
            'enemy_normal': 0.01,
            'enemy_ex': 0.01,
            'enemy_boss': 0.01,
        },
        'totals': totals,
        'chapters': manifest_chapters,
    }
    manifest_path = OUT_ROOT / 'manifest.json'
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + '\n', encoding='utf-8', newline='\n')

    elapsed = time.perf_counter() - t0
    print(f'Exported 51 chapters (normal/hard/story) to {OUT_ROOT} in {elapsed:.1f}s')
    print('Totals:', json.dumps(totals, indent=2))
    print(f'navi.npz size: {navi_out_path.stat().st_size / 1024:.1f} KiB, sha256={navi_sha256[:16]}...')
    ch_bytes = sum(p.stat().st_size for p in CHAPTERS_DIR.glob('*.json'))
    print(f'chapters/*.json total: {ch_bytes / 1024:.1f} KiB ({len(manifest_chapters)} files)')
    print(f'manifest.json size: {manifest_path.stat().st_size / 1024:.1f} KiB')


if __name__ == '__main__':
    main()
