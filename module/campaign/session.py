"""纯 3D 自动推图章节会话：串联观测、状态机、NavMesh 规划、交互执行与 WebUI 快照推送。"""

from functools import lru_cache
import math
from pathlib import Path
import time
from typing import Dict, List, Optional, Sequence, Tuple

import cv2
import numpy as np

from module.base.utils import publish_preview_frame
from module.campaign.navigation.interact import (
    BattleFailed,
    activate_trigger,
    collect_item,
    engage_enemy,
    scout_target,
)
from module.campaign.navigation.navigator import Navigator
from module.campaign.navigation.recovery import ensure_localized_frame
from module.campaign.planning.planner import EX_AVOID_RADIUS, GoalPlanner, PlannedAction
from module.campaign.planning.state import WorldState
from module.campaign.report import GOAL_REASONS, LOCALIZATION, MINIMAP_MODES, label, points_text
from module.campaign.scene_session import (
    CampaignBattleActions,
    CampaignInput,
    DEFEAT_BACK_POINT,
    DEFEAT_RETRY_POINT,
    ENTRY_CLOSE_POINT,
    SETTLE_TAP_INTERVAL,
)
from module.campaign.trace import CampaignTrace
from module.campaign.vision import battle
from module.campaign.vision.observer import CampaignObserver, FrameObservation
from module.campaign.window import CampaignWindow, WindowChanged
from module.campaign.world.canvas import get_chapter_canvas
from module.campaign.world.catalog import load_chapter_world
from module.campaign.world.navmesh import NavPath, NavSegment
from module.campaign.world.schema import ChapterWorld
from module.config.config import TaskEnd
from module.logger import logger

# 调度器假死计时续期间隔（秒）：推图全程使用 3D 视觉循环，需定期续期防 GameStuckError。
# 定时续期设备 stuck_timer 的间隔（秒）：必须明显小于设备默认 60s 卡死阈值，防止长战斗/重试误抛 Wait too long
STUCK_REFRESH_SECONDS = 25.0
# 战斗轮询间隔与最长等待（秒）。battle_state 使用 ROI 后单帧 <20ms，缩短轮询间隔加快弹窗与结算响应。
BATTLE_POLL_SECONDS = 0.35
BATTLE_TIMEOUT_SECONDS = 600.0


def describe_observation(obs: FrameObservation) -> str:
    """将单帧 3D 观测压成一行客观可读日志。"""
    if obs.minimap_mode is None:
        return '小地图关闭' if obs.minimap_closed else '未检测到小地图'
    loc = obs.localization
    if loc is None:
        return f'{label(MINIMAP_MODES, obs.minimap_mode)}小地图，未执行定位'
    parts = [
        f'{label(MINIMAP_MODES, obs.minimap_mode)}小地图',
        f'定位 {label(LOCALIZATION, loc.status)}({loc.mode}, IoU={loc.iou:.3f}, prec={loc.precision:.3f}, {loc.elapsed_ms:.0f}ms)',
    ]
    if obs.squad_xyz is not None:
        parts.append(f'小队 3D {points_text(obs.squad_xyz)}')
    if obs.enemies:
        names = [e.stage_name or e.kind for e in obs.enemies]
        parts.append(f'可见敌人 {len(obs.enemies)}({", ".join(names)})')
    if obs.doors:
        d_txt = ', '.join(f'{d.game_object}:{d.state}' for d in obs.doors)
        parts.append(f'光幕[{d_txt}]')
    if obs.triggers:
        t_txt = ', '.join(f'{t.game_object}:{t.state}' for t in obs.triggers)
        parts.append(f'机关[{t_txt}]')
    return '，'.join(parts)


def _trim_nav_path_to_squad(
    path: NavPath,
    squad_xyz: Optional[Sequence[float]],
) -> Tuple[List[NavSegment], float]:
    """按小队当前 3D 位置裁剪 NavPath 已走过的前缀分段，并返回实时剩余分段与步行距离。

    使用高程加权距离定位最近步行段，防止立体交叉高架桥误匹配到不同楼层，且穿过传送门后
    会自动丢弃门前旧段；若小队偏离路径超过 15 世界单位则保留完整规划分段避免误截。
    """
    if squad_xyz is None or not path.segments:
        return list(path.segments), float(path.distance)

    sq = np.asarray(squad_xyz, dtype=np.float64)
    best_dist2 = float('inf')
    best_seg_i = -1
    best_pt_i = 0
    best_proj = sq

    for seg_i, seg in enumerate(path.segments):
        if seg.kind != 'walk' or len(seg.points) < 2:
            continue
        pts = [np.asarray(p, dtype=np.float64) for p in seg.points]
        for i in range(len(pts) - 1):
            a, b = pts[i], pts[i + 1]
            ab = b - a
            ab2 = float(np.dot(ab, ab))
            t = 0.0 if ab2 < 1e-9 else float(np.clip(np.dot(sq - a, ab) / ab2, 0.0, 1.0))
            proj = a + ab * t
            diff = sq - proj
            # 垂直高程加权，避免上下层立交桥错误吸附到异层路段
            weighted_d2 = float(diff[0] * diff[0] + diff[2] * diff[2] + 6.25 * diff[1] * diff[1])
            if weighted_d2 < best_dist2:
                best_dist2 = weighted_d2
                best_seg_i = seg_i
                best_pt_i = i
                best_proj = proj

    if best_seg_i < 0 or math.sqrt(best_dist2) > 15.0:
        return list(path.segments), float(path.distance)

    matched = path.segments[best_seg_i]
    sq_tuple = (float(sq[0]), float(sq[1]), float(sq[2]))
    proj_tuple = (float(best_proj[0]), float(best_proj[1]), float(best_proj[2]))

    walk_pts: List[Tuple[float, float, float]] = [sq_tuple]
    next_wp = np.asarray(matched.points[best_pt_i + 1], dtype=np.float64)
    if float(np.linalg.norm(sq - best_proj)) >= 0.7 and float(np.linalg.norm(best_proj - next_wp)) >= 0.4:
        walk_pts.append(proj_tuple)
    for pt in matched.points[best_pt_i + 1:]:
        if float(np.linalg.norm(np.asarray(pt, dtype=np.float64) - np.asarray(walk_pts[-1], dtype=np.float64))) >= 0.25:
            walk_pts.append(pt)
    if len(walk_pts) == 1:
        end_pt = matched.points[-1]
        if float(np.linalg.norm(np.asarray(end_pt, dtype=np.float64) - sq)) >= 0.3:
            walk_pts.append(end_pt)

    trimmed: List[NavSegment] = []
    if len(walk_pts) >= 2:
        trimmed.append(NavSegment(kind='walk', points=tuple(walk_pts)))
    trimmed.extend(path.segments[best_seg_i + 1:])

    rem_dist = 0.0
    for seg in trimmed:
        if seg.kind == 'walk' and len(seg.points) >= 2:
            for i in range(len(seg.points) - 1):
                rem_dist += float(
                    np.linalg.norm(
                        np.asarray(seg.points[i + 1], dtype=np.float64)
                        - np.asarray(seg.points[i], dtype=np.float64)
                    )
                )
    return trimmed, round(rem_dist, 1)


def _project_walk_points_2d(w2c, points_3d: Sequence[Sequence[float]]) -> List[List[float]]:
    """将 3D 步行路点投影为 2D 画布像素并折叠亚像素抖动点，始终保留起止端点。"""
    if len(points_3d) < 2:
        return []
    projected = [list(w2c(p)) for p in points_3d]
    out = [projected[0]]
    for pt in projected[1:-1]:
        if math.hypot(pt[0] - out[-1][0], pt[1] - out[-1][1]) >= 0.8:
            out.append(pt)
    last = projected[-1]
    if math.hypot(last[0] - out[-1][0], last[1] - out[-1][1]) >= 0.25 or len(out) == 1:
        out.append(last)
    return out


def _serialize_route_segments(
    w2c,
    target_id: str,
    segments: Sequence[NavSegment],
    distance: float,
) -> Optional[dict]:
    """将结构化 3D NavSegment 序列投影为前端路线载荷（保留 walk/portal 分段并兼容旧 points）。"""
    out_segs: List[dict] = []
    flat_pts: List[List[float]] = []
    uses_portal = False

    for seg in segments:
        if seg.kind == 'portal' and seg.enter_pos is not None and seg.exit_pos is not None:
            pts_2d = [list(w2c(seg.enter_pos)), list(w2c(seg.exit_pos))]
            seg_dict: Dict[str, object] = {'kind': 'portal', 'points': pts_2d}
            if seg.portal_id:
                seg_dict['portal_id'] = seg.portal_id
            out_segs.append(seg_dict)
            uses_portal = True
        else:
            pts_2d = _project_walk_points_2d(w2c, seg.points)
            if len(pts_2d) < 2:
                continue
            out_segs.append({'kind': 'walk', 'points': pts_2d})
        for pt in pts_2d:
            if not flat_pts or flat_pts[-1] != pt:
                flat_pts.append(pt)

    if not out_segs or len(flat_pts) < 2:
        return None
    return {
        'target_id': target_id,
        'points': flat_pts,
        'segments': out_segs,
        'distance': round(float(distance), 1),
        'uses_portal': uses_portal,
    }


@lru_cache(maxsize=8)
def _cached_chapter_route_base(chapter: int, difficulty: str) -> Optional[dict]:
    """按章节静态路线步骤顺序一次性计算贴合 3D NavMesh 的全章参考路线并缓存。

    模拟开局门锁与沿途机关解锁顺序，逐段区分步行与传送门跳转并投影到 2D 画布像素，
    供 WebUI 低开销叠加显示全章规划骨架，避免快照轮询时重复寻路。
    """
    world = load_chapter_world(int(chapter), str(difficulty))
    route = world.route
    if route is None or not route.steps:
        return None
    canvas = get_chapter_canvas(world.chapter)
    w2c = canvas.world_to_canvas

    open_door_ids = {d.id for d in world.doors if d.start_state == 1}
    active_portal_ids = {ps.id for ps in world.portal_sets if not ps.bind_trigger_ids}
    cur_pos = world.squad_spawners[0] if world.squad_spawners else route.steps[0].pos

    steps_out: List[dict] = []
    for step in route.steps:
        closed_doors = [d for d in world.doors if d.id not in open_door_ids]
        active_portals = [ps for ps in world.portal_sets if ps.id in active_portal_ids]
        nav_path = world.navmesh.find_path(
            cur_pos,
            step.pos,
            closed_doors=closed_doors,
            portal_pairs=active_portals,
            simplify=True,
        )
        if nav_path is None:
            # 兜底（如互斥可重复双光幕或返程刷新步骤）：放开拓扑约束仍保持严格贴合路网
            nav_path = world.navmesh.find_path(
                cur_pos,
                step.pos,
                closed_doors=(),
                portal_pairs=world.portal_sets,
                simplify=True,
            )
        segs_2d: List[dict] = []
        if nav_path is not None:
            for seg in nav_path.segments:
                if seg.kind == 'portal' and seg.enter_pos is not None and seg.exit_pos is not None:
                    segs_2d.append({
                        'kind': 'portal',
                        'points': [list(w2c(seg.enter_pos)), list(w2c(seg.exit_pos))],
                    })
                else:
                    pts_2d = _project_walk_points_2d(w2c, seg.points)
                    if len(pts_2d) >= 2:
                        segs_2d.append({'kind': 'walk', 'points': pts_2d})

        steps_out.append({
            'order': step.order,
            'zone': step.zone,
            'kind': step.kind,
            'id': step.id,
            'stage_id': step.stage_id,
            'label': step.label,
            'category': step.category,
            'position': list(w2c(step.pos)),
            'via_portal': step.via_portal,
            'segments': segs_2d,
        })
        cur_pos = step.pos

        if step.kind == 'trigger':
            for uid in step.unlocks_doors:
                if uid in world.door_by_id:
                    open_door_ids.add(uid)
                elif uid in world.portal_set_by_id:
                    active_portal_ids.add(uid)
            for did in world.doors_by_trigger.get(step.id, ()):
                open_door_ids.add(did)
            for pid in world.portals_by_trigger.get(step.id, ()):
                active_portal_ids.add(pid)

    return {'zone_count': route.zone_count, 'steps': steps_out}


def _build_chapter_route_snapshot(
    world: ChapterWorld,
    state: Optional[WorldState],
    action: Optional[PlannedAction],
) -> Optional[dict]:
    """将缓存的全章静态路线标注上当前运行进度（done / current / pending），供地图底图叠加。"""
    base = _cached_chapter_route_base(world.chapter, world.difficulty)
    if base is None:
        return None
    steps = []
    for item in base['steps']:
        is_current = False
        if action is not None and action.kind not in ('done', 'none'):
            if item['stage_id'] is not None and action.stage_id == item['stage_id']:
                is_current = True
            elif item['kind'] == 'trigger' and action.kind == 'trigger' and action.target_id == item['id']:
                is_current = True
        if is_current:
            status = 'current'
        elif state is not None:
            if item['kind'] == 'stage' and item['stage_id'] in state.stages:
                rec_st = state.stages[item['stage_id']].status
                status = 'done' if rec_st in ('cleared', 'empty') else 'pending'
            elif item['kind'] == 'trigger' and item['id'] in state.triggers:
                trec = state.triggers[item['id']]
                bound_doors = world.doors_by_trigger.get(item['id'], ())
                bound_portals = world.portals_by_trigger.get(item['id'], ())
                all_unlocked = bool(bound_doors or bound_portals) and (
                    all(state.doors[did].status == 'open' for did in bound_doors if did in state.doors)
                    and all(state.portal_sets[pid].status == 'active' for pid in bound_portals if pid in state.portal_sets)
                )
                status = 'done' if (trec.status == 'on' or all_unlocked) else 'pending'
            else:
                status = 'pending'
        else:
            status = 'pending'
        steps.append({
            'order': item['order'],
            'zone': item['zone'],
            'kind': item['kind'],
            'id': item['id'],
            'label': item['label'],
            'category': item['category'],
            'position': item['position'],
            'status': status,
            'segments': item['segments'],
        })
    return {'zone_count': base['zone_count'], 'steps': steps}


def compute_destination_preview_path(
    world: ChapterWorld,
    state: Optional[WorldState],
    obs: FrameObservation,
    action: Optional[PlannedAction],
) -> Optional[NavPath]:
    """为绕行解封动作或定点侦察动作计算后续目的地预览路径（模拟对应机关已解封）。"""
    if action is None or state is None or action.kind in ('done', 'none'):
        return None
    avoid_pts = state.alive_ex_positions()
    avoid_rad = state.ex_avoid_radius(EX_AVOID_RADIUS)

    # 1. 绕行踩机关：从机关位置出发，模拟该机关解封光幕/电梯后前往受阻目的地
    if action.destination_xyz is not None and action.target_xyz is not None and action.destination_label != action.label:
        unlock_doors = set(world.doors_by_trigger.get(action.target_id, ()))
        unlock_portals = set(world.portals_by_trigger.get(action.target_id, ()))
        if action.blocking_door_id:
            if action.blocking_door_id in world.door_by_id:
                unlock_doors.add(action.blocking_door_id)
            elif action.blocking_door_id in world.portal_set_by_id:
                unlock_portals.add(action.blocking_door_id)
        sim_closed = [d for d in state.blocking_doors() if d.id not in unlock_doors]
        sim_portals = list(state.active_portal_sets())
        active_ids = {ps.id for ps in sim_portals}
        for pid in unlock_portals:
            if pid not in active_ids and pid in world.portal_set_by_id:
                sim_portals.append(world.portal_set_by_id[pid])
        path = world.navmesh.find_path(
            action.target_xyz,
            action.destination_xyz,
            closed_doors=sim_closed,
            portal_pairs=sim_portals,
            avoid_points=avoid_pts,
            avoid_radius=avoid_rad,
            simplify=True,
        )
        if path is None:
            path = world.navmesh.find_path(
                action.target_xyz,
                action.destination_xyz,
                closed_doors=(),
                portal_pairs=state.all_effective_portal_sets(),
                simplify=True,
            )
        return path

    # 2. 定点侦察（仅展开小地图扫描，小队尚未出发）：展示从当前小队通往侦察目标的道路预览
    if action.kind == 'scout' and action.target_xyz is not None and obs.squad_xyz is not None:
        path = world.navmesh.find_path(
            obs.squad_xyz,
            action.target_xyz,
            closed_doors=state.blocking_doors(),
            portal_pairs=state.active_portal_sets(),
            avoid_points=avoid_pts,
            avoid_radius=avoid_rad,
            simplify=True,
        )
        if path is None:
            path = world.navmesh.find_path(
                obs.squad_xyz,
                action.target_xyz,
                closed_doors=(),
                portal_pairs=state.all_effective_portal_sets(),
                simplify=True,
            )
        return path
    return None


def build_webui_snapshot(
    world: ChapterWorld,
    obs: FrameObservation,
    state: Optional[WorldState] = None,
    action: Optional[PlannedAction] = None,
    destination_path: Optional[NavPath] = None,
) -> dict:
    """将 3D 观测、状态机与规划路径投影到本章正射画布，生成 WebUI 监控快照。"""
    canvas = get_chapter_canvas(world.chapter)
    w2c = canvas.world_to_canvas

    squad_2d = list(w2c(obs.squad_xyz)) if obs.squad_xyz is not None else None
    enemies_2d = [
        {
            'kind': e.kind,
            'position': list(w2c(e.world_xyz)),
            'confidence': e.confidence,
        }
        for e in obs.enemies
    ]

    minimap_payload = None
    if obs.minimap_mode is not None and obs.panel_size is not None:
        minimap_payload = {
            'image': obs.panel_jpeg_b64 or '',
            'size': [int(obs.panel_size[0]), int(obs.panel_size[1])],
            'squad': [round(obs.squad_panel_px[0], 1), round(obs.squad_panel_px[1], 1)] if obs.squad_panel_px else None,
            'enemies': [
                {'kind': e.kind, 'position': [round(e.panel_px[0], 1), round(e.panel_px[1], 1)], 'confidence': e.confidence}
                for e in obs.enemies
            ],
            'mode': obs.minimap_mode,
        }

    # 静态真值设施（机关与传送门直接从游戏解包数据投影；若存在运行态则同步动态翻转方向与锁定态）
    ann_points = [
        {'id': t.id, 'label': t.game_object, 'category': 'ground_mechanism', 'position': list(w2c(t.pos))}
        for t in world.triggers
    ] + [
        {'id': p.id, 'label': p.game_object, 'category': 'ground_elevator', 'position': list(w2c(p.pos))}
        for p in world.portals
    ]
    ann_transfers = []
    for ps in world.portal_sets:
        rec = state.portal_sets.get(ps.id) if state is not None else None
        eff = ps.flipped() if (rec is not None and rec.reversed) else ps
        ann_transfers.append({
            'id': ps.game_object,
            'entry': list(w2c(eff.enter_pos)),
            'exit': list(w2c(eff.exit_pos)),
            'directed': eff.directed,
            'status': rec.status if rec is not None else 'active',
        })

    chapter_route = _build_chapter_route_snapshot(world, state, action)

    snapshot = {
        'chapter': world.chapter,
        'difficulty': world.difficulty,
        'captured_at': obs.captured_at,
        'map': {'size': [canvas.width, canvas.height], 'image_sha256': world.digest},
        'minimap': minimap_payload,
        'localization': obs.localization.status if obs.localization else 'rejected',
        'squad': squad_2d,
        'enemies': enemies_2d,
        'annotations': {'points': ann_points, 'transfers': ann_transfers},
        'chapter_route': chapter_route,
    }

    if state is not None:
        remembered = []
        for st in world.stages:
            rec = state.stages[st.stage_id]
            if rec.status == 'alive' or rec.status == 'engaged':
                remembered.append({
                    'id': st.game_object,
                    'kind': st.category_name if st.category_name in ('normal', 'ex', 'boss') else 'normal',
                    'position': list(w2c(st.pos)),
                    'status': 'engaged' if rec.status == 'engaged' else 'pending',
                    'confirmed': True,
                    'visible': rec.last_seen_tick == state.tick,
                })
        blocks = []
        for door in state.blocking_doors():
            p1, p2 = door.segment_3d()
            blocks.append({
                'id': door.game_object,
                'kind': 'curtain',
                'point': list(w2c(door.pos)),
                'segment': [list(w2c(p1)), list(w2c(p2))],
                'status': 'active',
            })
        mechanisms = [
            {
                'id': tid,
                'state': rec.status,
                'completed': rec.status == 'on',
            }
            for tid, rec in state.triggers.items()
        ]
        memory: Dict[str, object] = {
            'tick': state.tick,
            'enemy_confirmation': 'current_turn',
            'enemies': remembered,
            'blocks': blocks,
            'mechanisms': mechanisms,
        }
        if action is not None and action.target_xyz is not None and action.kind not in ('done', 'none'):
            goal_dict = {
                'kind': 'mechanism' if action.kind == 'trigger' else action.kind,
                'id': action.label,
                'enemy_kind': action.enemy_kind,
                'reason_text': label(GOAL_REASONS, action.reason),
                'position': list(w2c(action.target_xyz)),
            }
            memory['goal'] = goal_dict

            has_separate_dest = (
                action.destination_xyz is not None
                and action.destination_label is not None
                and action.destination_label != action.label
            )
            if has_separate_dest:
                dest_goal = {
                    'kind': action.destination_kind or 'enemy',
                    'id': action.destination_label,
                    'enemy_kind': action.destination_enemy_kind,
                    'reason_text': label(GOAL_REASONS, action.reason),
                    'position': list(w2c(action.destination_xyz)),
                }
                memory['route_goal'] = dest_goal
            else:
                memory['route_goal'] = goal_dict

            routes_payload: Dict[str, object] = {}
            if action.path is not None and len(action.path.points) >= 2:
                trimmed_segs, rem_dist = _trim_nav_path_to_squad(action.path, obs.squad_xyz)
                exec_route = _serialize_route_segments(w2c, action.label, trimmed_segs, rem_dist)
                if exec_route is not None:
                    routes_payload['execution'] = exec_route

            dest_nav = destination_path
            if dest_nav is None and (has_separate_dest or action.kind == 'scout'):
                dest_nav = compute_destination_preview_path(world, state, obs, action)
            if dest_nav is not None and len(dest_nav.points) >= 2:
                dest_tid = action.destination_label if has_separate_dest else action.label
                if action.kind == 'scout' and not has_separate_dest:
                    dest_segs, dest_dist = _trim_nav_path_to_squad(dest_nav, obs.squad_xyz)
                else:
                    dest_segs, dest_dist = list(dest_nav.segments), float(dest_nav.distance)
                dest_route = _serialize_route_segments(w2c, str(dest_tid), dest_segs, dest_dist)
                if dest_route is not None:
                    routes_payload['destination'] = dest_route

            if routes_payload:
                memory['routes'] = routes_payload
        snapshot['memory'] = memory
    return {'campaign': snapshot}


class CampaignSession(CampaignBattleActions):
    """单章 3D 推图运行会话：统一封装安全输入、观测、战斗接管与目标循环。"""

    def __init__(self, owner, world: ChapterWorld, state: WorldState, purpose: str = 'story'):
        self.owner = owner
        self.world = world
        self.state = state
        self.purpose = purpose
        self.observer: CampaignObserver = owner.observer
        self.observer.bind(world.chapter, world.difficulty)

        self.win = CampaignWindow(owner, require_foreground=True)
        self.debug_mode = getattr(owner.config, 'CampaignSettings_DebugMode', False)
        self.trace = CampaignTrace(
            Path(__file__).resolve().parents[2] / 'log/campaign/runs',
            dict(
                instance=getattr(owner.config, 'config_name', None),
                task=owner.config.task.command,
                chapter=world.chapter,
                difficulty=world.difficulty,
                client_size=[1776, 999],
                purpose=purpose,
            ),
        )
        self.win.trace = self.trace
        self.raw_handler = self.win.handler
        self.handler = CampaignInput(self, self.raw_handler) if self.raw_handler is not None else None
        self.win.handler = self.handler
        self.inputs = 0
        self.gestures = 0
        self.tap_times: Dict[Tuple[float, float], float] = {}
        self.auto_taps: Dict[str, int] = {key: 0 for key in battle.AUTO_CONTROLS}
        self.auto_off_frames: Dict[str, int] = {key: 0 for key in battle.AUTO_CONTROLS}
        self.auto_skip_logged: set = set()
        self.auto_last_points: Dict[str, Sequence[float]] = {}
        self._stuck_clear_at = time.monotonic() + STUCK_REFRESH_SECONDS
        self.last_obs: Optional[FrameObservation] = None
        self.last_action: Optional[PlannedAction] = None
        self._last_dest_action_id: Optional[int] = None
        self._last_dest_path: Optional[NavPath] = None
        self.navigator = Navigator(self)
        self.planner = GoalPlanner(state, purpose=purpose)

    def start(self):
        self.win.stop_check = self.check_stop
        self.win.input_check = self.before_input
        self.win.pause = self.pause
        if self.debug_mode:
            self.trace.start()
        self.win.focus()

    def close(self):
        try:
            if self.raw_handler is not None:
                self.raw_handler.mouse_up()
        finally:
            self.trace.finish(inputs=self.inputs, gestures=self.gestures)
            self.win.close()

    def check_stop(self):
        if self.owner.config.stop_event is not None and self.owner.config.stop_event.is_set():
            raise TaskEnd

    def check(self):
        self.check_stop()
        self.win.check()
        now = time.monotonic()
        if now >= self._stuck_clear_at:
            self.owner.device.stuck_record_clear()
            self._stuck_clear_at = now + STUCK_REFRESH_SECONDS

    def before_input(self):
        self.check()

    def pause(self, seconds: float):
        deadline = time.monotonic() + float(seconds)
        while True:
            self.check_stop()
            rem = deadline - time.monotonic()
            if rem <= 0:
                return
            time.sleep(min(0.2, rem))

    def record(self, event: str, field=None, force: bool = False, **payload):
        self.trace.record(event, field=field, force=force, **payload)

    def count_input(self, scene: bool = True, moves_squad: bool = False):
        self.inputs += 1
        if scene:
            self.gestures += 1

    def capture_field(self) -> np.ndarray:
        return self.win.client()

    def raise_if_nonfield(self, field_bgr: np.ndarray, known_only: bool = False):
        controller = getattr(self.owner, 'scene_controller', None)
        if controller is not None:
            controller.raise_if_needed(field_bgr, known_only=known_only)

    def battle_popup_visible(self, field_bgr: np.ndarray) -> bool:
        return battle.score(battle.ENTER_BATTLE_TPL, field_bgr, battle.ENTRY_ROI) >= battle.ENTRY_THRESHOLD

    def popup(self, field_bgr: np.ndarray):
        """关闭 EX 关卡准备弹窗，并将邻近 EX 关卡回写存活与强化避让半径，避免反复擦边弹窗。"""
        if battle.ex_stage(field_bgr):
            squad_xyz = (
                self.last_obs.squad_xyz
                if self.last_obs is not None and self.last_obs.squad_xyz is not None
                else self.state.last_squad_xyz
            )
            prev_boost = dict(self.state.ex_avoid_boost)
            hit = self.state.mark_ex_encountered(squad_xyz)
            if hit is not None and hit.stage_id not in prev_boost:
                logger.warning(f'触发 EX 关卡 {hit.game_object} 准备弹窗，已关闭并扩大绕行避让半径。')
            self.tap(ENTRY_CLOSE_POINT, SETTLE_TAP_INTERVAL)

    def click_client(self, cx, cy=None, *, camera_only: bool = False):
        """发送客户区点击；兼容 (cx, cy) 两参数与 (point,) 单元组两种调用方式。"""
        if cy is None:
            px, py = float(cx[0]), float(cx[1])
        else:
            px, py = float(cx), float(cy)
        self.before_input()
        ox, oy = self.win.origin
        sx, sy = int(round(ox + px)), int(round(oy + py))
        if self.handler is not None:
            options = {'_campaign_camera_only': True} if camera_only else {}
            self.handler.mouse_click(sx, sy, **options)
        else:
            self.owner.device.click_xy(int(round(px)), int(round(py)))

    def drag_client(self, p1: Sequence[float], p2: Sequence[float], speed: float = 1.2):
        self.before_input()
        ox, oy = self.win.origin
        s1 = (int(round(ox + p1[0])), int(round(oy + p1[1])))
        s2 = (int(round(ox + p2[0])), int(round(oy + p2[1])))
        if self.handler is not None:
            self.handler.mouse_swipe(s1, s2, speed=speed)
        else:
            self.owner.device.drag_xy((int(round(p1[0])), int(round(p1[1]))), (int(round(p2[0])), int(round(p2[1]))))

    def observe(
        self,
        field_bgr: np.ndarray,
        *,
        use_warm_start: bool = True,
        expected_root: Optional[Sequence[float]] = None,
        expected_camera_xz: Optional[Tuple[float, float]] = None,
        skip_scene: bool = False,
    ) -> FrameObservation:
        obs = self.observer.observe(
            field_bgr,
            (self.world.chapter, self.world.difficulty),
            time.time(),
            use_warm_start=use_warm_start,
            encode_panel=not skip_scene,
            expected_root=expected_root,
            stage_statuses=self.state.stage_status_map(),
            expected_camera_xz=expected_camera_xz,
            skip_scene=skip_scene,
        )
        self.last_obs = obs
        return obs

    def enrich_scene(
        self,
        field_bgr: np.ndarray,
        obs: FrameObservation,
        *,
        expected_camera_xz: Optional[Tuple[float, float]] = None,
    ) -> FrameObservation:
        """在已有小地图定位结果的紧凑帧上补全 scene.onnx 与 FieldCamera 位姿。"""
        enriched = self.observer.enrich_scene(
            field_bgr,
            obs,
            stage_statuses=self.state.stage_status_map(),
            expected_camera_xz=expected_camera_xz,
            encode_panel=True,
        )
        self.last_obs = enriched
        return enriched

    def merge_observation(self, obs: FrameObservation) -> Dict[str, object]:
        changes = self.state.update(obs)
        if obs.accepted:
            self.publish_webui(obs, self.last_action)
        return changes

    def clear_active_action(self):
        """清空已完成或失效的当前动作与目的地预览缓存，防止转场/战后界面闪回旧路线。"""
        self.last_action = None
        self._last_dest_action_id = None
        self._last_dest_path = None

    def publish_webui(self, obs: FrameObservation, action: Optional[PlannedAction] = None):
        dest_path = None
        if action is not None:
            aid = id(action)
            if self._last_dest_action_id != aid:
                self._last_dest_action_id = aid
                self._last_dest_path = compute_destination_preview_path(self.world, self.state, obs, action)
            dest_path = self._last_dest_path
        source = build_webui_snapshot(self.world, obs, self.state, action, destination_path=dest_path)
        publish_preview_frame(self.owner.device.image, interval=0, source=source)

    def relocalize_after_transition(self) -> FrameObservation:
        self.clear_active_action()
        obs = ensure_localized_frame(self, settle_timeout=2.5)
        if obs is not None and obs.accepted:
            self.merge_observation(obs)
            return obs
        field = self.capture_field()
        return self.observe(field, use_warm_start=False)

    def run_battle_loop(self, max_retries: int = 2) -> bool:
        """接管战斗准备弹窗直至胜利/剧情结算返回野外，战败超过 max_retries 返回 False。"""
        logger.info('触发战斗接管流程。')
        self.auto_taps = {key: 0 for key in battle.AUTO_CONTROLS}
        self.auto_off_frames = {key: 0 for key in battle.AUTO_CONTROLS}
        self.auto_skip_logged.clear()
        self.auto_last_points.clear()
        defeats = 0
        deadline = time.monotonic() + BATTLE_TIMEOUT_SECONDS
        seen_combat = False
        seen_settlement = False
        field_frames = 0

        while time.monotonic() < deadline:
            step = self.battle_step(close_entry=False)
            state_name = step.get('state')
            if state_name == 'field':
                if seen_settlement:
                    field_frames += 1
                    if field_frames >= 2:
                        logger.info('战斗/剧情结算完毕并已连续确认返回野外画面。')
                        return True
                elif seen_combat:
                    # 战斗中爆裂演出可能单帧隐藏 HUD，需连续 5 帧确认野外才允许退出（如 EX 关被关闭）
                    field_frames += 1
                    if field_frames >= 5:
                        logger.warning('未见胜利结算但已连续确认回到野外，结束本次战斗接管。')
                        return False
            else:
                field_frames = 0
                if state_name in ('entry', 'battle'):
                    seen_combat = True
                elif state_name in ('continue', 'story'):
                    seen_combat = True
                    seen_settlement = True
                elif state_name == 'victory':
                    if not seen_settlement:
                        logger.info('战斗胜利结算，继续返回野外。')
                    seen_combat = True
                    seen_settlement = True
                elif state_name == 'defeat':
                    defeats += 1
                    seen_settlement = False
                    logger.warning(f'战斗失败（第 {defeats}/{max_retries} 次）。')
                    if defeats > max_retries:
                        self.click_client(*DEFEAT_BACK_POINT)
                        self.pause(SETTLE_TAP_INTERVAL)
                        return False
                    self.click_client(*DEFEAT_RETRY_POINT)
                    self.pause(1.5)
                    continue
            self.pause(BATTLE_POLL_SECONDS)

        logger.warning('战斗接管超时。')
        return False

    def execute_chapter(self, initial_obs: Optional[FrameObservation] = None, max_rounds: int = 120) -> str:
        """执行当前章节的 3D 推图主循环，返回终止原因 ('done' | 'stalled' | 'lost')。"""
        obs = ensure_localized_frame(self, initial_obs=initial_obs)
        if obs is None or not obs.accepted or obs.squad_xyz is None:
            logger.warning('首帧定位失败，无法建立小队起点。')
            return 'lost'
        self.merge_observation(obs)
        logger.info(f'推图会话就绪：{describe_observation(obs)}')

        consecutive_lost = 0
        obs_fresh = True
        for round_idx in range(1, max_rounds + 1):
            self.check()
            if obs_fresh and obs is not None and obs.accepted and obs.squad_xyz is not None and obs.minimap_mode == 'compact' and obs.field_camera is not None:
                # 复用刚完成定位与 WorldState 合并的新鲜紧凑帧，避免战后/导航/连扫结束立即重复截图观测
                if self.trace.last_field is not None:
                    self.raise_if_nonfield(self.trace.last_field)
                obs_fresh = False
            else:
                field = self.capture_field()
                self.raise_if_nonfield(field)
                obs = self.observe(field, use_warm_start=True)
                if not obs.accepted or obs.squad_xyz is None:
                    obs = ensure_localized_frame(self)
                if obs is None or not obs.accepted or obs.squad_xyz is None:
                    consecutive_lost += 1
                    if consecutive_lost >= 3:
                        return 'lost'
                    continue
                consecutive_lost = 0
                self.merge_observation(obs)

            action = self.planner.plan(obs.squad_xyz)
            self.last_action = action
            self.publish_webui(obs, action)
            logger.info(
                f'第 {round_idx} 轮决策：{action.kind} / {action.label}（{label(GOAL_REASONS, action.reason)}）'
                f' | {self.state.summary_text()}'
            )

            if action.kind == 'done':
                return 'done'
            if action.kind == 'none':
                return 'stalled'

            prev_obs = obs
            if action.kind == 'enemy':
                obs = engage_enemy(self, self.navigator, action, obs)
            elif action.kind == 'trigger':
                obs = activate_trigger(self, self.navigator, action, obs)
            elif action.kind == 'collectible':
                obs = collect_item(self, self.navigator, action, obs)
            elif action.kind == 'scout':
                obs = scout_target(self, action, obs)
            elif action.kind == 'advance' and action.path is not None:
                outcome = self.navigator.move_along_path(action.path, obs, arrival_tol=4.5, max_steps=4)
                obs = outcome.observation or obs
                if outcome.status == 'triggered_battle':
                    won = self.run_battle_loop()
                    if not won:
                        raise BattleFailed('推进途中遇敌战败达到上限。')
                    self.observer.reset_tracking()
                    obs = self.relocalize_after_transition()

            obs_fresh = (
                obs is not None
                and obs is not prev_obs
                and obs.accepted
                and obs.squad_xyz is not None
                and obs.minimap_mode == 'compact'
                and obs.field_camera is not None
                and (time.time() - obs.captured_at) <= 3.0
            )
            self.clear_active_action()

        return 'stalled'
