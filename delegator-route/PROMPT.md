# delegator-route 需求书

> 本文件是项目的意图母版：代码是它的实现，不是它的定义。
> 版本：v1.3 合并需求；路由与并发补充约定见第 12–13 节，目录见第 14 节，角色路由、`swarm-mode` 和 `delegator-model-choice-howto` 见第 16 节。与旧约定冲突时，以第 16 节标明的增量条件为准。
> 最后更新：2026-12-01。此次仅合并需求，新增功能未实现。
> 宿主锚点：合并需求核对 Hermes Agent v0.23.5（`a428f5344f777ccafe389c79d5b09384abef1437`）；旧版路由设计锚点 v0.23.4（`8fc037444731`）。

## 1. 目标

为 Hermes 的 `delegate_task` 增加逐任务模型路由能力：同一次批量委派中，不同子代理可以使用不同的 Hermes 供应商识别码、模型名和推理强度。

在同一个 `delegator-route` 后端内，维护者也可用角色名预设这些路线。项目随附 `swarm-mode`（用户用 `/swarm-mode` 启用委派优先的工作方式）和 `delegator-model-choice-howto`（按需查阅选模和配置用法）。角色选路不依赖加载 Skill。

同时提供按供应商配置的 `max_batch` 并发额度，限制当前运行的 Hermes Gateway 中同一供应商名下正在执行的智能体数量。这里的“智能体”包括正在运行的会话和正在运行的子代理，防止混合委派、并行会话和后台任务叠加后把某个供应商的可承受并发打满。

路由配置与并发额度均使用 Hermes 官方插件设置面，不散落到核心供应商条目或插件私有配置文件中。

## 2. 已冻结决策

| 编号 | 决策 |
|---|---|
| D1 | 显式模型路线参数命名为 `route`，不使用核心保留字段 `model`；角色入口另见 §16。 |
| D2 | 项目根目录固定为 `$HERMES_HOME/plugins/custom-plugins/delegator-route`。 |
| D3 | 插件设置使用 Hermes 官方的 `plugins.entries.<plugin_id>.settings` 体系。 |
| D4 | `route` 内层字段保持 `provider`、`model`、`effort` 三个名字。 |
| D5 | `effort` 接受 `none/low/medium/high/xhigh/max/ultra`，插件映射为核心路由词汇 `reasoning_effort`。 |
| D6 | 供应商并发配置字段名保留为 `max_batch`。 |
| D7 | 保留 D2 目录，按 Hermes 官方插件引擎使用完整插件 ID `custom-plugins/delegator-route`；设置路径固定为 `plugins.entries.custom-plugins/delegator-route.settings`。 |
| D8 | `max_batch` 统计当前运行的 Hermes Gateway 中同一 provider 的活跃智能体总数；正在运行的会话和正在运行的子代理都计入。打开但空闲的会话不占额度。 |
| D9 | `max_batch` 只接受正整数、`0` 和未配置三种合法形态；小数、负数、布尔值、非数字字符串及其他类型一律是配置错误。未配置或 `0` 表示不增加供应商级额外限制。 |
| D10 | 并发额度由 Hermes 核心的 Gateway 级管理器统一获取、排队和释放；delegator-route 插件只提供 settings 中的供应商额度表。不采用独立包装工具，不 monkeypatch 私有执行器。 |

## 3. 模型调用契约

### 3.1 字段形状

`route` 出现在 `delegate_task.tasks[]` 的单项中：

```json
{
  "goal": "审查认证模块",
  "context": "只读检查并给出文件行号",
  "route": {
    "provider": "openrouter",
    "model": "配置的模型名",
    "effort": "high"
  }
}
```

JSON Schema 契约：

- `route` 整体可选；缺省或显式 `null` 不指定显式模型路线。未选择角色且未配置有效 `default_role` 时，沿用当前 `delegation` 默认路由（D11、D19）。
- 非 `null` 的 `route` 必须是对象，且只含 `provider/model/effort`。
- `provider` 与 `model` 必须是非空字符串；`provider` 是 Hermes 供应商识别码，不是显示名称、URL 或 API 密钥。
- `effort` 必须是 D5 的枚举字符串。
- 三个内层字段均为必填，避免“写了半个 route 后静默继承哪一部分”的歧义。
- `additionalProperties: false`；插件在 `route_task()` 内再次完整校验，不能只依赖模型侧 JSON Schema。

### 3.2 路由行为

- 插件把 `route.effort` 映射为返回路由的 `reasoning_effort`；不得把 `effort` 当作核心 route 键直接返回。
- `provider/model` 交给 Hermes 现有运行时供应商解析器处理，复用对应供应商的凭据、端点、API 模式和模型能力配置。
- 非空显式路线未能解析为所选供应商时，必须显式报错并拒绝该任务。没有显式路线时按 D19 选择角色或默认线路；执行期显式配置的 fallback 仍由宿主管理。
- 单个任务的非法 `route` 只拒绝该任务；同批其他可路由任务继续执行。
- `route` 不携带 `api_key`、URL、账号名或其他秘密。
- 未显式给出 `fallback_providers` 时，沿用 Hermes 当前对 backend 路由的默认继承规则。

### 3.3 本期边界

- 官方 `task_parameters()` 只扩展 `tasks[]`，不新增顶层 `route` 或 `worker_role`。兼容旧调用的顶层 `goal` 仍会被宿主包成单项；合并后默认角色和可选的 `goal` 首行标记按 §16 统一处理。新示例一律用 `tasks[]`。
- 不开放逐任务 `max_iterations`、工具集、审批策略或工作目录。
- 不自动替模型猜测、纠正或补全供应商识别码和模型名。
- 不在每次委派前额外联网探测模型；是否可用由真实执行结果证明。

## 4. 插件设置契约

### 4.1 设置形状

供应商额度放在插件自己的 `providers` 字典中，每个供应商条目只接受 `max_batch`：

```yaml
plugins:
  entries:
    custom-plugins/delegator-route:
      settings:
        providers:
          openrouter:
            max_batch: 4
          another-provider-id:
            max_batch: 0
```

`plugin.yaml` 将顶层 `providers` 声明为 `type: dict`、默认 `{}`。当前 Hermes 会将 dict/object 设置呈现为 JSON 字段，并只校验顶层类型，因此插件必须校验字典内部每个供应商条目。

设置读写要求：

- 读取走 `ctx.get_config()`；插件主动写设置时走 `ctx.set_config()`，不得自行编辑 `config.yaml`。
- `providers` 缺键时按逐键补齐约定补成 `{}`；用户显式保存的空字典、零值或其他现有值不得被默认配置覆盖。
- 不把 `max_batch` 写进核心 `providers.<供应商>` 条目，避免触发 `_KNOWN_PROVIDER_KEYS` 的未知字段警告和运行时清洗。
- README 必须解释每个值的作用、非法值行为、D8 的全局统计范围，以及它与全局 `delegation.max_concurrent_children` 的叠加关系。

### 4.2 `max_batch` 解析

按 D9 执行：

| 值 | 行为 |
|---|---|
| 供应商条目或 `max_batch` 未配置 | 不增加供应商级限制 |
| `0` | 不增加供应商级限制 |
| 正整数 | 该供应商的 Gateway 级活跃智能体上限 |
| 小数 | 配置错误 |
| 负数 | 配置错误 |
| 布尔值 | 配置错误；检查布尔必须先于检查整数，避免 Python 的 `bool` 子类误判 |
| 字符串、数组、对象、null | 配置错误 |

“不限”只表示没有额外的供应商级限制，不得突破 Hermes 全局智能体和子代理并发上限。

配置错误不得静默按无限处理。含非法 `max_batch` 的供应商条目应产生清楚的配置错误；路由到该供应商的智能体被拒绝，未受影响的供应商路由仍可使用。供应商条目中除 `max_batch` 外的额外字段也按配置错误处理，防止拼写错误被静默忽略。

## 5. 并发调度要求

### 5.1 计数对象

- 计数单位是“活跃智能体执行”，不是 HTTP 请求数。
- 主会话进入一次 turn/agent run 时占用其解析后的 provider 额度，turn 终态后释放；仅打开会话、等待用户输入不占额度。
- 子代理从开始执行到完成、失败、中断或取消期间占用其解析后的 provider 额度。
- 后台委派、前台委派、并行会话和多批 `delegate_task` 都计入同一份 Gateway 额度。
- 辅助一次性 LLM 调用（如标题、压缩、审批等 auxiliary task）不按“智能体”占用额度；它们属于另一条调用链。

### 5.2 管理器行为

- 同一供应商的活跃智能体数不得超过其有效 `max_batch`。
- 额度占满时，新执行进入该供应商的等待队列；等待中的执行不得被报告为已经启动。
- 某供应商额度占满时，其他仍有额度的供应商执行继续推进，不能按供应商简单串行分组造成全局队头阻塞。
- 同一供应商队列按到达顺序取用，取消等待中的执行不得影响队列中其他执行。
- 全局 `delegation.max_concurrent_children` 始终有效；供应商额度是在其之下增加的约束。
- 结果顺序和原始 `task_index` 保持对应，排队不得改变结果归属。
- 完成、失败、中断和取消都必须释放额度；异常路径不得泄漏计数或信号量。

### 5.3 Gateway 范围与 fallback

- 额度属于同一个运行中的 Hermes Gateway 实例，不属于单个 `delegate_task` 调用或单个会话。
- 如果 Gateway 会把某类会话或 worker 放到独立进程，额度仍必须由共享的核心租约/注册表管理；不得让各进程各记一份本地计数。
- 额度键使用运行时解析后的 provider 身份；named custom provider 必须保留其识别码，不能全部折叠成裸 `custom` 后错误共享额度。
- fallback 切换到另一供应商时，必须先获得目标供应商额度再执行新路由；目标满额时不得超额启动。取消等待或切换失败不得泄漏原供应商或目标供应商额度。

## 6. 平台硬事实与核心触碰裁定

### 6.1 逐任务模型路由：纯官方插件缝可达

- `agent/delegation_provider.py` 提供 `DelegationProvider.task_parameters()` 与 `route_task()`。
- `tools/delegate_tool_routes.py:297-343` 逐任务调用 backend、校验并解析独立路由。
- `tools/delegate_tool.py:676-693` 已支持同批任务使用不同凭据包，并为混合路由分别报告实际路由。
- `model`、`provider` 是 `RESERVED_TASK_PARAMETERS`，所以采用 D1 的外层 `route`。
- 核心只自动检查插件参数的顶层 `enum`；嵌套对象必须由插件自行校验（`tools/delegate_tool_routes.py:100-104`）。
- backend 切换后，当前会话需 `/delegation <backend> --now` 或 `/new` 重建工具 Schema。

### 6.2 并发额度：D10 裁定为核心 Gateway 级管理器

`DelegationProvider` 不接触智能体生命周期。当前 `delegate_task` 执行器在 `tools/delegate_tool_dispatch.py::_run_children_parallel` 中使用批次内 `DaemonThreadPoolExecutor(max_workers=batch.max_children)`，没有供应商级队列或信号量插件钩子，也看不到并行会话。

因此 D10 定为：

- **混合模型路由不需要修改核心。**
- **D8 所要求的 Gateway 全局活跃智能体额度必须由核心实现。**独立包装工具只能看到自己的调用，无法统计并行会话、其他批次、后台任务和 worker；不满足 D8。
- 核心管理器负责计数、排队、取消、异常释放、fallback 转移和跨进程一致性；delegator-route 通过正式扩展面把 settings 解析后的额度表交给核心。
- 插件不得自己持有全局信号量，也不得 monkeypatch 私有执行器。
- 核心改动实施前必须给出精确改动面、备份和回滚方式，由维护者审批后再动手。

### 6.3 设置路径与目录前缀

当前 Hermes 以完整插件 ID 读取 `plugins.entries.<plugin_id>`（`hermes_cli/plugins_state.py:60-63`）。位于 `plugins/custom-plugins/delegator-route` 的插件，其官方插件 ID 为 `custom-plugins/delegator-route`，设置路径按 D7 固定。

## 7. 反例与不可接受方案

- ✗ 同名覆盖内置 `delegate_task`，仅为了把外层参数叫回 `model`。
- ✗ 按供应商分组后逐组串行调用，并把它宣称为理想的混合并发调度。
- ✗ 在 `route_task()` 中只递增计数，却没有完成、失败、取消和后台恢复路径的对应释放。
- ✗ 用独立包装工具统计 `max_batch`，导致并行会话或其他批次绕过额度。
- ✗ 用进程本地计数冒充 Gateway 全局额度；若存在独立 worker 进程，这会直接违反 D8。
- ✗ 把空闲打开会话或一次性 auxiliary LLM 调用计入“活跃智能体”。
- ✗ 把供应商不可达、模型名错误或非法 effort 静默降级到父模型。
- ✗ 把 `max_batch` 写进核心供应商条目，留下 `unknown config keys ignored` 警告却声称设置已生效。
- ✗ 把小数、布尔或字符串形式的 `max_batch` 静默当成无限或取整。
- ✗ 用子代理自报的模型名作为路由生效证据。
- ✗ 未获维护者明确指令就修改 `config.yaml` 或 Hermes 核心源码。

## 8. 验收

### 模型路由

- [ ] A1 启用 backend 并重建会话工具后，`delegate_task.tasks.items.properties.route` 的真实 Schema 与第 3 节一致；默认 backend 下不出现该字段。
- [ ] A2 同一批至少两个任务分别指定不同供应商/模型；返回的逐任务路由与 `state.db.session_model_usage` 的 `billing_provider/model` 交叉一致。
- [ ] A3 在未启用角色选路的兼容基线下，省略 `route` 或传 `null` 的任务继承 `delegation` 默认路由；合法的非空 `route` 不继承父模型。
- [ ] A4 除 `null` 外的非对象、缺字段、额外字段、空字符串和非法 effort 均只拒绝对应任务，其余任务可继续执行。
- [ ] A5 每个合法 effort 都映射为子代理的 `reasoning_effort`，没有作为未知 route 键被丢弃。
- [ ] A6 后台恢复重新路由时保留原任务的 `route` 参数，不落到默认模型。

### 设置

- [ ] A7 设置真实落在 D7 的官方插件设置路径；Desktop/TUI 设置面板与 `ctx.get_config()` 读到同一值。
- [ ] A8 `providers` 缺键可逐键补成 `{}`；显式空字典和现有供应商条目不被重置。
- [ ] A9 核心供应商配置不出现插件引入的未知键警告。

### 并发

- [ ] A10 使用人工延迟的隔离测试执行，证明同一供应商的 Gateway 级活跃智能体数从未超过正整数 `max_batch`。
- [ ] A11 同时制造并行主会话与子代理，证明 D8 的两类执行都计入同一额度。
- [ ] A12 某供应商额度占满时，另一供应商的会话或子代理仍能启动和完成。
- [ ] A13 全局 `delegation.max_concurrent_children` 仍构成子代理总上限；未配置或 `0` 不会绕过它。
- [ ] A14 完成、失败、中断、取消后额度全部释放；重复运行不会出现可用额度逐轮减少。
- [ ] A15 fallback 后的实际供应商也受额度限制；结果仍对应原任务，且等待目标额度不产生死锁或泄漏。
- [ ] A16 小数、负数、布尔值、字符串和其他非法类型均产生明确配置错误；非法条目不会被静默视为无限。
- [ ] A17 如测试环境包含独立 worker 或多 profile 会话，证明它们共享同一核心额度，而不是各自使用本地计数。

## 9. 裁定记录

| 编号 | 裁定来源 | 内容 |
|---|---|---|
| D1-D6 | 2026-11-27 初始讨论 | 字段名、项目路径、官方设置体系、内层字段、effort 枚举和 `max_batch` 命名。 |
| D7 | 2026-11-27 维护者裁定 | “可以有前缀，取决于官方插件引擎怎么设计。”因此采用完整 ID `custom-plugins/delegator-route`。 |
| D8 | 2026-11-27 维护者裁定 | “当前运行的 Hermes Gateway 中所有并行运行的智能体（同时运行的会话/同时运行的子代理）都算。”因此计数范围不是单批次，也不是 HTTP 请求数。 |
| D9 | 2026-11-27 维护者裁定 | “别整小数点。”因此小数不是无限值，也不是取整值，而是配置错误。 |
| D10 | 2026-11-27 维护者授权助理裁定 | 为满足 D8 的跨会话、跨子代理统计，采用核心 Gateway 级管理器；独立包装工具因看不到全局执行而被排除。 |

既有显式路由与额度决策已定；合并增量见 §16。本次先交需求书，不视为代码开工指令。

## 10. 实现提示（不是契约）

建议文件面：`__init__.py`、`plugin.yaml`、`README.md`、`tests/test_delegator_route.py`，以及本文件。路由主体实现为官方 `DelegationProvider`，通过 `ctx.register_delegation_provider()` 注册。

交付顺序：

- **模型路由分期**：D1–D7 的逐任务 `route` 是已有基线；按 §16 增加角色与随附 Skill，继续使用同一插件和官方扩展点。新功能不得让旧路线与目录回归。
- **并发分期**：按 D10 增加核心 Gateway 级额度管理器，并让 delegator-route 的 settings 通过正式扩展面提供额度表。完成 A10-A17 后才可宣称 `max_batch` 生效。

宿主环境不预装 pytest 时，测试使用标准库零依赖自跑，不往共享 venv 安装依赖。

启用 backend 所需的 `delegation.backend` 配置由维护者亲自修改。插件 README 使用完整插件 ID，并写明启用、重建工具 Schema、设置示例、限制和真实验收方法。

## 11. 踩坑记录（只追加，不改写）

### 2026-11-27 官方扩展点拒绝外层 `model` 参数

- 现象：设想给 `tasks[]` 直接增加 `model` 对象时，会与核心保留任务字段冲突。
- 根因：`model` 和 `provider` 属于 `RESERVED_TASK_PARAMETERS`，`task_parameters()` 返回这些名字会在 Schema 构建时被拒绝。
- 对策：外层改名为 `route`，内层继续保留 `provider/model/effort`，由插件转换成核心 route。
- 验证：以 `tools/delegate_tool_routes.py` 的参数过滤逻辑和后续 A1 的真实工具 Schema 探针为准。

### 2026-11-29 显式线路不能静默换供应商

- 现象：宿主允许显式供应商请求在特定本地端点配置下被解析到 OpenRouter；同名的具名端点也可能先匹配另一条线路。
- 根因：通用解析优先级与显式任务的线路身份要求不同；只看请求标签或 URL 不足以区分具名供应商。
- 对策：用 Hermes 的身份规则预检，并核对解析结果；已有默认线路继续承接省略或 `null`。
- 验证：离线真实加载器及解析器覆盖错路拒绝、具名端点及别名冲突、默认／显式 OpenRouter；尚未做真实用量对账。

### 2026-11-30 `codex_app_server` 端点不可证，显式路由必须拒绝

- 现象：宿主解析结果可能带 `api_mode: "codex_app_server"`。该模式下实际执行走 Codex app-server 子进程，供应商表与登录都在 Codex 自己的配置里；Hermes 报告的 `base_url`/`api_key` 不参与执行（runtime_provider 第 9 档明确注释“its credential/endpoint is then not used”）。URL 比对与供应商名比对都证明不了真实端点。
- 根因：预检拿到的 resolved 字典描述的是 Hermes 侧的“名义运行时”，不是子进程实际外呼的端点；批内缓存与补丁核验同样只覆盖这个字典。
- 对策：`_validate_runtime_identity` 开头对 `api_mode == "codex_app_server"` 一律抛 `DelegationRouteError`（legacy `route_task` 与补丁 `runtime_route_plan` 两条预检共用同一函数，同时生效）。省略或 `null` route 的默认线路不受影响。
- 验证：`tests/test_delegator_route.py::CodexRuntimePreflightTests` 双预检各拒一次，且缺省/`null` 路由照常、非 codex 的合法具名端点通过。

## 脱敏记录

- D2 的开发机绝对路径改用通用插件路径；审批与裁定称谓改为维护者。

## 12. v1.1 路由补充约定

- **D11 · 默认线路。** 原契约「省略 `route` 或显式传 `null`，均沿用 Hermes `delegation` 默认线路」在没有显式角色和有效默认角色时保留；v1.3 角色优先级见 D19。非空对象必须完整、合法；错误的显式供应商不借默认线路，也不应被通用解析器无声换成 OpenRouter。默认线路本身可以选择 OpenRouter，明确请求 OpenRouter 或在宿主配置中显式设置的 fallback 仍由 Hermes 处理。
- **D12 · 身份与配置。** 显式 `provider` 必须定位一个 Hermes 已知的供应商或有名字的已配置端点，不接受 `auto`。没有特定端点身份的裸 `custom` 或通用本地别名不接受；已有具名项或 Hermes 托管 llama.cpp 的明确入口可照常使用。插件复用宿主身份解析并检查返回的供应商；具名端点保留彼此独立，预检时核对具名端点。当前宿主会在构造前再次解析；官方扩展未提供将预检结果绑定到最终解析的接口，不承诺在并发重配时两次解析的原子性。`providers` 缺键补 `{}`；显式 `null` 保留原值，告警并拒绝显式路由。有效额度和非法条目按同一规范身份索引；多个设置键指同一身份时拒绝该供应商的显式路由，不任取其一。默认线路、活跃会话、fallback 的额度统一校验仍由第二期 Gateway 准入处理；旧 `config` 只按宿主兼容规则读取，不自动迁移或覆盖用户值。
- **D13 · 调度及恢复。** 插件只负责路由预检；宿主构造阶段的异常可能中止整批。若要继续其他可运行任务，须在核心区分任务级错误与整批错误并回收资源。持久恢复目前要求相容的 backend；未来若支持切换后恢复，必须保留原 backend、验证端点身份，身份变化或 backend 不可用时明确拒绝。第二期如主会话在同供应商持有额度、同步子任务又因额度不足需要等待，应明确拒绝等待的任务，提示在支持结果回传的会话使用后台排队。不得在持有原线路额度的同时无限等待 fallback，等待额度不占通用执行线程。

验收增量：

- [ ] A18 在未启用角色选路的兼容基线下，同批省略 `route` 与 `route: null` 均使用默认线路；明确选错的非空路线只拒绝单项。实测未知 ID 和已知 ID 被宿主解析到他处的两类拒绝，同时确认明确选择 OpenRouter 的正例。
- [ ] A19 宿主别名与规范名命中同一非法设置；重复配置同一身份明确报错；不同的命名供应商仍有独立额度。顶层 `providers: null` 被拒且不回写。
- [ ] A20 冷加载真实插件及工具 Schema，覆盖两种命名 provider、非法兄弟任务及同 backend／切换 backend 后的离线路由恢复；真实调用与用量对账仍按 A2 单列。
- [ ] A21 第二期 `max_batch: 1` 的同供应商同步父子、fallback 互等、取消释放及其他供应商推进均有隔离调度回归；宿主构造失败的任务级隔离也是核心侧工作。

## 13. 路由审查修订

- 裸名称沿用宿主对 `moa`、`azure-foundry` 和 Vertex 别名的优先级；显式 `custom:<配置名>` 才选同名自定义项。新版、旧式具名配置分别使用宿主的字段优先级，端点比较接受宿主规定的地址规范化，但仍检查路径和查询参数。
- `max_batch` 配置错误不在日志及任务错误里打印字段值；额度执行仍属于 D10 并发分期。
- 未打补丁的宿主仍按 D12 预检。可选宿主补丁提供 `runtime_route_plan()`，在构造前核验宿主实际解析出来的线路；批内缓存同时区分路由字段和预期端点。计划及回调不进入后台恢复记录，恢复时仍用原任务参数重新选线；执行期显式 fallback 独立于该检查。
- 离线验收覆盖重名、合法 URL 变换、错路径拒绝、配置值不回显，以及可选补丁的单次解析与缓存隔离。实网对账沿用 A2，不把凭据解析通过算成推理验收。

## 14. v1.2 提供商与模型目录

**D14 · 按需查询。** 注册只读工具 `list_delegation_routes`。不传参数时列出当前 profile 在合并配置中登记的、可明确选择的提供商 ID，并附 `delegation` 默认线路的配置提示；没明确配置的 provider/model 返回 `null`，不猜继承值。传入返回的 `provider` ID 时，只返回该线路的模型 ID 列表和供应商默认模型（有则返回）。未知线路报错；已登记但没有模型的线路返回空列表。`delegate_task` 的工具说明在启用本 backend 时引导主代理按需查目录；省略 `route` 的正常委派无需查询。

**D15 · 口径。** 只读当前 profile 的本地配置文件及本地管理层覆盖，从 `providers`、旧式 `custom_providers` 及有明确身份的 `model`、`delegation` 整理目录。只返回字面 ID，不解析环境引用、不触发凭据读取、备份、插件发现或远程请求；远程配置后端及独立插件宿主模式明确提示目录不可用。对已冻结配置的会话，只展示冻结配置与本地文件一致的线路和模型；冻结配置不能向目录提供新的 ID。具名线路返回可填入 `route.provider` 的 `custom:<配置名>`，旧式线路使用宿主规范化后的名称。隐藏禁用项、有歧义的具名项和不可校验的端点；共享 URL 不合并。模型按精确 ID 去重、保留大小写；省略环境引用、URL 或可识别的凭据形状。不返回凭据字段、模型元数据、原始配置或底层异常，不写文件。此目录不证明线路已登录、支持推理或可以计费，也不限制显式路由可选模型。

**实现边界。** Hermes v0.23.5（`a428f5344f`）的 `PluginContext.register_tool()` 已支持独立查询工具；无需核心修改或第 13 节的可选补丁。查询工具随插件启用，遵循宿主的工具集授权；不会启动子代理。

- [x] A22 临时 profile 用官方插件加载和模型工具注册验证：无参能列提供商及默认提示，指定 ID 只列该线路的模型；`delegate_task` 说明可发现查询入口。
- [x] A23 验证新式与旧式配置、内置与具名线路重名、同端点不同配置、禁用/歧义项、列表/字典模型、去重、大小写、未登记模型和未知线路的差别。另验证通用 `custom` 的别名不进目录、非字符串模型不会被当成 ID、禁用的旧式记录仍参与重名判定。
- [x] A24 阻断网络、子进程和凭据解析后仍可查询；配置不被改写，结果不含 URL、密钥、命令或模型元数据；更新配置后不使用旧目录结果。

## 15. 显式路由稳定性回归

- [x] A25 旧式同名、同端点、同模型的原始记录不因宿主去重而绕过歧义检查。共享端点存在可能按 URL 串用的自定义请求头时，不启动无法确认身份的显式具名任务；无自定义头的共享端点仍可按具名线路选用。离线 SDK 请求核验健康兄弟线路到达传输层的认证身份，不能只验路由标签。
- [x] A26 非法端点不进目录，在构造子代理之前单项失败；两条合法兄弟任务照常完成。目录与显式路由对 `baseUrl` 的处理一致，目录读取内置线路的 `defaultModel`，默认提示与可查询 ID 的区别写清。
- [x] A27 本地模型服务可重试错误给出固定的稍后重试提示，不回显宿主异常内容；未提供显式路由的原有行为不受影响。

宿主构造的普遍失败隔离及持久恢复仍按 D13 单独处理；A25 的插件兜底不代替宿主透传选中线路的请求头。

### 2026-11-30 同端点不等于同账号

- 现象：路由标签和凭据包显示线路 B，SDK 的请求却带上了线路 A 的认证头；旧式同名记录、坏端口也可能绕过原预检。
- 根因：宿主客户端按 URL 反查请求头；旧式兼容视图按名字、URL 和模型去重；只解析 URL 的 scheme 和 host 不会检查端口。
- 对策：原始记录先判歧义；显式具名线路和目录保守排除可能共享自定义请求头的端点；在构造前验证 HTTP URL。宿主仍需单独修复请求头透传和一般构造失败隔离。
- 验证：原版和隔离补丁版运行 `python -B -m unittest discover -s tests -v`；离线 SDK 捕获健康线路出站认证头，混合批次核对原始任务索引。

## 16. v1.3 合并：角色路由与 `/swarm-mode`

### 16.1 单插件与设置

- **D16 · 合并交付。** 原 `swarm-roster` 草案并入 `delegator-route`；仅交付 `custom-plugins/delegator-route` 和现有 `delegation.backend: delegator-route`，不新增独立插件、backend、跨插件透传开关或设置路径。保留已有 `route`、`list_delegation_routes`、`providers`、D10 额度分期及现有身份检查；可选宿主补丁继续可选。
- **D17 · 自定义角色。** 在 D7 的同一 `settings` 下增加以下设置，按缺键逐项补齐；保留显式空值和用户已填的值。角色表预设的是模型路线，不是权限或子代理人格：只允许 D4 的 `provider/model/effort`，账号和端点仍由 Hermes 的供应商配置决定。错误条目不发布进角色枚举；不写回修正、不打印原值，也不影响其他有效角色。`default_role` 为空或指向无效条目时不启用，后者给出脱敏诊断。选择档无效时告警，使用默认结构化档，保留现存设置原值。

| 设置 | 默认值 | 行为 |
|---|---|---|
| `roles` | `{}` | `{角色名: {provider, model, effort}}`；出厂不带预设模型，也不注入空角色枚举。 |
| `default_role` | `""` | 没有显式路线和显式角色时，可选地指定默认角色。 |
| `role_selector` | `parameter` | `parameter`（结构化角色）或 `goal_prefix`（沿用既有 `goal`）；两档共用同一张角色表。 |

### 16.2 调用、优先级与恢复

- **D18 · 两种角色入口，保留旧路线。** 默认 `parameter` 档在有有效角色时声明 `tasks[].worker_role`，枚举稳定排序；核心 `role`/`roles` 不作为工具入口。可选 `goal_prefix` 档不加角色字段或角色说明，只解析 `goal` 首行的精确标记（如 `[swarm-role:scout]`），次行写具体任务，不从正文、`context` 或文件猜测。标记留在任务文本里。此档的完整工具定义与合并前的 `delegator-route` 基线一致，**原有 `route` 仍在**；切档只改变角色入口，不隐藏旧功能，也不承诺与无插件的 Hermes `default` 定义相同。
- **D19 · 选路顺序。** 检查所有已显式给出的选择。非空且合法的 `route` 优先于合法角色，覆盖完整线路；显式角色非法，即使另有合法 `route`，该任务也应拒绝。没有显式路线时用显式角色，其次已配置的有效 `default_role`，最后走 `delegation` 默认线路。省略以及 `null` 视为未给对应结构化字段。禁用当前档位的角色入口、格式错误或角色不存在时，只拒绝对应任务，不能借默认路线掩盖。选出的角色线路使用和直接 `route` 同一套供应商身份、端点、共享请求头及推理强度校验，保留原来的执行期 fallback 政策。
- **D20 · 生效和恢复。** 以重建后的宿主会话工具定义和同一份角色配置为准，不承诺热改档位即时生效。结构化请求可进入 `route_request`；首行标记随已保存的 `goal` 重建，单放 `context` 则无法参加重建。恢复重新查当前映射，不承诺把原映射冻结到旧任务，也不保证切到其他 backend 后仍识别文本标记；宿主重建子代理时还可能沿用已保存的模型。变更档位、backend 或角色映射之前，先收尾旧任务；需要继续时按新配置重新派发。

**宿主边界。** `agent/delegation_provider.py:42–54` 保留 `role`；`tools/delegate_tool_routes.py:297–310,334–342` 只把声明的参数及 `goal/context/index` 交给后端；`tools/delegate_tool_continue.py:108–118,192–197` 区分选路重建和已存模型。原草案的隔离探针确认了结构化字段与 `route` 可同时到达同一回调、首行标记可重建、`context` 单独携带的选择会丢失。该探针并未验收合并后插件；业务角色也不改变核心 `leaf`／`orchestrator`。

### 16.3 随附 Skill：委派行为和选模用法分开

- **D21 · 只由用户触发。** 随项目交付名为 `swarm-mode` 的普通 `SKILL.md`。用户输入 `/swarm-mode` 时由 Hermes 原生 Skill 命令加载正文；插件不注册命令、加启动钩子或改全局提示。发布时走 Hermes 识别普通 Skill 的交付路径；不能仅靠 `ctx.register_skill()`，它会投影为 `/插件名:技能名`，不满足这个裸命令要求（`agent/skill_commands.py:381–415,573–577,604–636`）。不覆盖用户同名 Skill，也不自行更改 profile 配置来抢占命令。若交付环境未把随附文件纳入 Skill 搜索目录，说明需要的原生安装步骤，不能把“文件随包存在”算成命令已可用。
- **D22 · `swarm-mode` 只教委派优先。** 把尽可能多、适合委派的实质工作交给子代理。能独立的并行，有依赖的等结果；主代理负责拆分、派发、核验和最终交付。能交给子代理的调查、编辑或测试不要自己先做，也不要在收到可信结果后原样重做。不为了增加子代理数而空拆；必须由用户或主代理处理的授权、验收和整合照旧。需要自定义子代理模型时，只指向 `delegator-model-choice-howto`，不把整份教程一并加载。
- 正常聊天不主动加载、预装到上下文或按关键词触发；简短索引入口不等于激活。`/swarm-mode` 不自动启动子代理、不切换 backend 或模型，也不实现强制权限、额外调度、固定计划文件和复杂回执格式。它是否影响后续对话，沿用 Hermes 的指令与上下文行为，不增加独立的会话状态机。
- **D23 · `delegator-model-choice-howto` 补足工具 Schema。** 随附独立 Skill，用户要配置子代理模型、或当前任务确需显式选模而工具描述不够时才查阅；不依赖 `/swarm-mode`，也不改变编排状态。说明默认线路与逐项覆盖的区别、`route` 三字段的最小示例、如何用 `list_delegation_routes` 核对 ID、D7 设置面怎样填 `roles` 和 `default_role`、当前档位如何选角色、何时需要重建会话工具定义、显式错误为何不能改走默认。`goal_prefix` 档从当前会话或维护者给出的配置确认档位与可用角色，不从相同的工具定义反推。教程可指导维护者调整配置，但读取教程不写配置、不自动换模型、不替用户批准费用；Schema 保留字段、枚举和必要的短提示，长例子和排障进 Skill，不把 Skill 当成校验器。两个 Skill 都用普通 Skill 交付路径，不新增命令处理器。

### 16.4 新增验收

- [ ] A28 同一插件冷加载，只注册 `delegator-route` 后端；`roles={}` 和空默认角色下旧 `route`、缺省、`null`、目录和设置路径通过原有回归。不要求安装旧草案中的插件。
- [ ] A29 填两条有效角色和一条非法角色，真实工具定义只展示排序后的有效枚举。用同批验证显式角色、默认角色、`route` 覆盖、未知角色加合法 `route`、合法角色加非法 `route`；健康兄弟正常。对照直接路线与同一角色路线的身份拒绝、实际模型及 effort，不能只对比角色标签。
- [ ] A30 切到 `goal_prefix` 并重建工具定义，对照合并前同配置的 `delegator-route` 完整定义；既有 `route` 仍可用。验证首行标记、正文提及、无标记、格式错误、错档字段和结构化／文本选择器的重建行为。真实进程重启、真实调用和用量按原有分期单列。
- [ ] A31 隔离 profile 中安装随附 Skill 后，真实客户端能用裸 `/swarm-mode` 经宿主 Skill 路径加载正文；普通聊天、单独启用插件和只出现关键词时不主动附带正文。插件命令注册表中没有 `swarm-mode` 处理器；命令空调用不派活或改配置。
- [ ] A32 给同一个含可并行工作和前置依赖的示例，核对显式加载 Skill 后，实质工作由子代理承担、依赖顺序正确、主代理核实结果而非重复干活；指定角色或具体线路时，工具请求使用当前宿主已确认支持的入口。对照未加载时不注入委派优先指令，而不是要求普通聊天不能使用委派。
- [ ] A33 单独读取 `delegator-model-choice-howto`，能在不启用 `swarm-mode` 的情况下分清默认、角色和显式模型路线，并用目录与当前定义构造正确的逐项调用；覆盖两档角色入口、配置改动需重建定义和错误拒绝。未指定模型的日常委派及只调用 `/swarm-mode` 时，不自动带入 How-to 正文；现有 `route` 校验不到位时不能靠正文补救。

### 16.5 合并裁定记录

- 2026-12-01 维护者：`swarm-roster` 与 `delegator-route` 以 `delegator-route` 名义合并开发；随附用户主动调用的 `swarm-mode`，入口交给 Hermes 核心；另随附 `delegator-model-choice-howto` 补足工具 Schema 的选模说明。当前先整理需求书。独立 backend、跨插件 `passthrough_route` 和原 `swarm-dispatch` 名称均不再进入实施范围。此前的空角色表、结构化默认及可切换的低侵入入口保留；低侵入档的对照基线改为现有 `delegator-route`，确保原逐任务路线不消失。旧草案留档，不作为第二份实现要求。

### 16.6 选角入口的边界

- 现象：首行角色标记拼错时，任务可能落到默认线路；旧式顶层 `goal` 旁的结构化选择也可能未生效。
- 根因：首行文本由插件识别；顶层 `route` 和 `worker_role` 则不在宿主的转发范围内，插件无法拒绝自己没收到的字段。
- 对策：明确采用 `tasks[]`。标记使用精确的 `[swarm-role:角色名]`，第二行必须包含任务文字；与标记无关的普通标题不触发选角。角色预设先验证名称和字段格式，仅对实际选中的线路执行运行时校验。
- 验证：`test_goal_role_marker_requires_canonical_first_line_and_task_on_second_line` 覆盖错写标记、空第二行及普通标题；隔离宿主回归覆盖角色、显式覆盖、恢复重建和共享端点拒绝。

## 17. 线路隔离与恢复审查修订

- **D24 · 安全预检。** 显式路线及角色路线检查最终解析端点；识别宿主按 URL 取另一线路 `extra_headers` 或 TLS 策略的风险，包括内置线路使用自定义端点和客户端去掉查询参数的情况。遇冲突单项拒绝，合法兄弟不受影响。目录隐藏能静态识别冲突的具名线路。显式线路必须尊重实际命中的配置项及规范内置身份的禁用状态。坏端点类型不能使额度表注册整体失败，诊断不回显端点值。默认路线、执行期 fallback 和后续宿主配置热改不在该预检的保证范围内；宿主客户端按所选身份取配置的根治仍须在核心完成。
- **D25 · 错写选择器。** 首行明显使用 `[swarm-role...` 标记但分隔符、大小写等不合格式时，拒绝单项；正常 Markdown、正文或 `context` 提及继续按原行为。结构化档的工具总说明与 `route` 字段说明一起公布选路顺序；无角色及 `goal_prefix` 的定义仍与原基线一致。
- **D26 · 隔离宿主补丁的恢复契约。** 修订 D20 的补丁版行为：持久记录保存版本化路线摘要，在恢复时重算后端、端点、模型、协议和推理强度后对比，不再把旧模型拼入新路线。凭据轮换不影响等价判断。旧记录缺少摘要时须重新派发；该规则包括原本使用默认线路的旧记录。拒绝恢复后释放认领。未打补丁的宿主及同进程继续仍沿用各自原规则。
- **验收。** 在原版和补丁版的离线环境核对拒绝项、健康兄弟、客户端配置和构造前恢复拒绝。宿主补丁只在匹配的隔离副本应用；真实桌面和实际重启另验，不把离线夹具算成上线验收。

## 18. v1.4 增量：注册命令与 schema 内置教学

> 与 §16.3 的 D21–D23 冲突时，以本节为准：两份随附 Skill 已废弃删除，蜂群入口改为插件注册命令，选模教学并入 `delegate_task` 工具描述。改造计划全文见同目录 `PLAN-v1.4.md`。

- **D27 · 废弃随附 Skill，改注册 `/swarm` 命令。** 删除 `skills/swarm-mode/` 与 `skills/delegator-model-choice-howto/` 两目录及 `tests/test_swarm_skills.py`。根因：宿主对 Python 插件（`kind: backend`）的 `skills/` 目录没有任何自动扫描——`plugins_loader.py:779` 全文唯一一处 skill 注册在 portable 分支内，Python 插件的技能必须在 `register()` 里显式调 `ctx.register_skill()`；原实现没有调，两目录是死文件，`/swarm-mode` 命令、skills_list 与系统提示词技能索引全都看不到（D21 设想的“普通 Skill 交付路径”在本插件形态下不成立）。蜂群入口改为 `register()` 内 `ctx.register_command('swarm', handler, ...)`：`/swarm [任务文字]` 登记当前 session 并返回确认文本（handler 返回值只是打印，不会变成模型的一轮输入，故行为约束不依赖返回文本，见 D28）；`/swarm off` 解除。`swarm` 无内建命令冲突。不注册任何 skill，不留双轨。
- **D28 · 蜂群两层强制：主代理只读 + 派工。** 命中蜂群 session 的约束是硬闸，不是提示词约束：
  - **层 A（`llm_request` 中间件，工具菜单裁剪）**：把发给模型的 `request['tools']` 过滤为只读+派工白名单（README 列全）。模型看不到写工具，就不会尝试调用。只影响单次 API 请求的 tools 数组，不修改 agent 对象的真实工具集。
  - **层 B（`tool_execution` 中间件，执行兜底）**：命中蜂群 session、非子代理、且 tool_name 不在白名单时不调 `next_call`，直接短路返回拒绝 JSON（`{"error": "swarm mode: parent is read-only; delegate this via delegate_task"}`）。历史消息里残留的旧写工具名被模型硬调时也执行不了。`tool_call` 会被宿主 unwrap 成真实工具名后重入执行链，层 B 按真实 tool_name 拦截，白名单可保留 tool_call。
  - **子代理豁免**：中间件回调先查 `agent.delegation_context.is_delegated_child_context()`（ContextVar，子代理执行期间为 True）直接放行，再按 session_id 查表兜底（子代理 session_id 与父不同，天然不命中），双保险。子代理工具组由 `_resolve_child_toolsets` 从父 agent 的真实工具集推导，不看层 A 裁剪后的 API 菜单，因此天然继承完整工具组（照旧被宿主剥离 DELEGATE_BLOCKED_TOOLS：子代理不能再派工，蜂群单层扇出）。
  - **状态与恢复**：蜂群 session 表是进程内存（模块级 dict），不持久化、不写状态文件；Gateway 重启后状态丢失，fail-open 自动恢复普通模式。README 注明。
- **D29 · 模型选择教学内置 `delegate_task` schema。** 宿主 `tools/delegate_tool.py:839-840` 每次构建 schema 时调 active provider 的 `description()`，其返回值就是工具描述的一部分——无需宿主改动或 Skill 加载。`description()` 追加段包含：`route` 最小示例（`{"provider": "custom", "model": "<model-id>", "effort": "low"}`）、发现流程（不知道 ID 先查 `list_delegation_routes`，禁止猜）、动态角色列表（仅 `role_selector=parameter` 且 `roles` 非空时渲染当前已配置角色名，随设置变化）及优先级说明（显式 route > 显式角色 > `default_role` > Hermes 默认）。追加段目标 ≤1200 字符，每次调用都进上下文，示例用最短形态；角色表为空时不渲染角色段。`task_parameters()` 里 `route.description` 补同一示例；不改动 D5 冻结的字段结构与枚举。

### 2026-12-02 Python 插件 skills/ 目录不自动扫描

- 现象：随包交付的 `skills/swarm-mode/`、`skills/delegator-model-choice-howto/` 在 `/swarm-mode` 命令、skills_list、系统提示词技能索引中全部不可见，用户报告“搜索不到”。
- 根因：宿主 `plugins_loader.py` 只在 portable 插件分支注册技能（:779 全文唯一一处）；Python 插件（`kind: backend`）的 skills 目录没有任何自动扫描，必须在 `register()` 内显式调 `ctx.register_skill()`。
- 对策：本次直接废弃两随包技能并删除目录，蜂群入口改 `ctx.register_command('swarm', ...)` 注册命令，选模教学并入 `delegate_task` 的 `description()`（D27、D29），不留技能双轨。
- 验证：删除后 `ls skills/` 为空；doctor 无 WARN；`/swarm` 命令在命令面板可见（Desktop 实测属验收项）。

### 2026-12-02 Windows 8.3 短路径致夹具守卫误判

- 现象：测试夹具的路径守卫在 Windows 上偶发误判，同一目录被判为“不在预期路径下”。
- 根因：Windows 会把长路径折叠成 8.3 短名（如 `HERMES~1`），未规范化的 `Path` 字符串比较对同一物理路径得出不等结果。
- 对策：夹具守卫中 `Path` 比较一律先 `.resolve()` 再比，不直接比字符串或未解析路径。
- 验证：审查报告背书（2026-12-02-01-delegator-route-v1.3-readonly-review），三处守卫修复后离线回归全绿。

### 2026-12-02 隔离夹具文件清单须随插件文件集合同步

- 现象：v1.4 新增 `swarm.py` 并在 `register()` 接线后，全量回归中 host_integration/recovery 两套隔离夹具的子进程全部报 `Failed to load plugin ... swarm.py: No such file or directory`，外层 2 项 FAIL、内层 9 项 ERROR。
- 根因：两套夹具搭建临时 HERMES_HOME 时只拷 `('plugin.yaml', '__init__.py')` 白名单（test_host_integration.py:85、test_recovery_drift.py:92），新增的运行时必需文件不在清单里，插件在隔离宿主内加载即炸。
- 对策：插件新增运行时必需文件时，同步更新所有隔离夹具的拷贝清单；本次两处清单补 `'swarm.py'`。另：单测 FakeCtx 需随 register() 新注册面补 `register_command`/`register_middleware` 假方法，否则注册失败虽 fail-open 但日志噪声掩盖真实断言。
- 验证：补清单后全量 56 项 OK（50 过 3 跳过，跳过项为需隔离宿主补丁的既有设计）；doctor 零 WARN。

### 2026-12-02 llm_request 中间件返回契约与工具菜单线形

- 现象：计划稿假设 llm_request 回调直接返回改写后的 request dict；实测宿主会忽略裸 dict。
- 根因：`hermes_cli/middleware.py` `_apply_request_chain`/`plugins_dispatch.invoke_middleware` 约定回调返回 `{'request': <改写 dict>}` 包装（或 None 保持原样）。且工具菜单线形随 api_mode 变化：chat_completions `{'type':'function','function':{'name'}}`、codex responses `{'type':'function','name'}`、anthropic `{'name','input_schema'}`、bedrock 在 `request['toolConfig']['tools']` 的 `{'toolSpec':{'name'}}`。
- 对策：swarm.py 的 `_tool_entry_name` 覆盖四种线形，bedrock toolConfig 单独过滤；返回一律 `{'request': ...}` 包装。
- 验证：真实宿主链路探针（scratch/probe_integration_v14_r2.py）菜单裁剪、短路拒绝、off 放行全过。

### 2026-12-02 manifest 无 provides_middleware/provides_commands 合法键

- 现象：子代理报告称宿主 validate 要求 manifest 声明 `provides_middleware`。
- 根因：误读——`plugin_catalog.py` 的 `CatalogCapabilities.provides_middleware` 是插件市场目录条目的字段，不是本地 plugin.yaml 的键；`_KNOWN_MANIFEST_FIELDS`（plugins_manifest.py:32-39）无 provides_middleware/provides_commands；doctor 只对 hook/tool 两类对账（plugin_dev.py:482-491）；`register_middleware` 无 manifest 门槛（plugins_context.py:803）。
- 对策：plugin.yaml 只补 `provides_tools`，不造键。
- 验证：doctor 零 WARN 零 ERROR。

### 2026-12-05 max_batch 核心管理器在 v0.23.6 仍未落地（现盘核对）

- 现象：plugin.yaml/README 曾把 max_batch 强制执行表述为"核心 Gateway 额度管理器（阶段二）"，易被读成已存在或即将自动生效。
- 根因：宿主 v0.23.6（HEAD a6d60eda2a）全仓 grep 无 `provider_limits`/`max_batch` 任何消费者；`agent/delegation_provider.py` 的 `DelegationProvider` 协议只有 `route_task`/`task_parameters`/`route_keys`/`settings`/`description` 等路由面，**无 limits/并发额度接口**。D10 核心管理器至今未实现，`provider_limits()` 是插件自造方法、宿主不调用。
- 裁定（主人 2026-12-05 授权助理决定）：max_batch 维持**纯解析校验+供表**，不宣称强制限流；不在插件侧造独立包装工具强制（PROMPT §8 已排除：看不到全局执行）。要真正生效须核心侧实现 D10（宿主改动，另行报批）。文档措辞改为诚实标注"v0.23.6 宿主无此管理器，未实现"。
- 验证：`git grep provider_limits/max_batch` 宿主零命中（除 mlops 技能文档的无关 max_batch_size）；插件 56 项测试仍全绿（校验逻辑不变）。

### 2026-12-08 /swarm 注册与执行保障缺口（部分注册谎报已启用、armed 判定异常 fail-open）

- 现象：两处保障缺口——①任一强制中间件注册失败时仅记 warning，`/swarm` 照样激活并宣称只读保护，实际无强制；②已激活会话在 `_session_is_armed_parent` 判定抛异常时回调 fail-open 放行，白名单外写工具可能被执行。
- 根因：`register_swarm` 三段注册各自 try/except 但不汇总结果，命令侧无从得知强制是否完整；两层回调用同一个宽泛 try 把"判定异常"与"正常判定为未激活"混同处理。
- 对策：`register_swarm` 记录 `_enforcement_complete`（两中间件均成功才为 True），`/swarm` 激活路径在该标志为 False 时拒绝并返回 "NOT armed"（`off` 路径保持优雅）；两层回调把 armed 判定单独 try，异常时回退 `_session_maybe_armed`（纯查表、不抛异常）继续强制——子代理 session_id 不在表中，天然不受影响。未激活会话异常路径维持 fail-open，行为不变。
- 验证：test_swarm_command 先红（30 项：新增 4 项、改写 2 项旧 fail-open 断言）后绿；全量 `Ran 59 tests / OK / offline host suite complete 50 skipped 3`。
