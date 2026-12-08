# delegator-route

Hermes delegation backend：同一批子代理可以选不同的供应商、模型和推理强度，既可直接填 `route`，也可选用维护者配置的角色预设。

意图母版见同目录 `PROMPT.md`（v1.4，`/swarm` 注册命令与 schema 内置教学见第 18 节；角色路由见第 16 节）。

## 功能

### 逐任务 `route`（已实现）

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

- `provider`：选一个明确的 Hermes 供应商 ID，例如 `openrouter`、`custom:<配置名>`，或已注册的插件供应商 ID。`moa`、`azure-foundry` 和 Vertex 系列裸名称沿用宿主的内置线路优先级；如需选择同名自定义项，写 `custom:<配置名>`。有具名项别名冲突时请用唯一的配置名。`auto` 和没有具名配置的裸 `custom` 不用作显式线路。
- `model`：该供应商上要运行的模型名。
- `effort`：`none/low/medium/high/xhigh/max/ultra`，映射为核心路由的 `reasoning_effort`。
- `route` 可省略或传 `null`：有显式角色或有效默认角色时使用其线路；否则走 `delegation` 默认线路。
- 非空 `route` 必须给齐三个字段。字段不合法、线路不存在或预检发现 Hermes 将请求解析到另一家时，只拒绝该任务，不借默认线路，也不偷偷换到 OpenRouter。明确选择 OpenRouter 或配置了 fallback 时，仍由 Hermes 正常处理。
- `codex_app_server` 用 Codex 自己的供应商配置和登录，Hermes 返回的端点和凭据并不用于执行。即使供应商名和 URL 看似匹配，两种预检也都会拒绝该显式任务。省略 `route` 或传 `null` 的合法默认线路不受此限制；不要在默认线路不满足要求时用省略路由来绕过拒绝。
- `route` 和 `worker_role` 只放在 `tasks[]` 内。随旧式顶层 `goal` 提交时，Hermes v0.23.5 会忽略这两个字段，仍可能按首行标记、默认角色或默认线路启动任务。

### 可选角色预设

在 **Settings → Plugins → delegator-route** 中填 `roles`（JSON），例如下列结构；模型 ID 应替换为当前 profile 的实际值：

```json
{
  "scout": {"provider": "custom:alpha", "model": "Scout/Model", "effort": "low"},
  "review": {"provider": "custom:beta", "model": "Review/Model", "effort": "high"}
}
```

- `roles` 出厂为 `{}`，不展示角色字段；角色名以字母或数字开头，可含字母、数字、`_`、`-`，区分大小写。字段格式错误的预设不列入枚举；枚举只说明该名称可选。实际使用角色线路时，才执行供应商与端点校验；若显式 `route` 覆盖它，只校验实际选中的线路。
- `default_role` 出厂为空。填有效角色名后，仅在任务既没给显式 `route`、也没选显式角色时生效；名称无效会告警并沿用默认线路。
- `role_selector: parameter` 是默认档：如工具定义展示 `worker_role`，在任务里填 `"worker_role": "scout"`。`goal_prefix` 档保留原 `route` 定义，用 `"goal": "[swarm-role:scout]\n检查指定文件"` 选角；首行标记必须精确匹配，次行不可留空，不从 `context` 或后续行猜角色。显式 `route` 覆盖有效角色的整条线路；未知角色加有效 `route` 仍拒绝该任务。
- 角色及档位设置在插件加载时读入。改设置后让宿主重新加载插件并重建会话工具定义，再验证。后台恢复按当前表重建，不能把表内新值当作旧任务实际使用的模型；改档位或后端前先收尾旧任务。

### `/swarm` 蜂群模式（注册命令）

由插件 `register()` 注册会话内命令，无需安装任何 Skill：

- **`/swarm [任务文字]`**：激活当前会话的蜂群模式。带任务文字时确认文本会提示直接发送该任务（命令 handler 不能替你注入一轮输入）。
- **`/swarm off`**：解除当前会话的蜂群模式。

激活后主代理只做拆解、派工、核验与交付——这是**两层硬强制，不是提示词约束**：

- **层 A（工具菜单裁剪）**：发给模型的工具列表被过滤为下方只读+派工白名单，模型看不到写工具。
- **层 B（执行兜底）**：即使模型硬调白名单外的工具，执行层直接短路拒绝并返回 `swarm mode: parent is read-only; delegate this via delegate_task`，工具不会真正执行。`tool_call` 被宿主展开成真实工具名后同样会被层 B 拦截。

子代理**继承完整工具组**（工具集从父代理的真实工具集推导，不受层 A 裁剪影响），照旧不能再派工（宿主剥离 `delegate_task`），蜂群为单层扇出。

蜂群状态保存在 Gateway 进程内存中，不持久化：**Gateway 重启后状态丢失，自动恢复普通模式**（fail-open），需要时重新 `/swarm`。

保障语义（2026-12-08 修复）：

- 若任一强制中间件注册失败，`/swarm` **拒绝激活**并返回 “NOT armed” 提示（不会谎报已启用）；插件重载注册成功后恢复可激活。
- 已激活会话的 armed 判定若发生异常，按 session 表**兜底继续强制**（fail-closed）：白名单外工具照样拒绝。未激活会话与子代理在异常时照旧放行（fail-open），行为不变。

白名单（层 A 裁剪与层 B 拦截共用同一常量）：

```
delegate_task, list_delegation_routes, read_file, search_files, skill_view, skills_list,
web_search, web_extract, lcm_grep, lcm_recall, lcm_expand, lcm_recent, lcm_describe,
lcm_expand_query, clarify, tool_search, tool_describe, tool_call, todo_list,
session_search, minimem_recall, minimem_stats
```

### 子代理模型选择教学（已内置工具描述）

选模教学**已内置 `delegate_task` 的工具描述**，无需加载任何 Skill：描述追加段包含 `route` 最小示例、发现流程（不知道供应商/模型 ID 时先调 `list_delegation_routes` 查询，禁止猜）与角色预设说明（`role_selector=parameter` 且 `roles` 非空时动态列出当前已配置角色名，随设置变化）。选路优先级：显式 `route` > 显式角色 > `default_role` > Hermes 默认委派线路。追加段控制在约 1200 字符内，避免膨胀每次调用的上下文。

### 提供商与模型目录

| 调用参数 | 返回 |
|---|---|
| `{}` | 当前 profile 登记的提供商 ID，以及 `default_route` 的配置值（空值为 `null`，不推测实际继承路线）。 |
| `{"provider":"custom:alpha"}` | 该线路的 `provider`、`models` 和 `default_model`；ID 可直接填到 `route.provider`。 |

`list_delegation_routes` 从当前 profile 的本地配置文件与管理层覆盖合并出目录，支持 `providers`、旧式 `custom_providers` 及明确归属的 `model`、`delegation` 模型。查询不会展开环境变量，也不会备份配置、发现插件或读取运行时凭据。包含变量引用、URL 或明显像凭据的 ID 会被省略；端点另有覆盖且无法匹配时，不把模型归给已有线路。远程配置后端、独立插件宿主模式下查询会明确提示不可用。若会话使用启动时冻结的配置，目录只展示本地文件与该会话一致的线路和模型；改配置后要看完整新目录，可开新会话。

目录不列出通用 `custom` 或只指向它的别名；有具名配置的线路仍按 `custom:<配置名>` 返回。旧式 `custom_providers` 的禁用记录虽然不显示，仍参与重名判定。空 `models` 表示没有可展示的本地模型 ID；未知提供商会报错。目录不检查账号权限或服务在线状态，也不限制显式路由能填哪些模型。主代理只在需要显式选路而不确定 ID 时查询，使用默认委派无需查询。

查询某条线路时，从 `providers` 数组取 ID。`default_route.provider` 是配置原值，例如 `glm`；目录可能把该线路列为 `zai`。坏端点、旧式同名线路和存在请求头串用风险的共享端点不会列为可选线路。

### `max_batch` 供应商额度（仅解析校验，强制执行属阶段二）

设置路径（官方插件设置面，完整插件 ID 带前缀）：

```yaml
plugins:
  entries:
    custom-plugins/delegator-route:
      settings:
        providers:
          openrouter:
            max_batch: 4
```

- 语义：正整数=该供应商在当前运行 Gateway 中活跃智能体（正在运行的会话+正在运行的子代理，空闲会话不计）的上限；`0` 或未配置=不加供应商级限制（全局 `delegation.max_concurrent_children` 仍生效）。小数、负数、布尔、字符串、多余字段一律配置错误。
- 非法条目：插件按规范供应商 ID 校验，别名、大小写及首尾空格不会绕过；同一供应商写了多个设置键时报错。非法 `max_batch` 的报错不回显字段原值。顶层 `providers: null` 会保留原值并拒绝显式路由；省略 `providers` 才补 `{}`。默认路由的额度校验留给第二期。
- **重要**：额度强制执行需要 Hermes 核心的 Gateway 级管理器（PROMPT D10，并发分期）；插件只解析、校验并暴露 `provider_limits()` 供表，当前未实现强制限流。**2026-12-05 现盘核对（v0.23.6）**：宿主全仓无 `provider_limits`/`max_batch` 消费者，`DelegationProvider` 协议（`agent/delegation_provider.py`）只有 `route_task`/`task_parameters`/`route_keys` 等路由面、无 limits 接口——核心管理器至今未落地。故 `max_batch` 现阶段是**纯校验+供表**，配置了也不会真正限流；要生效须核心侧实现 D10（属宿主改动，需另行报批），插件侧无法独立强制（独立包装工具看不到全局执行，PROMPT §8 已排除）。

## 启用（实验版，建议先在隔离 profile 试用）

1. 按上述设置示例放在 `plugins/custom-plugins/delegator-route/`，运行 `hermes plugins enable custom-plugins/delegator-route`。这个命令使用 `plugins.enabled`；`plugins.entries.<id>.settings` 用于保存插件设置。
2. 选择 backend：`delegation.backend: delegator-route`
3. 保存配置并重启 Hermes 后，开新会话确认 `delegate_task` 的 `tasks[]` 包含 `route`。正在进行的聊天保留其原有的委派后端和工具定义；能查到 `list_delegation_routes` 只表示目录可用，不代表当前聊天已经开启显式路由。如果本机提供 `/delegation` 命令，也可以用 `/delegation delegator-route --now` 切换后检查 `route`。如果限制了会话工具集，请确认允许插件工具集 `delegator-route`。修改插件的并发额度设置后也需要重启；目录随可读配置更新。

默认 backend（`default`）下工具 Schema 不会出现 `route` 字段；带 `route` 的任务会被核心拒绝并提示 backend 不匹配，不会静默落到默认模型。

## 已知边界

- 未打补丁的 Hermes 和 `plugins.isolation: host` 下的独立插件进程保留插件预检：预检和宿主实际解析是两次操作，可能额外选择凭据池条目，委派期间不要热切换供应商配置。预检出错只拒绝该任务；宿主构造阶段的异常仍可能中止整批。
- 显式路线与选中的角色路线会检查实际解析的端点。若宿主按 URL 查 `extra_headers`、`ssl_verify` 或 `ssl_ca_cert` 可能用到另一条线路的设置，插件会在启动前单项拒绝。目录也会隐藏能静态发现冲突的具名线路。要保留独立账号或 TLS 策略，请给它们配置不同的端点。默认路线、执行期 fallback 和构造期间热改配置不在此检查范围内。
- 被禁用的旧式具名线路不可直接选用，也不可经角色选用；内置线路换用别名也不会绕过禁用。额度表引用了坏地址时，仅对应项不可用，其他线路仍可选。
- [可选宿主补丁](contrib/hermes-v0.23.5-runtime-route-check.patch) 针对 Hermes `v0.23.5`（`a428f5344f`）的进程内插件模式。它在构造前核验宿主解析出的供应商和端点，插件不再额外取凭据；同批 8 个相同合法任务的解析次数从 9 次降到 1 次。它不改变 SDK 按 URL 查头的行为，也不提供通用的批次失败隔离。补丁未应用到当前安装；请先在独立的匹配源码树上 `git apply --check`，再验证。
- `route.label` 表示原本请求的线路；结果里的 `route.provider` / `route.model` 是实际执行值。若配置了 `delegation.fallback_providers`，发生换线时以实际值和 `fallback_activated` 为准。
- **跨进程恢复：** 可选补丁在子代理构造前比较保存的路线摘要。后端、端点、模型、协议或推理强度变化时拒绝继续，提示重新派发；仅轮换 API 密钥不影响恢复。旧记录没有摘要，无法证明原路线，补丁会拒绝这类记录（包括旧的默认路线）。不打补丁仍沿用宿主原有恢复规则：可能拿保存的模型配上新角色的参数，改配置前请先收尾旧任务。同进程继续不变。

## 验收状态

- A28–A30 已做离线回归：真实插件注册、角色枚举和优先级、首行标记、同批错误隔离、共享端点拒绝、结构化与文本选择器的恢复重建。未演练真实进程重启。
- v1.3 的 A31、A33（随附 Skill 命令与按需加载）随两技能目录废弃而作废；v1.4 的 `/swarm` 命令注册、两层强制、子代理豁免与 Desktop 实测属新验收项（见 PLAN-v1.4.md 验收节），尚未完成。
- A1、A3–A5、A18–A20 已做离线回归：真实插件加载和工具 Schema、`null`／缺省、显式错路拒绝、具名供应商与额度校验、模拟子代理调度、恢复路由解析。尚未演练真实进程重启。
- A2 历史实测：旧版插件在临时 profile 用通义千问和 DeepSeek 跑过同一批任务，返回的路线与 `state.db.session_model_usage` 中的 `billing_provider/model` 一致。当前版本未重新发起付费调用，也未完成桌面验收或供应商实际扣费核对。
- A25–A27 已做离线回归：旧式重名、共享 URL 的认证头、包含坏端点的混合批次、驼峰配置别名和本地模型启动提示。
- A7–A8 验证官方设置路径的加载和缺键回填，未演练 Desktop/TUI 界面保存。旧 `config` 同名值仍按 Hermes 的兼容规则读取。
- 离线测试：在 Hermes 的 Python 环境中运行 `python -B -m unittest discover -s tests -v`；必要时把 `PYTHONPATH` 指向 Hermes 源码根目录。夹具不使用当前 profile 的凭据，也不调用真实模型。验证可选宿主补丁时，把 `PYTHONPATH` 指向已打补丁的隔离源码树，并设置测试变量 `DELEGATOR_ROUTE_EXPECT_RUNTIME_CHECK=1`；补丁专属用例会检查解析调用次数、缓存隔离及独立插件进程代理的兼容分支；恢复用例覆盖模型、协议、推理强度、后端变更和旧记录拒绝，也核对 SQLite 恢复认领是否释放。

## 文件清单

| 文件 | 作用 |
|---|---|
| `PROMPT.md` | 需求书 v1.4 |
| `__init__.py` | `DelegatorRouteProvider`（DelegationProvider 实现）+ `register(ctx)` |
| `swarm.py` | `/swarm` 命令、蜂群 session 表、白名单常量与两层中间件回调 |
| `plugin.yaml` | 插件清单、额度及角色设置定义 |
| `tests/test_delegator_route.py` | 单元测试（依赖 Hermes 宿主模块，无需额外测试库） |
| `tests/test_host_integration.py` | 离线真实加载器、路由及恢复回归 |

## 版本历史

- **0.2.0**（v1.4）：废弃并删除 `skills/swarm-mode/`、`skills/delegator-model-choice-howto/` 两随包技能与 `tests/test_swarm_skills.py`（Python 插件 skills 目录不被宿主自动扫描，属死文件）；蜂群入口改为 `register()` 注册的 `/swarm` 命令，主代理只读+派工由 `llm_request`/`tool_execution` 两层中间件硬强制；子代理模型选择教学内置 `delegate_task` 工具描述；清单补 `provides_tools`。
- **0.1.0**（v1.3）：逐任务 `route`、角色预设（`roles`/`default_role`/`role_selector`）、`list_delegation_routes` 目录工具、`max_batch` 解析校验、显式路由身份与端点预检。
