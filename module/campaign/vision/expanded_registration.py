"""用展开地图相邻观测复核道路边界的临界配准。"""

import cv2
import numpy as np

from module.campaign.vision.matching import ACCEPT_ROAD_IOU, register
from module.campaign.vision.perception import expanded_minimap_masks


# 仅复核静态道路已有唯一候选、像素误差不足以推翻方向的情况。位置、比例或候选有歧义时仍拒绝。
MIN_RAW_IOU = ACCEPT_ROAD_IOU - .035
MIN_MARGIN = .15
MAX_SPREAD = 18.
BOUNDARY_RADIUS = 2
MIN_BOUNDARY_IOU = .72
MIN_SHIFT_IOU = .88
MIN_SHIFT = 12.
MAX_PROJECTION_ERROR = 14.


def _plausible(report):
    """筛选具备完整全图证据的候选，避免用热启动位置消除原本存在的竞争位置。"""
    return (report['search_scope'] == 'full' and report['road_iou'] >= MIN_RAW_IOU
            and report['coarse_margin'] >= MIN_MARGIN and report['parameter_spread_px'] <= MAX_SPREAD)


def _boundary_iou(terrain, road, valid, matrix):
    """以底图像素度量同一投影的道路误差，有效域外忽略，图外可见道路仍计入分母。"""
    height, width = road.shape
    corners = np.array([[[0., 0.], [width, 0.], [width, height], [0., height]]])
    # 平移后的旧视野可能跨过投影的无穷远线，四角输出有限仍不足以证明内部连续。
    divisor = corners[0] @ matrix[2, :2] + matrix[2, 2]
    tolerance = np.max(np.abs(divisor)) * 1e-9
    if not (np.all(divisor > tolerance) or np.all(divisor < -tolerance)):
        return 0.
    mapped = cv2.perspectiveTransform(corners, matrix)[0]
    if not np.isfinite(mapped).all():
        return 0.
    left, top = np.floor(mapped.min(axis=0)).astype(int)
    right, bottom = np.ceil(mapped.max(axis=0)).astype(int)
    x1, y1 = max(left, 0), max(top, 0)
    x2, y2 = min(right, terrain.shape[1]), min(bottom, terrain.shape[0])
    size = (int(right - left), int(bottom - top))
    if x2 <= x1 or y2 <= y1 or size[0] > 2 * terrain.shape[1] or size[1] > 2 * terrain.shape[0]:
        return 0.

    translated = np.array([[1., 0., -left], [0., 1., -top], [0., 0., 1.]]) @ matrix
    support = cv2.warpPerspective(valid, translated, size, flags=cv2.INTER_NEAREST) > 0
    observed = (cv2.warpPerspective(road, translated, size, flags=cv2.INTER_NEAREST) > 0) & support
    reference = np.zeros_like(observed)
    reference[y1 - top:y2 - top, x1 - left:x2 - left] = terrain[y1:y2, x1:x2] > 0
    reference &= support
    diameter = 2 * BOUNDARY_RADIUS + 1
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (diameter, diameter))
    near_observed = cv2.dilate(observed.astype(np.uint8), kernel) > 0
    near_reference = cv2.dilate(reference.astype(np.uint8), kernel) > 0
    intersection = min(np.count_nonzero(observed & near_reference), np.count_nonzero(reference & near_observed))
    union = np.count_nonzero(observed) + np.count_nonzero(reference) - intersection
    return float(intersection / max(1, union))


def _road_shift(previous, previous_valid, road, valid, drag):
    """测量拖动后的道路位移，返回位移与共同道路探针；拖动指令仅提供方向约束。

    两帧有效域随实测偏移对齐，只计算共同有效道路。平移太小、方向不吻合或仅剩小片道路时，
    本次观测不能独立确认配准。
    """
    guess = np.asarray(drag, float)
    distance = np.linalg.norm(guess)
    if guess.shape != (2,) or not np.isfinite(distance) or distance < MIN_SHIFT:
        return None
    fit = register(previous, road, cv2.bitwise_and(previous_valid, valid), guess)
    if fit is None:
        return None
    delta = np.asarray(fit['delta'])
    length = np.linalg.norm(delta)
    if not (MIN_SHIFT <= length <= min(distance, .4 * min(road.shape))
            and np.dot(guess, delta) >= .85 * distance * length):
        return None

    warp = np.array([[1., 0., delta[0]], [0., 1., delta[1]]])
    size = road.shape[::-1]
    shifted = cv2.warpAffine(previous, warp, size, flags=cv2.INTER_NEAREST) > 0
    common = (cv2.warpAffine(previous_valid, warp, size, flags=cv2.INTER_NEAREST) > 0) & (valid > 0)
    current = road > 0
    intersection = shifted & current & common
    count = np.count_nonzero(intersection)
    union = np.count_nonzero((shifted | current) & common)
    if (count < .5 * max(np.count_nonzero(previous), np.count_nonzero(road))
            or count < 150 or count / union < MIN_SHIFT_IOU):
        return None

    ys, xs = np.nonzero(intersection)
    # 只核对道路实际出现的各处。全画面的空角、图标或远离道路的透视区域不提供位置证据。
    indices = [np.argmin(sx * xs + sy * ys) for sx, sy in ((1, 1), (1, -1), (-1, 1), (-1, -1))]
    probes = np.column_stack((xs[indices], ys[indices])).astype(float)
    if min(np.ptp(probes, axis=0)) < 24:
        return None
    return delta, probes, float(count / union)


def match_expanded_panel(matcher, panel, road, valid, player, *, expected_position=None, retry=None,
                         locate_player=True):
    """用本帧独立定位，必要时用同一次展开重试的相邻帧复核小幅道路边界误差。

    retry 是既有地图拖动前的展开面板及本次拖动向量，均为原始客户区像素；调用方只在同一展开
    流程的一次拖动后提供。两帧分别做全图配准并核对道路、投影及可用的实测小队圆环。即使复核
    通过，也只采用当前帧的坐标和投影；本次接受不写入全图热启动缓存。
    """
    options = {'expected_position': expected_position} if expected_position is not None else {}
    result = matcher.match_panel(panel, road, valid, player, **options)
    if (retry is None or result['status'] != 'needs_review' or not _plausible(result)
            or result['road_iou'] >= ACCEPT_ROAD_IOU):
        return result
    old_panel, drag = retry
    if old_panel.shape != panel.shape:
        return result

    try:
        old_road, old_valid, old_player = expanded_minimap_masks(
            old_panel, require_player=locate_player, locate_player=locate_player)
        shift = _road_shift(old_road, old_valid, road, valid, drag)
        if shift is None:
            return result
        delta, probes, overlap = shift
        if locate_player and np.linalg.norm(old_player + delta - player) > 6.:
            return result
        if old_player is None:
            old_player = np.asarray(player, float)
        old = matcher.match_panel(old_panel, old_road, old_valid, old_player, use_cache=False, **options)
        if not _plausible(old):
            return result

        prev_matrix = np.asarray(old['roi_to_map'])
        matrix = np.asarray(result['roi_to_map'])
        probes = np.vstack((probes, player))
        before = cv2.perspectiveTransform((probes - delta)[None], prev_matrix)[0]
        after = cv2.perspectiveTransform(probes[None], matrix)[0]
        peak_error = float(np.max(np.linalg.norm(before - after, axis=1)))
        positions = np.asarray([old['position'], result['position']])
        limits = np.asarray(matcher.terrain.shape[::-1])
        if (not np.isfinite(peak_error) or peak_error > MAX_PROJECTION_ERROR
                or not np.all((0 <= positions) & (positions <= limits - 1))):
            return result

        linked = matrix @ np.array([[1., 0., delta[0]], [0., 1., delta[1]], [0., 0., 1.]])
        score = _boundary_iou(matcher.terrain, road, valid, matrix)
        previous_score = _boundary_iou(matcher.terrain, old_road, old_valid, linked)
        if min(score, previous_score) >= MIN_BOUNDARY_IOU:
            return dict(result, status='accepted', cross_frame_road_iou=score, cross_frame_previous_iou=previous_score,
                        cross_frame_overlap=overlap, cross_frame_shift=delta.tolist(), cross_frame_error=peak_error)
    except (ValueError, cv2.error):
        # 联合证据不可用时由原调用方按仍未通过的结果处理。
        pass
    return result
