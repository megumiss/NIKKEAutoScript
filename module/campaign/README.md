# 自动主线模块

正式入口为 `module.campaign.campaign.Campaign`，基于游戏原生导航网格（`bg_navi`）、相机参数（`CameraPoint` / `MiniMapCamera`）与按难度拆分的关卡实体数据包运行，自动主线覆盖全 51 章的 **Normal**、**Hard** 与 **Story** 难度（自动收集品仅覆盖 Normal 与 Hard；不涉及滚轮缩放）。

## 目录职责

| 位置 | 职责 |
| --- | --- |
| `campaign.py` | 依赖与资源包校验、小地图开合封装、上层场景及章节会话调度、正式任务入口 |
| `noncombat.py`、`scene_session.py` | 章节无关的主页、方舟、前哨基地、指挥中心、剧情、章节列表与换章接管；共享战斗按钮操作与输入代理 |
| `session.py`、`window.py` | 单章推图会话循环、战斗接管闭环、WebUI 快照构建、受控窗口与失焦/尺寸护栏 |
| `world/` | 数据包 Schema 与校验加载（`schema.py`、`catalog.py`、`chapter_names.json`）、3D NavMesh 射线求交与 A* 寻路（`navmesh.py`）、WebUI 正射底图渲染（`canvas.py`） |
| `vision/` | 客户区裁框与小地图三态（`frame.py`）、双透视相机模型（`camera.py`）、小地图定位（`localizer.py`）、三模型 ONNX 封装（`detector.py`）、综合观测器（`observer.py`）、章节 OCR（`chapter.py`）、战斗状态与红圈识别（`battle.py`、`red_circle.py`） |
| `planning/` | 基于权威实体 ID 与分波依赖的动态状态机（`state.py`）、结合静态路线的目标规划器（`planner.py`）、前向进度前沿侦察选点（`scout.py`） |
| `navigation/` | 基于解析屏幕雅可比的安全拖屏（`camera_pan.py`）、步进导航与传送门穿越（`navigator.py`）、打怪/踩机关/连扫交互（`interact.py`）、切章停稳与定位恢复（`recovery.py`） |
| `dependencies.py`、`report.py`、`trace.py`、`timing.py` | YOLO 依赖按需安装、中文日志词表、调试留档与离线回放、阶段秒表 |

战斗与非战斗模板分别位于 `vision/assets/` 与 `assets/`；数据包与 YOLO 模型由资源仓库同步到 `data/resources/campaign/` 与 `data/resources/models/campaign/`，不随主仓库分发。

## 启动与场景接管

- 仅支持 PC 客户端，客户区按 `1776×999` 处理；启动时自动核验 `requirements-yolo.txt` 依赖与 `data/resources/campaign/manifest.json` 全部文件 SHA-256。
- 可从野外、剧情、章节列表、主页、方舟、前哨基地、指挥中心和战斗相关页面启动。`CampaignSceneController` 接管非野外页面，连续 3 帧 OCR 确认同一章节与难度（Normal/Hard/Story，收集品模式仅限 Normal/Hard）后建立章节会话。
- 首次确认野外后锁定本次任务难度；偏离目标难度（或收集品模式误入 Story）时通过章节列表切回。`MISSION CLEAR` 确认后严格等待下一章且原难度。
- 野外导航中若遇到剧情、解锁弹窗、灰色战斗按钮或切出野外，立即抛出 `SceneRequired` 交回上层场景控制器处理。

## 观测、规划与导航

- **定位与观测**：`MinimapLocalizer` 在已知章节 `yaw` 下执行 Warm-Start 或单角度粗搜 + 等距单纯形 Nelder-Mead 精配准（兼容战争迷雾双门槛）；小地图 YOLO 检出的目标通过 `MiniMapCamera` 射线求交 `bg_navi` 并直接关联游戏 `StageNode` ID。紧凑态下再由 `FieldCamera` 拟合位姿并锁定本章视距，将已知光幕门、地面机关与传送门正向投屏关联实时状态；展开态严格跳过 `scene.onnx`。
- **分波与状态机**：`WorldState` 按游戏原生 `StageSpawner._isAwakeLoad` 与 `_spawnObjectsFromDead` 维护 6 态关卡生命期（`dormant / unknown / empty / alive / engaged / cleared`），路过未刷出空地不误标已清；光幕门与传送门状态由机关触发与实体拓扑直接驱动（含单向翻转与互斥双光幕切换）。
- **目标规划与执行**：`GoalPlanner` 结合 `routes.json` 静态分区/顺序与实时 `NavMesh` 寻路，按「身旁或前置解封机关 → 可达普通敌/主线剧情点 → 关底 Boss → 关门反查绑定机关 → 展开小地图前向多集群连扫 / 沿路推进」依次决策；Boss 未清空前支持单次兜底复核防止提前结束。
- **拖屏与恢复**：`CameraPan` 通过 `FieldCamera` 解析屏幕雅可比与在线 `pan_gain` EMA 微调控制拖屏，起点自动避开小队脚部；切章或战后通过 `wait_minimap_settled` 等待小地图插值停稳后再定位，必要时自动展开大地图回正重定位。

## 战斗与异常处理

- 快速战斗优先，不可用时进入普通战斗；自动射击与自动爆发分别独立确认连续 2 帧关闭且落点稳定才点击，每场各最多 1 次。
- 战败自动重打当前关卡，最多重试 2 次（累计连续战败 3 次即返回并抛出 `BattleFailed` 交人工处理，不触发主页重启）。
- 业务异常或卡死时，每次任务最多执行 1 次 `return_home()` 返回主页并按原难度/章节重新进入；用户停止、窗口变更或驱动失败立即中止，不追加输入。

## 推图设置与运行证据

- 扩展资源仓库地址保存在 `config/deploy.yaml` 的 `Deploy.Git.ResourceRepository`，同步后的 `data/resources/` 由所有实例共用；Mirror酱使用部署页更新源与 CDK。
- `CampaignSettings.DebugMode`：调试留档开关，默认关闭；开启后将运行时间线、采样帧与离线回放页 `index.html` 写入 `log/campaign/scenes/runs/` 与 `log/campaign/runs/`，各自保留最近 10 次已完成归档与全部未完成归档。

## 页面注意事项文案

文案位于 `notice/zh-CN.md`、`notice/en-US.md`、`notice/ja-JP.md`，由后端 `/api/campaign/notice` 动态读盘，修改后刷新页面即生效，无需重新构建前端。

## 相关文档

- [自动推图架构说明](../../doc/campaign.md)
- [YOLO 模型契约与验证范围](vision/models.md)
- [自动战斗横屏模板说明](vision/assets/README.md)
