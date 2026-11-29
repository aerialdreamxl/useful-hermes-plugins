# delegator-route 需求书

> 本文件是项目的意图母版：代码是它的实现，不是它的定义。
> 版本：v1.1；D1-D10 沿用，路由与并发补充约定以第 12 节为准。
> 最后更新：2026-11-29
> 宿主锚点：Hermes Agent v0.23.4（2026.9.24，commit 8fc037444731）。

## 1. 目标

为 Hermes 的 `delegate_task` 增加逐任务模型路由能力：同一次批量委派中，不同子代理可以使用不同的 Hermes 供应商识别码、模型名和推理强度。

同时提供按供应商配置的 `max_batch` 并发额度，限制当前运行的 Hermes Gateway 中同一供应商名下正在执行的智能体数量。这里的“智能体”包括正在运行的会话和正在运行的子代理，防止混合委派、并行会话和后台任务叠加后把某个供应商的可承受并发打满。

路由配置与并发额度均使用 Hermes 官方插件设置面，不散落到核心供应商条目或插件私有配置文件中。

## 2. 已冻结决策

| 编号 | 决策 |
|---|---|
| D1 | 模型可见参数命名为 `route`，不再使用会被核心保留字段拦截的 `model`。 |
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

- `route` 整体可选；缺省或显式 `null` 沿用当前 `delegation` 默认路由，与内置 default backend 一致（D11）。
- 非 `null` 的 `route` 必须是对象，且只含 `provider/model/effort`。
- `provider` 与 `model` 必须是非空字符串；`provider` 是 Hermes 供应商识别码，不是显示名称、URL 或 API 密钥。
- `effort` 必须是 D5 的枚举字符串。
- 三个内层字段均为必填，避免“写了半个 route 后静默继承哪一部分”的歧义。
- `additionalProperties: false`；插件在 `route_task()` 内再次完整校验，不能只依赖模型侧 JSON Schema。

### 3.2 路由行为

- 插件把 `route.effort` 映射为返回路由的 `reasoning_effort`；不得把 `effort` 当作核心 route 键直接返回。
- `provider/model` 交给 Hermes 现有运行时供应商解析器处理，复用对应供应商的凭据、端点、API 模式和模型能力配置。
- 非空显式路线未能解析为所选供应商时，必须显式报错并拒绝该任务。默认线路仅用于省略或 `null`；执行期显式配置的 fallback 仍由宿主管理。
- 单个任务的非法 `route` 只拒绝该任务；同批其他可路由任务继续执行。
- `route` 不携带 `api_key`、URL、账号名或其他秘密。
- 未显式给出 `fallback_providers` 时，沿用 Hermes 当前对 backend 路由的默认继承规则。

### 3.3 本期边界

- 官方 `task_parameters()` 只扩展 `tasks[]`；单独使用顶层 `goal` 的调用继续走默认 `delegation` 路由，不新增顶层 `route`。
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
- [ ] A3 省略 `route` 或传 `null` 的任务继承 `delegation` 默认路由；合法的非空 `route` 不继承父模型。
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

开放裁定：零。文档可开工。

## 10. 实现提示（不是契约）

建议文件面：`__init__.py`、`plugin.yaml`、`README.md`、`tests/test_delegator_route.py`，以及本文件。路由主体实现为官方 `DelegationProvider`，通过 `ctx.register_delegation_provider()` 注册。

交付顺序：

- **模型路由分期**：只实现 D1-D7 的逐任务 `route`，不触碰核心。完成 A1-A9 后即可独立验收。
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

## 脱敏记录

- D2 的开发机绝对路径改用通用插件路径；审批与裁定称谓改为维护者。

## 12. v1.1 路由补充约定

- **D11 · 默认线路。** 维护者裁定：省略 `route` 或显式传 `null`，均沿用 Hermes `delegation` 默认线路。非空对象必须完整、合法；错误的显式供应商不借默认线路，也不应被通用解析器无声换成 OpenRouter。默认线路本身可以选择 OpenRouter，明确请求 OpenRouter 或在宿主配置中显式设置的 fallback 仍由 Hermes 处理。
- **D12 · 身份与配置。** 显式 `provider` 必须定位一个 Hermes 已知的供应商或有名字的已配置端点，不接受 `auto`。没有特定端点身份的裸 `custom` 或通用本地别名不接受；已有具名项或 Hermes 托管 llama.cpp 的明确入口可照常使用。插件复用宿主身份解析并检查返回的供应商；具名端点保留彼此独立，预检时核对具名端点。当前宿主会在构造前再次解析；官方扩展未提供将预检结果绑定到最终解析的接口，不承诺在并发重配时两次解析的原子性。`providers` 缺键补 `{}`；显式 `null` 保留原值，告警并拒绝显式路由。有效额度和非法条目按同一规范身份索引；多个设置键指同一身份时拒绝该供应商的显式路由，不任取其一。默认线路、活跃会话、fallback 的额度统一校验仍由第二期 Gateway 准入处理；旧 `config` 只按宿主兼容规则读取，不自动迁移或覆盖用户值。
- **D13 · 调度及恢复。** 插件只负责路由预检；宿主构造阶段的异常可能中止整批。若要继续其他可运行任务，须在核心区分任务级错误与整批错误并回收资源。持久恢复目前要求相容的 backend；未来若支持切换后恢复，必须保留原 backend、验证端点身份，身份变化或 backend 不可用时明确拒绝。第二期如主会话在同供应商持有额度、同步子任务又因额度不足需要等待，应明确拒绝等待的任务，提示在支持结果回传的会话使用后台排队。不得在持有原线路额度的同时无限等待 fallback，等待额度不占通用执行线程。

验收增量：

- [ ] A18 同批省略 `route` 与 `route: null` 均使用默认线路；明确选错的非空路线只拒绝单项。实测未知 ID 和已知 ID 被宿主解析到他处的两类拒绝，同时确认明确选择 OpenRouter 的正例。
- [ ] A19 宿主别名与规范名命中同一非法设置；重复配置同一身份明确报错；不同的命名供应商仍有独立额度。顶层 `providers: null` 被拒且不回写。
- [ ] A20 冷加载真实插件及工具 Schema，覆盖两种命名 provider、非法兄弟任务及同 backend／切换 backend 后的离线路由恢复；真实调用与用量对账仍按 A2 单列。
- [ ] A21 第二期 `max_batch: 1` 的同供应商同步父子、fallback 互等、取消释放及其他供应商推进均有隔离调度回归；宿主构造失败的任务级隔离也是核心侧工作。
