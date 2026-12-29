import hashlib
import json
import math
import os
import re
import time
from typing import Optional, Tuple

import psutil
import win32con
import win32gui
import win32process

from module.logger import logger

STATE_DIR = os.path.join('tmp', 'window_state')
SAFE_NAME_PATTERN = re.compile(r'[^A-Za-z0-9._-]+')
PROCESS_CREATE_TIME_TOLERANCE = 1.0


def _state_file_path(config_name: str) -> str:
    """用可读名称和原始实例名的哈希定位窗口快照。"""
    name = str(config_name or 'default')
    safe_name = SAFE_NAME_PATTERN.sub('_', name.strip())[:80] or 'default'
    name_hash = hashlib.sha256(name.encode('utf-8')).hexdigest()[:16]
    return os.path.join(STATE_DIR, f'{safe_name}-{name_hash}.json')


def _valid_rect(rect) -> bool:
    """校验四个整数坐标及矩形面积，允许多屏桌面的负坐标。"""
    return (
        isinstance(rect, list) and len(rect) == 4
        and all(type(value) is int for value in rect)
        and rect[0] < rect[2] and rect[1] < rect[3]
    )


def _read_state(path: str) -> Optional[dict]:
    """读取已落盘的窗口状态快照；文件不存在或损坏时返回 None。"""
    if not os.path.isfile(path):
        return None
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError('Expected a snapshot object')
        for key in ('hwnd', 'pid'):
            if type(data.get(key)) is not int or data[key] <= 0:
                raise ValueError(f'Invalid {key}')
        for key in ('class_name', 'process_exe'):
            if not isinstance(data.get(key), str):
                raise ValueError(f'Invalid {key}')
        created = data.get('process_create_time')
        if type(created) not in (int, float) or not math.isfinite(created) or created <= 0:
            raise ValueError('Invalid process creation time')
        if not _valid_rect(data.get('window_rect')):
            raise ValueError('Invalid window rectangle')
        client_size = data.get('client_size')
        if client_size is not None and (
            not isinstance(client_size, list) or len(client_size) != 2
            or any(type(value) is not int or value < 0 for value in client_size)
        ):
            raise ValueError('Invalid client size')
        placement = data.setdefault('maximized_placement', None)
        if placement is not None:
            if not isinstance(placement, list) or len(placement) != 5 or not _valid_rect(placement[4]):
                raise ValueError('Invalid maximized window placement')
            for point in placement[2:4]:
                if not isinstance(point, list) or len(point) != 2 or any(type(value) is not int for value in point):
                    raise ValueError('Invalid minimized or maximized position')
        return data
    except (OSError, ValueError, OverflowError) as e:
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
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.warning(f'Failed to remove window state snapshot {path}: {e}')


def _is_windowed_style(hwnd: int) -> bool:
    """检查完整的 WS_CAPTION 样式，排除无标题栏的窗口。"""
    style = win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE)
    return (style & win32con.WS_CAPTION) == win32con.WS_CAPTION


def save_window_state(
    config_name: str,
    hwnd: int,
    target_resolution: Tuple[int, int] = (720, 1280),
) -> bool:
    """记录有效、未最小化的视窗在脚本调整前的几何信息。

    同一窗口及进程只记录一次。窗口矩形用屏幕坐标，最大化窗口另存完整的
    WINDOWPLACEMENT，保留 Windows 提供的普通窗口位置。
    target_resolution 为兼容旧调用保留；客户区尺寸不影响是否保存。
    """
    if not hwnd or not win32gui.IsWindow(hwnd) or win32gui.IsIconic(hwnd):
        return False

    try:
        if not _is_windowed_style(hwnd):
            logger.info('Game window appears borderless or fullscreen; skipping original window snapshot')
            return False
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        class_name = win32gui.GetClassName(hwnd)
        left, top, right, bottom = win32gui.GetWindowRect(hwnd)
        client_size = win32gui.GetClientRect(hwnd)[2:]
        placement = win32gui.GetWindowPlacement(hwnd)
        process = psutil.Process(pid)
        process_create_time = process.create_time()
    except (win32gui.error, psutil.Error, OSError) as e:
        logger.warning(f'Failed to query game window before resize: {e}')
        return False

    width = right - left
    height = bottom - top
    if width <= 0 or height <= 0:
        return False

    path = _state_file_path(config_name)
    existing = _read_state(path)
    if (
        existing
        and existing.get('pid') == pid
        and existing.get('hwnd') == hwnd
        and existing.get('class_name') == class_name
        and abs(existing.get('process_create_time', 0) - process_create_time) <= PROCESS_CREATE_TIME_TOLERANCE
    ):
        return False

    try:
        process_exe = process.exe()
    except (psutil.AccessDenied, PermissionError):
        process_exe = ''
    except (psutil.Error, OSError) as e:
        logger.warning(f'Failed to query game process executable before resize: {e}')
        return False

    payload = {
        'hwnd': hwnd,
        'pid': pid,
        'class_name': class_name,
        'process_create_time': process_create_time,
        'process_exe': process_exe,
        'window_rect': (left, top, right, bottom),
        'client_size': client_size,
        'maximized_placement': placement if placement[1] == win32con.SW_SHOWMAXIMIZED else None,
    }
    try:
        _write_state(path, payload)
    except OSError as e:
        logger.warning(f'Failed to save window state snapshot {path}: {e}')
        return False

    logger.info(f'Saved original game window geometry: {width}x{height} at ({left}, {top})')
    return True


def _restore_window_geometry(hwnd: int, rect: list, maximized_placement: Optional[list]) -> None:
    """按原坐标系恢复窗口位置和最大化状态，保留当前焦点。"""
    flags = win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE
    normal_placement = None
    if maximized_placement:
        _, _, min_pos, max_pos, normal_rect = maximized_placement
        normal_placement = (0, win32con.SW_SHOWNOACTIVATE, tuple(min_pos), tuple(max_pos), tuple(normal_rect))
        # 先让 Windows 按工作区坐标恢复普通位置。SW_MAXIMIZE 会激活窗口，
        # 因此通过最大化样式与原最大化屏幕矩形恢复，后续取消最大化仍使用普通位置。
        win32gui.SetWindowPlacement(hwnd, normal_placement)
        style = win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE)
        win32gui.SetWindowLong(hwnd, win32con.GWL_STYLE, style | win32con.WS_MAXIMIZE)
        flags |= win32con.SWP_FRAMECHANGED
    elif win32gui.GetWindowLong(hwnd, win32con.GWL_STYLE) & win32con.WS_MAXIMIZE:
        win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)

    left, top, right, bottom = rect
    try:
        win32gui.SetWindowPos(hwnd, 0, left, top, right - left, bottom - top, flags)
    except win32gui.error:
        if normal_placement:
            try:
                win32gui.SetWindowPlacement(hwnd, normal_placement)
            except win32gui.error as e:
                logger.warning(f'Failed to roll back partial window maximization: {e}')
        raise


def restore_window_state_after_display_cleanup(config, config_name, *, vdd_stopping, rotated) -> bool:
    """等待显示清理生效后还原窗口，VDD 超时时保留原快照供重试。"""
    if vdd_stopping:
        from module.device.win.vdd import wait_vdd_removed

        if not wait_vdd_removed(config):
            logger.warning(f'VDD removal did not settle; retaining window state snapshot for {config_name}')
            return False
    elif rotated:
        time.sleep(1.0)
    return restore_window_state(config_name)


def _window_geometry_is_stable(hwnd: int, state: dict) -> bool:
    """回读外框、最大化状态及普通位置，防止游戏在调整后改写窗口几何。"""
    expected_rect = tuple(state['window_rect'])
    client_size = state.get('client_size')
    saved_placement = state['maximized_placement']
    expected_maximized = bool(saved_placement)
    for sample in range(3):
        if sample:
            time.sleep(0.2)
        placement = win32gui.GetWindowPlacement(hwnd)
        if (
            placement[1] == win32con.SW_SHOWMINIMIZED
            or (placement[1] == win32con.SW_SHOWMAXIMIZED) != expected_maximized
            or win32gui.GetWindowRect(hwnd) != expected_rect
            or (client_size and win32gui.GetClientRect(hwnd)[2:] != tuple(client_size))
            or (saved_placement and placement[4] != tuple(saved_placement[4]))
        ):
            return False
    return True


def restore_window_state(config_name: str) -> bool:
    """校验窗口与进程身份后，还原脚本接管前的窗口几何信息。

    调用方需先恢复显示拓扑。窗口最小化或查询、还原暂时失败时保留快照，
    以便下次重试。成功还原或确认窗口已失效时清理快照。
    """
    state = _read_state(_state_file_path(config_name))
    if not state:
        return False

    hwnd = state['hwnd']
    if not win32gui.IsWindow(hwnd):
        clear_window_state(config_name)
        return False

    try:
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        class_name = win32gui.GetClassName(hwnd)
        if pid != state['pid'] or class_name != state['class_name']:
            clear_window_state(config_name)
            return False

        process = psutil.Process(pid)
        if abs(process.create_time() - state['process_create_time']) > PROCESS_CREATE_TIME_TOLERANCE:
            clear_window_state(config_name)
            return False

        saved_exe = state['process_exe']
        if saved_exe:
            current_exe = process.exe()
            if not current_exe:
                logger.warning('Game process executable is unavailable; retaining window state snapshot')
                return False
            if os.path.normcase(os.path.normpath(current_exe)) != os.path.normcase(os.path.normpath(saved_exe)):
                clear_window_state(config_name)
                return False

        if win32gui.IsIconic(hwnd):
            logger.info('Game window is minimized; retaining window state snapshot')
            return False

        _restore_window_geometry(hwnd, state['window_rect'], state['maximized_placement'])
        if not _window_geometry_is_stable(hwnd, state):
            logger.warning(f'Game window geometry did not settle; retaining window state snapshot for {config_name}')
            return False
    except psutil.NoSuchProcess:
        clear_window_state(config_name)
        return False
    except (win32gui.error, psutil.Error, OSError) as e:
        if not win32gui.IsWindow(hwnd):
            clear_window_state(config_name)
        logger.warning(f'Failed to restore game window geometry: {e}')
        return False

    clear_window_state(config_name)
    left, top, right, bottom = state['window_rect']
    logger.info(f'Restored game window geometry: {right - left}x{bottom - top} at ({left}, {top})')
    return True
