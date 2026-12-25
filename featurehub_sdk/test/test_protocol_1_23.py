# featurehub-protocol.yaml 1.23.0, feature-store.yaml 1.12.0, rollout-strategies.yaml 2.1.5 and
# feature-snapshot-protocol.yaml 2.5.1: each test names the conformance check or rule it is for
import asyncio
import json
import os
import socket
import tempfile
import threading
from unittest import TestCase

import fakeredis

from featurehub_sdk.client_context import RolloutStrategyAttribute
from featurehub_sdk.feature_snapshot import FeatureSnapshot, FeatureSnapshotFormatError, features_sha
from featurehub_sdk.feature_store import SOURCE_LOCAL_YAML_STORE, SOURCE_REDIS_STORE, FeatureStoreTarget
from featurehub_sdk.feature_updater import FeatureUpdater
from featurehub_sdk.featurehub_config import FeatureHubConfig
from featurehub_sdk.featurehub_repository import FeatureHubRepository
from featurehub_sdk.redis_store import RedisFeatureStore
from featurehub_sdk.strategy_matchers import MatcherRegistry
from featurehub_sdk.test import test_protocol_1_22 as before  # its test cases aren't imported, or they would run again
from featurehub_sdk.test.test_protocol_1_13 import _Listening, _f
from featurehub_sdk.test.test_redis_store import FEATURES, KEY, SHA
from featurehub_sdk.yaml_store import LocalYamlFeatureStore, read_flag_values


class ReadOnlyYamlTest(TestCase):  # read-only-yaml-after-store
    def test_ignored_once_the_shared_stores_are_loaded(self):
        on, raw = _Listening('ling', 'tofu'), []
        yaml = [_f('from the file', key='ling', version=9), _f('only in the file', fid='2', key='tofu')]
        on.notify('features', yaml, SOURCE_LOCAL_YAML_STORE)
        self.assertEqual(on.values, {'ling': 'from the file', 'tofu': 'only in the file'})  # until those are loaded
        on.repo.replace_features([_f(key='ling')], SOURCE_REDIS_STORE)
        self.assertEqual(on.values, {'ling': 'kwong', 'tofu': None})
        on.repo.register_raw_update_listener(raw.append)
        with self.assertLogs('featurehub_sdk', level='WARNING'):
            on.notify('features', yaml, SOURCE_LOCAL_YAML_STORE)
        self.assertEqual((on.values, on.told, on.changed, raw), ({'ling': 'kwong', 'tofu': None}, [], [], []))

    def test_a_config(self):
        redis = fakeredis.FakeRedis()
        redis.set(FEATURES, json.dumps([_f(key='ling')]))
        redis.set(SHA, features_sha([_f(key='ling')]))
        with tempfile.NamedTemporaryFile('w', suffix='.yaml', delete=False) as file:
            file.write('flagValues:\n  ling: from the file\n')
        self.addCleanup(os.unlink, file.name)
        config = FeatureHubConfig.read_only(RedisFeatureStore(redis), KEY)
        yaml = LocalYamlFeatureStore(file.name)
        config.add_store(yaml)
        self.addCleanup(config.close)
        asyncio.run(config.init(wait_for_ready=5))
        yaml.load()
        self.assertEqual(config.repository().feature('ling').get_string, 'kwong')


class FirstSetAfterSinglesTest(TestCase):  # redis-first-set-after-singles
    setUp, _attach, _notify = before.RedisTest.setUp, before.RedisTest._attach, before.RedisTest._notify
    _others_write, _stored, _held = before.RedisTest._others_write, before.RedisTest._stored, before.RedisTest._held

    def test_a_newer_single_feature_is_kept(self):
        store = self._attach()
        self._notify(store, 'feature', _f(key='ling', version=5))
        self._notify(store, 'feature', _f(key='ling', version=4))
        self.assertIsNone(self.other.get(FEATURES))
        self._notify(store, 'features', [_f(key='ling'), _f(fid='2', key='orm')])
        self.assertEqual(self._held(), ['1:5:ling', '2:1:orm'])
        self.assertEqual(self._stored(), ['1:5:ling', '2:1:orm'])

    def test_not_one_that_was_deleted_again(self):
        store = self._attach()
        self._notify(store, 'feature', _f(key='ling', version=5))
        self._notify(store, 'delete_feature', _f(key='ling', version=5))
        self._notify(store, 'features', [_f(key='ling')])
        self.assertEqual(self._stored(), self._held())
        self.assertEqual(self._stored(), ['1:1:ling'])

    def test_the_set_leaves_it_out(self):  # it was received, so another process's copy of it goes too
        store = self._attach()
        self._notify(store, 'feature', _f(fid='2', key='orm'))
        self._others_write(_f(key='ling'), _f(fid='2', key='orm'), _f(fid='3', key='uni'))
        self._notify(store, 'features', [_f(key='ling')])
        self.assertEqual(self._stored(), ['1:1:ling', '3:1:uni'])


class RangeTest(TestCase):  # rollout-strategies.yaml 2.1.5 matchers.SEMANTIC_VERSION vectors
    def test_vectors(self):
        for value, supplied, matches in (
                ('^1.2+build', '1.3.0', True), ('^1.2+build', '2.0.0', False),
                ('* || >=1.2.3-beta', '1.2.3-beta', False), ('>=0.0.0 || >=1.2.3-beta', '1.2.3-beta', False),
                ('>=1.2.3-beta || ^3.0.0', '1.2.3-beta', True), ('x || >=1.2.3-beta', '1.2.3-beta', False),
                ('>=1.2.3-beta ||', '1.2.3-beta', False), ('1+ling || ~2.1+orm.1', '2.1.9', True)):
            with self.subTest(value=value, supplied=supplied):
                attribute = RolloutStrategyAttribute({'conditional': 'INCLUDES', 'fieldName': 'version',
                                                      'type': 'SEMANTIC_VERSION', 'values': [value]})
                self.assertEqual(MatcherRegistry().find_matcher(attribute).match(supplied, attribute), matches)


class BadSnapshotTest(TestCase):  # encoding.feature_snapshot.decoding: refused whole
    def test_a_version_that_is_not_a_number(self):
        for version in ('kwong', '5', None, True):
            with self.assertRaises(FeatureSnapshotFormatError):
                FeatureSnapshot.decode({'features': [_f(key='ling'), _f(fid='2', key='orm', version=version)]})


# one answer to everything, on a plain socket, for what http.server and fakeredis can't send
def _raw_server(test, answer):
    listening = socket.create_server(('127.0.0.1', 0))
    test.addCleanup(listening.close)

    def serve(connection):
        with connection:
            try:
                while connection.recv(65536):
                    connection.sendall(answer)
            except OSError:
                pass

    def accept():
        while True:
            try:
                connection = listening.accept()[0]
            except OSError:
                return
            threading.Thread(target=serve, args=(connection,), daemon=True).start()
    threading.Thread(target=accept, daemon=True).start()
    return listening.getsockname()[1]


class ErrorsInLogsTest(TestCase):  # errors-in-logs
    SECRETS = ('always-wonder', 'tofu-query', 'pastrykey', 'sirilak')
    setUp, _check = before.LogsTest.setUp, before.LogsTest._check

    def _logged(self, text):
        self.assertIn(text, self.logs.getvalue())

    def test_http(self):
        url = 'http://ling:always-wonder@kwong/fh?q=tofu-query&apiKey=pastrykey&u=sirilak'
        for status in (503, 403):
            port = _raw_server(self, f'HTTP/1.1 {status} no {url}\r\nContent-Type: {url}\r\nContent-Length: 0\r\n\r\n'
                               .encode())
            host = f'http://ling:always-wonder@127.0.0.1:{port}/fh?q=tofu-query'
            for how in ('poll', 'snapshot', 'stream', 'update'):
                with self.subTest(status=status, how=how):
                    errors = before.LogsTest._use(self, host, how)
                    self._logged(str(status))
                    self._check((how, status), *errors)

    def test_redis(self):
        for error, shown in (('ERR unknown command `AUTH`, with args beginning with: `ling`, `always-wonder`', 'ERR'),
                             ('ERR always-wonder', 'ERR'), ('ALWAYS always-wonder', 'ERR'),
                             ('MISCONF always-wonder', 'MISCONF'), ('WRONGPASS always-wonder', 'Authentication')):
            for credentials in ('ling:always-wonder@', ''):
                with self.subTest(error=error, credentials=credentials):
                    port = _raw_server(self, f'-{error}\r\n'.encode())
                    store = RedisFeatureStore(url=f'redis://{credentials}127.0.0.1:{port}/0', backoff=0,
                                              retry_update_count=1)
                    repo = FeatureHubRepository()
                    asyncio.run(store.attach(FeatureStoreTarget(repo, 'http://edge/', KEY)))
                    repo.notify('features', [_f()])
                    store.flush()
                    store.close()
                    self._logged(shown)
                    self._check(error)

    def test_a_yaml_file_that_cannot_be_read(self):
        with tempfile.NamedTemporaryFile('w', suffix='.yaml', delete=False) as file:
            file.write('flagValues:\n  ling: sirilak\n  orm: *always-wonder\n')
        self.addCleanup(os.unlink, file.name)
        read_flag_values(file.name)
        self._logged('line 3')
        self._check('yaml')

