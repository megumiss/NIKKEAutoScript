# 自动推图 3D 架构说明

自动推图模块（`module/campaign/`）以游戏解包得到的 3D 导航网格（`bg_navi`）、相机参数（`CameraPoint` / `MiniMapCamera`）与按难度拆分的关卡实体数据为唯一真值源，自动主线覆盖 **Normal**、**Hard** 与 **Story** 三个难度（自动收集品覆盖 Normal 与 Hard；不涉及滚轮缩放）。

## 1. 数据包（`data/resources/campaign/`）

| 文件 | 内容 |
| --- | --- |
| `manifest.json` | 数据包版本、`minimap_camera`、`minimap_hud`、`marker_offsets_y`、全 51 章索引与 SHA-256 校验和 |
| `navi.npz` | 62,747 个 `float32` `bg_navi` 三角面（按章偏移索引，Normal/Hard 共用） |
| `chapters/ch00.json` – `ch50.json` | 每章 `CameraPoint`（`yaw_deg` / `pitch_deg` / `fov_deg` / `default_dist`）及 `normal`/`hard`/`story` 的 `squad_spawners`、`stages`（含 `awake_load` 与 `spawn_after_stage_ids` 分波依赖）、`doors`、`triggers`、`portals`、`portal_sets`、`items` |
| `routes.json` | 全 51 章 × Normal/Hard 的离线路线骨架、分区、机关锚点与波次信息；未预置的难度（如 `story`）由 `world/route_builder.py` 按同源拓扑算法在加载时动态构建 |

数据导出与路线构建工具维护在 `NIKKE-Hub/NikkeHub/tools/nkas/`（`nkas_export_campaign_package.py` 与 `nkas_build_campaign_routes.py`）；NKAS 运行期启动时由 `module.campaign.world.catalog.verify_package()` 自动完成完整性校验。

## 2. 模块分层

- **`module/campaign/world/`（3D 世界层）**
  - `schema.py` / `catalog.py`：数据包 Schema、校验、加载与章节名称表（`chapter_names.json`）。
  - `navmesh.py`：`NavMesh` 3D 空间哈希焊接三角网（按 3D 坐标焊接以隔离立体立交层）、向量化 Möller–Trumbore 射线求交、精确 3D `Door` 线段边切割与跨门状态增广、`PortalPair` 传送边图构建、3D A* 与 LOS 路径拉直、以及 `find_blocking_facilities()` 阻挡光幕/未通电电梯反查。
  - `canvas.py`：`ChapterCanvas` 按 `-yaw_deg` 旋转并带高差着色的内存 PNG 正交投影渲染，为 WebUI `/api/{name}/campaign/map/{chapter}` 按需出图（LRU 缓存，无需静态 `map.png`）。
- **`module/campaign/vision/`（3D 视觉层）**
  - `frame.py`：1776×999 逻辑坐标下的小地图区域常量、状态判定、蓝色道路提取（`B - R > 89.25`）与 HUD 遮罩。
  - `detector.py`：三组 ONNX YOLO 检测器封装（`compact` / `expanded` / `scene`）。
  - `camera.py`：解析透视相机 `MiniMapCamera`（`fov=60°`, `pitch=55°`, `compact/expanded` 缩放）与 `FieldCamera`（`fov=40°`, `pitch=45°`, 固定相机距、三档鲁棒位姿拟合、解析 3D 屏幕雅可比拖拽映射）。
  - `localizer.py`：`MinimapLocalizer` 已知朝向单角度粗搜索 + 局部高程种子 + 均匀步长 Nelder-Mead 精配准 + 战争迷雾双准入 + Warm-Start 增量跟踪。
  - `observer.py`：`CampaignObserver` 将 YOLO 检测直接经 `MiniMapCamera` / `FieldCamera` 射线反投回 3D 真值实体 ID；`expanded` 模式下严格跳过 `scene.onnx` 以避免小地图蓝格误检光幕。
- **`module/campaign/planning/`（状态与规划层）**
  - `state.py`：`WorldState` 以真值 ID 维护 `stage` / `door` / `trigger` / `item` 状态并接收每帧 `FrameObservation`。
  - `planner.py`：`GoalPlanner` 结合 `routes.json` 静态路线顺序/分区与 `NavMesh` 动态寻路，支持主线推进（`story`）与收集品（`collectible`），通过 `Door -> bind_trigger_ids` 绑定关系自动生成打怪、踩机关、过传送门或探图动作。
  - `scout.py`：基于静态路线顺序与当前已激活进度前沿的前向多集群侦察选点（排除尚未刷出的 `dormant` 关卡）。
- **`module/campaign/navigation/`（执行与恢复层）**
  - `camera_pan.py`：`CameraPan` 基于 `FieldCamera` 解析雅可比的大地图平移与在线 `pan_gain` EMA 微调（不执行滚轮缩放）。
  - `navigator.py`：`Navigator` 沿 3D `NavPath` 分段行进、传送门穿越、卡阻检测与大地图直点。
  - `interact.py` / `recovery.py`：入战确认、机关触发、遗物拾取、切章后小地图插值稳定等待（`wait_minimap_settled`）与紧凑/展开定位恢复。
- **`module/campaign/campaign.py` & `session.py`**
  - `Campaign` 任务入口与 `CampaignSession` 会话状态机、WebUI 实时快照构建（世界坐标投影至 `ChapterCanvas` 像素）。
