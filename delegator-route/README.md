# delegator-route

Hermes delegation backend：给 `delegate_task` 的 `tasks[]` 增加逐任务模型路由参数 `route`，让同一批委派的子代理可以分别走不同的供应商、模型和推理强度。

意图母版见同目录 `PROMPT.md`（v1.1，D1–D13）。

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

- `provider`：选一个明确的 Hermes 供应商 ID，例如 `openrouter`、`custom:<配置名>`，或已注册的插件供应商 ID。复用 Hermes 的别名规则；有名称冲突时请用唯一的配置名。`auto` 和没有具名配置的裸 `custom` 不用作显式线路。
- `model`：该供应商上要运行的模型名。
- `effort`：`none/low/medium/high/xhigh/max/ultra`，映射为核心路由的 `reasoning_effort`。
- `route` 可省略或传 `null`：两者走 `delegation` 默认线路，行为与内置 default backend 一致。
- 非空 `route` 必须给齐三个字段。字段不合法、线路不存在或预检发现 Hermes 将请求解析到另一家时，只拒绝该任务，不借默认线路，也不偷偷换到 OpenRouter。明确选择 OpenRouter 或配置了 fallback 时，仍由 Hermes 正常处理。
- 单参数 `goal` 调用（不走 `tasks[]`）不支持 `route`，继续走默认路由。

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
- 非法条目：插件按规范供应商 ID 校验，别名、大小写及首尾空格不会绕过；同一供应商写了多个设置键时报错。顶层 `providers: null` 会保留原值并拒绝显式路由；省略 `providers` 才补 `{}`。默认路由的额度校验留给第二期。
- **重要**：额度强制执行需要 Hermes 核心的 Gateway 级管理器（PROMPT D10，并发分期），当前 v0.1.0 只解析、校验并暴露 `provider_limits()` 供表，不声称限流已生效。README 与设置面板说明一致，不留“配置了但什么都没发生”的坑。

## 启用（实验版，建议先在隔离 profile 试用）

1. 按上述设置示例放在 `plugins/custom-plugins/delegator-route/`，运行 `hermes plugins enable custom-plugins/delegator-route`。这个命令使用 `plugins.enabled`；`plugins.entries.<id>.settings` 用于保存插件设置。
2. 选择 backend：`delegation.backend: delegator-route`
3. 保存配置并重启 Hermes 后，开新会话确认 `delegate_task` 的 `tasks[]` 包含 `route`。修改供应商设置后也需要重启以重新读取。

默认 backend（`default`）下工具 Schema 不会出现 `route` 字段；带 `route` 的任务会被核心拒绝并提示 backend 不匹配，不会静默落到默认模型。

## 已知边界

- 路由预检只拒绝有问题的任务。预检会复用宿主的凭据解析，但不会发送子代理推理请求。Hermes v0.23.4 在构造前还会再解析，因此不要在委派期间热切换供应商配置；两次读取并非原子操作。如果 Hermes 在构造子代理时拒绝启动，宿主可能中止整批。
- `route.label` 表示原本请求的线路；结果里的 `route.provider` / `route.model` 是实际执行值。若配置了 `delegation.fallback_providers`，发生换线时以实际值和 `fallback_activated` 为准。
- 持久恢复须保持相容的 backend，切到 `default` 会明确拒绝恢复先前带有显式路由的任务。

## 验收状态

- A1、A3–A5、A18–A20 已做离线回归：真实插件加载和工具 Schema、`null`／缺省、显式错路拒绝、具名供应商与额度校验、模拟子代理调度、恢复路由解析。尚未演练真实进程重启。
- A2 待验收：用实际模型运行同批两个不同 provider/model 的任务，核对路由与 `state.db.session_model_usage` 的 `billing_provider/model`。
- A7–A8 验证官方设置路径的加载和缺键回填，未演练 Desktop/TUI 界面保存。旧 `config` 同名值仍按 Hermes 的兼容规则读取。
- 离线测试：在 Hermes 的 Python 环境中运行 `python -B -m unittest discover -s tests -v`；必要时把 `PYTHONPATH` 指向 Hermes 源码根目录。夹具不使用当前 profile 的凭据，也不调用真实模型。

## 文件清单

| 文件 | 作用 |
|---|---|
| `PROMPT.md` | 需求书 v1.1（D1–D13） |
| `__init__.py` | `DelegatorRouteProvider`（DelegationProvider 实现）+ `register(ctx)` |
| `plugin.yaml` | manifest + `providers` 设置的 config_schema |
| `tests/test_delegator_route.py` | 单元测试（依赖 Hermes 宿主模块，无需额外测试库） |
| `tests/test_host_integration.py` | 离线真实加载器、路由及恢复回归 |
