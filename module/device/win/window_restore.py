import json
import os
import re
from typing import Optional, Tuple

import psutil
import win32con
import win32gui
import win32process

from module.logger import logger

STATE_DIR = os.path.join('tmp', 'window_state')
SCRIPT_RESOLUTIONS = {(720, 1280), (1280, 720)}
SAFE_NAME_PATTERN = re.compile(r'[^A-Za-z0-9._-]+')


def _state_file_path(config_name: str) -> str:
    """返回指定实例对应的窗口状态快照文件路径。"""
    safe_name = SAFE_NAME_PATTERN.sub('_', str(config_name or 'default').strip()) or 'default'
    return os.path.join(STATE_DIR, f'{safe_name}.json')


def _read_state(path: str) -> Optional[dict]:
    """读取已落盘的窗口状态快照；文件不存在或损坏时返回 None。"""
    if not os.path.isfile(path):
        return None
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError) as e:
        logger.warning(f'Failed to read window state snapshot {path}: {e}')
        return None


def _write_state(path: str, payload: dict) -> None:
    """以临时文件原子替换的方式写入窗口状态快照，避免进程强杀导致半写入。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = f'{path}.{os.getpid()}.tmp'
    with open(tmp_path, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, path)


def clear_window_state(config_name: str) -> None:
    """删除指定实例的窗口状态快照文件；文件不存在时静默忽略。"""
    path = _state_file_path(config_name)
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError as e:
        logger.warning(f'Failed to remove window state snapshot {path}: {e}')


def _is_windowed_style(hwnd: int) -> bool:
    """判断窗口是否具备标题栏（视窗模式），用于跳过无边框/独占全屏窗口。"""
    style = win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE)
    return bool(style & win32con.WS_CAPTION)


def save_window_state(
    config_name: str,
    hwnd: int,
    target_resolution: Tuple[int, int] = (720, 1280),
) -> bool:
    """记录游戏窗口在脚本调整尺寸前的原始位置与大小。

    坐标单位为每屏 DPI 感知下的物理像素。以下情况会跳过保存：
    - 窗口句柄无效、不可见、已最小化或非视窗模式（无 WS_CAPTION）；
    - 客户区已等于脚本目标尺寸或常见脚本工作尺寸（720x1280 / 1280x720）；
    - 同一 `(pid, hwnd)` 已存在快照（避免多任务切换或重试覆盖真实原始尺寸）。

    Args:
        config_name: 实例配置名，用于区分多开快照文件。
        hwnd: 目标游戏窗口句柄。
        target_resolution: 当前任务的目标客户区宽高 `(width, height)`。

    Returns:
        bool: 本次是否写入了新的快照。
    """
    if not hwnd or not win32gui.IsWindow(hwnd):
        return False
    if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
        return False
    if not _is_windowed_style(hwnd):
        logger.info('Game window appears borderless or fullscreen; skipping original window snapshot')
        return False

    try:
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        class_name = win32gui.GetClassName(hwnd)
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        _, _, client_width, client_height = win32gui.GetClientRect(hwnd)
        placement = win32gui.GetWindowPlacement(hwnd)
    except win32gui.error as e:
        logger.warning(f'Failed to query game window geometry before resize: {e}')
        return False

    is_maximized = bool(placement and len(placement) >= 2 and placement[1] == win32con.SW_SHOWMAXIMIZED)

    width = right - left
    height = bottom - top
    if width <= 0 or height <= 0 or client_width <= 0 or client_height <= 0:
        return False

    current_client = (client_width, client_height)
    if current_client == tuple(target_resolution) or current_client in SCRIPT_RESOLUTIONS:
        return False

    path = _state_file_path(config_name)
    existing = _read_state(path)
    if existing and existing.get('pid') == pid and existing.get('hwnd') == hwnd:
        return False

    normal_rect = (left, top, right, bottom)
    if is_maximized and placement and len(placement) >= 5:
        rc = placement[4]
        if rc[2] > rc[0] and rc[3] > rc[1]:
            normal_rect = (int(rc[0]), int(rc[1]), int(rc[2]), int(rc[3]))

    try:
        process_name = psutil.Process(pid).name()
    except (psutil.Error, OSError):
        process_name = ''

    payload = {
        'hwnd': int(hwnd),
        'pid': int(pid),
        'class_name': class_name,
        'process_name': process_name,
        'left': int(normal_rect[0]),
        'top': int(normal_rect[1]),
        'width': int(normal_rect[2] - normal_rect[0]),
        'height': int(normal_rect[3] - normal_rect[1]),
        'client_width': int(client_width),
        'client_height': int(client_height),
        'is_maximized': is_maximized,
    }
    try:
        _write_state(path, payload)
    except OSError as e:
        logger.warning(f'Failed to save window state snapshot {path}: {e}')
        return False

    logger.info(
        f'Saved original game window geometry: {payload["width"]}x{payload["height"]} '
        f'at ({payload["left"]}, {payload["top"]}), client={client_width}x{client_height}'
    )
    return True


def restore_window_state(config_name: str) -> bool:
    """将游戏窗口还原到脚本接管前记录的原始位置与大小。

    还原前校验句柄有效性、进程 PID 与窗口类名一致，避免游戏关闭后句柄被其他进程复用。
    调用方若同时还原了显示器方向或关闭了 VDD 虚拟屏，须先完成显示拓扑还原再调用本函数。
    还原成功或目标窗口已失效时会自动清理快照文件。

    Args:
        config_name: 实例配置名。

    Returns:
        bool: 是否成功执行还原。
    """
    path = _state_file_path(config_name)
    state = _read_state(path)
    if not state:
        return False

    hwnd = int(state.get('hwnd', 0) or 0)
    saved_pid = int(state.get('pid', 0) or 0)
    saved_class = str(state.get('class_name', '') or '')
    left = int(state.get('left', 0))
    top = int(state.get('top', 0))
    width = int(state.get('width', 0))
    height = int(state.get('height', 0))
    is_maximized = bool(state.get('is_maximized', False))

    if not hwnd or width <= 0 or height <= 0 or not win32gui.IsWindow(hwnd):
        clear_window_state(config_name)
        return False

    try:
        _, current_pid = win32process.GetWindowThreadProcessId(hwnd)
        current_class = win32gui.GetClassName(hwnd)
    except win32gui.error:
        clear_window_state(config_name)
        return False

    if current_pid != saved_pid or (saved_class and current_class != saved_class):
        clear_window_state(config_name)
        return False

    if win32gui.IsIconic(hwnd):
        logger.info('Game window is minimized; skipping window geometry restoration')
        clear_window_state(config_name)
        return False

    flags = win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE
    try:
        win32gui.SetWindowPos(hwnd, 0, left, top, width, height, flags)
    except win32gui.error as e:
        logger.warning(f'Failed to restore game window geometry: {e}')
        clear_window_state(config_name)
        return False

    if is_maximized:
        try:
            win32gui.ShowWindow(hwnd, win32con.SW_MAXIMIZE)
        except win32gui.error as e:
            logger.warning(f'Failed to maximize restored game window: {e}')

    clear_window_state(config_name)
    try:
        _, _, new_cw, new_ch = win32gui.GetClientRect(hwnd)
        logger.info(
            f'Restored game window geometry: {width}x{height} at ({left}, {top}), '
            f'client={new_cw}x{new_ch}'
        )
    except win32gui.error:
        logger.info(f'Restored game window geometry: {width}x{height} at ({left}, {top})')
    return True
