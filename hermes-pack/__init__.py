"""hermes-pack: `hermes package <out.zip>` — blacklist-based migration packager.

Heavy work lives in the CLI handler only; module import must stay cheap
(hermes_cli startup imports plugin modules eagerly for CLI discovery).
"""
from . import pack_engine


def _setup(parser):
    parser.add_argument("output", help="输出 zip 文件名（相对当前目录）")
    parser.add_argument("--home", default=None,
                        help="要打包的 HERMES_HOME（默认自动解析当前实例）")
    parser.add_argument("--exclude-file", default=None,
                        help="追加黑名单文件（一行一条规则，语义同内置）")
    parser.add_argument("--no-default-excludes", action="store_true",
                        help="只用你的 --exclude-file，不带内置黑名单")
    parser.add_argument("--include-secrets", action="store_true",
                        help="默认排除的密钥/配置/记忆库（.env、config.yaml、credential*.json、*.db）也打进包；"
                             "会话库 state.db 以 SQLite 一致性快照收录（WAL 不单独进包），仅解除 SECRET 组，目录排除不受影响")
    parser.add_argument("--include-private", action="store_true",
                        help="私有迁移专用：默认排除的会话正文（sessions/）与尘封插件副本"
                             "（_archived-plugins-dont-use/、_backup/、_attic/）也打进包；"
                             "只解除 PRIVATE 组，与 --include-secrets 相互独立")
    parser.add_argument("--dry-run", action="store_true",
                        help="只统计与报告，不写 zip；默认排除面是部分导出（state.db/profiles/媒体等不在包内），报告会把敏感命中逐条列出")
    parser.add_argument("--store", action="store_true",
                        help="不压缩直接存（更快、更大）")
    parser.add_argument("--force", action="store_true",
                        help="gateway 在跑也照打（普通文件可能跨时刻不一致；数据库始终以一致性快照收录）")


def _handler(args):
    return pack_engine.package_main(args)


def register(ctx):
    ctx.register_cli_command(
        "package",
        "Package this Hermes data home into a migration zip (blacklist excludes)",
        _setup,
        _handler,
        description="跨机搬家一键打包：剔除可再生环境与运行时残渣，默认收录一切新增内容。",
    )
