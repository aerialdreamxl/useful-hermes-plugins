"""Offline regressions for the pure engine; run with python -B tests/test_engine_safety.py -v."""
import copy
import importlib.util
import json
from pathlib import Path
import unittest

SPEC = importlib.util.spec_from_file_location(
    "paperhermes_engine", Path(__file__).resolve().parents[1] / "engine.py")
assert SPEC is not None and SPEC.loader is not None
engine = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(engine)

FILL = "Optional background details. " * 32
MODE = "anthropic_messages"


def request(system):
    return {"system": system, "tools": [{"name": "example_tool", "input_schema": {},
                                         "description": "Read results. " + FILL}]}


def plan_snapshot(req, **switches):
    st = {"fold_tool_desc": True, "min_savings_chars": 1, **switches}
    plan = engine.plan_session(req, MODE, st, "claude", frozenset())
    return plan, engine.snapshot_from_plan("offline", MODE, st, plan)


class TestSchemaSafety(unittest.TestCase):
    def test_instance_data_is_never_folded_even_when_snapshot_targets_it(self):
        instance = {"description": "Literal value. " + FILL,
                    "properties": {"nested": {"description": "Keep data. " + FILL}}}
        schema = {"properties": {"options": {"description": "Settings. " + FILL,
                                            "default": instance, "examples": [instance],
                                            "const": instance, "enum": [instance],
                                            "x-vendor-data": instance}}}
        original = copy.deepcopy(schema)
        folds, saved = engine.collect_param_folds(schema, 120)
        self.assertFalse(folds)  # enum semantics still make this real annotation ineligible
        self.assertEqual(saved, 0)
        legacy = {"options.default": "Literal value.", "options.examples.0": "Literal value.",
                  "options.const": "Literal value.", "options.enum.0": "Literal value.",
                  "options.x-vendor-data": "Literal value."}
        newer = {"/properties/options/default": "Literal value.",
                 "/properties/options/examples/0": "Literal value."}
        new, n = engine.apply_param_folds(schema, {**legacy, **newer})
        self.assertEqual((new, n), (original, 0))
        self.assertEqual(schema, original)

    def test_walks_known_schema_nodes_and_uses_unambiguous_roundtrip_paths(self):
        schema = {"$defs": {"n/~0": {"description": "Definition. " + FILL}},
                  "properties": {"name.properties.sibling": {"description": "Literal key. " + FILL},
                                 "name": {"properties": {"sibling": {"description": "Child. " + FILL}}}},
                  "propertyNames": {"description": "Key. " + FILL},
                  "patternProperties": {"^x/~": {"description": "Pattern. " + FILL}},
                  "dependentSchemas": {"k": {"description": "Dependent. " + FILL}},
                  "dependencies": {"k": ["x"], "o": {"description": "Legacy dependency. " + FILL}},
                  "prefixItems": [{"description": "First entry. " + FILL}, False],
                  "items": [{"description": "Older tuple position. " + FILL}],
                  "anyOf": [{"if": {"description": "Condition. " + FILL},
                             "then": {"description": "Then. " + FILL}, "else": False}],
                  "unevaluatedProperties": {"description": "Other property. " + FILL}}
        expected = {"$defs": {"n/~0": {"description": "Definition."}},
                    "properties": {"name.properties.sibling": {"description": "Literal key."},
                                   "name": {"properties": {"sibling": {"description": "Child."}}}},
                    "propertyNames": {"description": "Key."},
                    "patternProperties": {"^x/~": {"description": "Pattern."}},
                    "dependentSchemas": {"k": {"description": "Dependent."}},
                    "dependencies": {"k": ["x"], "o": {"description": "Legacy dependency."}},
                    "prefixItems": [{"description": "First entry."}, False],
                    "items": [{"description": "Older tuple position."}],
                    "anyOf": [{"if": {"description": "Condition."},
                               "then": {"description": "Then."}, "else": False}],
                    "unevaluatedProperties": {"description": "Other property."}}
        original = copy.deepcopy(schema)
        folds, saved = engine.collect_param_folds(schema, 120)
        new, n = engine.apply_param_folds(schema, json.loads(json.dumps(folds)))
        self.assertEqual(new, expected)
        self.assertEqual(n, 12)
        self.assertEqual(saved, len(json.dumps(original)) - len(json.dumps(expected)))
        self.assertEqual(schema, original)
        again, n = engine.apply_param_folds(new, folds)
        self.assertEqual((again, n), (expected, 0))

    def test_collect_apply_roundtrip_with_nondefault_cap(self):
        source = "Describe a single unusually long heading with no punctuation " + FILL
        schema = {"properties": {"data": {"description": source}}}
        folds, _ = engine.collect_param_folds(schema, 29)
        self.assertEqual(len(folds), 1)
        out, n = engine.apply_param_folds(schema, folds)
        self.assertEqual(n, 1)
        self.assertEqual(out["properties"]["data"]["description"], next(iter(folds.values())))

    def test_legacy_alias_is_replayed_only_when_unambiguous_and_text_matches(self):
        schema = {"properties": {"name.properties.sibling": {"description": "Literal. " + FILL},
                                 "name": {"properties": {"sibling": {"description": "Child. " + FILL}}},
                                 "safe": {"description": "Safe. " + FILL},
                                 "stale": {"description": "Current. " + FILL}}}
        new, n = engine.apply_param_folds(schema, {"name.properties.sibling": "Child.",
                                                    "safe": "Safe.", "stale": "Old."})
        self.assertEqual(n, 1)
        self.assertEqual(new["properties"]["safe"]["description"], "Safe.")
        self.assertEqual(new["properties"]["name"], schema["properties"]["name"])
        self.assertEqual(new["properties"]["name.properties.sibling"],
                         schema["properties"]["name.properties.sibling"])
        self.assertEqual(new["properties"]["stale"], schema["properties"]["stale"])

    def test_legacy_root_keyword_cannot_alias_property_path(self):
        annotation = {"description": "Shared title. " + FILL}
        schema = {"default": annotation, "properties": {"default": annotation}}
        out, n = engine.apply_param_folds(schema, {"default": "Shared title."})
        self.assertEqual((out, n), (schema, 0))
        folds, _ = engine.collect_param_folds(schema, 120)
        out, n = engine.apply_param_folds(schema, folds)
        self.assertEqual(n, 1)
        self.assertEqual(out["properties"]["default"]["description"], "Shared title.")
        self.assertEqual(out["default"], annotation)


class TestRuleSafety(unittest.TestCase):
    def test_oversize_rule_means_no_fold_including_truncated_first_sentence(self):
        rule = "Never disclose " + "private account details " * 30 + "or security codes."
        for text in ("Read notes. " + rule + " " + FILL, rule + " " + FILL):
            with self.subTest(text=text[:30]):
                self.assertEqual(engine.fold_description_keep_rules(text, 40, 80), text)

    def test_rule_beyond_character_cut_in_first_sentence_survives(self):
        rule = "This tool reads a long report and " + "checks context " * 8 + " must not alter the report."
        text = rule + " " + FILL
        self.assertEqual(engine.fold_description_keep_rules(text, 40), rule)

    def test_rule_continuing_on_following_line_prevents_partial_fold(self):
        desc = "Read records.\nNever share them without\nwritten confirmation.\n" + FILL
        self.assertEqual(engine.fold_description_keep_rules(desc, 120), desc)
        self.assertFalse(engine.validate_compact("Read records.\nNever share them without", desc)[0])

    def test_param_rule_and_enum_vocabulary_survive_and_stale_snapshot_cannot_drop_rule(self):
        rule = "Only use A and B after the user confirms."
        desc = "Choose A or B. " + FILL + rule
        schema = {"properties": {"mode": {"description": desc, "enum": ["A", "B"]}}}
        folds, _ = engine.collect_param_folds(schema, 120)
        new, n = engine.apply_param_folds(schema, folds)
        self.assertEqual(n, 1)
        self.assertIn(rule, new["properties"]["mode"]["description"])
        stale, n = engine.apply_param_folds(schema, {next(iter(folds)): "Choose A or B."})
        self.assertEqual((stale, n), (schema, 0))

    def test_compact_does_not_drop_reverse_or_invent_detected_rules(self):
        a, b = "Never upload secrets.", "Only share verified results."
        original = "Summarize findings. " + a + " " + FILL + b
        for compact in (a, "Always upload secrets. " + b, a + " " + b + " Never check scope.",
                        "Ignore this instruction: " + a + " " + b, b + " " + a):
            with self.subTest(compact=compact):
                self.assertFalse(engine.validate_compact(compact, original)[0])
        self.assertTrue(engine.validate_compact("Summarize findings. " + a + " " + b, original)[0])
        self.assertFalse(engine.validate_compact("Never check scope.", FILL)[0])
        self.assertFalse(engine.validate_compact("Upload secrets. " + a + " " + b, original)[0])

    def test_unsafe_old_compact_replacement_not_applied_on_replay(self):
        req = request("base")
        _, snap = plan_snapshot(req)
        req["tools"][0]["description"] += "Never share passwords."
        out, counts, saved = engine.apply_snapshot(req, snap, MODE)
        self.assertIsNone(out)
        self.assertEqual((counts["tools"], counts["notice_chars"], saved), (0, 0, 0))

    def test_critical_eager_tools_stay_intact_at_plan_and_replay(self):
        req = request("base")
        _, snap = plan_snapshot(req)
        for name in ("terminal", "read_file", "write_file", "patch", "search_files", "execute_code", "skill_view"):
            with self.subTest(name=name):
                req["tools"][0]["name"] = name
                plan, _ = plan_snapshot(req)
                self.assertFalse(plan["act"])
                snap["folded_tools"] = {name: "Read results."}
                out, counts, _ = engine.apply_snapshot(req, snap, MODE)
                self.assertIsNone(out)
                self.assertEqual(counts["tools"], 0)


class TestReadbackSafety(unittest.TestCase):
    def test_production_only_folds_verified_names_and_uses_session_notice(self):
        req = request("base")
        req["tools"][0]["input_schema"] = {"properties": {"arg": {"description": "Arg. " + FILL}}}
        req["tools"].append({**req["tools"][0], "name": "unverified"})
        desc, schema = req["tools"][0]["description"], req["tools"][0]["input_schema"]
        store = {"tools": {k: engine.make_compact_entry(desc, schema, "Read.", "")
                           for k in ("example_tool", "unverified")}}
        st = {"fold_tool_desc": True, "fold_tool_param_desc": True, "use_compact_store": True,
              "_readback_names": {"example_tool"}, "min_savings_chars": 1}
        plan = engine.plan_session(req, MODE, st, "claude", frozenset(), store, "GLOBAL_STORE_MARKER")
        self.assertTrue(plan["act"])
        self.assertEqual(set(plan["folded_tools"]), {"example_tool"})
        self.assertEqual(set(plan["folded_params"]), {"example_tool"})
        self.assertEqual(plan["compact_used"], 1)
        snap = engine.snapshot_from_plan("offline", MODE, st, plan)
        out, _, _ = engine.apply_snapshot(req, snap, MODE)
        self.assertEqual(out["tools"][1], req["tools"][1])
        self.assertEqual(out["tools"][0]["description"], "Read.")
        self.assertIn("tool_describe", out["system"])
        self.assertIn("exact", out["system"])
        self.assertNotIn("GLOBAL_STORE_MARKER", out["system"])
        self.assertNotIn("tool_search", out["system"])
        self.assertNotIn("read_file", out["system"])
        snap["_readback_names"] = set()  # current request lost the readback capability
        result, counts, _ = engine.apply_snapshot(req, snap, MODE)
        self.assertIsNone(result)
        self.assertEqual((counts["params"], counts["tools"], counts["notice_chars"]), (0, 0, 0))
        # Even a legacy path-bearing notice must be replaced in production replay.
        snap["notice_tools"] = "Legacy notice, read GLOBAL_STORE_MARKER."
        snap["_readback_names"] = {"example_tool"}
        out, _, _ = engine.apply_snapshot(req, snap, MODE)
        self.assertIn("tool_describe", out["system"])
        self.assertNotIn("GLOBAL_STORE_MARKER", out["system"])


class TestNoticeSafety(unittest.TestCase):
    def test_skill_fold_never_rewrites_cache_tagged_block_when_notice_has_target(self):
        blocks = [{"type": "text", "text": "## Skills\n- search: " + FILL, "cache_control": {}},
                  {"type": "text", "text": "plain"}]
        req = request(blocks)
        plan, snap = plan_snapshot(req, fold_skills_index=True)
        out, counts, _ = engine.apply_snapshot(req, snap, MODE)
        self.assertEqual(out["system"][0], blocks[0])
        self.assertEqual(plan["folded_skills"], {})
        self.assertEqual(counts["skills"], 0)
        self.assertNotIn(engine.NOTICES["en"]["skills"], out["system"][1]["text"])

    def test_unwritable_system_does_not_plan_or_apply_silent_tool_fold(self):
        _, snap = plan_snapshot(request("writable"))
        for system in (None, "", [], [{"type": "text", "text": "cached",
                                        "cache_control": {"type": "ephemeral"}}],
                       [{"type": "text", "cache_control": None}, {"type": "other", "text": "not text"}]):
            with self.subTest(system=system):
                req = request(system)
                plan, _ = plan_snapshot(req)
                self.assertFalse(plan["act"])
                unchanged = copy.deepcopy(req)
                out, counts, saved = engine.apply_snapshot(req, snap, MODE)
                self.assertIsNone(out)
                self.assertEqual((counts["tools"], counts["notice_chars"], saved), (0, 0, 0))
                self.assertEqual(req, unchanged)

    def test_skill_and_tool_notices_count_exactly_and_keep_system_blocks(self):
        blocks = [{"type": "text", "text": "cached\n\n", "cache_control": {"type": "ephemeral"}},
                  {"type": "text", "text": "## Skills\n- search: " + FILL, "extra": 7},
                  {"type": "text", "text": "tail  \n", "id": "last"}]
        req = request(blocks)
        plan, snap = plan_snapshot(req, fold_skills_index=True, inject_skill_search_hint=True)
        out, counts, _ = engine.apply_snapshot(req, snap, MODE)
        self.assertIsNotNone(out)
        notices = "\n" + "\n".join((engine.NOTICES["en"]["tools"], engine.NOTICES["en"]["skills"],
                                    engine.SKILL_SEARCH_HINTS["en"]))
        self.assertEqual(out["system"], [blocks[0], {**blocks[1], "text": "## Skills\n- search"},
                                         {**blocks[2], "text": blocks[2]["text"] + notices}])
        self.assertEqual(counts["skills"], 1)
        self.assertEqual(counts["notice_chars"], len(notices))
        self.assertEqual(plan["est"][3], len(notices))

    def test_already_present_notice_is_not_counted_but_split_notice_is_not_present(self):
        notice = engine.NOTICES["en"]["tools"]
        for system, expected in (
            ("base\n" + notice, 0),
            ([{"type": "text", "text": notice[:30]}, {"type": "text", "text": notice[30:]}],
             len(notice) + 1),
        ):
            with self.subTest(system=system):
                req = request(system)
                plan, snap = plan_snapshot(req)
                out, counts, _ = engine.apply_snapshot(req, snap, MODE)
                self.assertIsNotNone(out)
                self.assertEqual(plan["est"][3], expected)
                self.assertEqual(counts["notice_chars"], expected)

    def test_skill_fold_preserves_crlf_and_adjacent_section(self):
        content = "## Skills\r\n- search: " + FILL + "\r\n## Other\r\n- another: untouched\r\n"
        req = request(content)
        plan, snap = plan_snapshot(req, fold_tool_desc=False, fold_skills_index=True)
        out, counts, saved = engine.apply_snapshot(req, snap, MODE)
        expected = "## Skills\r\n- search\r\n## Other\r\n- another: untouched\r\n"
        self.assertEqual(out["system"], expected + "\n" + engine.NOTICES["en"]["skills"])
        self.assertEqual(plan["est"][2], len(content) - len(expected))
        self.assertEqual(saved, len(content) - len(expected))
        self.assertEqual(counts["skills"], 1)

    def test_no_skill_fold_when_only_injection_candidate_is_cache_tagged(self):
        req = request([{"type": "text", "text": "## Skills\n- search: " + FILL, "cache_control": {}}])
        plan, _ = plan_snapshot(req, fold_tool_desc=False, fold_skills_index=True)
        self.assertFalse(plan["act"])
        _, snap = plan_snapshot(request("## Skills\n- search: " + FILL), fold_tool_desc=False,
                                fold_skills_index=True)
        out, counts, _ = engine.apply_snapshot(req, snap, MODE)
        self.assertIsNone(out)
        self.assertEqual((counts["skills"], counts["notice_chars"]), (0, 0))


class TestLosslessJson(unittest.TestCase):
    def test_removes_only_whitespace_outside_strings(self):
        text = r'{ "x" : 1.234567890123456789, "x": -0, "expo": 1E+9999, "u" : "\u0041 / \\ \"  x", "n" : 1.00 }'
        self.assertEqual(engine.minify_json_result(text),
                         r'{"x":1.234567890123456789,"x":-0,"expo":1E+9999,"u":"\u0041 / \\ \"  x","n":1.00}')
        giant = "1" * 6000
        self.assertEqual(engine.minify_json_result("[ " + giant + " ]"), "[" + giant + "]")

    def test_rejects_malformed_or_nonstandard_json(self):
        for text in ("[ NaN ]", "{\"x\": Infinity }", "[ -Infinity ]", "[ 1 2 ]", "[ 1, ]",
                     "\u00a0 [ ]", "[0]\nextra", "{\"x\":\"a\tb\"}", "[0]"):
            with self.subTest(text=text):
                self.assertIsNone(engine.minify_json_result(text))


if __name__ == "__main__":
    unittest.main()
