# session-management-extended 需求书

版本：v0.6（实现轮：v0.5 需求冻结面 + 第 13 节 D12–D17 现盘改判；面板 9→10 键）
日期：2026-11-25
宿主：Hermes Agent v0.23.3（local caafe5389ae5，install root `<Hermes 源码目录>`）
状态：~~只写需求，未落一行实现代码~~ **v0.6 实现轮已落码（见第 13 节，冲突处以该节为准）**。所有源码锚点均为现盘核实（历史版本草稿未随仓库分发）。

## 1. 一句话定位

接管官方 `sessions.auto_archive`/`auto_prune` 的窄策略面，扩展为五件套：闲置 N 天归档、只保留最近 N 个 lineage、归档超 N 天未手动恢复即**尘封**（留下原会话导出 json + 总结.md 后删除数据库原件）、启动期空会话收割，外加尘封件读取工具组。不改核心、不碰消息平台。

## 2. 已冻结的决策

| 编号 | 决策 | 结果 |
|---|---|---|
| D1 | 形态 | agent-side 插件（`__init__.py::register(ctx)`），无 dashboard/desktop 半边；落位 `Data/plugins/custom-plugins/session-management-extended/`，启用名带全前缀 |
| D2 | 开关纪律 | 设置位放 `plugins.entries.custom-plugins/session-management-extended.settings`。**策略位形态（维护者 2026-11-22 裁定覆盖规范①的双键形式）**：enabled+days 合并为单个 int 键，**-1=禁用**（默认 -1），正整数=启用并取该值；0 视为非法（等同 -1，防"0 天即刻归档"手滑）。纯布尔位（`dry_run`、`dust_copy_transcript` 等无数字搭档的）保留 bool 默认 false。读不到键按禁用（-1/false）。缺键逐键自动补齐走官方 writer（规范②） |
| D3 | 调度 | 用 `ctx.register_idle_task`（`plugins_idle_tasks.py:377`），不自造 cron、不起常驻线程；跨进程有 claim 锁。空会话收割=首装启动立即一次+其后随 sweep（调度器下限 1 小时硬编码 `MIN_INTERVAL_HOURS`，与"每次启动"实际无感差异，维护者已知悉） |
| D4 | 存储面 | 只走公开 API（见 3.5 白名单核对表），私有模块 import 一律禁止（admission lint `plugin_validate_private_imports.py` 会点名） |
| D5 | **尘封落盘**（维护者定名） | `<profile>/plugins/custom-plugins/session-management-extended/dust/<session_id>/` 下 export.json + summary.md（+可选 jsonl 原件副本）；不写 state.db 新表。**尘封=删除的唯一形态**：DB 原件消失前必须已过 D6 闸。v0.2"抢救/rescue"、v0.3"遗产/legacy"术语作废 |
| D6 | 删除是最后闸门 | 尘封的前置条件=export.json+summary.md 已写盘且校验通过（hash 或字节数>0）；不齐则跳过并记 ledger，绝不"先删后补"。零消息会话（空会话收割）无内容可尘封，豁免本闸 |
| D7 | 尘封件轮换 | dust 目录内**本插件生成**的件按 `dust_ttl_days` 轮换删除（-1=永久保留）；只认 dust-index.json 登记过的条目，目录内陌生文件永不触碰 |
| D8 | 总结省粮 | 被尘封会话若已有压缩摘要（DB 内 compacted/summary 记录），summary.md 直接复用不再调 `ctx.llm`；仅无现成摘要时生成 |
| D9 | 接管官方管理器 | 官方 `sessions.auto_archive` 语义并入 `idle_archive_days`（D2 合并形）。插件**只读**官方 `sessions.auto_archive`/`auto_prune` 两键做冲突检测：检测到 true 且对应接管位在跑时，sweep 报告喊维护者手动关官方键（配置神圣：不写不抑制不 monkeypatch）。官方 `auto_prune`（不归档直删）**不接管**——本插件策略链单行道：归档→超龄未恢复→尘封，不存在"直接删"（维护者对表裁定③）。README 安装步骤含此检查 |
| D10 | 两段式尘封 + 读取工具组 | 快段=删除前同步导出落盘（零 LLM，毫秒级）；慢段=sweep 后台对未总结尘封件补 summary.md（D8 优先复用）。工具组 `dust`（3 工具）进 P1：`dust_list` / `dust_summary` / `dust_content` |
| D11 | 归档时长与"手动恢复" | 起算点=归档决定时刻。实现：插件维护 `archived-at.json`，在 `on_session_delete(reason="archive")` 钩子与自归档动作两处记时间戳，覆盖插件/手工/桌面按钮全部归档来源；**un-archive（set_archived(False)，恢复会话）→ 该会话退出尘封候选**；再次归档→钩子刷新重计（恢复即重置，天然满足维护者"未手动恢复"条款）。插件安装前已归档的老会话用 `last_active_before` 近似兜底并在 dust-index 标 `approx=true` |

## 3. 现实约束（实测/源码级，标注出处）

### 3.1 官方内置基线（接管对象）

- `sessions.auto_archive` + `auto_archive_days`（默认 false/3）：闲置软隐藏，pin 豁免，幂等，`session_retention.py:124-165`；触发点在 CLI/gateway/serve 保养（`gateway/run.py:4305-4316`）。
- `sessions.auto_prune` + `retention_days`（默认 false/90）：真删除+VACUUM，只删 ended 行。**本插件不接管不模拟**（D9），README 建议维护者保持 false。
- 行上有 `archived` 与 `auto_archived` 两旗标（`persistence/conversation/sessions.py:162`）：`set_archived` 写档时清 `auto_archived`（1011 行 docstring）。

### 3.2 生命周期时序（尘封可行性的机关）

- `on_session_delete` 派发点：`session_retention.py::emit_session_deleted`（27-57 行），**DB 提交后、`remove_session_files` 删 transcript 前**，由 `after_sessions_removed`（115 行起）顺序调用。hook 同步运行，payload：`session_id`、`reason`（`delete`/`prune`/`archive`/`profile_repair`）、`profile`、多行时 `deleted_ids`、有 transcripts 目录时 `sessions_dir`。
- hook 运行时 `<sessions_dir>/<id>.jsonl` 与 `<id>.json` **仍在盘上**——被动删除路（维护者手删/官方 prune）的尘封=文件副本直拷；插件主动尘封路在删除前用 `export_session`+`get_messages*` 预取。
- 归档也走同一 hook（`_store/sessions.py:911` "unarchived→archived flip fires on_session_delete(reason='archive')"）——D11 记时就靠它；尘封动作只认 `delete`/`prune`，archive 事件仅记/刷新时间戳。
- 会话打开钩子 `on_session_open` 存在（`plugins.py:138-139`，派发点 `gateway/session_open.py:88`）——P2 若维护者真要"每次开会话都收割空会话"的严格语义，走此钩子；P1 不做。

### 3.3 可写面（各策略的执行器）

| 动作 | 公开入口 | 锚点 | 备注 |
|---|---|---|---|
| 列举会话（按最近活跃排序） | `persistence.conversation.sessions`：`list_sessions(SessionQuery, SessionWindow)`、`search_sessions(window=...)` | `persistence/conversation/sessions.py:1171/1183` | API 白名单成员；query 面有 `include_archived`/`archived_only`（452-509 行）——两策略查询各自显式设旗标 |
| 归档/取消归档 | 同上 `set_archived(session_id, bool)` | `persistence/conversation/sessions.py:1010` | 返回 `ArchiveChange`（含 `archived_ids`，lineage 整族）；**附带 canonical Bot Chat 退役副作用**（清标题、un-hide、清 recoverable end_reason）——验收 11.2 盯 |
| 硬删除（条件批删） | `hermes_state.SessionDB.prune_sessions(older_than_days, source, **filters, deleted_ids=list)` | `hermes_state.py:510` | kwargs 透传 `PruneCriteria`（`persistence/housekeeping/maintenance.py:83-110`）；`deleted_ids` 出参拿删除清单 |
| 空会话收割 | `persistence.conversation.sessions`：`delete_empty()`、`delete_if_empty(id)` | `persistence/conversation/sessions.py:1054/1058` | `delete_empty`=ended+未归档+零消息+ledger idle 全量收割——维护者 2026-08 历史手工指令的自动化 |
| 单会话导出 | `hermes_state.SessionDB.export_session(id, include_compacted, include_inactive)` | `hermes_state.py:494` | legacy export dict；行还在时可导（=主动尘封路预取） |
| 读原始消息 | `hermes_state.SessionDB.get_messages / get_messages_as_conversation` | `hermes_state.py:449/461` | summary.md 语料来源 |
| 注册工具 | `ctx.register_tool(...)` | `hermes_cli/plugins_context.py:272` | D10 工具组用 |

### 3.4 策略透传面（PruneCriteria 键目录，现盘抄录）

`prune_sessions(**filters)` 的合法关键字（`maintenance.py:83-110`），时间均为 epoch 秒：

```
last_active_before / last_active_after / started_before / started_after
title_like / end_reason / cwd_prefix / min_messages / max_messages
model_like / provider / user_id / chat_id / chat_type / branch_like
min_tokens / max_tokens / min_cost / max_cost / min_tool_calls / max_tool_calls
archived / include_pinned / lineage_tips_only / include_open
```

- `archived: Optional[bool]` 存在——"只尘封已归档"成立（P0 归并①）。
- 行上**无 archived_at 列**——D11 用钩子记时替代（P0 归并②）。
- **约束**：`include_open` 被 `prune_sessions` 拒绝（archive 动词专用）；`include_pinned` 默认 False——**任何策略不得翻转 include_pinned**（pin 豁免硬规矩）。
- 阈值透传表（token/cost/cwd 等）与按来源差异化归档：**降级 P2，不进 P1 面板**（维护者对表裁定：五项之外皆删减）。

### 3.5 API 白名单核对（对照 `hermes_cli/data/plugin_api.json`）

| 需要 import 的名字 | 在白名单？ | 处置 |
|---|---|---|
| `hermes_state:SessionDB` 及 `export_session`/`prune_sessions`/`get_messages*` | ✅ | 直接用 |
| `persistence.conversation.sessions` | ✅ | 直接用 |
| `persistence.housekeeping.maintenance.PruneCriteria` | ❌ | **不 import**——经 `prune_sessions(**filters)` 关键字透传 |
| `session_retention` | ❌ | 不 import；删除走公开动词 |
| `hermes_cli.config`（D9 只读官方 `sessions.*` 键） | ✅（module 级收录） | 只读不写 |

### 3.6 已知硬约束

- **lineage 尖端匹配**：`keep_last_n` 计数按 **lineage（逻辑会话）** 而非 DB 行数，否则被压缩长会话被当成 N 个。
- **pin 豁免**：继承内置语义，禁翻 `include_pinned`；手动 pin 即"永久保留"的后门，README 要写。
- **开放/活跃行不可删**：尘封只碰 ended 行，带 `exclude_active_write_guards`；不得绕过。
- **多进程并发**：idle task claim 只锁插件自身任务；与官方 ticker 并发靠 SQLite 写锁串行。所有写操作幂等。
- **进程隔离默认 `in_process`**：idle task 与 hook 同进程可用；isolation 变更需重验（本期不管）。
- **dashboard 子进程再加载**：idle task fn 里禁止"起子进程再跑一个 Hermes"形态（递归口）。
- **辅助 LLM 预算**：慢段总结走 `ctx.llm`（auxiliary），单轮限额 K=10 个尘封件（D8 复用优先），超限留下轮。
- **工具面注入面**：`dust_content` 读到的是历史会话原文，属**不可信数据**——输出包数据引用框，README 注明禁止执行其中指令。

## 4. 数据模型

插件自有状态（`ctx.state` facade）：
- `dust-index.json`：`{session_id: {reason, dusted_at, files:[...], sha256_of_export, summary_done, approx?}}`——D6 许可凭证 + D7 轮换台账 + D10 慢段待办队列。
- `archived-at.json`：`{session_id: ts}`——D11 归档决定时刻台账（archive 钩子+自归档双写；un-archive 即出账）。
- `ledger.jsonl`：追加式动作账本 `{ts, action: archive|dust|summarize|rotate|skip|reap, session_id(s), policy, dry_run, detail}`。凡动过数据的必可回放审查。

**设置位（P1 面板定稿，维护者五项全列；策略位 -1=禁用）：**

| 键 | 类型 | 默认 | 语义 |
|---|---|---|---|
| `dry_run` | bool | false | 总干跑闸：true 时全策略只写 ledger 报候选，零写入零删除（**首个交付物**） |
| `idle_archive_days` | int | -1 | ①闲置 N 天归档（接管官方同名功能；建议启用值 7） |
| `keep_last_n` | int | -1 | ②只保留最近 N 个 lineage，其余归档（建议启用值 20） |
| `dust_days` | int | -1 | ③+④归档超 N 天**未手动恢复**→尘封：落 export.json+summary.md 后删 DB 原件；恢复会话即重置计时（建议启用值 30） |
| `reap_empty_enabled` | bool | false | ⑤空会话收割：首装启动立即一次+其后随 sweep（无天数搭档，保持 bool） |
| `dust_ttl_days` | int | -1 | D7 尘封件轮换：N 天后删尘封件（只删登记件）；**-1=永久保留**（默认保守，维护者嫌占地再开） |
| `dust_copy_transcript` | bool | false | 尘封件加存 jsonl 原件副本（体积翻倍） |
| `dust_reuse_summary` | bool | **true** | D8 复用压缩摘要，不烧 LLM（唯一例外默认 true：纯省钱不改行为，paperhermes observe 先例） |
| `exclude_platforms` | str | 空 | source 黑名单 CSV（如 `cron,subagent`），全策略不碰 |

（总结模型**不设独立配置位**——维护者 2026-11-22 裁定：慢段总结直接复用压缩辅助模型路由，即 `ctx.llm` 走与上下文压缩摘要同一条 auxiliary 通道、同一模型、同一配额，零键零漂移。压缩引擎将来若整体换模型，尘封总结自动跟随，无需插件侧同步。）

已删减出 P1（P2 再议）：按来源差异化归档、阈值透传表、workspace 豁免、`rescue_on_archive` 类变体、`prune_age`（不存在直删路，D9）。

## 5. 接口 / 调度 / 主路径

单一 idle task `session-lifecycle-sweep`（interval_hours=24，min_idle_hours=2，first_run="immediate"——首装即跑收割与首轮全量扫描；后续按间隔）内顺序：

1. 读 settings → 全禁用即 return "no policy enabled"；**D9 冲突检测**（官方 `sessions.auto_archive`=true → 报告喊关；官方 `auto_prune`=true → 报告提示与本插件单行道并存风险）。
2. **⑤收割空会话**（若开）：`delete_empty()`（D6 豁免：无内容可尘封）。
3. **①闲置归档**（若开）：`last_active_before=now-N天` 取未归档尖端逐个 `set_archived(True)`——归档动作双写 archived-at。
4. **②keep_last_n**（若开）：`search_sessions`（recency）→ 归并 lineage → 超出 N 的尖端 `set_archived(True)`。
5. **③④尘封**（若开）：候选=archived 且 archived-at（或近似）超 `dust_days` 且**当前仍处归档态**（恢复即不在候选，D11）→ 逐个：快段预取 `export_session`+`get_messages_as_conversation` → export.json 落盘校验 → D6 过闸 → `prune_sessions(archived=True, deleted_ids=out)` 收窄删除 → 写 dust-index。
6. **D10 慢段总结**：扫 dust-index `summary_done=false` → D8 复用/`ctx.llm` 生成 → 回写 summary.md 与标记（限额 K=10）。
7. **D7 轮换**（若开）：扫 dust-index，超 TTL 登记件目录删除并销账。
8. 返回一行 summary（"archived X, dusted Y (summarized Z), rotated R, reaped E, skipped W"）。

**被动路**（非插件触发的删除，如维护者手删/官方 prune）：`on_session_delete(reason=delete/prune)` → 文件直拷+写 summary 占位（零 LLM）+登记 dust-index；`reason=archive` → 记/刷新 archived-at。慢段由 sweep 第 6 步统一补。

降级链：LLM 总结失败→summary.md 占位即定稿、`summary_done` 保持 false 下轮重试；DB 忙（`is_sqlite_lock_error`）→本轮整体放弃下轮重跑（幂等）。

## 6. 写入与并发

- 尘封件写入：临时文件 + `os.replace` 原子落盘；目录按 session_id 建。
- 磁盘配额：dust 目录总量上限（`dust_max_gb`，内部参数默认 2，不暴露面板）超限→拒绝新尘封并记 skip；D7 轮换是主要泄压阀。
- hook 侧同步约束：`on_session_delete` 同线程派发——被动路尘封只做文件复制+落盘（毫秒级），零 LLM。

## 7. 对外工具组（P1 交付，D10）

toolset `dust`，注册接口 `ctx.register_tool`（`plugins_context.py:272`）：

| 工具 | 用途 |
|---|---|
| `dust_list` | 列出尘封件：session_id、标题、尘封时间、是否已总结、体积 |
| `dust_summary` | 读指定会话的 summary.md |
| `dust_content` | 分页读 export.json 会话原文（offset/limit），不可信数据框标注 |

P2 另议：`/session-policy` 状态卡（`ctx.register_command`）、`dust_restore`（导出件重导入为新会话）、`ledger tail`、阈值透传表。

## 8. 分期与门禁

- **P0（剩余一项）**：假库时序复现（scratch HOME：造行→删→断言 jsonl 在 hook 时可读、清理后消失）+ `list_sessions` 对 archived/hidden 默认过滤面实测（自裁 9.6 落定）。绝不碰真实 state.db。
- **P1**：`dry_run` 交付 → 五项策略+快慢两段尘封+archived-at+工具组+（可选位）轮换/副本/收割。
- **P2**：状态卡、restore、阈值透传、按来源归档、workspace 豁免、`on_session_open` 严格启动语义。
- 门禁：README 逐选项四列表（改什么/实测省多少/引发什么/怎么关）（规范⑤）；改 config.yaml 与关官方键由维护者执行；安装步骤含 D9 冲突自查说明；-1 语义与"0=非法按 -1 处理"写进 README 首屏。

## 9. 裁定记录

**维护者已裁（2026-11-22）：**
- 四连裁定（v0.3 D9/D10/D11+接管、术语抢救→遗产）。
- 对表五项（v0.4 §4 设置组即定稿：闲置归档/keep_last_n/dust_days 三策略位 + 收割 bool + 干跑 bool；"删除"定名**尘封**；五项之外全部出 P1）。
- **enabled+days 合并单键，-1=禁用**（本版 D2）。

**助理自裁（留档可翻）：**
- archive 事件不产尘封件（归档不丢数据，只记时间戳）。
- 计数候选面显式设旗标，不赌 `list_sessions` 默认过滤值（P0 实测确认）。
- 告知句豁免：策略不经模型视野，ledger+状态卡承担告知；`dust_*` 工具组系维护者主动调用的特性，同样豁免（规范⑤"有介入时"条款不适用）。
- 尘封无后门：任何路数删除必须过 D6 闸。
- `dust_reuse_summary` 例外默认 true（纯省钱）。

## 10. 非目标（明确不做）

- 不改核心、不 monkeypatch 官方 ticker/加载器；"抑制官方"=接管语义+只读冲突检测+建议维护者关官方键。
- 不做"不归档直接删"（D9 单行道）；不接管模拟官方 auto_prune。
- 不做消息平台/跨 profile 编排（本期只管当前 profile 的 store）。
- 不删除 transcript 之外的任何媒体（retired media 清理归官方保养）。
- 不实现"还原已尘封会话回 state.db"（尘封件是只读遗产；restore=P2 重导入新会话）。
- 不自动删除 dust 目录之外的任何用户可见产物。
- 不翻转 `include_pinned`。

## 11. 验收标准

1. 干跑：全策略位取正整数 + `dry_run=true`，sweep 输出候选清单，state.db 零改动（前后 hash 对比）。
2. -1 语义：任一策略位=-1 时该策略零动作、其余照常；0/非法值按 -1 处理且 ledger 记警告。
3. keep_last_n：造 N+5 个 lineage，恰好 5 个尖端翻 archived=1；pin 不动；被压缩长会话按 lineage 计一个；**canonical Bot Chat 退役副作用**确认不炸。
4. dust_days：只尘封"已归档+超龄+当前仍归档"行；未归档行**永不被尘封**（含超龄的）。
5. **恢复重置**：归档会话在尘封前被 un-archive → 退出候选；再次归档 → archived-at 刷新、重新计时（D11 核心条款，验收必须走真实恢复路径）。
6. 尘封件完整性：被尘封会话在 dust 目录有 export.json + summary.md（快段占位、慢段后可读）；官方清掉 jsonl 原件后副本仍在；export.json 可被 legacy export 消费面解析。
7. D9 冲突检测：官方 `sessions.auto_archive=true` 时 sweep 报告出现警告行（假 HOME 验证）。
8. 两段式：尘封后 `summary_done=false` 计数上升，慢段跑完转 true；`dust_content` 能分页读出已尘封会话原文。
9. D7 轮换：模拟尘封件过期，只有登记件被删，目录内陌生文件完好；`dust_ttl_days=-1` 时零轮换。
10. 空会话收割：零消息 ended 行被清，有消息行与归档行不受触碰；首装启动即跑一次。
11. ledger：每一动作为一行且可解析；dry_run 行带标记。
12. 并发：与官方 auto_archive ticker 同轮触发无死锁/异常（`[plugins]` 日志 + idle-tasks 状态文件）。
13. 重启后 idle task 状态、dust-index、archived-at 完整；`hermes plugins idle-tasks` 列出 `session-lifecycle-sweep`。

## 12. 坑位记录

（实现阶段追加，格式：现象 / 根因 / 规避）

- [预告] `on_session_delete` 对 archive 也派发（`session_retention.py:911`、`_store/sessions.py:911`）——尘封动作 filter reason 是第一行防御；archive 事件专用于 D11 记时/刷新。
- [预告] `PruneCriteria` 不在 plugin_api.json 白名单——只经 `prune_sessions(**filters)` 关键字透传（`hermes_state.py:516` 内部构造），不 import 该类。
- [预告] Windows 子进程输出经 `subprocess(text=True)` 静默截断（GBK/UTF-8），测试脚本显式 `encoding="utf-8"`。
- [v0.2] `list_sessions` 默认过滤面排除 archived+hidden（sessions.py:499）——两策略查询必须各自显式设旗标，吃默认值会同时失明。
- [v0.2] `set_archived(True)` 附带 canonical Bot Chat 退役副作用（sessions.py:1011）——批量归档时 Bot Chat 会被连坐，验收 11.3 盯。
- [v0.2] `prune_sessions` 拒绝 `include_open=True`（maintenance.py:84）——对开放行动作只能先走归档动词。
- [v0.3] `hermes_cli.config` 读官方 `sessions.*` 键注意 profile scope——多 profile 下检测的是当前 profile 的值；idle task worker 继承 poller 的 contextvars（`plugins_idle_tasks.py` 模块头），fn 里不要重新解析全局。
- [v0.4 修正定稿] **un-archive 不派发任何钩子**——`set_session_archived` 只在真实 unarchived→archived 翻转时 fire `on_session_delete(reason="archive")`，`notify=False` 的保养路也不 fire（`_store/sessions.py:907-925` 现盘核实）。因此 D11"恢复即重置"**不依赖恢复事件**：尘封候选在 sweep 时按行 `archived=1` 现值过滤，恢复的会话自然出候选；再次归档=真实翻转=钩子再 fire，archived-at 刷新。archived-at.json 只进不改，读侧永远以行状态为准——台账与行状态不一致时以行状态裁决。

## 13. v0.6 实现轮增量（2026-11-25；与前节冲突处以本节为准）

维护者裁定「可以，开工吧」后落码：`__init__.py`（五件套 sweep + 被动路钩子 + dust 工具组）、`plugin.yaml`（config_schema 十键面板）、`tests/test_sweep.py`（假库 30 项验收全绿）、README。P0 探针本轮重跑复核（scratch HOME），三处 v0.5 假设被现盘证据推翻，改判如下。

**新增冻结决策：**

- **D16 审计修复（2026-11-29）：删除事务绑定留底集合，覆盖 D12 的整链删选型**。审计确认 `include_compression_chain=True` 路径不吃 `expected_ids` 围栏、且会把旁系续接/委派子会话扫进删除而导出只拿压缩链——「删了没留底」的最高风险点。改为：删除前先对 `p.sessions.delete_targets` 做闭包预览（本地血缘+委派级联+链上成员各自级联），把全部成员导出并进同一份留底（`export.json` 增 `covered_ids`/`previews` 字段），**留底覆盖全集才落件**；删除逐成员走 `delete(sid, expected_ids=预览, refuse_guarded=True)`——宿主在同一写事务内重算比对，漂移整笔拒绝（D12 担心的归档态漂移正是围栏要挡的竞态，拒绝即保留下轮重试）；按级联父先删排序。收割路同样先留底后删（回执 `reason="reap"`）。dry_run 一律零写入（被动钩子 archive/delete 路都不再落盘，只记 ledger）。D7 轮换收窄：只删登记清单内、白名单文件名（`_DUST_FILES`）、realpath 落在 `dust/<sid>/` 内的自有文件；目录含未登记文件整目录不碰并保留登记待下轮；宿主库哨兵断言永不触碰。回归：`tests/test_sweep.py`（30 断言，原语义不变）+ `tests/test_sweep_audit2026.py`（37 断言：链+委派同集合、漂移/置顶拒绝、dry 零写、轮换围栏、收割回执、并发混入围栏拒删）。

- **D12 尘封删除动词改逐条带围栏删除**（覆盖 §5 步骤 5 的 `prune_sessions(archived=True)` 收窄方案）。探针实锤：raw `maintenance.prune_sessions` **不发钩子、不清 transcript**（T5b/T5c——用它删除会静默泄漏 `sessions/<id>.jsonl`）；`p.sessions.delete(sid, include_compression_chain=True, refuse_guarded=True, media_root=...)` 走 lineage+压缩链整删，`refuse_guarded` 遇活跃租约**抛错拒删**（异常吞掉即跳过本件，原件未动下轮重试）。插件删除后自扫链上 transcript 文件（`_purge_transcripts`）。`expected_ids` 围栏实测可用（T3 mismatch→row survives），但 lineage 成员集在归档态下会漂，故 v0.6 以 `include_compression_chain` 整链删为主、delete 返回空即视为被拒不补删。
- **D13 approx 会话永不尘封**（收紧 D11 的"近似兜底"：近似值只入台账作观测基线，不进删除候选）。归档时间不明的老会话从首次观测起记 `ts+approx=true`，之后由钩子/自写路径的确切时间替换；维护者裁定依据=「半年前聊过、昨天才归档」不得今天就删。恢复宽限新增策略位 `restore_grace_days`（int，默认 3；恢复=观测 archived 翻回正常，进 restored 台账，宽限期内全策略豁免）。P1 面板由 9 键扩为 **10 键**。
- **D14 keep_last_n 上限语义**：名额只按**已结束**会话计（开放会话不占额也不被归档）；置顶消费侧过滤豁免——探针实锤 listing 的 `include_pinned=False` **不排除**置顶行（只控制 back-fill），必须逐行查 `pinned`。
- **D15 空会话收割走逐条 `delete_if_empty`**（覆盖 §5 步骤 2 的 bulk `delete_empty()`）：探针 T6b 实锤 bulk `delete_empty_sessions` 连 **pinned 都删**（谓词只有 message_count=0+ended+未归档），T7 实锤 `delete_if_empty` 在删除事务内复检标题/子会话/租约——正是"可丢弃"判定要的语义。收割循环补 `ended+无标题+零消息+未置顶` 预筛。
- **D16 慢段路由钉死 `task="compression"`**（D4 的实现细节）：`ctx.llm.complete(..., task="compression")` 需 `plugins.entries.<id>.llm.allow_task_override=true`（`agent/plugin_llm.py:223-228` 源码实锤；未设=抛 `PluginLlmTrustError`）。未设时**保持 pending 下轮重试，绝不静默降级**——`task=None/"auto"` 落主模型，不是同一条路由（技能坑账同款）。README 写明该项由维护者设置。
- **D17 快段导出用 `export_session_lineage`**（覆盖 §3.3 的 `export_session` 单行口）：`p.maintenance.export_session_lineage(sid, include_compacted=True, include_inactive=True)` 一次拿全压缩链分段（T9 实测 archived 行可导）；序列化面是 `SessionExportRow.as_dict()` + `as_wire_row()`（**没有** `as_session_row()`——首跑 TypeError 实锤）。被动路钩子只做文件直拷（T2c 尘封窗口实测 54B jsonl 在钩内可读、钩后被清）。

- **D18 删除/留底一致性收口（2026-11-30 remediation-9QJbLS，覆盖 D16 的部分围栏方案）**。现盘源码复核：宿主 `p.sessions.delete` 除 `expected_ids` 外**已有** `expected_display` 内容围栏（`persistence/conversation/sessions.py:1030-1049`；事务内 `_display_messages_from_conn` 逐 ID 比对，`_store/sessions.py:1718-1724`；官方 CLI `--delete-after-verified` 即此用法，`hermes_cli/sessions_cmd.py:694-701`），且读数与 `export_session(rid, include_compacted=True)` 的 wire 行同款配对。审计确认旧实现三处缺口并修复：
  ① 留底只带 `expected_ids`（ID 集围栏），**内容**不在事务内绑定——备份与删除之间正文被改写，宿主照删，留底与实删内容脱钩。改：export.json 升 `export_version=2` 携 `expected_display`（逐 ID 已保存内容），每笔删除同时传双围栏；留底文件、事务参数、实删行三者绑定。
  ② `_ensure_dust_backup` 缓存快路只比对 `state` 字典与覆盖集，**不复读内容**——磁盘留底与行内容脱节也敢直接复用回执。改：复用必须四关全过（v2 格式、逐 ID 现读内容与缓存 `expected_display` 全等、预览集现算一致、资格未变），任一不符全路重导。
  ③ 留底登记在删除**全部成功之后**才写 `dust_index[sid]`——中途崩溃/部分删除时「已删的行无账」。改：落件即登记 `status=pending-delete`（含 covered/removed 空账），每笔事务成功立刻 `removed_ids` 增记并只清该批 transcript；失败停手、登记保留、pending/retry 件禁止轮换（部分删除保护）。
  配套纪律：空会话收割弃用无内容围栏的 `delete_if_empty`，改走同一双围栏事务且候选逐行核验 pin/hidden/标题/开放/独立单簇；`exclude_platforms` 升级为闭包成员闸（级联里有被排除来源 → 整簇不碰）；用户留底优先——`USER-KEEP` 哨兵、非本插件 export.json、解析不了的 export.json 一律不覆盖不删除；`dust-index.json` 读坏即 fail-closed（save 自拒写回、暂停全部自动删除）；被动钩子只补缺不覆盖，有缺标 `partial`+`skipped_existing`；慢段 summary 回写不踩用户改过的文件，成功补全同步 `sha256_of_export`。**宿主不能核验资格/内容 → 相应自动写一律拒绝**（`inspect.signature` 只读探测 `expected_display`，不可探测=停删，sweep 报告行说明）。回归：`tests/test_delete_consistency.py` 30 项（纯 stdlib 假宿主动词，无 live SQLite/无 monkeypatch），旧实现全 RED、新实现全 GREEN；`test_sweep.py` 30 项与 `test_sweep_audit2026.py` 37 项语义不变仍全绿。

**实现轮坑账（追加，四段制）：**

### 2026-11-25 SessionExportRow 没有 as_session_row
- 现象：快段导出首跑 `AttributeError: 'SessionExportRow' object has no attribute 'as_session_row'`。
- 根因：`as_session_row()` 在 `SessionRecord`（listing 行）上；export 分段行是另一类型，只有 `as_dict()`。
- 对策：`seg.session.as_dict()`。
- 验证：T4 export.json 含 lineage_session_ids+全量消息，解析通过。

### 2026-11-25 include_pinned=False 不排除置顶
- 现象：keep_last_n 首跑把 pinned 会话归档了（T2 fail）。
- 根因：该旗标只控制"漏页补投"（`_store/sessions.py:1278` docstring：back-fill pins the page missed）；基础过滤不排除 pinned。
- 对策：消费侧逐行 `not e.session.pinned`；idle 候选路 `p.sessions.get(sid)` 复检 `.pinned`。
- 验证：T2 pinned spared + T12 复跑全绿。

### 2026-11-25 bulk delete_empty 连 pin 都删
- 现象：探针 T6b：pinned 空会话出现在 removed 集合。
- 根因：`_EMPTY_SESSION_WHERE` 谓词只有 `message_count=0 AND ended_at IS NOT NULL AND archived=0`。
- 对策：D15 逐条 `delete_if_empty`（事务内复检）+ 消费侧预筛。
- 验证：T7/T7b：titled/open/pinned 全存活，仅 plain 被收。

**验收映射：** §11 的 13 项中 1/2/3/5/6/8/9/10/11/13 由 `tests/test_sweep.py` 30 断言覆盖（T1-T12）；4 由 T3+T4 覆盖（approx 闸形态）；7/12（D9 冲突行、并发）在 sweep 报告与真实 gateway 环境验证——假库无并发对手机器。维护者真机验收建议顺序：`dry_run=true` 开 keep_last_n=20 看候选 → 关干跑放归档 → dust_days 先设小值（如 1）在 scratch/低价值会话上验证尘封件完整，再上 30。

### D18 验收裁定：当前宿主拒绝自动删除

`expected_display` 能核对消息，但不会在删除事务里核对会话是否仍置顶、隐藏或符合原资格。`dust_days` 和 `reap_empty_enabled` 的实际删除需宿主显式提供并实现 `expected_state`，与 `expected_ids`、`expected_display` 一起逐 ID 核对。当前宿主缺这项，因此拒绝自动删除，预演、软归档和读取已有留底仍可用。

### D19 审计修复（2026-12-08，被动留底默认关 + 部分失败保护）

- **A1 被动删除留底默认关**：新增策略位 `passive_backup_enabled`（bool，默认 **false**，进 `_SETTINGS_DEFAULTS` 与 plugin.yaml config_schema）。外部删除（手删/官方 prune）的兜底留底是写盘动作，必须显式打开才生效；关时 `on_session_delete` 钩子只记 ledger（`action=observe`）不落盘，与 dry_run 零写口径一致。**行为反转**：旧实现"删除发生了就尽力存, 与策略位无关"作废——旧被动留底测试（test_delete_consistency G 组、test_sweep T8）改为显式打开后测留底语义。archive 事件记时不受此位影响（仍照常）。
- **A2 同代次内容绑定（核实已由 D18 满足，保留为绿守卫）**：留底 export.json 的正文与 `expected_display` 内容围栏出自同一代次读数（`_closure_display` 与导出同轮）；导出后正文被改写 → 删除事务围栏整笔拒（test_passive_dust 同代次两项）。无需新增源码改动。
- **A3 部分失败不覆盖旧留底**：`_ensure_dust_backup` 缓存复用闸之后新增保护——上一轮 status 为 `retry`/`pending-delete` 且 export.json 在场、本轮缓存又复用不了（正文/集簇已漂）时，拒绝本轮（返回 None），绝不拿新代次导出覆盖旧件。旧留底是已删内容的唯一凭证；等正文回到旧代次（缓存可复用）或维护者介入。落件凭证 sha 与实际落盘字节一致（`_write_dust` 先写后校验）。
- 回归：`tests/test_passive_dust.py` 7 项（纯 stdlib 假宿主）；旧套件 test_delete_consistency 33 / test_sweep 28 / test_sweep_audit2026 22 全绿（被动组按新默认同步）。

## 脱敏记录

- 文首宿主绝对路径、未分发的旧稿链接改为通用说明；裁定与审批称谓改为维护者，内部例外的措辞改为中性表达。
