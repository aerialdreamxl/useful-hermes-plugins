"""Offline regressions for automatic prefetch consent and vector channel isolation."""

from dataclasses import replace
import unittest
from unittest.mock import patch

from test_mirror_fixes import provider, Settings


class _FakeEmbedder:
    def __init__(self):
        self.queries = []

    def embed_one(self, text, *, text_type):
        self.queries.append((text_type, text))
        return [1.0, 0.0, 0.0, 0.0]


class PrefetchConsentTest(unittest.TestCase):
    def setUp(self):
        self.p = provider.MinimemProvider()
        self.p._ready = True
        self.p._embedder = _FakeEmbedder()
        self.p._store = provider.Store(':memory:')
        self.addCleanup(self.p._store.close)
        self.p._store.add('project lighthouse', 'fact', b'', '', 0)

    def _set_backend(self, backend, setting=None, *, legacy=False):
        config = provider.config_mod
        subtree = 'config' if legacy else 'settings'
        values = {'embedding_backend': backend, 'embedding_api_key': 'fake-key'}
        if setting is not None:
            values['allow_remote_prefetch'] = setting
        raw = {'plugins': {'entries': {'hermes-minimem': {subtree: values}}}}
        with patch.object(config, '_load_config', return_value=raw):
            self.p._settings = config.load_settings()
        self.p._load_index()

    def _prefetch(self):
        p = self.p
        query = 'project lighthouse'
        p.sync_turn(query, 'ignored', session_id='test')
        # Drain exactly one worker pass synchronously, without sleeping or spawning a thread.
        with patch.object(p._prefetch_stop, 'is_set', side_effect=lambda: not p._prefetch_queue):
            p._prefetch_loop()
        self.assertIn('project lighthouse', p.prefetch(query, session_id='test'))
        return p._embedder.queries

    def test_openai_default_prefetch_is_lexical(self):
        self._set_backend('openai')
        self.assertEqual(self._prefetch(), [])

    def test_dashscope_default_prefetch_is_lexical(self):
        self._set_backend('dashscope')
        self.assertEqual(self._prefetch(), [])

    def test_only_canonical_boolean_true_grants_consent(self):
        for value, legacy in ((False, False), ('true', False), (1, False), (True, True)):
            with self.subTest(value=value, legacy=legacy):
                self._set_backend('openai', value, legacy=legacy)
                self.p._embedder.queries.clear()
                self.assertEqual(self._prefetch(), [])

    def test_explicit_consent_enables_remote_prefetch(self):
        self._set_backend('openai', True)
        self.assertEqual(self._prefetch(), [('query', 'project lighthouse')])

    def test_local_prefetch_still_embeds(self):
        self._set_backend('local')
        self.assertEqual(self._prefetch(), [('query', 'project lighthouse')])

    def test_explicit_recall_is_unaffected(self):
        self._set_backend('openai')
        self.assertTrue(self.p.recall('project lighthouse'))
        self.assertEqual(self.p._embedder.queries, [('query', 'project lighthouse')])


class VectorChannelsTest(unittest.TestCase):
    def setUp(self):
        self.p = provider.MinimemProvider()
        self.p._ready = True
        self.store = self.p._store = provider.Store(':memory:')
        self.addCleanup(self.store.close)
        self.p._settings = Settings(
            base_url='', model='dense-model', dim=4, sparse_mode='model', api_key=None,
            backend='local', output_type='dense&sparse', local_sparse_model='sparse-model',
        )

    def _row(self, mem_id, *, model='dense-model', sparse_model='sparse-model', backend='local'):
        return self.store.add(
            mem_id, 'fact', b'\x01\x02\x03\x04', model, 4, mem_id=mem_id,
            sparse=[(1, 0.25)], sparse_model=sparse_model, backend=backend,
            output_type='dense&sparse',
        )

    def _stale_ids(self, *, dense=True, sparse=True):
        kwargs = dict(backend='local', wants_dense=dense, wants_model_sparse=sparse,
                      sparse_model='sparse-model')
        ids = self.store.stale_ids('dense-model', 4, **kwargs)
        self.assertEqual(self.store.count_stale('dense-model', 4, **kwargs), len(ids))
        return ids

    def _reembed(self, output_type, *, dense, sparse, every=False):
        self.p._settings = replace(self.p._settings, output_type=output_type)
        if output_type == 'dense':
            self.p._settings = replace(self.p._settings, sparse_mode='bm25')
        result = provider.EmbeddingResult(dense=dense, sparse=sparse)

        class Embedder:
            def embed(self, texts, *, text_type):
                return [result for _ in texts]

        self.p._embedder = Embedder()
        return self.p.reembed_all(every=every)

    def test_either_active_channel_can_make_a_hybrid_row_stale(self):
        self._row('current')
        self._row('old-dense', model='old')
        self._row('old-sparse', sparse_model='old')
        self._row('old-both', backend='openai')
        self.assertEqual(self._stale_ids(), ['old-dense', 'old-sparse', 'old-both'])
        self.assertEqual(self._stale_ids(sparse=False), ['old-dense', 'old-both'])
        self.assertEqual(self._stale_ids(dense=False), ['old-sparse', 'old-both'])

    def test_missing_sparse_metadata_is_stale_even_if_blob_exists(self):
        self._row('missing-model', sparse_model=None)
        self._row('missing-backend')
        with self.store.transaction() as conn:
            conn.execute("UPDATE mem SET sparse_backend=NULL WHERE id='missing-backend'")
        self.assertEqual(self._stale_ids(dense=False), ['missing-model', 'missing-backend'])

    def test_no_requested_channels_means_no_stale_rows(self):
        self._row('row')
        self.assertEqual(self._stale_ids(dense=False, sparse=False), [])

    def test_sparse_only_reembed_never_relabels_the_dense_space(self):
        mem_id = self._row('row', backend='openai')
        before = self.store.get(mem_id)
        summary = self._reembed('sparse', dense=None, sparse=[(3, 0.5)])
        self.assertEqual((summary['total'], summary['updated'], summary['errors']), (1, 1, 0))
        after = self.store.get(mem_id)
        for key in ('vec', 'vec_model', 'vec_dim', 'vec_backend'):
            self.assertEqual(after[key], before[key], key)
        self.assertEqual((after['sparse'], after['sparse_model'], after['sparse_backend']),
                         ([(3, 0.5)], 'sparse-model', 'local'))
        self.assertEqual(self._stale_ids(), [mem_id])

    def test_dense_only_reembed_never_changes_the_sparse_space(self):
        mem_id = self._row('row', backend='openai')
        before = self.store.get(mem_id)
        summary = self._reembed('dense', dense=[1.0, 0.0, 0.0, 0.0], sparse=[(3, 0.5)])
        self.assertEqual((summary['total'], summary['updated'], summary['errors']), (1, 1, 0))
        after = self.store.get(mem_id)
        for key in ('sparse_json', 'sparse_model', 'sparse_backend'):
            self.assertEqual(after[key], before[key], key)
        self.assertNotEqual(after['vec'], before['vec'])
        self.assertEqual((after['vec_model'], after['vec_dim'], after['vec_backend']),
                         ('dense-model', 4, 'local'))
        self.assertEqual(self._stale_ids(), [mem_id])

    def test_sparse_only_reembed_ignores_unrequested_dense_payload(self):
        mem_id = self._row('row', model='old-dense-model', backend='openai')
        before = self.store.get(mem_id)
        self._reembed('sparse', dense=[1.0, 0.0, 0.0, 0.0], sparse=[(3, 0.5)])
        after = self.store.get(mem_id)
        for key in ('vec', 'vec_model', 'vec_dim', 'vec_backend'):
            self.assertEqual(after[key], before[key], key)

    def test_hybrid_reembed_repairs_rows_with_one_stale_channel(self):
        self._row('old-dense', model='old')
        self._row('old-sparse', sparse_model='old')
        summary = self._reembed('dense&sparse', dense=[1.0, 0.0, 0.0, 0.0], sparse=[])
        self.assertEqual((summary['total'], summary['updated'], summary['errors']), (2, 2, 0))
        self.assertEqual(self._stale_ids(), [])
