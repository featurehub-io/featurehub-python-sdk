# featurehub-sdk-docs feature-store.yaml 1.4.0 read_only: each test names the conformance check it is for
import asyncio
import json
import os
import tempfile
import time
from unittest import TestCase
from unittest.mock import patch

import fakeredis
import redis

from featurehub_sdk.feature_snapshot import features_sha
from featurehub_sdk.featurehub_config import FeatureHubConfig, FeatureHubNotReadyError
from featurehub_sdk.redis_store import RedisFeatureStore
from featurehub_sdk.yaml_store import LocalYamlFeatureStore

KEY = 'default/a1b2c3/ling*orm'
FEATURES = 'featurehub_a1b2c3'
SHA = 'featurehub_a1b2c3_sha'


def _f(fid, version=1, value='mango', **kwargs):
    return {'id': fid, 'key': f'{fid}-key', 'l': False, 'version': version, 'type': 'STRING', 'value': value, **kwargs}


# a Redis that only allows reading, and can be down
class _ReadOnlyRedis(fakeredis.FakeRedis):
    down = False

    def execute_command(self, *args, **options):
        if self.down:
            raise redis.ConnectionError('no juad today')
        if args[0] not in ('GET', 'MGET'):
            raise AssertionError(f'{args[0]} is not only reading')
        return super().execute_command(*args, **options)

    def pipeline(self, *args, **kwargs):
        raise AssertionError('a pipeline is not only reading')


class ReadOnlyTest(TestCase):
    def setUp(self):
        server = fakeredis.FakeServer()
        self.redis = _ReadOnlyRedis(server=server)
        self.other = fakeredis.FakeRedis(server=server)  # the process that keeps it up to date
        env = patch.dict(os.environ, {'FEATUREHUB_EDGE_URL': 'http://edge.example/',
                                      'FEATUREHUB_SERVER_API_KEY': 'default/fiona/server',
                                      'FEATUREHUB_CONNECT_TYPE': 'nonsense', 'FEATUREHUB_CONNECT_INTERVAL': '1'})
        env.start()
        self.addCleanup(env.stop)
        http = patch('urllib3.PoolManager', side_effect=AssertionError('no requests'))
        http.start()
        self.addCleanup(http.stop)

    def _config(self, refresh_interval=0.02, **kwargs):
        config = FeatureHubConfig.read_only(RedisFeatureStore(self.redis, refresh_interval=refresh_interval),
                                            **{'api_key': KEY, **kwargs})
        self.addCleanup(config.close)
        return config

    def _others_write(self, *features):
        self.other.mset({FEATURES: json.dumps(features), SHA: features_sha(features)})

    def _eventually(self, check):
        deadline = time.monotonic() + 5
        while not check() and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertTrue(check())

    @staticmethod
    def _held(config):
        return sorted(f"{f['id']}:{f['version']}" for f in config.repository().extract_feature_state())

    def test_loads(self):  # read-only-loads
        self._others_write(_f('ling', strategies=[{'id': 's1', 'value': 'durian', 'attributes': [
            {'fieldName': 'userkey', 'type': 'STRING', 'conditional': 'EQUALS', 'values': ['kornaphat']}]}]))
        with patch.dict(os.environ, {'FEATUREHUB_CLIENT_API_KEY': KEY}):
            config = self._config(api_key=None)
        asyncio.run(config.init(wait_for_ready=1))
        self.assertTrue(config.is_read_only)
        self.assertEqual(config.new_context().user_key('kornaphat').build_sync().feature('ling-key').get_string,
                         'durian')
        self.assertEqual(asyncio.run(config.new_context().user_key('sirilak').build()).feature('ling-key').get_string,
                         'mango')

    def test_a_stored_set_without_features_is_ready(self):
        self._others_write()
        config = self._config()
        asyncio.run(config.init(wait_for_ready=1))
        self.assertEqual(self._held(config), [])

    def test_refreshes(self):  # read-only-refreshes
        self._others_write(_f('ling'), _f('orm'))
        config = self._config()
        asyncio.run(config.init())
        updates = []
        config.repository().register_raw_update_listener(updates.append)
        time.sleep(0.1)
        self.assertEqual(updates, [])
        self._others_write(_f('ling', 2), _f('fiona'))
        self._eventually(lambda: self._held(config) == ['fiona:1', 'ling:2'])
        time.sleep(0.1)
        self.assertEqual(len(updates), 1)

    def test_the_default_interval(self):  # read-only-refreshes
        for given, interval in ((None, 5), (300.0, 300), (60, 60)):
            config = self._config(refresh_interval=given)
            asyncio.run(config.init())
            self.assertEqual(config._read_only_store._refresh_interval, interval)
        self.assertEqual(RedisFeatureStore(self.redis)._refresh_interval, 300)

    def test_never_writes(self):  # read-only-never-writes (_ReadOnlyRedis allows nothing else)
        config = self._config()
        with self.assertNoLogs('featurehub_sdk', level='ERROR'):
            asyncio.run(config.init())
            for update in (('features', [_f('ling')]), ('feature', _f('orm')),
                           ('delete_feature', {'id': 'ling', 'key': 'ling-key'})):
                config.repository().notify(*update)
            time.sleep(0.1)
            config.close()
        self.assertEqual(self.other.keys(), [])

    def test_late(self):  # read-only-late
        for down in (False, True):
            with self.subTest(down=down):
                self.other.flushall()
                self.redis.down = down
                config = self._config()
                with self.assertRaisesRegex(FeatureHubNotReadyError, 'still looking'):
                    asyncio.run(config.init(wait_for_ready=0.05))
                self.assertFalse(config.repository().is_ready())
                self.redis.down = False
                self._others_write(_f('ling'))
                thread = config._read_only_store._thread
                asyncio.run(config.init(wait_for_ready=5))  # trying again does not attach the store again
                self.assertIs(config._read_only_store._thread, thread)
                self.assertEqual(self._held(config), ['ling:1'])
                self.assertTrue(config._read_only_store.connected)
                config.close()

    def test_keeps(self):  # read-only-keeps
        self._others_write(_f('ling'))
        config = self._config()
        asyncio.run(config.init(wait_for_ready=1))
        listener = []
        config.register_connection_failed_listener(lambda: listener.append(1))

        def unreadable(text):
            return lambda: self.other.mset({FEATURES: text, SHA: 'tofu'})
        for version, problem in enumerate((
                lambda: setattr(self.redis, 'down', True), self.other.flushall, lambda: self.other.delete(FEATURES),
                unreadable('null'), unreadable('{'), unreadable('{}'), unreadable(b'\xff')), 1):
            problem()
            time.sleep(0.08)
            self.assertEqual(self._held(config), [f'ling:{version}'])
            self.assertTrue(config.repository().is_ready())
            self.redis.down = False
            self._others_write(_f('ling', version + 1))
            self._eventually(lambda: self._held(config) == [f'ling:{version + 1}'])
        self.assertEqual(listener, [])

    def test_a_sha_whose_features_are_missing_is_read_again(self):  # read-only-keeps
        self._others_write(_f('ling'))
        config = self._config(refresh_interval=60)
        asyncio.run(config.init(wait_for_ready=1))
        self._others_write(_f('ling', 2))
        found = self.other.getdel(FEATURES)
        config._read_only_store.refresh()
        self.assertEqual(self._held(config), ['ling:1'])
        self.other.set(FEATURES, found)
        config._read_only_store.refresh()
        self.assertEqual(self._held(config), ['ling:2'])

    def test_the_shared_store_is_attached_last(self):
        self._others_write(_f('ling'))
        with tempfile.TemporaryDirectory() as directory:
            file = os.path.join(directory, 'char-siu.yaml')
            with open(file, 'w') as f:
                f.write('flagValues: {uni: true}')
            config = self._config().add_store(LocalYamlFeatureStore(file))
            asyncio.run(config.init(wait_for_ready=1))
            self.assertEqual(self._held(config), ['ling:1'])

    def test_a_connection_can_not_be_chosen(self):
        self._others_write(_f('ling'))
        config = self._config()
        with self.assertLogs('featurehub_sdk', level='WARNING'):
            config.use_polling_edge_service()
            config.edge_service_provider(lambda *args: self.fail('no connection'))
        asyncio.run(config.init(wait_for_ready=1))
        with self.assertRaises(ValueError):
            config.feature_updater()

    def test_refuses(self):  # read-only-refuses
        store = RedisFeatureStore(self.redis)
        for error, args in ((TypeError, (store,)), (TypeError, (store, '')), (ValueError, (store, 'default/a1b2c3/k')),
                            (TypeError, (None, KEY)), (TypeError, (LocalYamlFeatureStore('x.yaml'), KEY)),
                            (ValueError, (store, 'ling*orm')), (ValueError, (store, 'default//ling*orm')),
                            (ValueError, (store, '/ling*orm'))):
            with self.subTest(args), self.assertRaises(error):
                FeatureHubConfig.read_only(*args)
        # a missing host is a mistake, not a choice
        with patch.dict(os.environ, clear=True), self.assertRaises(TypeError):
            FeatureHubConfig(api_keys=[KEY]).add_store(store)
