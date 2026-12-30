"""主线收集品进度小字 OCR：覆盖章节列表卡片进度条与野外紧凑小地图右下角计数。

两个位置的排版共享「橙色倒三角图标 + 白色 `已收集/总数`」视觉锚点：
- 野外紧凑小地图右下角：`(130, 250, 225, 285)`（1776×999 客户区）；
- 章节列表卡片下方黑条：卡片中心下方 `y + 16 .. y + 44`，横坐标对齐左右两列卡片中心（`734` / `1041`）。
识别优先调用 PaddleOCR 内部 `text_rec_model` 直接识别紧致前景文字框，避免 det 检测框过紧截断
窄字符（如 `14` 截成 `4`），并结合章节数据包真值总数 `expected_total` 交叉校验，防止误判满额。
"""

import re
from functools import lru_cache
from pathlib import Path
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
# 章节卡片下方红色菱形 EX 关卡进度图标 HSV 阈值（色相跨 0/180 边界）
RED_ICON_LOW_1 = (0, 110, 120)
RED_ICON_HIGH_1 = (12, 255, 255)
RED_ICON_LOW_2 = (165, 110, 120)
RED_ICON_HIGH_2 = (179, 255, 255)
MIN_RED_PIXELS = 10
# 章节卡片下方黄色支线关卡进度图标 HSV 阈值
YELLOW_ICON_LOW = (14, 110, 120)
YELLOW_ICON_HIGH = (32, 255, 255)
MIN_YELLOW_PIXELS = 10
COMPLETE_BAR_MIN_BLUE_RATIO = 0.25

# 深底困难蓝菱形主线数字为窄体断笔字体，通用 OCR 常把 27/27 读成 2/27；
# 使用固定槽位字形精灵图做模板匹配：第 0 行为 11 个通用字模，第 1~12 行为 (串长 3/4/5, 槽位 k) 的位置专属模板
MAIN_STAGE_GLYPH_SPRITE = Path(__file__).resolve().parent.parent / 'assets' / 'chapter_progress_digits.png'
GLYPH_CHARS = '0123456789/'
GLYPH_TILE_H = 15
GLYPH_TILE_W = 6
GLYPH_POS_COMBOS = tuple((length, k) for length in (3, 4, 5) for k in range(length))
GLYPH_BEAM_WIDTH = 80
GLYPH_SLOT_PENALTY = 0.6


def _get_recognizer(reader):
    """获取单行文本识别调用器，兼容本地 NIKKEOcr、共享进程 SharedOcrClient 与侧车 RemoteOcr。

    GUI 多进程模式下 `reader.paddleocr` 是代理对象，不暴露 `paddlex_pipeline` 属性，
    但统一提供 `recognize(images)` 接口；优先调用该接口避免退化回整图 det+rec 截坏窄数字。
    """
    paddleocr = getattr(reader, 'paddleocr', None)
    recognize = getattr(paddleocr, 'recognize', None)
    if callable(recognize):
        return lambda img: list(recognize([img]) or ())
    pipe = getattr(paddleocr, 'paddlex_pipeline', None)
    rec_model = getattr(pipe, 'text_rec_model', None)
    if rec_model is not None and callable(getattr(rec_model, 'predict', None)):
        return lambda img: list(rec_model.predict(img) or ())
    return None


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


def _recognize_pair_detail(
    crop_bgr: np.ndarray,
    reader,
    expected_total: Optional[int] = None,
) -> Tuple[Optional[Tuple[int, int]], bool]:
    """对裁出的数字小图执行多尺度单行识别，返回 `((done, total) | None, is_strict)`。

    `is_strict=True` 表示文本显式包含斜杠分隔且分母校验通过，调用方可据此在多候选预处理图间
    优先采信严格匹配，避免宽松 fallback 提前短路后续清晰候选。
    """
    recognizer = _get_recognizer(reader)
    fallback: Optional[Tuple[int, int]] = None

    # NIKKE 卡片小字为窄体字体，等比放大下 `7` 的顶横容易压缩误读为 `1`（如 `7/7` -> `117`）；
    # 优先使用 1.5x 横向拉伸展开字形，再回退等比缩放兼顾宽数字（如 `44/44`）。
    for fx, fy in ((4.5, 3.0), (3.0, 3.0), (3.75, 2.5), (2.5, 2.5), (2.0, 2.0)):
        up = cv2.resize(crop_bgr, None, fx=fx, fy=fy, interpolation=cv2.INTER_CUBIC)
        if recognizer is not None:
            res = recognizer(up)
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
                    return (done, total), True
        parsed = _parse_slash_pair(txt, expected_total=expected_total)
        if parsed is not None and fallback is None:
            fallback = parsed
    return fallback, False


def _recognize_pair(crop_bgr: np.ndarray, reader, expected_total: Optional[int] = None) -> Optional[Tuple[int, int]]:
    """对裁出的数字小图执行多尺度识别（优先直调单行 rec 模型），返回校验通过的 `(done, total)`。"""
    pair, _ = _recognize_pair_detail(crop_bgr, reader, expected_total=expected_total)
    return pair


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


def _card_has_complete_banner(client_bgr: np.ndarray, card_center: Sequence[float]) -> bool:
    """检测章节卡片下方是否呈现全清蓝色 COMPLETE 横条。

    全清卡片在标题下方 `(cy+22..cy+42, col_x±60)` 区域为高占比蓝色横条（实测蓝像素占比
    0.51~0.59），未全清卡片该带为白/灰底收集品进度行（蓝像素占比 0.00）。直接按蓝色占比
    判定可规避整页 OCR 偶发漏检或拼错 COMPLETE 的问题。
    """
    if client_bgr is None or client_bgr.shape != CLIENT_SHAPE:
        return False
    cx, cy = float(card_center[0]), float(card_center[1])
    col_x = 734 if cx < 888.0 else 1041
    y1 = max(CHAPTER_CARD_ROI[1], int(round(cy + 22)))
    y2 = min(CHAPTER_CARD_ROI[3], int(round(cy + 42)))
    x1 = max(CHAPTER_CARD_ROI[0], col_x - 60)
    x2 = min(CHAPTER_CARD_ROI[2], col_x + 60)
    if y2 - y1 < 10 or x2 - x1 < 60:
        return False
    hsv = cv2.cvtColor(client_bgr[y1:y2, x1:x2], cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, BLUE_ICON_LOW, BLUE_ICON_HIGH)
    return float(np.mean(mask > 0)) >= COMPLETE_BAR_MIN_BLUE_RATIO


@lru_cache(maxsize=1)
def _load_main_stage_glyph_templates() -> Tuple[Dict[str, np.ndarray], Dict[Tuple[int, int, str], np.ndarray]]:
    """加载主线进度字形精灵图，返回全局字模与按 `(串长, 槽位, 字符)` 索引的位置专属模板。

    精灵图为灰度图：第 0 行存放 11 个通用字符模板，第 1~len(GLYPH_POS_COMBOS) 行依次存放各槽位模板
    （样本不足的槽位在打包时已写入通用模板作为回退）。文件缺失抛 FileNotFoundError，尺寸不符抛 ValueError。
    """
    image = cv2.imread(str(MAIN_STAGE_GLYPH_SPRITE), cv2.IMREAD_GRAYSCALE)
    if image is None:
        raise FileNotFoundError(f'主线进度字形模板不存在: {MAIN_STAGE_GLYPH_SPRITE}')
    expected_rows = (1 + len(GLYPH_POS_COMBOS)) * GLYPH_TILE_H
    expected_cols = len(GLYPH_CHARS) * GLYPH_TILE_W
    if image.shape != (expected_rows, expected_cols):
        raise ValueError(f'主线进度字形模板尺寸异常: {image.shape}，期望 {(expected_rows, expected_cols)}')
    sprite = image.astype(np.float32)
    global_tpl = {}
    for i, c in enumerate(GLYPH_CHARS):
        x1 = i * GLYPH_TILE_W
        global_tpl[c] = sprite[0:GLYPH_TILE_H, x1:x1 + GLYPH_TILE_W].copy()
    pos_tpl = {}
    for row_idx, (length, k) in enumerate(GLYPH_POS_COMBOS, start=1):
        y1 = row_idx * GLYPH_TILE_H
        for i, c in enumerate(GLYPH_CHARS):
            x1 = i * GLYPH_TILE_W
            pos_tpl[(length, k, c)] = sprite[y1:y1 + GLYPH_TILE_H, x1:x1 + GLYPH_TILE_W].copy()
    return global_tpl, pos_tpl


def _decode_main_stage_glyphs(gray: np.ndarray, expected_total: int) -> Optional[Tuple[int, int]]:
    """用固定字体字形模板匹配解码深底主线进度 `(done, total)`。

    输入 `gray` 为已定位的数字带灰度图，需为深底浅字（明度信号取 `gray - p20` 并截断负值）。
    分别按分子 1 位或 2 位数字构建候选串结构，分母强制等于 `expected_total`、斜杠位置固定，
    用单调光束搜索（相邻字符起点横移 3~9px、纵移 ±1px）最大化各槽位归一化相关系数之和，
    并按 `GLYPH_SLOT_PENALTY` 惩罚少解字符的短串。仅返回满足 `1 <= done <= expected_total` 的候选；
    输入尺寸不足或无合法候选时返回 None。
    """
    expected_total = int(expected_total)
    if gray is None or gray.ndim != 2 or gray.shape[0] < GLYPH_TILE_H or expected_total <= 0:
        return None
    fg = np.maximum(0.0, gray - float(np.percentile(gray, 20)))
    global_tpl, pos_tpl = _load_main_stage_glyph_templates()
    slot_maps_cache = {}

    def _slot_maps(length: int, slot: int) -> Dict[str, np.ndarray]:
        key = (length, slot)
        if key not in slot_maps_cache:
            slot_maps_cache[key] = {
                c: cv2.matchTemplate(fg, pos_tpl.get((length, slot, c), global_tpl[c]), cv2.TM_CCOEFF_NORMED)
                for c in GLYPH_CHARS
            }
        return slot_maps_cache[key]

    scored_candidates: List[Tuple[float, str]] = []
    exp_text = str(expected_total)
    digit_chars = '0123456789'
    for n_done_digits in (1, 2):
        length = n_done_digits + 1 + len(exp_text)
        beam = [(0.0, -1, -1, '')]
        for slot in range(length):
            best_by_seq = {}
            maps = _slot_maps(length, slot)
            for score_sum, prev_x, prev_y, seq in beam:
                xs = range(0, 6) if prev_x < 0 else range(prev_x + 3, min(prev_x + 9, 42) + 1)
                for nx in xs:
                    if slot == n_done_digits:
                        cands = ('/',) if '/' in maps else ()
                    elif slot > n_done_digits:
                        want = exp_text[slot - n_done_digits - 1]
                        cands = (want,) if want in maps else ()
                    else:
                        cands = [c for c in digit_chars if c in maps]
                    for c in cands:
                        m = maps[c]
                        if nx < 0 or nx >= m.shape[1]:
                            continue
                        y_range = (
                            range(min(4, m.shape[0]))
                            if prev_y < 0
                            else range(max(0, prev_y - 1), min(m.shape[0] - 1, prev_y + 1) + 1)
                        )
                        for ny in y_range:
                            total_score = score_sum + float(m[ny, nx])
                            next_seq = seq + c
                            prev_best = best_by_seq.get(next_seq)
                            if prev_best is None or total_score > prev_best[0]:
                                best_by_seq[next_seq] = (total_score, nx, ny, next_seq)
            beam = sorted(best_by_seq.values(), key=lambda item: -item[0])[:GLYPH_BEAM_WIDTH]
            if not beam:
                break
        for score_sum, _, _, seq in beam:
            parts = seq.split('/')
            if len(parts) != 2 or not parts[0].isdigit():
                continue
            done_val = int(parts[0])
            if 1 <= done_val <= expected_total:
                scored_candidates.append((score_sum - GLYPH_SLOT_PENALTY * len(seq), seq))
    if not scored_candidates:
        return None
    scored_candidates.sort(reverse=True)
    done_str, total_str = scored_candidates[0][1].split('/')
    return int(done_str), int(total_str)


def read_card_main_stage_progress(
    client_bgr: np.ndarray,
    card_center: Sequence[float],
    reader,
    expected_total: Optional[int] = None,
    *,
    use_glyph_templates: bool = False,
) -> Optional[Tuple[int, int]]:
    """在章节列表弹窗中读取指定章节卡片下方蓝菱形主线关卡进度 `(done, total)`。

    困难卡片数字为窄体断笔字体，通用 OCR 易漏分子位；由 `scan_chapter_list_page` 仅在困难难度传入
    `use_glyph_templates=True` 且 `expected_total` 已知时改用字形模板匹配，普通难度与未指定调用方沿用原多尺度 OCR。
    """
    return _read_card_row_icon_progress(
        client_bgr,
        card_center,
        reader,
        x_offset=(-62, 14),
        max_width=48,
        mask_fn=lambda hsv: cv2.inRange(hsv, BLUE_ICON_LOW, BLUE_ICON_HIGH),
        min_pixels=MIN_BLUE_PIXELS,
        expected_total=expected_total,
        use_glyph_templates=use_glyph_templates,
    )


def _read_card_row_icon_progress(
    client_bgr: np.ndarray,
    card_center: Sequence[float],
    reader,
    *,
    x_offset: Tuple[int, int],
    max_width: int,
    mask_fn,
    min_pixels: int,
    expected_total: Optional[int] = None,
    use_glyph_templates: bool = False,
) -> Optional[Tuple[int, int]]:
    """按颜色掩码在章节卡片第二行定位图标并识别其右侧 `done/total` 进度。

    在图标右缘额外跳过 2px 避免边缘抗锯齿像素粘连到首位数字（如 `7/7` 被误读成 `117`），
    优先对带背景留白的小图识别，失败时回退原图与对比度拉伸图（兼容困难模式暗底浅字）。
    `use_glyph_templates=True`（仅困难难度传入）且 `expected_total` 已知时，
    直接改用字形模板识别，返回其模板匹配结果（含 None，不回退到会误判的通用 OCR）。
    """
    if client_bgr is None or client_bgr.shape != CLIENT_SHAPE or reader is None:
        return None
    cx, cy = float(card_center[0]), float(card_center[1])
    col_x = 734 if cx < 888.0 else 1041
    y1 = max(CHAPTER_CARD_ROI[1], int(round(cy + 43)))
    y2 = min(CHAPTER_CARD_ROI[3], int(round(cy + 67)))
    x1 = max(CHAPTER_CARD_ROI[0], col_x + x_offset[0])
    x2 = min(CHAPTER_CARD_ROI[2], col_x + x_offset[1])
    if y2 - y1 < 12 or x2 - x1 < 30:
        return None
    roi = client_bgr[y1:y2, x1:x2]
    hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
    mask = mask_fn(hsv)
    oy, ox = np.where(mask > 0)
    if len(ox) < min_pixels:
        return None
    rx1 = int(ox.max()) + 2
    ry1 = max(0, int(oy.min()) - 2)
    ry2 = min(roi.shape[0], int(oy.max()) + 3)
    rx2 = min(roi.shape[1], rx1 + max_width)
    if rx2 - rx1 < 8 or ry2 - ry1 < 6:
        return None
    sub = roi[ry1:ry2, rx1:rx2]
    gray = cv2.cvtColor(sub, cv2.COLOR_BGR2GRAY)
    if use_glyph_templates and expected_total is not None:
        return _decode_main_stage_glyphs(gray.astype(np.float32), int(expected_total))
    lo, hi = float(np.percentile(gray, 5)), float(np.percentile(gray, 95))
    if hi - lo >= 20.0:
        norm = np.clip((gray.astype(np.float32) - lo) * (255.0 / (hi - lo)), 0, 255).astype(np.uint8)
        sub_enh = cv2.cvtColor(norm, cv2.COLOR_GRAY2BGR)
    else:
        sub_enh = sub
    bg = tuple(int(v) for v in np.median(sub.reshape(-1, 3), axis=0))
    sub_pad = cv2.copyMakeBorder(sub, 3, 3, 3, 3, cv2.BORDER_CONSTANT, value=bg)
    fallback: Optional[Tuple[int, int]] = None
    for candidate in (sub_pad, sub, sub_enh):
        pair, is_strict = _recognize_pair_detail(candidate, reader, expected_total=expected_total)
        if pair is None:
            continue
        if is_strict:
            return pair
        if fallback is None:
            fallback = pair
    return fallback


def read_card_ex_stage_progress(
    client_bgr: np.ndarray,
    card_center: Sequence[float],
    reader,
    expected_total: Optional[int] = None,
) -> Optional[Tuple[int, int]]:
    """在章节列表弹窗中读取指定章节卡片下方红菱形 EX 关卡进度 `(done, total)`。"""
    return _read_card_row_icon_progress(
        client_bgr,
        card_center,
        reader,
        x_offset=(-25, 70),
        max_width=26,
        mask_fn=lambda hsv: cv2.bitwise_or(
            cv2.inRange(hsv, RED_ICON_LOW_1, RED_ICON_HIGH_1),
            cv2.inRange(hsv, RED_ICON_LOW_2, RED_ICON_HIGH_2),
        ),
        min_pixels=MIN_RED_PIXELS,
        expected_total=expected_total,
    )


def read_card_sub_stage_progress(
    client_bgr: np.ndarray,
    card_center: Sequence[float],
    reader,
    expected_total: Optional[int] = None,
) -> Optional[Tuple[int, int]]:
    """在章节列表弹窗中读取指定章节卡片下方黄色支线关卡进度 `(done, total)`。"""
    max_width = 26 if expected_total is not None and expected_total < 10 else 32
    return _read_card_row_icon_progress(
        client_bgr,
        card_center,
        reader,
        x_offset=(15, 85),
        max_width=max_width,
        mask_fn=lambda hsv: cv2.inRange(hsv, YELLOW_ICON_LOW, YELLOW_ICON_HIGH),
        min_pixels=MIN_YELLOW_PIXELS,
        expected_total=expected_total,
    )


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
    - `cards`：`Dict[int, dict]`，每项含 `chapter`、`center`、`is_current`、`is_complete`、`collected`、`total`、
      `expected_total`；卡片显示蓝色 `COMPLETE` 横条且数据包提供有效总数时，收集品与关卡进度直接记为满额；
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
        # 顺序解锁下，低章锁标记与更高已解锁卡同时出现只可能是 OCR 或模板误判。
        locked_chapters = {ch for ch in locked_chapters if ch > max_unlocked}

    # 3. 逐张读取已解锁卡片的「正在执行作战」/主线徽章、收集品进度与蓝菱形主线进度
    cards_out: Dict[int, dict] = {}
    for ch in sorted(unlocked_cards):
        cx, cy = unlocked_cards[ch]
        is_current = any(
            text == '正在执行作战' and abs(cx - px) < 65 and 15 < cy - py < 45
            for text, (px, py) in lines
        )
        is_complete = _card_has_complete_banner(client_bgr, (cx, cy)) or any(
            'COMPLETE' in ''.join(text.split()).upper() and abs(cx - px) < 65 and 15 < py - cy < 55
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
        expected_ex_total: Optional[int] = None
        expected_sub_total: Optional[int] = None
        try:
            world = load_chapter_world(ch, difficulty)
            expected_total = len(world.items)
            main_cnt = sum(1 for st in world.stages if st.stage_type_name == 'main')
            ex_cnt = sum(1 for st in world.stages if st.is_ex)
            sub_cnt = sum(1 for st in world.stages if st.stage_type_name == 'sub' and not st.is_ex)
            if main_cnt > 0:
                expected_main_total = main_cnt
            if ex_cnt > 0:
                expected_ex_total = ex_cnt
            if sub_cnt > 0:
                expected_sub_total = sub_cnt
        except (FileNotFoundError, KeyError, ValueError):
            expected_total = None

        if is_complete:
            # 游戏对全清章节以蓝色 COMPLETE 横条替代收集品与关卡数字进度，直接视为满额
            pair = (expected_total, expected_total) if expected_total is not None else None
            stage_pair = (expected_main_total, expected_main_total) if expected_main_total is not None else None
            ex_pair = (expected_ex_total, expected_ex_total) if expected_ex_total is not None else None
            sub_pair = (expected_sub_total, expected_sub_total) if expected_sub_total is not None else None
        else:
            pair = read_card_relic_progress(client_bgr, (cx, cy), reader, expected_total=expected_total)
            stage_pair = read_card_main_stage_progress(
                client_bgr,
                (cx, cy),
                reader,
                expected_total=expected_main_total,
                use_glyph_templates=(difficulty == 'hard'),
            )
            ex_pair = (
                read_card_ex_stage_progress(client_bgr, (cx, cy), reader, expected_total=expected_ex_total)
                if expected_ex_total is not None
                else None
            )
            sub_pair = (
                read_card_sub_stage_progress(client_bgr, (cx, cy), reader, expected_total=expected_sub_total)
                if expected_sub_total is not None
                else None
            )
        cards_out[ch] = {
            'chapter': ch,
            'center': [round(cx, 1), round(cy, 1)],
            'is_current': is_current,
            'is_complete': is_complete,
            'has_main_quest': has_main_quest,
            'has_new_chapter': has_new_chapter,
            'collected': pair[0] if pair is not None else None,
            'total': pair[1] if pair is not None else expected_total,
            'expected_total': expected_total,
            'stage_done': stage_pair[0] if stage_pair is not None else None,
            'stage_total': stage_pair[1] if stage_pair is not None else expected_main_total,
            'ex_done': ex_pair[0] if ex_pair is not None else None,
            'ex_total': ex_pair[1] if ex_pair is not None else expected_ex_total,
            'sub_done': sub_pair[0] if sub_pair is not None else None,
            'sub_total': sub_pair[1] if sub_pair is not None else expected_sub_total,
        }

    return {
        'difficulty': difficulty,
        'cards': cards_out,
        'locked_chapters': sorted(locked_chapters),
    }
