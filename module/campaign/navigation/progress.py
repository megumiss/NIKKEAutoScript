"""依据冻结道路与目标检查真实移动的路线进展，不把镜头变化或观测次数当作推进。"""

import cv2
import numpy as np

from module.campaign.map.map_state import GRID
from module.campaign.navigation.controls import SQUAD_REACH
from module.campaign.navigation.ex_bypass import BypassRoad, segment_clear
from module.campaign.navigation.pathfinding import NoConnectedRoad
from module.campaign.route_planning import ADVANCE_DISTANCE, route_path
from module.campaign.run_state import MAX_FAILURES


class NavigationStalled(RuntimeError):
    """同一目标连续真实移动未取得可靠路线进展，交执行层停止或按邻近光幕标注推定封锁。"""


def continues_toward_destination(cut, start, observed_waypoint, position, destination):
    """比较出发、经过路点和停稳位置的剩余路程，确认通过后继续朝原目的地推进。

    通过路点已由移动中的实测帧确认。这里的寻路结果仅用来比较距离。
    """
    before = route_path(cut, start, destination)
    at_waypoint = route_path(cut, observed_waypoint, destination)
    after = route_path(cut, position, destination)
    if before is None or at_waypoint is None or after is None:
        return False
    return bool(before[1][-1] - after[1][-1] > SQUAD_REACH and at_waypoint[1][-1] - after[1][-1] > GRID)


class MovementProgress:
    """按稳定目标保留路线历史最优值与连续无进展次数，普通重规划及 EX 中断不清空。

    坐标和路程使用底图像素。普通与绕行阶段比较冻结目标在同一道路上的剩余路程；
    从 EX 圆内退出时比较冻结退出路点，并允许确认离开避让区且接上安全道路作为阶段完成。
    有效缩短使用现有 SQUAD_REACH 到点容差，不以任意位移或单帧目标标记漂移续期。
    执行层新增推定光幕且路网实际变化时，可显式为当前目标重建基准；同一光幕的续期仅一次。
    """

    def __init__(self, target, *, destination=None):
        """冻结执行路点和可选的最终目的地（标识、地图位置），避免用后来选中的目标证明通过。"""
        self.target = np.asarray(target, float).copy()
        if self.target.shape != (2,) or not np.isfinite(self.target).all():
            raise ValueError('路线进展目标必须是有限二维地图坐标。')
        self.road = None
        self.safe_road = None
        self.checkpoint = None
        self.exit_circles = []
        self.circles = []
        self.last_result = None
        self.best_remaining = None
        self.pending = False
        self.failures = 0
        self.destination = destination
        self.planned_start = None
        self.sent_start = None
        self.observed_waypoint = None

    @staticmethod
    def remaining(road, position, target):
        """返回含起终点吸附距离的真实道路路程，无路可走时不以直线距离代替。"""
        _, path = BypassRoad(road).route(position, target)
        return float(np.linalg.norm(np.asarray(position) - path[0])
                     + np.linalg.norm(np.diff(path, axis=0), axis=1).sum()
                     + np.linalg.norm(path[-1] - target))

    def prepare(self, road, position, waypoint, obstacles=()):
        """为下一次移动准备比较基准，重新计算的路点不替换尚未完成的同路网基准。

        EX 避让道路排除所有避让圆；小队在圆内时仅退出路段使用原道路，后续必须接上安全路网。
        仅路网或退出阶段真实变化时重建基准，不清空失败次数。纯规划不会产生一次进展判定。
        新基准路程计算成功后才写入道路及检查点；寻路失败保留原基准，不能留下缺少路程的半初始化状态。
        """
        if self.failures >= MAX_FAILURES:
            raise NavigationStalled(f'同一目标连续 {self.failures} 次移动未取得可靠路线进展。')
        position = np.asarray(position, float)
        circles = [(np.asarray(item['position'], float), float(item['radius'])) for item in obstacles]
        inside = [(point, radius) for point, radius in circles
                  if np.linalg.norm(position - point) <= radius + 1]
        safe = np.asarray(road, np.uint8).copy()
        for point, radius in circles:
            cv2.circle(safe, tuple(np.rint(point).astype(int)), int(np.ceil(radius)), 0, -1)
        metric_road = np.asarray(road, np.uint8) if inside else safe
        changed = (self.road is None or self.best_remaining is None or bool(inside) != bool(self.exit_circles)
                   or not np.array_equal(metric_road, self.road)
                   or not np.array_equal(safe, self.safe_road))
        if changed:
            checkpoint = np.asarray(waypoint if inside else self.target, float).copy()
            remaining = self.remaining(metric_road, position, checkpoint)
            self.road = metric_road.copy() if inside else safe
            self.safe_road = safe
            self.exit_circles = inside
            self.circles = circles
            self.checkpoint = checkpoint
            self.best_remaining = remaining
            # 新的路网或绕行阶段不能复用上一条实际移动的经过证据，即使新计划尚未发送。
            self.sent_start = None
            self.observed_waypoint = None
        self.planned_start = position.copy() if self.destination is not None and not circles else None

    def replan_after_barrier(self, road):
        """新增推定光幕实际改变路网后允许当前目标重新规划，不把目标记为完成。

        仅由执行层成功登记新封锁后调用；道路与冻结基准相同或尚无基准时返回 False。
        保留目标坐标和上次失败证据，仅清除本目标的连续失败计数并令下次 prepare 重建
        路程基准；其他目标历史不变。同一光幕每章只允许推定一次，由状态层限制续期。
        """
        if self.road is None or np.array_equal(self.road, road):
            return False
        self.road = None
        self.pending = False
        self.failures = 0
        return True

    def sent(self):
        """成功发送与当前规划匹配的地面点击后，允许下一次可靠停稳定位检查一次进展。"""
        self.pending = self.road is not None
        self.sent_start = self.planned_start
        self.observed_waypoint = None

    def observe_waypoint(self, position):
        """用地面点击后的真实小队帧确认经过路点附近，拒绝沿另一侧道路靠近的坐标。"""
        if not self.pending or self.sent_start is None:
            return False
        position = np.asarray(position, float)
        if (self.observed_waypoint is None and position.shape == (2,) and np.isfinite(position).all()
                and np.linalg.norm(position - self.sent_start) > SQUAD_REACH
                and np.linalg.norm(position - self.target) <= SQUAD_REACH
                and segment_clear(self.road, position, self.target)):
            self.observed_waypoint = position.copy()
        return self.observed_waypoint is not None

    def interrupt(self):
        """实际弹窗中断尚未走完的路段，不把途中位置记失败，也不清空已有失败历史。"""
        self.pending = False

    def observe(self, position, *, current_cut=None, destination=None):
        """消费一次已发送移动的可靠停稳位置，返回阶段、剩余路程及连续无进展次数。

        缩短必须优于历史最优值超过到点容差，来回走和小幅定位抖动不能反复刷新。
        已在目标到点范围内的有限触发试点交给原试点上限管理，不假装取得路线推进。
        达到既有 MAX_FAILURES 上限抛 NavigationStalled，拒绝下一次移动。
        尚未建立有效基准时明确报错，不把缺少历史路程当作一次推进或执行空值运算。
        越过路点须有移动中实测帧，而且当前道路和最终目的地与派发时一致。
        """
        if not self.pending:
            return None
        if self.best_remaining is None or not np.isfinite(self.best_remaining) or self.checkpoint is None:
            raise ValueError('移动路线进展缺少有效基准，不能检查停稳位置。')
        self.pending = False
        position = np.asarray(position, float)
        previous = self.best_remaining
        try:
            remaining = self.remaining(self.road, position, self.checkpoint)
        except (NoConnectedRoad, ValueError):
            remaining = None
        exited = False
        if self.exit_circles and all(np.linalg.norm(position - point) > radius + 1
                                     for point, radius in self.circles):
            try:
                self.remaining(self.safe_road, position, self.target)
            except (NoConnectedRoad, ValueError):
                pass
            else:
                exited = True
        passed = (
            self.observed_waypoint is not None and destination is not None and self.destination == destination
            and remaining is not None and SQUAD_REACH < remaining <= ADVANCE_DISTANCE and current_cut is not None
            and np.array_equal(current_cut.road, self.road)
            and continues_toward_destination(
                current_cut, self.sent_start, self.observed_waypoint, position, destination[1])
        )
        progressed = (passed or exited or (remaining is not None and previous - remaining > SQUAD_REACH)
                      or (remaining is not None and remaining <= SQUAD_REACH < previous))
        if progressed:
            self.failures = 0
            if remaining is not None:
                self.best_remaining = min(previous, remaining) if passed else remaining
        elif previous > SQUAD_REACH or remaining is None or remaining > SQUAD_REACH:
            self.failures += 1
        result = dict(stage='ex_exit' if self.exit_circles else 'route', progressed=progressed,
                      exited=exited, checkpoint=self.checkpoint.tolist(), position=position.tolist(),
                      previous_remaining=round(previous, 1),
                      remaining=None if remaining is None else round(remaining, 1), failures=self.failures)
        if passed:
            result['passed_waypoint'] = True
        self.last_result = result
        if self.failures >= MAX_FAILURES:
            raise NavigationStalled(f'同一目标连续 {self.failures} 次移动未取得可靠路线进展；'
                                    f'阶段 {result["stage"]}，剩余路程 {result["remaining"]} 地图像素。')
        return result
