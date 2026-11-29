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