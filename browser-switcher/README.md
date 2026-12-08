# browser-switcher — 会话作用域的浏览器后端切换插头

给 Hermes 的浏览器工具面（`browser_exec` / built-in `browser_*`）加一个**可随时切换的后端选择层**：你自己用 `/browserswitch` 命令切，或者让 Agent 用 `browser_switch` 工具切，只影响当前会话，不用改配置、不用重启。

三档后端（全部收敛到 Chromium CDP，刻意不管 Firefox 系 / 扩展控制 / 云浏览器厂商）：

| 档位 | 是什么 | 前置 |
|---|---|---|
| `default` | 不干预，走 Hermes 打包的 Headless Chromium | 无 |
| `shardx` | 本机 ShardX 指纹浏览器，经其本地 HTTP API 启动 profile 拿 CDP 端点 | ShardX Launcher 在跑 + 三个环境变量（见下） |
| `cdp` | 任意 Chromium CDP 端点（`ws://…/devtools/browser/…` 或 `http://host:port`） | 你自己有一个开着 `--remote-debugging-port` 的 Chromium；**主机必须在白名单内**（见下） |

## 安装与启用

放进 `$HERMES_HOME/plugins/`（或 `custom-plugins/` 这类一级分类子目录，通用插件扫描器支持递归发现），然后在 `config.yaml` 的 `plugins.enabled` 加入：

```yaml
plugins:
  enabled:
    - browser-switcher          # 平铺放置
    # - custom-plugins/browser-switcher   # 套了子目录就写带前缀的 id
```

重启 Hermes（桌面端要整个应用退出重开）。

## 用法

```text
/browserswitch default
/browserswitch shardx [profile名]     # 不给名字则用 SHARDX_BROWSER_NAME
/browserswitch cdp ws://127.0.0.1:9222/devtools/browser/<id>
/browserswitch                        # 不带参数 = 查看当前状态
```

Agent 侧对应 `browser_switch` 工具（`provider` + `arg` + `headless` 参数），描述里写明了三档语义，模型会在你要求"换个浏览器/用我开着的窗口"时自行调用。

切换意图按宿主 profile 和会话记录，挂载走官方 profile 级 live-CDP 接口。插件切换和
`browser_*` 执行串行：选好正确后端后持锁到调用结束，避免派发和执行之间被另一会话换走。
缺接口的旧宿主拒绝切换；不写进程环境变量。

## ShardX 档的配置

全部来自环境（`$HERMES_HOME/.env` 或进程环境），插件不写任何配置文件：

| 变量 | 默认 | 说明 |
|---|---|---|
| `SHARDX_BASE_URL` | `http://127.0.0.1:40325` | ShardX 本地 API 地址 |
| `SHARDX_API_KEY` | （必填） | Bearer JWT，从 ShardX 的设置页复制；日志与报错永不回显值 |
| `SHARDX_BROWSER_NAME` | （选填） | 默认 profile 名，命令行省略时使用 |

`cdp` 档与 `default` 档零配置。没有 ShardX 的用户完全不受影响——只是少一档。

`cdp` 档的主机白名单（防模型被网页文本忽悠着把浏览器会话指到外部端点）：只放行 `localhost` / `127.0.0.0/8` / `::1` / `169.254/16` / `fe80::/10` / RFC1918（`10/8`、`172.16/12`、`192.168/16`）/ ULA `fc00::/7`。公网 IP、任何域名（含局域网单标签主机名、Tailscale `100.64/10`）一律拒绝；HTTP discovery 的最终 websocket URL 与 ShardX 返回的 CDP URL 都会再次检查 scheme/host。status/切换返回只显示 scheme、host、port，不显示 websocket path/GUID。

## 机制要点（为什么不用改核心）

宿主现盘（v0.23.x）给浏览器后端留了一条 **profile 级 live-CDP 接缝**：
`tools/browser_session_cdp.set_live_cdp_override(url)` —— 官方 `/browser connect` 就写这里，
按 profile home 隔离、带 generation 计数，`browser_exec` 与内置 `browser_*` 两条工具面每次
解析都先读它（优先序仅次于显式 `BU_CDP_*` 操作员覆盖）。撕 daemon 的官方姿势是
`tools/browser_session_lifecycle.cleanup_profile_browsers(hermes_home_key())`：本 profile 的
harness daemon `--reload`、agent-browser daemon、CDP supervisor 全在其中，别的 profile 不受影响。
插件的挂载 = reap → publish → reap（宿主 connect 同款三步），**切换全程零进程 env 写入**。

插件在 `tool_execution` 中包住核对、必要的重新挂载和实际执行；装载失败时停止该次调用。
未切换的会话不借用插件为另一会话挂的端点；宿主外部连接只有在值与插件发布值一致时才视为插件所持。

归属与并发边界：

- ShardX 实例只停本插件亲手 start 过的（进程内所有权账本）。已在 UI 或其它使用方手里运行的 profile 拒绝切换并提示先手动关闭，绝不先 stop 再 start；无账本的老状态同样不碰。
- start 成功但拿不到可用 CDP、端点白名单拒绝或挂载失败时，只清理本次新启动且未被认领的实例，不留孤儿，也不动别人的浏览器。
- reap 与 publish 之间若有别的执行者（并发新挂载 / 外部 `/browser connect`）发布了值，本次切换让位中止；失败回滚只恢复本插件自己的发布值，不覆盖别人的新挂载。停旧决定与摘除在同一把锁内完成，避免出锁复查造成的漏停/误停。

## 使用限制

- 宿主的 CDP 槽位仍是每 profile 一个。浏览器工具调用和插件切换在同一进程内排队，耗时调用会延迟切换。
- 运行中的浏览器调用不要同时混用宿主 `/browser connect`、`BU_CDP_*` 环境覆盖或其他扩展的直接换线；这些入口不受插件这把锁控制。`default` 回到宿主默认路径，仍尊重你已有的宿主浏览器配置。
- ShardX 档假设 launcher 2.x（start 响应的 `cdp` 是对象形态；老式字符串形态也兼容）。ShardX 是第三方商业软件，本插件只对接其公开本地 API，不随仓库分发任何东西。

## 测试

```bash
python tests/test_standalone.py
python tests/test_ownership_concurrency.py
```

离线自测（假端点 + 假响应 + 假 profile 接缝），不需要 ShardX、不需要真浏览器、不触网。
`tests/test_standalone.py` 43 项断言覆盖正常切换、重挂、未知/不匹配上下文、外部连接保留、完整执行区间的并发切换及旧宿主拒绝；`tests/test_ownership_concurrency.py` 11 项断言覆盖归属与并发回归（UI 运行中实例拒停、并发发布让位与回滚保护、失败新实例清理、外来实例不掐）。

## 卸载

从 `plugins.enabled` 移除并重启即可；插件没有盘外落点（不写日志文件、不建目录）。
