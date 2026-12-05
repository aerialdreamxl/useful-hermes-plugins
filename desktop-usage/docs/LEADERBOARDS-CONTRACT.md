# desktop-usage v0.5 榜单点云 — 前后端契约（冻结版 2026-11-29）

本文件是 §10（PROMPT.md）的实现契约。后端与前端并行开发，双方以本文件 + `tests/fixtures/leaderboards.sample.json` 为准；改契约必须先改本文件。

## 端点

`GET /api/plugins/desktop-usage/leaderboards`（前端 `ctx.rest('/leaderboards')`）
`GET /api/plugins/desktop-usage/leaderboards?refresh=1` — 强制跳过有效期重新抓取（手动刷新按钮用）。

- 与 `/report` 分离；`/report` 的行为一个字节都不许变。
- 榜单原始数据缓存：`$HERMES_HOME/plugin-data/desktop-usage/leaderboards-cache.json`（HERMES_HOME 经 `hermes_constants.get_hermes_home()`，回退环境变量；测试可用参数/环境变量重定向到临时目录）。
- 有效期 24h（86400s）。缓存新鲜 → 直接返回（仍要现算 local join，因为 state.db 在动）。过期 → 同步刷新，**总预算 30s**（每 URL timeout ≤12s，预算耗尽即停链）；刷新失败 → 返回陈旧缓存并置 `stale:true` + errors 记录原因。从未有缓存 → 首抓预算 90s；全链失败且无缓存 → HTTP 503 `{"detail":"leaderboard data unavailable"}`。
- `refresh=1` 同样受预算约束；失败时若有旧缓存仍返回 200 + stale，不 503。
- state.db 只读契约照旧（mode=ro + PRAGMA query_only）。AA key 只从环境变量 `AA_API_KEY` 读，禁入响应/日志。

## 响应 JSON（camelCase）

```jsonc
{
  "generatedAt": 1764400000.0,          // epoch 秒，本次响应生成时刻
  "arena": {                            // 从未成功获取过 → null
    "board": "text",
    "publishDate": "2026-11-22",        // 当期榜发布日（overall+max 过滤后）
    "fetchedAt": 1764399000.0,          // epoch 秒，这份数据的抓取时刻
    "source": "hf-mirror.com",          // 实际命中的通道标识；陈旧缓存时 "stale-cache"
    "stale": false,                     // true = 本次刷新失败，用的是过期缓存
    "errors": []                        // 降级链失败记录（成功但中途有失败也记）
  },
  "aa": {                               // 从未成功获取过 → null
    "fetchedAt": 1764399000.0,
    "snapshotAt": "2026-11-29T07:24:31.032Z",  // 镜像快照时间；官方 API 直连时 null
    "source": "ghfast.top",
    "stale": false,
    "errors": []
  },
  "points": [ /* 见下 */ ],
  "stats": {
    "arenaCount": 427,      // 过滤后 arena 行数
    "aaCount": 140,         // AA 模型条数
    "joined": 24,           // arena↔aa 匹配上的点数
    "localModels": 15,      // 本机 distinct model 数（全历史）
    "localMatched": 9,      // 匹配到任一点的本机模型数
    "localUnmatched": 6     // 两源皆无分、不出点的本机模型数
  }
}
```

### point 对象

```jsonc
{
  "key": "p0",                          // 响应内稳定唯一
  "name": "Claude Opus 5.5 (High)",     // 展示名：有 arena 用 arena 名，否则 aa 名
  "org": "Anthropic",                   // arena organization；arena 缺席时用 aa creator；都无则 null
  "arena": { "rating": 1514.1, "lower": 1508.0, "upper": 1520.2, "votes": 5211, "rank": 4 },  // 或 null
  "aa": { "name": "Claude Opus 5.5 (High)", "index": 58.0, "task": 12.3, "blended": 8.2, "input": 5.0, "output": 25.0 },  // 或 null；数值字段逐个可 null
  "match": "effort",                    // arena↔aa 匹配质量："effort"|"cross-version"|"base-only"；单源点 → null
  "local": {                            // 本机没用过 → null
    "tokens": 123456,                   // 全历史四桶和（input+output+cache_read+cache_write），不按时间档筛
    "calls": 42,
    "match": "effort",                  // 本机名 ↔ 该点 的匹配质量（三级同上）
    "routes": [ { "name": "我的线路", "tokens": 100000, "calls": 30 }, { "name": null, "tokens": 23456, "calls": 12 } ]
                                        // provider 显示名沿用 /report 的 _provider_names 逻辑；未知 → null（前端显示「未知来源」）
  }
}
```

## 合并规则（后端职责，前端只画）

1. Arena：text 分榜 parquet，过滤 `category=='overall'` 且 `leaderboard_publish_date==max`。
2. AA：全部 models 条目都进候选（含 index 为 null 但有成本的——前端按当前纵轴源自行过滤）。
3. arena↔aa join：`norm()` 归一化（配方 = `Nest/killline/killline_live.py:459-481` 的 norm/datetag，逐行为等价移植）；同基名多档变体时优先 effort 全中，否则退 base-only；日期标签不同 → cross-version。匹配上的 AA 条目并入 arena 点（一个点），未匹配的 AA 条目独立成点。
4. 本机模型：state.db `session_model_usage` 全历史按 model 聚合（四桶 tokens + api_call_count），线路归属沿用 `/report` 的 billing_base_url→配置名逻辑。本机名 norm 后与点集匹配：先试 arena 名再试 aa 名，取最优质量（effort > cross-version > base-only）；一个本机模型只挂一个点（最优者；并列取 arena rating 高者）。两源皆匹配不上 → 不出点，计入 localUnmatched。
5. 点的并集 = arena 全体 + 未匹配 AA 全体；本机匹配只往点上贴 local 字段，不新增点。

## 前端职责（desktop/plugin.js）

- 点云卡只出现在 UsagePage 的 BoardPanel **之后**；HeroBoard/首页挂件不加。
- 独立 leaderboards store（模式照抄 report store：module-level snapshot + listeners + useSyncExternalStore + connection/profile scope + 单飞行请求去重 + 失败保留旧快照）；TTL 24h；卡上「刷新榜单」按钮走 `?refresh=1`。
- 纵轴源切换：`arena`（Elo，点集 = arena!=null）↔ `aa`（Index，点集 = aa!=null && aa.index!=null）。默认 **aa**。
- 横轴成本切换：`blended`（$/1M tokens，3:1）↔ `task`（USD/任务）。默认 **blended**。aa 缺席或所选成本字段 null → 左侧「无成本数据」泳道（不丢弃、不按 0）。
- 视觉：本机用过 = 实心 + accent 描边；仅榜单 = 空心/弱色；`match=="base-only"` 或 `local.match=="base-only"` → 半透明弱化。区分手段用可断言的 DOM 属性（如 `data-local="1"`、`data-weak="1"`）。
- tooltip 单 pill 模式（照抄 heat-tip 纪律：整卡一个提示元素）：模型名、org、Elo（含 CI/votes）、Index、两口径成本、匹配级别、本机 tokens/calls 与线路分摊；缺失字段显示 `—`。
- 图注常驻：当前榜单全名（"LMArena Text Overall（人类偏好 Elo）" / "Artificial Analysis Intelligence Index"）、Arena 发布日 / AA 快照时间、成本口径、点数统计、stale 时显式「⚠ 陈旧缓存（数据时点 …）」+ errors 摘要。
- 三态照旧：加载中骨架、失败 `—`/错误条、真零 0。轴刻度实现建议（非契约）：成本轴 log10、分数轴线性；SVG viewBox 自适应宽。
- 硬约束：jsx()/jsxs()、禁 JSX 语法、禁 render 期 setState、顶层禁 await、主题 CSS 变量、ctx.* 生命周期、卸载零残留。

## 测试夹具

`tests/fixtures/leaderboards.sample.json` 是本契约的完整合法样本（7 个点覆盖：effort+多线路 local、cross-version、base-only、arena-only、aa-only 有成本+local、aa-only 无成本、arena-only+local base-only）。前端测试用它 mock `ctx.rest('/leaderboards')`；后端测试断言自己的输出能长成这个形状。
---

## v0.5.1 增量（2026-11-30，维护者反馈三项）

1. **右侧模型列表**（修「图里极难导航」）：卡片主体两栏（图 `flex:3 1 420px` + 列表 `flex:1 1 190px`，maxWidth 300，flexWrap 换行）。列表按当前分数源降序，行带 `data-lb-row`/`data-model-key`/`data-local`/`data-configured`；搜索框 `data-lb-search` 过滤行并给不匹配点 `data-lb-dim="1"`（opacity 0.08）；悬停/聚焦行 → 对应点 `data-lb-active="1"`（r 6、strokeWidth 2.5），单 pill tooltip 定位到该点（viewBox 缩放经渲染宽度换算）。
2. **点缩小**：主圆 r 5.5→**3.5**（激活 6）；描边 local 1.8 / 其他 1.2。
3. **本机配置高亮 + 仅本机开关**：point 新增 `config: {"providers": [...], "match": "effort|cross-version|base-only"} | null`（配置线路显示名，读取 config.yaml providers 的 models/model/default_model + legacy custom_providers，只读；`cn:` 路由前缀与 `org/` 命名空间变体参与匹配）；stats 新增 `configuredModels`/`configuredMatched`。配置点加 accent 外圈（`data-config-ring="1"`，键用 `data-ring-for` 避免与主圆选择器撞车）；「仅显示本机」开关（`data-lb-only-local`，aria-pressed）把点集与列表收窄到 **本机用过 ∪ 已配置**。配置读取失败降级为空集不阻塞图。


---

## v0.5.2 增量（2026-11-30，维护者反馈三项）

1. **点击选中**（模块级 `lbSelection` store + useSyncExternalStore，排行行与右列表共享）：右列表行 `onClick` toggle 选中（选中点 `data-lb-selected="1"`、r 6、两条虚线引导线 `data-lb-guide` 到两轴）；「模型用量排行」行（`data-usage-model=<raw model>`）点击经 `local.models` 反查点云选中——**local 载荷新增 `models: [raw 本机模型名]`**（后端 echo，多原始名合并排序）。反查无命中 → `host.notify` info（不在点云），不改变选中。
2. **斩杀区**：选中点带成本时画两个半透明矩形——右下 `data-lb-killzone`（分数严格更低且成本严格更高 = 被它斩杀，accent 9% 填充）、左上 `data-lb-deadzone`（分数严格更高且成本严格更低 = 斩杀它，前景 6% 填充），各带计数 `data-count` 与文本标签；无成本点（泳道）不比较不画区；图注选中行显示「斩杀 N · 被斩杀 M」。
3. **帕累托前沿**：`scatterLayout` 返回 `pareto`（成本升序下未被更便宜点以 ≥ 分数支配的点集），`data-lb-pareto` 虚线 polyline（strokeDasharray `6 4`，accent 55%）。

---

## v0.5.2 修复增量（2026-11-30 同日整改；版本号仍统一 0.5.2，未发新版）

1. **选中态不再钉在 `pN`**：`key: "pN"` 只在单份响应内唯一，刷新/换源后点位重排，旧语义会把选中错误地平移到别的模型。`lbSelection` 现保存 `{scope, identity}`——identity 为 `[source, name, org]` 的稳定序列化（保留原始榜单标签含版本/effort，不用模糊 join 的折叠名）；渲染时按当前 `data.points` 重解析出该响应的 `key`，同 identity 命中多个点视为歧义、不选中。响应契约不变（后端仍逐响应发 `pN`）。
2. **scope 切换清选中**：连接或 profile 变更时（含 lazy 重取路径）选中即清空，即使新网关返回同一榜单也不跨 scope 保留；刷新返回后原选中点从点集消失 → 同样清选中（斩杀区/引导线随点消失，不会悬空指向他点）。hover 键同样按快照身份失效。
3. **配置高亮接宿主规范化列表**：`collect_configured_models` 改用宿主 `_normalize_provider_models`（接受 `models` dict、裸字符串列表、`[{id|name,...}]` 行，剥 `__discovered_model_catalog__`/`__explicit_model_allowlist__` 哨兵）与 `is_provider_enabled`——`enabled: false`（含引号字符串 "false"/"off"/"no"/"0"）的禁用线路不计、不高亮。响应 shape 与 stats 字段不变；读不到宿主模块时保持旧宽松行为。
