"""主线地图右下角的章节号识别，输入为 1776×999 的 BGR 客户区截图。"""

import re

import cv2

CLIENT_SIZE = (1776, 999)
CHAPTER_AREA = (1608, 917, 1663, 953)
DIFFICULTY_AREA = (1613, 898, 1670, 912)


def chapter_identity(image, reader, *, include_story=True):
    """读取固定角标中的章节与难度；章节置信度至少 0.95，难度至少 0.7。

    难度左侧的装饰图标可能被 OCR 合并为一个非英数前缀，仅允许忽略该单字符及分隔空白。
    默认接受 NORMAL、HARD 与 STORY；收集品等不支持剧情难度的调用方可显式传入
    `include_story=False` 过滤 STORY。任一字段不可靠时返回 None，不能把未知身份当成已确认的章节。
    """
    if image is None or image.shape != (CLIENT_SIZE[1], CLIENT_SIZE[0], 3):
        raise ValueError('章节识别需要 1776×999 的三通道客户区截图。')
    values = []
    for area, scale, threshold in ((CHAPTER_AREA, 3, .95), (DIFFICULTY_AREA, 4, .7)):
        x1, y1, x2, y2 = area
        crop = cv2.resize(image[y1:y2, x1:x2], None, fx=scale, fy=scale)
        values.append(reader.ocr(crop, direct_ocr=True, threshold=threshold)['text'].strip())
    number, difficulty = values
    if not re.fullmatch(r'[0-9]{1,2}', number) or int(number) < 1:
        return None
    matched = re.fullmatch(r'[^A-Z\d]?\s*(NORMAL|HARD|STORY)', difficulty.upper())
    if matched is None or (matched.group(1) == 'STORY' and not include_story):
        return None
    return int(number), matched.group(1).lower()
