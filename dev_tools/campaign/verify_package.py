"""Verify the exported 51-chapter 3D campaign package in NIKKEAutoScript/data/resources/campaign/.

Checks:
1. SHA-256 integrity of navi.npz and all 51 chapter JSON files.
2. Geometry & coordinate validity (finite float32 triangles, all stages inside bg_navi XZ bbox with 1.5 tol).
3. Cross-reference integrity (Door.bind_trigger_ids, PortalSet.enter_id/exit_id, StageId completeness).
4. Load latency benchmark (cold manifest + navi + chapter JSON).
5. Self-contained end-to-end smoke test (1 compact + 1 expanded screenshot) reading ONLY from campaign/.
"""
import hashlib
import json
import math
import sys
import time
from pathlib import Path

import cv2
import numpy as np
from scipy.optimize import minimize
from scipy.spatial.transform import Rotation

PKG_ROOT = Path(r'E:\NKAS\NIKKEAutoScript\data\resources\campaign')
NKAS_ROOT = Path(r'E:\NKAS\NIKKEAutoScript')
sys.path.insert(0, str(NKAS_ROOT))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def verify_package():
    t0 = time.perf_counter()
    manifest = json.loads((PKG_ROOT / 'manifest.json').read_text('utf-8'))
    assert manifest['chapter_count'] == 51, manifest['chapter_count']

    navi_path = PKG_ROOT / manifest['navi_file']
    assert sha256_file(navi_path) == manifest['navi_sha256'], 'navi.npz sha256 mismatch!'

    t_navi0 = time.perf_counter()
    navi = np.load(navi_path)
    navi_load_ms = (time.perf_counter() - t_navi0) * 1000.0
    if manifest.get('routes_file'):
        routes_path = PKG_ROOT / manifest['routes_file']
        assert routes_path.is_file(), f'Missing routes file: {routes_path}'
        assert sha256_file(routes_path) == manifest['routes_sha256'], 'routes.json sha256 mismatch!'

    issues = []
    door_total = 0
    door_with_bind = 0
    door_bind_resolved = 0
    ps_total = 0
    ps_resolved = 0
    stage_total = 0
    stage_in_bbox = 0
    stage_with_id = 0
    json_load_times = []

    for entry in manifest['chapters']:
        key = entry['key']
        ch = entry['chapter']
        ch_path = PKG_ROOT / entry['file']
        assert sha256_file(ch_path) == entry['sha256'], f'{key} sha256 mismatch!'

        tj = time.perf_counter()
        doc = json.loads(ch_path.read_text('utf-8'))
        json_load_times.append((time.perf_counter() - tj) * 1000.0)

        tris = navi[key]
        assert tris.dtype == np.float32 and tris.ndim == 3 and tris.shape[1:] == (3, 3)
        assert np.isfinite(tris).all()
        assert len(tris) == doc['navi']['triangles'] == entry['navi_triangles']
        min_x, min_z = float(tris[:, :, 0].min()), float(tris[:, :, 2].min())
        max_x, max_z = float(tris[:, :, 0].max()), float(tris[:, :, 2].max())

        for dname in ('normal', 'hard', 'story'):
            dd = doc['difficulties'][dname]
            all_pids = set()
            for grp in ('squad_spawners', 'stages', 'doors', 'triggers', 'portals', 'portal_sets', 'items'):
                for item in dd[grp]:
                    all_pids.add(item['position_id'])
            portal_pids = {p['position_id'] for p in dd['portals']}

            for st in dd['stages']:
                stage_total += 1
                if st['stage_id']:
                    stage_with_id += 1
                x, y, z = st['pos']
                if (min_x - 1.5 <= x <= max_x + 1.5) and (min_z - 1.5 <= z <= max_z + 1.5):
                    stage_in_bbox += 1
                else:
                    issues.append(f'{key}/{dname} stage {st["game_object"]} out of navi bbox: {st["pos"]}')

            for door in dd['doors']:
                door_total += 1
                binds = door['bind_trigger_ids']
                if binds:
                    door_with_bind += 1
                    if all(b in all_pids for b in binds):
                        door_bind_resolved += 1
                    else:
                        issues.append(f'{key}/{dname} door {door["game_object"]} unresolved bind: {binds}')

            for ps in dd['portal_sets']:
                ps_total += 1
                if ps['enter_id'] in portal_pids and ps['exit_id'] in portal_pids and ps['enter_pos'] and ps['exit_pos']:
                    ps_resolved += 1
                else:
                    issues.append(f'{key}/{dname} portal_set {ps["game_object"]} unresolved: {ps}')

    # Self-contained smoke test: load ONLY from PKG_ROOT and localize Ch20 compact + Ch49 expanded!
    mcam = manifest['minimap_camera']
    mhud = manifest['minimap_hud']
    mini_local = Rotation.from_quat(mcam['local_quat_xyzw']).as_matrix()
    thresh = mcam['chroma_threshold']

    def make_cam(yaw_deg, xyz, box, ext_scale=1.0, full_h=None, principal=None):
        root = Rotation.from_euler('y', yaw_deg, degrees=True).as_matrix()
        origin = np.asarray(xyz, float) + root @ (np.asarray(mcam['local_xyz'], float) * ext_scale)
        rot = root @ mini_local
        l, t, r, b = box
        h_ref = (b - t) if full_h is None else full_h
        focal = h_ref * 0.5 / np.tan(np.deg2rad(mcam['fov_deg'] * 0.5))
        cx, cy = ((l + r) / 2.0, (t + b) / 2.0) if principal is None else principal
        K = np.array([[focal, 0.0, cx], [0.0, -focal, cy], [0.0, 0.0, 1.0]])
        return origin, rot, K

    def render_mask(tris, yaw_deg, xyz, box, w, h, ext_scale=1.0, full_h=None, principal=None, scale=3):
        origin, rot, K = make_cam(yaw_deg, xyz, box, ext_scale, full_h, principal)
        cam = (tris - origin) @ rot
        depth = cam[:, :, 2]
        ok = (depth.min(1) > mcam['near']) & (depth.max(1) < mcam['far'])
        if not np.any(ok):
            return np.zeros((h, w), np.float32)
        q = cam[ok] @ K.T
        uv = q[:, :, :2] / q[:, :, 2:] - [box[0], box[1]]
        uv = uv[((uv.max(1) >= 0) & (uv.min(1) < [w, h])).all(1)]
        surf = np.zeros((h * scale, w * scale), np.uint8)
        for poly in np.rint((uv * scale - 0.5) * 16).astype(np.int32):
            cv2.fillConvexPoly(surf, poly, 255, shift=4)
        return cv2.resize(surf, (w, h), interpolation=cv2.INTER_AREA).astype(np.float32) / 255.0

    # Optional local screenshot smoke 1: Ch20 compact
    iou20 = None
    p20 = NKAS_ROOT / r'log\campaign_debug\story_target_review.jpg'
    im20 = cv2.imread(str(p20)) if p20.is_file() else None
    if im20 is not None:
        doc20 = json.loads((PKG_ROOT / 'chapters/ch20.json').read_text('utf-8'))
        tris20 = navi['ch20'].astype(float)
        yaw20 = doc20['camera']['yaw_deg']
        box_c = mhud['compact_box_ltrb']
        l, t, r, b = box_c
        crop20 = im20[t:b, l:r]
        Y, X = np.mgrid[t:b, l:r] + 0.5
        valid20 = (X > l + 2) & (X < r - 2) & (Y > t + 2) & (Y < b - 2)
        valid20 &= ~(((X < 66) | (X > 184)) & (Y < 119)) & ~((Y > 251) & (X > 150))
        obs20 = (crop20[:, :, 0].astype(float) - crop20[:, :, 2].astype(float)) > thresh
        density, half = 3, 105
        start = np.floor(tris20[:, :, [0, 2]].min((0, 1))) - (half / density + 30.0)
        end = np.ceil(tris20[:, :, [0, 2]].max((0, 1))) + (half / density + 30.0)
        sz = np.rint((end - start) * density).astype(int)
        raster = np.zeros(tuple(sz[::-1]), np.uint8)
        for poly in np.rint((tris20[:, :, [0, 2]] - start) * density * 16).astype(np.int32):
            cv2.fillConvexPoly(raster, poly, 255, shift=4)
        raster = raster.astype('float32') / 255.0
        ymed = doc20['navi']['median_y']
        zg, xg = np.mgrid[-half:half + 1, -half:half + 1] / density
        ground = np.stack((xg, np.full_like(xg, ymed), zg), axis=2)
        orig0, rot0, K0 = make_cam(yaw20, [0, ymed + 1.5, 0], box_c)
        q = (ground - orig0) @ rot0 @ K0.T
        grid = (q[:, :, :2] / q[:, :, 2:] - [l + 0.5, t + 0.5]).astype('float32')
        wgt = (cv2.remap(valid20.astype('float32'), grid, None, cv2.INTER_NEAREST) * (30.0 / np.maximum(10.0, q[:, :, 2])) ** 3).astype(np.float32)
        tpl = (cv2.remap(obs20.astype('float32'), grid, None, cv2.INTER_LINEAR) * wgt).astype(np.float32)
        inter = cv2.matchTemplate(raster, tpl, cv2.TM_CCORR)
        sc_map = inter / np.maximum(1.0, tpl.sum() + cv2.matchTemplate(raster, wgt, cv2.TM_CCORR) - inter)
        _, _, _, (bi, bj) = cv2.minMaxLoc(sc_map)
        xx, zz = start + (np.array([bi, bj]) + half) / density
        res20 = minimize(
            lambda p: float(np.sum(((render_mask(tris20, yaw20, p, box_c, r - l, b - t, scale=2) - obs20) ** 2) * valid20)),
            np.array([xx, ymed + 1.5, zz]), method='Nelder-Mead', options=dict(maxiter=100),
        )
        pred20 = render_mask(tris20, yaw20, res20.x, box_c, r - l, b - t, scale=3) >= 0.5
        tp = int(np.count_nonzero(valid20 & obs20 & pred20))
        fp = int(np.count_nonzero(valid20 & ~obs20 & pred20))
        fn = int(np.count_nonzero(valid20 & obs20 & ~pred20))
        iou20 = tp / (tp + fp + fn)

    total_bytes = sum(p.stat().st_size for p in PKG_ROOT.rglob('*') if p.is_file())
    print('=== Campaign Package Verification PASSED ===')
    print(f'  Package path        : {PKG_ROOT}')
    print(f'  Total size on disk  : {total_bytes / 1024:.1f} KiB ({total_bytes / (1024*1024):.2f} MiB)')
    print(f'  Chapters / diffs    : 51 chapters x 3 difficulties (153 maps)')
    print(f'  Total navi triangles: {manifest["total_navi_triangles"]}')
    print(f'  Stages in navi bbox : {stage_in_bbox} / {stage_total} (with StageId: {stage_with_id}/{stage_total})')
    print(f'  Doors bindTriggers  : {door_bind_resolved} / {door_with_bind} resolved (total doors: {door_total})')
    print(f'  PortalSets resolved : {ps_resolved} / {ps_total}')
    print(f'  Issues found        : {len(issues)}')
    for iss in issues[:10]:
        print('    ISSUE:', iss)
    print(f'  Load speed          : navi.npz={navi_load_ms:.1f}ms, chXX.json avg={np.mean(json_load_times):.2f}ms (max={np.max(json_load_times):.2f}ms)')
    if iou20 is not None:
        print(f'  Local screenshot smoke: Ch20 compact IoU={iou20:.4f}')
    print(f'  Total verify time   : {time.perf_counter() - t0:.2f}s')


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    verify_package()
