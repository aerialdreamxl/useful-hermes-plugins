# session-hold v2

`/hold` 挂起会话——**模型全程不知道停过**；`/unhold` 恢复，不用你说"请继续"；状态落盘，Hermes 重启后依然有效。

## 用法

| 命令 | 作用 |
|---|---|
| `/hold` | 挂起本会话（冻结点在**下一次 LLM API 调用前**；下一个工具照常执行完，其结果模型看不到） |
| `/hold status` | 状态（parked / 武装 / replay 排队中 / tool-block 降级） |
| `/hold off` | 解除（含唤醒 parked 线程并丢弃其冻结点） |
| `/unhold` | 恢复 + 自动续跑（进程内秒级唤醒；跨重启走快照回放） |
| `/hold <key>` / `/unhold <key>` | 多窗口桌面端显式指定会话 |

## v2 是怎么"骗过"模型的（三层机制）

**① PARK（默认，进程活着）**：`llm_execution` 中间件在"最终请求已组装、还没出网"的那一帧拿到完整请求体，把它落盘成快照，然后**阻塞回合线程**轮询等待。`/unhold` 置位事件，同一个请求对象原样递给 `next_call()`——回合循环只是经历了一次"慢 API 调用"。零伪造消息、零提示词痕迹、零历史手术。park 期间轮询 agent 的中断标志，所以 `/stop`、steer 照常工作（操作员开口则挂起 drain 到 idle）。park 有 8 小时 TTL，到期放行请求并降级为 ③。

**② FREEZE/REPLAY（parked 期间进程死亡）**：parked 回合的消息只在回合结束时才落盘——所以重启后恢复的会话历史**恰好等于冻结点请求的前缀**，没有假尾巴要清。`/unhold` 标记 `replay=pending` 并踢一个续跑回合；`llm_request` 中间件把该会话下一个请求的 messages **整段替换为冻结快照**（合成 kickoff 行落在被替换侧，模型看不到），后续帧 = 冻结前缀 + 循环自行追加的行（纯 append 重构，前缀缓存保热）。模型视角：连续的 N+1 次 API 调用，中间什么都没发生。剧集由 `post_api_request` 观察者在模型给出无工具调用的最终回答时自动收尾；若你回放期间插话（真实用户消息），剧集即刻让位，绝不吃掉你的话。

**③ TOOL-BLOCK（v1 兜底）**：请求体含不可序列化成员存不了快照、或回放剧集遇到异常时，降级为 `pre_tool_call` 拦截 + 可见收尾。恢复语义不变。

## 边界与代价（诚实清单）

- park 占住该会话的回合线程（cron/子代理的 API 流同样占线程——别在无人值守作业上挂起后关机）。
- 冻结请求隔久了重放，provider 端 prompt cache 已冷，首帧按全价 input 计费。
- 回放续跑回合里**回合中途再崩溃**时，核心 auto-continue 的恢复提示不在本插件的剥离名单内——模型会看到它，属安全降级。
- 桌面端 UI 上 parked 会话仍显示"运行中"（对，它就是运行中，只是停在你眼皮底下的 API 边界）。
- 记录缺口：parked 回合若进程死亡，其中途轮次从未写入转录库——模型经回放看得见全部，会话查看器会缺一截。
- **快照 TTL 有后台清扫**：`frozen/*.json` 默认 24 小时过期，`load()` 读盘前与插件 `register()` 时各扫一次（5 分钟节流，`saved_at` 与文件 mtime 双判，任一新鲜就保留，读不出的残件一并清掉）。以前只有"被 load 到才顺带删"，长期不 `/unhold` 的快照会无限期堆盘。
- **挂起记录有老化界限（统一过期机，`freeze.is_expired`）**：armed 从未触发超 8 小时即过期；`held`（park/tool-block）超 24 小时视为过期——同会话返回时**不再重挂、不再拦工具、不再驱动回放**，并在状态读写点安全清理（含其快照；本进程仍有 parked 线程的键除外）。缺可用快照时 `/unhold` 明确降级为续跑回合并如实说明，绝不假称逐字恢复。
- **回放是"消息回放"，不是"原请求逐字恢复"**：快照只存 messages/input 行，模型、工具集等请求参数按当前会话重建；跨重启的文案与实现一致（诚实措辞）。
- **回注按完整会话标识绑定（审计修复 B1）**：park 时把宿主给的耐久 `session_id`（`agent.session_id`，middleware ctx 的 `session_id=` 传参）记进条目（`bound_session_id`）；回放认领只认**完整标识相等**——当前请求的耐久 id 与绑定不符、或宿主没给耐久信号时，宁缺毋滥拒绝回注，绝不把冻结上下文塞进别的会话。不再靠路由键尾段模糊匹配。
- **删会话连带清 hold 快照（审计修复 B2）**：订阅宿主 `on_session_delete` 钩子（VALID_HOOKS 闭集已含，提交后派发），`delete`/`prune` 时按完整标识清掉该会话的 hold 状态与冻结快照（`archive` 可恢复，不清）；防孤儿快照重放旧对话。删除发生时进程没在跑（钩子派不到）的，`register()` 加载时惰性扫孤儿兜底：状态里已无对应条目的快照一律丢弃（活动 parked 键除外）。
- **回放按暂停代次（审计修复 B3）**：每个回放剧集记下所属暂停的 `armed_at`（代次标识）；重新 `/hold`（新代次）会丢弃旧快照与旧剧集，旧结案会话的上下文窗口不得被新暂停复用。

## 为什么叫 hold 不叫 pause

`/pause` 与 `/resume` 都是内建注册表命令，`register_command` 拒绝重名。

## 验证

- `tests/test_hold_state.py`：44 项离线断言（隔离 HERMES_HOME）：v1 tool-block 全链路 + park 武装/唤醒/中断/降级 + 快照重启存活 + 回放帧1整换/帧N纯追加/用户插话让位/最终回答收尾/缺快照干净退出 + 复停（re-park）。全过。
- `tests/test_hold_expiry.py`：16 项离线断言（审计 2026-11-29，park 取消同步修订 2026-11-30；隔离临时 HERMES_HOME，绝不触碰线上 state.json）：armed 过期、held/park 老化过期（不再重挂/回放/拦工具、清理有反馈）、缺快照诚实降级、新鲜记录不误伤、CLI 续跑目标错配拒绝、重挂时间戳卫生、park 快照写入期间的 /unhold 唤醒不丢（Event 握手，不靠 sleep）、旧一代 park 的快照失败不降级新挂起。跑法：本目录 `python -m unittest discover -s tests`。
- `tests/test_hold_binding.py`：10 项离线断言（审计修复 B1/B2/B3，隔离临时 HERMES_HOME）：回注完整会话标识绑定（跨会话/无耐久信号拒绝、匹配放行）、删会话连带清状态与快照（delete/prune 清、archive 不清、按 bound_session_id 清路由键条目）、惰性孤儿清扫（register 丢孤儿、不误清活动件）、回放代次（重挂丢旧快照、新代次不复用旧剧集）。跑法：`python -B tests/test_hold_binding.py`。
- `hermes plugins doctor session-hold`：OK、0 WARN；注册面确认 `hooks=[pre_tool_call, pre_llm_call, post_api_request, on_session_delete] middleware=[llm_execution, llm_request] commands=[hold, unhold]`。
- **生效条件**：插件代码在进程启动时导入——v2 上线需重启 Hermes 后端（桌面端退出重开），然后**新会话**里 `/hold` 才带 park 能力。
- 待真实链路验证：桌面端跑多步任务 → `/hold` → 杀进程重启 → `/unhold` → 观察是否无缝续跑（日志关键词 `parked at the API boundary` / `replayed frozen context`，在 `Data\logs\agent.log`）。
