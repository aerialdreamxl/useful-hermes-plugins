# desktop-usage 需求书（含历次设计记录）

现行功能、安装与日期口径见 [README](README.md)。早期方案与后续记录冲突时，以 §9 为准。

把 DeepSeek Harness 的 Claude Code 风格主页用量看板（概览六卡 + 26 周热力图 + 模型页签）移植为 Hermes 桌面端插件，数据源换成本机 `state.db`。

参考源码（只读）：DSH Claude Code 样式源码归档（不随本插件发行）。
关键文件（解压后路径 `packages/`）：

| 内容 | 文件 |
|---|---|
| 六卡/热力图/榜单纯计算 | `client/src/features/home/home-figures.ts` |
| 热力图悬停 pill | `client/src/features/home/heat-tip.ts` |
| 概览页渲染 | `client/src/features/home/overview.ts` + `home-overview.css` |
| 页签/时间档骨架 | `client/src/features/home/home-layout.ts` |
| 模型页签（堆叠图+排行列表） | `client/src/features/home/models.ts` + `home-models.css` |
| 数据契约 | `contracts/src/usage.ts`（UsageReport/UsageDay/UsageModel） |
| 色阶常量 | `client/src/constants.ts:259`（HOME_HEAT_RAMP） |

移植原则沿用 whale-widget 项目裁定：**DSH 原样啥行为，本插件就啥行为；首版范围可小，已实现部分必须一致，未实现的功能不在界面露头。**

---

## 1. 范围

### 首版（P0，必须全部可用才交付）
- 概览页签：六张统计卡（会话数 / 消息数 / Token 总量 / 活跃天数 / 高峰时段 / 最常用模型）
- 26 周 × 7 天热力图 + 悬停日 pill
- 页签（概览 / 模型）与时间档（全部 / 30 天 / 7 天）两组按钮
- 后端 `plugin_api.py` 只读开库，返回三组聚合行，由桌面端计算报表
- 侧边栏入口 + 全屏路由页

### 二期（P1，做完 P0 再排）
- 模型页签：近 30 天按日分模型堆叠柱状图 + 模型排行列表（含「展开更多」折叠，HOME_MODEL_ROWS=6）

### 待维护者裁决（不默认做）
- DSH 的"尺规行"彩蛋（tokens 折算成《战争与和平》等名著本数）：要不要移植、书目是否本地化。界面在裁决前不出现该行。
- 悬浮浮窗形态（`placement:'floating'` 迷你热力图）：可选增强，非首版。

## 2. 行为规格（逐条对齐 DSH 源码）

### 2.1 时间档（照抄 `home-figures.ts:100-104` + `home-layout.ts:86` 注释）
- 三档：`all / 30d / 7d`，按**自然日**切（今天 00:00 往前推 N-1 天），北京时区（`+8 hours` 桶）。
- **时间档只筛六卡与模型列表**；热力图恒为 26 周窗口、图表恒为 30 天窗口——这是 DSH 的明确设计，不许"全联动"。

### 2.2 六卡（照抄 `homePanelData()`）
| 卡 | 算法 |
|---|---|
| 会话数 | 窗口内 `sessions` 去重计数（`started_at` 落窗，见 §3 决策 D3） |
| 消息数 | 窗口内 `messages` 行数 |
| Token 总量 | 四桶和 = input+output+cache_read+cache_write（决策 D1） |
| 活跃天数 | 窗口内有使用记录的自然日数 |
| 高峰时段 | 24 格小时直方图取 argmax，格式「下午 3 点」风格（`formatHomeHour`） |
| 最常用模型 | 窗口内主会话（`task=''`）按 **api_call_count** 取最大者（见坑 P5） |

- 数字显示：千分位（`formatHomeCount`）；Token 用紧凑记法（12.3k/45.6M/3.0B），悬停 tooltip 给原值。
- **三态严格区分（DSH 核心 UI 契约）**：加载中 = 卡片保留几何、数值位置显示骨架条；数据源自问答不出 = 显示 `—`；真零 = 显示 `0`。不许把缺数渲染成 0。

### 2.3 热力图（照抄 `homeHeatGrid()` + `home-overview.css`）
- 26 列（周）× 7 行（日），**列首=周日**，最新一周在右；未来格不存在（只画到今天所在列）。
- 分桶：`peak` = 网格窗口内最忙一天的 tokens；`level = max(1, min(5, ceil(tokens/peak*5)))`；tokens=0 或 peak=0 时 level=0（空色）。
- 色阶 5 级：`[24, 44, 64, 82, 100]`（百分比混合强度）。**颜色不硬编码**：用 `color-mix(in srgb, <数据色> N%, <空底色>)` 混进空底，保证最浅一级"比空格更实"。数据色取 `var(--ui-accent)`，空底取低透明度前景色混白（对齐 Hermes 主题变量，替代 DSH 的 `--dsh-claude-data-ink`）。
- 布局：`grid-auto-flow: column; grid-template-rows: repeat(7,1fr); grid-auto-columns: 1fr; gap: 3px; aspect-ratio: 1` —— 整卡宽度自适应，禁固定格宽。
- 悬停 pill（照抄 `heat-tip.ts`）：**整张网格只挂一个提示元素**，pointer 移格时移动它（写 CSS 变量 `--x/--y`），不新建不销毁；文案「8月26日 — 15.9k tokens」；贴边格自动翻边（上/下侧），出现在停留后、离开时立消。

### 2.4 模型页签（P1，照抄 `models.ts`）
- 上半：近 30 天按日堆叠柱（每模型一色，颜色由 model id 哈希决定、跨天稳定，不随排名变——`model-colors.ts` 的 categorical 规则）。
- 下半：排行列表（名、input/output 分列、占比条、会话数），前 6 行 + 「展开更多/收起」。列表跟时间档，图不跟。

## 3. 数据映射（Hermes `state.db` → UsageReport 概念对照，实际接口见 §9）

契约直接复用 DSH 的 `UsageDay / UsageModel / UsageReport` 字段名（camelCase，`cacheRead/cacheWrite`）。

| UsageReport 字段 | SQL 来源 |
|---|---|
| days[].date | `date(first_seen,'unixepoch','+8 hours')` |
| days[].input/output/cacheRead/cacheWrite | `session_model_usage` 四列按日 SUM |
| days[].calls / sessions | 同表 `SUM(api_call_count)` / `COUNT(DISTINCT session_id)` 按日 |
| days[].models{} | 同表按 (日, model) GROUP BY 的 tokens |
| days[].hours[24] | `messages JOIN sessions` 按 (日, `strftime('%H', timestamp,'unixepoch','+8 hours')`) 计数填 24 格 |
| hours[24]（全局） | 同上按窗口聚合 |
| models[] | 按 model GROUP BY 四桶 + calls + sessions + last_seen |
| totals | 窗口内各列 SUM + activeDays + 去重 sessions |

**决策点（默认值已定，维护者可改）**：
- **D1 Token 口径**：默认含缓存四桶和（与 `hermes insights` Overview 一致，也即 DSH 的 homeDayTokens 口径）；卡片悬停 tooltip 同时给 fresh I/O（input+output）。模型页签里分列展示，缓存占比可自见。
- **D2 辅助任务**：background_review / compression / title_generation / approval（`session_model_usage.task` 非空行）**计入总量**，但在模型页签单列一个「辅助任务」分组，不静默隐藏。
- **D3 会话入窗判据**：用 `started_at`（与 DSH 会话归属一致、与 dashboard analytics 一致）。已知代价：跨天长会话整段计入起始日——接受，与上游行为等价。

## 3.5 呈现形态（维护者 2026-11-24 裁定：路径 A + 侧栏功能页；同日两条 BUG 修正见 §3.6）

**主界面「接管」裁定 = 路径 A（贡献式挂件，不碰 core 主界面）。** 取证结论（v0.22 桌面端源码实查）：

- `Thread` 空态三分支写死在 `components/assistant-ui/thread/index.tsx:166`：
  `intro ? <Intro/> : sessionId ? <ChatEmptySlot/> : null`。点「新会话」= 无 sessionId 的 fresh draft，走 core 的 `Intro`（词标+tagline，`components/chat/intro.tsx`），**该分支没有任何插件贡献位**，唯一开关是 Appearance 的 `introSplash` 布尔（关掉只会留白，插件填不进去）。
- `CHAT_EMPTY_AREA`（`chat.empty`）官方语义是「会话已存在但转录为空」，接管不到冷启动那一刻；且 hermes-bots 已占用该位，多插件认领同一会话是并排渲染不是抢占。
- 自绘 fixed 层盖 `Intro`（路径 C）技术上可行但属跟版本升级作对，**否决**。

所以路径 A 的落点 = **`composer.underside`**（`src/app/chat/composer/contrib.ts:33`；挂载点在 `composer/index.tsx:1566`，位于整个 composer 之下、无 chrome），与 DSH 的 `conversation.input.dock` 行为同构。显隐门控不读 DOM、走 SDK 状态原子（`host.state`）：

```
showDock = (focusedStoredSessionId == null || activeSessionId == null)
```

- fresh draft（`threadKey === 'new'` 路径）下 composer 一直挂载，underside 常驻可见 → 视觉上「新会话主页出现用量看板」，达成接管观感。
- 进入任一有转录的会话后原子给出 sessionId → 挂件让位，不污染对话流。
- 挂件形态 = **紧凑条**：六卡缩成一行关键数字 + 26 周热力图（同 §2.3 规格），整条可点，点击 `host.navigate('/usage')` 进功能页看完整版。「问 AI 之前先看一眼」就是 DSH dock bar 的原始职责，不做折叠按钮（未实现功能不露头原则）。

**侧栏功能页（维护者追加需求）**：insights 六卡 + token 热力图拼成一页，注册位与 agent-trace-viewer 完全同形：

- `ctx.register({id:'page', area: ROUTES_AREA, data:{path:'/usage'}, render})`
- `ctx.register({id:'nav', area: SIDEBAR_NAV_AREA, data:{path:'/usage', label:'Usage', codicon:'graph'}})` —— 侧栏顶栏一行，点开即全屏页。
- 页内 = 概览页签（六卡 + 26 周热力图 + 时间档三钮）+ 模型页签（P1）。即 §1 P0 交付物全部落在这一页，dock 是它的紧凑投影。

## 3.6 v0.2 两条 BUG 修正（维护者 2026-11-24 上午裁定，对照 DSH claude-home-dark.png）

**BUG1：看板不许挤在输入框下面，要像 Claude Desktop 那样贴在空会话空白区。**
- v0.1 的 `composer.underside` 紧凑条方案废弃。
- v0.2 机制：`composer.underside` 贡献位仍注册（借它的生命周期），但其 render 出的 wrapper div 在 `useEffect` 里**重挂父节点**（`appendChild` 活节点，非克隆）到 `[data-slot="composer-bounds"]`（运行版实证 `position:relative`），绝对定位 `top: calc(50% + 96px)`、水平居中、`min(720px, 100%-48px)` 宽——落在 Intro 问候语下方的空白区。React 保持子树所有权（hooks/事件/重渲染照常），贡献卸载时节点随 React 移除；MutationObserver 负责 core 重建 composer-bounds 时重锚。
- 取证依据：插件 SDK 193 个导出**无 createRoot/createPortal**（运行版 bundle 实查），`__HERMES_REACT__` 只有 React 核心——独立 React root 方案不可行，重挂父节点是唯一不越权的路。
- 门控不变：`focusedStoredSessionId == null && activeSessionId == null` 才显示；进会话即 `display:none`。
- 看板内容 = 完整 BoardPanel（概览标题 + 时间档 + 六卡 + 流式热力图），默认档「全部」（对齐 DSH 截图）。

**BUG2：Usage 页不是暴力放大，是左热力图卡 + 右模型排行双栏。**
- 左栏：正常尺寸热力图卡（DSH home-overview.css 几何：六卡 12px 标签/13px 值、5px 8px 内距、4px 间隙；热力图 14px 固定格 × 26 周，卡宽约 440px）。
- 右栏：模型用量排行，每行 = 圆形头像（FNV-1a 哈希取色，DSH model-colors.ts 同算法，10 色轮 hsl）+ 右上白字加粗模型名 + 右下进度条（对榜首归一）+ 条后「X K/M/B Tokens」（悬停给原值与占比）。前 6 行 + 展开更多/收起（HOME_MODEL_ROWS=6）。
- 排行跟时间档；热力图恒 26 周（§2.1 契约不变）。
- 窄窗 flexWrap 自动换行成上下排。
- 模型页签的堆叠柱状图仍是 P1 未做；排行列表以本双栏形式提前交付（维护者点名要的）。

## 3.7 v0.3 两条 BUG 修正（维护者 2026-11-24 ~11:21 截图报障）

**BUG-A：进会话后看板不隐藏，盖住对话。**
- 根因：v0.2 门控 `focusedStoredSessionId == null && activeSessionId == null` 在运行版 0.23.3 的主聊天态不成立（minified bundle 取证：两原子经 preview/session chunk 多层 computed，主聊天选中态与源码假设不符）。
- 修正：**主门控改读 core 自有的 `data-intro-holding` 属性**（`composer-bounds` 上，运行版实证 `yt = z ? '' : void 0`，z = intro playing && primary && freshDraftReady）——它只在 Intro 占据空白区时存在，会话一开即摘除，定义上等价「新会话空白态」。原子门控降为辅助否决。MutationObserver 监听属性/DOM 变化即时重判。
- 教训：跨版本门控优先用 core 打在 DOM 上的状态标记（属性/类名），其次才是 store 原子——原子语义随版本漂移，DOM 标记是渲染结果的直接证据。

**BUG-B：看板太高、落位太低，热力图压到输入框。**
- 根因：v0.2 用 `top: calc(50% + 96px)` 魔法常数 + 720px 宽流式 aspect-ratio 网格（≈200px 高），总高超出空白区。
- 修正：**几何实测自适应**。每次布局测量 intro 底边与 composer 顶边（`[data-slot="composer-root"]`，缺省回退 `--composer-measured-height` CSS 变量），格子尺寸 = `clamp(floor(min((宽-97)/26, (availH-142)/7)), 6, 14)`；板顶 = intro 底 + 14px。空间不足 6px 格时整板隐藏，绝不溢出。
- 数值验证（node）：1440p → 14px 格余 184px；1080p → 14px 格余 14px；intro 偏高 → 自动 10px 格余 2px；小窗 → 隐藏。
- 高度预算口径：padding 20 + border 2 + header 22 + gaps 12 + tiles 84 + grid 内 gap 12 = 152，预算常数 142 留网格底 gap 作余量。

## 4. 插件结构与工程约束

unified 包（参照 agent-trace-viewer / better-pricing 先例）：

```
Data/plugins/custom-plugins/desktop-usage/
├── PROMPT.md            # 本需求书（坑追加文末）
├── plugin.yaml          # name/version/description/kind
├── __init__.py          # register(ctx) 空实现也必须有
├── dashboard/
│   ├── manifest.json    # tab.hidden: true（只出 API 不抢 Dashboard 页签）
│   └── plugin_api.py    # FastAPI router：GET /report
└── desktop/
    └── plugin.js        # 半编译 ESM：ROUTES_AREA 页 + SIDEBAR_NAV_AREA 入口
```

硬性约束：
- `plugin_api.py` 开库一律 `PRAGMA query_only = ON`（uri `mode=ro` 更稳），路径从 HERMES_HOME 解析，不写死盘符。
- `plugin.js`：只 import `@hermes/plugin-sdk`/`react`/`react/jsx-runtime`；UI 全用 `jsx()/jsxs()`，**禁 JSX 语法**；主题全走 `var(--ui-accent)` 等 CSS 变量，禁硬编码色；定时器/监听一律 `ctx.setInterval/ctx.addEventListener`，卸载走 `ctx.onDispose`；**禁 render 期 setState**（React #301 死循环）。
- API 响应一次给全历史三组聚合行；桌面端按自然日筛范围并计算六卡、热图和排行。
- 数据非实时：进入页面时按 60 秒缓存有效期重新验证，当前来源变化时重查，也可手动刷新；不轮询。
- Settings 位：按 DIY 插件规范①，P1 起若有开关（如尺规行 `show_yardstick: false` 默认关）放 `plugins.entries.desktop-usage.settings`，逐键自动补齐；首版无介入型功能，可以零 settings。
- README.md 必写：每个功能展示什么数据、口径、改设置会引发什么（规范⑤）。
- 部署生效路径：改 `plugin_api.py` 需**重启整个桌面应用**（后端路由只在 serve 启动时挂载）；改 `plugin.js` ⌘K「Reload desktop plugins」热载即可。Electron 主进程把 `desktop/` 拷进 `Data/desktop-plugins/<id>/`，源头更新后要触发 Rescan/重启才同步——开发期直接编辑拷贝目录或用 symlink 包。

## 5. 验收标准

1. **对账**：插件六卡数字与本文件 §6 基准 SQL 逐位一致（数据每日在动，允许当天窗口漂移，30 天/全部档历史值必须全等）。
2. 三档切换：六卡随档变，热力图**不变**、图**不变**（2.1 行为契约）。
3. 空库模拟：range 选一个无数据窗口 → 六卡显示 0 或 `—`（按 2.2 三态规则），热力图全空色、无 NaN。
4. 主题：切 light/dark、换 accent 色，热力图色阶与卡片跟随，无残留硬编码。
5. 禁用/热重载插件后 `document.body` 无遗留节点、无叠加定时器。
6. 全程零写入 state.db（ro 模式打开即证）。

## 6. 基准对账 SQL（自然日口径）

```sql
-- :from_day 和 :through_day 是含首尾的北京时间日期（YYYY-MM-DD）。
-- 7/30 天从今天倒推 6/29 天；全部从 0000-01-01 到今天。
WITH session_days AS (
  SELECT id, date(started_at,'unixepoch','+8 hours') day FROM sessions
), cohort AS (
  SELECT id, day FROM session_days WHERE day BETWEEN :from_day AND :through_day
), message_hours AS (
  SELECT CAST(strftime('%H', m.timestamp,'unixepoch','+8 hours') AS INTEGER) hour
  FROM messages m JOIN cohort c ON c.id=m.session_id
), amounts AS (
  SELECT date(first_seen,'unixepoch','+8 hours') day,
         COALESCE(input_tokens,0)+COALESCE(output_tokens,0)+COALESCE(cache_read_tokens,0)+COALESCE(cache_write_tokens,0) total
  FROM session_model_usage
)
SELECT (SELECT count(*) FROM cohort) sessions,
       (SELECT count(hour) FROM message_hours) messages,
       (SELECT COALESCE(sum(total),0) FROM amounts WHERE day BETWEEN :from_day AND :through_day) tokens,
       (SELECT count(DISTINCT day) FROM cohort) active_days,
       (SELECT hour FROM message_hours WHERE hour IS NOT NULL
        GROUP BY hour ORDER BY count(*) DESC, hour LIMIT 1) peak_hour;
```

## 7. 坑清单（源码/实测取证，实现前先读）

- **P1** `session_model_usage` **没有 `started_at`**，时间列是 `first_seen/last_seen`（Unix 浮点秒）。写 `substr(first_seen,1,10)` 切出的是垃圾。按日用 `date(first_seen,'unixepoch','+8 hours')`。
- **P2** `input_tokens/model` 等列 `sessions` 与 `session_model_usage` 同名，JOIN 必加表前缀，否则 `ambiguous column name`。
- **P3** 高峰时段的口径：DSH 用「结算小时」，本实现用**消息落库小时**（`messages.timestamp`）。两者数值接近但不必强相等，验收按 §6 SQL 口径。
- **P4** `sessions.message_count` 是结算列、未 flush 会话偏小；消息数一律数 `messages` 表。
- **P5** 最常用模型的 task 过滤：**主会话行 `task=''`（空字符串），不是 `'chat'`**。用 `task='chat'` 过滤会查出 None（实测踩过）。
- **P6** source 分桶陷阱：桌面端入口历史上有 `desktop/local/gui` 三个 source；本看板不做平台维度，按全库统计即避开。将来若加平台页签，先合并三类再比（详见 hermes-token-usage-forensics 技能）。
- **P7** DSH 色阶是「混进空底」而非「独立五色」——直接抄五个 hex 会丢掉"最浅级比空格实"的性质，必须用 color-mix 结构。
- **P8** `plugin.js` 顶层不许 await（10s 求值死线）；拉数据放 `register` 的组件 useEffect 里。
- **P9** 一个会话多模型轮换会在 `session_model_usage` 各占一行，模型榜按 (model) 聚合天然正确；但若按 session 计数要 `COUNT(DISTINCT session_id)`，别拿行数当会话数。

---


## 8. v0.4 增量需求（2026-11-25，维护者确认后开工）

与前节冲突处以本节为准，旧节保留作历史。

- **首页不显示 / 卸载报错**：桌面主窗口点「新会话」、问候语正常显示且空间足够时，看板必须出现在问候语和输入框之间。进入已有会话、发出首条消息后让位，矮窗放不下就隐藏；切回新会话、恢复窗口大小后重新显示。不搬动 React 管理的节点；切会话、禁用、热重载都不得抛错或留下节点。
- **模型排行标明 provider**：模型名后紧跟灰色斜体括号，如 `model (我的线路)`。用使用记录上实际保存的后端 `base_url` 与当前 profile 的 `custom_providers[].base_url` 唯一匹配，显示配置项的 `name`；不信 Hermes 的 `billing_provider` 或其他 provider 字段，不凭模型名猜。只忽略首尾空白和 URL 末尾 `/` 等不改变路由的差异，不按域名模糊匹配。无 URL、无匹配或同一 URL 对应多个名字时标「未知来源」。同名模型经不同线路调用时分别计量，时间档和展开操作保持原行为。匹配在后端完成，前端只收到显示名和聚合值，不收到 URL、密钥或完整配置。
- **最常用模型卡**：对所选时段内的 `task=''` 记录，先按模型跨天汇总调用量，再选第一名；独立于按 Token 排序的右栏。

### 8.1 验收（续 §5 编号）

7. 大窗新会话可见；切旧会话或发首条消息时隐藏；矮窗隐藏，恢复后显示。用宿主同结构验证可见布局；禁用/热重载后无 `removeChild` 错误、无残留。
8. 使用两条同名模型记录，实际 URL 指向两个配置名，伪造的 `billing_provider` 与它们不符。榜单必须各计各的 Token，模型名后显示各自的灰色斜体括号；不命中或命中歧义时显示「未知来源」，响应不泄露原始 URL 或密钥。
9. 跨天模型用例：A 在一天调用 10 次、B 两天各 6 次，所选时段覆盖两天时六卡显示 B；辅助任务的调用不影响这张卡。

### 8.2 实现取证与回归

- 首页旧版盯着 `data-intro-holding`，而宿主把它用于首次引导动画；正常新会话由 `shouldShowIntro` 决定是否渲染 `aui_intro`。量问候语内容（排除外层为输入框预留的 padding）和输入框停靠区，按实际剩余空间摆放，不改挂件的父节点。真实浏览器回归覆盖无引导标记的正常首页、点选时间档、切会话、缩窗恢复和卸载重挂。
- 当前 Hermes 已把 `custom_providers` 迁为 `providers.<key>.api`。两种写法均可匹配，前者读取 `name`，后者优先读取 `name`，未显式命名时用配置键；两个不同配置名匹配同一 URL 时显示未知。沿用 `session_model_usage.billing_base_url` 已保存的归属，不回填或重算历史调用。后端每份报告以短 ID 区分 URL，前端只拿配置显示名、分组 ID 和计数。
- `tests/test_report.py` 有故意写错的计费 provider、同域不同路径、路径区分大小写、歧义和无匹配的样本；`tests/desktop.test.cjs` 验证页面显示和跨天计数。版本生效须让宿主重新载入 Python 后端。

## 9. 审查修正（现行口径）

- `GET /api/plugins/desktop-usage/report` 返回 `tz`、`usageRows`、`sessionRows`、`messageRows`。同一只读事务聚合；结构不兼容返回 503；不可解析的日期、消息小时不进入报表。没有 `range` 参数，线路显示名与短 ID 不携带原 URL 或密钥。
- 时间档按北京时间自然日，含今天，排除未来记录。`sessionRows` 和消息落窗使用会话 `started_at`，消息高峰取消息自身小时；Token、模型归属使用聚合行 `first_seen`，跨午夜仍计入该行首日。现有历史表无法精确补出真正的日用量。
- 时间档只筛六卡和排行。热图恒为本周及之前共 26 周，视觉保留格子位置；只有已有成功快照且日期落在覆盖范围内，才提示数字。刷新失败保留上一份成功快照。
- 当前来源由存储 profile 与活动网关共同决定；来源变化时丢弃旧数据，晚到响应不能写回新来源；同一来源共用在途请求，重新进入页面按 60 秒有效期重新请求。日期计算与网络刷新分开，不做轮询。
- Usage 页窄窗热图按宽度缩放，保留主题色阶，可用原生日期控件查询精确数字。其模型排行已交付，分模型堆叠柱图保持后续范围。
- 首页挂件必须能在宿主的输入框 Portal 先挂载、后接入聊天面板时恢复测量。浮动输入框离开聊天面板时隐藏；回停靠位后重新测量。回归覆盖此顺序、热图确实存在以及解绑清理。

## 10. v0.5 增量需求：成本 × 榜单分数点云图（2026-11-29，仅需求，未开工）

与前节冲突处以本节为准，旧节保留作历史。

### 10.1 目标与落位

- Usage 功能页在现有内容（概览：六卡 + 26 周热力图；模型排行列表）**下方**追加一张「成本 × 榜单分数」点云图卡：横轴成本、纵轴榜单分数，**一个点 = 一个模型**。
- 点集 = **本机用过的模型列表（§9 report 的 models 聚合）与外部榜单拉取的模型列表合并**；只要某模型在任一分数源有分就显示，缺另一源的分或缺个别字段不影响出点（缺失显示 `—`，不渲染成 0，沿用 §2.2 三态契约）。
- 首页挂件**不加**此图（空间预算见 §3.7，放不下）；只落 Usage 功能页。窄窗时随现有 flexWrap 规则整卡换行。

### 10.2 数据来源（写死口径，禁止含糊标「榜单分」）

| 源 | 榜单 | 字段与口径 | 获取通道 |
|---|---|---|---|
| **Arena.AI（LMArena）** | 官方 HF 数据集 `lmarena-ai/leaderboard-dataset` 的 **text 分榜 overall 总榜**（人类盲测偏好 Elo，Bradley-Terry） | `rating`（Elo 分）+ `rating_lower/upper`（置信区间）+ `vote_count` + `rank`；必须过滤 `category=='overall'` 且 `leaderboard_publish_date==max`（文件叠多发布日×多类目） | parquet 经 hf-mirror → huggingface.co → datasets-server 降级链；周更，图注必须标发布日 |
| **Artificial Analysis** | **Intelligence Index**（agentic/coding 加权综合指数，非 Elo） | `index`（指数分）+ `task`（cost per task，USD）+ `input/output`（$/1M token 标价）+ `blended`（3:1 混合价） | 官方免费 API `/api/v2/language/models/free` **需 x-api-key（匿名 401，2026-11-29 实测）**；无 key 走 `terryds/bestvaluemodel` 6h CI 快照镜像（jsDelivr → raw.githubusercontent → ghfast.top → gh-proxy.com，本机前两条被重置，gh 代理必须入链），图注标快照 `fetched_at` |

- 两源分数**不可线性互换**（Elo 是对话偏好，Index 是 agentic 加权）：纵轴一次只显示一个源的分数，提供源切换（Arena Elo / AA Index），禁止把两者混进同一条纵轴或自行折算。
- 横轴成本口径可切换：AA `blended`（$/1M token，3:1）或 AA `task`（USD/任务）。两种成本语义差数倍，**禁混一条轴**；切换时全图重算。AA 无成本数据的模型在成本轴上无法定位——这类点沿纵轴分数排布在图表左侧独立的「无成本数据」泳道，不猜价、不剔除。
- 抓取实现直接复用已验证脚本 `Nest/leaderboard-fetch/fetch_leaderboards.py` 的配方（stdlib-only：parquet 解码器 + 双源降级链 + overall/最新发布日过滤），移植进 `dashboard/plugin_api.py` 侧或独立模块；榜单数据缓存在插件自己的数据目录，**零写入 state.db**（ro 契约不变）。刷新遵循 §9 纪律：进页按有效期验证、可手动刷新、不轮询；全链失败用陈旧缓存并在卡片上显式标注数据时点与降级状态，不静默。

### 10.3 名称对齐（本机模型 ↔ 榜单模型）

- 本机 model id（如 `qwen4-max`、带 provider 前缀或日期尾巴）与榜单名（如 `Qwen4-Max (High)`）需归一化后匹配：小写、去 `(Default Fallback)`、提取推理档位（max/xhigh/high/medium/low/…）、去 `YYYYMMDD`/`MMDD` 日期标签、非字母数字折叠——配方沿用 `Nest/killline/killline_live.py` 已验证的 `norm()` 逻辑。
- 匹配质量分级：`effort`（基名+档位全中）/ `cross-version`（基名中、日期标签不同）/ `base-only`（仅基名）。点的 tooltip 必须标明匹配级别；`base-only` 视觉弱化（空心/半透明），不与可靠匹配混同。
- 匹配不上的本机模型：若两源均无分则不出点（「有分数的才显示」）；榜单侧未匹配到本机记录的模型照常出点（点集是并集），视觉区分「本机用过」与「仅榜单」（如实心 vs 空心、或本机点描边高亮，具体形式实现层定）。
- 同名模型经不同线路调用的（§8 provider 归属），点云按**模型本体**合并为一个点（榜单分数与线路无关）；tooltip 里列出本机各线路的用量分摊。

### 10.4 硬约束（续 §4）

- 前端契约不变：`jsx()/jsxs()`、禁 JSX 语法、主题走 CSS 变量、禁 render 期 setState、顶层禁 await；点云用内联 SVG 自绘（同 killline 部件先例），不引入图表库依赖。
- 后端新增榜单抓取端点（如 `GET /api/plugins/desktop-usage/leaderboards`）与 report 端点分离；只读开库约束照旧；AA key 若启用从环境变量/secret settings 读，禁入日志与前端响应。
- Settings 位（DIY 规范①）：本功能属显示型非介入型，默认可开；若加开关（如 `show_leaderboard_scatter`）放 `plugins.entries.desktop-usage.settings`，逐键自动补齐。
- 图注必须常驻可见：当前纵轴源与榜单名、Arena 发布日 / AA 快照时间、成本口径、匹配点数统计（可靠/弱匹配/仅榜单/无成本泳道各多少）。

### 10.5 验收（续 §8.1 编号）

10. 点云卡出现在 Usage 页热力图与模型排行下方；首页挂件不出现该图；窄窗整卡换行不溢出。
11. 纵轴切 Arena Elo ↔ AA Index：同一模型两种分数不同、点位随之变化；图注榜单名同步切换；任何时刻纵轴只有单一源。
12. 成本轴切 blended ↔ task：点位重算，两口径下同模型横坐标不同；AA 缺成本的模型进「无成本数据」泳道而非被丢弃或按 0 计价。
13. 本机用过但仅单源有分的模型出点，缺失字段 tooltip 显示 `—`；两源皆无分的本机模型不出点；仅榜单模型出点且视觉可区分。
14. 名称对齐样本：带日期标签/推理档位/`(Default Fallback)` 的构造用例，匹配级别标注正确；`base-only` 点视觉弱化。
15. 断网/镜像全灭演练：卡片显示陈旧缓存 + 显式降级标注（含数据时点），不空白、不冒充新鲜数据；恢复后手动刷新数据时点更新。
16. 全程 state.db 零写入；前端响应与日志不含 AA key；禁用/热重载后无残留节点与定时器。
17. 对账：图中任一可靠匹配点的 Elo/Index/成本值与 `fetch_leaderboards.py` 当期输出 CSV 逐位一致。

### 10.6 本期不做（防下轮重新论证）

- ✗ 斩杀线/Pareto 前沿/点选击杀关系——killline 项目已有完整版（`Nest/killline/`），本图只做朴素点云；要高级交互去开 killline，不重复建设。
- ✗ Arena 其他分榜（webdev/vision/agent 等 25 个）切换——首版只取 text overall；数据结构预留 board 字段即可。
- ✂ 实时价格源（OpenRouter 等）混入成本轴——本期成本只认 AA 两口径，避免三源口径打架。
- ✗ 榜单历史趋势/时间轴回放——数据集有 full-*.parquet 历史层，本期不做。

### 10.7 待维护者裁定（各附推荐默认，可整批驳回）

- **Q1 无成本泳道**：推荐左侧独立泳道（如上）；备选=直接不显示无成本点。
- **Q2 默认轴组合**：推荐纵轴 AA Index + 横轴 blended（覆盖面大、本机模型命中率高）；备选=Arena Elo + task。
- **Q3 榜单刷新有效期**：推荐 24h（Arena 周更、AA 镜像 6h 更，24h 足够）；备选=跟随现有 60s 缓存纪律（会给镜像站带无谓压力，不推荐）。

### 10.8 实现状态（2026-11-29 夜，v0.5 交付）

- **已实现**：Q1/Q2/Q3 按推荐默认落地（左侧无成本泳道；默认 AA Index × blended；榜单缓存 24h）。维护者可整批驳回后返工。
- 后端 `dashboard/leaderboards.py`（自包含 stdlib-only，移植 `Nest/leaderboard-fetch/fetch_leaderboards.py` 解码器与降级链 + killline norm/datetag 配方）；`plugin_api.py` 追加 `GET /leaderboards`（`?refresh=1` 强刷），`/report` 前 8207 字节与备份逐位一致。缓存 `$HERMES_HOME/plugin-data/desktop-usage/leaderboards-cache.json`；刷新预算 30s、首抓 90s、失败回陈旧缓存显式标注、无缓存全灭 503。AA key 仅环境变量 `AA_API_KEY`，errors/日志脱敏。
- 前端 `desktop/plugin.js`（1038→1592 行）：独立 leaderboards store（scope/单飞行/失败保留旧快照/TTL 24h，进页即按有效期验证——子代理初版的「pointer 首次移入才拉」偏差已由集成方修正回契约语义，旧测试 mock 相应加了 `/leaderboards` 路径分流）；SVG 点云卡只挂 UsagePage，纵轴源/成本口径双切换、无成本泳道、`data-local`/`data-weak` 可断言属性、单 pill tooltip、常驻图注（榜单全名/发布日/快照时间/口径/点数/陈旧标注）。
- 契约冻结件 `docs/LEADERBOARDS-CONTRACT.md` + 夹具 `tests/fixtures/leaderboards.sample.json`。
- **验收实测**（验收项 10–17）：Python 27 条 unittest 全绿（含 norm/合并分级/缓存四路径/契约形状）；浏览器真渲染新套件 12 条 + 回归 9 条全绿（Edge + esbuild + react-dom）；真实联网冒烟 Arena 427 行（2026-11-22 期，hf-mirror）+ AA 140 条（快照 2026-11-29T07:24Z，ghfast.top；jsDelivr/raw 连接重置如实入 errors）；520 点、joined 49、本机 48 模型命中 21；验收项 17 对账：427 Arena 点 + 142 AA 引用与 `fetch_leaderboards.py` 当期 CSV 逐位一致零差异；TestClient `/leaderboards` 200、`/report` 677 行无恙。验收脚本与真实响应留档 `Data/cache/scratch/lb-integration/`。
- 已知边界：本机↔点匹配中「无档无日期同名」记 effort、「单侧日期标签」记 base-only（契约未写死的边角，代码注释已说明）；Arena 分数四舍五入 1 位小数与 CSV 同源。
- **生效条件**：`plugin_api.py` 变更需重启桌面应用后 `/leaderboards` 才挂载；`plugin.js` 走桌面半副本刷新（Rescan/重启）。

### 10.9 v0.5.1 增量（2026-11-30，维护者反馈三项已落地）

- **右侧模型列表**（修「图里极难导航」）：两栏布局，列表按当前分数源降序 + 搜索框（过滤行并淡化不匹配点）；悬停/聚焦行放大对应点并把 tooltip 定位到点上。
- **点缩小一圈**：r 5.5→3.5（激活 6）。
- **本机配置高亮 + 「仅显示本机」开关**：config.yaml providers 模型清单（只读，`cn:`/`org/` 前缀变体参与匹配）→ 配置点 accent 外圈 + tooltip 配置线路；开关收窄点集到本机用过 ∪ 已配置。配置读取失败降级无高亮不阻塞。
- 契约增量见 `docs/LEADERBOARDS-CONTRACT.md` v0.5.1 节（point.config、stats.configured*、`data-ring-for` 等新断言属性）。
- 验收：Python 33 条全绿（新增 collect_configured_models/配置 join 6 条）；浏览器 25 条全绿（点云 16 = 回归 12 + 新增 4，旧 9 无恙）；真实端点 62 个配置 id 命中 43、28 点带环，多线路 providers 合并正确。
- 版本号统一 0.5.1。坑：外圈若与主圆共用 `data-model-key` 会使旧 strict-mode 选择器命中 2 元素——外圈键改 `data-ring-for`（9 条回归曾因此全红，改后全绿）。

### 10.10 v0.5.2 增量（2026-11-30，维护者再提三项；§10.6 两项排除就此由维护者亲手撤销）

- **点击选中**：右列表行与「模型用量排行」行都可点击选中图中模型（模块级 selection store）；local 载荷新增 `models` 原始名数组支撑排行反查；反查无命中发 info 通知。
- **斩杀区**：选中点右下画「斩杀区」（分数更低成本更高的点，accent 淡填充）、左上画「被斩杀区」（分数更高成本更低的点），带计数与标签；无成本点不参与比较；两条虚线引导线读数。
- **帕累托前沿虚线**：当前纵轴源×成本口径下的非支配点集连线（killline 语义，图内轻量版）。
- 严格支配语义（分数严格大于且成本严格小于），与 killline 项目判定一致；§10.6 原排除的「点选击杀关系/帕累托前沿」两项由维护者 2026-11-30 反馈亲启。
- 验收：Python 34 条（新增 local.models echo）+ 浏览器 28 条（点云 19 = 回归 16 + 新增 3，旧看板 9）全绿；真实端点 19 个本机点均带原始名，含同点多名合并（Qwen3.8-Max ← qwen3.8-max + qwen3.8-max-0902）。
- 坑：SVG `<g>` 元素上 Playwright `innerText` 抛「Node is not an HTMLElement」，断言文本一律 `textContent`；测试点击排行行勿用 `getByText().first()`（页面可能存在同名文本节点），用 `data-usage-model` 钩子。
- 契约增量见 `docs/LEADERBOARDS-CONTRACT.md` v0.5.2 节。版本号统一 0.5.2。

### 10.11 v0.5.2 修复增量（2026-11-30 同日整改，维护者点名的两处语义修正；版本号仍 0.5.2）

- **选中态稳定化**：`pN` 不是跨响应稳定模型——刷新重排/换源后旧选中会错移到别的点。selection store 改存 `{scope, identity}`（identity=源+原始模型名+org 的稳定序列化，按当前点集重解析 `pN`；同 identity 多命中视为歧义不选中）。切连接/profile 一律清选中（允许"切 scope 清选中"语义）；刷新后选中点消失也清。榜单响应契约（后端 key 形状）不动。
- **配置高亮接宿主规范化列表型模型**：`collect_configured_models` 复用宿主 `hermes_cli.config_providers._normalize_provider_models` + `is_provider_enabled`，与 `/model` 选择器同一口径：list 形态 `models:`、`[{id|name}]` 行、哨兵键剥离都支持；`enabled: false` 禁用线路不计不亮。宿主模块缺席时回落旧宽松解析（只 dict/list）。
- 验收：Python 36 条全绿（新增 host 列表形态/禁用线路 + 宿主模块缺席回落 2 条）；浏览器点云 22 条全绿（新增 pN 重排跟随 + connection/profile 双清选中 3 条），旧看板 9 条无恙。
- 坑：假 HOME 跑 Playwright 时 `LOCALAPPDATA/APPDATA` 也必须重定向——Edge 找不到用户数据目录直接拒启（"DevTools remote debugging requires a non-default data directory"），看起来像浏览器二进制坏了。本机可跑通的备用二进制：`Data/tools/chromium-1248/chrome-win64/chrome.exe`。

## 脱敏记录

- 文首本地参考归档绝对路径改为归档描述，不随包发布。
- 私人称谓改作维护者；旧对账样本中的私人用量统计替换为可复算的 SQL。
