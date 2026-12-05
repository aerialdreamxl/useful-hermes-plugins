# desktop-usage

DSH Claude Code 风格的 Hermes 桌面用量看板。数据源是当前网关及其 profile 对应的
`state.db`，**全程只读**。连到远端时，读的是远端网关的数据。见 [需求书](PROMPT.md)。

## 它展示什么

两个界面共用一份数据：

1. **新会话主页看板**（Claude Desktop 风格）
   点「新会话」时，问候语下方的空白区显示六张统计卡和 26 周热力图，默认「全部」。
   进入会话或发出首条消息时隐藏；矮窗放不下时隐藏，空间恢复后重新显示。
   看板留在原挂载点，以 CSS 定位到空白区，禁用或热重载时随组件卸载。

2. **侧栏 Usage 功能页**（`/usage`，侧栏顶栏一行入口）
   双栏布局：
   - 左：六张紧凑卡 + 26 周 × 7 天热力图，格子随容器缩放（最大 14px）。悬停或展开「按日期查看 Token」可查精确数值。
   - 右：模型用量排行——圆形彩色头像（模型 id 哈希取色，跨窗口稳定）+
     加粗模型名 + 灰色斜体 `(provider)` + 进度条 + 「X K/M/B Tokens」；前 6 行 + 展开更多
   - 时间档三钮：全部 / 30 天 / 7 天（筛六卡与排行；热力图恒 26 周）
   - 窄窗自动换行为上下排

3. **成本 × 榜单分数点云**（v0.5，仅 Usage 页，排行下方；首页挂件不放）
   - 每个点一个模型：纵轴榜单分数可切 **AA Intelligence Index**（默认）↔ **LMArena Text Overall Elo**（人类盲测偏好）；横轴成本可切 **$/1M tokens（3:1 blended，默认）** ↔ **USD/任务**。同一时刻纵轴单源、横轴单口径，不混算。
   - 本机用过的模型实心 + 强调色描边，tooltip 附本机 tokens/调用数与线路分摊；仅榜单模型空心弱色；名称对齐仅基名命中（base-only）的点弱化显示。AA 缺成本的模型进左侧「无成本数据」泳道，不丢弃不按 0。
   - 数据源：Arena 官方 HF 数据集（hf-mirror → huggingface → datasets-server 降级链，周更）；AA 官方免费 API（需环境变量 `AA_API_KEY`，匿名 401）→ terryds/bestvaluemodel 6h CI 快照镜像链（jsDelivr/raw 本机连接重置，gh 代理兜底）。图注常驻榜单全名、发布日/快照时间与点数统计。
   - 榜单缓存 24h（`plugin-data/desktop-usage/leaderboards-cache.json`），进页按有效期验证；「刷新榜单」强制重抓（预算 30s）；全链失败回陈旧缓存并显式标注「⚠ 陈旧缓存」与数据时点，不冒充新鲜数据。state.db 依旧零写入。
   - **v0.5.1 导航与配置高亮**：右侧模型列表按当前分数源降序，搜索框过滤列表并淡化不匹配点；悬停/聚焦列表行放大对应点并把 tooltip 定位到点上。点半径 3.5（激活时 6）。config.yaml providers 里配置过的模型带 accent 外圈（实心=用过、外圈=已配置、空心=仅榜单），tooltip 附配置线路；「仅显示本机」开关把点集与列表收窄到本机用过 ∪ 已配置。配置读取失败降级为无高亮，不阻塞图。
   - **v0.5.2 选中与斩杀区**：点击右列表行或「模型用量排行」行选中模型（再点取消）；选中点右下淡蓝矩形=被它斩杀区、左上淡灰矩形=斩杀它区（各带计数），虚线引导线到两轴；帕累托前沿虚线常驻。不在图中的模型点击出 info 通知。

## 数据口径

| 项 | 口径 |
|---|---|
| Token 总量与热力图 | 用量记录按 `first_seen`（首次调用日）归属；四桶和 = input + output + cache_read + cache_write（决策 D1）。卡片悬停显示精确总量和 fresh I/O |
| 会话 / 活跃天数 | 按会话 `started_at` 落窗、自然日去重（决策 D3） |
| 消息数 | 数 `messages` 表行（不用结算列 `message_count`），按所属会话启动日落窗 |
| 高峰时段 | 消息落库小时（北京时区）的 24 格直方图取最大 |
| 最常用模型 | 对所选时段的主会话记录（`task=''`）按模型累加 `api_call_count`，取第一名 |
| 模型来源 | 用 `session_model_usage.billing_base_url` 匹配当前 profile 的 `custom_providers` 或迁移后的 `providers`。同名模型走不同线路分开计量；无匹配或歧义显示「未知来源」 |
| 辅助任务 | background_review / compression / title_generation / approval 计入总量（决策 D2） |

**时间档筛六卡与模型排行**。7/30 天都包含今天，按北京时间自然日计算；热力图固定 26 周，跨北京时间零点或窗口恢复时更新日期刻度。

首次加载显示骨架；失败且无成功快照时数字显示 `—`；成功报表里无用量的日期才显示零，快照之后的日期不报零。刷新失败保留当前来源的上次成功数据，Usage 页显示更新时间。

## 热力图色阶

5 级强度 `[24, 44, 64, 82, 100]`%，用 `color-mix` 把主题强调色 `var(--ui-accent)`
混进低透明度中性空底——最浅一级仍比空格更实。颜色全走主题变量，切 light/dark、
换 accent 自动跟随，无硬编码色。

## 设置

首版**零 settings**：无介入型功能，不需要开关。后续若加可选功能（如尺规行彩蛋），
按 DIY 插件规范放 `plugins.entries.desktop-usage.settings`，逐键自动补齐、修改类默认关。

## 部署与生效

unified 包，源在 `Data/plugins/custom-plugins/desktop-usage/`。

1. **接入顶层**：桌面半包及 Dashboard API 只扫 `plugins/` 顶层。可直接平铺；若留在 `custom-plugins/`，建顶层同名符号链接或 Windows 目录联接：
   `plugins/desktop-usage -> plugins/custom-plugins/desktop-usage`
2. **启用两部分**：在提供数据的 profile 启用后端 `desktop-usage`；在桌面 **Capabilities → Plugins** 启用桌面半包。
3. **重启**：重启提供 API 的 Hermes 后端；使用本机内置后端时退出并重开桌面应用。桌面半包由宿主复制到 `$HERMES_HOME/desktop-plugins/desktop-usage/`。
4. 仅改 `plugin.js` 时，重扫同步桌面半包后用命令面板的「Reload desktop plugins」；改后端需重启。

## 回归测试

- 在 Hermes 实际运行的 Python 环境运行 `python -B -m unittest discover -s tests -v`：用隔离库验证线路匹配、请求 profile、旧库降级和无效日期剔除。
- 运行 `node --test tests/desktop.test.cjs`：将 `HERMES_DESKTOP_SOURCE` 指向依赖已齐的 Hermes `apps/desktop`，或将 `HERMES_TEST_DEPS` 指向隔离放置了 `esbuild`、React、React DOM 和 `playwright`（或 `@playwright/test`）的目录。可用 `HERMES_TEST_BROWSER` 指定已安装的 Chromium/Edge。缺依赖会说明跳过原因；跳过不算通过。测试用真实 React 和浏览器、模拟宿主 SDK 与页面结构。
- 点云套件 `node --test tests/desktop.leaderboards.test.cjs`（同样环境变量）：22 条覆盖双轴切换/泳道/本机与弱化属性/tooltip/图注与陈旧标注/刷新单飞行/失败重试/卸载零残留/24h 重验/scope 切换/选中态稳定（pN 重排跟随 + connection/profile 切换清选中）。后端 `tests/test_leaderboards.py` + `test_configured.py` 36 条（Python 侧须在有 `hermes_cli` 的环境跑以验证宿主规范化路径）覆盖归一化/合并分级/缓存四路径/契约形状/host 列表形态与禁用线路。
- 本机只读接口实测返回 200，拆分线路前后六项用量/调用汇总与独立 SQL 一致。

## 已知边界

- 同一用量记录跨午夜继续累加时，整行仍归首次调用日。现有汇总表无法精确拆回逐日实际用量；四桶统计也不是计费账单。
- 首页和 Usage 页共享当前来源的快照。切换连接或 profile 时换取新报表；同一来源快照 60 秒内重开页面可复用，超时重开或手动刷新会重新取数，无定时网络轮询。
- `state.db` 缺失、结构不兼容或无法读取时返回 503。无效日期不进入报表。
- 模型排行已在 Usage 页；分模型堆叠柱图仍是后续功能，界面不露头。
