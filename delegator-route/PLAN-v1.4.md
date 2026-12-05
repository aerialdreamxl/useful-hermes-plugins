# delegator-route v1.4 改造计划（/swarm 注册命令 + schema 内置教学）

状态：**计划稿，未动任何代码**。主人 2026-12-02 指令：先想好怎么改，待会统一改。
宿主锚点：`Data/hermes-agent` @ a428f5344f（v0.23.5），全部结论出自本次源码实读，行号见各节。

## 改进点 1：废弃两个随包 Skill，改注册 `/swarm` 命令

### 1.0 「搜索不到」根因（已实证）

宿主对 Python 插件（`kind: backend`，非 portable）的 `skills/` 目录**没有任何自动扫描**：
`plugins_loader.py` 全文只有 :779 一处注册 skill，且在 `_load_portable_plugin` 分支内。
Python 插件的技能必须自己在 `register()` 里调 `ctx.register_skill()`（`plugins_content.py:32`）。
当前 `register()`（`__init__.py:972-978`）只注册了 delegation provider 和目录工具，没碰 skills——
所以 `skills/swarm-mode`、`skills/delegator-model-choice-howto` 两个目录是死文件，
`/swarm-mode` 命令、skills_list、系统提示词技能索引全都看不到。这解释了主人的观察。

### 1.1 命令注册面（宿主能力，已核实）

- `ctx.register_command(name, handler, description, args_hint, argument_mode)`（`plugins_context.py:504`）：
  注册会话内 `/name`；handler 签名 `fn(raw_args: str) -> str | None`，可同步可异步；
  可声明 `source / session_id / session_key / platform` 关键字参数（`plugin_command_dispatch.py` 按签名投喂）。
- 内建命令冲突自动拒绝（:519 `resolve_command` 查重）；`swarm` 无内建冲突（commands.py grep 零命中）。
- 三个面都能派发：CLI（`cli.py:1281 _run_plugin_slash_command`）、Gateway（`run_inbound_hooks.py:318`）、
  Desktop（`tui_gateway/methods_tools_plugin_commands.py:26`）。
- **返回值只是打印**（CLI `_cprint`、gateway 作为消息回复），**不会变成模型的一轮输入**。
  所以蜂群行为约束不能靠 handler 返回文本，必须走中间件改写请求（见 1.3）。

### 1.2 状态设计

- 模块级 `_swarm_sessions: dict[str, dict]`，key=session_id，value 存 `{parent_session_id, armed_at}`。
- `/swarm [任务文字]`：登记当前 session → 返回确认文本。带任务文字时把文字放进确认文本里提示用户直接发送
  （handler 无法替用户注入一轮输入；不猜注入通道）。
- `/swarm off`：解除当前 session。
- 子代理豁免：中间件回调里先查 `agent.delegation_context.is_delegated_child_context()`
  （`delegation_context.py:43`，ContextVar，子代理执行期间为 True）→ 直接放行。
  再按 session_id 查表兜底（子代理 session_id 与父不同，天然不命中）。双保险。

### 1.3 强制层：主代理只读 + 派工（两层中间件，硬保证）

**层 A：`llm_request` 中间件（工具菜单裁剪）**
调用点 `agent/turn_api_request.py:165`，context 携带 `session_id`（:167）。
命中蜂群 session 且非子代理时，把 `request['tools']` 过滤为白名单：
`delegate_task`、`list_delegation_routes`、`read_file`、`search_files`、`skill_view`、`skills_list`、
`web_search`、`web_extract`、LCM 召回族（lcm_grep/lcm_recall/lcm_expand/lcm_recent）、`clarify`、
`tool_search`/`tool_describe`/`tool_call`（tool_call 需配合层 B 拦截写工具）、todo/memory 读侧。
白名单做成模块常量，README 列全。模型看不到写工具 → 不会尝试调用。

**层 B：`tool_execution` 中间件（执行兜底）**
调用点 `agent/tool_executor.py:838`，context 同样带 session_id（`tool_hook_ids`，`inline_tool_executors.py:23`）。
签名 `fn(tool_name, args, next_call, session_id, **kw)`；命中蜂群 session、非子代理、且 tool_name 不在白名单时
**不调 next_call**，直接返回拒绝 JSON（`{"error": "swarm mode: parent is read-only; delegate this via delegate_task"}`）。
`_run_execution_chain`（`middleware.py:164`）允许 middleware 短路返回——这就是硬闸，模型硬调也执行不了。
注意：`tool_request`（改 args）不适合做拒绝，`tool_execution`（包执行）才能拦。

**子代理为什么天然全工具组（无需改宿主）**：
`_resolve_child_toolsets`（`delegate_tool_toolsets.py:78`）从 `parent_agent.enabled_toolsets` /
`valid_tool_names`（**真实工具集**）推导子集，不看 API 菜单。层 A 只改发给模型的 `request['tools']`，
不动 agent 对象的真实工具集 → 子代理继承完整工具组（照旧剥离 DELEGATE_BLOCKED_TOOLS：子代理不能再派工，符合蜂群语义）。
层 B 靠 ContextVar + session 表豁免子代理。**这是本方案能在纯插件面实现的关键接缝，已核实。**

### 1.4 技能处置

- 删除 `skills/swarm-mode/`、`skills/delegator-model-choice-howto/` 两目录（内容并入命令确认文本与 schema 描述，见改进点 2）。
- 蜂群约束文本以模块常量存在 `__init__.py`（或 sibling `swarm.py`），`/swarm` 确认文本 + 中间件拒绝消息引用同一份。
- 不注册任何 skill（彻底走注册命令模式，不留双轨）。
- `description()`（:452）里 `See delegator-model-choice-howto` 引用句删除。

## 改进点 2：自定义子代理模型教学写进 delegate_task schema

### 2.1 宿主接缝（已核实）

`tools/delegate_tool.py:839-840` 每次构建 schema 时调 `schema_extension(config)`
（`delegate_tool_routes.py:85`）→ 取 active provider 的 `task_parameters()`（额外字段）与
`description()`（描述追加段）。**插件的 description() 返回值就是工具 description 的一部分**，
无需宿主改动、无需 patch。当前 description（`__init__.py:440-453`）已有基础教学，本次扩充。

### 2.2 扩充内容（description() 追加段草案）

在现有文本基础上加：
1. **最小示例**：`tasks: [{"goal": "...", "context": "...", "route": {"provider": "custom", "model": "<model-id>", "effort": "low"}}]`。
2. **发现流程**：不知道 ID 时先 `list_delegation_routes`（无参=列 provider；带 provider=列本地注册 model ID），禁止猜。
3. **角色预设**（仅 role_selector=parameter 且 roles 非空时）：`worker_role` 用法 + 当前已配置角色名列表
   （从 settings 动态取，随配置变化）+ 优先级（显式 route > role > default_role > Hermes 默认）。
4. **失败语义**：非法 route 单项拒绝、兄弟照常；省略/null 走默认。
5. 蜂群模式提示一句：蜂群激活时主代理只做拆解/派工/核验（与 /swarm 确认文本同源常量）。

长度控制：宿主对 description 追加段无硬上限，但每次调用都进上下文——目标 ≤1200 字符，
示例用最短形态。角色列表为空时不渲染角色段（省 token）。

### 2.3 route 字段 description 微调

`task_parameters()` 里 route.description（:401）补一句 `Example: {"provider":"custom","model":"...","effort":"low"}`；
`effort` 枚举描述列出各档位含义一行（none=关推理）。不动字段结构（D5 冻结的七值不变；minimal 增补另行裁定，不在本次范围）。

## 改动清单（统一动手时执行）

| # | 文件 | 动作 |
|---|---|---|
| 1 | `__init__.py` | description() 扩充（2.2）；route.description 加示例（2.3）；删 :452 skill 引用句 |
| 2 | `__init__.py` 或新 `swarm.py` | `/swarm` handler + session 表 + 白名单常量 + 两个 middleware 回调；register() 里 `ctx.register_command('swarm', ...)` + `ctx.register_middleware('llm_request', ...)` + `ctx.register_middleware('tool_execution', ...)` |
| 3 | `plugin.yaml` | 补 `provides_tools: [list_delegation_routes]`（doctor 只对 hook/tool 两类对账，`plugin_dev.py:482-491`；manifest 无 `provides_commands` 合法键，`_KNOWN_MANIFEST_FIELDS` 不含它，勿造键）；version 0.2.0 |
| 4 | `skills/` | 两目录删除（先备份到 Nest） |
| 5 | `PROMPT.md` | 追加 v1.4 需求节（D27 注册命令替代技能、D28 蜂群两层强制、D29 schema 内置教学）+ 坑账本补「Python 插件 skills 目录不自动扫描」 |
| 6 | `README.md` | /swarm 用法、白名单全文、子代理工具组语义、schema 教学说明；删两技能引用 |
| 7 | `tests/test_swarm_skills.py` | 重写为 `test_swarm_command.py`：命令注册/冲突拒绝、session 登记与解除、层 A 菜单裁剪、层 B 短路拒绝、子代理豁免（ContextVar）、off 后放行 |
| 8 | 上轮审查遗留 | 夹具守卫 `.resolve()` 三处 + `_canonical_settings` 加宽 catch + `runtime_route_plan` getattr 默认 + 目录工具 debug 日志（顺手一并修，均有审查报告背书） |

## 风险与边界

- **层 A 裁剪不持久**：只影响单次 API 请求的 tools 数组，历史消息里旧工具调用记录仍在——模型可能引用历史里的写工具名，层 B 兜底拒绝并提示改派工。可接受。
- **session 表是进程内存**：Gateway 重启后蜂群状态丢失（fail-open：恢复为普通模式）。README 注明；不做持久化（避免引入状态文件与配置写入）。
- **Desktop 面**：`methods_tools_plugin_commands.py` 走同一 `invoke_plugin_command`，session_id 由 tui_gateway 传入——动手时用 Desktop 实测 `/swarm` 登记与裁剪生效（验收项）。
- **白名单含 tool_search/tool_call：已核实安全**。`model_tools.py:955-979`：`tool_call` 被 unwrap 成真实工具名后**重入** `handle_function_call`，且显式 `skip_tool_execution_middleware=False`——真实写工具会再过一次执行链，层 B 按真实 tool_name 拦截。白名单可保留 tool_call（读侧延迟工具仍可用）。
- 子代理再派工被宿主 DELEGATE_BLOCKED_TOOLS 剥离，蜂群天然单层扇出；主人要多层编排时子代理可用 orchestrator role（宿主已有），不在本次改动面。
- 全部改动限插件目录；宿主零改动、零 patch、零配置文件写入。

## 验收（动手后）

1. 离线：新 test_swarm_command 全绿 + 既有 32 项回归全绿（夹具修复后）。
2. doctor：无 WARN（provides_tools 补齐）。
3. Desktop 实测：`/swarm` 确认文本 → 主代理调写工具被拒 → delegate_task 派工成功且子代理有完整工具组 → `/swarm off` 恢复。
4. schema 实测：delegate_task 工具描述含示例与角色列表（读回工具 schema 验证）。

## 实施记录（2026-12-02，已完成）

三路子代理并行（百炼 qwen4-max=swarm.py+26 测试；百炼 qwen3.7-max=__init__.py 教学+健壮性+夹具守卫；百炼 qwen3.8-max=文档/清单/删技能）。CPA deepseek-v4.1-flash 一路因渠道额度 429 中断、零落盘，原契约续派百炼完成。

主会话集成与修复：
- register() 接线 register_swarm(ctx)（相对导入+importlib 回退，spec/loader None 守卫）。
- 两套隔离夹具拷贝清单补 swarm.py（test_host_integration.py:85、test_recovery_drift.py:92）——接线后首跑 2 FAIL+9 ERROR 的根因。
- FakeCtx 补 register_command/register_middleware 假方法。
- PROMPT.md 坑账本追加三条（夹具清单同步、llm_request 返回契约与四种菜单线形、manifest 无 provides_middleware 键）。

最终验证（真实输出）：
- 全量：`Ran 56 tests in 30.834s / OK / offline host suite complete 50 skipped 3`（scratch/full_suite_v14_r2.log）。
- doctor：`manifest: delegator-route 0.2.0 (backend) / OK / registrations: 1 tool(s), 0 hook(s)`，exit 0 零 WARN。
- 真实宿主链路探针（scratch/probe_integration_v14_r2.py，隔离 HERMES_HOME）：/swarm 注册✓、两中间件在位✓、schema 追加段 1035 字符含示例/发现流程/动态角色✓、arm 后菜单裁剪 ['read_file','delegate_task']✓、terminal 短路拒绝且执行器未跑✓、白名单透传✓、off 后放行✓。PROBE ALL OK。

遗留验收项（需主人参与）：
- Desktop 真实会话实测 /swarm（当前 Gateway 进程加载的是旧版插件，需重启/重载后生效）。
- delegation.backend 切到 delegator-route 属主人亲手清单（config.yaml 禁改纪律）。
