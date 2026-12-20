# NIKKEAutoScript 自动推图 3D 架构完全改造计划

> **设计前提**：不兼容旧 2D 底图体系、不保留旧标定矩阵与过渡适配层；全栈以游戏原生 **3D 世界坐标系 `(x, y, z)` + 3D NavMesh (`bg_navi`) + 游戏实体真值拓扑** 为唯一事实源；业务范围仅覆盖 **普通 (`normal`) 与困难 (`hard`)** 难度；主视角不涉及滚轮缩放。

---

## 1. 改造目标与核心原则

| 维度 | 旧 2D 架构（全面废弃） | 新 3D 架构（目标态） |
| --- | --- | --- |
| **地图数据源** | 逐章人工扫图拼图 `data/resources/maps/chapter_XX/`（~70 MB，缺章、缺高程、需人工修图与画分隔线） | 统一解包数据包 `data/resources/campaign-3d/`（**3.86 MiB**，覆盖全 **51 章 × 普通/困难**） |
| **唯一坐标系** | 各章独立的 2D 拼接底图像素（每章比例尺与朝向均不一致） | **游戏统一 3D 世界坐标 `(x, y, z)`**（51 章完全同物理尺度） |
| **相机与投影** | 硬编码第 38 章的 5 个经验矩阵（`A_INV` / `ROI_TO_PLANE` / `GROUND_TO_CLIENT` / `GAZE` / `PARAMETER_GRID`） | 游戏原生双透视相机解析模型：**`MiniMapCamera3D`** + **`FieldCamera3D`**（每章真实 `CameraPoint`） |
| **实体识别与记忆** | 靠 25px/48px 距离半径跨帧模糊拼号；未知光幕-机关绑定与传送门拓扑，需四向盲扫 | **解包真值提供 100% 精确位置与拓扑**（`stage_id` / `door_id ↔ trigger_id` / `PortalSet` / `parents_id`），YOLO 仅提供实时动态状态（存活/光幕开闭/机关 on-off/小队箭头） |
| **路网与寻路** | 8px 栅格连通分量 + 估算线段抹除 16px 切口（立体交叉路会误连通） | **`bg_navi` 3D 三角网 NavMesh A\* + Funnel 路径拉直**，原生支持多层高架/斜坡、`Door` 精确 3D 断边与 `PortalSet` 传送边 |
| **镜头拖动与走位** | 靠经验逆矩阵 + 展开图二次校正 | 解析 **3D 屏幕雅可比 `inv(J_3d) @ drag_px`**（跨 100° 朝向实测方向余弦 `0.964~1.000`、增益 `~0.47`）+ `world_to_screen(target_xyz)` 精确直点（实测 3D 误差 `0.2~1.3` 世界单位） |

---

## 2. 总体架构与数据流

```text
                ┌────────────────────────────────────────────────────┐
                │   静态真值层: data/resources/campaign-3d/ (3.86MiB) │
                │   navi.npz (bg_navi 3D三角网) + ch00..50.json       │
                │   CameraPoint / StageSpawner / Door↔Trigger / Portal│
                └─────────────────────────┬──────────────────────────┘
                                          │ 章节加载 (<5 ms)
         ┌────────────────────────────────┼────────────────────────────────┐
         ▼                                ▼                                ▼
┌────────────────────┐        ┌────────────────────────┐       ┌───────────────────────┐
│ 3D 视觉定位层       │        │ 3D NavMesh 路网层      │       │ WebUI 正射渲染层       │
│ MiniMapCamera3D    │        │ NavMesh3D (三角面邻接图)│       │ world_to_canvas()     │
│ FieldCamera3D      │        │ Door 3D 线段动态断边    │       │ 内存实时生成 PNG 底图  │
│ YOLO (动态状态)    │        │ PortalSet 跨区传送边    │       │ 叠加真实实体/路径/状态 │
└────────┬───────────┘        └───────────┬────────────┘       └───────────────────────┘
         │ FrameObservation (全 3D 坐标 + 真值 ID)
         ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ 运行状态层 (WorldState): 按 stage_id / door_id / trigger_id / item_id 索引 │
│ • 敌人状态 (unknown / alive / cleared / failed)                         │
│ • 光幕状态 (unknown / open / closed) + 精确绑定机关                      │
│ • 机关状态 (unknown / off / on) + 已观测 3D 视野多边形                   │
└────────────────────────────────────┬────────────────────────────────────┘
                                     │
                                     ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ 拓扑规划与导航执行层                                                      │
│ • 目标规划 (GoalPlanner): 基于 parents_id 依赖链 + 活敌 + 机关解封门拓扑  │
│ • 3D 导航器 (Navigator3D): NavMesh 路径 -> 安全点击 / 3D雅可比拖屏 / 传送 │
│ • 场景与战斗接管 (保留复用): 窗口保护 / 虚拟鼠标 / 战斗接管 / 异常回主页  │
└─────────────────────────────────────────────────────────────────────────┘
```

---

## 3. 目标目录结构与全量文件处置清单

### 3.1 新 `module/campaign/` 目录设计（精简至 ~22 个高内聚文件）

```text
module/campaign/
├── __init__.py
├── campaign.py                  # [重写] 任务入口、资源检查、主循环调度
├── session.py                   # [重写] 章节会话（持有 World3D / Localizer3D / WorldState / Navigator3D）
├── window.py                    # [保留] 受控游戏窗口、DPI/前台/尺寸守卫、虚拟鼠标桥接
├── scene_session.py             # [保留] 战斗准备/AUTO/结算/战败点击与非战斗输入隔离
├── noncombat.py                 # [保留+微调] 主页入图、剧情 SKIP、章节列表切换（补全 49/50 章节名）
├── dependencies.py              # [保留] 运行时依赖检查
├── timing.py / trace.py         # [保留+精简] 耗时统计与诊断留痕
├── report.py                    # [精简重写] 面向 3D 状态与真值 ID 的日志文案
│
├── world/                       # [全新] 替代旧 map/
│   ├── __init__.py
│   ├── catalog.py               # campaign-3d 路径、manifest SHA-256 校验、按 (chapter, difficulty) 加载
│   ├── schema.py                # 强类型数据结构: ChapterWorld / StageNode / DoorObj / TriggerObj / PortalPair / ItemObj
│   ├── navmesh.py               # bg_navi 3D 三角网: 射线求交(Möller–Trumbore)、点面查询、三角邻接图、Door 断边、Portal 传送边、3D A* + Funnel 拉直
│   ├── canvas.py                # WebUI 专用正射投影底图渲染器（bg_navi 按高程着色 + 坐标互转，LRU 内存缓存）
│   └── chapter_names.json       # 从旧 map/ 迁入并补全第 49/50 章名称
│
├── vision/                      # [大幅重构]
│   ├── __init__.py
│   ├── chapter.py               # [保留] 右下角章节号与 NORMAL/HARD OCR
│   ├── battle.py                # [保留] 战斗弹窗、快速战斗、结算、SKIP 视觉判据
│   ├── frame.py                 # [精简重写] 1776×999 帧封装、紧凑/展开/关闭三态检测、蓝路与迷雾掩码提取
│   ├── detector.py              # [重写] 统一 ONNX YOLO 推理器（compact / expanded / scene，展开态禁止调用 scene.onnx）
│   ├── camera3d.py              # [全新] MiniMapCamera3D 与 FieldCamera3D（投影、反投射线、解析 3D 雅可比、Huber/2-DOF 位姿估计）
│   ├── localizer3d.py           # [全新] 已知 yaw 单角度粗搜 + 局部高程等距单纯形 3-DOF 精配准 + Warm-Start 连续跟踪 + 迷雾双门槛判据
│   └── observer.py              # [重写] 单帧综合观测: 小地图定位 -> 敌人射线匹配 StageNode -> 主场景 3D 投屏关联 Door/Trigger/Portal/Item
│
├── planning/                    # [全新] 替代旧 run_state / goals / route_planning / subgoals / scouting
│   ├── __init__.py
│   ├── state.py                 # WorldState: 以游戏真值 ID 建索引的跨帧状态机（无模糊半径合并）
│   ├── planner.py               # GoalPlanner: 基于 StageNode.parents_id、Door↔Trigger 绑定、PortalSet 拓扑的确定性规划
│   └── scout.py                 # 按未确认 StageNode 集群定点展开平移侦察（取代无目标四向盲扫）
│
└── navigation/                  # [大幅重构]
    ├── __init__.py
    ├── navigator.py             # [全新] 3D 步进移动主闭环（选步进路点 -> world_to_screen 直点 -> 停稳复核）
    ├── camera_pan.py            # [全新] 基于 FieldCamera3D 3D 解析雅可比的安全拖屏（小队避让 + 在线增益微调）
    ├── interact.py              # [全新] 门/光幕确认、踩机关解封、传送门通行、遗物拾取、EX 规避（统一按真值 3D 坐标交互）
    └── recovery.py              # [精简重写] 3D 体系下的脱困、重定位与异常退回
```

### 3.2 明确删除的旧代码与工具清单（不保留任何 2D 遗产）

| 归属目录 | 整目录或整文件删除清单 | 删除原因 |
| --- | --- | --- |
| `module/campaign/map/` | **整目录删除**（`annotations.py`, `catalog.py`, `connectivity.py`, `edited_map.py`, `geometry.py`, `map_state.py`, `paths.py`, `terrain.py`） | 全为 2D 拼接图、人工标注、8px 网格与单应几何代码；`chapter_names.json` 迁入 `module/campaign/world/` 并补全至 50 章 |
| `module/campaign/vision/` | 删除 `matching.py`, `match_coarse.py`, `barriers.py`, `mechanisms.py`, `objects.py`, `perception.py`, `detection.py`, `observation.py`, `surface_motion.py`, `arrow_anchor.py`, `red_circle.py`, `enemy_ring.py`, `enemy_direction.py`, `story_marker.py`, `minimap.py`, `offscreen.py` | 全部依赖旧 2D 单应、`PARAMETER_GRID`、Ch38 仿射或零散启发式规则，由 `vision/{camera3d,localizer3d,detector,observer,frame}.py` 彻底取代 |
| `module/campaign/navigation/` | 删除 `controls.py`, `routing.py`, `pathfinding.py`, `camera_navigation.py`, `barrier_navigation.py`, `elevator_navigation.py`, `story_navigation.py`, `movement.py`, `movement_feedback.py`, `evidence.py`, `ex_bypass.py`, `progress.py`, `session.py`, `targets.py` | 全部围绕旧 2D 底图像素距离、8px `CutRoads`、Ch38 `A_INV`/`GROUND_TO_CLIENT` 构建，重写为 4 个干净的 3D 导航模块 |
| `module/campaign/` 顶层 | 删除 `run_state.py`, `goals.py`, `route_planning.py`, `subgoals.py`, `scouting.py`, `execution.py` | 由 `planning/{state,planner,scout}.py` + `session.py` 取代 |
| `module/campaign/tools/` | **整目录删除**（11 个旧 2D 原型调试脚本） | 强耦合旧 `MapPackage` 与 `goto.A_INV`；后续仅保留 1 个轻量 3D CLI 诊断入口 `dev_tools/campaign/probe3d.py` |
| `dev_tools/campaign/` | 删除 `capture/`（扫图拼图标定）、`editor/`（本机人工标注工具）、`maps/`（连通缓存与 Wiki 遗物爬取） | 全部被「从游戏解包资源一键生成 `campaign-3d`」替代；将导出/校验脚本归档为 `dev_tools/campaign/export_3d_package.py` 与 `verify_3d_package.py` |
| `data/resources/maps/` | **下线淘汰**（~70 MB） | 替换为 `data/resources/campaign-3d/`（3.86 MiB） |
| `doc/` 旧文档 | 归档或重写 `doc/campaign-calibration.md`、`doc/campaign-prototype-principles.md`、`doc/campaign-auto-flow.md` | 避免与新 3D 架构矛盾 |

### 3.3 明确保留的核心资产（无需重写）

1. **YOLO ONNX 模型**：`data/resources/models/campaign/{compact,expanded,scene}.onnx` 及元数据 JSON（职责纯粹化：仅检测动态状态与像素位置，不再承担硬编码坐标映射）；
2. **输入与设备层**：`module/device/win/virtual_mouse/`（HID 虚拟鼠标驱动）、`module/campaign/window.py`（受控窗口与前台/分辨率检查）；
3. **游戏非地图交互层**：`module/campaign/scene_session.py`（战斗进入、AUTO/准星、结算、战败处理）、`module/campaign/noncombat.py`（主页进图、剧情 SKIP、章节列表切换）、`module/campaign/vision/{chapter,battle}.py`。

---

## 4. 关键模块技术规范（融合 8 章实机验证结论）

### 4.1 3D 相机系统（`module/campaign/vision/camera3d.py`）

1. **`MiniMapCamera3D`**：
   - 参数全部读取 `data/resources/campaign-3d/manifest.json`：`fov = 60°`、`pitch = 55°`、`local_xyz = (0, 25, -18) * scale`（紧凑 `scale=1.0`，展开 `scale=1.5`）、每章 `yaw_deg`；
   - `project_world_to_panel(xyz, root_xyz, expanded)`：3D 点 → 小地图像素；
   - `raycast_panel_to_world(u, v, root_xyz, expanded, y_offset)`：小地图像素 → 射线与向上偏移 `y_offset`（小队环 `0.10`，怪物 `0.01`）的 `bg_navi` 三角面精确求交。
2. **`FieldCamera3D`**：
   - 参数读取每章 `CameraPoint`：`fov = 40°`、`pitch = 45°`、`yaw = chapter_yaw`、**固定焦距 `dist`**（不处理滚轮缩放；首帧可用多锚点 3-DOF 锁定本章实机 `dist`，之后全章固定）；
   - **位姿估计三级策略**：
     - ≥2 个主画面锚点（小队脚点 + 活敌环 + 机关 + 传送门）：**Huber 鲁棒拟合**（屏蔽单个误检如沙袋），实测全屏中位误差 `2 ~ 8 px`；
     - 1 个主画面锚点（如已清图仅见小队箭头）：**固定 `dist` 的 2-DOF `(target_x, target_z)` 精确求解**；
     - 0 个锚点：零拟合退回 `target = squad_xyz`（实测误差 `10 ~ 20 px`）；
   - **解析 3D 屏幕雅可比 `screen_jacobian(ground_xyz, cam_pos)`**：
     - 给定主镜头拖动需求 `Δtarget_xz`，拖动向量 `drag_px = (J_3d @ Δtarget_xz) / pan_gain`；
     - `pan_gain` 全局默认 `0.47`（8 章跨 `-50.6° ~ +48.8°` 实测 `0.43 ~ 0.50`，方向余弦 `0.964 ~ 1.000`），每次拖动后按实测位移在线 EMA 微调，限制在 `[0.35, 0.65]`。

### 4.2 小地图 3D 定位器（`module/campaign/vision/localizer3d.py`）

- **蓝路与 UI 屏蔽**：`B - R > 89.25` 提取蓝路；紧凑态屏蔽左上放大镜、右上关闭叉、右下遗物计数角标；有效像素低于阈值（紧凑 `<350`、展开 `<1500`）直接 `rejected`；
- **切章惯性等待**：刚切换章节时小地图相机按 `_lerpSpeed=2.0` 飞向小队（实机 Ch24 首帧途经空地仅 203 px），需连续等待至蓝路像素稳定或先展开回正后再执行首帧定位；
- **Warm-Start 快速跟踪（目标 `<15 ms`）**：常规连续帧以上帧 `root_xyz`（叠加已知走位或拖屏预测位移）为初值直接做局部 3-DOF 优化；未过线才回退全局粗搜；
- **已知 `yaw` 全局粗搜（目标 `<80 ms`）**：
  - 预构建旋转至相机正向的正射栅格（外扩 `pad_world = half/density + 55.0` 世界单位，覆盖边缘拖屏）；
  - 单角度 `cv2.matchTemplate` 取 `top_k = 5` 种子；
  - 每个种子按当地三角网高程初始化 `root_y = local_y + 1.4`，`Nelder-Mead` 显式使用各轴等距初始单纯形 `step = (2.5, 2.5, 2.5)`（解决高台/大高差章节 Y 轴卡死问题）；
  - 精配准结果在 **`8.0` 世界单位**内做极值去重再计算 `margin`；
- **迷雾感知双门槛接受判据**：
  - 清晰帧：`iou >= 0.72 and margin >= 0.10`；
  - 战争迷雾帧（剔除低亮度暗区后计算 `visible_iou`）：`visible_iou >= 0.78 and precision >= 0.92 and margin >= 0.08`。

### 4.3 3D NavMesh 路网与寻路（`module/campaign/world/navmesh.py`）

- **建图**：章节加载时对 `bg_navi`（每章仅 ~1,230 个三角面，耗时 `<5 ms`）按空间哈希精度 `0.05` 世界单位合并近似重合顶点并构建**共享边三角邻接图**；上下层立体交叉路因三维顶点 Y 坐标不同天然不共享边，根除立体路误连通问题；
- **动态光幕断边**：当某扇 `Door` 处于 `closed` 或 `unknown` 时，直接用其精确 3D 线段（中心 `pos`、沿 `yaw_deg` 展开 `width = _distanceBetweenDoors` 并向两端各外扩 `0.8` 世界单位）检测与其 3D 相交的三角边并标记禁用；
- **传送门连通边**：直接将 `PortalSet` 配对的 `(enter_pos, exit_pos)` 所在三角面连接为有向/双向传送边，带传送动作标记与固定权重；
- **路径搜索与拉直**：在三角邻接图上跑 A\*（耗时 `<1 ms`），对同层连续三角面通道做 **Simple Stupid Funnel** 折线拉直，输出平滑的 3D 路点序列（含跨传送门分段）。

### 4.4 观测融合与真值状态机（`vision/observer.py` + `planning/state.py`）

- **展开小地图隔离**：`mode == 'expanded'` 时**严格跳过 `scene.onnx`**（避免展开面板蓝网格误检出大量 `scene_barrier_curtain`）；
- **小地图目标 → `StageNode` 真值绑定**：小地图检出的每个敌人射线求交到 `bg_navi` 后，与本章当前难度 `stages` 做 3D 最近邻匹配（阈值 `4.5` 世界单位），直接绑定权威 `stage_id`、`category(normal/ex/boss)`、`stage_type(main/sub)`、`parents_id`；
- **主场景目标 → 真值正向投屏匹配**：通过 `FieldCamera3D.world_to_screen()` 将镜头内所有 `Door` / `Trigger` / `Portal` / `StageNode` / `Item` 投影到 1776×999 主画面，按像素邻域与 `scene.onnx` 框一对一匹配，更新：
  - `Door`：`closed`（检到 `barrier_curtain`）/ `open`（在视野内且光幕消失，仅有立柱或空地）；
  - `Trigger`：`off` / `on`；
  - `StageNode`：若位于小地图有效视野内（非边缘、非迷雾）却无敌人标记，自动标记 `cleared`；
- **确定性目标规划（`planning/planner.py`）**：
  1. 优先沿未清理的 `StageNode`（按 `parents_id` 依赖与主线/Boss 规则，排除 `ex`）用 3D NavMesh 计算路径；
  2. 若目标在**未断边 NavMesh 可达**、在**当前断边 NavMesh 不可达**，自动定位阻断路径的具体 `Door` → 直接读取 `door.bind_trigger_ids` 定位目标 `LevelTrigger` → 优先导航去踩该机关；
  3. 路径穿过 `PortalSet` 传送边时，先导航踩 `Portal_Enter_`，传送后重定位继续后段路径；
  4. 遇到未探索的活敌位置时，用展开小地图精确平移到该 `StageNode` 集群坐标确认存活状态，替代四向盲扫。

### 4.5 资源仓库与 WebUI 联动改造

1. **资源模块配置（`module/webui/resource.py` 与 `NIKKEAutoScriptResource/version.json`）**：
   - 将 `campaign` 模块的 `paths` 从 `('maps', 'models/campaign')` 改为 `('campaign-3d', 'models/campaign')`；
   - `check_paths` 改为 `('campaign-3d/manifest.json', 'models/campaign/bundle.json')`；
   - 估算包体大小从 `70 MB` 降至 `~16 MB`（`campaign-3d` 仅 3.86 MiB + 3 个 ONNX 模型）。
2. **WebUI 后端与前端（`module/webui/api/routes_campaign.py` 与 `webui/src/components/CampaignMap.vue`）**：
   - `/api/instances/{name}/campaign/map/{chapter}` 不再读静态 `map.png`，改为调用 `module/campaign/world/canvas.py` 从 `navi.npz[chXX]` 实时渲染正射高清 PNG（按高程着蓝青渐变色，带内存 LRU 缓存，单章耗时 ~10 ms，全 51 章直接可用）；
   - 快照接口统一把 3D 实体坐标、路径折线、光幕线段、传送门连线经 `canvas.world_to_canvas(xyz)` 转为画布坐标下发，`CampaignMap.vue` 移除旧客户端距离猜合并兼容分支，直接按真值 ID 渲染。

---

## 5. 分阶段实施路线与验收门禁

### 阶段一：3D 世界模型与核心视觉引擎（底座搭建）
- **交付物**：
  - `module/campaign/world/{catalog,schema,navmesh,canvas}.py` 与 `chapter_names.json`（补全至 50 章）；
  - `module/campaign/vision/{frame,detector,camera3d,localizer3d,observer}.py`；
  - `dev_tools/campaign/{export_3d_package,verify_3d_package,probe3d}.py`。
- **验收标准**：
  1. 全 51 章 × 普通/困难加载耗时 `<10 ms/章`，`NavMesh3D` 建图与 A\* 寻路 `<2 ms`；
  2. 离线全量回归（既有 53 帧样本 + 8 章实机存档截图）定位通过率、敌人匹配率 100% 达标；
  3. Warm-Start 单帧定位 `<20 ms`，冷启动 `<100 ms`；
  4. `python -m py_compile` 全量通过。

### 阶段二：3D 导航执行、拓扑规划与会话接入
- **交付物**：
  - `module/campaign/planning/{state,planner,scout}.py`；
  - `module/campaign/navigation/{navigator,camera_pan,interact,recovery}.py`；
  - 重写 `module/campaign/{campaign,session,report}.py` 并微调 `noncombat.py`；
  - 删除第 3.2 节中全部旧 `map/`、旧 `vision/`、旧 `navigation/`、旧 `tools/` 及旧顶层状态规划文件。
- **验收标准**：
  1. 在实机上跑通 **普通 50 章**（带活敌、传送门、门立柱）完整推进与战斗接管闭环；
  2. 在实机上跑通 **困难 03 章**（活敌 + EX 规避）；
  3. 在实机上跑通至少 1 个**含活跃光幕 + 机关**章节（如 Ch21 / Ch24）与 1 个**大高差 + 传送门**章节（Ch40）的完整导航与交互闭环；
  4. `py_compile` 全量通过，代码库零旧 2D 悬空引用。

### 阶段三：资源分发切换、WebUI 适配与文档收口
- **交付物**：
  - 更新 `module/webui/resource.py`、`module/webui/api/routes_campaign.py` 及 `webui/src/components/CampaignMap.vue`（并在 `webui/` 执行 `yarn run build`）；
  - 删除 `dev_tools/campaign/{capture,editor,maps}` 旧采集标注工具；
  - 在资源仓 `NIKKEAutoScriptResource` 正式提交 `campaign-3d/` 并更新 `version.json`；
  - 更新或清理 `doc/` 下旧 2D 自动推图文档。
- **验收标准**：
  1. WebUI 启动后可正常显示全部 51 章实时渲染底图、小队/敌人/光幕/机关/传送门/规划路径；
  2. 资源页检测、版本号显示与本地完整性校验正常；
  3. 全仓库无死引用，Python `py_compile` 与 `webui` 构建全部通过。

---

## 6. 风险与应对要点

| 风险点 | 触发场景 | 应对策略 |
| --- | --- | --- |
| **高差/斜坡 NavMesh 断缝** | 极少数游戏 `bg_navi` 存在微小顶点不重合缝隙（`<0.1` 单位） | 建图时按顶点空间哈希（精度 `0.05` 世界单位）合并近似重合顶点，再建共享边邻接表；全 51 章建图后自动校验所有 `StageSpawner` 与 `SquadSpawner` 所在连通块 |
| **门宽与立柱碰撞冗余** | `Door._distanceBetweenDoors` 在极个别窄路略小于道路宽度导致漏边 | 切 NavMesh 边时将门线段向两侧各外扩 `0.8` 世界单位，确保彻底切断道路对应三角边但不误切平行邻路 |
| **战斗/切章后镜头漂移** | 进出战斗或切章后小地图相机处于 `_lerpSpeed=2.0` 过渡态 | 切章与战斗返回后强制触发蓝路像素稳态等待，并禁用上一帧 Warm-Start，直接走全局单角度粗搜 |
| **新游戏版本新增章节** | 未来开放 51+ 章 | 直接对新版本解包资产运行 `dev_tools/campaign/export_3d_package.py` + `verify_3d_package.py`（约 6 秒完成全量导出校验）并同步至资源仓 |
