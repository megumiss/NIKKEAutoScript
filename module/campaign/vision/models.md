# 战役识别 v10：场景、缩略小地图、展开小地图

本模型包采用固定的三角色方案：**场景整图 + 当前形态小地图**。共有三个专用 ONNX 模型：
缩略与展开按本帧小地图状态互斥选择，展开态或导航停稳轮询（`skip_scene=True`）时跳过 `scene.onnx`，小地图关闭或无法确认时不运行地图模型。

## 分发位置

模型权重、角色元数据及 `bundle.json` 由 NIKKEAutoScriptResource 统一分发，同步目录为 `data/resources/models/campaign/`，沿用现有资源同步流程。主仓库只保留推理代码（`module/campaign/vision/detector.py`）和本文，不保留内置模型或旧路径回退。

## 模型契约

| 角色 | 文件 | 类别数 | 原始输入 | 网络输入 NCHW |
| --- | --- | ---: | --- | --- |
| 场景 | `scene.onnx` / `scene.json` | 9 | 1776×999 客户区 BGR 图 | 1×3×1024×1792 |
| 缩略地图 | `compact.onnx` / `compact.json` | 4 | 218×211 面板（客户区缩至 1920×1080 后裁 `(25, 96, 243, 307)`） | 1×3×640×640 |
| 展开地图 | `expanded.onnx` / `expanded.json` | 4 | 486×462 面板（直接裁客户区 `(644, 280, 1130, 742)`） | 1×3×640×640 |

- 场景模型类别覆盖：小队箭头、收集提示（当前 3D 路线规划不消费该类）、机关开/关、电梯起/终点、光幕、立柱及敌人脚圈。
- 缩略/展开地图模型类别覆盖：普通敌人、EX、小队圆环和 Boss。
- 全部模型为 YOLO11n FP32 ONNX，采用 RGB `/255`、等比缩放、居中填充 `114` 和分类别 NMS（IoU `0.45`）。
- 运行端使用 ONNX Runtime CPU 后端（`CPUExecutionProvider`），启动时由 `module/campaign/dependencies.py` 按需校验 `requirements-yolo.txt`，不依赖 PyTorch 或训练 GPU。
- 每个角色加载对应 `<role>.onnx` 与 `<role>.json`，从元数据读取 `labels`、`input_size`、`thresholds` 与 `iou_threshold`。

## 观测与后处理分工

- 地图定位由 `MinimapLocalizer` 在 `bg_navi` 3D 导航网格上完成，小地图 YOLO 检出的目标经 `MiniMapCamera` 射线反投回 3D 真值实体 ID（`StageNode`）。
- 紧凑态下再由 `FieldCamera` 拟合位姿并结合 `scene.onnx` 检出的箭头/脚圈/机关/光幕/电梯执行 3D 投影关联；展开态严格跳过 `scene.onnx` 以避免小地图蓝格误检。
- 模型包更新后需重启自动推图任务以重新加载 ONNX 会话。

## 阈值

默认置信度阈值来自各角色元数据 JSON：

- 场景模型：电梯起点与敌人脚圈 **0.7**，已激活机关 **0.65**，立柱 **0.45**，其余类别 **0.5**。
- 缩略与展开小地图模型：四类均为 **0.5**。

## 训练与验证

训练与离线标定在独立工程中维护；主仓库不保留旧版 2D 模板弱标注或旧检测器回放脚本。更新模型权重与角色 JSON 时，须在资源仓库同步三个角色与 `bundle.json`，并在实机环境中覆盖缩略/展开小地图、跨章、机关/光幕/电梯与多语言客户端回归验证。
