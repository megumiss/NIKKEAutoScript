"""统一 ONNX YOLO11 目标检测封装（compact / expanded / scene 三模型）。

严格遵守训练分布：compact 模型接收 1920×1080 缩放后的 218×211 面板裁图并换算回
1776×999 紧凑 198×198 坐标系；expanded 模型直接接收 486×462 展开面板；
scene 模型仅在非展开小地图态下运行，避免把展开面板蓝色网格误检为光幕。
"""

from dataclasses import dataclass
from functools import lru_cache
import json
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np
import onnxruntime as ort

from module.campaign.vision.frame import (
    CLIENT_H,
    CLIENT_W,
    COMPACT_BOX,
    COMPACT_YOLO_ROI_1080,
    is_hud_point,
)
from module.campaign.world.catalog import DEFAULT_CAMPAIGN_MODELS_ROOT


@dataclass(frozen=True)
class Detection:
    """单条目标检测框及像素中心。"""

    label: str
    confidence: float
    xyxy: Tuple[float, float, float, float]
    cx: float
    cy: float


class OnnxYoloDetector:
    """轻量 CPU ONNX Runtime YOLO11 推理器，按模型配套 JSON 自动读取类别名、尺寸与标定阈值。"""

    def __init__(self, onnx_path: Path):
        self.path = Path(onnx_path)
        meta_path = self.path.with_suffix('.json')
        if not self.path.is_file() or not meta_path.is_file():
            raise FileNotFoundError(f'缺少推图 YOLO 模型或元数据：{self.path}')

        self.meta = json.loads(meta_path.read_text(encoding='utf-8'))
        labels = self.meta.get('labels') or self.meta.get('names') or []
        if isinstance(labels, list):
            self.names: Dict[int, str] = {i: str(name) for i, name in enumerate(labels)}
        else:
            self.names = {int(k): str(v) for k, v in labels.items()}
        self.thresholds: Dict[str, float] = {
            str(k): float(v) for k, v in self.meta.get('thresholds', {}).items()
        }
        shape = self.meta.get('input_shape', [1, 3, 640, 640])
        self.in_h = int(shape[2])
        self.in_w = int(shape[3])
        self.nms_iou = float(self.meta.get('nms_iou', 0.45))

        opts = ort.SessionOptions()
        opts.log_severity_level = 3
        self.session = ort.InferenceSession(str(self.path), sess_options=opts, providers=['CPUExecutionProvider'])
        self.input_name = self.session.get_inputs()[0].name

    def detect(self, image_bgr: np.ndarray, conf_override: Optional[float] = None) -> List[Detection]:
        """对 BGR 图像执行 Letterbox 预处理、ONNX 推理与按类别 NMS，返回 Detection 列表。"""
        h, w = image_bgr.shape[:2]
        scale = min(self.in_w / w, self.in_h / h)
        nw, nh = int(round(w * scale)), int(round(h * scale))
        pad_x, pad_y = (self.in_w - nw) // 2, (self.in_h - nh) // 2

        resized = cv2.resize(image_bgr, (nw, nh), interpolation=cv2.INTER_LINEAR)
        canvas = np.full((self.in_h, self.in_w, 3), 114, dtype=np.uint8)
        canvas[pad_y:pad_y + nh, pad_x:pad_x + nw] = resized
        blob = canvas[:, :, ::-1].transpose(2, 0, 1).astype(np.float32) * (1.0 / 255.0)

        out = self.session.run(None, {self.input_name: blob[None]})[0]
        if out.ndim == 3:
            out = out[0]
        if out.shape[0] < out.shape[1] and out.shape[0] <= 64:
            out = out.T

        boxes_xywh = out[:, :4]
        scores = out[:, 4:]
        cls_ids = np.argmax(scores, axis=1)
        confs = scores[np.arange(len(scores)), cls_ids]

        if conf_override is not None:
            keep = confs >= float(conf_override)
        else:
            per_cls = np.array(
                [self.thresholds.get(self.names.get(int(c), ''), 0.5) for c in range(scores.shape[1])],
                dtype=np.float32,
            )
            keep = confs >= per_cls[cls_ids]

        if not np.any(keep):
            return []

        boxes_xywh = boxes_xywh[keep]
        cls_ids = cls_ids[keep]
        confs = confs[keep]
        x1 = (boxes_xywh[:, 0] - boxes_xywh[:, 2] * 0.5 - pad_x) / scale
        y1 = (boxes_xywh[:, 1] - boxes_xywh[:, 3] * 0.5 - pad_y) / scale
        x2 = (boxes_xywh[:, 0] + boxes_xywh[:, 2] * 0.5 - pad_x) / scale
        y2 = (boxes_xywh[:, 1] + boxes_xywh[:, 3] * 0.5 - pad_y) / scale
        boxes = np.stack([x1, y1, x2, y2], axis=1)

        results: List[Detection] = []
        for cid in np.unique(cls_ids):
            idx_cls = np.flatnonzero(cls_ids == cid)
            b_list = [
                [
                    float(boxes[i, 0]),
                    float(boxes[i, 1]),
                    float(boxes[i, 2] - boxes[i, 0]),
                    float(boxes[i, 3] - boxes[i, 1]),
                ]
                for i in idx_cls
            ]
            kept = cv2.dnn.NMSBoxes(b_list, confs[idx_cls].tolist(), 0.01, self.nms_iou)
            if len(kept) == 0:
                continue
            label = self.names.get(int(cid), str(int(cid)))
            for k in np.asarray(kept).reshape(-1):
                i = int(idx_cls[int(k)])
                bx1, by1, bx2, by2 = (float(boxes[i, j]) for j in range(4))
                results.append(
                    Detection(
                        label=label,
                        confidence=round(float(confs[i]), 3),
                        xyxy=(round(bx1, 1), round(by1, 1), round(bx2, 1), round(by2, 1)),
                        cx=round((bx1 + bx2) * 0.5, 2),
                        cy=round((by1 + by2) * 0.5, 2),
                    )
                )
        results.sort(key=lambda item: item.confidence, reverse=True)
        return results


# 同一位置不允许同时保留的互斥类别组（按高置信度胜出）
MINIMAP_EXCLUSIVE_GROUPS = (
    frozenset(('minimap_enemy_normal', 'minimap_enemy_ex', 'minimap_enemy_boss')),
)
SCENE_EXCLUSIVE_GROUPS = (
    frozenset(('scene_ground_mechanism_off', 'scene_ground_mechanism_on')),
    frozenset(('scene_elevator_start', 'scene_elevator_end')),
)


def _box_iou(a: Tuple[float, float, float, float], b: Tuple[float, float, float, float]) -> float:
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, (a[2] - a[0]) * (a[3] - a[1]))
    area_b = max(0.0, (b[2] - b[0]) * (b[3] - b[1]))
    denom = area_a + area_b - inter
    return inter / denom if denom > 1e-6 else 0.0


def suppress_exclusive_overlaps(
    detections: List[Detection],
    exclusive_groups: Tuple[frozenset, ...],
    iou_threshold: float = 0.45,
) -> List[Detection]:
    """对互斥类别组执行跨类同位抑制，同一目标只保留最高置信度框（消除一怪双框或开关双检）。"""
    if len(detections) <= 1 or not exclusive_groups:
        return detections
    ordered = sorted(detections, key=lambda item: item.confidence, reverse=True)
    kept: List[Detection] = []
    for cand in ordered:
        group = next((g for g in exclusive_groups if cand.label in g), None)
        if group is None:
            kept.append(cand)
            continue
        duplicate = False
        cw = max(1.0, cand.xyxy[2] - cand.xyxy[0])
        ch = max(1.0, cand.xyxy[3] - cand.xyxy[1])
        for prev in kept:
            if prev.label not in group:
                continue
            if _box_iou(cand.xyxy, prev.xyxy) >= iou_threshold:
                duplicate = True
                break
            pw = max(1.0, prev.xyxy[2] - prev.xyxy[0])
            ph = max(1.0, prev.xyxy[3] - prev.xyxy[1])
            ref = min(cw, ch, pw, ph)
            if float(np.hypot(cand.cx - prev.cx, cand.cy - prev.cy)) <= 0.45 * ref:
                duplicate = True
                break
        if not duplicate:
            kept.append(cand)
    return kept


class CampaignDetectors:
    """推图三模型统一门面，负责坐标归一化、跨类同位去重与 HUD 屏蔽。"""

    def __init__(self, models_root: Path = DEFAULT_CAMPAIGN_MODELS_ROOT):
        root = Path(models_root)
        self.compact = OnnxYoloDetector(root / 'compact.onnx')
        self.expanded = OnnxYoloDetector(root / 'expanded.onnx')
        self.scene = OnnxYoloDetector(root / 'scene.onnx')

    def detect_compact(self, client_bgr: np.ndarray) -> List[Detection]:
        """对紧凑小地图检测、跨类去重并将结果换算到 198×198 紧凑面板像素系。"""
        left, top, right, bottom = COMPACT_YOLO_ROI_1080
        img_1080 = cv2.resize(client_bgr, (1920, 1080), interpolation=cv2.INTER_LINEAR)
        crop = img_1080[top:bottom, left:right]
        sx = CLIENT_W / 1920.0
        sy = CLIENT_H / 1080.0
        ox, oy = float(COMPACT_BOX[0]), float(COMPACT_BOX[1])

        converted: List[Detection] = []
        for d in suppress_exclusive_overlaps(self.compact.detect(crop), MINIMAP_EXCLUSIVE_GROUPS):
            bx1 = (left + d.xyxy[0]) * sx - ox
            by1 = (top + d.xyxy[1]) * sy - oy
            bx2 = (left + d.xyxy[2]) * sx - ox
            by2 = (top + d.xyxy[3]) * sy - oy
            converted.append(
                Detection(
                    label=d.label,
                    confidence=d.confidence,
                    xyxy=(round(bx1, 1), round(by1, 1), round(bx2, 1), round(by2, 1)),
                    cx=round((bx1 + bx2) * 0.5, 2),
                    cy=round((by1 + by2) * 0.5, 2),
                )
            )
        return converted

    def detect_expanded(self, expanded_panel_bgr: np.ndarray) -> List[Detection]:
        """对 486×462 展开小地图面板执行检测并做跨类同位去重。"""
        return suppress_exclusive_overlaps(self.expanded.detect(expanded_panel_bgr), MINIMAP_EXCLUSIVE_GROUPS)

    def detect_scene(self, client_bgr: np.ndarray) -> List[Detection]:
        """对 1776×999 主画面执行检测、跨类同位去重并过滤固定 HUD 区域内的误检。"""
        raw = [d for d in self.scene.detect(client_bgr) if not is_hud_point(d.cx, d.cy)]
        return suppress_exclusive_overlaps(raw, SCENE_EXCLUSIVE_GROUPS)


@lru_cache(maxsize=2)
def get_detectors(models_root: Path = DEFAULT_CAMPAIGN_MODELS_ROOT) -> CampaignDetectors:
    """按模型目录缓存推图三模型实例，避免重复初始化 ONNX Runtime。"""
    return CampaignDetectors(Path(models_root))
