"""主线收集品进度小字 OCR：覆盖章节列表卡片进度条与野外紧凑小地图右下角计数。

两个位置的排版共享「橙色倒三角图标 + 白色 `已收集/总数`」视觉锚点：
- 野外紧凑小地图右下角：`(130, 250, 225, 285)`（1776×999 客户区）；
- 章节列表卡片下方黑条：卡片中心下方 `y + 16 .. y + 44`，横坐标对齐左右两列卡片中心（`734` / `1041`）。
识别优先调用 PaddleOCR 内部 `text_rec_model` 直接识别紧致前景文字框，避免 det 检测框过紧截断
窄字符（如 `14` 截成 `4`），并结合章节数据包真值总数 `expected_total` 交叉校验，防止误判满额。
"""

import re
from typing import Dict, List, Optional, Sequence, Tuple

import cv2
import numpy as np

from module.campaign.noncombat import (
    CHAPTER_CARD_ROI,
    CHAPTER_NUM_COLUMNS,
    CHAPTER_NUM_COL_TOL,
    TEMPLATES,
    _unlocked_chapter_by_number,
    chapter_list_difficulty,
    chapter_list_text,
    chapter_name_patterns,
)
from module.campaign.vision.frame import CLIENT_SHAPE, minimap_state
from module.campaign.world.catalog import load_chapter_world

# 野外紧凑小地图右下角收集品计数裁框 (x1, y1, x2, y2)
MINIMAP_RELIC_ROI = (130, 250, 225, 285)
# 野外右上角普通主线任务追踪条裁框（如「通关 [50-30]」，仅反映普通难度进度）
TOP_RIGHT_QUEST_ROI = (1515, 75, 1740, 125)
# 橙色倒三角图标 HSV 阈值（兼容亮野外与半透明暗遮罩下的章节列表）
ORANGE_ICON_LOW = (6, 105, 85)
ORANGE_ICON_HIGH = (28, 255, 255)
MIN_ORANGE_PIXELS = 12
# 章节卡片下方蓝色菱形主线关卡进度图标 HSV 阈值
BLUE_ICON_LOW = (92, 110, 130)
BLUE_ICON_HIGH = (122, 255, 255)
MIN_BLUE_PIXELS = 10


def _get_rec_model(reader):
    """获取 Ocr 实例底层的 PaddleX 单行文字识别模型；不可用时返回 None 回退通用 ocr。"""
    paddleocr = getattr(reader, 'paddleocr', None)
    pipe = getattr(paddleocr, 'paddlex_pipeline', None)
    return getattr(pipe, 'text_rec_model', None)


def _crop_after_orange_icon(strip_bgr: np.ndarray, max_width: int = 58) -> Optional[np.ndarray]:
    """在条带图像中定位橙色倒三角图标，并裁出其右侧 `done/total` 紧致亮字区域。"""
    if strip_bgr is None or strip_bgr.size == 0:
        return None
    hsv = cv2.cvtColor(strip_bgr, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, ORANGE_ICON_LOW, ORANGE_ICON_HIGH)
    oy, ox = np.where(mask > 0)
    if len(ox) < MIN_ORANGE_PIXELS:
        return None
    rx1 = int(ox.max()) + 1
    ry1 = max(0, int(oy.min()) - 2)
    ry2 = min(strip_bgr.shape[0], int(oy.max()) + 3)
    rx2 = min(strip_bgr.shape[1], rx1 + max_width)
    if rx2 - rx1 < 8 or ry2 - ry1 < 6:
        return None
    sub = strip_bgr[ry1:ry2, rx1:rx2]
    gray = cv2.cvtColor(sub, cv2.COLOR_BGR2GRAY)
    bright_thresh = max(125, int(np.percentile(gray, 80)))
    bright = gray >= bright_thresh
    cols = np.where(bright.any(axis=0))[0]
    rows = np.where(bright.any(axis=1))[0]
    if len(cols) == 0 or len(rows) == 0:
        return sub
    c0 = max(0, int(cols.min()) - 2)
    c1 = min(sub.shape[1], int(cols.max()) + 3)
    r0 = max(0, int(rows.min()) - 2)
    r1 = min(sub.shape[0], int(rows.max()) + 3)
    if c1 - c0 < 6 or r1 - r0 < 5:
        return sub
    return sub[r0:r1, c0:c1]


def _parse_slash_pair(text: str, expected_total: Optional[int] = None) -> Optional[Tuple[int, int]]:
    """从单行 OCR 文本解析 `(collected, total)`，并在给定真值总数时校验分母防误判。"""
    cleaned = ''.join(text.split())
    if not cleaned:
        return None
    # 常见字形混淆归一：全角/竖线斜杠、字母 O/o 误读 0
    norm = cleaned.replace('O', '0').replace('o', '0').replace('|', '/').replace('\\', '/')
    m = re.search(r'(\d{1,2})\s*/\s*(\d{1,2})', norm)
    if m:
        done, total = int(m.group(1)), int(m.group(2))
        if total > 0 and 0 <= done <= total:
            if expected_total is None or total == expected_total:
                return done, total
        # 若真值已知且右侧分母被局部干扰误读（如 `0/14` -> `0/4` 或 `0/1`），仅在分子可靠时保底
        if expected_total is not None and expected_total > 0 and 0 <= done <= expected_total:
            if total != expected_total and m.group(2) in str(expected_total):
                return done, expected_total
        return None

    # 无斜杠时：仅在已知权威总数且文本严格满足 `<done><slash-like><expected_total>` 时接受
    if expected_total is not None and expected_total > 0:
        exp_s = str(expected_total)
        m2 = re.search(r'(\d{1,2})\s*/\s*([0-9A-Za-z]{1,2})', norm)
        if m2 and 0 <= int(m2.group(1)) <= expected_total:
            done = int(m2.group(1))
            # 如 `0/A` 源自 `0/14` 粘连：右侧为单字母 A/H/4 且真值为 14 时仅接受小数字（防止把满额错当已满）
            if done < expected_total and expected_total >= 10:
                return done, expected_total
        m3 = re.fullmatch(rf'(\d{{1,2}})[1Il/]{re.escape(exp_s)}', norm)
        if m3:
            done = int(m3.group(1))
            if 0 <= done <= expected_total:
                return done, expected_total
    return None


def _recognize_pair(crop_bgr: np.ndarray, reader, expected_total: Optional[int] = None) -> Optional[Tuple[int, int]]:
    """对裁出的数字小图执行多尺度识别（优先直调 rec 模型），返回校验通过的 `(done, total)`。"""
    rec_model = _get_rec_model(reader)
    fallback: Optional[Tuple[int, int]] = None

    for scale in (3.0, 2.5, 2.0):
        up = cv2.resize(crop_bgr, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
        if rec_model is not None:
            res = list(rec_model.predict(up))
            txt = str(res[0].get('rec_text', '')) if res else ''
        else:
            bg = tuple(int(v) for v in np.median(crop_bgr.reshape(-1, 3), axis=0))
            padded = cv2.copyMakeBorder(up, 16, 16, 20, 20, cv2.BORDER_CONSTANT, value=bg)
            ocr_res = reader.ocr(padded, direct_ocr=True, threshold=0.2)
            txt = ''.join(d['text'] for d in ocr_res['details'])

        # 先尝试严格匹配（不走宽松纠偏）
        cleaned = ''.join(txt.split()).replace('O', '0').replace('o', '0')
        strict = re.search(r'(\d{1,2})\s*/\s*(\d{1,2})', cleaned)
        if strict:
            done, total = int(strict.group(1)), int(strict.group(2))
            if total > 0 and 0 <= done <= total:
                if expected_total is None or total == expected_total:
                    return done, total
        parsed = _parse_slash_pair(txt, expected_total=expected_total)
        if parsed is not None and fallback is None:
            fallback = parsed
    return fallback


def read_minimap_relic_progress(
    client_bgr: np.ndarray,
    reader,
    expected_total: Optional[int] = None,
) -> Optional[Tuple[int, int]]:
    """读取野外紧凑小地图右下角的收集品进度 `(collected, total)`；非紧凑态或失败返回 None。"""
    if client_bgr is None or client_bgr.shape != CLIENT_SHAPE:
        return None
    if minimap_state(client_bgr) != 'compact':
        return None
    x1, y1, x2, y2 = MINIMAP_RELIC_ROI
    crop = _crop_after_orange_icon(client_bgr[y1:y2, x1:x2], max_width=64)
    if crop is None:
        return None
    return _recognize_pair(crop, reader, expected_total=expected_total)


def read_top_right_quest_chapter(client_bgr: np.ndarray, reader) -> Optional[int]:
    """读取野外右上角主线任务条中的章节号（如「通关 [50-30]」返回 50）；仅普通难度可用。"""
    if client_bgr is None or client_bgr.shape != CLIENT_SHAPE or reader is None:
        return None
    if minimap_state(client_bgr) != 'compact':
        return None
    x1, y1, x2, y2 = TOP_RIGHT_QUEST_ROI
    crop_rgb = cv2.cvtColor(client_bgr[y1:y2, x1:x2], cv2.COLOR_BGR2RGB)
    raw = reader.ocr(crop_rgb, direct_ocr=True)
    text = raw.get('text', '') if isinstance(raw, dict) else str(raw or '')
    match = re.search(r'[\[\【\(]\s*(\d{1,2})\s*[-—–]\s*\d', text)
    if not match:
        return None
    ch = int(match.group(1))
    return ch if 1 <= ch <= 99 else None


def read_card_main_stage_progress(
    client_bgr: np.ndarray,
    card_center: Sequence[float],
    reader,
    expected_total: Optional[int] = None,
) -> Optional[Tuple[int, int]]:
    """在章节列表弹窗中读取指定章节卡片下方蓝菱形主线关卡进度 `(done, total)`。"""
    if client_bgr is None or client_bgr.shape != CLIENT_SHAPE or reader is None:
        return None
    cx, cy = float(card_center[0]), float(card_center[1])
    col_x = 734 if cx < 888.0 else 1041
    y1 = max(CHAPTER_CARD_ROI[1], int(round(cy + 43)))
    y2 = min(CHAPTER_CARD_ROI[3], int(round(cy + 67)))
    x1 = max(CHAPTER_CARD_ROI[0], col_x - 62)
    x2 = min(CHAPTER_CARD_ROI[2], col_x + 14)
    if y2 - y1 < 12 or x2 - x1 < 40:
        return None
    roi = client_bgr[y1:y2, x1:x2]
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, BLUE_ICON_LOW, BLUE_ICON_HIGH)
    oy, ox = np.where(mask > 0)
    if len(ox) < MIN_BLUE_PIXELS:
        return None
    rx1 = int(ox.max()) + 1
    ry1 = max(0, int(oy.min()) - 2)
    ry2 = min(roi.shape[0], int(oy.max()) + 3)
    rx2 = min(roi.shape[1], rx1 + 48)
    if rx2 - rx1 < 10 or ry2 - ry1 < 6:
        return None
    sub = roi[ry1:ry2, rx1:rx2]
    gray = cv2.cvtColor(sub, cv2.COLOR_BGR2GRAY)
    # 困难模式下方主线进度为深底浅灰字，普通模式为浅底深字；统一对比度拉伸供单行识别模型读取
    lo, hi = float(np.percentile(gray, 5)), float(np.percentile(gray, 95))
    if hi - lo >= 20.0:
        norm = np.clip((gray.astype(np.float32) - lo) * (255.0 / (hi - lo)), 0, 255).astype(np.uint8)
        sub_enh = cv2.cvtColor(norm, cv2.COLOR_GRAY2BGR)
    else:
        sub_enh = sub
    pair = _recognize_pair(sub, reader, expected_total=expected_total)
    if pair is not None:
        return pair
    return _recognize_pair(sub_enh, reader, expected_total=expected_total)


def read_card_relic_progress(
    client_bgr: np.ndarray,
    card_center: Sequence[float],
    reader,
    expected_total: Optional[int] = None,
) -> Optional[Tuple[int, int]]:
    """在章节列表弹窗中读取指定章节卡片下方的收集品进度 `(collected, total)`。"""
    if client_bgr is None or client_bgr.shape != CLIENT_SHAPE:
        return None
    cx, cy = float(card_center[0]), float(card_center[1])
    col_x = 734 if cx < 888.0 else 1041
    y1 = max(CHAPTER_CARD_ROI[1], int(round(cy + 16)))
    y2 = min(CHAPTER_CARD_ROI[3], int(round(cy + 44)))
    x1 = max(CHAPTER_CARD_ROI[0], col_x - 62)
    x2 = min(CHAPTER_CARD_ROI[2], col_x + 72)
    if y2 - y1 < 12 or x2 - x1 < 40:
        return None
    crop = _crop_after_orange_icon(client_bgr[y1:y2, x1:x2], max_width=56)
    if crop is None:
        return None
    return _recognize_pair(crop, reader, expected_total=expected_total)


def scan_chapter_list_page(
    client_bgr: np.ndarray,
    reader,
    templates: dict,
    expected_difficulty: Optional[str] = None,
) -> Optional[dict]:
    """扫描章节列表弹窗当前可见页的全部已解锁与上锁章节卡片及收集品进度。

    返回字典：
    - `difficulty`：当前选中的难度标签（`'normal'` | `'hard'`）；
    - `cards`：`Dict[int, dict]`，每项含 `chapter`、`center`、`is_current`、`collected`、`total`、`expected_total`；
    - `locked_chapters`：当前页识别到的上锁章节号升序列表（用于界定已解锁上界）。
    弹窗未就绪或非普通/困难模式时返回 None。
    """
    if client_bgr is None or client_bgr.shape != CLIENT_SHAPE:
        return None
    difficulty = chapter_list_difficulty(client_bgr, templates)
    if difficulty not in ('normal', 'hard'):
        return None
    if expected_difficulty is not None and difficulty != expected_difficulty:
        return None

    lines = list(chapter_list_text(client_bgr, reader, CHAPTER_CARD_ROI))
    patterns = chapter_name_patterns()
    lock_tpl = templates['chapter_locked']
    lock_thr = TEMPLATES['chapter_locked'][1]

    # 1. 识别所有可见且唯一命中的已解锁章节卡片
    unlocked_cards: Dict[int, List[float]] = {}
    for ch, pat in patterns.items():
        pts = [p for text, p in lines if pat.fullmatch(text)]
        if not pts:
            pts = _unlocked_chapter_by_number(client_bgr, lines, templates, ch)
        if len(pts) == 1:
            x, y = float(pts[0][0]), float(pts[0][1])
            # 过滤被顶部/底部裁切的半截卡片，确保下方进度条完整可见
            if CHAPTER_CARD_ROI[1] + 10 <= y <= CHAPTER_CARD_ROI[3] - 42:
                unlocked_cards[ch] = [x, y]

    # 2. 识别左右章号列中的上锁章节（用于在滚动时判断是否已触达未解锁区域）
    locked_chapters = set()
    for text, (x, y) in lines:
        if not text.isdecimal():
            continue
        ch_num = int(text)
        if ch_num < 1 or ch_num > 60 or ch_num in unlocked_cards:
            continue
        card_x = next((cx for nx, cx in CHAPTER_NUM_COLUMNS if abs(x - nx) <= CHAPTER_NUM_COL_TOL), None)
        if card_x is None:
            continue
        cy = round(y) + 4
        cx = round(card_x)
        if cy - 15 < CHAPTER_CARD_ROI[1] or cy + 15 > CHAPTER_CARD_ROI[3]:
            continue
        region = client_bgr[cy - 15:cy + 15, cx - 14:cx + 14]
        if region.shape[0] >= lock_tpl.shape[0] and region.shape[1] >= lock_tpl.shape[1]:
            if float(cv2.matchTemplate(region, lock_tpl, cv2.TM_CCOEFF_NORMED).max()) >= lock_thr:
                locked_chapters.add(ch_num)

    # 困难模式暗底上上锁章左侧灰字常被全页 OCR 漏检：沿最大已解锁章按固定行距 94px 向下直接核对锁图标
    if unlocked_cards:
        max_unlocked = max(unlocked_cards)
        _, base_y = unlocked_cards[max_unlocked]
        for step in range(1, 6):
            cand_ch = max_unlocked + step
            if cand_ch > 60 or cand_ch in unlocked_cards or cand_ch in locked_chapters:
                continue
            cand_x = 734 if (cand_ch % 2 == 0) else 1041
            cand_y = int(round(base_y + step * 94.0))
            if cand_y - 22 < CHAPTER_CARD_ROI[1] or cand_y + 22 > CHAPTER_CARD_ROI[3]:
                break
            region = client_bgr[cand_y - 22:cand_y + 22, cand_x - 24:cand_x + 24]
            if region.shape[0] >= lock_tpl.shape[0] and region.shape[1] >= lock_tpl.shape[1]:
                if float(cv2.matchTemplate(region, lock_tpl, cv2.TM_CCOEFF_NORMED).max()) >= lock_thr:
                    locked_chapters.add(cand_ch)

    # 3. 逐张读取已解锁卡片的「正在执行作战」/主线徽章、收集品进度与蓝菱形主线进度
    cards_out: Dict[int, dict] = {}
    for ch in sorted(unlocked_cards):
        cx, cy = unlocked_cards[ch]
        is_current = any(
            text == '正在执行作战' and abs(cx - px) < 65 and 15 < cy - py < 45
            for text, (px, py) in lines
        )
        has_main_quest = False
        has_new_chapter = False
        for text, (px, py) in lines:
            if abs(cx - px) >= 75 or not (20 < cy - py < 100):
                continue
            upper = ''.join(text.split()).upper()
            if 'MAINQUEST' in upper or 'AREAOFOPERATION' in upper:
                has_main_quest = True
            if 'NEWCHAPTER' in upper or 'DISCOVERYOF' in upper:
                has_new_chapter = True

        expected_total: Optional[int] = None
        expected_main_total: Optional[int] = None
        try:
            world = load_chapter_world(ch, difficulty)
            expected_total = len(world.items)
            main_cnt = sum(1 for st in world.stages if st.stage_type_name == 'main')
            if main_cnt > 0:
                expected_main_total = main_cnt
        except (FileNotFoundError, KeyError, ValueError):
            expected_total = None

        pair = read_card_relic_progress(client_bgr, (cx, cy), reader, expected_total=expected_total)
        stage_pair = read_card_main_stage_progress(
            client_bgr,
            (cx, cy),
            reader,
            expected_total=expected_main_total,
        )
        cards_out[ch] = {
            'chapter': ch,
            'center': [round(cx, 1), round(cy, 1)],
            'is_current': is_current,
            'has_main_quest': has_main_quest,
            'has_new_chapter': has_new_chapter,
            'collected': pair[0] if pair is not None else None,
            'total': pair[1] if pair is not None else expected_total,
            'expected_total': expected_total,
            'stage_done': stage_pair[0] if stage_pair is not None else None,
            'stage_total': stage_pair[1] if stage_pair is not None else expected_main_total,
        }

    return {
        'difficulty': difficulty,
        'cards': cards_out,
        'locked_chapters': sorted(locked_chapters),
    }
