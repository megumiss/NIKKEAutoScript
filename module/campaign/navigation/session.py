"""生产会话与实验会话共享的镜头规划、停稳及视图收尾。"""

import numpy as np


class NavigationSession:
    """复用移动实现，只要求调用方提供 win、localizer、emit 与 preview。"""

    def plan(self, observation, target, enemy_assist=False, enemy_kind='normal'):
        """道路只检查连通性；平面地图走紧凑小地图闭环规划。

        用道路路径验证小队到 target 的连通性，并发布剩余道路长度。
        返回客户区落点；规划可能平移镜头，小队移动点击仍由 move 执行。
        enemy_assist 只由已确认的敌人目标启用；普通到点、收集品与附近试点默认不用脚圈替换落点。
        enemy_kind 保留普通／Boss 身份，仅限制脚圈对应关系，不改变道路连通性。
        """
        click, _ = self.plan_road_click(observation, target, enemy_assist, enemy_kind)
        return click

    def plan_road_click(self, observation, target, enemy_assist, enemy_kind, step_distance=None):
        """返回本段客户区点击和对应的底图落点。

        step_distance 以底图像素计，包含从实测小队位置到首个道路网格点的距离。
        在步长内选中原目标之前的网格点时使用中继落点并停用脚圈辅助。
        未设置步长或找不到符合条件的中继点时，沿用原目标和传入的脚圈辅助选项。
        """
        from module.campaign.navigation.camera_navigation import plan_world_move_compact

        position = np.asarray(observation['position'], float)
        target = np.asarray(target, float)
        _, path = self.localizer.route(position, target)
        lengths = np.linalg.norm(np.diff(path, axis=0), axis=1)
        self.emit(road_remaining=float(lengths.sum()))
        if step_distance is not None:
            distances = np.linalg.norm(path[0] - position) + np.r_[0., np.cumsum(lengths)]
            index = int(np.searchsorted(distances, step_distance, side='right')) - 1
            if 0 <= index < len(path) - 1:
                target = path[index]
                enemy_assist = False
                self.emit(road_waypoint=target.tolist(), message=f'沿道路分段接近敌人，本段 {distances[index]:.0f} 地图像素')
        options = {'enemy_kind': enemy_kind} if enemy_kind != 'normal' else {}
        click = plan_world_move_compact(self, observation, target, enemy_assist=enemy_assist, **options)
        return click, target

    def wait_stopped(self):
        """等待紧凑小地图道路连续四帧稳定，返回最后一帧客户区图像。

        停稳不依赖小队圆环，返回帧供调用方独立定位；超时和身份异常阻止追加移动输入。
        """
        from module.campaign.navigation.camera_navigation import wait_for_squad

        return wait_for_squad(self)

    def finish_view(self):
        """返回紧凑小地图并保存终点，保留人工复核的画面。

        把小地图恢复为紧凑状态，再通过 preview 保存终点客户区图像。
        用于到达或需要复核的终态，截图本身不构成拾取成功或战斗完成的证据。
        """
        from module.campaign.navigation import controls as goto

        goto.map_close(self.win)
        self.preview(goto.capture_client(self.win))
