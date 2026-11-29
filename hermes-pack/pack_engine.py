"""pack_engine: hermes package 的黑名单打包引擎（纯 stdlib，路径匹配自带）。

规则语法（内置默认 + 用户 --exclude-file 追加，gitignore 风格子集）：
  /name/            锚定 home 根的目录（连子内容整棵剪枝）
  /a/b*.json        锚定根的相对路径 glob
  *.lock            任意深度的文件名 glob
  !<pattern>        否定规则（后匹配优先，可放行前面误杀的）
新增的插件/数据目录默认自动进包 —— 黑名单只杀列出的东西。
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import socket
import stat
import sys
import time
import zipfile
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
    "credential*.json", "credential*.txt",  # 凭据文件
    "*.credentials.json", "*.token", "*.tokens", "*.cookie", "*.cookies",
    "*.session", "*.sessions", "*.session.json", "*.sessions.json",
    "google_token.json", "google_client_secret.json", "google_oauth_pending.json",
    ".advanced-custom-providers.json",      # 自定义 provider（明文 API key）
    "*.db", "*.db-wal", "*.db-shm",          # SQLite 主库与旁车（记忆库/看板/状态）
    "*.sqlite*",                            # 同一族的其它.sqlite/.sqlite3/-wal/-shm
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
] + SECRET_EXCLUDES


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
# 预演/打包时把这些具体列出来给人过目——告警不改行为，只让人看见。
SENSITIVE_DIRS = ("memories/", "environments/")
# 单词边界匹配，避免 keyboard/monkey 这类假阳性；这是告警清单，不是排除规则。
SENSITIVE_WORD_RE = re.compile(
    r"(^|[^a-z0-9])(key|keys|token|tokens|secret|secrets|password|passwd|credential|credentials|apikey|api_key)([^a-z0-9]|$)")
DB_SUFFIXES = (".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3", ".sqlite-wal", ".sqlite-shm")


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


def report_sensitive(rels, will_pack: bool):
    """打印具体敏感收录项（预演/打包共用），零命中时一个字不多说。"""
    mem_env, keyword, dbs = sensitive_rels(rels)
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
        print(f"[hermes-pack] 检测到 {len(dbs)} 个 SQLite 库随包进 zip（示例 {sorted(dbs)[0]}）。")
        print("[hermes-pack]   涉活跃数据库时，优先用宿主 `hermes backup` 的一致性快照（热拷 WAL 可能撕裂）；本工具仅提示，不改行为。")


def collect(home: Path, bl: Blacklist, out_path: Path):
    """遍历 home，黑名单剪枝。返回 (files, skipped_dirs, total_bytes, unreadable)。
    unreadable：扫描期 lstat 就读不到的相对路径（缺项，影响退出码）。"""
    files, skipped, unreadable = [], [], []
    total = 0
    out_resolved = out_path.resolve() if out_path else None
    for dirpath, dirnames, filenames in os.walk(home, topdown=True, followlinks=False):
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
            try:
                st = os.lstat(f)
                if stat.S_ISLNK(st.st_mode) or _is_link_or_junction(f):
                    skipped.append(rel + " (链接,跳过)")
                    continue
                total += st.st_size
                files.append(f)
            except OSError:
                # 扫描期就读不到：这是缺项，不能只进 skipped 计数——要影响退出码
                unreadable.append(rel)
                skipped.append(rel + " (stat 失败)")
    return files, skipped, total, unreadable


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
    rules = []
    if not args.no_default_excludes:
        if args.include_secrets:
            # 显式放行：只摘掉 SECRET_EXCLUDES 这一组，其余内置规则照旧
            secret = set(SECRET_EXCLUDES)
            rules.extend(r for r in DEFAULT_EXCLUDES if r not in secret)
        else:
            rules.extend(DEFAULT_EXCLUDES)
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
        print("[hermes-pack] --no-default-excludes：只用你的规则，密钥/配置/记忆库不再自动排除。")
    elif args.include_secrets:
        print("[hermes-pack] 警告：--include-secrets 已生效，.env / config.yaml / auth.json / OAuth-JWT / token-session 凭据 / *.db 将明文进包，传播前请自行评估。")
    else:
        print("[hermes-pack] 密钥/配置/记忆库（.env、config.yaml、auth.json、OAuth-JWT、token-session 凭据、credential*.json、*.db）已排除；确需打包加 --include-secrets。")

    out_path = Path(args.output).expanduser()
    if not out_path.is_absolute():
        out_path = Path.cwd() / out_path
    if not out_path.name.lower().endswith(".zip"):
        out_path = out_path.with_name(out_path.name + ".zip")

    running, why = gateway_running(home)
    if running and not args.force and not args.dry_run:
        print(f"[hermes-pack] 中止：{why} 正在运行——热拷 SQLite 会撕裂。")
        print("             请先停 gateway/桌面端，或加 --force 自担风险。")
        return 3
    if running and (args.force or args.dry_run):
        print(f"[hermes-pack] 注意：{why} 在跑{'（--force，WAL 一致性风险自负）' if args.force and not args.dry_run else '（dry-run 只读，安全）'}。")
    elif why:
        print(f"[hermes-pack] 提示：{why}，忽略。")

    t0 = time.time()
    files, skipped, total_bytes, unreadable = collect(home, bl, out_path if not args.dry_run else None)
    scan_s = time.time() - t0

    print(f"[hermes-pack] home   = {home}")
    print(f"[hermes-pack] 收录   = {len(files)} 个文件 / {total_bytes/1073741824:.2f} GB（打包前原始大小）")
    dirs_skipped = sorted(s for s in skipped if s.endswith("/") and " " not in s.rstrip("/"))
    if dirs_skipped:
        print(f"[hermes-pack] 黑名单剪掉 {len(dirs_skipped)} 个目录:")
        for s in dirs_skipped[:25]:
            print(f"    - {s}")
        if len(dirs_skipped) > 25:
            print(f"    ...+{len(dirs_skipped)-25}")

    if args.dry_run:
        # 预演要给具体收录项清单，不只计数（审计 2026-11-29）：先敏感告警，再全量清单。
        report_sensitive((_rel(f, home) for f in files), will_pack=False)
        rels = sorted(_rel(f, home) for f in files)
        print(f"[hermes-pack] 预演收录清单（{len(rels)} 项）:")
        for r in rels[:200]:
            print(f"    + {r}")
        if len(rels) > 200:
            print(f"    ...+{len(rels) - 200} 项未列出")
        print("[hermes-pack] dry-run 结束，未写任何文件。")
        return 0

    out_path.parent.mkdir(parents=True, exist_ok=True)
    # 原子预占：旧写法在扫描前 exists()，到真正写 zip 之间隔着分钟级全树遍历，
    # TOCTOU 窗口里冒出来的同名包会被静默覆盖。'xb' 由内核裁定独占创建，
    # 抢到即锁名；抢不到就拒绝，绝不碰别人的文件。（dry-run 早已 return，不建文件。）
    try:
        reserved = open(out_path, "xb")
    except FileExistsError:
        print(f"[hermes-pack] 目标已存在，拒绝覆盖: {out_path}（改名或先删）")
        return 2
    except OSError as exc:
        print(f"[hermes-pack] 目标不可写: {out_path}（{exc}）")
        return 2
    mode = zipfile.ZIP_STORED if args.store else zipfile.ZIP_DEFLATED
    # 敏感命中告警：默认黑名单不排除 memories/、environments/，这里把具体进包项列出来（审计 2026-11-29）
    report_sensitive((_rel(f, home) for f in files), will_pack=True)
    written = 0
    vanished = 0
    written_rels = []  # 清单只记真正写进 zip 的条目，不是预定集合（审计 2026-11-29）
    missing_rels = []
    t1 = time.time()
    with reserved, zipfile.ZipFile(reserved, "w", mode, allowZip64=True, compresslevel=6 if mode == zipfile.ZIP_DEFLATED else None) as zf:
        for f in files:
            try:
                st = os.lstat(f)
                if stat.S_ISLNK(st.st_mode) or _is_link_or_junction(f):
                    vanished += 1
                    missing_rels.append(_rel(f, home))
                    if vanished <= 10:
                        print(f"  [跳过] {f.name}: 链接（写入前复查）")
                    continue
                zf.write(f, _rel(f, home))
            except (FileNotFoundError, zipfile.BadZipFile) as exc:
                # 扫描与写入之间文件消失/被重写（临时件轮换、SQLite checkpoint）。
                # 个别文件蒸发不构成损坏——计数继续，别拖垮整包。但缺项要进清单与退出码。
                vanished += 1
                missing_rels.append(_rel(f, home))
                if vanished <= 10:
                    print(f"  [跳过] {f.name}: {type(exc).__name__}（竞态蒸发）")
                continue
            except OSError as exc:
                # 占用/权限/尺寸中途变化：同样计数跳过，不拖垮整包
                vanished += 1
                missing_rels.append(_rel(f, home))
                if vanished <= 10:
                    print(f"  [跳过] {f.name}: {exc}")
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
            "no_default_excludes": bool(args.no_default_excludes),
            "missing_count": vanished + len(unreadable),
            "missing_sample": (unreadable + missing_rels)[:20],
            "entries": written_rels,
        }
        zf.writestr("_hermes-pack-manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    if unreadable:
        print(f"[hermes-pack] 扫描期读失败 {len(unreadable)} 项（清单 missing_sample 前 20 条）：")
        for r in unreadable[:10]:
            print(f"  [缺项] {r}")
    if vanished:
        print(f"[hermes-pack] 竞态跳过 {vanished} 个文件（gateway 在跑时属预期；正式打包请先停服务）")
    zip_bytes = out_path.stat().st_size
    dur = time.time() - t1
    ratio = zip_bytes / max(1, total_bytes) * 100
    print(f"[hermes-pack] [OK] {out_path}")
    print(f"[hermes-pack]   {written+1} 条目 / {zip_bytes/1073741824:.2f} GB（压缩率 {ratio:.0f}%），扫描 {scan_s:.0f}s + 写入 {dur:.0f}s")
    print(f"[hermes-pack]   恢复端：解压到目标机 HERMES_HOME 后先跑 environment-migration-remap（.env/config.yaml 绝对路径重映射），再启动 Hermes。")
    if missing_rels or unreadable:
        # 缺项不再静默成功（审计 2026-11-29）：包是完整的，但内容有洞，退出码 4 让脚本能裁定。
        print(f"[hermes-pack] 注意：{len(missing_rels) + len(unreadable)} 个收录项未进包（见上），退出码 4。")
        return 4
    return 0
