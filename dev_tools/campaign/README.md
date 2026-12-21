# 自动推图开发工具

本目录集中存放自动推图 3D 数据包与视觉检测的开发维护工具；正式运行逻辑在 `module/campaign/`。

## 目录索引

| 目录 / 文件 | 职责 |
| --- | --- |
| `export_package.py` | 从解包数据生成全 51 章 `data/resources/campaign/` 数据包（含 SHA-256 清单） |
| `verify_package.py` | 校验数据包结构、校验和、静态路线、关卡包围盒、光幕绑定与传送门配对 |
| `probe.py` | 全 51 章 × Normal/Hard 3D NavMesh 连通性检查与正射底图渲染探测 |
| `vision/dataset.py` | 从运行日志整理视觉候选标注与复核拼图 |
| `vision/evaluate.py` | 使用运行期检测器进行离线回放评估 |

## 常用入口

所有命令均在仓库根目录执行，使用项目虚拟环境：

```powershell
# 校验 3D 数据包完整性
python -m dev_tools.campaign.verify_package

# 全 51 章 × Normal/Hard NavMesh 落网与可达性验证
python -m dev_tools.campaign.probe --verify-all

# 视觉数据整理与离线评估
python -m dev_tools.campaign.vision.dataset --help
python -m dev_tools.campaign.vision.evaluate --help
```

## 说明文档

- [自动推图 3D 架构说明](../../doc/campaign.md)
- [模型说明](../../module/campaign/vision/models.md)
