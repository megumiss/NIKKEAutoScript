import json
import os
import subprocess
import time

from module.logger import logger

VDD_SCRIPT = os.path.normpath(os.path.join(os.path.dirname(__file__), '../../../bin/vdd/virtual-driver-manager.ps1'))


class VddError(Exception):
    pass


# 驱动未安装时的统一提示。启用脚本在这种情况下只输出 Warning，_expect_success 只认
# success，报错会退化成 dict 文本，因此这里在调用方提前拦截并复用同一段文案。
VDD_NOT_INSTALLED_MESSAGE = (
    'MttVDD 驱动未安装，请先安装 Virtual Display Driver'
    '（可执行 bin/vdd/virtual-driver-manager.ps1 -Action install）。'
)


def _run_manager(action, timeout=60):
    """
    调用 virtual-driver-manager.ps1 并解析其 JSON 行输出。

    Returns:
        list[dict]: 输出中的全部 JSON 行
    """
    if os.name != 'nt':
        raise VddError('VDD management is only supported on Windows')
    if not os.path.isfile(VDD_SCRIPT):
        raise VddError(f'VDD manager script not found: {VDD_SCRIPT}')
    try:
        result = subprocess.run(
            [
                'powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass',
                '-File', VDD_SCRIPT, '-Action', action, '-Json', '-Silent',
            ],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            # PowerShell's UTF-8 output must not change the parent's console code page.
            creationflags=subprocess.CREATE_NO_WINDOW,
            # os.environ normalizes Windows keys, unlike the raw inherited environment block.
            env=os.environ.copy(),
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise VddError(f'VDD {action} timed out after {timeout}s')
    output = '\n'.join((result.stdout or '', result.stderr or ''))
    records = []
    for line in output.splitlines():
        line = line.strip()
        if not line.startswith('{'):
            continue
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    if result.returncode != 0 and not records:
        raise VddError(f'VDD {action} failed (exit {result.returncode}): {output.strip()}')
    return records


def vdd_status():
    """
    Returns:
        dict: {'installed': bool, 'status': 'enabled'|'disabled'|...}
    """
    records = _run_manager('status')
    for record in records:
        if 'installed' in record:
            return record
    raise VddError(f'Unexpected VDD status output: {records}')


def _expect_success(action):
    records = _run_manager(action)
    for record in records:
        if record.get('status') == 'success':
            logger.info(f'VDD {action}: {record.get("message", "ok")}')
            return
    raise VddError(f'VDD {action} failed: {records}')


def vdd_enable():
    _expect_success('enable')


def vdd_disable():
    _expect_success('disable')


def wait_vdd_monitor(baseline_count, timeout=60):
    """
    启用虚拟屏后屏幕重现有几秒延迟，轮询等待活动显示器数量增加。

    Args:
        baseline_count: 启用前的活动显示器数量
        timeout: 等待上限（秒），驱动侧建屏较慢时需要放宽
    """
    import win32api

    end_time = time.time() + timeout
    while time.time() < end_time:
        if len(win32api.EnumDisplayMonitors()) > baseline_count:
            return True
        time.sleep(0.5)
    logger.warning(f'Timed out waiting for VDD monitor to appear after {timeout}s')
    return False


def _mttvdd_auto_start():
    """启用 MttVDD，返回启用前的屏幕数；已启用时返回 None。"""
    import win32api

    logger.hr('VDD enable', level=2)
    try:
        status = vdd_status()
    except VddError as e:
        logger.warning(f'VDD status check failed, try to enable anyway: {e}')
    else:
        if not status.get('installed'):
            raise VddError(VDD_NOT_INSTALLED_MESSAGE)
        if status.get('status') == 'enabled':
            logger.info('VDD screen is already enabled')
            return None
    baseline = len(win32api.EnumDisplayMonitors())
    vdd_enable()
    return baseline


def _mttvdd_ensure_orientation(screen_n, resolution):
    """
    将已启用的 MttVDD 屏幕切换为任务所需的横向或纵向，并回读确认。

    分辨率沿用驱动当前模式，仅在横竖方向变化时交换宽高；目标固定为正向横屏
    DMDO_DEFAULT 或 90 度竖屏 DMDO_90。屏幕序号失效、系统拒绝修改或回读方向
    不符时抛出 VddError，由设备初始化流程停止并清理自动管理的虚拟屏。
    """
    import win32api
    import win32con

    monitors = win32api.EnumDisplayMonitors()
    if screen_n is None or screen_n < 0 or screen_n >= len(monitors):
        raise VddError(f'MttVDD screen index is invalid: {screen_n}')
    device_name = str(win32api.GetMonitorInfo(monitors[screen_n][0])['Device'])
    dm = win32api.EnumDisplaySettings(device_name, win32con.ENUM_CURRENT_SETTINGS)
    orientation = 1 if resolution[0] < resolution[1] else 0
    if dm.DisplayOrientation == orientation:
        return
    if (dm.DisplayOrientation + orientation) % 2 == 1:
        dm.PelsWidth, dm.PelsHeight = dm.PelsHeight, dm.PelsWidth
    dm.DisplayOrientation = orientation
    result = win32api.ChangeDisplaySettingsEx(device_name, dm)
    if result != win32con.DISP_CHANGE_SUCCESSFUL:
        raise VddError(f'Failed to rotate MttVDD {device_name} to orientation {orientation}: code {result}')
    applied = win32api.EnumDisplaySettings(device_name, win32con.ENUM_CURRENT_SETTINGS)
    if applied.DisplayOrientation != orientation:
        raise VddError(
            f'MttVDD orientation did not stick: expected {orientation}, got {applied.DisplayOrientation}'
        )
    logger.info(
        f'MttVDD mode applied: {applied.PelsWidth}x{applied.PelsHeight} orientation={applied.DisplayOrientation}'
    )


def _mttvdd_auto_stop():
    """任务结束后禁用 MttVDD 虚拟屏"""
    try:
        logger.hr('VDD disable', level=2)
        vdd_disable()
    except VddError as e:
        logger.warning(e)


# 虚拟屏驱动在显示设备上的常见标识。MttVDD 即项目内置的 virtual-driver-manager.ps1，
# 另外两个是同一类 Indirect Display Driver 的通用名，命中其一即可认为是虚拟屏。
VDD_DEVICE_MARKERS = ('MttVDD', 'IddSampleDriver', 'Virtual Display Driver')

# DISPLAY_DEVICE_ATTACHED_TO_DESKTOP：只有接入桌面的设备才可能出现在 EnumDisplayMonitors 里
DISPLAY_DEVICE_ATTACHED_TO_DESKTOP = 0x1

# EnumDisplayDevices 越界上限，防止驱动异常时不返回错误而死循环
MAX_DISPLAY_DEVICES = 256


def _enum_display_devices(device=None, index=0):
    """
    EnumDisplayDevices 包装，越界（pywintypes.error）时返回 None。

    pywin32 在索引超出范围时抛异常而不是返回空，因此这里统一收敛成 None。
    """
    import pywintypes
    import win32api

    try:
        return win32api.EnumDisplayDevices(device, index)
    except pywintypes.error:
        return None


def _mttvdd_active_devices():
    """按适配器和显示器标识查找已接入 Windows 桌面的 MttVDD 设备名。"""
    wanted = set()
    for i in range(MAX_DISPLAY_DEVICES):
        adapter = _enum_display_devices(None, i)
        if adapter is None:
            break
        if not adapter.StateFlags & DISPLAY_DEVICE_ATTACHED_TO_DESKTOP:
            continue

        candidates = [adapter.DeviceString, adapter.DeviceID]
        monitor = _enum_display_devices(adapter.DeviceName, 0)
        if monitor is not None:
            candidates.append(monitor.DeviceString)
        text = ' '.join(str(c) for c in candidates if c).lower()
        if any(marker.lower() in text for marker in VDD_DEVICE_MARKERS):
            wanted.add(str(adapter.DeviceName).upper())
    return wanted


def find_screen_n():
    """返回 MttVDD 虚拟屏在 EnumDisplayMonitors 中的下标（与 GUI 屏幕下拉顺序一致）。"""
    import win32api

    wanted = _mttvdd_active_devices()
    if not wanted:
        logger.warning(f'No active VDD display matched {VDD_DEVICE_MARKERS}')
        return None

    for n, monitor in enumerate(win32api.EnumDisplayMonitors()):
        device = str(win32api.GetMonitorInfo(monitor[0]).get('Device', '')).upper()
        if device in wanted:
            return n

    logger.warning(f'VDD display {sorted(wanted)} not found in EnumDisplayMonitors')
    return None


def vdd_auto_start(config, resolution=(720, 1280)):
    """
    按 config.Vdd_VddType 启用虚拟屏，并根据任务客户区设置横竖方向。

    MttVDD 分支 = 内置脚本启用、解析屏幕序号并按需旋转；
    ParsecVDD 分支 = 拉起或接管 ParsecDisplay，竖向任务确保 1080x1920，
    横向任务确保 1920x1080。缺省分辨率保持普通任务的竖屏行为。

    Args:
        config (NikkeConfig):
        resolution (tuple): 当前任务所需的游戏客户区宽高，用于确定屏幕方向

    Returns:
        int | None: 屏幕在 EnumDisplayMonitors 中的下标，解析失败返回 None
    """
    if _vdd_type(config) == 'parsecvdd':
        from module.device.win import parsec_vdd

        return parsec_vdd.ensure_screen(resolution)

    baseline = _mttvdd_auto_start()
    try:
        if baseline is not None:
            wait_vdd_monitor(baseline)
        screen_n = find_screen_n()
        if screen_n is not None:
            _mttvdd_ensure_orientation(screen_n, resolution)
        return screen_n
    except Exception:
        if baseline is not None:
            try:
                _mttvdd_auto_stop()
            except Exception as e:
                logger.warning(f'Failed to roll back MttVDD startup: {e}')
        raise


def vdd_auto_stop(config):
    """任务结束后按 config.Vdd_VddType 分发停止逻辑"""
    if _vdd_type(config) == 'parsecvdd':
        from module.device.win import parsec_vdd

        parsec_vdd.auto_stop()
        return

    _mttvdd_auto_stop()


def wait_vdd_removed(config, timeout=8.0):
    """等待自动管理的 VDD 退场并确认其余显示模式、位置和工作区已稳定。

    解析显示目标可识别复制模式中的 Parsec 屏。拓扑切换期间的查询错误会重试，
    无 VDD 的显示模式和工作区须连续稳定一秒，给 Shell 留出重建任务栏的时间。
    """
    import pywintypes
    import win32api

    from module.device.win import display_config, parsec_vdd

    is_parsec = _vdd_type(config) == 'parsecvdd'
    deadline = time.monotonic() + timeout
    previous = None
    unchanged_since = None
    while time.monotonic() < deadline:
        current = None
        try:
            displays = display_config.active_displays()
            vdd_active = (
                any(parsec_vdd.DISPLAY_DEVICE_MARKER in display['target'] for display in displays)
                if is_parsec else bool(_mttvdd_active_devices())
            )
            if displays and not vdd_active:
                modes = frozenset(
                    (d['target'], d['position'], d['size'], d['rotation'], d['refresh']) for d in displays
                )
                monitors = [win32api.GetMonitorInfo(monitor[0]) for monitor in win32api.EnumDisplayMonitors()]
                if monitors:
                    current = (modes, frozenset((m['Device'], m['Monitor'], m['Work']) for m in monitors))
        except (OSError, pywintypes.error):
            # 显示目标可能在枚举和读取之间被移除，此轮不能用于判定稳定。
            pass
        now = time.monotonic()
        if current != previous:
            unchanged_since = now if current is not None else None
        elif unchanged_since is not None and now - unchanged_since >= 1.0:
            return True
        previous = current
        time.sleep(0.2)
    return False


def vdd_find_screen_n(config):
    """
    只解析虚拟屏序号，不触发启停。

    用于 VddScreen=true 但 VddAutoManage=false 的场景：用户自行常驻开着
    虚拟屏，NKAS 只需要定位它在 EnumDisplayMonitors 中的下标。

    Returns:
        int | None: 解析失败返回 None
    """
    if _vdd_type(config) == 'parsecvdd':
        from module.device.win import parsec_vdd

        return parsec_vdd.find_screen_n()

    return find_screen_n()


def _vdd_type(config):
    """读取 VddType 并归一化，缺省按默认值 parsecvdd 处理"""
    value = getattr(config, 'Vdd_VddType', None)
    return str(value or 'parsecvdd').lower()
