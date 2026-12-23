# 迷失地区攻略与扩展资源

## 入口与结构

- **迷失地区**：侧边栏「其他 → 游戏助手 → 迷失地区」，路由 `/helpers/lost-sector/:sector?`（`/tools/lost-sector/:sector?` 重定向至此），包含普通 1–31 与 EX-01–EX-17 共 48 关。
- **扩展资源管理**：侧边栏「系统 → 资源」，路由 `/resources`，统一管理 `campaign`（剧情自动推图）与 `lost-sector`（迷失地区图鉴）两类扩展资源。

| 路径 | 职责 |
| --- | --- |
| `webui/src/views/LostSectorView.vue` | 关卡目录、筛选/升降序排序、未下载引导与 JSON 导入 |
| `webui/src/components/LostSectorPlayer.vue` | 帧状态还原、单步/回退/跳步与自动播放控制 |
| `webui/src/components/LostSectorMap.vue` | 游戏渲染底图、透视投影图层、实体与路线渲染 |
| `webui/src/features/lost-sector/model.ts` | schema v2 解析、逐帧增量补丁与踏板压重计算 |
| `webui/src/features/lost-sector/catalog.ts` | 目录/关卡加载与 `/api/lost-sector/assets/` 版本拼接 |
| `webui/src/views/ResourcesView.vue` | 扩展资源按模块下载/更新/卸载与仓库地址配置 |
| `module/webui/resource.py` | Git 稀疏按需同步、Mirror酱统一同步与本地模块检测 |
| `module/webui/api/routes_resource.py` | `/api/resource` 查询、同步、卸载与仓库地址更新接口 |
| `module/webui/api/routes_lost_sector.py` | `GET /api/lost-sector/assets/{path}` 静态资源动态分发 |

## 资源托管与同步

- 迷失地区资源不随主仓库提交，托管在独立仓库 `NIKKEAutoScriptResource`，本地同步目录为 `data/resources/lost-sector/`，包含 `catalog.json`、`sectors/`、`scenes/`、`maps/`、`props/`、`previews/`、`icons/`、`sprites/`。
- 仓库地址持久化在 `config/deploy.yaml` 的 `Deploy.Git.ResourceRepository`（不在「部署」页显示，统一在「资源」页编辑）。
- **Git 源**：使用稀疏检出（`sparse-checkout`）按模块单独下载、更新或卸载；无 Git 时退化为完整压缩包。
- **Mirror酱**：按统一全量 / 增量资源包一次同步全部模块。
- 前端通过 `GET /api/lost-sector/assets/<相对路径>?v=<版本号>` 读取资源，未安装时返回 `404` 并在界面引导前往 `/resources?component=lost-sector`。

## 数据约定与生成方式

- 关卡包遵循 schema v2：包含地图、初始状态、步骤与逐帧稀疏补丁；未出现的字段沿用上一帧，显式清除字段（如 `carrierId: null`）不可删除。
- 飞行单位（`flyCarry`、`transport`、`bridgeFlyer`）不计入压板重量。
- 页面支持通过浏览器 IndexedDB 导入单个 schema v2 关卡 JSON 进行本地覆盖调试。
- 游戏更新后的地图解包、本地离线求解、schema v2 / 视觉资产导出、完整性校验与 `data/resources/version.json` 维护统一由 **NIKKE-Hub → NKAS 标签页**完成（对应工具链位于 `NIKKE-Hub/NikkeHub/tools/nkas/`）。

## 改动验证

- Python：`python -m py_compile` 检查改动文件。
- WebUI：在 `webui/` 执行 `yarn run typecheck` 与 `yarn run build`（构建产物 `webui/dist` 需一并提交）。
