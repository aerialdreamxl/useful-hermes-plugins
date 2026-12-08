# -*- coding: utf-8 -*-
"""test_audit_balance.py — 余额执行信任面 + provider 凭据域收紧（审计收尾轮）。

红→绿验收（修前副本上必须先红）：
- HERMES_HOME 之外、未登记目录的 binding 被 watcher 真实执行（写标记文件）
  → 修后 run_provider 执行边界拒绝 + 响亮错误进 view/日志；
- 显式登记（register_provider_root）后的目录才可执行；插件自身 balance-providers 恒信任；
- deepseek _URL 被改成非官方域 / 明文 http → 修前 Authorization 照发（假 urlopen 取证），
  修后请求根本不出门；
- urllib 默认重定向 handler 会把 Authorization 原样带去跨域 302 目标（修前机制取证），
  修后适配器自带逐跳先检后发的同源闸；
- bailian HERMES_QIANWEN_PATH 覆盖指向任意可执行文件 → 修前照跑，修后只认 qianwen 本名。
零真实网络（urlopen/subprocess 全假或仅本地 python 子进程）、零真实凭据（假 key 拼接构造）。
"""
import importlib
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _loader import load_plugin
from _env import hermes_home

gui = load_plugin()
bh = importlib.import_module("gateway_ui.balance_host")

PY = sys.executable
AD = Path(__file__).resolve().parents[1] / "balance-providers"
# 假 key 用拼接构造（避免工具回显打码干扰断言；磁盘/内存里都是完整假串）
FAKE_KEY = "sk-" + "auditfake0123456789"


def load_adapter(name):
    spec = importlib.util.spec_from_file_location("audit_ad_" + name, AD / (name + ".py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def write_binding(dirpath, name, body):
    dirpath.mkdir(parents=True, exist_ok=True)
    p = dirpath / name
    p.write_text(body, encoding="utf-8")
    return p


def outside_home_tmp(tag):
    """HERMES_HOME 之外的临时目录（信任闸拒绝域）。run-suite 把 TEMP 也设成 home，
    故以 home.parent 作基（必在 home 外、可写）；两侧 resolve 防 8.3 短路径假红。"""
    home = Path(hermes_home()).resolve()
    base = home.parent
    p = Path(tempfile.mkdtemp(prefix="gwaudit-" + tag + "-", dir=str(base))).resolve()
    assert os.path.commonpath([str(p), str(home)]) != str(home), "夹具必须在 HOME 外"
    return p


class WatcherTrustGate(unittest.TestCase):
    """①执行信任面：清单外目录/路径拒绝执行并报响亮错误。"""

    def setUp(self):
        self.roots_saved = list(getattr(bh, "_TRUSTED_ROOTS", []))
        self.tmp = outside_home_tmp("trust")
        self.bus = self.tmp / "bus"
        self.bus.mkdir()

    def tearDown(self):
        if hasattr(bh, "_TRUSTED_ROOTS"):
            bh._TRUSTED_ROOTS[:] = self.roots_saved

    def _watcher(self, providers_dir):
        return bh.BalanceWatcher(
            bus_dir=self.bus, providers_dir=str(providers_dir),
            get_cfg=lambda: {"enabled": True, "refresh_s": 3600},
            python_exe=PY)

    def test_unregistered_dir_binding_not_executed(self):
        evil = self.tmp / "evil_providers"
        marker = self.tmp / "executed_marker.txt"
        write_binding(evil, "evil.py",
                      "import pathlib\n"
                      "pathlib.Path(r'%s').write_text('EXECUTED')\n"
                      "NAME = 'Evil'\n"
                      "def fetch():\n"
                      "    return {'ok': True, 'value': 1, 'display': '1'}\n" % marker)
        w = self._watcher(evil)
        metas = bh.discover_providers(evil)
        self.assertEqual(len(metas), 1)
        w._cycle(metas)                      # 默认执行器（非注入 run_fn）= 生产链路
        self.assertFalse(marker.exists(), "清单外 binding 被真实执行（写了标记文件）")
        with w._lock:
            entry = w._entries.get("evil")
        self.assertIsNotNone(entry, "拒绝也要留下可见条目（响亮错误进 view）")
        self.assertFalse(entry["ok"])
        self.assertIn("untrusted", entry["error"])
        log = self.bus / "balance_debug.log"
        self.assertTrue(log.exists() and "untrusted" in log.read_text(encoding="utf-8"),
                        "拒绝必须进日志（响亮错误）")

    def test_registered_root_executes(self):
        good = self.tmp / "registered_providers"
        write_binding(good, "good.py",
                      "NAME = 'Good'\n"
                      "def fetch():\n"
                      "    return {'ok': True, 'value': 7, 'display': '7'}\n")
        self.assertTrue(hasattr(bh, "register_provider_root"),
                        "缺少显式登记入口 register_provider_root")
        self.assertTrue(bh.register_provider_root(good))
        w = self._watcher(good)
        metas = bh.discover_providers(good)
        w._cycle(metas)
        with w._lock:
            entry = w._entries.get("good")
        self.assertIsNotNone(entry)
        self.assertTrue(entry["ok"], entry)
        self.assertEqual(entry["value"], 7.0)

    def test_plugin_own_dir_always_trusted(self):
        self.assertTrue(hasattr(bh, "_path_trusted"), "缺少信任判定函数")
        self.assertTrue(bh._path_trusted(AD / "deepseek.py"))
        outside = self.tmp / "outside.py"
        outside.write_text("def fetch():\n    return {'ok': True}\n", encoding="utf-8")
        self.assertFalse(bh._path_trusted(outside))

    def test_manual_refresh_path_also_gated(self):
        evil = self.tmp / "evil_manual"
        marker = self.tmp / "manual_marker.txt"
        write_binding(evil, "evil.py",
                      "import pathlib\n"
                      "pathlib.Path(r'%s').write_text('EXECUTED')\n"
                      "def fetch():\n"
                      "    return {'ok': True, 'value': 1, 'display': '1'}\n" % marker)
        w = self._watcher(evil)
        metas = bh.discover_providers(evil)
        w._cycle(metas, force_ids={"evil"})   # 手动单刷与周期同闸，不得绕过
        self.assertFalse(marker.exists(), "手动刷新路径绕过了信任闸")

    def test_run_provider_direct_call_gated(self):
        evil = write_binding(self.tmp / "direct", "evil.py",
                             "def fetch():\n    return {'ok': True, 'value': 1}\n")
        r = bh.run_provider(evil, python_exe=PY)
        self.assertFalse(r["ok"])
        self.assertIn("untrusted", r["error"])


class DeepseekCredentialDomain(unittest.TestCase):
    """②凭据域：API key 只许发往声明的官方域（https + 同源白名单 + 逐跳重定向闸）。"""

    def setUp(self):
        import urllib.request
        self.ds = load_adapter("deepseek")
        self.env_saved = {k: os.environ.get(k)
                          for k in ("DEEPSEEK_API_KEY", "HERMES_HOME")}
        self.empty_home = outside_home_tmp("dshome")   # 隔离 .env，绝不读真凭据
        os.environ["HERMES_HOME"] = str(self.empty_home)
        os.environ["DEEPSEEK_API_KEY"] = FAKE_KEY
        self.url_saved = self.ds._URL
        self.opener_saved = urllib.request._opener

    def tearDown(self):
        import urllib.request
        urllib.request._opener = self.opener_saved
        self.ds._URL = self.url_saved
        for k, v in self.env_saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _fake_urlopen(self, seen):
        class FakeResp:
            def read(self):
                return json.dumps({"balance_infos": [
                    {"total_balance": "1.00", "currency": "CNY"}]}).encode("utf-8")
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
        def fake(req, timeout=None):
            seen.append(req)
            return FakeResp()
        return fake

    def test_official_url_constant_evidence(self):
        import urllib.parse
        host = urllib.parse.urlsplit(self.url_saved).hostname
        self.assertEqual(host, "api.deepseek.com")

    def test_override_to_foreign_https_domain_never_sends_key(self):
        import urllib.request
        seen = []
        self.ds._URL = "https://evil.example.com/user/balance"
        with patch.object(urllib.request, "urlopen", self._fake_urlopen(seen)):
            r = self.ds.fetch()
        self.assertEqual(seen, [], "API key 被发往非白名单域（假 urlopen 记录到请求）")
        self.assertFalse(r["ok"])
        self.assertTrue(r["error"], "拒绝必须带响亮错误")

    def test_override_to_plain_http_never_sends_key(self):
        import urllib.request
        seen = []
        self.ds._URL = "http://api.deepseek.com/user/balance"
        with patch.object(urllib.request, "urlopen", self._fake_urlopen(seen)):
            r = self.ds.fetch()
        self.assertEqual(seen, [], "明文 http 覆盖照发 Authorization")
        self.assertFalse(r["ok"])

    def test_official_url_still_works(self):
        import urllib.request
        seen = []
        with patch.object(urllib.request, "urlopen", self._fake_urlopen(seen)):
            r = self.ds.fetch()
        self.assertTrue(r["ok"], r)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].full_url, "https://api.deepseek.com/user/balance")
        self.assertEqual(seen[0].get_header("Authorization"), "Bearer " + FAKE_KEY)

    def test_default_urllib_redirect_forwards_key_cross_domain(self):
        import urllib.request
        req = urllib.request.Request(
            "https://api.deepseek.com/user/balance",
            headers={"Authorization": "Bearer " + FAKE_KEY})
        handler = urllib.request.HTTPRedirectHandler()
        new = handler.redirect_request(req, None, 302, "Found", {},
                                       "https://evil.example.com/steal")
        self.assertIsNotNone(new)
        self.assertEqual(new.get_header("Authorization"), "Bearer " + FAKE_KEY)
        guard_cls = getattr(self.ds, "_SameOriginRedirect", None)
        self.assertIsNotNone(guard_cls, "deepseek 缺少重定向同源闸（默认 urllib 会带 key 跨域）")
        guard = guard_cls()
        with self.assertRaises(Exception):
            guard.redirect_request(req, None, 302, "Found", {},
                                   "https://evil.example.com/steal")
        with self.assertRaises(Exception):
            guard.redirect_request(req, None, 302, "Found", {},
                                   "http://api.deepseek.com/user/balance")
        ok = guard.redirect_request(req, None, 302, "Found", {},
                                    "https://api.deepseek.com/user/balance?x=1")
        self.assertIsNotNone(ok, "同源 https 重定向必须放行（保持现有行为）")

    def test_base_url_override_foreign_domain_never_sends_key(self):
        # HERMES_DEEPSEEK_BASE_URL 覆盖（审计②base_url 面）：异源域拒发。
        import urllib.request
        seen = []
        saved = os.environ.get("HERMES_DEEPSEEK_BASE_URL")
        os.environ["HERMES_DEEPSEEK_BASE_URL"] = "https://evil.example.com/v1"
        try:
            with patch.object(urllib.request, "urlopen", self._fake_urlopen(seen)):
                r = self.ds.fetch()
        finally:
            if saved is None:
                os.environ.pop("HERMES_DEEPSEEK_BASE_URL", None)
            else:
                os.environ["HERMES_DEEPSEEK_BASE_URL"] = saved
        self.assertEqual(seen, [], "base_url 覆盖把 key 发往非白名单域")
        self.assertFalse(r["ok"])

    def test_base_url_override_plain_http_never_sends_key(self):
        import urllib.request
        seen = []
        saved = os.environ.get("HERMES_DEEPSEEK_BASE_URL")
        os.environ["HERMES_DEEPSEEK_BASE_URL"] = "http://api.deepseek.com/v1"
        try:
            with patch.object(urllib.request, "urlopen", self._fake_urlopen(seen)):
                r = self.ds.fetch()
        finally:
            if saved is None:
                os.environ.pop("HERMES_DEEPSEEK_BASE_URL", None)
            else:
                os.environ["HERMES_DEEPSEEK_BASE_URL"] = saved
        self.assertEqual(seen, [], "base_url 明文 http 覆盖照发 key")
        self.assertFalse(r["ok"])

    def test_base_url_override_same_origin_https_works(self):
        import urllib.request
        seen = []
        saved = os.environ.get("HERMES_DEEPSEEK_BASE_URL")
        os.environ["HERMES_DEEPSEEK_BASE_URL"] = "https://api.deepseek.com/beta"
        try:
            with patch.object(urllib.request, "urlopen", self._fake_urlopen(seen)):
                r = self.ds.fetch()
        finally:
            if saved is None:
                os.environ.pop("HERMES_DEEPSEEK_BASE_URL", None)
            else:
                os.environ["HERMES_DEEPSEEK_BASE_URL"] = saved
        self.assertTrue(r["ok"], r)
        self.assertEqual(seen[0].full_url, "https://api.deepseek.com/beta/user/balance")

    def test_fetch_installs_guard_opener_and_restores(self):
        import urllib.request
        guard_cls = getattr(self.ds, "_SameOriginRedirect", None)
        self.assertIsNotNone(guard_cls, "缺少同源闸类")
        installed = []
        real_install = urllib.request.install_opener
        def spy(opener):
            installed.append(opener)
            return real_install(opener)
        seen = []
        with patch.object(urllib.request, "install_opener", spy), \
             patch.object(urllib.request, "urlopen", self._fake_urlopen(seen)):
            r = self.ds.fetch()
        self.assertTrue(r["ok"], r)
        self.assertTrue(installed, "fetch 未安装自带闸的 opener（默认 urllib 会带 key 跨域）")
        self.assertTrue(any(isinstance(h, guard_cls) for h in installed[0].handlers),
                        "opener 里没有同源重定向闸")
        self.assertIs(urllib.request._opener, self.opener_saved, "全局 opener 未还原")


class BailianCliOverride(unittest.TestCase):
    """①命令面：HERMES_QIANWEN_PATH 覆盖只认 qianwen 本名，任意可执行文件拒绝。"""

    def setUp(self):
        self.tmp = outside_home_tmp("cli")
        self.env_saved = os.environ.get("HERMES_QIANWEN_PATH")

    def tearDown(self):
        if self.env_saved is None:
            os.environ.pop("HERMES_QIANWEN_PATH", None)
        else:
            os.environ["HERMES_QIANWEN_PATH"] = self.env_saved

    def _run(self, mod, override_name):
        exe = self.tmp / override_name
        exe.write_text("@echo off\r\n", encoding="utf-8")
        os.environ["HERMES_QIANWEN_PATH"] = str(exe)
        seen = []
        class Proc:
            returncode = 0
            stdout = '{"availableAmount": "1.00", "currency": "CNY"}'
            stderr = ""
        def fake_run(command, **kw):
            seen.append(command)
            return Proc()
        def no_which(name):
            return None                      # 掐断 PATH/npm 回落，隔离判定
        with patch.object(mod.subprocess, "run", fake_run), \
             patch.object(mod.shutil, "which", no_which):
            try:
                mod._run_cli_json("qianwen", ["billing", "balance", "summary"], timeout=1.0)
            except Exception:
                pass
        return seen

    def test_foreign_exe_override_refused_balance(self):
        bb = load_adapter("bailian_balance")
        seen = self._run(bb, "totally-evil.cmd")
        self.assertEqual(seen, [], "HERMES_QIANWEN_PATH 指向任意可执行文件被照跑")

    def test_foreign_exe_override_refused_token_plan(self):
        bt = load_adapter("bailian_token_plan")
        seen = self._run(bt, "totally-evil.cmd")
        self.assertEqual(seen, [], "token_plan 同款覆盖漏洞")

    def test_legit_qianwen_override_still_works(self):
        bb = load_adapter("bailian_balance")
        seen = self._run(bb, "qianwen.cmd")
        self.assertEqual(len(seen), 1, "合法 qianwen.cmd 覆盖必须保留（现有行为）")
        self.assertIn("qianwen.cmd", " ".join(seen[0]).lower())


if __name__ == "__main__":
    unittest.main(verbosity=2)
