"""tests/test_leaderboards.py — v0.5 leaderboards backend (contract-frozen).

Covers: norm/datetag port fidelity, merge rules, cache freshness/stale/refresh
paths (network mocked), endpoint response shape vs the frozen sample JSON,
parquet decoder on a real fixture, and local state.db aggregation.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# Register under the same name plugin_api uses so both refer to ONE module
# instance — patches on lb then also apply inside the endpoint.
lb = _load('desktop_usage_leaderboards', ROOT / 'dashboard' / 'leaderboards.py')
api = _load('desktop_usage_api_lb_test', ROOT / 'dashboard' / 'plugin_api.py')
assert api.lb is lb

SAMPLE = json.loads((ROOT / 'tests' / 'fixtures' / 'leaderboards.sample.json').read_text(encoding='utf-8'))
NOW = 1764400000.0
DAY = 86400.0


def _arena_row(name: str, rating: float = 1400.0, rank: int = 1, org: str | None = 'Org') -> dict:
    return {'model_name': name, 'organization': org, 'rating': rating,
            'rating_lower': rating - 5.0, 'rating_upper': rating + 5.0,
            'vote_count': 1000, 'rank': rank, 'category': 'overall',
            'leaderboard_publish_date': '2026-11-22'}


def _aa(name: str, index: float | None = 50.0, task: float | None = 1.0,
        creator: str = 'Creator') -> dict:
    return {'name': name, 'creator': creator, 'index': index, 'task': task,
            'blended': 2.0, 'input': 1.0, 'output': 5.0}


def _local(model: str, tokens: int = 100, calls: int = 2, routes: list | None = None) -> dict:
    return {'model': model, 'tokens': tokens, 'calls': calls,
            'routes': routes if routes is not None else [{'name': None, 'tokens': tokens, 'calls': calls}]}


def _cache_file(folder: str, arena_fetched: float, aa_fetched: float) -> Path:
    path = Path(folder) / 'leaderboards-cache.json'
    path.write_text(json.dumps({
        'version': 1,
        'arena': {'board': 'text', 'publishDate': '2026-11-22', 'fetchedAt': arena_fetched,
                  'source': 'hf-mirror.com', 'errors': [],
                  'rows': [_arena_row('Cached Model (High)', rating=1500.0)]},
        'aa': {'fetchedAt': aa_fetched, 'snapshotAt': '2026-11-29T07:24:31.032Z',
               'source': 'ghfast.top', 'errors': [],
               'models': [_aa('Cached Model (High)')]},
    }), encoding='utf-8')
    return path


class NormDateTagTest(unittest.TestCase):
    """Line-equivalence with killline_live.py:456-481 recipes."""

    def test_effort_extraction(self):
        self.assertEqual(lb.norm('Claude Opus 5.5 (High)'), ('claude opus 5.5', 'high'))
        self.assertEqual(lb.norm('GPT-6.2 Astra (Max)'), ('gpt 6.2 astra', 'max'))
        self.assertEqual(lb.norm('MiniMax M3 Pro (Thinking)'), ('minimax m3 pro', 'thinking'))
        self.assertEqual(lb.norm('Qwen4-Max'), ('qwen4 max', None))

    def test_default_fallback_stripped_and_inner_effort_found(self):
        self.assertEqual(lb.norm('Claude Opus 5.5 (High, Default Fallback)'),
                         ('claude opus 5.5', 'high'))
        self.assertEqual(lb.norm('Foo (Default Fallback)'), ('foo', None))

    def test_date_labels_removed(self):
        self.assertEqual(lb.norm('DeepSeek V4.1 Flash 0925'), ('deepseek v4.1 flash', None))
        self.assertEqual(lb.norm('Model X 20260101'), ('model x', None))
        self.assertEqual(lb.datetag('DeepSeek V4.1 Flash 0925'), '0925')
        self.assertEqual(lb.datetag('Model X 20260101'), '0101')
        self.assertIsNone(lb.datetag('Qwen4-Max'))
        self.assertIsNone(lb.datetag('Model X'))

    def test_punctuation_and_whitespace_folded(self):
        self.assertEqual(lb.norm('  Foo---Bar   Baz! '), ('foo bar baz', None))
        self.assertEqual(lb.norm('dots.v1.5'), ('dots.v1.5', None))


class MergeRulesTest(unittest.TestCase):
    def test_effort_cross_version_base_only_grades(self):
        arena = [_arena_row('Alpha One (High)', rating=1500.0, rank=1),
                 _arena_row('Beta Two 0925 (Max)', rating=1490.0, rank=2),
                 _arena_row('Gamma Three (High)', rating=1480.0, rank=3)]
        aa = [_aa('Alpha One (High)'),                # effort
              _aa('Beta Two 1002 (Max)'),             # cross-version (effort hit, dates differ)
              _aa('Gamma Three')]                     # base-only (no effort variant)
        points, stats = lb.build_points(arena, aa, [])
        self.assertEqual([p['match'] for p in points], ['effort', 'cross-version', 'base-only'])
        self.assertEqual(stats['joined'], 3)
        self.assertEqual(len(points), 3)
        self.assertTrue(all(p['aa'] is not None and p['arena'] is not None for p in points))

    def test_union_unmatched_aa_and_null_index_kept(self):
        arena = [_arena_row('Alpha One (High)')]
        aa = [_aa('Alpha One (High)'),
              _aa('Solo Index', index=40.0),
              _aa('Solo No Index', index=None, task=None)]   # must still be a point
        points, stats = lb.build_points(arena, aa, [])
        self.assertEqual(len(points), 3)                      # arena + 2 unmatched AA
        self.assertEqual(stats['joined'], 1)
        solo = points[1:]
        self.assertTrue(all(p['arena'] is None and p['match'] is None for p in solo))
        self.assertEqual(solo[1]['aa']['index'], None)
        keys = [p['key'] for p in points]
        self.assertEqual(len(set(keys)), len(keys))

    def test_local_join_best_quality_and_tie_break(self):
        arena = [_arena_row('Alpha One (High)', rating=1500.0, rank=1),
                 _arena_row('Alpha One (Low)', rating=1400.0, rank=2)]
        aa = [_aa('Alpha One (High)')]                        # joins arena[0]
        locals_ = [_local('alpha-one (high)', tokens=500, calls=9)]
        points, stats = lb.build_points(arena, aa, locals_)
        p0 = next(p for p in points if p['name'] == 'Alpha One (High)')
        p1 = next(p for p in points if p['name'] == 'Alpha One (Low)')
        self.assertEqual(p0['local']['match'], 'effort')      # effort beats base-only tie
        self.assertEqual(p0['local']['tokens'], 500)
        self.assertIsNone(p1['local'])
        self.assertEqual(stats['localMatched'], 1)
        # rating tie-break: same quality -> higher arena rating wins
        arena2 = [_arena_row('Beta Two', rating=1300.0, rank=1),
                  _arena_row('beta two', rating=1400.0, rank=2)]
        points2, _ = lb.build_points(arena2, [], [_local('BETA TWO')])
        hit = next(p for p in points2 if p['local'] is not None)
        self.assertEqual(hit['arena']['rating'], 1400.0)

    def test_local_unmatched_not_plotted_and_routes_merged(self):
        arena = [_arena_row('Alpha One (High)')]
        locals_ = [_local('Totally Unknown Model', tokens=42, calls=1),
                   _local('alpha one (high)', tokens=100, calls=2,
                          routes=[{'name': 'Line A', 'tokens': 60, 'calls': 1},
                                  {'name': None, 'tokens': 40, 'calls': 1}])]
        points, stats = lb.build_points(arena, [], locals_)
        self.assertEqual(len(points), 1)                      # unmatched adds no point
        self.assertEqual(stats['localModels'], 2)
        self.assertEqual(stats['localMatched'], 1)
        self.assertEqual(stats['localUnmatched'], 1)
        local = points[0]['local']
        self.assertEqual(local['tokens'], 100)
        self.assertEqual(local['routes'], [{'name': 'Line A', 'tokens': 60, 'calls': 1},
                                           {'name': None, 'tokens': 40, 'calls': 1}])

    def test_org_falls_back_to_aa_creator(self):
        arena = [_arena_row('Alpha One', org=None)]
        points, _ = lb.build_points(arena, [_aa('Alpha One', creator='AA Co')], [])
        self.assertEqual(points[0]['org'], 'AA Co')
        solo, _ = lb.build_points([], [_aa('Solo', creator='X')], [])
        self.assertEqual(solo[0]['org'], 'X')


class CachePathTest(unittest.TestCase):
    def test_fresh_cache_no_fetch_but_local_join_recomputed(self):
        with tempfile.TemporaryDirectory(prefix='lb-fresh-') as folder:
            path = _cache_file(folder, NOW - 100.0, NOW - 100.0)
            with patch.object(lb, 'fetch_arena', side_effect=AssertionError('must not fetch')), \
                 patch.object(lb, 'fetch_aa', side_effect=AssertionError('must not fetch')):
                resp = lb.build_response([_local('cached model (high)', tokens=7, calls=1)],
                                         cache_path=path, now=NOW)
            self.assertFalse(resp['arena']['stale'])
            self.assertFalse(resp['aa']['stale'])
            self.assertEqual(resp['points'][0]['local']['tokens'], 7)
            self.assertEqual(resp['stats']['localMatched'], 1)

    def test_expired_cache_refreshes_within_budget(self):
        with tempfile.TemporaryDirectory(prefix='lb-expired-') as folder:
            path = _cache_file(folder, NOW - DAY - 10, NOW - DAY - 10)
            seen_budgets = []

            def fake_arena(deadline, board='text'):
                seen_budgets.append(deadline - time.monotonic())
                return ([_arena_row('Fresh Model')], '2026-11-29', 'hf-mirror.com', [])

            def fake_aa(deadline):
                return ([_aa('Fresh Model')], '2026-11-29T12:00:00Z', 'ghfast.top', [])

            with patch.object(lb, 'fetch_arena', side_effect=fake_arena), \
                 patch.object(lb, 'fetch_aa', side_effect=fake_aa):
                resp = lb.build_response([], cache_path=path, now=NOW)
            self.assertAlmostEqual(seen_budgets[0], lb.REFRESH_BUDGET, delta=2.0)
            self.assertEqual(resp['arena']['publishDate'], '2026-11-29')
            self.assertEqual(resp['arena']['fetchedAt'], NOW)
            saved = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(saved['arena']['fetchedAt'], NOW)

    def test_refresh1_skips_freshness(self):
        with tempfile.TemporaryDirectory(prefix='lb-refresh-') as folder:
            path = _cache_file(folder, NOW - 100.0, NOW - 100.0)
            with patch.object(lb, 'fetch_arena',
                              return_value=([_arena_row('Newer')], '2026-11-29', 'hf-mirror.com', [])), \
                 patch.object(lb, 'fetch_aa',
                              return_value=([_aa('Newer')], None, 'artificialanalysis.ai', [])):
                resp = lb.build_response([], refresh=True, cache_path=path, now=NOW)
            self.assertEqual(resp['arena']['publishDate'], '2026-11-29')
            self.assertIsNone(resp['aa']['snapshotAt'])       # official API -> null

    def test_failed_refresh_returns_stale_cache_with_errors(self):
        with tempfile.TemporaryDirectory(prefix='lb-stale-') as folder:
            path = _cache_file(folder, NOW - DAY - 10, NOW - DAY - 10)
            with patch.object(lb, 'fetch_arena', return_value=(None, None, None, ['hf-mirror.com: boom'])), \
                 patch.object(lb, 'fetch_aa', return_value=(None, None, None, ['ghfast.top: boom'])):
                resp = lb.build_response([], cache_path=path, now=NOW)
            self.assertTrue(resp['arena']['stale'])
            self.assertEqual(resp['arena']['source'], 'stale-cache')
            self.assertEqual(resp['arena']['errors'], ['hf-mirror.com: boom'])
            self.assertTrue(resp['aa']['stale'])
            self.assertEqual(resp['arena']['publishDate'], '2026-11-22')   # old data kept
            # refresh=1 with failure + old cache: still 200-style stale, not 503
            with patch.object(lb, 'fetch_arena', return_value=(None, None, None, ['x'])), \
                 patch.object(lb, 'fetch_aa', return_value=(None, None, None, ['y'])):
                resp2 = lb.build_response([], refresh=True, cache_path=path, now=NOW)
            self.assertTrue(resp2['arena']['stale'])

    def test_no_cache_first_fetch_budget_and_total_failure_raises(self):
        with tempfile.TemporaryDirectory(prefix='lb-first-') as folder:
            path = Path(folder) / 'leaderboards-cache.json'
            seen = []

            def fake_arena(deadline, board='text'):
                seen.append(deadline - time.monotonic())
                return (None, None, None, ['a: down'])

            with patch.object(lb, 'fetch_arena', side_effect=fake_arena), \
                 patch.object(lb, 'fetch_aa', return_value=(None, None, None, ['b: down'])):
                with self.assertRaises(lb.LeaderboardsUnavailable):
                    lb.build_response([], cache_path=path, now=NOW)
            self.assertAlmostEqual(seen[0], lb.FIRST_FETCH_BUDGET, delta=2.0)
            self.assertFalse(path.exists())                   # nothing cached on total failure

    def test_partial_success_one_source_null(self):
        with tempfile.TemporaryDirectory(prefix='lb-partial-') as folder:
            path = Path(folder) / 'leaderboards-cache.json'
            with patch.object(lb, 'fetch_arena',
                              return_value=([_arena_row('Only Arena')], '2026-11-22', 'hf-mirror.com', [])), \
                 patch.object(lb, 'fetch_aa', return_value=(None, None, None, ['mirror down'])):
                resp = lb.build_response([], cache_path=path, now=NOW)
            self.assertIsNone(resp['aa'])
            self.assertEqual(resp['stats']['arenaCount'], 1)
            self.assertEqual(resp['stats']['aaCount'], 0)


class EndpointShapeTest(unittest.TestCase):
    """Endpoint output must have exactly the sample JSON's field sets."""

    def _client(self, folder: str, db_path: Path | None = None):
        app = FastAPI()
        app.include_router(api.router)
        return TestClient(app, raise_server_exceptions=False)

    def test_response_shape_matches_sample(self):
        with tempfile.TemporaryDirectory(prefix='lb-shape-') as folder:
            path = _cache_file(folder, time.time() - 100.0, time.time() - 100.0)
            app = FastAPI()
            app.include_router(api.router)
            with patch.object(api, '_state_db_path', side_effect=api.HTTPException(503, 'x')), \
                 patch.object(lb, 'default_cache_path', return_value=path), \
                 patch.object(lb, 'fetch_arena', side_effect=AssertionError('must not fetch')), \
                 patch.object(lb, 'fetch_aa', side_effect=AssertionError('must not fetch')):
                response = self._client(folder).get('/leaderboards')
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertEqual(set(data), set(SAMPLE))
            self.assertEqual(set(data['arena']), set(SAMPLE['arena']))
            self.assertEqual(set(data['aa']), set(SAMPLE['aa']))
            self.assertEqual(set(data['stats']), set(SAMPLE['stats']))
            point = data['points'][0]
            self.assertEqual(set(point), set(SAMPLE['points'][0]))
            self.assertEqual(set(point['arena']), set(SAMPLE['points'][0]['arena']))
            self.assertEqual(set(point['aa']), set(SAMPLE['points'][0]['aa']))

    def test_local_overlay_shape_and_route_names(self):
        with tempfile.TemporaryDirectory(prefix='lb-local-') as folder:
            root = Path(folder)
            (root / 'config.yaml').write_text(
                'custom_providers:\n  - name: My Line\n    base_url: https://relay.invalid/a/v1\n',
                encoding='utf-8')
            with sqlite3.connect(root / 'state.db') as db:
                db.executescript('''
                CREATE TABLE session_model_usage (
                    model TEXT, task TEXT, billing_base_url TEXT, first_seen REAL,
                    input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,
                    cache_write_tokens INTEGER, reasoning_tokens INTEGER, api_call_count INTEGER
                );
                INSERT INTO session_model_usage VALUES
                    ('cached model (high)', '', 'https://relay.invalid/a/v1', 1730000000, 10, 20, 30, 40, 999, 2),
                    ('cached model (high)', '', 'https://unknown.invalid/x', 1730000001, 1, 2, 3, 4, 999, 1);
                ''')
            db.close()
            cache = _cache_file(folder, time.time() - 100.0, time.time() - 100.0)
            app = FastAPI()
            app.include_router(api.router)
            with patch.object(api, '_state_db_path', return_value=root / 'state.db'), \
                 patch.object(lb, 'default_cache_path', return_value=cache), \
                 patch.object(lb, 'fetch_arena', side_effect=AssertionError('must not fetch')), \
                 patch.object(lb, 'fetch_aa', side_effect=AssertionError('must not fetch')):
                response = TestClient(app).get('/leaderboards')
            self.assertEqual(response.status_code, 200)
            data = response.json()
            local = data['points'][0]['local']
            self.assertEqual(set(local), set(SAMPLE['points'][0]['local']))
            self.assertEqual(set(local['routes'][0]), set(SAMPLE['points'][0]['local']['routes'][0]))
            self.assertEqual(local['tokens'], 110)            # four buckets, reasoning excluded
            self.assertEqual(local['calls'], 3)
            by_name = {r['name']: r for r in local['routes']}
            self.assertEqual(by_name['My Line'], {'name': 'My Line', 'tokens': 100, 'calls': 2})
            self.assertEqual(by_name[None]['tokens'], 10)
            self.assertEqual(data['stats']['localModels'], 1)
            self.assertEqual(data['stats']['localMatched'], 1)

    def test_total_failure_no_cache_503(self):
        with tempfile.TemporaryDirectory(prefix='lb-503-') as folder:
            app = FastAPI()
            app.include_router(api.router)
            with patch.object(api, '_state_db_path', side_effect=api.HTTPException(503, 'x')), \
                 patch.object(lb, 'default_cache_path', return_value=Path(folder) / 'nope.json'), \
                 patch.object(lb, 'fetch_arena', return_value=(None, None, None, ['a'])), \
                 patch.object(lb, 'fetch_aa', return_value=(None, None, None, ['b'])):
                response = TestClient(app, raise_server_exceptions=False).get('/leaderboards')
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json(), {'detail': 'leaderboard data unavailable'})

    def test_refresh_query_reaches_fetch(self):
        with tempfile.TemporaryDirectory(prefix='lb-q-') as folder:
            cache = _cache_file(folder, time.time() - 100.0, time.time() - 100.0)
            app = FastAPI()
            app.include_router(api.router)
            calls = []
            with patch.object(api, '_state_db_path', side_effect=api.HTTPException(503, 'x')), \
                 patch.object(lb, 'default_cache_path', return_value=cache), \
                 patch.object(lb, 'fetch_arena', side_effect=lambda d, board='text': calls.append(1) or
                              ([_arena_row('R')], '2026-11-29', 'hf-mirror.com', [])), \
                 patch.object(lb, 'fetch_aa', return_value=([_aa('R')], None, 'artificialanalysis.ai', [])):
                response = TestClient(app).get('/leaderboards?refresh=1')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(calls, [1])


class KeyAndErrorHygieneTest(unittest.TestCase):
    def test_key_never_in_errors_or_official_first(self):
        secret = 'SECRET-KEY-DO-NOT-LEAK'
        seen_headers = []

        def fake_get(url, deadline, headers=None):
            seen_headers.append((url, dict(headers or {})))
            if 'page=1' in url:
                return json.dumps({'data': [
                    {'name': 'Live One', 'evaluations': {'artificial_analysis_intelligence_index': 55.0},
                     'pricing': {'price_1m_input_tokens': 1.0, 'price_1m_output_tokens': 5.0},
                     'artificial_analysis_intelligence_index_cost': {'cost_per_task': {'total_cost': 0.7}},
                     'model_creator': {'name': 'LiveCo'}}]}).encode()
            return json.dumps({'data': []}).encode()          # empty page ends pagination

        with patch.dict(os.environ, {'AA_API_KEY': secret}), \
             patch.object(lb, 'http_get', side_effect=fake_get):
            models, snap, src, errs = lb.fetch_aa(time.monotonic() + 30)
        self.assertEqual(len(models), 1)
        self.assertIsNone(snap)
        self.assertEqual(src, 'artificialanalysis.ai')
        self.assertEqual(models[0]['blended'], 2.0)           # (3*1+5)/4
        self.assertEqual(seen_headers[0][1]['x-api-key'], secret)
        self.assertNotIn(secret, json.dumps(errs))
        # failing official chain must scrub the key from error strings
        def fail_get(url, deadline, headers=None):
            raise RuntimeError('HTTP 401 for ' + url + ' with ' + secret)
        with patch.dict(os.environ, {'AA_API_KEY': secret}), \
             patch.object(lb, 'http_get', side_effect=fail_get):
            models, snap, src, errs = lb.fetch_aa(time.monotonic() + 30)
        self.assertIsNone(models)
        blob = json.dumps(errs)
        self.assertNotIn(secret, blob)
        self.assertNotIn('https://', blob)

    def test_mirror_chain_order_and_budget_stop(self):
        hits = []

        def fake_get(url, deadline, headers=None):
            hits.append(url)
            if 'ghfast.top' in url:
                return json.dumps({'fetched_at': '2026-11-29T07:24:31.032Z',
                                   'models': [_aa('Mirror One')]}).encode()
            raise OSError('connection reset')

        with patch.dict(os.environ, {'AA_API_KEY': ''}), \
             patch.object(lb, 'http_get', side_effect=fake_get):
            models, snap, src, errs = lb.fetch_aa(time.monotonic() + 30)
        self.assertEqual(src, 'ghfast.top')
        self.assertEqual(snap, '2026-11-29T07:24:31.032Z')
        self.assertEqual(len(errs), 2)                        # jsdelivr + raw failed first
        self.assertNotIn('https://', json.dumps(errs))
        # exhausted budget stops the chain immediately
        with patch.dict(os.environ, {'AA_API_KEY': ''}):
            models, snap, src, errs = lb.fetch_aa(time.monotonic() - 1)
        self.assertIsNone(models)
        self.assertEqual(len(errs), 1)


class ParquetDecoderTest(unittest.TestCase):
    def test_real_fixture_decodes_to_current_board(self):
        fixture = ROOT / 'tests' / 'fixtures' / 'arena_text_sample.parquet'
        if not fixture.is_file():
            self.skipTest('parquet fixture not present')
        cols = lb.read_parquet_columns(fixture.read_bytes(), lb.ARENA_COLS)
        rows, pub = lb.arena_overall(cols)
        self.assertEqual(pub, '2026-11-22')
        self.assertEqual(len(rows), 427)
        self.assertEqual(rows[0]['model_name'], 'Gemini 4 Carbon (High)')
        self.assertEqual(int(rows[0]['rank']), 1)

    def test_arena_overall_filters_category_and_date(self):
        cols = {c: [] for c in lb.ARENA_COLS}
        def add(name, cat, date, rank):
            for c in lb.ARENA_COLS:
                cols[c].append({'model_name': name, 'category': cat,
                                'leaderboard_publish_date': date, 'rank': rank}.get(c))
        add('old', 'overall', '2026-11-15', 1)
        add('coding-new', 'coding', '2026-11-22', 1)
        add('new-b', 'overall', '2026-11-22', 2)
        add('new-a', 'overall', '2026-11-22', 1)
        rows, pub = lb.arena_overall(cols)
        self.assertEqual(pub, '2026-11-22')
        self.assertEqual([r['model_name'] for r in rows], ['new-a', 'new-b'])


class LocalAggregationTest(unittest.TestCase):
    def test_all_history_four_buckets_no_day_grouping(self):
        with tempfile.TemporaryDirectory(prefix='lb-agg-') as folder:
            db_path = Path(folder) / 'state.db'
            with sqlite3.connect(db_path) as db:
                db.executescript('''
                CREATE TABLE session_model_usage (
                    model TEXT, task TEXT, billing_base_url TEXT, first_seen REAL,
                    input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER,
                    cache_write_tokens INTEGER, reasoning_tokens INTEGER, api_call_count INTEGER
                );
                INSERT INTO session_model_usage VALUES
                    ('m1', '', 'https://a.invalid', 1700000000, 1, 2, 3, 4, 500, 1),
                    ('m1', 'sub', 'https://a.invalid', 1730000000, 10, 0, 0, 0, 500, 2),
                    ('m2', '', NULL, 1730000000, 5, 5, 0, 0, 0, 3);
                ''')
            db.close()
            con = sqlite3.connect(db_path.resolve().as_uri() + '?mode=ro', uri=True)
            con.execute('PRAGMA query_only = ON')
            models = lb.aggregate_local_models(con, {'https://a.invalid': 'Line A'}, api._normalize_url)
            con.close()
            by_model = {m['model']: m for m in models}
            self.assertEqual(by_model['m1']['tokens'], 20)    # 1+2+3+4+10, reasoning excluded
            self.assertEqual(by_model['m1']['calls'], 3)
            self.assertEqual(by_model['m1']['routes'], [{'name': 'Line A', 'tokens': 20, 'calls': 3}])
            self.assertEqual(by_model['m2']['routes'][0]['name'], None)


if __name__ == '__main__':
    unittest.main()
