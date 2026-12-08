"""pack_engine: hermes package 的黑名单打包引擎（纯 stdlib，路径匹配自带）。

规则语法（内置默认 + 用户 --exclude-file 追加，gitignore 风格子集）：
  /name/            锚定 home 根的目录（连子内容整棵剪枝）
  /a/b*.json        锚定根的相对路径 glob
  *.lock            任意深度的文件名 glob
  !<pattern>        否定规则（后匹配优先，可放行前面误杀的）
新增的插件/数据目录默认自动进包 —— 黑名单只杀列出的东西。
两个独立的显式放行开关：--include-secrets 只摘 SECRET_EXCLUDES，
--include-private 只摘 PRIVATE_EXCLUDES（会话正文/尘封插件副本）。
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import socket
import sqlite3
import stat
import sys
import tempfile
import time
import uuid
import zipfile
from contextlib import closing
from datetime import datetime
from pathlib import Path

# ── 密钥/配置/记忆库（F4：默认必须排除，敏感三件套绝不能静默进包）──
# 单独成表：--include-secrets 时整组不下发，其余内置规则照旧生效。
# SQLite 旁车也一并排除——主库都不走了，留下 -wal/-shm 是孤儿碎片。
SECRET_EXCLUDES = [
    "/.env", "/.env.*",                     # 根级环境变量（含 .env.local/.env.production 变体）
    "/config.yaml",                         # 主配置（含各类 key 与绝对路径）
    "/auth.json", "/auth.lock",             # 根级 Hermes 凭据池及其锁
    "/.copilot_jwt.json", "/.anthropic_oauth.json",  # OAuth/JWT 凭据
    "/shared/nous_auth.json", "/shared/nous_auth.lock",  # 共享 OAuth 凭据
    "/webapp/", "/browser-profile/", "/cache/gateway-ui/.bus_token",  # Webapp/browser/bus 凭据
    "/mcp-tokens/", "/vault/", "/pairing/",  # token/vault/配对凭据目录
    "/platforms/pairing/", "/whatsapp/session/", "/platforms/whatsapp/session/",
    "/matrix/store/", "/platforms/matrix/store/",
    "/weixin/accounts/",                    # 微信 bot 凭据库（*.bot.json 含真 token，2026-12-05 现盘校准）
    "*.bot.json", "*.bot.sync.json", "*.bot.context-tokens.json",  # 平台 bot 凭据/同步态（任意深度兜底）
    "credential*.json", "credential*.txt",  # 凭据文件
    "*.credentials.json", "*.token", "*.tokens", "*.cookie", "*.cookies",
    "*.session", "*.sessions", "*.session.json", "*.sessions.json",
    "google_token.json", "google_client_secret.json", "google_oauth_pending.json",
    ".advanced-custom-providers.json",      # 自定义 provider（明文 API key）
    "*.db", "*.db-wal", "*.db-shm",          # SQLite 主库与旁车（记忆库/看板/状态）
    "*.sqlite*",                            # 同一族的其它.sqlite/.sqlite3/-wal/-shm
]

# ── 私有迁移面（F5 2026-12-08 审计：会话正文与尘封插件副本默认排除）──
# 单独成表：--include-private 时整组不下发，与 --include-secrets 互不牵扯。
# 会话正文（sessions/ 转录与 request_dump）是聊天原文，尘封副本是明确
# 标了"别用"的旧插件——两者都不是"密钥"，但默认同样不该悄悄进分享包。
PRIVATE_EXCLUDES = [
    "/sessions/",                           # 会话正文（transcript/request_dump/sessions.json）
    "_archived-plugins-dont-use/",          # 尘封插件副本（任意深度同名目录）
    "_backup/",                             # 同上：手工备份副本目录
    "_attic/",                              # 同上：阁楼旧件
]

# ── 内置黑名单（2026-10-31 实测盘点 hermes-home-sync-audit 的产物）──
# 设计原则：①可再生（源码树/环境/工具/缓存）②运行时残渣（pid/lock/tmp/心跳）
# ③过期快照与 .bak 全家桶；④密钥/配置/记忆库（见上表 SECRET_EXCLUDES）。
DEFAULT_EXCLUDES = [
    # 可再生大件（新机自动重建，~12GB 大头）
    "/hermes-agent/", "/installs/", "/tools/", "/cache/", "/lsp/", "/bin/",
    "/mnemosyne-venv/", "/gateway-service/",
    # 运行时状态目录（新进程自己长出来，搬走反而有害）
    "/logs/", "/telemetry/", "/source-checks/", "/plugin-update-checks/",
    "/session-hold/", "/terminal-sessions/", "/tui-pending-inputs/",
    "/pending_messages/", "/audio_cache/", "/image_cache/",
    "/composer-pastes/", "/state/", "/locks/", "/gateway/", "/kanban/",
    "/sandboxes/", "/desktop/", "/runtime/", "/profiles/",
    # 死物与过期快照
    "/state-snapshots/", "/backups/", "/.curator_backups/",
    # 运行时根级文件（锚定，避免误杀插件同名文件）
    "/gateway.pid", "/gateway.sock", "/gateway.lock", "/gateway-starts.log",
    "/gateway_state.json", "/processes.json",
    # 2026-12-05 现盘校准：宿主新增运行时/账本文件（pid/绝对私径/聊天目录/日志盐，新机自长）
    "/spawn-ledger.json", "/spawn-ledger.json.*", "/spawn-trees/",
    "/gateway-connections.json", "/channel_directory.json",
    "/log_hash_salt", "/install_id", "/bot_relay/", "/desktop-plugins/",
    "/.restart_pending.json", "/.restart_last_processed.json",
    "/.update_check", "/.update_exit_code", "/.skip_upstream_prompt",
    "/.skills_prompt_snapshot.json", "/.hermes_history",
    "/.feishu_seen_message_ids*.tmp", "/feishu_seen_message_ids.json",
    "/models_dev_cache.json", "/models_dev_cache.etag",
    "/ollama_cloud_models_cache.json", "/provider_models_cache.json",
    "/web-ui-build-stamp.json", "/tui-theme-boot.json", "/.npm_lock_hash_*",
    "/.scope-recall-install-receipt.json", "/.backup.lock",
    # 任意深度：锁/临时/备份残渣
    "*.lock", "*.tmp", "*.bak", "*.bak-*", "*.orig", "*.part",
    "/SOUL.md.old.*", "/SOUL.md.original",
    "/sessions/request_dump_*.json",
] + SECRET_EXCLUDES + PRIVATE_EXCLUDES


class Blacklist:
    def __init__(self, rules):
        self.rules = []  # (kind, pattern, negate)
        for raw in rules:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            negate = line.startswith("!")
            if negate:
                line = line[1:]
            anchored = line.startswith("/")
            line = line.lstrip("/")
            if line.endswith("/"):
                kind, pat = ("dir", line.rstrip("/"))
                if anchored:
                    kind = "dir-anchored"
            elif "/" in line or anchored:
                # 带前导 / 即锚定根的精确路径规则（哪怕没有内部斜杠），
                # 不能降级成任意深度的文件名匹配
                kind, pat = ("anchored", line)
            else:
                kind, pat = ("base", line)
            self.rules.append((kind, pat, negate))

    def excluded(self, rel: str, is_dir: bool) -> bool:
        """last-match-wins（gitignore 语义），返回是否排除。"""
        verdict = False
        for kind, pat, neg in self.rules:
            hit = False
            if kind == "dir":
                parts = rel.split("/")
                hit = parts[-1] == pat or pat in parts[:-1] or (is_dir and pat in parts)
            elif kind == "dir-anchored":
                hit = rel == pat or rel.startswith(pat + "/")
            elif kind == "anchored":
                hit = fnmatch.fnmatchcase(rel, pat)
            else:  # base：任意深度的文件名匹配
                base = rel.rsplit("/", 1)[-1]
                hit = fnmatch.fnmatchcase(base, pat)
            if hit:
                verdict = not neg
        return verdict


def resolve_home(explicit: str | None) -> Path:
    if explicit:
        p = Path(explicit).expanduser().resolve()
        if not p.is_dir():
            raise SystemExit(f"[hermes-pack] 目录不存在: {p}")
        return p
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home()).resolve()
    except Exception as exc:
        env = os.environ.get("HERMES_HOME", "").strip()
        if env:
            return Path(env).resolve()
        raise SystemExit(f"[hermes-pack] 无法解析 HERMES_HOME（{exc}），请用 --home 指定")


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    h = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return False
    try:
        code = ctypes.c_ulong()
        if ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code)):
            return code.value == STILL_ACTIVE
        return True  # 查不到退出码就当作活着
    finally:
        ctypes.windll.kernel32.CloseHandle(h)


def gateway_running(home: Path) -> tuple[bool, str]:
    pidfile = home / "gateway.pid"
    if not pidfile.exists():
        return False, ""
    try:
        m = re.search(r"\d+", pidfile.read_text(encoding="utf-8", errors="replace"))
        pid = int(m.group()) if m else -1
    except OSError:
        return False, ""
    if _pid_alive(pid):
        return True, f"gateway (pid {pid})"
    return False, f"陈旧 pid 文件（pid {pid} 已退出）"


def _rel(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def _is_link_or_junction(path: Path) -> bool:
    return os.path.islink(path) or getattr(os.path, "isjunction", lambda _: False)(path)


# ── 敏感命中告警（2026-11-29 审计）──
# 黑名单语义的另一面：没点名的都进包。memories/MEMORY.md、memories/USER.md
# 这类 Markdown 记忆和 environments/ 不在默认排除内（只有 *.db 记忆库被杀）。
# sessions/ 虽已默认排除（F5），但 --include-private 放行后会重新出现——
# 会话正文是最私密的收录项，必须留在告警面上。
# 预演/打包时把这些具体列出来给人过目——告警不改行为，只让人看见。
SENSITIVE_DIRS = ("memories/", "environments/", "weixin/accounts/", "sessions/")
# 单词边界匹配，避免 keyboard/monkey 这类假阳性；这是告警清单，不是排除规则。
SENSITIVE_WORD_RE = re.compile(
    r"(^|[^a-z0-9])(key|keys|token|tokens|secret|secrets|password|passwd|credential|credentials|apikey|api_key)([^a-z0-9]|$)")
DB_SUFFIXES = (".db", ".sqlite", ".sqlite3")
SQLITE_HEADER = b"SQLite format 3\x00"
SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


def sensitive_rels(rels):
    """把收录清单切成三组：(记忆/可再生环境命中, 密钥字样命中, 数据库命中)。"""
    mem_env, keyword, dbs = [], [], []
    for rel in rels:
        low = rel.lower()
        if low.startswith(SENSITIVE_DIRS):
            mem_env.append(rel)
        if SENSITIVE_WORD_RE.search(low):
            keyword.append(rel)
        if low.endswith(DB_SUFFIXES):
            dbs.append(rel)
    return mem_env, keyword, dbs


def report_sensitive(rels, will_pack: bool, sqlite_rels=()):
    """打印具体敏感收录项（预演/打包共用），零命中时一个字不多说。"""
    mem_env, keyword, dbs = sensitive_rels(rels)
    dbs = sorted(set(dbs) | set(sqlite_rels))
    if not (mem_env or keyword or dbs):
        return
    tag = "即将进包" if will_pack else "将被收录"
    if mem_env or keyword:
        print(f"[hermes-pack] 敏感命中告警（默认黑名单不排除，{tag}，分享前请人工核对包内容）：")
    for label, hits in (("记忆/可再生环境", mem_env), ("密钥字样路径", keyword)):
        if not hits:
            continue
        print(f"    [{label}] {len(hits)} 项:")
        for r in sorted(hits)[:30]:
            print(f"      - {r}")
        if len(hits) > 30:
            print(f"      ...+{len(hits) - 30}")
    if dbs:
        print(f"[hermes-pack] 计划收录 {len(dbs)} 个 SQLite 一致性快照（示例 {dbs[0]}；不另存 WAL/SHM/journal）。")


def _is_sqlite(path: Path) -> bool:
    if path.name.lower().endswith(DB_SUFFIXES):
        return True
    with path.open("rb") as source:
        return source.read(len(SQLITE_HEADER)) == SQLITE_HEADER


def _sqlite_sidecar(path: Path) -> bool:
    for suffix in SIDECAR_SUFFIXES:
        if path.name.lower().endswith(suffix):
            db = path.with_name(path.name[:-len(suffix)])
            if db.name.lower().endswith(DB_SUFFIXES):
                return True  # 常见后缀的孤儿旁车也绝不进包
            try:
                return not _is_link_or_junction(db) and stat.S_ISREG(db.lstat().st_mode) and _is_sqlite(db)
            except FileNotFoundError:
                return False
    return False


def _snapshot_db(src: Path, dst: Path) -> None:
    """SQLite 在线备份：只读源库（含已提交的 WAL），输出独立主库，禁止原样热拷。"""
    with src.open("rb") as fh:
        if fh.read(len(SQLITE_HEADER)) != SQLITE_HEADER:
            raise sqlite3.DatabaseError("not a SQLite database (missing header)")
    deadline = time.monotonic() + 10

    def progress(status, _remaining, _total):
        if status & 0xff in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) and time.monotonic() >= deadline:
            raise sqlite3.OperationalError("SQLite source stayed locked")

    with closing(sqlite3.connect(src.as_uri() + "?mode=ro", uri=True, timeout=0)) as source, \
            closing(sqlite3.connect(dst)) as target:
        source.backup(target, progress=progress, sleep=0.05)
        if target.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
            raise sqlite3.DatabaseError("could not make a standalone snapshot")
        result = target.execute("PRAGMA quick_check").fetchone()
        if result != ("ok",):
            raise sqlite3.DatabaseError(f"snapshot quick_check failed: {result}")


def _write_entry(zf, path, rel):
    """读到半途失败时，丢掉 ZipFile.write 已经封口的残缺条目。"""
    offset = zf.start_dir
    count = len(zf.filelist)
    try:
        zf.write(path, rel)
    except OSError:
        if len(zf.filelist) > count:
            del zf.filelist[count:]
            zf.NameToInfo.pop(rel, None)
        zf.fp.seek(offset)
        zf.fp.truncate()
        zf.start_dir = offset
        raise


PARTIAL_INFIX = ".hpack-partial-"


def _verify_zip(path: Path) -> tuple[bool, str]:
    """发布前校验（2026-12-08 审计）：中央目录可读、逐条 CRC 通过、包根清单可解析。"""
    try:
        with zipfile.ZipFile(path) as zf:
            bad = zf.testzip()
            if bad is not None:
                return False, f"条目 CRC 校验失败: {bad}"
            try:
                json.loads(zf.read("_hermes-pack-manifest.json"))
            except KeyError:
                return False, "包内缺少 _hermes-pack-manifest.json"
            except (ValueError, zipfile.BadZipFile) as exc:
                return False, f"清单不可解析: {exc}"
    except (zipfile.BadZipFile, OSError) as exc:
        return False, f"ZIP 不可读: {exc}"
    return True, ""


def collect(home: Path, bl: Blacklist, out_path: Path):
    """遍历 home，黑名单剪枝。返回收录文件、跳过路径、字节、缺项、SQLite 主库和旁车数。"""
    files, skipped, unreadable = [], [], []
    databases = set()
    sidecars = 0
    total = 0
    out_resolved = out_path.resolve() if out_path else None
    def scan_error(exc):
        unreadable.append(_rel(Path(exc.filename), home))

    for dirpath, dirnames, filenames in os.walk(home, topdown=True, followlinks=False, onerror=scan_error):
        d = Path(dirpath)
        keep_dirs = []
        for name in dirnames:
            sub = d / name
            if _is_link_or_junction(sub):
                skipped.append(_rel(sub, home) + "/ (链接,跳过)")
                continue
            rel = _rel(sub, home)
            if bl.excluded(rel, True):
                skipped.append(rel + "/")
                continue
            keep_dirs.append(name)
        dirnames[:] = keep_dirs
        for name in filenames:
            f = d / name
            rel = _rel(f, home)
            if bl.excluded(rel, False):
                continue
            if _is_link_or_junction(f):
                skipped.append(rel + " (链接,跳过)")
                continue
            if out_resolved is not None:
                try:
                    if f.resolve() == out_resolved:
                        continue  # 不吃掉自己
                except OSError:
                    pass
            if PARTIAL_INFIX in name:
                continue  # 并发/残留的本工具未完成包也不吃
            try:
                st = os.lstat(f)
                if stat.S_ISLNK(st.st_mode) or _is_link_or_junction(f):
                    skipped.append(rel + " (链接,跳过)")
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                if _sqlite_sidecar(f):  # 旁车绝不单独进包: 主库以一致性快照收录, WAL 已在快照内
                    sidecars += 1
                    skipped.append(rel + " (SQLite 旁车, 快照内已含)")
                    continue
                if _is_sqlite(f):
                    databases.add(rel)
                total += st.st_size
                files.append(f)
            except OSError:
                # 扫描期就读不到：这是缺项，不能只进 skipped 计数——要影响退出码
                unreadable.append(rel)
                skipped.append(rel + " (stat 失败)")
    return files, skipped, total, unreadable, databases, sidecars


def package_main(args) -> int:
    # 裸 cmd/cp936 控制台（无 PYTHONUTF8）遇到对勾/中文会抛 UnicodeEncodeError，
    # 包写完却以异常收场。先兜住编码，再谈别的事。
    for stream in (sys.stdout, sys.stderr):
        try:
            reconfigure = getattr(stream, "reconfigure", None)
            if reconfigure is not None:  # 被重定向到非 TextIOWrapper 时静默跳过
                reconfigure(errors="backslashreplace")
        except Exception:
            pass
    home = resolve_home(args.home)
    include_private = getattr(args, "include_private", False)
    rules = []
    if not args.no_default_excludes:
        # 显式放行是分组摘除：SECRET 与 PRIVATE 各自独立，互不牵扯
        drop = set()
        if args.include_secrets:
            drop |= set(SECRET_EXCLUDES)
        if include_private:
            drop |= set(PRIVATE_EXCLUDES)
        rules.extend(r for r in DEFAULT_EXCLUDES if r not in drop)
    if args.exclude_file:
        user = Path(args.exclude_file).expanduser().resolve()
        if not user.is_file():
            print(f"[hermes-pack] 黑名单文件不存在: {user}")
            return 2
        # 只读一次：两次 read_text 之间文件变了，规则与报告行数就对不上
        user_lines = user.read_text(encoding="utf-8", errors="replace").splitlines()
        rules.extend(user_lines)
        print(f"[hermes-pack] 已加载用户黑名单 {user.name}（{len(user_lines)} 行）")
    bl = Blacklist(rules)
    if args.no_default_excludes:
        print("[hermes-pack] --no-default-excludes：只用你的规则，密钥/配置/记忆库、会话正文与尘封插件副本不再自动排除。")
    else:
        if args.include_secrets:
            print("[hermes-pack] 警告：--include-secrets 已生效，.env / config.yaml / auth.json / OAuth-JWT / token-session 凭据 / *.db 将明文进包，传播前请自行评估。")
        if include_private:
            print("[hermes-pack] 警告：--include-private 已生效，sessions/ 会话正文与尘封插件副本（_archived-plugins-dont-use/、_backup/、_attic/）将进包，这是私有迁移专用开关，分享前请自行评估。")
        if not args.include_secrets and not include_private:
            print("[hermes-pack] 密钥/配置/记忆库（.env、config.yaml、auth.json、OAuth-JWT、token-session 凭据、credential*.json、*.db）已排除；确需打包加 --include-secrets。")
            print("[hermes-pack] 会话正文（sessions/）与尘封插件副本（_archived-plugins-dont-use/、_backup/、_attic/）已排除；私有迁移确需带上加 --include-private（与 --include-secrets 相互独立）。")
    print("[hermes-pack] 此 ZIP 是按规则的部分导出，不是整机备份。默认不包含 state.db、profiles/、缓存媒体（含会话附件）、sessions/ 会话正文与尘封插件副本等；--include-secrets / --include-private 各自只解除本组，不恢复其它目录排除。")

    out_path = Path(args.output).expanduser()
    if not out_path.is_absolute():
        out_path = Path.cwd() / out_path
    if not out_path.name.lower().endswith(".zip"):
        out_path = out_path.with_name(out_path.name + ".zip")

    running, why = gateway_running(home)
    if running and not args.force and not args.dry_run:
        print(f"[hermes-pack] 中止：{why} 正在运行，普通文件或不同库之间可能不同步。")
        print("             请先停 gateway/桌面端，或用 --force 允许在运行中导出。")
        return 3
    if running and (args.force or args.dry_run):
        print(f"[hermes-pack] 注意：{why} 在跑{'（--force，不保证跨库和普通文件的一致性）' if args.force and not args.dry_run else '（dry-run 只读）'}。")
    elif why:
        print(f"[hermes-pack] 提示：{why}，忽略。")

    t0 = time.time()
    files, skipped, total_bytes, unreadable, databases, sidecars = collect(home, bl, out_path)
    scan_s = time.time() - t0

    print(f"[hermes-pack] home   = {home}")
    print(f"[hermes-pack] 收录   = {len(files)} 个文件 / {total_bytes/1073741824:.2f} GB（打包前原始大小）")
    if sidecars:
        print(f"[hermes-pack] {sidecars} 个 SQLite 旁车（-wal/-shm/-journal）不单列进包——"
              "主库将以一致性快照收录, 已提交内容都在快照内。")
    dirs_skipped = sorted(s for s in skipped if s.endswith("/") and " " not in s.rstrip("/"))
    if dirs_skipped:
        print(f"[hermes-pack] 黑名单剪掉 {len(dirs_skipped)} 个目录:")
        for s in dirs_skipped[:25]:
            print(f"    - {s}")
        if len(dirs_skipped) > 25:
            print(f"    ...+{len(dirs_skipped)-25}")

    if args.dry_run:
        # 预演要给具体收录项清单，不只计数（审计 2026-11-29）：先敏感告警，再全量清单。
        report_sensitive((_rel(f, home) for f in files), will_pack=False, sqlite_rels=databases)
        rels = sorted(_rel(f, home) for f in files)
        print(f"[hermes-pack] 预演收录清单（{len(rels)} 项）:")
        for r in rels[:200]:
            print(f"    + {r}")
        if len(rels) > 200:
            print(f"    ...+{len(rels) - 200} 项未列出")
        print("[hermes-pack] dry-run 结束，未写任何文件。")
        if unreadable:
            print(f"[hermes-pack] 扫描失败 {len(unreadable)} 项（示例 {unreadable[0]}），退出码 4。")
            return 4
        return 0

    out_path.parent.mkdir(parents=True, exist_ok=True)
    # 早拒只是快速失败：真正的"绝不覆盖"由发布时的 os.link 内核独占裁定（见下）。
    if out_path.exists():
        print(f"[hermes-pack] 目标已存在，拒绝覆盖: {out_path}（改名或先删）")
        return 2
    # 未完成 ZIP 可见性（2026-12-08 审计）：旧写法直接在最终名上写 zip，
    # 中途断电/中断/异常会留下一个占着目标名、看似成品的半成品。现在先写
    # 唯一命名的 part 文件：中断时最终名干净、part 明示未完成；写完且校验
    # 通过后才以 os.link 原子落名——硬链接遇到同名目标必然失败，绝不覆盖。
    partial_path = out_path.with_name(f"{out_path.name}{PARTIAL_INFIX}{uuid.uuid4().hex[:12]}")
    mode = zipfile.ZIP_STORED if args.store else zipfile.ZIP_DEFLATED
    # 敏感命中告警：默认黑名单不排除 memories/、environments/，这里把具体进包项列出来（审计 2026-11-29）
    report_sensitive((_rel(f, home) for f in files), will_pack=True, sqlite_rels=databases)
    written = 0
    vanished = 0
    written_rels = []  # 清单只记真正写进 zip 的条目，不是预定集合（审计 2026-11-29）
    missing_rels = []
    t1 = time.time()
    try:
        with open(partial_path, "xb") as reserved, zipfile.ZipFile(reserved, "w", mode, allowZip64=True, compresslevel=6 if mode == zipfile.ZIP_DEFLATED else None) as zf:
            for f in files:
                rel = _rel(f, home)
                is_db = rel in databases
                try:
                    st = os.lstat(f)
                    if stat.S_ISLNK(st.st_mode) or _is_link_or_junction(f):
                        vanished += 1
                        missing_rels.append(_rel(f, home))
                        if vanished <= 10:
                            print(f"  [跳过] {f.name}: 链接（写入前复查）")
                        continue
                    is_db = is_db or _is_sqlite(f)  # 写入前也复查，不能退回热拷
                    if is_db:
                        with tempfile.TemporaryDirectory(prefix=".hermes-pack-", dir=partial_path.parent) as tmp:
                            snap = Path(tmp) / "snapshot.db"
                            _snapshot_db(f, snap)
                            _write_entry(zf, snap, rel)
                    else:
                        _write_entry(zf, f, rel)
                except (OSError, sqlite3.Error, zipfile.BadZipFile) as exc:
                    vanished += 1
                    missing_rels.append(rel)
                    if is_db or vanished <= 10:
                        print(f"  [缺项] {rel}: {'SQLite 快照失败：' if is_db else ''}{exc}")
                    continue
                written += 1
                written_rels.append(_rel(f, home))
                if written % 2000 == 0:
                    pct = written / max(1, len(files)) * 100
                    print(f"  ... {written}/{len(files)} ({pct:.0f}%) {f.name}")
            # 清单在写入循环之后生成：file_count 与实际条目对齐（审计 2026-11-29）
            manifest = {
                "tool": "hermes-pack", "pack_version": 1,
                "source_home": str(home), "hostname": socket.gethostname(),
                "os": os.name, "python": sys.version.split()[0],
                "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "file_count": written, "raw_bytes": total_bytes,
                "gateway_was_running": bool(running),
                "include_secrets": bool(args.include_secrets),
                "include_private": bool(include_private),
                "no_default_excludes": bool(args.no_default_excludes),
                "missing_count": vanished + len(unreadable),
                "missing_sample": (unreadable + missing_rels)[:20],
                "entries": written_rels,
            }
            zf.writestr("_hermes-pack-manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    except BaseException:
        # 中断/异常（含 KeyboardInterrupt）：最终名从未被占用，半成品以 part 明示留存
        print(f"[hermes-pack] 中断：未完成包保留在 {partial_path}（最终名 {out_path.name} 未被占用），核对后可删除或重打。")
        raise
    ok, reason = _verify_zip(partial_path)
    if not ok:
        print(f"[hermes-pack] 校验失败：{reason}。不发布 {out_path}；坏包保留在 {partial_path} 供人工核对。")
        return 4
    try:
        os.link(partial_path, out_path)  # 硬链接原子落名；同名目标存在时由内核裁定失败
    except FileExistsError:
        print(f"[hermes-pack] 目标已存在，拒绝覆盖: {out_path}（改名或先删）；已校验的包保留在 {partial_path}，可自行改名使用。")
        return 2
    except OSError as exc:
        # 不支持硬链接的文件系统（FAT/exFAT 等）退回带存在性检查的改名：
        # exists() 与 rename 之间仍有并发窗口，但绝不主动覆盖已存在目标。
        if out_path.exists():
            print(f"[hermes-pack] 目标已存在，拒绝覆盖: {out_path}（改名或先删）；已校验的包保留在 {partial_path}。")
            return 2
        try:
            os.rename(partial_path, out_path)
        except OSError as exc2:
            print(f"[hermes-pack] 发布失败: {out_path}（link: {exc}; rename 兜底: {exc2}）；已校验的包保留在 {partial_path}。")
            return 2
    else:
        try:
            os.unlink(partial_path)  # 发布成功，part 只是冗余
        except OSError:
            pass
    if unreadable:
        print(f"[hermes-pack] 扫描期读失败 {len(unreadable)} 项（清单 missing_sample 前 20 条）：")
        for r in unreadable[:10]:
            print(f"  [缺项] {r}")

    zip_bytes = out_path.stat().st_size
    dur = time.time() - t1
    ratio = zip_bytes / max(1, total_bytes) * 100
    print(f"[hermes-pack] {'[缺项]' if missing_rels or unreadable else '[OK]'} {out_path}")
    print(f"[hermes-pack]   {written+1} 条目 / {zip_bytes/1073741824:.2f} GB（压缩率 {ratio:.0f}%），扫描 {scan_s:.0f}s + 写入 {dur:.0f}s")
    if missing_rels or unreadable:
        # 缺项不再静默成功（审计 2026-11-29）：包是完整的，但内容有洞，退出码 4 让脚本能裁定。
        print(f"[hermes-pack] 注意：{len(missing_rels) + len(unreadable)} 个收录项未进包（见上），退出码 4。")
        return 4
    print("[hermes-pack]   恢复前先核对包内清单，补齐缺少的会话库、profiles、附件和配置；不要直接覆盖正在使用的 HERMES_HOME。")
    return 0
