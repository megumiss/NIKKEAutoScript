# 自动推图开发工具

本目录仅保留自动推图视觉检测的开发与离线评估工具；正式运行逻辑在 `module/campaign/`，数据包导出与静态路线求解脚本维护在 `NIKKE-Hub/NikkeHub/tools/nkas/`（`nkas_export_campaign_package.py`、`nkas_build_campaign_routes.py`）。

## 目录索引

| 目录 / 文件 | 职责 |
| --- | --- |
| `vision/dataset.py` | 从运行日志整理视觉候选标注与复核拼图 |
| `vision/evaluate.py` | 使用运行期检测器进行离线回放评估 |

## 常用入口

所有命令均在仓库根目录执行，使用项目虚拟环境：

```powershell
# 视觉数据整理与离线评估
python -m dev_tools.campaign.vision.dataset --help
python -m dev_tools.campaign.vision.evaluate --help
```

## 说明文档

- [自动推图架构说明](../../doc/campaign.md)
- [模型说明](../../module/campaign/vision/models.md)
