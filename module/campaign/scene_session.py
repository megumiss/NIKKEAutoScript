"""推图共享输入代理、战斗按钮操作与基础/场景会话实现。"""

import sys
import time
from pathlib import Path

import cv2
import numpy as np

from module.campaign.report import BATTLE_STATES, label, points_text
from module.campaign.trace import CampaignTrace
from module.campaign.vision import battle
from module.campaign.vision.frame import CLIENT_H, CLIENT_W
from module.campaign.vision.red_circle import find_red_circles
from module.campaign.window import CampaignWindow, WindowChanged
from module.config.config import TaskEnd
from module.logger import logger

QUICK_BATTLE_POINT = (1014, 842)
ENTER_BATTLE_POINT = (1014, 916)
ENTRY_CLOSE_POINT = (1147, 513)
DEFEAT_BACK_POINT = (73, 908)
DEFEAT_RETRY_POINT = (1688, 926)
# 横屏红圈的瞄准偏移尚未标定，默认使用检测圆心；不要套用竖屏的压缩与纵向补偿公式。
RED_CIRCLE_OFFSET = (0., 0.)
RED_CIRCLE_HOLD_SECONDS = 1.
# 每个按钮自己的最短点击间隔（秒），与仓库 appear_then_click 的 interval 同义：一次点击没生效时，
# 间隔内的轮询不再重复点。数值照仓库的战斗循环取（进入战斗／快速战斗 2~5 秒、结算 1 秒、自动射击 5 秒）。
ENTRY_TAP_INTERVAL = 2.
SETTLE_TAP_INTERVAL = 1.
AUTO_TAP_INTERVAL = 5.
BURST_TAP_INTERVAL = 0.5
# 自动射击与爆发各自连续这么多帧可靠关闭才点，同一场每个开关最多点一次。实机里 AUTO 按钮
# 叠在场景上、HUD 会淡出或整体挪动，单帧判据偶尔会把开着的读成关着；照单帧就点，那一下正好
# 把自动射击关掉（开与关是同一个按钮），战斗会被拖长甚至打输。
AUTO_CONFIRM_FRAMES = 2
# 定时续期设备 stuck_timer 的间隔（秒）：必须明显小于设备默认 60s 卡死阈值，防止长战斗/重试误抛 Wait too long。
STUCK_REFRESH_SECONDS = 25.0


class CampaignInput:
    """生产驱动代理：每次新手势先校验安全条件，成功发送后统计，释放操作不受停止限制。

    驱动失败、编码后取消或失焦均不能增加成功操作次数。
    """

    def __init__(self, session, handler):
        """只保存代理关系，不取得新驱动；驱动仍由任务调度器管理。"""
        self.session, self.handler = session, handler

    def __getattr__(self, name):
        """仅包装产生输入的方法；mouse_up 直通，保证取消后仍能释放已按下鼠标。"""
        value = getattr(self.handler, name)
        if name not in ('mouse_click', 'mouse_swipe', 'mouse_down', 'mouse_move', 'mouse_scroll', 'press_mouse_click'):
            return value

        def send(*args, **kwargs):
            """发送前校验窗口与停止信号，成功后统计；驱动失败立即停止，不算作成功输入。"""
            self.session.before_input()
            action = dict(method=name, args=args, kwargs=kwargs, coordinate_space='screen',
                          client_origin=self.session.win.origin)
            self.session.record('input_before', field=self.session.trace.last_field, force=True, action=action)
            # 编码与写盘期间也可能失焦或收到取消；发给驱动前再次校验。
            self.session.check()
            result = value(*args, **kwargs)
            if getattr(self.handler, '_failures', 0):
                raise WindowChanged(f'鼠标操作 {name} 发送失败。')
            self.session.count_input()
            self.session.trace.after_input(action=action, inputs=self.session.inputs)
            return result

        return send


class CampaignBattleActions:
    """复用横屏战斗按钮与防抖，剧情点击统一委托任务上层场景控制器。"""

    def battle_step(self, close_entry=False, *, field=None, state=None):
        """战斗接管的一步：截一帧（或复用已识别帧），按优先级最多点一个按钮并返回识别结果。

        优先级与点法照仓库里已经跑熟的战斗循环（module/daemon/semi_combat.py、module/event/challenge.py）：
        准备弹窗（关掉／快速战斗／进入战斗）、结算及升级附加页（点继续）、剧情（点 SKIP）、
        战斗中（EX 关优先点击已充能爆裂，其次处理红圈，没有红圈且 AUTO 关着才点 AUTO）；
        每一拍只点一个按钮，认不出画面就什么都不点——加载与过场本来就没有按钮，硬猜只会点错。
        close_entry 用于战败返回之后：再看到准备弹窗只能关掉，不能又进一次战斗。
        调用方已获取当前帧与 battle_state 时可直接透传 field 与 state，避免同帧重复截图与二次匹配。
        """
        self.check()
        if field is None:
            field = self.win.client()
        if state is None:
            state = battle.battle_state(field)
        self.record('battle_state', state=state)
        kind, scores = state['state'], state.get('scores')
        if kind in ('unknown', 'field', 'entry') and hasattr(self, 'raise_if_nonfield'):
            self.raise_if_nonfield(field, known_only=True)
        quick = battle.value_text(state.get('quick_ratio'))
        if kind != 'battle':
            self.auto_off_frames = {key: 0 for key in battle.AUTO_CONTROLS}
            self.auto_last_points.clear()
        if kind not in ('battle', 'unknown', 'story'):
            # 一场战斗从准备弹窗开始；战败重打的下一场没有弹窗，所以结算与回野外也要重置额度。
            # 剧情或加载不能证明新一场战斗开始，不能恢复 AUTO 切换额度。
            self.auto_taps = {key: 0 for key in battle.AUTO_CONTROLS}
            self.auto_skip_logged.clear()
        if kind in ('victory', 'continue', 'field'):
            self.in_ex_battle = False
        if kind == 'entry':
            is_ex = battle.ex_stage(field)
            clear_side_stages = getattr(
                getattr(self, 'state', None),
                'clear_side_stages',
                getattr(getattr(self, 'owner', None), 'clear_side_stages', False),
            )
            if is_ex and not clear_side_stages:
                self.in_ex_battle = False
                self.popup(field)
                return state
            if close_entry:
                self.in_ex_battle = False
                if self.tap(ENTRY_CLOSE_POINT, SETTLE_TAP_INTERVAL):
                    logger.info(f"战斗弹窗再次出现（弹窗按钮命中度 {battle.score_text(scores, 'entry')}，"
                                f"按钮橙色占比 {quick}）：已点击关闭，等待返回野外。")
            elif state['quick']:
                self.in_ex_battle = False
                if self.tap(QUICK_BATTLE_POINT, ENTRY_TAP_INTERVAL):
                    logger.info(f"快速战斗可用：已点击快速战斗（弹窗按钮命中度 {battle.score_text(scores, 'entry')}，"
                                f"按钮橙色占比 {quick}）。")
            else:
                self.in_ex_battle = is_ex
                if self.tap(ENTER_BATTLE_POINT, ENTRY_TAP_INTERVAL):
                    logger.info(f"快速战斗不可用：已点击进入战斗（弹窗按钮命中度 {battle.score_text(scores, 'entry')}，"
                                f"按钮橙色占比 {quick}）。")
        elif kind == 'battle':
            if getattr(self, 'in_ex_battle', False) and self.handle_auto_burst(field):
                self.auto_off_frames = {key: 0 for key in battle.AUTO_CONTROLS}
                self.auto_last_points.clear()
            elif self.handle_red_circles(field):
                self.auto_off_frames = {key: 0 for key in battle.AUTO_CONTROLS}
                self.auto_last_points.clear()
            else:
                self.handle_auto(state)
        elif kind == 'story':
            controller = self.owner.scene_controller
            controller.handle_story(
                field,
                skip_result=((scores or {}).get('story_skip', 0.), state.get('skip_point')),
            )
            if hasattr(self, 'observer'):
                self.observer.reset_tracking()
        elif (kind in ('victory', 'continue') and state.get('continue_point') is not None
              and (scores or {}).get('continue', 0.) >= battle.CONTINUE_THRESHOLD):
            point = tuple(state['continue_point'])
            if self.tap(point, SETTLE_TAP_INTERVAL):
                logger.info(f"战斗结算：{label(BATTLE_STATES, kind)}，已点击 END_FIGHTING 提示"
                            f"（命中度 {battle.score_text(scores, 'continue')}，客户区落点 {points_text(point)}）。")
        return state

    def handle_auto_burst(self, field):
        """直接点击当前最上方的爆裂角色卡，同一位置 0.5 秒内不重复点击。

        每拍最多点击一张角色卡；返回是否实际发送了点击，供战斗拍保证爆裂、红圈与 AUTO
        切换不会同时操作。角色卡是否可用完全由当帧 ROI 判定，不累计跨帧状态。
        """
        points = battle.ready_burst_points(field)
        if not points:
            return False
        point = points[0]
        if not self.tap(point, BURST_TAP_INTERVAL):
            return False
        logger.info(f'检测到可点击爆裂角色卡，已点击 {point}。')
        return True

    def handle_auto(self, state):
        """分别开启自动射击与爆发，只点击连续两帧可靠关闭且落点稳定的当前按钮中心。

        沿用半自动战斗的关闭模板与 5 秒防抖，同一场每个开关最多点击一次、每帧最多一个。
        未定位、颜色未知、已开启或按钮中心变化超过 15 客户区像素都会中断连续关闭计数。
        """
        controls = state.get('auto_controls') or {}
        for key in battle.AUTO_CONTROLS:
            control = controls.get(key) or {}
            point = control.get('point')
            if control.get('status') != 'off' or point is None:
                self.auto_off_frames[key] = 0
                self.auto_last_points.pop(key, None)
                continue
            previous = self.auto_last_points.get(key)
            if previous is None or np.linalg.norm(np.asarray(point) - previous) > 15:
                self.auto_off_frames[key] = 0
            self.auto_off_frames[key] += 1
            self.auto_last_points[key] = point
        for key in battle.AUTO_CONTROLS:
            count = self.auto_off_frames[key]
            if not count:
                continue
            control = controls[key]
            name = '自动射击' if key == 'shoot' else '自动爆发'
            if self.auto_taps[key]:
                if key not in self.auto_skip_logged:
                    self.auto_skip_logged.add(key)
                    logger.warning(f'{name}仍为关闭状态；已达到本场单次点击上限，不重复切换。')
                continue
            if count < AUTO_CONFIRM_FRAMES:
                continue
            point = tuple(control['point'])
            if not self.tap(point, AUTO_TAP_INTERVAL):
                continue
            self.auto_taps[key] += 1
            logger.info(f'{name}关闭状态已确认（连续 {count} 帧，模板 {control["score"]:.3f}，'
                        f'图标橙色占比 {control["orange_ratio"]:.3f}），已点击开启，客户区落点 {point}。')
            return

    def tap(self, point, interval=0.):
        """按客户区坐标点一次界面按钮，带按点位独立的防抖间隔并返回是否实际发送。"""
        key = tuple(point)
        now = time.monotonic()
        if interval and now - self.tap_times.get(key, 0.) < interval:
            return False
        self.click_client(point)
        self.tap_times[key] = now
        return True

    def hold_client(self, point, duration):
        """在有效客户区坐标按住鼠标指定秒数，窗口、停止与留档均走 CampaignInput。"""
        point = np.asarray(point, float)
        if point.shape != (2,) or not np.isfinite(point).all() or not (0 <= point[0] < CLIENT_W and 0 <= point[1] < CLIENT_H):
            raise ValueError('长按位置越界或不是有效坐标。')
        origin = self.win.origin or self.win.client_origin()
        if origin is None:
            self.check()
            origin = self.win.origin
        self.win.handler.press_mouse_click(origin[0] + round(point[0]), origin[1] + round(point[1]), duration)

    def handle_red_circles(self, field):
        """检测战斗中的红黄同心圈，并按横屏偏移长按瞄准；未启用或未检出时返回 False。"""
        if not self.owner.config.Optimization_AutoRedCircle:
            return False
        circles = find_red_circles(cv2.cvtColor(field, cv2.COLOR_BGR2RGB))
        if not circles:
            return False
        center = np.asarray(circles[0], float)
        point = center + RED_CIRCLE_OFFSET
        self.hold_client(point, RED_CIRCLE_HOLD_SECONDS)
        logger.info(f"战斗红圈：检测圆心 {points_text(center)}，长按落点 {points_text(point)}，"
                    f"偏移 {points_text(RED_CIRCLE_OFFSET)}，持续 {RED_CIRCLE_HOLD_SECONDS:.1f} 秒。")
        return True


class CampaignBaseSession(CampaignBattleActions):
    """场景会话与章节推图会话的公共基类，统一窗口检查、输入代理、防卡死续期与留档收尾。"""

    def __init__(self, owner, trace_root: Path, trace_meta: dict):
        self.owner = owner
        command = str(getattr(getattr(owner.config, 'task', None), 'command', '') or '')
        debug_key = (
            'CampaignCollectibleSettings_DebugMode'
            if command in ('AutoMainCollectible', 'auto_main_collectible')
            else 'CampaignSettings_DebugMode'
        )
        self.debug_mode = getattr(owner.config, debug_key, False)
        self.trace = CampaignTrace(trace_root, trace_meta)
        self.win = CampaignWindow(owner)
        self.win.trace = self.trace
        self.win.stop_check = self.check_stop
        self.raw_handler = self.win.handler
        self.handler = CampaignInput(self, self.raw_handler) if self.raw_handler is not None else None
        self.win.handler = self.handler
        self.inputs = 0
        self.tap_times = {}
        self.auto_taps = {key: 0 for key in battle.AUTO_CONTROLS}
        self.auto_off_frames = {key: 0 for key in battle.AUTO_CONTROLS}
        self.auto_skip_logged = set()
        self.auto_last_points = {}
        self.in_ex_battle = False
        self._stuck_clear_at = time.monotonic() + STUCK_REFRESH_SECONDS

    def check_stop(self):
        """响应任务停止信号，立即可中断等待与输入。"""
        event = self.owner.config.stop_event
        if event is not None and event.is_set():
            raise TaskEnd

    def check(self):
        """核对窗口几何、前台与停止信号，并定时续期设备 stuck_timer 防止长流程误报卡死。"""
        self.check_stop()
        self.win.check()
        now = time.monotonic()
        if now >= self._stuck_clear_at:
            self.owner.device.stuck_record_clear()
            self._stuck_clear_at = now + STUCK_REFRESH_SECONDS

    def before_input(self):
        """发送鼠标输入前的统一安全闸门。"""
        self.check()

    def count_input(self):
        """仅在驱动成功发送后累计一次有效操作。"""
        self.inputs += 1

    def _validate_client_point(self, px: float, py: float):
        """校验客户区坐标有限且位于 1776×999 边界内，防止异常坐标误点窗口外区域。"""
        if not (np.isfinite(px) and np.isfinite(py) and 0 <= px < CLIENT_W and 0 <= py < CLIENT_H):
            raise ValueError(f'客户区坐标越界或无效：({px}, {py})。')

    def click_client(self, cx, cy=None):
        """发送客户区点击；兼容 `(cx, cy)` 两参数与 `(point,)` 单元组两种调用方式。"""
        if cy is None:
            px, py = float(cx[0]), float(cx[1])
        else:
            px, py = float(cx), float(cy)
        self._validate_client_point(px, py)
        if self.handler is not None:
            origin = self.win.origin or self.win.client_origin()
            if origin is None:
                self.before_input()
                origin = self.win.origin
            self.handler.mouse_click(int(round(origin[0] + px)), int(round(origin[1] + py)))
        else:
            self.before_input()
            self.owner.device.click_xy(int(round(px)), int(round(py)))

    def scroll_client(self, point, count: int, direction: int):
        """把鼠标移到客户区指定位置并滚动滚轮，输入校验与留档沿用 CampaignInput。

        direction 与桌面输入层一致：正数向上滚动查看更小章节，负数向下滚动查看更大章节。
        count 必须为正整数，坐标限定在 1776×999 客户区内。
        """
        x, y = float(point[0]), float(point[1])
        self._validate_client_point(x, y)
        count = int(count)
        if count <= 0 or direction not in (-1, 1):
            raise ValueError('滚轮次数必须为正整数，方向只能为 -1 或 1。')
        if self.handler is not None:
            origin = self.win.origin or self.win.client_origin()
            if origin is None:
                self.before_input()
                origin = self.win.origin
            screen_point = (int(round(origin[0] + x)), int(round(origin[1] + y)))
            self.handler.mouse_move(*screen_point)
            self.handler.mouse_scroll(count, direction=direction)
            return
        self.before_input()
        origin = self.win.origin or self.win.client_origin()
        if origin is None:
            raise WindowChanged('滚轮操作需要有效游戏窗口原点。')
        self.owner.device.mouse_move(int(round(origin[0] + x)), int(round(origin[1] + y)))
        self.owner.device.mouse_scroll(count, direction=direction)

    def drag_client(self, p1, p2, speed: float = 1.2):
        """发送客户区拖拽；经由 CampaignInput 统一完成窗口校验与操作留档。"""
        x1, y1 = float(p1[0]), float(p1[1])
        x2, y2 = float(p2[0]), float(p2[1])
        self._validate_client_point(x1, y1)
        self._validate_client_point(x2, y2)
        if self.handler is not None:
            origin = self.win.origin or self.win.client_origin()
            if origin is None:
                self.before_input()
                origin = self.win.origin
            s1 = (int(round(origin[0] + x1)), int(round(origin[1] + y1)))
            s2 = (int(round(origin[0] + x2)), int(round(origin[1] + y2)))
            self.handler.mouse_swipe(s1, s2, speed=speed)
        else:
            self.before_input()
            self.owner.device.drag_xy((int(round(x1)), int(round(y1))), (int(round(x2)), int(round(y2))))

    def pause(self, seconds: float):
        """按短间隔轮询停止与窗口状态的可中断等待。"""
        deadline = time.monotonic() + float(seconds)
        while True:
            self.check_stop()
            rem = deadline - time.monotonic()
            if rem <= 0:
                return
            time.sleep(min(0.15, rem))

    def record(self, event: str, field=None, force: bool = False, **details):
        """将当前帧与事件元数据写入会话留档。"""
        self.trace.record(event, field=field, force=force, inputs=self.inputs, **details)

    def close(self):
        """释放鼠标按键、写入最终留档与异常信息，并清理窗口原点缓存。"""
        error = sys.exc_info()[1]
        try:
            if self.raw_handler is not None:
                self.raw_handler.mouse_up()
        finally:
            self.trace.finish(error=error, inputs=self.inputs)
            self.win.close()


class CampaignSceneSession(CampaignBaseSession):
    """仅绑定客户区与输入驱动的章节无关场景会话，用于主页、方舟、剧情、章节列表与换章接管。"""

    def __init__(self, owner):
        """创建章节无关窗口与独立场景留档；start 时才校验驱动、窗口和前台。"""
        super().__init__(
            owner,
            Path(__file__).resolve().parents[2] / 'log/campaign/scenes/runs',
            dict(
                instance=getattr(owner.config, 'config_name', None),
                task=owner.config.task.command,
                client_size=[CLIENT_W, CLIENT_H],
                purpose='scene',
            ),
        )

    def start(self):
        """校验已有驱动与受控窗口，不要求章节角标、地图或小队可见。"""
        self.check_stop()
        if self.debug_mode:
            self.trace.start()
        if self.win.handler is None or not self.win.focus():
            raise WindowChanged('场景接管需要有效游戏窗口及已连接的鼠标操作通道。')
        self.check()

    def popup(self, field):
        """启动时没有敌人归属，只关闭可靠识别的 EX 准备弹窗，不进入或猜测其地图位置。"""
        if battle.ex_stage(field):
            self.tap(ENTRY_CLOSE_POINT, SETTLE_TAP_INTERVAL)
