"""自动主线收集品的章节列表遍历、进度同步与跨章切换调度器。

职责边界：
- 在野外打开右下角章节列表弹窗并切换到指定难度（Normal / Hard）；
- 通过列表中央安全区拖拽平滑上下滚动，扫描可见已解锁章节的收集品进度 `done/total`
  并实时同步写入 `CollectibleStore`（满额自动核销）；
- 跳过已满章节与本轮已尝试章节，自动点击下一个仍有缺口的已解锁章节进入野外；
- 当全部已解锁章节均已满额或本轮已全部尝试时，关闭章节列表并结束任务。
"""

import time
from typing import Dict, Optional, Set, Tuple

import cv2
import numpy as np

from module.campaign.collectible_store import CollectibleStore
from module.campaign.noncombat import (
    CHAPTER_CLOSE_POINT,
    CHAPTER_ENTRY_POINT,
    CHAPTER_TAB_ROI,
    chapter_list_difficulty,
    chapter_list_text,
    chapter_tab_selection,
    load_templates,
    locate,
)
from module.campaign.vision.relic_ocr import scan_chapter_list_page
from module.campaign.world.catalog import load_chapter_world
from module.logger import logger

# 章节列表窗口几何标定（1776×999 客户区，沿用已验证的 7904dce9 实机标定值）：
# 贴顶时 00 章卡片中心 y=200，相邻章行距 94px；拖动起止沿中央空白走廊 x=888 围绕 y=500 对称展开。
LIST_TOP_Y = 200.0
LIST_PITCH = 94.0
LIST_TARGET_Y = 500.0
LIST_SCROLL_X = 888.0
# 保护系数 2.0：向目标章逼近时手势位移取剩余像素的一半，即便惯性放大 2 倍也不会越过目标行来回震荡
LIST_STEP_GUARD = 2.0
LIST_DRAG_LIMIT = 240.0
LIST_SCROLL_SPEED = 0.55
# 灰度帧间差静止判定（对齐 7904dce9：阈值 0.5、最长 4.0s、轮询 0.25s），彻底停稳后再 OCR/点击
LIST_SETTLE_ROI = (620, 155, 1140, 820)
LIST_STILL_DIFF = 0.5
LIST_STILL_TIMEOUT = 4.0
LIST_POLL_INTERVAL = 0.25
# 章节卡片安全可点击纵坐标区间（落在此带外先闭环居中至 LIST_TARGET_Y 再点击）
LIST_CARD_SAFE_Y_MIN = 200.0
LIST_CARD_SAFE_Y_MAX = 735.0
LIST_OPEN_TIMEOUT_SECONDS = 15.0
LIST_MAX_SCROLL_STEPS_PER_DIR = 24
LIST_STALL_LIMIT = 2


def _chapter_has_items(chapter: int, difficulty: str) -> bool:
    """检查数据包中该章该难度是否包含至少一个收集品。"""
    try:
        return len(load_chapter_world(int(chapter), str(difficulty).lower()).items) > 0
    except (FileNotFoundError, KeyError, ValueError):
        return False


def _is_candidate_chapter(
    info: dict,
    difficulty: str,
    visited_chapters: Set[int],
    store: CollectibleStore,
) -> bool:
    """判断章节列表中的某张已解锁卡片是否为本轮应进入收集的目标章节（从第 01 章起）。"""
    ch = int(info['chapter'])
    if ch < 1 or ch in visited_chapters:
        return False
    if not _chapter_has_items(ch, difficulty):
        return False

    collected = info.get('collected')
    total = info.get('total')
    if collected is not None and total is not None and total > 0:
        return collected < total

    # OCR 偶发未读到进度时，优先参考持久化记录；未确认满额则保守进入复核
    saved_done, saved_total = store.get_chapter_progress(difficulty, ch)
    if saved_done is not None and saved_total is not None and saved_total > 0 and saved_done >= saved_total:
        return False
    return True


def _sync_page_to_store(page: dict, difficulty: str, store: CollectibleStore) -> None:
    """将当前页扫描到的所有已解锁章节收集进度批量写入持久化存储。"""
    cards = page.get('cards') or {}
    if not cards:
        return
    for ch, info in cards.items():
        store.record_chapter_progress(
            difficulty,
            int(ch),
            info.get('collected'),
            info.get('total'),
            unlocked=True,
            source='chapter_list',
            auto_confirm_full=True,
            save=False,
        )
    store.save()


def _ensure_chapter_list_open(
    campaign,
    page_session,
    templates: dict,
    difficulty: str,
) -> bool:
    """从野外打开章节列表弹窗并切换到目标难度标签（normal / hard），超时返回 False。"""
    deadline = time.monotonic() + LIST_OPEN_TIMEOUT_SECONDS
    target_label = '困难' if difficulty == 'hard' else '普通'

    while time.monotonic() < deadline:
        page_session.check()
        field = page_session.win.client()
        cur_diff = chapter_list_difficulty(field, templates)
        if cur_diff == difficulty:
            return True
        if cur_diff is not None:
            points = [
                p for text, p in chapter_list_text(field, campaign.chapter_ocr, CHAPTER_TAB_ROI)
                if text == target_label
            ]
            if len(points) == 1:
                page_session.tap(points[0], 1.5)
                logger.info(f'收集品跨章：在章节列表切换至{target_label}难度。')
            page_session.pause(0.5)
            continue

        # 切标签过渡帧标题暂隐时仅等待，不重复点击右下角入口
        if chapter_tab_selection(field) is not None:
            page_session.pause(0.4)
            continue

        page_session.tap(CHAPTER_ENTRY_POINT, 1.8)
        page_session.pause(0.55)
    return False


def _close_chapter_list(page_session, templates: dict) -> None:
    """安全关闭章节列表弹窗，避免遗留弹窗阻塞后续状态识别。"""
    for _ in range(4):
        page_session.check()
        field = page_session.win.client()
        if locate(field, templates, 'chapter_list')[1] is None and chapter_tab_selection(field) is None:
            return
        page_session.tap(CHAPTER_CLOSE_POINT, 1.0)
        page_session.pause(0.5)


def _list_entry_y(chapter: int) -> float:
    """章节号到列表内容绝对行坐标（列表贴顶时卡片中心 y，相邻章均匀间隔 LIST_PITCH）。"""
    return LIST_TOP_Y + int(chapter) * LIST_PITCH


def _list_offset(cards: Dict[int, dict]) -> Optional[float]:
    """由当前帧所有可见章节卡片中心 y 反推列表滚动偏移（中位数抗单行偏差）。"""
    if not cards:
        return None
    offsets = [_list_entry_y(ch) - float(info['center'][1]) for ch, info in cards.items()]
    return float(np.median(offsets))


def _grab_list_gray(page_session) -> np.ndarray:
    """截取章节列表主体区域灰度图（int16），供静止与停滞帧差判定。"""
    x1, y1, x2, y2 = LIST_SETTLE_ROI
    crop = page_session.win.client()[y1:y2, x1:x2]
    return cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY).astype(np.int16)


def _wait_list_settled(page_session, timeout: float = LIST_STILL_TIMEOUT) -> np.ndarray:
    """等待章节列表惯性完全停下（灰度帧间平均绝对差 < LIST_STILL_DIFF），返回静止区域灰度。"""
    prev = _grab_list_gray(page_session)
    deadline = time.monotonic() + float(timeout)
    while time.monotonic() < deadline:
        page_session.pause(LIST_POLL_INTERVAL)
        cur = _grab_list_gray(page_session)
        if float(np.mean(np.abs(cur - prev))) < LIST_STILL_DIFF:
            return cur
        prev = cur
    return prev


def _drag_list_by_delta(page_session, delta: float) -> float:
    """沿列表中央走廊按有符号位移拖拽：delta > 0 内容上移（看更大章），delta < 0 内容下移（看更小章）。

    松手后通过 `_wait_list_settled` 等待惯性完全停稳再返回。
    """
    clamped = max(-LIST_DRAG_LIMIT, min(LIST_DRAG_LIMIT, float(delta)))
    if abs(clamped) < 10.0:
        return 0.0
    half = clamped * 0.5
    start = (LIST_SCROLL_X, LIST_TARGET_Y + half)
    end = (LIST_SCROLL_X, LIST_TARGET_Y - half)
    page_session.drag_client(start, end, speed=LIST_SCROLL_SPEED)
    _wait_list_settled(page_session)
    return clamped


def _scroll_list(page_session, direction: str, *, span: Optional[float] = None) -> float:
    """按方向翻页拖拽（'toward_lower' 看更小章 / 'toward_higher' 看更大章），返回实际发送位移。"""
    dist = LIST_DRAG_LIMIT if span is None else min(LIST_DRAG_LIMIT, max(40.0, float(span)))
    delta = -dist if direction == 'toward_lower' else dist
    return _drag_list_by_delta(page_session, delta)


def _select_chapter_on_current_page(
    campaign,
    page_session,
    templates: dict,
    target_info: dict,
    difficulty: str,
) -> Optional[int]:
    """点击当前可见目标章节卡片进入野外；若贴近上下裁切边先按闭环保护步长居中，并确认列表已关闭。"""
    ch = int(target_info['chapter'])
    if target_info.get('is_current'):
        logger.info(f'收集品跨章：第 {ch} 章（{difficulty.upper()}）已在当前野外，关闭列表继续收集。')
        _close_chapter_list(page_session, templates)
        return ch

    cur_info = dict(target_info)
    for attempt in range(1, 4):
        cx, cy = cur_info['center']
        # 卡片落于安全点击带外时，按 remaining / LIST_STEP_GUARD 闭环微调居中至 LIST_TARGET_Y
        if cy < LIST_CARD_SAFE_Y_MIN or cy > LIST_CARD_SAFE_Y_MAX:
            remaining = float(cy) - LIST_TARGET_Y
            drag = (1.0 if remaining >= 0 else -1.0) * min(LIST_DRAG_LIMIT, max(60.0, abs(remaining) / LIST_STEP_GUARD))
            logger.info(
                f'收集品跨章：第 {ch} 章卡片位于边缘 y={cy:.0f}，闭环微调 delta={drag:+.0f}px 居中后再点击。'
            )
            _drag_list_by_delta(page_session, drag)
            field = page_session.win.client()
            refreshed = scan_chapter_list_page(field, campaign.chapter_ocr, templates, expected_difficulty=difficulty)
            if refreshed and ch in refreshed.get('cards', {}):
                cur_info = refreshed['cards'][ch]
                cx, cy = cur_info['center']
            else:
                logger.warning(f'收集品跨章：微调后第 {ch} 章暂不在当前页，重新扫描。')
                return None

        logger.info(
            f'收集品跨章：选择第 {ch} 章（{difficulty.upper()}，进度 '
            f'{cur_info.get("collected")}/{cur_info.get("total")}，第 {attempt}/3 次），'
            f'点击 ({cx:.0f}, {cy:.0f})。'
        )
        page_session.tap((cx, cy), 1.0)
        page_session.pause(0.8)
        deadline = time.monotonic() + 3.5
        while time.monotonic() < deadline:
            page_session.check()
            field = page_session.win.client()
            if locate(field, templates, 'chapter_list')[1] is None and chapter_tab_selection(field) is None:
                return ch
            page_session.pause(0.35)

        # 点击后列表未关闭，等待彻底静止并重扫最新卡片位置再重试
        _wait_list_settled(page_session)
        field = page_session.win.client()
        refreshed = scan_chapter_list_page(field, campaign.chapter_ocr, templates, expected_difficulty=difficulty)
        if refreshed and ch in refreshed.get('cards', {}):
            cur_info = refreshed['cards'][ch]
        else:
            logger.warning(f'收集品跨章：点击第 {ch} 章后列表未关闭且卡片已移出视野，放弃本次选择并重扫。')
            return None

    logger.warning(f'收集品跨章：连续 3 次点击第 {ch} 章未能离开章节列表。')
    return None


def scan_and_enter_next_chapter(
    campaign,
    page_session,
    store: CollectibleStore,
    difficulty: str,
    visited_chapters: Set[int],
    *,
    current_chapter: Optional[int] = None,
    prefer_lower_first: bool = True,
) -> Optional[int]:
    """打开章节列表遍历所有已解锁章节收集进度，并自动切入下一个未满目标章节。

    策略：
    1. 打开列表并锁定到目标难度，先扫描当前页全部已解锁章节并写入 `CollectibleStore`；
    2. 若指定了 `current_chapter` 且列表打开时跳过了 `current_chapter + 1`（例如刚打完 15 章，
       列表默认停在 17–19 章而把 16 章裁在顶部上方），先向小章方向滚动将 `current_chapter + 1`
       纳入视野再选择，保证顺次推进而不漏过紧邻下一章；
    3. 当前页存在未满且本轮未尝试的章节时优先进入（有 `current_chapter` 时优先选 `>= current_chapter + 1`
       中最小者，否则选当前页最小者）；
    4. 否则依次向小章方向与大章方向滚动扫描：每屏即时写入进度，一旦发现未满候选立刻进入；
       遇到第 1 章、连续两次滚动页面无变化或触达上锁章节区域时停止该方向滚动；
    5. 若全列表所有已解锁章节均已满额或本轮已全部尝试，关闭章节列表并返回 None。
    """
    templates = load_templates()
    if not _ensure_chapter_list_open(campaign, page_session, templates, difficulty):
        logger.warning(f'收集品跨章：打开 {difficulty.upper()} 章节列表超时。')
        return None
    _wait_list_settled(page_session)

    scanned_chapters: Dict[int, Tuple[Optional[int], Optional[int]]] = {}
    expected_next = (int(current_chapter) + 1) if current_chapter is not None else None

    def _scan_and_pick(*, prefer_after_current: bool = False) -> Tuple[Optional[dict], Optional[dict]]:
        field = page_session.win.client()
        page = scan_chapter_list_page(field, campaign.chapter_ocr, templates, expected_difficulty=difficulty)
        if page is None:
            return None, None
        _sync_page_to_store(page, difficulty, store)
        cards = page['cards']
        for ch, info in cards.items():
            scanned_chapters[ch] = (info.get('collected'), info.get('total'))
        candidates = [
            info for _, info in sorted(cards.items())
            if _is_candidate_chapter(info, difficulty, visited_chapters, store)
        ]
        if not candidates:
            return page, None
        if prefer_after_current and expected_next is not None:
            forward = [info for info in candidates if int(info['chapter']) >= expected_next]
            if forward:
                return page, forward[0]
        return page, candidates[0]

    page, pick = _scan_and_pick(prefer_after_current=True)

    # 若游戏打开列表后定位偏下，把紧邻下一章（current_chapter + 1）裁到了顶部上方，
    # 按 7904dce9 标定行距反推 list_offset，以 remaining / LIST_STEP_GUARD 闭环逼近目标行（不甩过头）
    if (
        expected_next is not None
        and expected_next >= 1
        and expected_next not in visited_chapters
        and page is not None
        and page.get('cards')
        and min(page['cards'].keys()) > expected_next
    ):
        logger.info(
            f'收集品跨章：当前视野最小章为第 {min(page["cards"].keys())} 章，'
            f'闭环滚动核对紧邻第 {expected_next} 章。'
        )
        prev_keys = tuple(sorted(page['cards'].keys()))
        stalls = 0
        for _ in range(LIST_MAX_SCROLL_STEPS_PER_DIR):
            page_session.check()
            cards_now = page['cards'] if page and page.get('cards') else {}
            if expected_next in cards_now:
                break
            offset = _list_offset(cards_now)
            if offset is not None:
                remaining = _list_entry_y(expected_next) - offset - LIST_TARGET_Y
                if abs(remaining) < 20.0:
                    break
                drag = (1.0 if remaining >= 0 else -1.0) * min(
                    LIST_DRAG_LIMIT, max(50.0, abs(remaining) / LIST_STEP_GUARD)
                )
                _drag_list_by_delta(page_session, drag)
            else:
                _scroll_list(page_session, 'toward_lower')
            page, pick = _scan_and_pick(prefer_after_current=True)
            cur_keys = tuple(sorted(page['cards'].keys())) if page and page.get('cards') else ()
            if expected_next in cur_keys:
                break
            if cur_keys == prev_keys:
                stalls += 1
                if stalls >= LIST_STALL_LIMIT:
                    break
            else:
                stalls = 0
                prev_keys = cur_keys

    if pick is not None:
        chosen = _select_chapter_on_current_page(campaign, page_session, templates, pick, difficulty)
        if chosen is not None:
            return chosen

    directions = ('toward_lower', 'toward_higher') if prefer_lower_first else ('toward_higher', 'toward_lower')
    for direction in directions:
        prev_keys = tuple(sorted(page['cards'].keys())) if page and page.get('cards') else ()
        stalls = 0
        for _ in range(LIST_MAX_SCROLL_STEPS_PER_DIR):
            page_session.check()
            if direction == 'toward_lower' and prev_keys and min(prev_keys) <= 1:
                break
            if direction == 'toward_higher' and page and page.get('locked_chapters') and not page.get('cards'):
                break
            _scroll_list(page_session, direction)
            page, pick = _scan_and_pick(prefer_after_current=(direction == 'toward_higher'))
            if pick is not None:
                chosen = _select_chapter_on_current_page(campaign, page_session, templates, pick, difficulty)
                if chosen is not None:
                    return chosen
            cur_keys = tuple(sorted(page['cards'].keys())) if page and page.get('cards') else ()
            if cur_keys == prev_keys:
                stalls += 1
                if stalls >= LIST_STALL_LIMIT:
                    break
            else:
                stalls = 0
                prev_keys = cur_keys
            if direction == 'toward_higher' and page and page.get('locked_chapters'):
                # 当前屏已出现上锁章节且没有更多未满候选，无需继续向锁区滚动
                break

    full_cnt = sum(1 for done, total in scanned_chapters.values() if done is not None and total and done >= total)
    logger.info(
        f'收集品跨章：已遍历 {difficulty.upper()} 章节列表 {len(scanned_chapters)} 章'
        f'（已满 {full_cnt} 章），无更多可收集章节，关闭列表结束任务。'
    )
    _close_chapter_list(page_session, templates)
    return None
