"""3D 自动推图离线/实机快速诊断工具。

用法：
  # 离线单张截图诊断
  python -m dev_tools.campaign.probe --chapter 50 --difficulty normal --image <path.png>
  # 校验全 51 章 campaign 数据包与 NavMesh 连通性
  python -m dev_tools.campaign.probe --verify-all
"""

import argparse
import json
from pathlib import Path
import sys
import time

import cv2
import numpy as np

from module.campaign.vision.observer import CampaignObserver
from module.campaign.world import (
    available_chapters,
    load_chapter_world,
    render_chapter_map_png,
    verify_package,
)


def verify_all_chapters() -> int:
    """校验 campaign SHA-256、全 51 章 NavMesh 建图连通性与 WebUI 底图渲染。"""
    ok, issues = verify_package()
    if not ok:
        print('SHA-256 校验失败:', issues)
        return 1
    chapters = available_chapters()
    t0 = time.perf_counter()
    total_stages = 0
    unlocated = 0
    unreachable = 0
    for ch in chapters:
        for diff in ('normal', 'hard'):
            world = load_chapter_world(ch, diff)
            nm = world.navmesh
            sp = world.squad_spawners[0] if world.squad_spawners else (world.stages[0].pos if world.stages else None)
            for st in world.stages:
                total_stages += 1
                if nm.locate_triangle(st.pos) < 0:
                    unlocated += 1
            if sp is not None and world.stages:
                if nm.find_path(sp, world.stages[-1].pos, portal_pairs=world.portal_sets) is None:
                    unreachable += 1
                    print(f'[WARN] ch{ch:02d} {diff}: 未断边路径不可达')
    elapsed = time.perf_counter() - t0
    png, digest, size = render_chapter_map_png(chapters[-1])
    print(
        f'校验通过：{len(chapters)} 章 × 2 难度，关卡 {total_stages} 个，'
        f'未落网 {unlocated}，不可达 {unreachable}，耗时 {elapsed:.2f}s；'
        f'Ch{chapters[-1]} 底图 {size} ({len(png)} bytes, {digest})'
    )
    return 0 if (unlocated == 0 and unreachable == 0) else 1


def probe_image(chapter: int, difficulty: str, image_path: Path) -> int:
    """对单张 1776×999 客户区截图执行 3D 定位与主场景融合诊断。"""
    data = np.fromfile(str(image_path), dtype=np.uint8)
    img = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if img is None:
        raise FileNotFoundError(image_path)
    observer = CampaignObserver()
    obs = observer.observe(img, (chapter, difficulty), use_warm_start=False)
    out = {
        'chapter': obs.chapter,
        'difficulty': obs.difficulty,
        'minimap_mode': obs.minimap_mode,
        'localization': obs.localization.__dict__ if obs.localization else None,
        'squad_xyz': obs.squad_xyz,
        'squad_on_mesh': obs.squad_on_mesh,
        'enemies': [e.__dict__ for e in obs.enemies],
        'doors': [d.__dict__ for d in obs.doors],
        'triggers': [t.__dict__ for t in obs.triggers],
        'portals': [p.__dict__ for p in obs.portals],
        'field_camera': obs.field_camera.__dict__ if obs.field_camera else None,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if obs.accepted else 1


def main() -> int:
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    parser = argparse.ArgumentParser(description='NIKKE 3D 自动推图诊断工具')
    parser.add_argument('--verify-all', action='store_true', help='全量校验 51 章 3D 数据包与 NavMesh')
    parser.add_argument('--chapter', type=int, default=50)
    parser.add_argument('--difficulty', choices=('normal', 'hard'), default='normal')
    parser.add_argument('--image', type=Path, default=None)
    args = parser.parse_args()
    if args.verify_all:
        return verify_all_chapters()
    if args.image is None:
        parser.error('请指定 --verify-all 或 --image <路径>')
    return probe_image(args.chapter, args.difficulty, args.image)


if __name__ == '__main__':
    raise SystemExit(main())
