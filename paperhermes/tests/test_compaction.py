# -*- coding: utf-8 -*-
"""paperhermes 压缩链路回归（离线、假辅助传输，零网络）。

覆盖本轮三项修复（先红后绿）：
* P1 本地 dry-run：`--dry-run` 零网络纯本地预览，不调用辅助模型、不写盘、逐工具打印预览。
* P2 远端授权：CLI compact-tools 非 dry-run 必须显式 `--yes` 才调用辅助模型；否则拒绝。
  （远端生成的底层函数 _run_compact_tools 签名不变，授权闸在 CLI 入口。）
* P3 引句可核对：compact 中声称来自原文的引句必须在原文中逐字存在，否则拒绝入库。

运行：python -B tests/test_compaction.py -v
"""
import argparse
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import paperhermes as mod  # noqa: E402

engine = mod.engine

# 无规则标记的长描述：首句之后的填充句可被规则保留折叠删掉，首句保留。
ORIG = ("Classify the incoming request. "
        + "The requested output is a short description of the topic. " * 20)
FIRST = "Classify the incoming request."


class FakeLlmResult:
    def __init__(self, text):
        self.text = text


class FakeLlm:
    """假辅助传输：只记录调用，绝不触网。"""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def complete(self, messages=None, **kw):
        self.calls.append((messages, kw))
        return FakeLlmResult(self.replies.pop(0) if self.replies else "{}")


class CompactionBase(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(contextlib.ExitStack())
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="ph_compact_")))
        stack.enter_context(patch.object(mod, "_home", return_value=str(self.root)))
        for key, val in {"_compact_store": None, "_compact_loaded": False, "_tool_originals": {},
                         "_attempts": {}, "_errored": {}, "_seen_shapes": {}, "_rearm_pending": {},
                         "_observer": None}.items():
            stack.enter_context(patch.object(mod, key, val))
        stack.enter_context(patch.object(mod, "_settings_keys_present", return_value=set(mod.DEFAULTS)))
        stack.enter_context(patch.object(mod, "_live_tool_originals", return_value={
            name: {"description": ORIG, "schema": {}} for name in ("alpha", "beta")}))
        self.buf = io.StringIO()
        stack.enter_context(contextlib.redirect_stdout(self.buf))
        self.cpath = Path(mod._compact_path())

    def _ctx(self, llm=None):
        class Ctx:
            pass
        ctx = Ctx()
        ctx.llm = llm
        return ctx

    def _register_cli(self, ctx):
        """注册并取出 CLI 的 setup/handler（假 ctx，只记 CLI 面）。"""
        captured = {}

        class RegCtx:
            llm = ctx.llm

            def get_config(self, key, default=None):
                return default

            def register_middleware(self, kind, cb):
                pass

            def register_hook(self, name, cb):
                pass

            def register_command(self, name, handler=None, **kw):
                pass

            def register_cli_command(self, name, help="", setup_fn=None, handler_fn=None, **kw):
                captured["setup"] = setup_fn
                captured["handler"] = handler_fn

        mod.register(RegCtx())
        self.assertIn("setup", captured, "CLI 命令必须注册成功")
        ap = argparse.ArgumentParser()
        sub = ap.add_subparsers(dest="cmd")
        pp = sub.add_parser("paperhermes")
        captured["setup"](pp)
        pp.set_defaults(func=captured["handler"])
        return ap

    def _run_cli(self, ap, argv):
        ns = ap.parse_args(argv)
        return ns.func(ns)


class TestLocalDryRun(CompactionBase):
    def test_dry_run_is_zero_network_local_preview(self):
        llm = FakeLlm([])
        out = mod._run_compact_tools(self._ctx(llm), dry_run=True)
        self.assertEqual(llm.calls, [], "dry-run 不得调用辅助模型（零网络）")
        self.assertIn("dry-run", out)
        self.assertFalse(self.cpath.exists(), "dry-run 不写摘要库")
        # 逐工具预览：本地折叠文本必须出现在输出里
        self.assertIn("alpha", out)
        self.assertIn(FIRST, out)

    def test_dry_run_preview_uses_rule_preserving_fold(self):
        llm = FakeLlm([])
        out = mod._run_compact_tools(self._ctx(llm), dry_run=True)
        folded = engine.fold_description_keep_rules(ORIG, 120)
        self.assertIn(folded, out)
        self.assertEqual(llm.calls, [])

    def test_dry_run_via_cli_no_remote(self):
        llm = FakeLlm([])
        ap = self._register_cli(self._ctx(llm))
        rc = self._run_cli(ap, ["paperhermes", "compact-tools", "--dry-run"])
        self.assertEqual(llm.calls, [])
        self.assertEqual(rc, 0)
        self.assertFalse(self.cpath.exists())


class TestRemoteAuthorization(CompactionBase):
    def test_cli_remote_without_yes_is_refused(self):
        reply = json.dumps({"alpha": {"description": FIRST, "schema": "short"}})
        llm = FakeLlm([reply])
        ap = self._register_cli(self._ctx(llm))
        rc = self._run_cli(ap, ["paperhermes", "compact-tools", "--only", "alpha"])
        self.assertEqual(llm.calls, [], "未显式授权（--yes）不得调用辅助模型")
        self.assertFalse(self.cpath.exists(), "未授权不得写摘要库")
        self.assertNotEqual(rc, 0)
        self.assertIn("--yes", self.buf.getvalue())

    def test_cli_remote_with_yes_calls_aux_and_writes(self):
        reply = json.dumps({"alpha": {"description": FIRST, "schema": "short"}})
        llm = FakeLlm([reply])
        ap = self._register_cli(self._ctx(llm))
        rc = self._run_cli(ap, ["paperhermes", "compact-tools", "--only", "alpha", "--yes"])
        self.assertEqual(len(llm.calls), 1)
        self.assertTrue(self.cpath.exists())
        store = mod._load_compact_store(reload=True)
        self.assertIn("alpha", store["tools"])
        self.assertEqual(rc, 0)

    def test_yes_flag_is_registered(self):
        ap = self._register_cli(self._ctx(FakeLlm([])))
        ns = ap.parse_args(["paperhermes", "compact-tools", "--yes"])
        self.assertTrue(getattr(ns, "yes", False), "--yes 必须是已注册的 CLI 参数")


class TestQuoteVerifiability(unittest.TestCase):
    def test_fabricated_quote_is_rejected(self):
        original = ORIG
        # 声称来自原文、但原文中不存在的引句
        compact = FIRST + ' He said "the secret code is 12345".'
        self.assertLess(len(compact), len(original))
        ok, why = engine.validate_compact(compact, original)
        self.assertFalse(ok, "伪造引句必须被拒绝")

    def test_verbatim_quote_is_accepted(self):
        original = ORIG + ' The doc says "keep the original bytes".'
        compact = FIRST + ' The doc says "keep the original bytes".'
        self.assertLess(len(compact), len(original))
        ok, _why = engine.validate_compact(compact, original)
        self.assertTrue(ok, "逐字存在的引句应通过")

    def test_curly_and_cjk_quotes_checked(self):
        original = ORIG + " 文档写道「保留原始字节」。"
        bad = FIRST + " 文档写道「删除全部数据」。"
        self.assertFalse(engine.validate_compact(bad, original)[0])
        good = FIRST + " 文档写道「保留原始字节」。"
        self.assertTrue(engine.validate_compact(good, original)[0])

    def test_compact_lookup_rejects_fabricated_quote(self):
        entry = engine.make_compact_entry(ORIG, {}, FIRST + ' He said "the secret code is 12345".', "s")
        store = {"tools": {"alpha": entry}}
        hit = engine.compact_lookup(store, "alpha", ORIG, {})
        self.assertIsNone(hit, "lookup 不得放行伪造引句")


if __name__ == "__main__":
    unittest.main(verbosity=2)