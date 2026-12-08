# paperhermes — 外发载荷瘦身（v0.5.8）

名字取材自 PaperMC（Minecraft 服务端发行版），机制上确实是同一类事情：不动内容本体，只把**每次请求都要重发的固定开销**削薄。

它在 `llm_request` 中间件与 `transform_tool_result` 钩子两个官方接缝上做三类事：

- **M1/M3**：缩写工具和参数说明。先确认原文有会话内的读取路径；结构化数据值与参数约束原样保留。检测到的规则句装不进预算时保留原文。无可用告知位置时不折。
- **v0.5.4 技能主动发现提示**（`inject_skill_search_hint`，默认关）：只要本会话折叠实际介入，就在 system 多注入一句「开工前主动 `skills_list` 搜索、`skill_view` 加载」的行为指令。触发条件是**插件介入**，不是「技能索引被折」——实机 `local-62d0334f…` / `global:glm-5.3-flash` 会话里技能索引一条没砍（`folded_skills=0`），模型仍没主动找技能，缺的是行为提醒而非索引内容。中文 113 字符 / 英文 325 字符，纯支出，不额外折任何东西。实机 78,351 字符载荷接线实测：开提示后 61,903 字符，回收从 16,563 降到 16,448，**每请求多 115 字符**；告知行只注入一次（哨兵去重）。
- **v0.5.5 CLI 防误触**：`hermes paperhermes` 无子命令时只打印用法，不再默认跑 compact-tools 批处理（此前的行为一次误触就烧 21 批辅助调用并整库重写摘要库）；`hermes paperhermes stats` 现在会实际打印账本（此前静默无输出）。
- 旧版审计修复的详细来历见 `PROMPT.md`；本页描述的当前行为优先。
- **M2/M7**：system prompt 的 `## Skills` 区块里低频类目降为名字行（M2）或保留触发句（M7）。技能名全部在场。**v0.5.3 起按净益取舍**：折出来的字符不够付告知行就不折、也不注入告知行（实机触发句档折 1 行省 32 字符却注入 148 字符告知，净亏已消除）。
- **M5/M6**：无损移除 JSON 字符串外空白；只对 `process_manage` 查询输出清理明确的回车进度帧；可选外置本地、可回读的合格纯文本。结构化结果、失败结果和 `terminal` 不被本插件外置。

它不是压缩器（不动历史消息体）、不是 defer 的替代（`tools.tool_search.defer` 正交共存，M4 可只读审计其配置）、不是提示词重写器。

## 当前行为契约（v0.5.8）

- **按会话冻结**：首次请求先持久化策略，落盘失败不介入；首次匹配的 `post_api_request` 提交。未开启的状态也保存。旧版不符合新安全规则的载荷方案旁路；不擅自改写旧会话。
- **模型变化先旁路，不覆盖主快照**：宿主中间件未暴露可靠的用户切模来源。自动备用线路和手动切换不能仅靠有效模型及提供方区分。模型、提供方、端点或协议变化时都先旁路。需要按新模型/配置定型时开新会话，或由用户确认 `rearm`。
- **不可逆急停**：`rearm`、切模型和重启都不会撤销已成功持久化的 `meltdown`；已交给宿主的请求与已入历史的结果不会被追回。仅可通过用户命令触发。
- **协议旁路**：只对 `chat_completions` / `anthropic_messages` 生效；同会话中途切换协议 → 原样旁路（不生成第二套形态）。codex_responses / bedrock 未实测，永久旁路。
- **逐键补齐（v0.5，取代旧 seed-once）**：启动时只向 settings 补**不存在的键**；你显式存的 `false`/`0`/`""`/`[]` 永不覆盖。删掉的单键下次启动会补回默认值。
- **异常观测**：失败时原样透传；连续 5 次本进程异常提示审查设置，不自动改动冻结策略。
- **模型侧告知行**：折叠实际介入时向 system 注入一句固定告知（中/英按模型名关键词有序先匹配），**另起一行不黏连正文**；语言按定型时的模型选定；开关全关或 meltdown 后零残留。**v0.5.4**：`inject_skill_search_hint=true` 时同批注入技能主动发现指令，按「插件是否介入」触发，与 `fold_skills_index` 独立；该开关不在 `MOD_SWITCHES` 里，全关折叠时不会单独注入。
- **动态信号**：成功调用 `skill_view` 加载过的技能在会话末记入 hints，**只有** `fold_skills_dynamic=true` 时读；不合并其他活跃会话的信号。

## 开关一览（每个选项：改什么 / 实测省多少 / 会引发什么 / 怎么回滚）

下面保留旧版样本的字符回收作参考。v0.5.7 更严格的安全条件会降低部分场景的适用率；新版真实省量和模型任务成功率需重新 A/B 测量。

| 键 | 默认 | 改什么 | 实测省多少 | 会引发什么 | 回滚 |
|---|---|---|---|---|---|
| `observe` | **true** | 只记日志，不改载荷 | — | .log 变大，可随手删 | false |
| `observe_composition` | false | M0.5：每请求记分区字符账 + 实际 usage 回执关联 | — | 日志行变大 | false |
| `fold_tool_desc` | false | 只缩写本会话可用 `tool_describe` 回读的工具说明 | v0.5.7 未重测 | 关键工具与无回读工具保留原文 | false（下次定型生效） |
| `fold_tool_param_desc` | false | 只改子 Schema 自身的说明注解，不进入示例、默认值等数据 | 待账本回填 | 枚举字面量保留不等于释义全保；可逐参豁免 | false |
| `fold_skills_index` | false | M2 技能索引降名字行 | v0.4 实测含于上行合计 | 不主动 skills_list 就看不到类目描述（告知行会提示） | false |
| `fold_skills_dynamic` | false | M2 增强：view 过的技能下会话保全量（依赖 fold_skills_index） | — | hints 跨会话持久（30 天 TTL） | false |
| `fold_skills_trigger_only` | false | M7：技能行保留触发句而非仅名字（依赖 fold_skills_index） | 省量小于 M2 | 召回 A/B（三组）未过门前不建议开 | false |
| `inject_skill_search_hint` | false | v0.5.4：折叠介入时注入一句主动搜索技能的指令（中/英按模型名选） | −113（zh）/ −325（en）chars/请求，纯支出 | 告知行变长，净益门按实际注入文本计；旧冻结快照缺该键按空串，形态不漂移 | false |
| `use_compact_store` | false | M8：合格的辅助摘要替代工具说明 | 待重测 | 摘要不匹配或缺失时，仅符合 M1 开关和回读条件的工具才退回规则保留版；声称来自原文的引句必须逐字存在于原文，否则拒绝入库（v0.5.9） | false |
| `harvest_tool_originals` | false | 持久化会话曾见的原始工具定义，供显式 CLI 生成摘要时补充现场目录 | — | 增加磁盘 IO，可含私有工具描述；关闭不删除旧副本 | false |
| `keep_eager` / `keep_param_desc` | `[]` | 点名豁免（工具名 / `tool.param`） | 省量变小 | — | 清列表 |
| `fold_first_sentence_max_chars` | 120 | 首句长度上限 | 调大省得少 | 调小信息少 | 回 120 |
| `min_savings_chars` | 2048 | 净益门（预估缩短字符 − 告知字符） | — | 收益不足时不折 | 回 2048 |
| `audit_defer` | false | M4：面板显示失效 defer 项/重工具候选 | —（只读） | 无 | false |
| `minify_json_tool_results` | false | M5a：只移除有效 JSON 字符串外空白 | 待账本回填 | 保留重复键、数字、转义和键顺序；可读性下降 | false |
| `strip_terminal_progress_noise` | false | M5b：仅清理 `process_manage` 查询 `output` 中明确的回车重绘进度帧 | 待账本回填 | 普通行、重复行、错误及退出状态保留 | false |
| `spill_large_tool_results` | false | M6：外置超过阈值的合格本地纯文本 | 待账本回填 | 有原文引用；过期后收回不了；结构化结果交由宿主处理 | false |
| `spill_search_hint` | false | 只给已成功外置的回执附一句单文件关键词回读说明，要求本轮直接提供 `search_files` 和 `read_file` | 提示本身增加字节；省量来自有针对性的回读，任务级 token 未实测 | 不影响现有头尾、原文或工具权限；占满剩余外置收益则沿用原回执。无命中/不完整/需要全文仍分页 | 设回 false 后开新会话，或确认 `rearm` |
| `spill_min/head/tail_chars`、`spill_exclude_tools` | 20000/4000/4000/`[]` | M6 参数；头尾允许 0 | — | `terminal` 等关键工具始终排除；阈值与 terminal 字节上限无关 | 回默认 / 配置排除 |

v0.4 实测（M1+M2，作者固定面 30-64 工具 + 至多 163 技能，七模型）：单请求回收中位 26.6K chars（区间 3.5K–40K），约占固定面一半以上，相对整包载荷 ≈5%。`stats` 的回收是中间件请求前后字符差，不能当作计费 token，也不能单独归因给 M5/M6。

## 安装与启用

按当前目录放在 `$HERMES_HOME/plugins/custom-plugins/paperhermes/`，启用 ID `custom-plugins/paperhermes`。设置位于 `Settings → Plugins`，即 `plugins.entries.custom-plugins/paperhermes.settings`。各项载荷修改和原文收割默认关闭。源码升级后需重新加载宿主；同一 profile 不要同时运行旧版和新版。

## 数据落点（不要在运行中删除状态或锁）

```
$HERMES_HOME/paperhermes/observe.log          # M0/M0.5 观测账（JSONL）
$HERMES_HOME/paperhermes/session_hints.json   # M2 动态集（30 天 TTL）
$HERMES_HOME/paperhermes/session_freezes.json     # 旧版冻结表，首次迁移读取，不重写
$HERMES_HOME/paperhermes/session_freezes.sqlite3  # 新版快照和永久急停标记
$HERMES_HOME/paperhermes/tool_compact.lock    # 摘要库写锁，运行中不要删除
$HERMES_HOME/paperhermes/tool_compact.json    # M8 摘要库（可整删；删后自动退回首句折叠）
$HERMES_HOME/paperhermes/tool_originals.json   # 显式收割的工具原文
$HERMES_HOME/paperhermes/spill-private/      # 本版私有外置原文（旧 spill/ 保留）
```

外置仅在本机回读可用、权限能在写入前落实时进行，否则保留结果。结构化、失败和排除工具的结果不外置。本版文件满 24 小时后可在会话结束时惰性清理，引用随之失效；启用 LCM 时不要把 PaperHermes 的临时引用当长期归档。**打包时排除整个 `paperhermes/` 状态目录**。

会话快照/急停状态没有自动 TTL，不随 `on_session_end` 删除。不要把它们当缓存清理；清理旧外置文件也不会恢复历史里的预览。

## `/paperhermes` 命令

- 无参 = 状态面板：开关读取值、本会话的冻结和急停状态（含定型时的 model）、pending_next_session 键、精简库状态、defer 审计（开了才显示）、快照统计。
- `stats` = observe.log 账本：请求数、fold 数、累计回收、中位单次、usage 回执行数。
- `meltdown` = **本会话急停**（见行为契约）。触发方式：输入框键入 `/paperhermes meltdown`；作用范围仅本会话；不可撤销；恢复=新会话；自检日志打 `[PAPERHERMES] meltdown engaged (session=…)`。
- `rearm` = 连续两次确认后让本会话重新定型（120 秒内）；会断一次缓存前缀，已 `meltdown` 的会话拒绝恢复。
- CLI：`hermes paperhermes compact-tools [--dry-run] [--only a,b] [--yes]`。
  - `--dry-run`：**零网络本地预览**——只用规则保留折叠 + 确定性参数摘要逐工具打印预览，不调用辅助模型、不写库（v0.5.9 起；旧版 dry-run 仍会远端调用）。
  - 不带 `--dry-run` 的远端生成是外发工具定义、消耗 token 的动作，**必须显式 `--yes` 授权**；未加 `--yes` 一律拒绝并提示（v0.5.9）。定点刷新不删除其他条目，失败项保留旧版。新库从下次定型起生效。

## 已知局限

- 迁移保留旧急停；旧版快照原样旁路，升级验收请开新会话。同一 profile 必须先停止旧桌面端、CLI 和网关再加载新版；旧版不会读取新版急停。
- 没有经过当前会话 `tool_describe` 准入的工具不折；本版不会把全局工具原文库指给模型回读。
- 旧冻结表或新版存储损坏时旁路；不要直接删库来“修复”，否则可能丢掉急停标记。先停相关宿主，备份 SQLite（及它的 journal，如存在）和旧 JSON 再修复。恢复副本必须保有全部已知急停标记。数据目录应放在支持 SQLite 锁和硬链接的本机文件系统。
- 发现其他 `transform_tool_result` 钩子时，本插件选择旁路并记录来源，避免在宿主选择另一份结果时仍写出自己的外置副本。
- codex_responses / bedrock 旁路（不可测=不实现）。
- M3 填参质量、M6 召回率、M7 触发句召回三项 A/B 未跑，对应开关默认 false 且面板不推荐。**v0.5.4 技能主动发现提示同样未过 A/B**：它只改一句指令的措辞，是否真能提升小模型的技能命中率需要同会话 5 轮对比验证，不能当已验收结论。M3 的枚举保留规则（v0.5.3）只是消除"折掉枚举导致盲选"这一类隐性错误，不等于填参质量已验。
- Windows 侧若无法先落实私有文件权限，保留内联原文；插件不在继承 ACL 的文件上写入正文。既有 `spill/` 不迁移、不自动清理，旧历史引用也不被改写。超长单行或预览没有字符收益的结果保持原样。

## 大结果怎么少读一点

- M6 已外置且会话有 `search_files`：只搜回执给出的**那个文件**，按关键词找原文行号，再用 `read_file` 分页。无命中、找到多处或需要全文时，仍按需分页并核对范围。用宿主工具做过本地隔离验证；不扫描整个外置目录。
- 批量只读结果若可由脚本准确筛选，优先使用宿主现有的程序化工具调用，只输出所需字段、数量和来源；否则用普通工具逐项读。不需要安装附加组件。
- 可选自动提示：Settings → Plugins → PaperHermes，开启「外置结果：单文件搜索提示」（`spill_search_hint`）。它依赖已开启的 M6；从新会话或确认 `rearm` 后生效，既有回执不会改写。不开也可手动搜索。设计取舍、公开来源和 A/B 验收门见 [PROMPT.md](PROMPT.md)。

完整历史设计见 `PROMPT.md`；以其中 v0.5.7/v0.5.8 增量与本页为当前契约。
