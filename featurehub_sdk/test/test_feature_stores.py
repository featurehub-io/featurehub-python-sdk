import asyncio
import json
import os
import tempfile
import time
import unittest
from unittest import TestCase
from unittest.mock import MagicMock, patch

import fakeredis

from featurehub_sdk.feature_snapshot import features_sha
from featurehub_sdk.feature_store import FeatureStoreRefusedError, FeatureStoreTarget, SOURCE_FEATUREHUB, \
    SOURCE_REDIS_STORE, PLACEHOLDER_ENVIRONMENT_ID
from featurehub_sdk.featurehub_config import FeatureHubConfig
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from featurehub_sdk.redis_store import RedisFeatureStore
from featurehub_sdk.yaml_store import LocalYamlFeatureStore, LocalYamlValueInterceptor, feature_id, resolve_filename

KEY = 'default/a1b2c3/ling*orm'


def _feature(fid, key, version, value):
    return {'id': fid, 'key': key, 'l': False, 'version': version, 'type': 'STRING', 'value': value}


class TargetTest(TestCase):
    # feature-store.yaml environment_id_vectors
    def test_environment_ids(self):
        for api_key, env in (('default/a1b2c3/key*secret', 'a1b2c3'), ('a1b2c3/key', 'a1b2c3'),
                             ('nonsense', PLACEHOLDER_ENVIRONMENT_ID), (None, PLACEHOLDER_ENVIRONMENT_ID)):
            self.assertEqual(FeatureStoreTarget(None, api_key=api_key).environment_id, env)

    def test_feature_url(self):
        self.assertEqual(FeatureStoreTarget(None, 'https://edge/', KEY).feature_url, f'https://edge/features/{KEY}')
        self.assertEqual(FeatureStoreTarget(None, features_url='https://my.app/f').feature_url, 'https://my.app/f')


class RawUpdateTest(TestCase):
    def test_every_change_is_published_with_its_source(self):
        repo = FeatureHubRepository()
        updates = []
        repo.register_raw_update_listener(updates.append)
        repo.notify('features', [_feature('f1', 'ling', 1, 'a')])
        repo.notify('feature', _feature('f1', 'ling', 2, 'b'), SOURCE_REDIS_STORE)
        repo.notify('delete_feature', {'id': 'f1', 'key': 'ling'})
        repo.notify('features', 'not a list')
        self.assertEqual([type(u).__name__ for u in updates], ['FeaturesReceived', 'FeatureReceived', 'FeatureDeleted'])
        self.assertEqual([u.source for u in updates], [SOURCE_FEATUREHUB, SOURCE_REDIS_STORE, SOURCE_FEATUREHUB])


class RedisStoreTest(TestCase):
    def setUp(self):
        self.redis = fakeredis.FakeRedis()
        self.repo = FeatureHubRepository()
        self.target = FeatureStoreTarget(self.repo, 'http://edge/', KEY)

    def _store(self, **kwargs):
        store = RedisFeatureStore(self.redis, **kwargs)
        asyncio.run(store.attach(self.target))
        self.addCleanup(store.close)
        return store

    def _stored(self):
        return json.loads(self.redis.get('featurehub_a1b2c3'))

    # feature-store.yaml redis-refuses
    def test_refuses_without_a_key_or_with_a_server_evaluated_key(self):
        for target in (FeatureStoreTarget(self.repo), FeatureStoreTarget(self.repo, 'http://edge/', 'default/a1b2c3/k')):
            store = RedisFeatureStore(self.redis)
            with self.assertRaises(FeatureStoreRefusedError):
                asyncio.run(store.attach(target))
            self.assertFalse(store.connected)

    # feature-store.yaml stored-features-first
    def test_loads_what_is_stored(self):
        features = [_feature('f1', 'kwong-pastry', 3, 'mango')]
        self.redis.set('featurehub_a1b2c3', json.dumps(features))
        self.redis.set('featurehub_a1b2c3_sha', features_sha(features))
        store = self._store()
        self.assertTrue(store.connected)
        self.assertTrue(self.repo.is_ready())
        self.assertEqual(self.repo.feature('kwong-pastry').get_string, 'mango')

    # feature-store.yaml own-source-ignored and redis-sha-compatible
    def test_writes_featurehubs_features_but_not_its_own(self):
        store = self._store()
        self.redis.set('featurehub_a1b2c3_sha', 'not written by us')
        self.repo.notify('features', [_feature('f9', 'x', 1, 'y')], SOURCE_REDIS_STORE)
        store.flush()
        self.assertIsNone(self.redis.get('featurehub_a1b2c3'))

        features = [_feature('f1', 'ling', 2, 'a'), _feature('f2', 'orm', 1, 'b')]
        self.redis.delete('featurehub_a1b2c3_sha')
        self.repo.notify('features', features)
        store.flush()
        self.assertEqual(self._stored(), features)
        self.assertEqual(self.redis.get('featurehub_a1b2c3_sha').decode(),
                         '90efe21f27585227b23a9782d8aabd8b5139cda839df1a0b8b60fe4c6673c9fd')

        self.repo.notify('feature', _feature('f2', 'orm', 2, 'c'))
        self.repo.notify('feature', _feature('f2', 'orm', 1, 'old'))  # not newer than what is stored
        store.flush()
        self.assertEqual({f['id']: f['value'] for f in self._stored()}, {'f1': 'a', 'f2': 'c'})

        self.repo.notify('delete_feature', {'id': 'f1', 'key': 'ling'})
        store.flush()
        self.assertEqual([f['id'] for f in self._stored()], ['f2'])

    # feature-store.yaml redis-merge
    def test_a_write_after_another_process_wrote_keeps_the_higher_versions(self):
        store = self._store()
        self.repo.notify('features', [_feature('f1', 'ling', 1, 'a'), _feature('f2', 'orm', 1, 'b')])
        store.flush()
        theirs = [_feature('f1', 'ling', 5, 'theirs'), _feature('f2', 'orm', 1, 'b')]
        self.redis.set('featurehub_a1b2c3', json.dumps(theirs))
        self.redis.set('featurehub_a1b2c3_sha', features_sha(theirs))
        store._write([_feature('f1', 'ling', 2, 'ours'), _feature('f2', 'orm', 3, 'ours')])
        self.assertEqual({f['id']: (f['version'], f['value']) for f in self._stored()},
                         {'f1': (5, 'theirs'), 'f2': (3, 'ours')})

    # feature-store.yaml redis-removals
    def test_removals_reach_redis(self):
        store = self._store()
        self.repo.notify('features', [_feature('f1', 'ling', 1, 'a'), _feature('f2', 'orm', 1, 'b')])
        store.flush()
        # another process adds f3: this one never saw it, so a full set leaving it out keeps it
        theirs = self._stored() + [_feature('f3', 'fwend', 1, 'abu chicken kwong')]
        self.redis.set('featurehub_a1b2c3', json.dumps(theirs))
        self.redis.set('featurehub_a1b2c3_sha', features_sha(theirs))
        # a full set that only leaves out f2 (no version changes) removes it
        self.repo.notify('features', [_feature('f1', 'ling', 1, 'a')])
        store.flush()
        self.assertEqual(sorted(f['id'] for f in self._stored()), ['f1', 'f3'])

        # a deletion removes the feature by id even though another process wrote first, and leaves a feature made
        # again with the same key (a new id)
        theirs = self._stored() + [_feature('f4', 'ling', 1, 'made again')]
        self.redis.set('featurehub_a1b2c3', json.dumps(theirs))
        self.redis.set('featurehub_a1b2c3_sha', features_sha(theirs))
        self.repo.notify('delete_feature', {'id': 'f1', 'key': 'ling'})
        store.flush()
        self.assertEqual(sorted(f['id'] for f in self._stored()), ['f3', 'f4'])
        self.assertEqual(self.redis.get('featurehub_a1b2c3_sha').decode(), features_sha(self._stored()))

    def test_refresh_loads_other_processes_writes(self):
        store = self._store()
        theirs = [_feature('f1', 'kwong-pastry', 4, 'durian')]
        self.redis.set('featurehub_a1b2c3', json.dumps(theirs))
        self.redis.set('featurehub_a1b2c3_sha', features_sha(theirs))
        store.refresh()
        self.assertEqual(self.repo.feature('kwong-pastry').get_string, 'durian')

    def test_a_config_attaches_and_closes_its_stores(self):
        store = MagicMock()
        store.attach.return_value = None

        async def attach(target):
            store.target = target
        store.attach.side_effect = attach
        config = FeatureHubConfig('http://edge/', [KEY], edge_provider=lambda r, k, u: MagicMock()).add_store(store)
        with patch.object(config.get_or_create_edge_service(), 'poll', new=MagicMock(return_value=asyncio.sleep(0))):
            asyncio.run(config.init())
        self.assertEqual(store.target.environment_id, 'a1b2c3')
        config.close()
        store.close.assert_called_once_with()


class YamlTest(TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.file = os.path.join(self.dir.name, 'features.yaml')
        self._write('''flagValues:
  kwong-pastry: mango
  keep-silent: true
  always-wonder: 42
  fwend: 1.0
  ling-orm: {shop: "omu&co"}
  chago: ~
  uni: "False"
''')

    def _write(self, text):
        with open(self.file, 'w', encoding='utf-8') as f:
            f.write(text)

    # feature-store.yaml yaml.store.id_vectors
    def test_ids(self):
        self.assertEqual(feature_id('my-feature'), 'fe6e9d24')
        self.assertEqual(feature_id('alpha'), '8ed3f6ad')
        self.assertEqual(feature_id('kwong-pastry'), '51a62218')

    def test_filename(self):
        with patch.dict(os.environ, {'FEATUREHUB_LOCAL_YAML': '  tofu.yaml '}, clear=True):
            self.assertEqual(resolve_filename(), 'tofu.yaml')
            self.assertEqual(resolve_filename('juad.yaml'), 'juad.yaml')
        with patch.dict(os.environ, {'FEATUREHUB_LOCAL_YAML': ' '}, clear=True):
            self.assertEqual(resolve_filename(), 'featurehub-features.yaml')

    def test_the_store_creates_a_feature_per_entry(self):
        repo = FeatureHubRepository()
        asyncio.run(LocalYamlFeatureStore(self.file).attach(FeatureStoreTarget(repo, api_key=KEY)))
        self.assertTrue(repo.is_ready())
        self.assertEqual(repo.feature('kwong-pastry').get_string, 'mango')
        self.assertTrue(repo.feature('keep-silent').get_flag)
        self.assertEqual(repo.feature('always-wonder').get_number, 42)
        self.assertEqual(repo.feature('ling-orm').get_raw_json, '{"shop": "omu&co"}')
        self.assertFalse(repo.feature('uni').get_flag)
        self.assertEqual(repo.feature('fwend').get_number, 1)
        chago = repo.feature('chago')
        self.assertTrue(chago.exists)
        self.assertIsNone(chago.get_string)
        state = repo.feature('kwong-pastry').internal_feature_state
        self.assertEqual((state['id'], state['version'], state['environmentId']), ('51a62218', 0, 'a1b2c3'))

    def test_a_missing_or_malformed_file_gives_no_features(self):
        for text in ('flagValues: [1, 2]', 'chago: 1', ': : :'):
            self._write(text)
            repo = FeatureHubRepository()
            with self.assertLogs('featurehub_sdk'):
                asyncio.run(LocalYamlFeatureStore(self.file).attach(FeatureStoreTarget(repo)))
            self.assertFalse(repo.is_ready())

    # feature-store.yaml yaml-pairing
    def test_the_store_and_interceptor_together(self):
        repo = FeatureHubRepository()
        interceptor = LocalYamlValueInterceptor(self.file, watch_for_changes=True, check_interval=0)
        repo.register_interceptor(interceptor)
        asyncio.run(LocalYamlFeatureStore(self.file).attach(FeatureStoreTarget(repo, api_key=KEY)))
        self.assertEqual(repo.feature('kwong-pastry').get_string, 'mango')

        time.sleep(0.01)
        self._write('flagValues:\n  kwong-pastry: durian\n  keep-silent: "TRUE"\n  always-wonder: "99"\n')
        os.utime(self.file, ns=(time.time_ns(), time.time_ns() + 10_000_000))
        self.assertEqual(repo.feature('kwong-pastry').get_string, 'durian')
        self.assertTrue(repo.feature('keep-silent').get_flag)
        self.assertEqual(repo.feature('always-wonder').get_number, 99)

        # FeatureHub's features replace the store's: flags only in the file are gone, the interceptor still overrides
        repo.notify('features', [{'id': 'fh-1', 'key': 'kwong-pastry', 'l': True, 'version': 3, 'type': 'STRING',
                                  'value': 'char-siu'}])
        self.assertFalse(repo.feature('keep-silent').exists)
        self.assertIsNone(repo.feature('keep-silent').get_flag)
        self.assertEqual(repo.feature('kwong-pastry').get_string, 'durian')  # locked, but overridden

    def test_an_interceptor_can_leave_locked_features_alone(self):
        repo = FeatureHubRepository()
        repo.register_interceptor(LocalYamlValueInterceptor(self.file), allow_lock_override=False)
        repo.notify('features', [{'id': 'fh-1', 'key': 'kwong-pastry', 'l': True, 'version': 3, 'type': 'STRING',
                                  'value': 'char-siu'},
                                 {'id': 'fh-2', 'key': 'always-wonder', 'l': False, 'version': 3, 'type': 'NUMBER',
                                  'value': 1}])
        self.assertEqual(repo.feature('kwong-pastry').get_string, 'char-siu')
        self.assertEqual(repo.feature('always-wonder').get_number, 42)
        # an interceptor matching a key with no feature creates nothing (feature-store.yaml interceptor-unknown-key)
        self.assertIsNone(repo.feature('keep-silent').get_flag)


if __name__ == '__main__':
    unittest.main()
