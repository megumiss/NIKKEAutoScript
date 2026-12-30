"""自动主线收集品的章节列表遍历、进度同步与跨章切换调度器。

职责边界：
- 在野外打开右下角章节列表弹窗并切换到指定难度（Normal / Hard）；
- 通过列表中央安全区鼠标滚轮上下滚动，扫描可见已解锁章节的收集品进度 `done/total`
  并实时同步写入 `CollectibleStore`（满额自动核销）；
- 收集时跳过已满章节与本轮已尝试章节；右下角下一章允许穿过这些章节，避免列表跨页跳选；
- 当全部已解锁章节均已满额或本轮已全部尝试时，关闭章节列表并结束任务。
"""

import re
import time
from typing import Dict, Optional, Set, Tuple

import cv2
import numpy as np

from module.campaign.collectible_store import CollectibleStore
from module.campaign.noncombat import (
    CHAPTER_CLOSE_POINT,
    CHAPTER_ENTRY_POINT,
    CHAPTER_NEXT_POINT,
    CHAPTER_NEXT_ROI,
    CHAPTER_PREV_POINT,
    CHAPTER_PREV_ROI,
    CHAPTER_TAB_ROI,
    chapter_list_difficulty,
    chapter_list_text,
    chapter_tab_selection,
    load_templates,
    locate,
)
from module.campaign.vision.frame import minimap_state
from module.campaign.vision.relic_ocr import (
    read_top_right_quest_chapter,
    scan_chapter_list_page,
)
from module.campaign.world.catalog import load_chapter_world
from module.logger import logger

# 野外右下角直点邻章的最大尝试次数（全部未切换后须打开章节弹窗核验是否后续章未解锁）
DIRECT_ADJACENT_MAX_RETRIES = 3
# 相邻章节按钮上方小三角箭头的 10×8 二值模板（右箭头，左箭头取其水平镜像），与数字亮度解耦
_ADJACENT_NEXT_ARROW_TEMPLATE = np.array(
    [
        [1.0 if ch == '#' else 0.0 for ch in row]
        for row in (
            '........',
            '.##.....',
            '.####...',
            '.#####..',
            '.######.',
            '.######.',
            '.#####..',
            '.####...',
            '.##.....',
            '........',
        )
    ],
    dtype=np.float32,
)
_ADJACENT_PREV_ARROW_TEMPLATE = _ADJACENT_NEXT_ARROW_TEMPLATE[:, ::-1].copy()
# 1776×999 留档标定：无按钮最大相关度 0.703，有按钮最小相关度 0.821，阈值取中位偏上
ADJACENT_ARROW_MATCH_THRESHOLD = 0.75
# 按钮数字位于 ROI 顶部向下 12~36px，裁掉箭头后放大 2 倍识别
ADJACENT_BUTTON_DIGIT_Y = (12, 36)
ADJACENT_BUTTON_OCR_SCALE = 2
ADJACENT_BUTTON_OCR_THRESHOLD = 0.90

# 章节列表窗口几何标定（1776×999 客户区，沿用已验证的 7904dce9 实机标定值）：
# 贴顶时 00 章卡片中心 y=200，相邻章行距 94px；滚轮位置固定在中央空白走廊 x=888, y=500。
LIST_TOP_Y = 200.0
LIST_PITCH = 94.0
LIST_TARGET_Y = 500.0
LIST_SCROLL_X = 888.0
# 保护系数 2.0：向目标章逼近时按剩余像素的一半换算滚轮格数，减少惯性越过目标行后的震荡
LIST_STEP_GUARD = 2.0
# 实机留档标定（1776×999）：单格滚轮实际位移约 52px（3 格约 156px / 1.66 章）；
# 单次上限 7 格（约 364px / 3.9 章）：兼顾翻页效率、6~7 章视口内留出重叠避免漏扫，
# 且在 PostMessage 滚动降级（65px/格，中心 y=500）下仍严格落在客户区纵坐标范围内。
LIST_WHEEL_PIXELS = 52.0
LIST_WHEEL_LIMIT = 7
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


def _infer_card_story_cleared(
    ch: int,
    page: Optional[dict],
    difficulty: str,
    *,
    is_last_chapter: bool = False,
) -> Optional[bool]:
    """根据章节列表当前页信息判定第 `ch` 章主线是否已推完（True/False，无法判断返回 None）。

    规则：
    - 章节按顺序解锁，任何大于 `ch` 的已解锁卡片都能证明当前章已推完，并优先于低章锁标记的 OCR 矛盾结果；
      否则 `ch + 1` 在 `locked_chapters` 中 → False（不要求蓝菱形满额，因 Boss 后支线怪可能仍在）；
    - 卡片自身带有 `MAIN QUEST` / `NEW CHAPTER` 徽章 → False；
    - 最后一章（无下一章按钮）：普通模式无 `MAIN QUEST` / `NEW CHAPTER` 即视为已推完；
      困难模式因无主线徽章且无法区分“Boss 已清”与“未打到 Boss 前置”，保守要求蓝菱形 `stage_done >= stage_total`。
    """
    if not page:
        return None
    cards = page.get('cards') or {}
    locked = set(page.get('locked_chapters') or ())
    info = cards.get(int(ch))

    if any(int(card_ch) > int(ch) for card_ch in cards):
        return True
    if (int(ch) + 1) in locked:
        return False
    if info is None:
        return None

    if info.get('has_main_quest') or info.get('has_new_chapter'):
        return False

    if is_last_chapter:
        if str(difficulty).lower() == 'normal':
            return True
        stage_done = info.get('stage_done')
        stage_total = info.get('stage_total')
        if stage_done is not None and stage_total is not None and stage_total > 0:
            return int(stage_done) >= int(stage_total)
        return False
    return None


def _is_candidate_chapter(
    info: dict,
    difficulty: str,
    visited_chapters: Set[int],
    store: CollectibleStore,
    page: Optional[dict] = None,
) -> bool:
    """判断章节列表中的某张已解锁卡片是否为本轮应进入收集的目标章节（从第 01 章起，跳过未推完章节）。"""
    ch = int(info['chapter'])
    if ch < 1 or ch in visited_chapters:
        return False
    if not _chapter_has_items(ch, difficulty):
        return False

    page_cleared = _infer_card_story_cleared(ch, page, difficulty, is_last_chapter=False)
    if page_cleared is False:
        return False
    if page_cleared is None and store.get_chapter_story_cleared(difficulty, ch) is False:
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
    """将当前页扫描到的所有已解锁/上锁章节收集进度与主线通关状态批量写入持久化存储。"""
    cards = page.get('cards') or {}
    locked = page.get('locked_chapters') or ()
    if not cards and not locked:
        return
    for ch, info in cards.items():
        cleared = _infer_card_story_cleared(int(ch), page, difficulty, is_last_chapter=False)
        store.record_chapter_progress(
            difficulty,
            int(ch),
            info.get('collected'),
            info.get('total'),
            unlocked=True,
            story_cleared=cleared,
            source='chapter_list',
            auto_confirm_full=True,
            save=False,
        )
    for locked_ch in locked:
        store.record_chapter_progress(
            difficulty,
            int(locked_ch),
            None,
            None,
            unlocked=False,
            story_cleared=False,
            source='chapter_list',
            auto_confirm_full=False,
            save=False,
        )
        if int(locked_ch) - 1 >= 1:
            store.record_chapter_story_cleared(difficulty, int(locked_ch) - 1, False, save=False)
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


def _scroll_list_by_delta(page_session, delta: float) -> float:
    """按有符号像素位移换算鼠标滚轮：delta > 0 看更大章，delta < 0 看更小章。

    按标定的单格位移（LIST_WHEEL_PIXELS）换算滚轮格数并限制上限（LIST_WHEEL_LIMIT）；
    滚轮结束后等待惯性完全停稳再返回估算位移。
    实际位置仍由调用方重新 OCR 卡片中心闭环校正，不把估算位移当作真实滚动距离。
    """
    if abs(float(delta)) < 10.0:
        return 0.0
    count = max(1, min(LIST_WHEEL_LIMIT, int(round(abs(float(delta)) / LIST_WHEEL_PIXELS))))
    direction = -1 if delta > 0 else 1
    page_session.scroll_client((LIST_SCROLL_X, LIST_TARGET_Y), count, direction)
    _wait_list_settled(page_session)
    return float(count * LIST_WHEEL_PIXELS * (1 if delta > 0 else -1))


def _scroll_list(page_session, direction: str, *, span: Optional[float] = None) -> float:
    """按方向滚动滚轮（'toward_lower' 看更小章 / 'toward_higher' 看更大章），返回估算位移。"""
    max_delta = LIST_WHEEL_LIMIT * LIST_WHEEL_PIXELS
    dist = max_delta if span is None else min(max_delta, max(40.0, float(span)))
    delta = -dist if direction == 'toward_lower' else dist
    return _scroll_list_by_delta(page_session, delta)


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
            delta = (1.0 if remaining >= 0 else -1.0) * min(
                LIST_WHEEL_LIMIT * LIST_WHEEL_PIXELS,
                max(60.0, abs(remaining) / LIST_STEP_GUARD),
            )
            logger.info(
                f'收集品跨章：第 {ch} 章卡片位于边缘 y={cy:.0f}，闭环微调 delta={delta:+.0f}px 居中后再点击。'
            )
            _scroll_list_by_delta(page_session, delta)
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


def _adjacent_button_visible(
    field_bgr: np.ndarray,
    roi: Tuple[int, int, int, int],
    is_next: bool,
) -> bool:
    """按上方小三角图标判断右下角相邻章节按钮是否存在，不受章号 OCR 成败或明暗影响。

    在 ROI 顶部 12px 条带内全宽匹配 10×8 二值箭头模板，相关系数阈值 0.75。
    输入非三通道图、ROI 宽度小于模板或高度不足 10px 时返回 False。
    """
    if field_bgr is None or field_bgr.ndim != 3:
        return False
    h, w = field_bgr.shape[:2]
    x1, y1, x2, y2 = roi
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(w, x2), min(h, y2)
    strip_h = min(12, y2 - y1)
    template = _ADJACENT_NEXT_ARROW_TEMPLATE if is_next else _ADJACENT_PREV_ARROW_TEMPLATE
    if x2 - x1 < template.shape[1] or strip_h < template.shape[0]:
        return False
    strip_gray = cv2.cvtColor(field_bgr[y1:y1 + strip_h, x1:x2], cv2.COLOR_BGR2GRAY).astype(np.float32)
    score = float(cv2.matchTemplate(strip_gray, template, cv2.TM_CCOEFF_NORMED).max())
    return score >= ADJACENT_ARROW_MATCH_THRESHOLD


def _read_adjacent_button_chapter(
    field_bgr: np.ndarray,
    ocr_reader,
    roi: Tuple[int, int, int, int],
) -> Optional[int]:
    """读取野外右下角「上一章 / 下一章」按钮上的章号数字；按钮不存在或数字识别不可靠返回 None。

    先用箭头模板排除无按钮背景，再只裁数字带放大 2 倍识别，避免上方箭头干扰导致 `09` 被读成 `0g`。
    仅接受完整 1~2 位数字且置信度不低于 0.90，不将普通字母或多位串中的局部数字当作章号。
    """
    is_next = tuple(roi) == tuple(CHAPTER_NEXT_ROI)
    if ocr_reader is None or not _adjacent_button_visible(field_bgr, roi, is_next):
        return None
    h, w = field_bgr.shape[:2]
    x1, x2 = max(0, roi[0]), min(w, roi[2])
    y1, y2 = max(0, roi[1]), min(h, roi[3])
    crop = field_bgr[y1 + ADJACENT_BUTTON_DIGIT_Y[0]:min(y2, y1 + ADJACENT_BUTTON_DIGIT_Y[1]), x1:x2]
    if crop.size == 0:
        return None
    crop = cv2.resize(
        crop,
        None,
        fx=ADJACENT_BUTTON_OCR_SCALE,
        fy=ADJACENT_BUTTON_OCR_SCALE,
        interpolation=cv2.INTER_CUBIC,
    )
    crop_rgb = cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)
    raw = ocr_reader.ocr(crop_rgb, direct_ocr=True, threshold=ADJACENT_BUTTON_OCR_THRESHOLD)
    text = raw.get('text', '') if isinstance(raw, dict) else str(raw or '')
    match = re.fullmatch(r'[0-9]{1,2}', text.strip())
    if not match:
        return None
    ch = int(match.group(0))
    return ch if 1 <= ch <= 99 else None


def _try_direct_adjacent_chapter(
    campaign,
    page_session,
    store: CollectibleStore,
    difficulty: str,
    visited_chapters: Set[int],
    current_chapter: Optional[int],
    *,
    allow_direct_unscanned: bool = True,
) -> Tuple[Optional[int], bool]:
    """在野外尝试直接点击右下角「下一章 / 上一章」按钮切章，避免无谓打开和滚动章节列表。

    下一章即使已满或已访问也允许直点进入，作为逐章向后的通行路径；上一章仍只用于补收集缺口。

    返回 `(switched_chapter, direct_next_failed)`：
    - `switched_chapter` 非空表示直点已成功触发切章；
    - `direct_next_failed=True` 表示右侧「下一章」按钮可见但连续 3 次点击均未触发切章，
      调用方必须打开章节弹窗先核验是否后续章节未解锁，未解锁则直接停止，不可直接回退弹窗翻找其他章。
    """
    if current_chapter is None:
        return None, False
    field = page_session.win.client()
    if minimap_state(field) != 'compact':
        return None, False

    candidates = [
        (
            int(current_chapter) + 1,
            CHAPTER_NEXT_POINT,
            CHAPTER_NEXT_ROI,
            CHAPTER_PREV_ROI,
            '下一章',
            True,
            bool(allow_direct_unscanned),
        ),
        (
            int(current_chapter) - 1,
            CHAPTER_PREV_POINT,
            CHAPTER_PREV_ROI,
            CHAPTER_NEXT_ROI,
            '上一章',
            False,
            False,
        ),
    ]

    for target_ch, click_pt, roi, opposite_roi, side_label, is_next, allow_unscanned in candidates:
        if target_ch < 1 or (not is_next and target_ch in visited_chapters):
            continue
        if not _chapter_has_items(target_ch, difficulty):
            continue

        saved_done, saved_total = store.get_chapter_progress(difficulty, target_ch)
        has_known_progress = saved_done is not None and saved_total is not None and saved_total > 0
        if has_known_progress:
            # 下一章已满或已访也可作为顺序通道；进入后由实时进度决定是否收集并继续向后
            if saved_done >= saved_total and not is_next:
                continue
        elif not allow_unscanned:
            continue

        btn_ch = _read_adjacent_button_chapter(field, campaign.chapter_ocr, roi)
        if btn_ch != target_ch:
            continue

        for attempt in range(1, DIRECT_ADJACENT_MAX_RETRIES + 1):
            page_session.check()
            logger.info(
                f'收集品跨章：直接点击右下角{side_label}按钮切换至第 {target_ch} 章'
                f'（{difficulty.upper()}，第 {attempt}/{DIRECT_ADJACENT_MAX_RETRIES} 次），'
                f'点击 ({click_pt[0]}, {click_pt[1]})。'
            )
            page_session.tap(click_pt, 1.0)
            page_session.pause(0.6)
            deadline = time.monotonic() + 2.8
            while time.monotonic() < deadline:
                page_session.check()
                after = page_session.win.client()
                if minimap_state(after) != 'compact':
                    return target_ch, False
                if _read_adjacent_button_chapter(after, campaign.chapter_ocr, opposite_roi) == int(current_chapter):
                    return target_ch, False
                page_session.pause(0.35)
            field = page_session.win.client()
            if minimap_state(field) != 'compact':
                return target_ch, False
            if _read_adjacent_button_chapter(field, campaign.chapter_ocr, roi) != target_ch:
                break

        if is_next:
            logger.warning(
                f'收集品跨章：连续 {DIRECT_ADJACENT_MAX_RETRIES} 次直点右下角下一章（第 {target_ch} 章）未切换，'
                f'打开章节弹窗核验是否未解锁。'
            )
            return None, True
        logger.warning(f'收集品跨章：右下角{side_label}按钮点击第 {target_ch} 章未触发切章，回退章节列表。')
    return None, False


def verify_chapter_cleared_for_collectibles(
    campaign,
    page_session,
    store: CollectibleStore,
    difficulty: str,
    chapter: int,
) -> Tuple[bool, str]:
    """在开始收集当前章节前核验主线是否已推完；未推完返回 `(False, 原因)` 以停止收集。

    顺序：
    1. 按右下角下一章按钮箭头是否存在判断是否处于最后一章（不受数字 OCR 误读影响）；
    2. 普通模式先读右上角任务条 `通关 [Q-xx]` 快判：`Q == chapter` 直接判未推完停止，`Q > chapter` 直接放行；
    3. 非最后一章若持久化已缓存 `story_cleared=True`，直接放行；
    4. 否则打开一次章节弹窗读取当前章与下一章（必要时轻滚纳入视野），按 `_infer_card_story_cleared` 判定后关闭弹窗。
    """
    ch = int(chapter)
    field = page_session.win.client()
    if minimap_state(field) != 'compact':
        return True, '非紧凑野外跳过门禁'

    is_last_chapter = not _adjacent_button_visible(field, CHAPTER_NEXT_ROI, is_next=True)

    if str(difficulty).lower() == 'normal':
        quest_ch = read_top_right_quest_chapter(field, campaign.chapter_ocr)
        if quest_ch is not None:
            if quest_ch == ch:
                store.record_chapter_story_cleared(difficulty, ch, False)
                return False, f'普通主线任务仍停留在第 {ch} 章，当前章节未推完'
            if quest_ch > ch:
                store.record_chapter_story_cleared(difficulty, ch, True)
                return True, f'普通主线已推进至第 {quest_ch} 章'

    if not is_last_chapter and store.get_chapter_story_cleared(difficulty, ch) is True:
        return True, '已缓存主线通关状态'

    templates = load_templates()
    if not _ensure_chapter_list_open(campaign, page_session, templates, difficulty):
        logger.warning(f'第 {ch} 章主线通关核验打开章节列表超时，保守停止收集。')
        return False, '打开章节列表核验超时'
    try:
        _wait_list_settled(page_session)
        page = scan_chapter_list_page(
            page_session.win.client(),
            campaign.chapter_ocr,
            templates,
            expected_difficulty=difficulty,
        )
        if page is not None:
            _sync_page_to_store(page, difficulty, store)

        # 若非最后一章但 ch + 1 刚好落在弹窗底部外侧，向大章方向轻滚最多 2 次纳入核验
        for _ in range(2):
            if page is None:
                break
            cleared = _infer_card_story_cleared(ch, page, difficulty, is_last_chapter=is_last_chapter)
            if cleared is not None:
                break
            _scroll_list(page_session, 'toward_higher')
            page = scan_chapter_list_page(
                page_session.win.client(),
                campaign.chapter_ocr,
                templates,
                expected_difficulty=difficulty,
            )
            if page is not None:
                _sync_page_to_store(page, difficulty, store)

        cleared = _infer_card_story_cleared(ch, page, difficulty, is_last_chapter=is_last_chapter)
        if cleared is False:
            store.record_chapter_story_cleared(difficulty, ch, False)
            if is_last_chapter:
                return False, f'最后一章第 {ch} 章（{difficulty.upper()}）主线尚未推完'
            return False, f'下一章第 {ch + 1} 章（{difficulty.upper()}）尚未解锁，当前章未推完'
        if cleared is True:
            store.record_chapter_story_cleared(difficulty, ch, True)
            return True, '章节列表已确认主线通关'
        return True, '章节列表未见锁章标记'
    finally:
        _close_chapter_list(page_session, templates)


def scan_and_enter_next_chapter(
    campaign,
    page_session,
    store: CollectibleStore,
    difficulty: str,
    visited_chapters: Set[int],
    *,
    current_chapter: Optional[int] = None,
    prefer_lower_first: bool = True,
    allow_direct_unscanned: bool = True,
) -> Optional[int]:
    """选择并自动切入下一个未满收集目标章节；后续章节未解锁或全部已满/已访时返回 None。

    策略：
    1. 优先尝试在野外直接点击右下角「下一章 / 上一章」按钮一步切入邻章（最多 3 次）；
    2. 若连续 3 次直点下一章均未切换，打开章节弹窗专门核验 `current_chapter + 1` 是否未解锁：
       确认未解锁（或当前章未推完）时直接关闭弹窗并停止收集，不再回退弹窗翻找其他章；
    3. 其余场景（如邻章已满或需跨多章跳转）打开章节列表并确保处于目标难度，扫描当前页并写入 `store`；
       若 `current_chapter + 1` 被裁到视野上方，闭环向上滚动纳入视野再选；
    4. 仅挑选已确认未上锁且未满额的目标章节进入；全列表无目标时关闭弹窗并返回 None。
    """
    # 仅右侧下一章按钮确实不存在时才直接结束；按钮存在但数字未读出时交给下方直点或章节列表核验
    if current_chapter is not None:
        field_now = page_session.win.client()
        if minimap_state(field_now) == 'compact':
            if not _adjacent_button_visible(field_now, CHAPTER_NEXT_ROI, is_next=True):
                logger.info(
                    f'收集品跨章：第 {current_chapter} 章（{difficulty.upper()}）右侧无后续章节按钮，'
                    f'已抵达最后一章，结束收集。'
                )
                return None

    direct_ch, direct_next_failed = _try_direct_adjacent_chapter(
        campaign,
        page_session,
        store,
        difficulty,
        visited_chapters,
        current_chapter,
        allow_direct_unscanned=allow_direct_unscanned,
    )
    if direct_ch is not None:
        return direct_ch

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
            if _is_candidate_chapter(info, difficulty, visited_chapters, store, page=page)
        ]
        if not candidates:
            return page, None
        if prefer_after_current and expected_next is not None:
            forward = [info for info in candidates if int(info['chapter']) >= expected_next]
            if forward:
                return page, forward[0]
        return page, candidates[0]

    page, pick = _scan_and_pick(prefer_after_current=True)

    # 直点右下角下一章 3 次均未切换：必须先在弹窗核验下一章是否未解锁，未解锁则直接停跑
    if direct_next_failed and expected_next is not None:
        for _ in range(2):
            if page is None:
                break
            cards_now = page.get('cards') or {}
            locked_now = set(page.get('locked_chapters') or ())
            if expected_next in locked_now or expected_next in cards_now:
                break
            _scroll_list(page_session, 'toward_higher')
            page, pick = _scan_and_pick(prefer_after_current=True)

        locked_now = set(page.get('locked_chapters') or ()) if page else set()
        cards_now = (page.get('cards') or {}) if page else {}
        cur_cleared = (
            _infer_card_story_cleared(int(current_chapter), page, difficulty, is_last_chapter=False)
            if current_chapter is not None else None
        )
        if expected_next in locked_now or cur_cleared is False or expected_next not in cards_now:
            logger.info(
                f'收集品跨章：经章节弹窗核验，第 {expected_next} 章（{difficulty.upper()}）尚未解锁'
                f'（当前第 {current_chapter} 章未推完），关闭弹窗并停止收集。'
            )
            _close_chapter_list(page_session, templates)
            return None
        # 确认第 expected_next 章实际已解锁（此前直点偶发漏响应），仅允许选择该章
        chosen = _select_chapter_on_current_page(
            campaign,
            page_session,
            templates,
            cards_now[expected_next],
            difficulty,
        )
        if chosen is not None:
            return chosen
        _close_chapter_list(page_session, templates)
        return None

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
                delta = (1.0 if remaining >= 0 else -1.0) * min(
                    (LIST_WHEEL_LIMIT * LIST_WHEEL_PIXELS), max(50.0, abs(remaining) / LIST_STEP_GUARD)
                )
                _scroll_list_by_delta(page_session, delta)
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


def _cleanup_chapter_counts(chapter: int, difficulty: str) -> Tuple[int, int]:
    """返回章节数据包中的 EX 与普通小怪总数；资源缺失时返回两个零供上层保守跳过。"""
    try:
        world = load_chapter_world(int(chapter), str(difficulty).lower())
    except (FileNotFoundError, KeyError, ValueError):
        return 0, 0
    ex_total = sum(1 for stage in world.stages if stage.is_ex)
    normal_total = sum(1 for stage in world.stages if stage.category_name == 'normal')
    return ex_total, normal_total


def scan_and_enter_next_cleanup_chapter(
    campaign,
    page_session,
    difficulty: str,
    visited_chapters: Set[int],
    progress_out: Optional[dict] = None,
    cards_cache: Optional[Dict[int, dict]] = None,
    start_chapter: Optional[int] = None,
) -> Optional[int]:
    """从当前位置向低章单程扫描并从最低章进入一个有补漏缺口的章节。

    打开游戏内章节弹窗后直接逐页扫描当前及更低章节，直到第 01 章，不回顶后向高章补扫。
    汇总每章蓝色关卡进度以及数据包中的 EX/普通小怪数量。仅 `stage_done == stage_total`
    记为 COMPLETE；进度缺失按待补漏处理并进入实地复核。本轮已访问章节不重复进入，全部
    完成或无法打开弹窗时关闭列表并返回 None。选中章节时将卡片进度写入 progress_out，
    供章节内按剩余 EX 和主线目标数量停止对应侦察。首次全量扫描结果写入 cards_cache；
    后续传入 start_chapter 时直接复用缓存选择后续待补漏章节，不重复识别全部章节。
    自动 EX 关闭时，章节是否完成仅按主线进度判断，EX 缺口不会使章节进入候选。
    """
    templates = load_templates()
    include_ex = bool(getattr(campaign, 'clear_side_stages', True))
    if not _ensure_chapter_list_open(campaign, page_session, templates, difficulty):
        logger.warning(f'补漏扫描：打开 {difficulty.upper()} 章节列表超时。')
        return None
    _wait_list_settled(page_session)

    all_cards: Dict[int, dict] = {}
    locked_chapters: Set[int] = set()

    def _scan_current_page() -> Optional[dict]:
        page = scan_chapter_list_page(
            page_session.win.client(),
            campaign.chapter_ocr,
            templates,
            expected_difficulty=difficulty,
        )
        if page is None:
            return None
        for ch, card in (page.get('cards') or {}).items():
            if use_cache and ch < start_chapter:
                continue
            prev = all_cards.get(ch)
            if prev is None:
                all_cards[ch] = card
                continue
            merged = dict(card)
            if prev.get('is_complete'):
                merged['is_complete'] = True
            for done_key, total_key in (
                ('stage_done', 'stage_total'),
                ('ex_done', 'ex_total'),
                ('sub_done', 'sub_total'),
            ):
                cur_done = merged.get(done_key)
                prev_done = prev.get(done_key)
                # 单次弹窗扫描内进度单调不减，跨页取较大值可防边缘截字（如 40/40 误读成 4/40）覆盖前帧真值
                if prev_done is not None and (cur_done is None or prev_done > cur_done):
                    merged[done_key] = prev_done
                    merged[total_key] = prev.get(total_key)
            all_cards[ch] = merged
        locked_chapters.update(page.get('locked_chapters') or ())
        return page

    use_cache = start_chapter is not None and bool(cards_cache)
    if use_cache:
        all_cards.update({ch: dict(card) for ch, card in cards_cache.items() if ch >= start_chapter})
        page = _scan_current_page()
    else:
        page = _scan_current_page()
        stalls = 0
        previous_visible = tuple(sorted((page or {}).get('cards') or {}))
        for _ in range(LIST_MAX_SCROLL_STEPS_PER_DIR):
            page_session.check()
            if all_cards and min(all_cards) <= 1:
                break
            _scroll_list(page_session, 'toward_lower')
            page = _scan_current_page()
            visible = tuple(sorted((page or {}).get('cards') or {}))
            if not visible or visible == previous_visible:
                stalls += 1
                if stalls >= LIST_STALL_LIMIT:
                    break
            else:
                stalls = 0
                previous_visible = visible
        if cards_cache is not None:
            cards_cache.clear()
            cards_cache.update(all_cards)
        if start_chapter is not None:
            all_cards = {ch: card for ch, card in all_cards.items() if ch >= start_chapter}

    def _is_card_complete(info: dict, ex_total: int) -> bool:
        done, total = info.get('stage_done'), info.get('stage_total')
        ex_done, ex_prog_total = info.get('ex_done'), info.get('ex_total')
        main_complete = done is not None and total is not None and total >= 0 and done >= total
        ex_complete = (
            not include_ex
            or ex_total <= 0
            or (ex_done is not None and ex_prog_total is not None and ex_prog_total > 0 and ex_done >= ex_prog_total)
        )
        return bool(info.get('is_complete')) or (main_complete and ex_complete)

    candidates = []
    chapter_ex_totals: Dict[int, int] = {}
    for chapter in sorted(all_cards):
        info = all_cards[chapter]
        ex_total, normal_total = _cleanup_chapter_counts(chapter, difficulty)
        chapter_ex_totals[chapter] = ex_total
        done, total = info.get('stage_done'), info.get('stage_total')
        ex_done, ex_prog_total = info.get('ex_done'), info.get('ex_total')
        sub_done, sub_prog_total = info.get('sub_done'), info.get('sub_total')
        complete = _is_card_complete(info, ex_total)

        if info.get('is_complete'):
            progress = 'COMPLETE'
        else:
            parts = [f'主线 {done}/{total}' if done is not None and total is not None else '主线 未识别']
            if ex_total > 0:
                parts.append(
                    f'EX {ex_done}/{ex_prog_total}'
                    if ex_done is not None and ex_prog_total is not None
                    else 'EX 未识别'
                )
            if sub_prog_total is not None and sub_prog_total > 0:
                parts.append(f'支线 {sub_done}/{sub_prog_total}' if sub_done is not None else '支线 未识别')
            progress = '，'.join(parts)
        if complete:
            status = 'COMPLETE'
        elif chapter in visited_chapters:
            status = '本轮已处理'
        else:
            status = '待补漏'
            if normal_total or (include_ex and ex_total):
                candidates.append(chapter)
        logger.info(
            f'补漏扫描：{difficulty.upper()} 第 {chapter:02d} 章 {status}，'
            f'EX {ex_total}，小怪 {normal_total}，关卡进度 {progress}。'
        )
    for chapter in sorted(locked_chapters):
        if chapter not in all_cards:
            logger.info(f'补漏扫描：{difficulty.upper()} 第 {chapter:02d} 章 LOCKED。')

    if not candidates:
        logger.info('补漏扫描：全部已解锁章节均 COMPLETE 或已在本轮处理。')
        _close_chapter_list(page_session, templates)
        return None

    stride = LIST_WHEEL_LIMIT * LIST_WHEEL_PIXELS
    while candidates:
        target = candidates[0]
        logger.info(f'补漏扫描：从低章节开始处理，目标为 {difficulty.upper()} 第 {target:02d} 章。')
        recheck_complete = False
        for step in range(LIST_MAX_SCROLL_STEPS_PER_DIR * 2):
            page_session.check()
            if step > 0 or page is None:
                page = _scan_current_page()
            cards = (page or {}).get('cards') or {}
            if target in cards:
                # 选择函数会在点击前自行居中；补漏必须先完成这一步再复核，避免沿用过期的低进度读数。
                _, cy = cards[target]['center']
                if cy < LIST_CARD_SAFE_Y_MIN or cy > LIST_CARD_SAFE_Y_MAX:
                    remaining = float(cy) - LIST_TARGET_Y
                    delta = (1.0 if remaining >= 0 else -1.0) * min(
                        LIST_WHEEL_LIMIT * LIST_WHEEL_PIXELS,
                        max(60.0, abs(remaining) / LIST_STEP_GUARD),
                    )
                    _scroll_list_by_delta(page_session, delta)
                    continue
                if _is_card_complete(all_cards.get(target, cards[target]), chapter_ex_totals.get(target, 0)):
                    logger.info(
                        f'补漏扫描：定位复核确认 {difficulty.upper()} 第 {target:02d} 章进度已满，跳过并切换下一候选。'
                    )
                    candidates.pop(0)
                    recheck_complete = True
                    break
                chosen = _select_chapter_on_current_page(
                    campaign,
                    page_session,
                    templates,
                    cards[target],
                    difficulty,
                )
                if chosen is not None:
                    if progress_out is not None:
                        progress_out.clear()
                        progress_out.update(all_cards.get(target, cards[target]))
                    return chosen
                break
            offset = _list_offset(cards)
            if offset is None:
                break
            remaining = _list_entry_y(target) - offset - LIST_TARGET_Y
            if abs(remaining) < 20.0:
                break
            # 距目标超过 1.5 页时按标定步幅连续滚轮直达目标附近（跳过中间页 OCR），再闭环微调
            if abs(remaining) > stride * 1.5:
                fast_steps = max(1, min(LIST_MAX_SCROLL_STEPS_PER_DIR, int((abs(remaining) - stride) // stride)))
                direction = -1 if remaining > 0 else 1
                for _ in range(fast_steps):
                    page_session.check()
                    page_session.scroll_client((LIST_SCROLL_X, LIST_TARGET_Y), LIST_WHEEL_LIMIT, direction)
                _wait_list_settled(page_session)
                continue
            delta = (1.0 if remaining >= 0 else -1.0) * min(
                stride,
                max(50.0, abs(remaining) / LIST_STEP_GUARD),
            )
            _scroll_list_by_delta(page_session, delta)
        if recheck_complete:
            continue
        logger.warning(f'补漏扫描：未能将第 {target:02d} 章滚动到可点击位置。')
        _close_chapter_list(page_session, templates)
        return None

    logger.info('补漏扫描：全部候选章节经复核均已 COMPLETE，结束本轮扫描。')
    _close_chapter_list(page_session, templates)
    return None
