# smart-terminal-cwd

按表面设置 Hermes 本地工具的默认工作目录，支持 CLI、TUI、桌面和已识别的消息网关。适配基线：Hermes `0.23.6`（`a6d60eda`）。

## 配置

沿用 `plugins.entries.smart-terminal-cwd.settings`。按子目录注册时，先读注册键的设置；两个设置项都缺失时才读裸名条目。插件不自动填示例路径。

```yaml
plugins:
  entries:
    smart-terminal-cwd:
      settings:
        default_dirs:
          cli: "."
          tui: "."
          gateway: "~/hermes-nest"
          desktop: "~/hermes-nest"
        os:
          win32:
            gateway: ""  # Windows 上关闭 gateway 自动目录
```

| 设置 | 行为 |
| --- | --- |
| `default_dirs` | 对应表面的通用默认值。整项或表面键缺失、空串、无效目录均不应用。 |
| `os.<sys.platform>.<表面>` | 按 `win32` / `linux` / `darwin` 覆盖。缺键继承通用值，显式空串或无效路径均不继承。 |

`.`、`auto`、`cwd`、`launch` 指进程启动目录。相对路径以启动目录为基准；普通路径支持原有的 `~` 与环境变量展开，且目录须预先存在。表面取自会话，测试变量只能重选已识别表面的配置。新版代码需要后端重载；默认配置在会话首次分配时读取。

## 动态路径

`default_dirs` 和 `os` 覆盖项的路径值都可以用模板。例如将 `default_dirs.desktop` 设为：

```yaml
desktop: "{$HERMES_WORK_ROOT}/{SURFACE}/{DATE}/{DATETIME}-{SESSION_ID}"
```

| 别名 | 展开结果 |
| --- | --- |
| `{$ENV_NAME}` | 后端进程的环境变量值，可用作完整根路径；替换后的内容不再当成模板解析。 |
| `{SESSION_ID}` | 当前 Hermes 会话的 ID，不是聊天渠道路由或工具任务 ID。 |
| `{DATETIME}` | 会话创建时间，按后端本地时区格式化为 `YYYYMMDD-HHMMSS`。 |
| `{DATE}` | 同一创建时间的日期部分，格式为 `YYYYMMDD`。 |
| `{SURFACE}` | 当前采用的配置入口：`desktop`、`tui`、`cli` 或 `gateway`。 |

插件读取 Hermes 已保存的创建时间；同一 ID 在相同设置、环境和时区下重新分配，仍得到同一条路径。只用时间可能让同一秒打开的会话共享目录；要区分会话，请带上 `{SESSION_ID}`。

符合本地接管条件的会话在首次使用模板时，会自动创建目标目录和缺失的父级，已存在的目录直接复用。自动创建只在配置明确给出的绝对根下发生：模板的字面绝对前缀（如 `D:\work\{SESSION_ID}`）或首个组件是持有绝对路径的环境变量（如 `{$HERMES_WORK_ROOT}/…`）；`~` 与相对模板以启动目录为基准，不构成明确授权，不创建。渲染后的目标必须仍在该根内（环境变量带入 `..` 逃逸即拒绝），且最终路径的每个组件（含环境变量替换出的名字）都过受保护目录检查。变量未设置或为空、别名拼错、时间不可用、目标是文件或无法创建时，本次跳过，由宿主处理；创建后目标被换成文件也不会提交。请只把模板指向获准写入的目录，勿引用含凭据的变量：展开后的路径可能在工具查询或命令输出中可见。插件不在受保护的系统或 Backup/Recovery 目录下新建路径，也不删除任何现有文件。

## 使用

- `/terminal-cwd` 或 `terminal_cwd {}`：分开查看下一条无 `workdir` 的 terminal 候选目录、`execute_code` 内核启动目录、宿主工作区和插件状态。目录可能失效，实际运行仍遵循宿主的回退和审批。
- `/terminal-cwd <路径>` 或 `terminal_cwd {"path":"..."}`：显式替换本会话的工作目录记录，包括已有的 terminal `cd` 记录；仅在可证明归属的 local 会话允许。宿主显式工作区用宿主选择器切换。
- `/terminal-cwd default` 或 `terminal_cwd {"action":"reset"}`：停止维护当前会话，保留宿主当前记录。宿主后续可照常刷新记录；新开会话再应用表面默认值。

终端前台命令真实换目录后，该目录接替初始默认值。不会解析 `cd`、`pushd` 或 Python 源码。单条命令的 `workdir`、后台进程、拒绝以及目录回退不会触发插件同步。`execute_code` 的 `project` 模式读取内核启动目录；已运行的 Python 内核可能因 `os.chdir()` 独立改变 cwd。`strict` 使用宿主的隔离目录。

## 写入边界和限制

- 插件只提交经 Hermes 限定的本会话 cwd 记录，并按上面的配置模板创建目录；不改宿主登记的 workspace、override、容器挂载标记、配置或进程 cwd。显式工作区优先；如果它恰好在磁盘建目录期间变更，提交前检查会让位，已经建出的空目录不会自动删除。
- ACP、委派/派生会话、hosted、plugin fork、远端、拒绝策略、路由 profile 无 scope、或来源未知时让宿主管理。冻结策略的会话仅在其创建请求证明是用户显式挑选（`cwd_explicit` 缺省/为真、或带 `row_cwd`）时保留宿主目录；`cwd_explicit: false` 的启动兜底仍可接管。桌面/TUI 仅在能找到匹配的活会话且 `explicit_cwd` 明确为 False 时接管。
- 首次应用和宿主刷新后的恢复在 `pre_llm_call` 观察器完成；不挂 `pre_tool_call`，避免慢路径探测阻断命令。慢检查超限时保留宿主目录。会话换代用 durable ID 与路由键区分；同 ID 的桌面重建不重置；归档可恢复（不永久退休该 ID），仅删除/修复才退休。插件状态有上限，属进程内状态；超出上限只做 LRU 缓存淘汰——不退休仍有效的会话、不清宿主 cwd 记录，被淘汰会话下一轮照常重新分配，手动切换不受影响。原生持久化和历史仍由 Hermes 管理。
- 新版不发送含绝对路径的伪系统便签。新会话只收到固定的工具查询提示，不改写旧会话已保存的提示或历史。状态工具主动查询时才返回路径。
- 仍依赖 0.23.6 的会话槽、限定键和锁。接口缺失将跳过自动设置或报告操作失败。升级 Hermes 后应重跑宿主契约检查。

## 测试

```bash
python -B -m unittest discover -s tests -v
```

覆盖表面配置、动态路径与重载稳定性、自动创建边界（明确授权根、根内约束、逐组件保护、文件目标与创建期换文件拒提交）、裸名兼容、会话双键和换代、共享条目、拒绝策略、真实结果驱动的目录同步、目录失效、守卫并发与回滚、LRU 淘汰不退休有效会话（`tests/test_ownership_eviction.py`）。测试夹具隔离并恢复模块和环境变量。`STC_PLUGIN_UNDER_TEST` 可指向旧快照验证对照；`STC_TEST_SCRATCH` 可指定测试临时目录。

### 1.5.0

移除 override 就地修改、命令文本猜测和持久化的动态路径便签。使用宿主执行端的目录记录与完成结果；清理旧世代的插件状态。版本和钩子声明与现行实现对齐。
