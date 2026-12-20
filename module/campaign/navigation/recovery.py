"""3D 定位恢复与切章/战后小地图动画停稳等待。

实机验证发现：刚切章或战后返回野外时，小地图相机按 _lerpSpeed=2.0 从章节初始位置滑向小队，
中途经过空白区域时紧凑面板蓝路像素极少（如 Ch24 首帧仅 203 px）。此处在首帧定位前先等待
蓝路像素稳定，必要时展开大地图获取全局大视野确认小队 3D 坐标后收起。
"""

import time
from typing import Optional

from module.campaign.vision.frame import crop_panel, extract_road_and_valid, minimap_state
from module.campaign.vision.localizer import COMPACT_MIN_ROAD_PIXELS
from module.campaign.vision.observer import FrameObservation
from module.logger import logger


def wait_minimap_settled(session, timeout: float = 3.5) -> None:
    """切章或战后等待紧凑小地图蓝路像素稳定，避免在相机 lerp 过渡帧强行定位。"""
    t0 = time.monotonic()
    prev_pixels: Optional[int] = None
    stable = 0
    while time.monotonic() - t0 < timeout:
        field = session.capture_field()
        if minimap_state(field) != 'compact':
            session.pause(0.4)
            continue
        panel = crop_panel(field, expanded=False)
        road, valid, _ = extract_road_and_valid(panel, expanded=False)
        pixels = int(((road > 0) & (valid > 0)).sum())
        if pixels >= COMPACT_MIN_ROAD_PIXELS and prev_pixels is not None and abs(pixels - prev_pixels) <= max(180, int(pixels * 0.06)):
            stable += 1
            if stable >= 2:
                return
        else:
            stable = 0
        prev_pixels = pixels
        session.pause(0.4)


def ensure_localized_frame(session, initial_obs: Optional[FrameObservation] = None) -> Optional[FrameObservation]:
    """确保获得一帧 accepted 且包含小队 3D 坐标的紧凑态观测。

    顺序：复用已通过帧 -> 紧凑态等待稳态并全局定位 -> 展开大地图回正定位再收起复测。
    """
    if initial_obs is not None and initial_obs.accepted and initial_obs.squad_xyz is not None and initial_obs.minimap_mode == 'compact':
        return initial_obs

    session.observer.reset_tracking()
    session.win.reset_minimap(expanded=False, reset=False)
    wait_minimap_settled(session, timeout=2.5)

    field = session.capture_field()
    obs = session.observe(field, use_warm_start=False)
    if obs.accepted and obs.squad_xyz is not None:
        return obs

    # 紧凑面板视野不足或仍在边缘时，展开大地图获取 5× 面积道路证据确认位置后再收起
    logger.info('紧凑小地图首帧未通过接受线，展开大地图回正并执行 3D 重定位。')
    session.win.reset_minimap(expanded=True, reset=True)
    try:
        field_exp = session.capture_field()
        obs_exp = session.observe(field_exp, use_warm_start=False)
        if obs_exp.accepted:
            session.merge_observation(obs_exp)
    finally:
        session.win.reset_minimap(expanded=False, reset=False)

    wait_minimap_settled(session, timeout=2.0)
    field_c = session.capture_field()
    obs_c = session.observe(field_c, use_warm_start=False)
    if obs_c.accepted:
        return obs_c
    return obs_exp if obs_exp.accepted else obs_c
