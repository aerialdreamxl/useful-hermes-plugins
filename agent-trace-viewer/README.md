# agent-trace-viewer — 会话轨迹查看器 / OpenAI 格式导出

给 Hermes 补一个 DeepSeek-Harness 风格的 **agent trace 界面**：只读浏览 `state.db` 里的历史会话（消息流、工具调用、token 数），并支持**一键导出标准 OpenAI `messages[]` JSON**——方便把真实轨迹拿去喂别的模型做对比、写评测集、或者纯粹存档研究。

纯 UI/后端插件：**不向模型注册任何工具、不挂任何钩子**，对 agent 行为零影响。

## 组成

| 部件 | 路径 | 作用 |
|---|---|---|
| Dashboard 后端 | `dashboard/plugin_api.py` | 只读 FastAPI 路由，挂载于 `/api/plugins/agent-trace-viewer/` |
| 桌面端页面 | `desktop/plugin.js` | Hermes Desktop 内的 trace 渲染与导出按钮 |

## 安装与启用

1. 目录放入 `$HERMES_HOME/plugins/agent-trace-viewer/`（可嵌一级分类目录）。
2. `config.yaml` → `plugins.enabled` 加顶层名称 `agent-trace-viewer`；源码嵌套在 `custom-plugins/` 时先按下方“顶层部署发现限制”建立顶层链接。
3. 重启 Hermes Desktop。后端 API 随 dashboard/web server 自动挂载，桌面端出现对应页面。

## API 一览（全部只读，直接对 `state.db` 走 `mode=ro`）

```
GET /api/plugins/agent-trace-viewer/health
GET /api/plugins/agent-trace-viewer/sessions?limit=100&offset=0&q=关键词
    → 会话列表（标题/模型/来源/消息数/工具调用数/时间），q 匹配标题与 id
GET /api/plugins/agent-trace-viewer/sessions/{id}/messages?limit=300&offset=0&order=latest|oldest
    → 宿主"逻辑显示转录"投影后的分页（同一消息只出现一次）
GET /api/plugins/agent-trace-viewer/sessions/{id}/export?format=openai|archive
    → 校验过的 OpenAI messages[] 重放，或含可见性标记的原始行归档
```

不想要桌面端的话，这几个 HTTP 接口本身就是完整功能，`curl` 即可用。

**导出接口需要会话鉴权**：`/sessions/{id}/export` 会把完整转录（含推理、工具参数、系统提示词）吐出来，属高价值数据，故要求携带 dashboard 的会话令牌——桌面端经 Electron IPC 自动带头。手写 `curl` 时只用请求头：`X-Hermes-Session-Token: <token>`、兼容别名 `X-Hermes-Token: <token>` 或 `Authorization: Bearer <token>`。**导出端点不再接受 `?token=<token>`**：宿主合规客户端（桌面 `pluginRest`、dashboard SPA）都走请求头，核心的 `?token=` 白名单（`web_server._QUERY_TOKEN_API_PATHS`）也只覆盖 `/api/files/download`；URL 令牌会落进代理/访问日志。loopback 来源不豁免——本机任何进程都能开 127.0.0.1，故不做来源短路。列表/消息接口保持免插件内鉴权，仍由宿主统一的 `/api/*` 鉴权保护。

## 两种导出口径

- **OpenAI 重放（`format=openai`，默认）**：读 `active = 1` 的行；系统提示词优先取 `sessions.system_prompt_hash` 指向的 `system_prompts` 全文（无哈希行回退 `sessions.system_prompt`），按 `content` / `tool_calls` / `tool_call_id` 映射为 Chat Completions `messages`。`session_meta` 与撤回/失败/拒答等仅显示用途的 `display_kind` 行不进入重放；`display_kind: hidden`（模型侧脚手架）与 `steer`（存储即模型收到的原文）保留；只有 reasoning 侧车、无正文无调用的 assistant 行无法用 chat 模式表达，跳过并计入 `meta.skipped_reasoning_only_rows`（不静默丢失口径）。结构化 content 只在属于宿主可移植键集合（text / user image_url / assistant refusal）时原样导出；JSON 单元格畸形、`arguments` 不是 JSON 对象字符串、调用与结果配对不全或歧义时返回 **422** 而不是静默产出不可用的"重放"。它是可重放消息列表，**不声称等同于当年实际发送的完整 HTTP 请求体**（不含 tools[] 钉与逐请求 overrides）；需要完整证据走 archive。
- **原始归档（`format=archive`）**：单事务快照内逐列保留所选会话（单个 SQL 行，不做压缩血缘合并）的 `sessions` 与 `messages` 原始值，含 `active`/`compacted`/`display_kind`/`display_metadata` 与结构化 content 的 SQL 原文（BLOB 编码为 `{"encoding":"base64","data":…}`）。这是证据归档，不是可直接发送的消息数组。

消息浏览接口改用宿主 `read_transcript(view=DISPLAY, include_lineage=True)` 的可见性与压缩血缘规则（rewind 后已撤回的行、`model_only` 行、后续副本工具结果各只显示一份），再套用 `project_compaction_message_for_display` 剥离压缩载体里的模型侧内部字段——被撤回/压缩重写的消息不会以旧副本重新夹带出来。`tool_calls` 里的 `id`、`call_id`、`response_item_id` 保留存储原值；OpenAI 重放只在 `id`/`call_id` 交叉配对且无歧义时导出，绝不猜测哪个字段是配对键。

## 顶层部署发现限制

宿主的 dashboard 后端发现（`web_server_dashboard._discover_dashboard_plugins`）只扫 `<HERMES_HOME>/plugins/<id>/dashboard/manifest.json` 这一层，**不递归** `plugins/custom-plugins/`；桌面半边同理（`desktop_plugin_halves._list_dirs` 只列 `plugins/` 顶层）。因此本仓库位于 `plugins/custom-plugins/agent-trace-viewer/` 时，后端路由不会挂载、桌面半边也不会物化。部署需要：在顶层 `plugins/agent-trace-viewer` 建立指向嵌套目录的链接/副本（Windows 可用无需管理员的目录 junction），并让 `plugins.enabled` 包含顶层名称 `agent-trace-viewer`。本轮**没有安装、启用或重启宿主**；仓库内的嵌套路径只是源码位置，不等于已部署。

## 设计边界

- **严格只读**：数据库以真只读连接打开（`file:` URI + `mode=ro`，不加 `immutable=1` 以兼容 WAL 库），任何写操作都不存在；归档/删除会话请用 Hermes 原生命令。
- `state.db` 不可读时返回 503，不会崩服务。
- 导出内容包含工具调用原文与系统提示词——发布/分享导出文件前注意自查敏感信息。
