"""共享有限移动闭环：会话决定如何观测和输入，算法不创建实验窗口。"""

import time

import numpy as np

from module.logger import logger


LOCALIZATION_FAILURE_LIMIT = 3


def navigate(
    session, target, emit, max_moves=24, arrival_radius=None, required_near=3, purpose='position', elevators=None,
    enemy_kind='normal'
):
    """有限步执行并重新定位，连续三次近点观测才算到达，无进展或移动次数耗尽明确失败。

    session 提供观测、规划、输入及停稳接口，target、到达半径和位置差都使用原图像素。
    到点模式按 required_near 次连续近点观测确认；收集品和敌人模式在附近进行有限试点，耗尽后返回 needs_review。
    arrival_radius 缺省取 goto.SQUAD_REACH（圆环覆盖半径）：点击放行残差与到点判定必须同源，
    否则镜头认为已到而到点循环不认，会空转触发停滞。
    生产会话可提供 review_move_progress，在真实点击后的可信定位检查同道路历史最优路程。
    可选的 session.move_interrupt_check 在至少一次移动后的可信观测上运行；
    返回非空原因时结束导航并返回 interrupted，由调用方决定下一目标。
    每次点击后等待停稳再定位；无进展、max_moves 用尽或十分钟超时抛错，实际触发由会话异常传给入口处理。
    展开地图定位连续三轮未通过才报错；首轮失败后最多追加一次开阔道路短移，成功定位即清零失败计数。
    镜头观测提示小队位置变化时先清除旧导航缓存，再最多两次等待停稳并重新定位；
    清除不发送输入、不改变目标失败次数，不能仅清空箭头后再次复用冲突前的坐标。
    没有导航缓存的实验会话只清除箭头基准，仍保留相同重试上限和输入门禁。
    平面到点模式可传入已校验的电梯标注；入口仅作为中转，连续两次确认出口区域后继续最终目标。
    目标就是最后一段电梯出口时，确认传送即结束，不再向出口中心追加容易误差的地面移动。
    出口区域判定优先于普通步行进展检查，传送后的坐标不与入口道路的剩余路程作比较。
    敌人模式仅在原目标附近有唯一小地图标记时启用两帧脚圈辅助；一次 navigate 至多辅助直点一次，
    附近试点始终保持原落点，不复用脚圈；辅助结果不会修改目标身份或战斗归属。
    enemy_kind 为 normal 或 boss，实时位置只从同类标记吸附；Boss 不读取旧的普通敌人列表。
    """
    from module.campaign.navigation.controls import SQUAD_REACH
    from module.campaign.navigation.ex_bypass import ExBypassUnavailable
    from module.campaign.navigation.movement_feedback import (
        AnchorUnresolved,
        ClickUnconfirmed,
        SquadPositionChanged,
        TargetTriggered,
        resolve_anchor,
        wake_arrow_click,
    )
    from module.campaign.navigation.progress import NavigationStalled
    from module.campaign.noncombat import ChapterTransitionTimeout, SceneRequired
    from module.campaign.window import WindowChanged

    if purpose == 'enemy' and enemy_kind not in ('normal', 'boss'):
        raise ValueError('自动战斗目标只支持普通敌人和 Boss。')
    if arrival_radius is None:
        arrival_radius = SQUAD_REACH
    target = np.asarray(target, float)
    clicks, near, stagnant, replans = 0, 0, 0, 0
    previous = None
    probes = None
    probe_index = 0
    arrow_recoveries = 0
    ring_attempted = False
    localization_failures = 0
    localization_short_move = False
    legs, transfers = None, []
    exit_near, entry_waits, leg_start_clicks = 0, 0, 0
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        session.check()
        emit(state='locating', message='正在定位小队…', movement_clicks=clicks)
        try:
            observation = session.observe()
        except RuntimeError as exc:
            if not str(exc).startswith('展开地图定位未通过'):
                raise
            localization_failures += 1
            emit(state='locating', message=f'展开地图定位连续未通过 {localization_failures}/'
                                           f'{LOCALIZATION_FAILURE_LIMIT} 轮。',
                 localization_failures=localization_failures)
            if localization_failures >= LOCALIZATION_FAILURE_LIMIT:
                raise
            if not localization_short_move:
                localization_short_move = True
                try:
                    recovery_target = session.short_move_for_localization()
                except ValueError as recovery_error:
                    emit(message=f'定位恢复短移不可用：{recovery_error}；继续重新定位。')
                else:
                    clicks += 1
                    emit(state='moving', message='已完成定位恢复短移，停稳后再次尝试展开地图定位。',
                         movement_clicks=clicks, localization_recovery_target=recovery_target.tolist())
            previous, probes, probe_index, stagnant, near = None, None, 0, 0, 0
            continue
        localization_failures = 0
        position = np.asarray(observation['position'], float)
        if observation.get('position_kind') != 'squad' or position.shape != (2,) or not np.isfinite(position).all():
            raise RuntimeError('小队定位无效，停止移动。')
        if elevators is not None and purpose == 'position':
            from module.campaign.navigation.elevator_navigation import at_elevator_exit, plan_elevators

            if legs is None:
                legs = plan_elevators(session.localizer, elevators, position, target)
                emit(elevator_route=legs.copy(), elevator_transfers=[])
            if legs and at_elevator_exit(session.localizer, position, legs[0]):
                exit_near += 1
                emit(
                    state='verifying',
                    message=f'正在确认电梯出口（{exit_near}/2）…',
                    position=position.tolist(),
                    distance=float(np.linalg.norm(target - position)),
                    iou=observation['iou'],
                )
                if exit_near < 2:
                    session.pause(1)
                    continue
                completed = legs.pop(0)
                transfers.append(dict(completed, position=position.tolist()))
                arrived = not legs and np.allclose(target, np.asarray(completed['exit'], float))
                emit(
                    message='已确认电梯传送，到达出口。' if arrived else '已确认电梯传送，继续前往目标。',
                    elevator_transfers=transfers.copy(),
                    elevator_entry=None,
                    elevator_exit=None,
                )
                session.anchor_reference = None
                session.anchor_reference_method = None
                previous, probes, probe_index, stagnant, near = None, None, 0, 0, 0
                exit_near, entry_waits, leg_start_clicks = 0, 0, clicks
                if arrived:
                    session.finish_view()
                    return {
                        'state': 'arrived',
                        'message': '已确认电梯传送并到达出口。',
                        'movement_clicks': clicks,
                        'position': position.tolist(),
                        'distance': float(np.linalg.norm(target - position)),
                        'elevator_transfers': transfers.copy(),
                    }
                continue
            exit_near = 0
        review_progress = getattr(session, 'review_move_progress', None)
        if review_progress is not None:
            review_progress(observation)
        interrupt_check = getattr(session, 'move_interrupt_check', None)
        if clicks > 0 and callable(interrupt_check):
            interrupt_reason = interrupt_check(observation)
            if interrupt_reason:
                try:
                    session.finish_view()
                except (TargetTriggered, WindowChanged, NavigationStalled, ClickUnconfirmed,
                        SceneRequired, ChapterTransitionTimeout, ExBypassUnavailable):
                    raise
                except (RuntimeError, ValueError) as exc:
                    logger.warning(f'步行已提前中断，视野收尾失败（{exc}），返回决策层重新观测。')
                return {
                    'state': 'interrupted',
                    'reason': interrupt_reason,
                    'message': interrupt_reason,
                    'movement_clicks': clicks,
                    'position': position.tolist(),
                    'distance': float(np.linalg.norm(target - position)),
                }
        transferring = bool(legs)
        approach = target
        if transferring:
            approach = np.asarray(legs[0]['entry'], float)
        if purpose == 'enemy':
            typed = observation.get('enemy_markers_by_kind', {})
            available = typed.get(enemy_kind, observation.get('enemy_markers', []) if enemy_kind == 'normal' else [])
            markers = [
                np.asarray(p)
                for p in available
                if np.linalg.norm(np.asarray(p) - target) <= 30
            ]
            if len(markers) == 1:
                approach = markers[0]
                emit(target_marker=approach.tolist())
        distance = float(np.linalg.norm(approach - position))
        emit(
            position=position.tolist(),
            distance=float(np.linalg.norm(target - position)) if transferring else distance,
            iou=observation['iou'],
        )
        if distance <= arrival_radius and purpose == 'position' and not transferring:
            if elevators is not None:
                session.localizer.route(position, target)
            near += 1
            if near >= required_near:
                session.finish_view()
                return {
                    'state': 'arrived',
                    'message': f'已到达目标附近（连续 {required_near} 次在 {arrival_radius} 地图像素内）。',
                    'movement_clicks': clicks,
                    'position': position.tolist(),
                    'distance': distance,
                }
            emit(state='verifying', message=f'正在复核到达位置（{near}/{required_near}）…')
            session.pause(1)
            continue
        near = 0
        if transferring:
            emit(
                message='正在前往电梯入口并等待传送…',
                elevator_entry=legs[0]['entry'],
                elevator_exit=legs[0]['exit'],
                elevator_distance=distance,
            )
            if clicks - leg_start_clicks >= 3:
                raise RuntimeError('已尝试三次前往电梯入口，尚未确认传送，停止移动。')
            if distance < 2:
                entry_waits += 1
                if entry_waits > 3:
                    raise RuntimeError('已在电梯入口停稳，但未触发传送，停止移动。')
                session.pause(2)
                continue
        if previous is not None and probes is None:
            stagnant = stagnant + 1 if np.linalg.norm(position - previous) < 3 else 0
            if stagnant >= 2:
                raise RuntimeError('连续两次移动后小队几乎没有位移，停止移动。')
        if clicks >= max_moves:
            raise RuntimeError(f'已达到 {max_moves} 次移动上限，尚未到达目标。')
        emit(state='planning', message='正在自动换算道路落点…')
        try:
            if purpose != 'position' and (distance <= arrival_radius or probes is not None):
                from module.campaign.navigation.movement_feedback import probe_targets

                if probes is None:
                    probes = probe_targets(approach)
                click = None
                while probe_index < len(probes):
                    candidate = probes[probe_index]
                    probe_index += 1
                    try:
                        options = {'enemy_kind': enemy_kind} if enemy_kind != 'normal' else {}
                        click = session.plan(observation, candidate, **options)
                        break
                    except AnchorUnresolved:
                        raise
                    except ValueError as exc:
                        emit(message=f'附近落点不可用：{exc}')
                if click is None:
                    session.finish_view()
                    return dict(
                        state='needs_review',
                        message='已到目标附近，有限范围尝试后仍未确认触发，请检查现场。',
                        movement_clicks=clicks,
                        position=position.tolist(),
                        distance=distance,
                    )
                emit(state='probing', message=f'正在尝试目标附近落点（{probe_index}/{len(probes)}）…')
            else:
                # 复用紧凑定位时远目标可能尚未入屏；只开放两帧验证，不拿旧记忆补造当前标记。
                use_ring = (purpose == 'enemy' and not ring_attempted
                            and (len(markers) == 1 or (not markers and observation.get('minimap_mode') == 'compact')))
                options = {'enemy_assist': True} if use_ring else {}
                if enemy_kind != 'normal':
                    options['enemy_kind'] = enemy_kind
                click = session.plan(observation, approach, **options)
                # 一次导航至多试一次脚圈：未触发后继续原有移动，不能让附近试点反复吸到同一脚圈。
                if getattr(session, 'last_plan_enemy_ring', False) is True:
                    ring_attempted = True
        except AnchorUnresolved:
            if arrow_recoveries:
                raise
            click = wake_arrow_click(session, observation)
            session.check()
            session.move(click)
            clicks += 1
            arrow_recoveries += 1
            emit(
                state='moving',
                movement_clicks=clicks,
                arrow_recoveries=arrow_recoveries,
                click=click.tolist(),
                message='正在沿道路短移，停稳后重新识别箭头…',
            )
            session.wait_stopped()
            updated = session.observe()
            from module.campaign.navigation import controls as goto

            goto.map_close(session.win)
            field = goto.capture_client(session.win)
            session.identity(field)
            session.check_collectible(field)
            session.preview(field)
            resolve_anchor(session, field, updated, allow_scene=False)
            previous, probes, probe_index, stagnant, near = None, None, 0, 0, 0
            continue
        except SquadPositionChanged as error:
            reset_navigation = getattr(session, 'reset_navigation', None)
            if callable(reset_navigation):
                reset_navigation()
            session.anchor_reference = None
            session.anchor_reference_method = None
            replans += 1
            emit(
                state='locating',
                message='小队位置观测不一致，已清除旧导航证据，等待停稳后重新定位…',
                camera_replans=replans,
                squad_before_pan=error.before,
                squad_after_pan=error.after,
            )
            if replans > 2:
                raise RuntimeError('镜头平移后小队位置反复变化，已用尽两次重新定位机会；未追加移动点击。') from error
            previous, probes, probe_index, stagnant, near = None, None, 0, 0, 0
            session.wait_stopped()
            continue
        session.check()
        session.move(click)
        remember_click = getattr(session, 'remember_enemy_click', None)
        if callable(remember_click):
            remember_click(click, approach, is_final=purpose == 'enemy' and not transferring and probes is None)
        clicks += 1
        previous = position
        emit(state='moving', message='小队正在移动，等待停稳后重新定位…', movement_clicks=clicks, click=click.tolist())
        session.wait_stopped()
    raise RuntimeError('单次移动超过十分钟仍未到达目标，停止移动。')
