# hermes-pack — Hermes 数据家目录一键搬家打包

换机、重装、迁移实例时，把 `$HERMES_HOME`（Hermes 的数据目录）打成一个迁移 zip：自动剔除**可再生环境**（源码树、venv、工具链、缓存）、**运行时残渣**（pid/lock/tmp/心跳/日志）、**过期快照**（`.bak` 全家桶）和**敏感面**（`.env`、`config.yaml`、`auth.json`、credential 文件与各插件/记忆 SQLite 库如 `*.db`）。注意默认排除的精确范围：Markdown 记忆文件（`memories/MEMORY.md`、`memories/USER.md`）与 `environments/` **不在**默认排除之内，会随包进 zip（迁移场景往往正需要它们）。敏感面按规则排除，要整库同迁时显式加 `--include-secrets`；**对外分享任何包之前，先跑 `--dry-run` 并人工核对包内容**——预演和打包都会把敏感命中项（记忆/环境路径、含 key/token/secret 字样的路径、随包的数据库）逐条列出来。

设计核心是**黑名单语义**：只杀规则里列出的东西。你以后新装的插件、新建的数据目录**默认自动进包**，不需要维护任何"要带上什么"的清单——这是它和"白名单打包"的根本区别，也是它不会在半年后悄悄丢东西的原因。唯一的新增默认项是敏感面——因为"悄悄把 API Key 打进一个未加密 zip"的代价比"恢复时重新填配置"高得多。

## 安装与启用

放进 `$HERMES_HOME/plugins/`（或一级分类子目录），`plugins.enabled` 加入 `hermes-pack`（子目录放置时写 `custom-plugins/hermes-pack`），重启。

启用后它注册一条 CLI 子命令，**没有工具、没有钩子**——对 Agent 行为零影响，纯运维工具。

## 用法

```bash
hermes package backup.zip              # 打包当前实例到 backup.zip
hermes package out.zip --dry-run       # 预演：列具体收录项+敏感命中告警，不写文件（迁移前/分享前先跑这个）
hermes package out.zip --home /path/to/other-hermes-home   # 打包别的实例
hermes package out.zip --exclude-file my-rules.txt         # 追加自己的黑名单
hermes package out.zip --no-default-excludes --exclude-file mine.txt  # 只用你的规则
hermes package out.zip --store         # 不压缩直接存（更快、更大）
hermes package out.zip --force         # gateway 在跑也照打（WAL 一致性风险自负）
hermes package out.zip --include-secrets   # 连 .env/config.yaml/credential/*.db 一起打（整库搬家用）
```

## 行为细节

- **热库保护**：检测到 gateway 在跑时默认中止（exit 3）并提示先停进程——SQLite 热拷会撕裂。`--dry-run` 只读不拦，`--force` 明示自担风险。
- **拒绝覆盖**：目标 zip 已存在时直接拒绝，不悄悄覆盖。
- **不吃掉自己**：输出文件在 home 内也会自动跳过。
- **链接与 junction 跳过**：不跟随符号链接/目录联接打包（防环、防越界）。
- **包内清单**：zip 根部有 `_hermes-pack-manifest.json`，记录来源 home、主机名、**实际写入的条目清单**（`entries`，不含蒸发/读失败项）、文件数、原始字节、缺项计数与样本（`missing_count`/`missing_sample`）、打包时 gateway 是否在跑——新机恢复时先看它。扫描期 stat 失败或写入期蒸发的缺项会让退出码变为 4（包仍完整可解，但内容有洞）。
- **敏感面默认不进包**：`.env`、`.env.*`、`config.yaml`、根级 `auth.json`/`auth.lock`、共享 OAuth 凭据、OAuth/JWT 凭据、`mcp-tokens/`/`vault/`/`pairing/` 等 token/session 凭据目录、Webapp/browser 凭据、credential/advanced-providers 凭据、凭据后缀的 `*.token`/`*.session`/`*.cookie` 文件、`*.db` 及其 `-wal`/`-shm` 旁文件、`*.sqlite*` 默认被排除，启动时会把这条规则打印出来；普通模型缓存和历史文件不会因名称含 `token`/`session` 就被整类误杀。**但 Markdown 记忆（`memories/MEMORY.md`、`memories/USER.md`）与 `environments/` 不在排除表内**——默认会进包；预演与打包都会把这些敏感命中项连同含 key/token/secret 字样的收录路径逐条告警列出，分享前请人工核对。要整库同迁：`--include-secrets`；只想救回数据库而仍排除密钥：在 `--exclude-file` 里写 `!*.db` / `!*.db-wal`（否定规则后匹配优先）。
- **拒绝覆盖是原子的**：写盘前用独占创建占位，同目标二跑必被拒，不会在长时间扫描后被静默覆盖。
- **`*.db-wal` / `*.db-shm` 跟着主库一起排除**：它们必须与主库同迁才有意义，只带旁车文件等于丢写入——所以要么 `--include-secrets` 整组带上，要么用 `!` 规则把 `*.db` 与 `*.db-wal` 一起救回。

## 黑名单规则语法

内置默认 + 你的 `--exclude-file` 追加，gitignore 风格的子集，后匹配优先：

| 写法 | 语义 |
|---|---|
| `/name/` | 锚定 home 根的目录（连子内容整棵剪枝） |
| `/a/b*.json` | 锚定根的相对路径 glob |
| `*.lock` | 任意深度的文件名 glob |
| `!<pattern>` | 否定规则，放行前面误杀的 |

内置黑名单按四类组织：①可再生大件（`hermes-agent/` 源码树、`installs/`、`tools/`、`cache/`、venv、gateway 服务目录——通常是体积大头）②运行时状态目录（logs、telemetry、locks、各类缓存 json、会话暂存）③死物快照（`state-snapshots/`、`backups/`、`*.bak*`、`*.orig`、`*.tmp`）④敏感面（`SECRET_EXCLUDES`：`.env`/`.env.*`/根级 `config.yaml`/`auth.json`/`auth.lock`/共享 OAuth/OAuth-JWT/credential 文件与 token/session 凭据目录/`webapp`/`browser-profile`/`.advanced-custom-providers.json`/`*.db`/`*.db-wal`/`*.db-shm`/`*.sqlite*`；`--include-secrets` 只摘掉这一组）。普通模型缓存和历史文件不按名称含 `token`/`session` 整类排除。清单以 `pack_engine.py` 的 `DEFAULT_EXCLUDES` 为准，一眼能审。

## 新机恢复

解压到新的 `$HERMES_HOME`，装 Hermes 本体（pip/uv 都行），启动。可再生部分会自动重建；插件、技能、会话库、`SOUL.md`、`memories/` 记忆 Markdown、`environments/` 等随包到位。**`config.yaml`、`.env`、`auth.json`、共享 OAuth/OAuth-JWT 凭据、token/session 凭据目录与 `*.db` 记忆库默认不在包里**：恢复后要自己补配置与密钥，SQLite 记忆库在新机重建或单独迁；要连数据库一起搬，用 `--include-secrets` 重打一次（或用 `!` 规则只救数据库）。

## 已知局限

- 黑名单是按 Hermes 典型数据布局盘点的（2026-10 实测盘点产物），如果你的 home 里有别的实例级大件（比如自己塞的数据集），用 `--exclude-file` 追加，或先用 `--dry-run` 的清单确认体积构成。
- 打包不做跨机密钥轮换：敏感面（`.env` 里的 Key、`config.yaml`、`auth.json`、共享 OAuth/OAuth-JWT、token/session 凭据、`*.db` 记忆库）默认不进包；显式 `--include-secrets` 时它们原样进 zip，而 zip 本身不加密，**保管好它**。Markdown 记忆与 `environments/` 默认就在包里，分享前按 dry-run 的敏感命中告警人工核对。
