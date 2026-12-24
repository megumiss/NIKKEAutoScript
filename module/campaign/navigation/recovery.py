"""3D 定位恢复与切章/战后小地图动画停稳等待。

实机验证发现：刚切章或战后返回野外时，小地图相机按 _lerpSpeed=2.0 从章节初始位置滑向小队，
中途经过空白区域时紧凑面板蓝路像素极少（如 Ch24 首帧仅 203 px）。此处在首帧定位前先等待
蓝路像素稳定，必要时展开大地图获取全局大视野确认小队 3D 坐标后收起。
"""

from dataclasses import replace
import time
from typing import Optional, Sequence, Tuple

import numpy as np

from module.campaign.navigation.camera_pan import _choose_pan_endpoints
from module.campaign.vision.camera import ARROW_GROUND_OFFSET_PX
from module.campaign.vision.frame import (
    CLIENT_H,
    CLIENT_W,
    COMPACT_BOX,
    crop_panel,
    extract_road_and_valid,
    minimap_closed,
    minimap_state,
)
from module.campaign.vision.localizer import COMPACT_MIN_ROAD_PIXELS
from module.campaign.vision.observer import FrameObservation
from module.campaign.vision.offscreen import squad_offscreen
from module.logger import logger

# 镜头因过场（EX 开启、开门、Boss 刷新等）偏离小队时，单轮恢复允许的最大拖回次数
MAX_RECENTER_PANS = 10
# 检测到离屏小队头像指示球时，单轮最多点击回正次数与两帧位置复核参数
MAX_OFFSCREEN_CLICKS = 2
OFFSCREEN_VERIFY_INTERVAL = 0.35
OFFSCREEN_STABLE_TOL = 12.0
# 拖回主镜头时，镜头中心已接近预期小队坐标却仍未见小队时的提前停止半径（世界单位）
RECENTER_TARGET_TOL = 5.0
# 离屏小队头像指示球位于「画面中心→小队」射线边缘，正中未偏移的拖屏起点而被 UI 吞掉手势；
# 回正默认侧移 220px 绕开指示球热区，若某次拖屏几乎零位移则顺次切换侧移量避免原地死循环。
RECENTER_LATERAL_OFFSETS = (220.0, -220.0, 380.0, -380.0, 0.0)
# 跨屏拖移/回正经过低特征空白路段时，放行 needs_review 位姿继续推镜头的最低门限
PAN_REVIEW_MIN_IOU = 0.55
PAN_REVIEW_MIN_PRECISION = 0.90


def pan_usable_observation(obs: Optional[FrameObservation]) -> bool:
    """判断观测帧是否足以提供跨屏拖移或镜头回正所需的 3D 镜头位姿。

    仅用于计算拖屏方向与步长，绝不据此写入 WorldState 或返回为已确认的小队定位帧。
    低特征空白路段上紧凑小地图可能出现 precision>=0.90 但 IoU 略低于 0.72 的 needs_review，
    放行此类位姿可避免镜头在半路停摆。
    """
    if obs is None or obs.field_camera is None or obs.localization is None:
        return False
    if obs.localization.root_xyz is None:
        return False
    if obs.accepted:
        return True
    return (
        obs.localization.status == 'needs_review'
        and obs.localization.iou >= PAN_REVIEW_MIN_IOU
        and obs.localization.precision >= PAN_REVIEW_MIN_PRECISION
    )


def _squad_arrow_center(obs: FrameObservation) -> Optional[Tuple[float, float]]:
    """从主场景检测结果中提取置信度最高的小队头顶箭头中心像素坐标。"""
    best = None
    for det in obs.scene_detections:
        if 'squad_arrow' in det.label and (best is None or det.confidence > best.confidence):
            best = det
    return (float(best.cx), float(best.cy)) if best is not None else None


def _recenter_by_offscreen_portrait(
    session,
    field: Optional[np.ndarray],
    obs: FrameObservation,
    max_clicks: int = MAX_OFFSCREEN_CLICKS,
) -> Tuple[FrameObservation, bool]:
    """检测并点击画面边缘的离屏小队头像指示球，一键将镜头拉回小队位置。

    采用连续两帧（间隔 0.35s、中心偏移 ≤12px）稳定复核后再点击，避免镜头滑动或瞬时亮斑触发误点；
    点击后等待小地图停稳并重新全局观测。返回 `(最新观测, 是否已执行过点击)`。
    """
    cur_obs = obs
    cur_field = field
    clicks = 0
    checks = 0
    max_checks = max_clicks + 1

    while clicks < max_clicks and checks < max_checks:
        if cur_obs.accepted and cur_obs.squad_xyz is not None:
            return cur_obs, clicks > 0
        if (
            cur_field is None
            or cur_field.ndim != 3
            or cur_field.shape[1::-1] != (CLIENT_W, CLIENT_H)
            or minimap_state(cur_field) != 'compact'
        ):
            break

        checks += 1
        marker = squad_offscreen(cur_field, retry_bright_background=True)
        if marker is None:
            break

        session.pause(OFFSCREEN_VERIFY_INTERVAL)
        checked_field = session.capture_field()
        session.raise_if_nonfield(checked_field)
        if (
            checked_field is None
            or checked_field.ndim != 3
            or checked_field.shape[1::-1] != (CLIENT_W, CLIENT_H)
            or minimap_state(checked_field) != 'compact'
        ):
            break

        current = squad_offscreen(checked_field, retry_bright_background=True)
        if current is None:
            # 头像指示球在复核窗口内消失，说明镜头可能已自行滑回小队视野，立即补测一帧。
            new_obs = session.observe(checked_field, use_warm_start=False)
            if new_obs.accepted:
                session.merge_observation(new_obs)
            return new_obs, clicks > 0

        drift = float(np.linalg.norm(np.asarray(current['center']) - np.asarray(marker['center'])))
        if drift > OFFSCREEN_STABLE_TOL:
            cur_field = checked_field
            continue

        cx, cy = float(current['center'][0]), float(current['center'][1])
        direction = float(current['direction'])
        clicks += 1
        logger.info(
            f'检测到离屏小队头像指示球，点击回正镜头（第 {clicks}/{max_clicks} 次，'
            f'中心 ({cx:.0f}, {cy:.0f})，朝向 {direction:.0f}°）。'
        )
        session.click_client(cx, cy)
        session.pause(0.7)
        settled = wait_minimap_settled(session, timeout=2.5)
        if settled is None:
            settled = session.capture_field()
        session.raise_if_nonfield(settled)

        new_obs = session.observe(settled, use_warm_start=False)
        if new_obs.accepted:
            session.merge_observation(new_obs)
        cur_obs = new_obs
        cur_field = settled
        if cur_obs.accepted and cur_obs.squad_xyz is not None:
            logger.info(f'点击离屏小队头像回正成功，已定位小队 3D {np.round(cur_obs.squad_xyz, 1).tolist()}。')
            return cur_obs, True

    return cur_obs, clicks > 0


def _recenter_camera_to_squad(
    session,
    obs: FrameObservation,
    target_xyz: Optional[Sequence[float]] = None,
    max_pans: int = MAX_RECENTER_PANS,
    fallback_root_xyz: Optional[Sequence[float]] = None,
) -> FrameObservation:
    """当镜头偏离小队（如 EX/开门过场自动聚焦或长距离拖屏后）时，拖回主镜头找回小队。

    优先按已知 3D 小队坐标 target_xyz 用 3D 解析雅可比拖屏回正；途中若经过低特征空白带导致
    紧凑态出现高精度 needs_review 或暂缺紧凑位姿，可沿用高精度 needs_review 位姿或展开大地图
    确认的 fallback_root_xyz 继续向小队推镜头；若尚无历史小队坐标但主画面可见小队头顶箭头，
    则把箭头拖回画面中央。NIKKE 拖动主场景会同步带动小地图回正，且不触发小队移动。
    """
    cur_obs = obs
    cur_fallback = tuple(float(v) for v in fallback_root_xyz) if fallback_root_xyz is not None else None
    pan = getattr(getattr(session, 'navigator', None), 'pan', None)
    if pan is None:
        return cur_obs

    offset_idx = 0
    consecutive_stalls = 0
    for step in range(1, max_pans + 1):
        if cur_obs.accepted and cur_obs.squad_xyz is not None:
            return cur_obs

        usable = pan_usable_observation(cur_obs)
        if usable:
            cur_pose = cur_obs.field_camera
            cur_root = np.asarray(cur_obs.localization.root_xyz, dtype=np.float64)
            cur_cam_xz = np.asarray(cur_pose.target_xz, dtype=np.float64)
            cur_fallback = None
        elif cur_fallback is not None and target_xyz is not None:
            cur_root = np.asarray(cur_fallback, dtype=np.float64)
            cur_pose = session.observer.field_cam.pose_from_target(
                (float(cur_root[0]), float(cur_root[2])),
                float(cur_root[1]),
                method='zero_fit',
                n_anchors=0,
            )
            cur_cam_xz = np.asarray(cur_pose.target_xz, dtype=np.float64)
        else:
            return cur_obs

        arrow_uv = _squad_arrow_center(cur_obs)
        squad_foot = (
            cur_obs.squad_screen_foot
            if cur_obs.squad_screen_foot is not None
            else ((arrow_uv[0], arrow_uv[1] + ARROW_GROUND_OFFSET_PX) if arrow_uv is not None else None)
        )

        use_target = target_xyz is not None and float(
            np.hypot(float(target_xyz[0]) - cur_cam_xz[0], float(target_xyz[2]) - cur_cam_xz[1])
        ) > RECENTER_TARGET_TOL
        lateral = RECENTER_LATERAL_OFFSETS[offset_idx]

        if use_target:
            p1, p2, exp_dcam = pan.compute_scene_drag(
                cur_pose, target_xyz, squad_foot=squad_foot, lateral_offset_px=lateral
            )
            expected_root = (
                float(cur_root[0] + exp_dcam[0]),
                float(cur_root[1]),
                float(cur_root[2] + exp_dcam[1]),
            )
            expected_cam_xz = (float(cur_cam_xz[0] + exp_dcam[0]), float(cur_cam_xz[1] + exp_dcam[1]))
            hint_desc = f'目标小队 3D {np.round(target_xyz, 1).tolist()}'
        elif arrow_uv is not None:
            drag_px = np.array(
                [CLIENT_W * 0.5 - arrow_uv[0], CLIENT_H * 0.5 - arrow_uv[1]],
                dtype=np.float64,
            ) / max(float(pan.pan_gain), 0.25)
            p1, p2 = _choose_pan_endpoints(drag_px, squad_foot=squad_foot, lateral_offset_px=lateral)
            expected_root = None
            expected_cam_xz = None
            hint_desc = f'主场景小队箭头 ({arrow_uv[0]:.0f}, {arrow_uv[1]:.0f})'
        else:
            return cur_obs

        logger.info(
            f'小地图定位成功但小队不在视野内，执行镜头回正拖屏（第 {step}/{max_pans} 次，依据 {hint_desc}）：'
            f'{p1} -> {p2}'
        )
        session.drag_client(p1, p2, speed=1.2)
        session.pause(0.45)
        field = session.capture_field()
        session.raise_if_nonfield(field)
        new_obs = session.observe(
            field,
            use_warm_start=True,
            expected_root=expected_root,
            expected_camera_xz=expected_cam_xz,
        )
        if not new_obs.accepted:
            # 预期平移可能被地图边界截断，丢弃 warm-start 再做一次全局定位
            new_obs = session.observe(
                field,
                use_warm_start=False,
                expected_camera_xz=expected_cam_xz,
            )
        if new_obs.accepted or pan_usable_observation(new_obs):
            if new_obs.accepted:
                session.merge_observation(new_obs)
            cur_obs = new_obs
            cur_fallback = None
            if new_obs.accepted and cur_obs.squad_xyz is not None:
                logger.info(f'镜头回正成功，已重新找回小队 3D {np.round(cur_obs.squad_xyz, 1).tolist()}。')
                return cur_obs
            # 若拖屏几乎未产生位移（起点撞上离屏 UI 按钮、仍在播聚焦过场或抵边），切换侧移量并稍等再试
            new_root = np.asarray(cur_obs.localization.root_xyz, dtype=np.float64)
            if float(np.linalg.norm(new_root[[0, 2]] - cur_root[[0, 2]])) < 1.0:
                consecutive_stalls += 1
                offset_idx = (offset_idx + 1) % len(RECENTER_LATERAL_OFFSETS)
                if consecutive_stalls >= len(RECENTER_LATERAL_OFFSETS):
                    logger.warning(f'镜头回正连续 {consecutive_stalls} 次切换起点仍无位移，提前结束本轮拖回。')
                    return cur_obs
                session.pause(0.6)
            else:
                consecutive_stalls = 0
        elif expected_root is not None:
            consecutive_stalls = 0
            cur_fallback = expected_root
    return cur_obs


def wait_minimap_settled(session, timeout: float = 3.5) -> Optional[np.ndarray]:
    """切章或战后等待紧凑小地图蓝路像素稳定，返回最后一帧已稳定的客户区画面供复用。"""
    t0 = time.monotonic()
    prev_pixels: Optional[int] = None
    stable = 0
    last_field: Optional[np.ndarray] = None
    while time.monotonic() - t0 < timeout:
        field = session.capture_field()
        last_field = field
        if minimap_state(field) != 'compact':
            session.raise_if_nonfield(field)
            session.pause(0.25)
            continue
        panel = crop_panel(field, expanded=False)
        road, valid, _ = extract_road_and_valid(panel, expanded=False)
        pixels = int(((road > 0) & (valid > 0)).sum())
        if pixels >= COMPACT_MIN_ROAD_PIXELS and prev_pixels is not None and abs(pixels - prev_pixels) <= max(180, int(pixels * 0.06)):
            stable += 1
            if stable >= 2:
                return field
        else:
            stable = 0
        prev_pixels = pixels
        session.pause(0.25)
    return last_field


def _enrich_compact_from_expanded(
    session,
    compact_field: np.ndarray,
    obs_exp: FrameObservation,
) -> Optional[FrameObservation]:
    """当展开大地图已确认小队 3D 坐标而紧凑小地图未能独立确认时，基于无遮挡主画面补全 FieldCamera。

    以 obs_exp 刚确认的 localization 与 squad_xyz 构造紧凑态观测并执行 scene.onnx + FieldCamera 拟合；
    由于 obs_exp 已合并过小地图阴性可视集，此处清空 visible_stage_ids 防止重复累加 absent_confirm。
    """
    if (
        compact_field is None
        or minimap_state(compact_field) != 'compact'
        or not obs_exp.accepted
        or obs_exp.squad_xyz is None
        or obs_exp.localization is None
        or obs_exp.localization.root_xyz is None
    ):
        return None
    compact_size = (COMPACT_BOX[2] - COMPACT_BOX[0], COMPACT_BOX[3] - COMPACT_BOX[1])
    synth = replace(
        obs_exp,
        minimap_mode='compact',
        squad_panel_px=None,
        panel_size=compact_size,
        panel_jpeg_b64=None,
        visible_stage_ids=(),
        field_camera=None,
    )
    enriched = session.enrich_scene(compact_field, synth)
    if enriched.field_camera is None:
        return None
    logger.info(
        f'紧凑小地图未能独立确认小队，已复用展开大地图定位并补全主相机'
        f'（{enriched.field_camera.method}，锚点 {enriched.field_camera.n_anchors}，'
        f'小队 3D {np.round(enriched.squad_xyz, 1).tolist()}）。'
    )
    return enriched


def ensure_localized_frame(
    session,
    initial_obs: Optional[FrameObservation] = None,
    *,
    settle_timeout: float = 2.5,
) -> Optional[FrameObservation]:
    """确保获得一帧 accepted 且包含小队 3D 坐标的紧凑态观测。

    顺序：
    1. 复用已通过且包含小队的紧凑帧；
    2. 紧凑态等待稳态并全局定位（复用稳态末帧，避免重复截图与二次停稳等待）；
    3. 若未见小队，优先检测并点击画面边缘的离屏小队头像指示球一键回正；
    4. 若无离屏头像但定位可用（如小队刚出紧凑视野或被亮背景淹没），按已知坐标/箭头拖回主镜头；
    5. 若仍未找到小队，展开大地图获取 5× 视野定位/搜寻小队坐标后再收起并回正。
    """
    if initial_obs is not None and initial_obs.accepted and initial_obs.squad_xyz is not None and initial_obs.minimap_mode == 'compact':
        return initial_obs

    session.observer.reset_tracking()
    probe = session.capture_field()
    session.raise_if_nonfield(probe)
    if minimap_state(probe) == 'expanded' or minimap_closed(probe):
        session.win.reset_minimap(expanded=False, reset=False)
    field = wait_minimap_settled(session, timeout=settle_timeout)
    if field is None:
        field = session.capture_field()
    session.raise_if_nonfield(field)
    obs = session.observe(field, use_warm_start=False)
    if obs.accepted and obs.squad_xyz is not None:
        return obs

    if obs.squad_xyz is None and _squad_arrow_center(obs) is None:
        obs, _ = _recenter_by_offscreen_portrait(session, field, obs)
        if obs.accepted and obs.squad_xyz is not None:
            return obs

    last_squad = getattr(getattr(session, 'state', None), 'last_squad_xyz', None)
    if obs.squad_xyz is None and pan_usable_observation(obs):
        obs = _recenter_camera_to_squad(session, obs, target_xyz=last_squad)
        if obs.accepted and obs.squad_xyz is not None:
            return obs

    # 展开大地图前再次确认当前仍在野外且小地图处于可操作态，避免通关弹窗/黑屏转场覆盖时误抛异常浪费恢复次数
    check_field = session.capture_field()
    session.raise_if_nonfield(check_field)
    if minimap_state(check_field) not in ('compact', 'expanded') and not minimap_closed(check_field):
        logger.warning('当前画面小地图不可见且未命中已知非野外页面，跳过展开大地图。')
        return obs

    # 紧凑面板视野不足或拖回仍未见小队时，展开大地图获取 5× 面积道路证据并搜索小队位置后再收起
    logger.info('紧凑小地图未能确认小队位置，展开大地图执行 3D 重定位与视野排查。')
    session.win.reset_minimap(expanded=True, reset=True)
    obs_exp: Optional[FrameObservation] = None
    try:
        field_exp = session.capture_field()
        obs_exp = session.observe(field_exp, use_warm_start=False)
        if obs_exp.accepted:
            session.merge_observation(obs_exp)
    finally:
        session.win.reset_minimap(expanded=False, reset=False)

    exp_root = (
        obs_exp.localization.root_xyz
        if (obs_exp is not None and obs_exp.accepted and obs_exp.localization is not None)
        else None
    )
    field_c = wait_minimap_settled(session, timeout=2.0)
    if field_c is None:
        field_c = session.capture_field()
    session.raise_if_nonfield(field_c)

    # 优先复用大地图刚确认的 exp_root 对紧凑小地图做热启动定位，减少低特征/对称路口全局失配
    obs_c = (
        session.observe(field_c, use_warm_start=True, expected_root=exp_root)
        if exp_root is not None
        else session.observe(field_c, use_warm_start=False)
    )
    if exp_root is not None and not (obs_c.accepted and obs_c.squad_xyz is not None):
        obs_global = session.observe(field_c, use_warm_start=False)
        if obs_global.accepted and (obs_global.squad_xyz is not None or not obs_c.accepted):
            obs_c = obs_global
    if obs_c.accepted and obs_c.squad_xyz is not None:
        return obs_c

    squad_hint = (
        obs_exp.squad_xyz
        if (obs_exp is not None and obs_exp.squad_xyz is not None)
        else last_squad
    )
    recentered_tried = False
    offscreen_clicked = False
    if obs_c.squad_xyz is None and _squad_arrow_center(obs_c) is None:
        obs_c, offscreen_clicked = _recenter_by_offscreen_portrait(session, field_c, obs_c)
        if obs_c.accepted and obs_c.squad_xyz is not None:
            return obs_c
        recentered_tried = offscreen_clicked

    if obs_c.squad_xyz is None and (
        pan_usable_observation(obs_c)
        or (not offscreen_clicked and exp_root is not None and squad_hint is not None)
    ):
        recentered_tried = True
        obs_c = _recenter_camera_to_squad(
            session,
            obs_c,
            target_xyz=squad_hint,
            fallback_root_xyz=None if offscreen_clicked else exp_root,
        )
        if obs_c.accepted and obs_c.squad_xyz is not None:
            return obs_c

    # 绝不裸返回 field_camera=None 的展开态观测，避免导航在 bring_into_view 立即失败并反复开关大地图
    if not offscreen_clicked and obs_exp is not None and obs_exp.accepted and obs_exp.squad_xyz is not None:
        enrich_field = session.capture_field() if recentered_tried else field_c
        session.raise_if_nonfield(enrich_field)
        enriched = _enrich_compact_from_expanded(session, enrich_field, obs_exp)
        if enriched is not None:
            return enriched

    return obs_c
