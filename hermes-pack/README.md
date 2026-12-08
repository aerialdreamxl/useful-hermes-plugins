# hermes-pack — Hermes 数据家目录一键搬家打包（部分导出，非整机备份）

换机、重装、迁移实例时，把 `$HERMES_HOME`（Hermes 的数据目录）打成一个迁移 zip：自动剔除**可再生环境**（源码树、venv、工具链、缓存）、**运行时残渣**（pid/lock/tmp/心跳/日志）、**过期快照**（`.bak` 全家桶）、**敏感面**（`.env`、`config.yaml`、`auth.json`、credential 文件与各插件/记忆 SQLite 库如 `*.db`）和**私有面**（`sessions/` 会话正文、尘封插件副本 `_archived-plugins-dont-use/`、`_backup/`、`_attic/`）。

**先把话说白：默认产物是「按黑名单的部分导出」，不是整机备份。** 默认包里**没有**：会话库 `state.db`（连同全部会话记录）、`sessions/` 会话正文（转录与 request_dump）、尘封插件副本、`profiles/` 下的其它 profile、媒体与文档缓存（`cache/documents/native-inputs` 里的会话附件等）、`logs/`、`backups/`、`.env`/`config.yaml`/`auth.json` 等全部敏感面。恢复端拿到的是一个「缺了这些洞」的 home——**不要**把它当成完整备份直接覆盖正在使用的 HERMES_HOME。要带会话库/记忆库，显式加 `--include-secrets`（只解除 SECRET 组）；要带会话正文与尘封副本，显式加 `--include-private`（只解除 PRIVATE 组）——**两个开关相互独立**，且都不恢复 `profiles/`、`cache/` 这类目录排除，需要时自配 `--exclude-file` 放行。Markdown 记忆文件（`memories/MEMORY.md`、`memories/USER.md`）与 `environments/` 不在默认排除之内，会随包进 zip（迁移场景往往正需要它们）。**对外分享任何包之前，先跑 `--dry-run` 并人工核对包内容**——预演和打包都会把敏感命中项（记忆/环境/会话路径、含 key/token/secret 字样的路径、SQLite 库）逐条列出来。

**写盘是「先 part 后发布」的原子流程**：zip 先写到唯一命名的 `out.zip.hpack-partial-<hex>`，写完并校验通过（中央目录可读、逐条 CRC、包根清单可解析）后才以硬链接原子落名到最终文件——中途断电/中断/异常时，最终名从未被占用，半成品以可见的 part 文件明示留存；落名遇到同名目标由内核裁定失败，绝不覆盖。

设计核心是**黑名单语义**：只杀规则里列出的东西。你以后新装的插件、新建的数据目录**默认自动进包**，不需要维护任何"要带上什么"的清单——这是它和"白名单打包"的根本区别，也是它不会在半年后悄悄丢东西的原因。唯一的新增默认项是敏感面与私有面——因为"悄悄把 API Key 或聊天原文打进一个未加密 zip"的代价比"恢复时重新填配置"高得多。

## 安装与启用

放进 `$HERMES_HOME/plugins/`（或一级分类子目录），`plugins.enabled` 加入 `hermes-pack`（子目录放置时写 `custom-plugins/hermes-pack`），重启。

启用后它注册一条 CLI 子命令，**没有工具、没有钩子**——对 Agent 行为零影响，纯运维工具。

## 用法

```bash
hermes package backup.zip              # 打包当前实例到 backup.zip（部分导出：默认无 state.db/profiles/媒体/敏感面/会话正文）
hermes package out.zip --dry-run       # 预演：列具体收录项+敏感命中告警+缺项退出码，不写文件（迁移前/分享前先跑这个）
hermes package out.zip --home /path/to/other-hermes-home   # 打包别的实例
hermes package out.zip --exclude-file my-rules.txt         # 追加自己的黑名单
hermes package out.zip --no-default-excludes --exclude-file mine.txt  # 只用你的规则
hermes package out.zip --store         # 不压缩直接存（更快、更大）
hermes package out.zip --force         # gateway 在跑也照打（普通文件可能跨时刻不一致；数据库始终以一致性快照收录）
hermes package out.zip --include-secrets   # 连 .env/config.yaml/credential 一起打，SQLite 库以一致性快照收录（整库搬家用）
hermes package out.zip --include-private   # 私有迁移：连 sessions/ 会话正文与尘封插件副本一起打（与 --include-secrets 独立）
```

## 行为细节

- **部分导出声明**：每次运行开头固定打印一行——此 ZIP 是按规则的部分导出，默认不含 state.db、profiles/、缓存媒体（含会话附件）、sessions/ 会话正文与尘封插件副本等，`--include-secrets` / `--include-private` 各自只解除本组，不恢复其它目录排除。结束时提示恢复前先核对包内清单、补齐缺口，不要直接覆盖正在使用的 HERMES_HOME。
- **未完成 ZIP 可见性（先 part 后发布）**：写入先落在与目标同目录的唯一命名 part 文件（`<目标名>.hpack-partial-<hex>`）上，中途断电/中断/异常时最终名从未被占用，半成品以可见 part 明示留存（打印路径，核对后可删）。写完先**校验**（中央目录可读、逐条 CRC、包根清单可解析），校验失败退出码 4、坏包保留 part 不发布；校验通过后才以**硬链接原子落名**——同目标已存在时由内核裁定失败（退出码 2），已校验的 part 保留供改名使用，绝不覆盖别人的文件（不支持硬链接的文件系统退回带存在性检查的改名兜底）。
- **SQLite 一致性快照（不热拷、不带旁车）**：凡最终进包的 SQLite 库（`*.db`/`*.sqlite*` 后缀或文件头是 `SQLite format 3\0` 的数据文件，含自定义后缀库），一律经 `sqlite3` 在线备份 API 打成**独立一致性快照**再写入 ZIP——已提交的 WAL 内容都在快照里；`-wal`/`-shm`/`-journal` 旁车**绝不作为另一个条目进包**（新鲜快照配陈旧旁车=撕裂还原的经典配方），旁车数量会明确报出而不是静默消失。快照失败（库损坏、持续占用等）**不静默忽略、不降级热拷**：该库以缺项计入 `missing_count` 并逐条打印「SQLite 快照失败」，退出码 4。
- **热库保护**：检测到 gateway 在跑时默认中止（exit 3）——普通文件与不同库之间可能抓到跨时刻的组合。`--dry-run` 只读不拦，`--force` 明示「不保证跨库/普通文件一致性」（数据库单库仍是原子的）。
- **拒绝覆盖**：目标 zip 已存在时直接拒绝，不悄悄覆盖（开写前早拒 + 发布时内核裁定双保险）。
- **不吃掉自己**：输出文件在 home 内也会自动跳过。
- **链接与 junction 跳过**：不跟随符号链接/目录联接打包（防环、防越界）。
- **包内清单**：zip 根部有 `_hermes-pack-manifest.json`，记录来源 home、主机名、**实际写入的条目清单**（`entries`，不含蒸发/读失败项）、文件数、原始字节、缺项计数与样本（`missing_count`/`missing_sample`）、打包时 gateway 是否在跑、`include_secrets`/`include_private` 打包模式——新机恢复时先看它。扫描期 stat 失败或写入期蒸发的缺项会让退出码变为 4（包仍完整可解，但内容有洞）。
- **敏感面默认不进包**：`.env`、`.env.*`、`config.yaml`、根级 `auth.json`/`auth.lock`、共享 OAuth 凭据、OAuth/JWT 凭据、`mcp-tokens/`/`vault/`/`pairing/` 等 token/session 凭据目录、Webapp/browser 凭据、credential/advanced-providers 凭据、凭据后缀的 `*.token`/`*.session`/`*.cookie` 文件、`*.db` 及其 `-wal`/`-shm` 旁文件、`*.sqlite*` 默认被排除，启动时会把这条规则打印出来；普通模型缓存和历史文件不会因名称含 `token`/`session` 就被整类误杀。**但 Markdown 记忆（`memories/MEMORY.md`、`memories/USER.md`）与 `environments/` 不在排除表内**——默认会进包；预演与打包都会把这些敏感命中项连同含 key/token/secret 字样的收录路径逐条告警列出，分享前请人工核对。要整库同迁：`--include-secrets`；只想救回数据库而仍排除密钥：在 `--exclude-file` 里写 `!*.db` / `!*.db-wal`（否定规则后匹配优先）。
- **私有面默认不进包（2026-12-08 审计）**：`sessions/`（会话正文转录、`sessions.json`、request_dump）与尘封插件副本目录（任意深度的 `_archived-plugins-dont-use/`、`_backup/`、`_attic/`）单独成组 `PRIVATE_EXCLUDES`，默认排除、启动时打印；私有迁移确需带上时加 `--include-private`——它**只**摘这一组，与 `--include-secrets` 相互独立（两个都加才会都放行）。放行后会话正文会出现在敏感命中告警里（`sessions/` 已列入告警面），分享前务必人工核对。
- **拒绝覆盖是原子的**：发布以硬链接落名，同目标二跑必被内核裁定拒绝，不会在长时间扫描后被静默覆盖；已校验的 part 文件保留，可自行改名使用。
- **`*.db-wal` / `*.db-shm` 跟着主库一起排除**：它们必须与主库同迁才有意义，只带旁车文件等于丢写入——所以要么 `--include-secrets` 整组带上，要么用 `!` 规则把 `*.db` 与 `*.db-wal` 一起救回。

## 黑名单规则语法

内置默认 + 你的 `--exclude-file` 追加，gitignore 风格的子集，后匹配优先：

| 写法 | 语义 |
|---|---|
| `/name/` | 锚定 home 根的目录（连子内容整棵剪枝） |
| `/a/b*.json` | 锚定根的相对路径 glob |
| `*.lock` | 任意深度的文件名 glob |
| `!<pattern>` | 否定规则，放行前面误杀的 |

内置黑名单按五类组织：①可再生大件（`hermes-agent/` 源码树、`installs/`、`tools/`、`cache/`、venv、gateway 服务目录——通常是体积大头）②运行时状态目录（logs、telemetry、locks、各类缓存 json、会话暂存）③死物快照（`state-snapshots/`、`backups/`、`*.bak*`、`*.orig`、`*.tmp`）④敏感面（`SECRET_EXCLUDES`：`.env`/`.env.*`/根级 `config.yaml`/`auth.json`/`auth.lock`/共享 OAuth/OAuth-JWT/credential 文件与 token/session 凭据目录/`webapp`/`browser-profile`/`.advanced-custom-providers.json`/`*.db`/`*.db-wal`/`*.db-shm`/`*.sqlite*`；`--include-secrets` 只摘掉这一组）⑤私有面（`PRIVATE_EXCLUDES`：`/sessions/` 会话正文、`_archived-plugins-dont-use/`、`_backup/`、`_attic/` 尘封插件副本；`--include-private` 只摘掉这一组）。普通模型缓存和历史文件不按名称含 `token`/`session` 整类排除。清单以 `pack_engine.py` 的 `DEFAULT_EXCLUDES` 为准，一眼能审。

## 新机恢复（先想清楚包里没有什么）

第一步是**读包根的 `_hermes-pack-manifest.json`**：`entries` 是实际写入清单，`missing_count`/`missing_sample` 是扫描/写入期的缺项，`include_secrets`/`include_private` 记录打包模式。默认包里**没有会话库 `state.db`、`sessions/` 会话正文、尘封插件副本、其它 profile、媒体缓存、配置与凭据**——这些缺口要么接受（新机重建/重配），要么用 `--include-secrets` / `--include-private`（或 `!` 规则）重打。**不要**把部分包直接解压覆盖到正在使用中的 HERMES_HOME 上（黑名单外的东西会被静默换旧）。确认无误后：解压到新的 `$HERMES_HOME`，装 Hermes 本体（pip/uv 都行），启动。可再生部分会自动重建；插件、技能、`SOUL.md`、`memories/` 记忆 Markdown、`environments/` 等随包到位；若打包时带了数据库，它们已是一致性快照，开箱即用、无需配对任何 `-wal` 文件。

> 需要宿主级完整一致备份（含 state.db 快照、可回滚）时，用宿主的 `hermes backup`；`hermes package` 的定位是**跨机搬家的部分导出**，两者不互相替代。

## 已知局限

- 黑名单是按 Hermes 典型数据布局盘点的（2026-10 实测盘点产物），如果你的 home 里有别的实例级大件（比如自己塞的数据集），用 `--exclude-file` 追加，或先用 `--dry-run` 的清单确认体积构成。**默认排除清单是文档化的起点，不是完备保证——包内包外以 dry-run 清单为准。**
- 打包不做跨机密钥轮换：敏感面（`.env` 里的 Key、`config.yaml`、`auth.json`、共享 OAuth/OAuth-JWT、token/session 凭据、`*.db` 记忆库）默认不进包；显式 `--include-secrets` 时它们原样进 zip，而 zip 本身不加密，**保管好它**。私有面（`sessions/` 会话正文、尘封插件副本）同样默认不进包，`--include-private` 放行后按敏感告警人工核对。Markdown 记忆与 `environments/` 默认就在包里，分享前按 dry-run 的敏感命中告警人工核对。
- 一致性快照逐库串行、单库锁等待上限 10 秒：超大库或持续高写入时可能快照超时按缺项处理（退出码 4），停写重打即可。
