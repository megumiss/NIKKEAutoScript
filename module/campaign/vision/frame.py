"""1776×999 客户区帧校验、小地图三态判定与蓝路/迷雾掩码提取。"""

from typing import Optional, Tuple

import cv2
import numpy as np

CLIENT_W = 1776
CLIENT_H = 999
CLIENT_SHAPE = (CLIENT_H, CLIENT_W, 3)

# 1776×999 客户区下的紧凑/展开小地图精确裁框（与 MiniMapCamera HUD 标定一致）
COMPACT_BOX = (27, 87, 225, 285)      # 198×198
EXPANDED_ROI = (644, 280, 1130, 742)  # 486×462
# compact.onnx 模型训练输入裁框（基于 1920×1080 缩放图）
COMPACT_YOLO_ROI_1080 = (25, 96, 243, 307)

# 与游戏 MiniMap road_rgba 一致的 B-R 蓝路色差阈值
DEFAULT_CHROMA_THRESHOLD = 89.25


def validate_client_frame(image: np.ndarray) -> np.ndarray:
    """校验 1776×999 uint8 BGR 客户区截图。"""
    if image is None or image.shape != CLIENT_SHAPE or image.dtype != np.uint8:
        raise ValueError(f'需要 {CLIENT_W}×{CLIENT_H} uint8 BGR 客户区截图。')
    return image


def map_visible(panel: np.ndarray) -> bool:
    """以小地图底板青蓝色像素占比判断面板是否呈现，不代表章节已确认。"""
    if panel is None or panel.size == 0:
        return False
    hsv = cv2.cvtColor(panel, cv2.COLOR_BGR2HSV)
    return bool(((hsv[:, :, 0] >= 85) & (hsv[:, :, 0] <= 115) & (hsv[:, :, 1] > 40)).mean() >= 0.45)


def minimap_control_visible(patch: np.ndarray) -> bool:
    """识别小地图放大/缩小控件的白色外框及内部孔洞。"""
    if patch is None or patch.size == 0:
        return False
    hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
    white = cv2.inRange(hsv, (0, 0, 185), (179, 90, 255))
    contours, hierarchy = cv2.findContours(white, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    if hierarchy is None:
        return False
    for contour, relation in zip(contours, hierarchy[0]):
        child = relation[2]
        x, y, width, height = cv2.boundingRect(contour)
        if (child >= 0 and 18 <= width <= 32 and 18 <= height <= 32
                and np.linalg.norm(np.array([x + width / 2, y + height / 2]) - 22) < 8
                and 200 <= cv2.contourArea(contour) <= 550):
            while child >= 0:
                if 80 <= cv2.contourArea(contours[child]) <= 350:
                    return True
                child = hierarchy[0][child][0]
    return False


def minimap_state(image: np.ndarray) -> Optional[str]:
    """识别小地图形态，返回 'compact'、'expanded'，关闭或过渡帧返回 None。"""
    validate_client_frame(image)
    compact_control = minimap_control_visible(image[76:120, 20:64])
    left, top, right, bottom = EXPANDED_ROI
    x, y = left + 14, top - 11
    if (not compact_control and map_visible(image[top:bottom, left:right])
            and minimap_control_visible(image[y - 22:y + 22, x - 22:x + 22])):
        return 'expanded'
    if compact_control and map_visible(image[118:273, 27:207]):
        return 'compact'
    return None


def minimap_closed(image: np.ndarray) -> bool:
    """判断小地图是否处于被手动关闭后的左上角水滴箭头态。"""
    validate_client_frame(image)
    if minimap_state(image) is not None:
        return False
    patch = image[76:120, 20:64]
    if not minimap_control_visible(patch):
        return False
    return float(cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY).mean()) < 135.0


def crop_panel(image: np.ndarray, expanded: bool) -> np.ndarray:
    """裁剪 1776×999 客户区中的紧凑 (198×198) 或展开 (486×462) 小地图面板。"""
    validate_client_frame(image)
    x0, y0, x1, y1 = EXPANDED_ROI if expanded else COMPACT_BOX
    return np.ascontiguousarray(image[y0:y1, x0:x1])


def extract_road_and_valid(
    panel_bgr: np.ndarray,
    expanded: bool,
    chroma_threshold: float = DEFAULT_CHROMA_THRESHOLD,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """从小地图面板提取二值蓝路掩码、有效非 UI 掩码与暗部战争迷雾掩码。"""
    b = panel_bgr[:, :, 0].astype(np.float32)
    r = panel_bgr[:, :, 2].astype(np.float32)
    road = ((b - r) > chroma_threshold).astype(np.uint8)

    valid = np.ones_like(road, dtype=np.uint8)
    if expanded:
        valid[:18, :24] = 0
        valid[-18:, :] = 0
    else:
        # 屏蔽左上放大镜、右上关闭叉、右下遗物计数角标
        valid[:26, :30] = 0
        valid[:26, -26:] = 0
        valid[-26:, -60:] = 0

    gray = cv2.cvtColor(panel_bgr, cv2.COLOR_BGR2GRAY)
    fog = ((gray < 32) & (road == 0)).astype(np.uint8)
    return road, valid, fog


def is_hud_point(u: float, v: float) -> bool:
    """判断 1776×999 主画面像素是否落在固定 HUD 区域（屏蔽小地图、顶栏与底栏误检）。"""
    if u < 250.0 and v < 315.0:
        return True
    if v <= 75.0 or v >= 935.0:
        return True
    if u >= 1530.0 and v <= 165.0:
        return True
    return False
