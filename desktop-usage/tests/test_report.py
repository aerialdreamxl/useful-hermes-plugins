import importlib.util
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

spec = importlib.util.spec_from_file_location(
    'desktop_usage_api', Path(__file__).resolve().parents[1] / 'dashboard' / 'plugin_api.py'
)
assert spec is not None and spec.loader is not None
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)


class ReportTest(unittest.TestCase):
    def test_broken_leaderboards_do_not_prevent_route_loading(self):
        import sys

        original_spec = importlib.util.spec_from_file_location
        attempted = []

        def resolve(name, location, *args, **kwargs):
            if Path(location).name == 'leaderboards.py':
                attempted.append(name)
                raise RuntimeError('private fixture error')
            return original_spec(name, location, *args, **kwargs)

        with patch.dict(sys.modules):
            sys.modules.pop('desktop_usage_leaderboards', None)
            with patch.object(importlib.util, 'spec_from_file_location', side_effect=resolve):
                candidate = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(candidate)
                self.assertEqual(attempted, [])
                app = FastAPI()
                app.include_router(candidate.router)
                response = TestClient(app).get('/leaderboards')
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json(), {'detail': 'leaderboard data unavailable'})
                self.assertEqual(len(attempted), 1)

    def test_missing_private_label_helper_preserves_report_counts(self):
        from hermes_cli import config

        with tempfile.TemporaryDirectory(prefix='usage-unlabeled-') as folder:
            root = Path(folder)
            (root / 'config.yaml').write_text(
                'providers: {relay: {api: "https://relay.invalid"}}', encoding='utf-8')
            with sqlite3.connect(root / 'state.db') as db:
                db.executescript('''
                    CREATE TABLE sessions (id TEXT, started_at REAL);
                    CREATE TABLE messages (session_id TEXT, timestamp REAL);
                    CREATE TABLE session_model_usage (model TEXT, task TEXT, billing_base_url TEXT,
                        first_seen REAL, input_tokens INTEGER, output_tokens INTEGER,
                        cache_read_tokens INTEGER, cache_write_tokens INTEGER,
                        reasoning_tokens INTEGER, api_call_count INTEGER);
                    INSERT INTO session_model_usage VALUES
                        ('model', '', 'https://relay.invalid', 1730000000, 17, 2, 0, 0, 0, 4);
                ''')
            db.close()
            with patch.object(api, '_state_db_path', return_value=root / 'state.db'):
                self.assertEqual(api.get_report()['usageRows'][0][9], 'relay')
                with patch.dict(vars(config)):
                    del config._expand_env_vars
                    rows = api.get_report()['usageRows']
            self.assertEqual(rows, [['2024-10-27', 'model', '', 17, 2, 0, 0, 0, 4, None, '0']])

    def test_schema_unavailable_reports_503(self):
        with tempfile.TemporaryDirectory(prefix='desktop-usage-legacy-') as folder:
            path = Path(folder) / 'state.db'
            with sqlite3.connect(path) as db:
                db.execute('CREATE TABLE sessions (id TEXT, started_at REAL)')
            db.close()
            app = FastAPI()
            app.include_router(api.router)
            with patch.object(api, '_state_db_path', return_value=path):
                response = TestClient(app, raise_server_exceptions=False).get('/report')
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()['detail'], 'state.db usage schema unavailable')

    def test_invalid_dates_do_not_reach_report_rows(self):
        with tempfile.TemporaryDirectory(prefix='desktop-usage-dates-') as folder:
            path = Path(folder) / 'state.db'
            with sqlite3.connect(path) as db:
                db.executescript('''
                CREATE TABLE sessions (id TEXT, started_at REAL);
                CREATE TABLE messages (session_id TEXT, timestamp REAL);
                CREATE TABLE session_model_usage (
                    model TEXT, task TEXT, first_seen REAL, input_tokens INTEGER,
                    output_tokens INTEGER, cache_read_tokens INTEGER, cache_write_tokens INTEGER,
                    reasoning_tokens INTEGER, api_call_count INTEGER
                );
                INSERT INTO sessions VALUES ('valid', 1730000000), ('bad', -1e20);
                INSERT INTO messages VALUES ('valid', 1730000000), ('valid', 1e20), ('bad', 1730000000);
                INSERT INTO session_model_usage VALUES
                    ('valid', '', 1730000000, 17, 0, 0, 0, 0, 1),
                    ('bad', '', 1e20, 9, 0, 0, 0, 0, 1);
                ''')
            db.close()
            app = FastAPI()
            app.include_router(api.router)
            with patch.object(api, '_state_db_path', return_value=path):
                response = TestClient(app).get('/report')
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertEqual([row[1] for row in data['usageRows']], ['valid'])
            self.assertEqual(data['sessionRows'], [['2024-10-27', 1]])
            self.assertEqual(data['messageRows'], [['2024-10-27', 11, 1]])

    def test_named_routes_by_actual_base_url_without_sending_secrets(self):
        with tempfile.TemporaryDirectory(prefix='desktop-usage-') as folder:
            root = Path(folder)
            (root / 'config.yaml').write_text('''custom_providers:
  - name: Configured A
    base_url: https://relay.invalid/a/v1/
    api_key: fixture-secret
  - name: Ambiguous A
    base_url: https://relay.invalid/conflict
  - name: Ambiguous B
    base_url: https://relay.invalid/conflict/
providers:
  line-b:
    name: Configured B
    api: https://relay.invalid/b/v1
  second-b:
    name: Configured B
    api: https://relay.invalid/b2/v1
''', encoding='utf-8')
            with sqlite3.connect(root / 'state.db') as db:
                db.executescript('''
                CREATE TABLE sessions (id TEXT, started_at REAL);
                CREATE TABLE messages (session_id TEXT, timestamp REAL);
                CREATE TABLE session_model_usage (
                    model TEXT, task TEXT, billing_provider TEXT, billing_base_url TEXT, first_seen REAL,
                    input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER, cache_write_tokens INTEGER,
                    reasoning_tokens INTEGER, api_call_count INTEGER
                );
                INSERT INTO sessions VALUES ('s', 1730000000);
                INSERT INTO messages VALUES ('s', 1730000000);
                ''')
                db.executemany('''INSERT INTO session_model_usage VALUES
                    ('same-model', '', 'MISLEADING', ?, 1730000000, ?, 0, 0, 0, 0, 1)''', [
                        (' https://relay.invalid/a/v1 ', 10), ('https://relay.invalid/a/v1/', 1),
                        ('https://relay.invalid/b/v1', 20), ('https://relay.invalid/b2/v1', 25),
                        ('https://relay.invalid/conflict', 30), ('https://relay.invalid/none', 40),
                        ('', 50), ('https://relay.invalid/A/v1', 60)
                    ])
            db.close()
            app = FastAPI()
            app.include_router(api.router)
            before = (root / 'config.yaml').read_bytes()
            with patch.dict(os.environ, {'HERMES_HOME': folder}):
                response = TestClient(app).get('/report')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(before, (root / 'config.yaml').read_bytes())
            self.assertEqual(sorted(p.name for p in root.iterdir()), ['config.yaml', 'state.db'])
            for secret in ('fixture-secret', 'relay.invalid', 'MISLEADING'):
                self.assertNotIn(secret, response.text)
            rows = response.json()['usageRows']
            self.assertTrue(all(len(row) == 11 for row in rows), rows)
            self.assertCountEqual([(r[9], r[3]) for r in rows], [
                ('Configured A', 11), ('Configured B', 20), ('Configured B', 25),
                (None, 30), (None, 40), (None, 50), (None, 60)
            ])
            self.assertEqual(len({r[10] for r in rows}), 7)

            from hermes_constants import reset_hermes_home_override, set_hermes_home_override

            # A routed request must use both the DB and the config from its own profile.
            with tempfile.TemporaryDirectory(prefix='desktop-usage-process-') as process_home:
                (Path(process_home) / 'config.yaml').write_text(
                    'custom_providers: [{name: Wrong Profile, base_url: https://relay.invalid/a/v1}]',
                    encoding='utf-8'
                )
                with patch.dict(os.environ, {'HERMES_HOME': process_home}):
                    token = set_hermes_home_override(root)
                    try:
                        routed = TestClient(app).get('/report')
                    finally:
                        reset_hermes_home_override(token)
                self.assertEqual(routed.status_code, 200)
                self.assertEqual(routed.json(), response.json())


if __name__ == '__main__':
    unittest.main()
