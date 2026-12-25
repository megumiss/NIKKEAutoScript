"""主线收集品持久化进度与补漏视图数据构建。

按实例独立保存在 `config/campaign_collectibles/<instance>.json`，记录每个 `(difficulty, chapter)`
的章节列表/小地图实测进度与每个 `ItemSpawner` 的五态收集结论：
- `uncollected`：未检查或仍待补漏；
- `confirmed`：确定已收集（计数 +1 / 拾取弹窗 / 章节进度已满核销 / 用户手动确认）；
- `likely_collected`：可能已收集（小队精准到位且无收集提示与弹窗，疑似此前已拾取）；
- `blocked_ex`：紧邻未清 EX 关卡多次触发弹窗而跳过；
- `unreachable`：地形离网、地图旋转导致定位失配、门/电梯不可达或连续导航失败。
"""

from functools import lru_cache
import json
import math
import os
from pathlib import Path
import re
import threading
import time
from typing import Dict, List, Optional, Tuple

import numpy as np

from module.campaign.world.canvas import get_chapter_canvas
from module.campaign.world.catalog import (
    CHAPTER_NAMES_FILE,
    COLLECTIBLE_DIFFICULTIES,
    DEFAULT_CAMPAIGN_DATA_ROOT,
    load_chapter_world,
)
from module.campaign.world.schema import ChapterWorld, ItemObj

STORE_VERSION = 1
STORE_ROOT = Path(__file__).resolve().parents[2] / 'config' / 'campaign_collectibles'
VALID_ITEM_STATUSES = ('uncollected', 'confirmed', 'likely_collected', 'blocked_ex', 'unreachable')
# 距 EX 关卡不超过该距离（世界单位）的收集品在补漏界面高亮标记为“近 EX”
NEAR_EX_THRESHOLD = 6.5
# 离可行走三角网边缘超出该距离（世界单位）视为明显离网（需特殊地形/人工排查）
OFF_MESH_HARD_LIMIT = 4.5
FIRST_CHAPTER = 1
CHAPTER_COUNT = 51


def infer_item_category(item: ItemObj) -> str:
    """结合游戏对象名推断收集品展示类别（bgm / memory / item）。"""
    if item.item_type and item.item_type != 'unknown':
        return str(item.item_type).lower()
    low = (item.game_object or '').lower()
    if 'bgm' in low or re.search(r'(^|[\s_-])b\s*\d+', low):
        return 'bgm'
    if 'mem' in low or 'story' in low or 'lore' in low or 'relic' in low:
        return 'memory'
    return 'item'


@lru_cache(maxsize=1)
def _load_chapter_names() -> Dict[int, str]:
    """读取章节中文名称映射表；缺失时返回空字典。"""
    if not CHAPTER_NAMES_FILE.is_file():
        return {}
    raw = json.loads(CHAPTER_NAMES_FILE.read_text(encoding='utf-8'))
    return {int(k): str(v) for k, v in raw.items() if str(k).isdecimal()}


@lru_cache(maxsize=128)
def _chapter_static_item_meta(chapter: int, difficulty: str) -> Dict[str, dict]:
    """预计算并缓存单章各收集品的静态几何特征（画布坐标、近 EX 信息、离网距离）。

    所有数值仅依赖只读数据包，进程内缓存避免 WebUI 轮询重复计算最近顶点距离。
    """
    world: ChapterWorld = load_chapter_world(int(chapter), str(difficulty))
    canvas = get_chapter_canvas(int(chapter))
    ex_stages = [st for st in world.stages if st.is_ex]
    verts = world.navmesh.tris.reshape(-1, 3) if world.navmesh.num_tris > 0 else np.zeros((0, 3))
    meta: Dict[str, dict] = {}
    for idx, it in enumerate(world.items):
        pos = np.asarray(it.pos, dtype=np.float64)
        nearest_ex_name = None
        nearest_ex_dist = None
        for ex in ex_stages:
            d = float(np.linalg.norm(pos - np.asarray(ex.pos, dtype=np.float64)))
            if nearest_ex_dist is None or d < nearest_ex_dist:
                nearest_ex_dist = d
                nearest_ex_name = ex.game_object

        ti = world.navmesh.locate_triangle(it.pos)
        walkable_pt = world.navmesh.project_to_walkable(it.pos, max_dist=OFF_MESH_HARD_LIMIT)
        off_mesh_dist = 0.0
        if ti < 0 and len(verts) > 0:
            off_mesh_dist = float(np.linalg.norm(verts - pos[None, :], axis=1).min())

        px, py = canvas.world_to_canvas(it.pos)
        meta[it.id] = {
            'id': it.id,
            'index': idx + 1,
            'label': it.game_object,
            'category': infer_item_category(it),
            'position': [round(float(px), 1), round(float(py), 1)],
            'world_xyz': [round(float(v), 2) for v in it.pos],
            'near_ex': bool(nearest_ex_dist is not None and nearest_ex_dist <= NEAR_EX_THRESHOLD),
            'nearest_ex_label': nearest_ex_name if nearest_ex_dist is not None and nearest_ex_dist <= 10.0 else None,
            'nearest_ex_dist': round(nearest_ex_dist, 2) if nearest_ex_dist is not None and nearest_ex_dist <= 10.0 else None,
            'off_mesh': walkable_pt is None,
            'edge_projected': ti < 0 and walkable_pt is not None,
            'off_mesh_dist': round(off_mesh_dist, 2) if off_mesh_dist > 0 else 0.0,
        }
    return meta


def _safe_instance_filename(instance_name: str) -> str:
    """将实例名映射为安全文件名，防止路径穿越。"""
    cleaned = re.sub(r'[^0-9A-Za-z._\-\u4e00-\u9fff]+', '_', str(instance_name or 'default').strip())
    return cleaned or 'default'


def _normalize_status(status: str) -> str:
    if status == 'collected':
        return 'confirmed'
    if status in ('unknown', 'pending'):
        return 'uncollected'
    if status == 'skipped':
        return 'unreachable'
    return status if status in VALID_ITEM_STATUSES else 'uncollected'


class CollectibleStore:
    """按实例维护全 51 章 Normal/Hard 收集品进度与单点补漏状态的持久化存储。"""

    def __init__(self, instance_name: str, root: Path = STORE_ROOT):
        self.instance_name = str(instance_name or 'default')
        self.root = Path(root)
        self.path = self.root / f'{_safe_instance_filename(self.instance_name)}.json'
        self.data = self._load()

    def _empty_data(self) -> dict:
        return {
            'version': STORE_VERSION,
            'instance': self.instance_name,
            'updated_at': 0.0,
            'difficulties': {'normal': {}, 'hard': {}},
        }

    def _load(self) -> dict:
        if not self.path.is_file():
            return self._empty_data()
        for attempt in range(4):
            try:
                raw = json.loads(self.path.read_text(encoding='utf-8'))
                if not isinstance(raw, dict):
                    return self._empty_data()
                diffs = raw.get('difficulties')
                if not isinstance(diffs, dict):
                    raw['difficulties'] = {'normal': {}, 'hard': {}}
                else:
                    for diff in COLLECTIBLE_DIFFICULTIES:
                        if not isinstance(diffs.get(diff), dict):
                            diffs[diff] = {}
                return raw
            except (PermissionError, OSError, ValueError):
                if attempt < 3:
                    time.sleep(0.03 * (attempt + 1))
                    continue
                return self._empty_data()
        return self._empty_data()

    def reload(self) -> None:
        """重新从磁盘读取最新状态，确保 WebUI 并发查看时看到任务进程写入的新结果。"""
        self.data = self._load()

    def save(self) -> None:
        """以唯一临时文件 + Windows 并发读冲突重试的方式原子写入 JSON，避免运行中断或 WebUI 轮询触发 WinError 5。"""
        self.root.mkdir(parents=True, exist_ok=True)
        self.data['updated_at'] = round(time.time(), 3)
        tmp = self.root / f'.{self.path.name}.{os.getpid()}.{threading.get_ident()}.{time.monotonic_ns()}.tmp'
        payload = json.dumps(self.data, ensure_ascii=False, indent=2)
        try:
            tmp.write_text(payload, encoding='utf-8')
            last_err: Optional[OSError] = None
            for attempt in range(10):
                try:
                    os.replace(tmp, self.path)
                    last_err = None
                    break
                except (PermissionError, OSError) as exc:
                    last_err = exc
                    time.sleep(0.03 * (attempt + 1))
            if last_err is not None:
                # 极端情况下目标文件被外部进程持续只读占用，回退原地覆写避免中断整章任务
                self.path.write_text(payload, encoding='utf-8')
        finally:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass

    def _chapter_bucket(self, difficulty: str, chapter: int, *, create: bool = True) -> Optional[dict]:
        diff = str(difficulty).lower()
        if diff not in COLLECTIBLE_DIFFICULTIES:
            raise ValueError(f'不支持的收集品难度：{difficulty}')
        key = str(int(chapter))
        diffs = self.data.setdefault('difficulties', {'normal': {}, 'hard': {}})
        diff_map = diffs.setdefault(diff, {})
        bucket = diff_map.get(key)
        if bucket is None and create:
            bucket = {
                'list_collected': None,
                'list_total': None,
                'list_source': '',
                'list_updated_at': 0.0,
                'unlocked': None,
                'story_cleared': None,
                'last_run_at': 0.0,
                'items': {},
            }
            diff_map[key] = bucket
        return bucket

    def get_chapter_items(self, difficulty: str, chapter: int) -> Dict[str, dict]:
        """返回指定章节已持久化的单点状态字典（item_id -> record）。"""
        bucket = self._chapter_bucket(difficulty, chapter, create=False)
        if not bucket or not isinstance(bucket.get('items'), dict):
            return {}
        return dict(bucket['items'])

    def get_chapter_progress(self, difficulty: str, chapter: int) -> Tuple[Optional[int], Optional[int]]:
        """返回最近一次 OCR 读到的章节收集进度 `(collected, total)`。"""
        bucket = self._chapter_bucket(difficulty, chapter, create=False)
        if not bucket:
            return None, None
        return bucket.get('list_collected'), bucket.get('list_total')

    def get_chapter_story_cleared(self, difficulty: str, chapter: int) -> Optional[bool]:
        """返回该章节是否已被确认主线推完（True/False，未知返回 None）。"""
        bucket = self._chapter_bucket(difficulty, chapter, create=False)
        if not bucket:
            return None
        val = bucket.get('story_cleared')
        return bool(val) if val is not None else None

    def record_chapter_story_cleared(
        self,
        difficulty: str,
        chapter: int,
        cleared: bool,
        *,
        save: bool = True,
    ) -> None:
        """记录指定章节的主线通关状态缓存，避免已推完章节反复打开章节列表核验。"""
        bucket = self._chapter_bucket(difficulty, chapter, create=True)
        bucket['story_cleared'] = bool(cleared)
        if save:
            self.save()

    def record_chapter_progress(
        self,
        difficulty: str,
        chapter: int,
        collected: Optional[int],
        total: Optional[int],
        *,
        unlocked: Optional[bool] = None,
        story_cleared: Optional[bool] = None,
        source: str = 'chapter_list',
        auto_confirm_full: bool = True,
        save: bool = True,
    ) -> bool:
        """写入章节列表或小地图读到的收集进度；进度已满时自动核销全章收集品为确定已收集。

        返回本章是否已确认全满（`collected >= total > 0`）。
        """
        bucket = self._chapter_bucket(difficulty, chapter, create=True)
        now = round(time.time(), 3)
        if unlocked is not None:
            bucket['unlocked'] = bool(unlocked)
        if story_cleared is not None:
            bucket['story_cleared'] = bool(story_cleared)
        if collected is not None and total is not None and total >= 0:
            bucket['list_collected'] = int(collected)
            bucket['list_total'] = int(total)
            bucket['list_source'] = str(source)
            bucket['list_updated_at'] = now

        is_full = bool(collected is not None and total is not None and total > 0 and collected >= total)
        if is_full and auto_confirm_full:
            try:
                world = load_chapter_world(int(chapter), str(difficulty).lower())
            except (FileNotFoundError, KeyError, ValueError):
                world = None
            if world is not None:
                items_map = bucket.setdefault('items', {})
                for it in world.items:
                    prev = items_map.get(it.id)
                    if prev and prev.get('status') == 'confirmed' and prev.get('reason'):
                        continue
                    items_map[it.id] = {
                        'status': 'confirmed',
                        'reason': '章节进度已满自动核销',
                        'manual': False,
                        'updated_at': now,
                    }
        if save:
            self.save()
        return is_full

    def record_item_status(
        self,
        difficulty: str,
        chapter: int,
        item_id: str,
        status: str,
        reason: str = '',
        *,
        manual: bool = False,
        save: bool = True,
    ) -> None:
        """更新单个收集品状态，保留用户已手动确认的记录不被自动探测降级。"""
        norm = _normalize_status(status)
        bucket = self._chapter_bucket(difficulty, chapter, create=True)
        items_map = bucket.setdefault('items', {})
        prev = items_map.get(item_id)
        if not manual and prev and prev.get('manual') and prev.get('status') == 'confirmed' and norm != 'confirmed':
            return
        now = round(time.time(), 3)
        items_map[item_id] = {
            'status': norm,
            'reason': str(reason or ''),
            'manual': bool(manual),
            'updated_at': now,
        }
        if not manual:
            bucket['last_run_at'] = now
        if save:
            self.save()

    def set_item_manual(self, difficulty: str, chapter: int, item_id: str, status: str) -> dict:
        """供 WebUI 手动修改单个收集品状态（确定已收集 / 重置为未收集）。"""
        norm = _normalize_status(status)
        world = load_chapter_world(int(chapter), str(difficulty).lower())
        if not any(it.id == item_id for it in world.items):
            raise KeyError(f'第 {chapter} 章不存在收集品 {item_id}')
        if norm == 'uncollected':
            bucket = self._chapter_bucket(difficulty, chapter, create=True)
            bucket.setdefault('items', {}).pop(item_id, None)
            self.save()
            return {'id': item_id, 'status': 'uncollected', 'reason': '', 'manual': False}
        reason = '用户手动标记已收集' if norm == 'confirmed' else '用户手动调整状态'
        self.record_item_status(difficulty, chapter, item_id, norm, reason, manual=True, save=True)
        return {'id': item_id, 'status': norm, 'reason': reason, 'manual': True}

    def reset_chapter(self, difficulty: str, chapter: int, *, clear_list_progress: bool = False) -> None:
        """清空指定章节的单点收集状态以便重新扫描补漏。"""
        bucket = self._chapter_bucket(difficulty, chapter, create=False)
        if not bucket:
            return
        bucket['items'] = {}
        bucket['last_run_at'] = 0.0
        if clear_list_progress:
            bucket['list_collected'] = None
            bucket['list_total'] = None
            bucket['list_updated_at'] = 0.0
        self.save()

    def build_overview(self, difficulty: str = 'normal') -> dict:
        """构建全 51 章收集品总览载荷，供 WebUI 展示各章进度、缺口与异常统计。"""
        diff = str(difficulty).lower()
        if diff not in COLLECTIBLE_DIFFICULTIES:
            diff = 'normal'
        names = _load_chapter_names()
        chapters_out: List[dict] = []
        totals = {
            'total_items': 0,
            'confirmed': 0,
            'likely_collected': 0,
            'uncollected': 0,
            'blocked_ex': 0,
            'unreachable': 0,
            'chapters_full': 0,
            'chapters_with_items': 0,
        }

        for ch in range(FIRST_CHAPTER, CHAPTER_COUNT):
            try:
                world = load_chapter_world(ch, diff)
            except (FileNotFoundError, KeyError, ValueError):
                continue
            item_total = len(world.items)
            bucket = self._chapter_bucket(diff, ch, create=False) or {}
            saved_items = bucket.get('items') if isinstance(bucket.get('items'), dict) else {}
            static_meta = _chapter_static_item_meta(ch, diff)

            counts = {st: 0 for st in VALID_ITEM_STATUSES}
            near_ex_count = 0
            off_mesh_count = 0
            for it in world.items:
                rec = saved_items.get(it.id)
                st = _normalize_status(rec.get('status', 'uncollected')) if isinstance(rec, dict) else 'uncollected'
                counts[st] += 1
                m = static_meta.get(it.id)
                if m:
                    if m['near_ex']:
                        near_ex_count += 1
                    if m['off_mesh']:
                        off_mesh_count += 1

            list_collected = bucket.get('list_collected')
            list_total = bucket.get('list_total')
            is_full = bool(
                (list_collected is not None and list_total is not None and list_total > 0 and list_collected >= list_total)
                or (item_total > 0 and counts['confirmed'] >= item_total)
            )
            if item_total > 0:
                totals['chapters_with_items'] += 1
                if is_full:
                    totals['chapters_full'] += 1
            totals['total_items'] += item_total
            for st in VALID_ITEM_STATUSES:
                totals[st] += counts[st]

            chapters_out.append({
                'chapter': ch,
                'name': names.get(ch, f'第 {ch} 章'),
                'total': item_total,
                'list_collected': list_collected,
                'list_total': list_total,
                'list_source': bucket.get('list_source') or '',
                'list_updated_at': bucket.get('list_updated_at') or 0.0,
                'unlocked': bucket.get('unlocked'),
                'last_run_at': bucket.get('last_run_at') or 0.0,
                'is_full': is_full,
                'counts': counts,
                'near_ex_count': near_ex_count,
                'off_mesh_count': off_mesh_count,
            })

        return {
            'instance': self.instance_name,
            'difficulty': diff,
            'updated_at': self.data.get('updated_at') or 0.0,
            'summary': totals,
            'chapters': chapters_out,
        }

    def build_chapter_detail(self, difficulty: str, chapter: int) -> dict:
        """构建单章补漏详情（底图尺寸、收集品 2D 点位/状态/原因、EX 与设施标注）。"""
        diff = str(difficulty).lower()
        if diff not in COLLECTIBLE_DIFFICULTIES:
            raise ValueError(f'不支持的难度：{difficulty}')
        ch = int(chapter)
        world = load_chapter_world(ch, diff)
        canvas = get_chapter_canvas(ch)
        w2c = canvas.world_to_canvas
        names = _load_chapter_names()
        bucket = self._chapter_bucket(diff, ch, create=False) or {}
        saved_items = bucket.get('items') if isinstance(bucket.get('items'), dict) else {}
        static_meta = _chapter_static_item_meta(ch, diff)

        items_out: List[dict] = []
        counts = {st: 0 for st in VALID_ITEM_STATUSES}
        for it in world.items:
            m = dict(static_meta[it.id])
            rec = saved_items.get(it.id) if isinstance(saved_items.get(it.id), dict) else None
            st = _normalize_status(rec.get('status', 'uncollected')) if rec else 'uncollected'
            counts[st] += 1
            m.update({
                'status': st,
                'reason': str(rec.get('reason', '')) if rec else '',
                'manual': bool(rec.get('manual', False)) if rec else False,
                'updated_at': float(rec.get('updated_at', 0.0)) if rec else 0.0,
            })
            items_out.append(m)

        ex_markers = [
            {
                'id': st.game_object,
                'kind': 'ex',
                'position': list(w2c(st.pos)),
            }
            for st in world.stages
            if st.is_ex
        ]
        facility_points = [
            {'id': t.id, 'label': t.game_object, 'category': 'ground_mechanism', 'position': list(w2c(t.pos))}
            for t in world.triggers
        ] + [
            {'id': p.id, 'label': p.game_object, 'category': 'ground_elevator', 'position': list(w2c(p.pos))}
            for p in world.portals
        ]
        facility_transfers = [
            {
                'id': ps.game_object,
                'entry': list(w2c(ps.enter_pos)),
                'exit': list(w2c(ps.exit_pos)),
                'directed': ps.directed,
                'status': 'locked' if ps.bind_trigger_ids else 'active',
            }
            for ps in world.portal_sets
        ]
        blocks = []
        for door in world.doors:
            p1, p2 = door.segment_3d()
            blocks.append({
                'id': door.game_object,
                'point': list(w2c(door.pos)),
                'segment': [list(w2c(p1)), list(w2c(p2))],
            })

        return {
            'instance': self.instance_name,
            'chapter': ch,
            'name': names.get(ch, f'第 {ch} 章'),
            'difficulty': diff,
            'map': {'size': [canvas.width, canvas.height], 'digest': world.digest},
            'list_collected': bucket.get('list_collected'),
            'list_total': bucket.get('list_total'),
            'list_source': bucket.get('list_source') or '',
            'list_updated_at': bucket.get('list_updated_at') or 0.0,
            'unlocked': bucket.get('unlocked'),
            'last_run_at': bucket.get('last_run_at') or 0.0,
            'counts': counts,
            'items': items_out,
            'ex_markers': ex_markers,
            'facilities': {'points': facility_points, 'transfers': facility_transfers},
            'blocks': blocks,
        }
